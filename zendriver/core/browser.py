from __future__ import annotations

import asyncio
import copy
import http
import http.cookiejar
import json
import logging
import os
import pathlib
import pickle
import platform
import re
import shutil
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request
import warnings
from collections import defaultdict
from typing import Any, List, Literal, Tuple, Union, cast, overload

import asyncio_atexit

from .. import cdp
from . import tab, util
from ._contradict import ContraDict
from ._types import JsonValue
from .config import BrowserType, Config, PathLike, Screen, is_posix
from .connection import Connection, ProtocolException
from .proxy import ProxyForwarder, UpstreamProxy

logger = logging.getLogger(__name__)


NAVIGATION_TIMEOUT = 10
DOM_CONTENT_LOADED_SCRIPT = (
    "document.readyState !== 'loading' || new Promise((resolve) => "
    "document.addEventListener('DOMContentLoaded', () => resolve(true), { once: true }))"
)
NAVIGATED_OR_CLOSED_ERROR_CODE = -32000
NAVIGATED_OR_CLOSED_ERROR_MESSAGE = "Inspected target navigated or closed"
SESSION_DETACHED_ERROR_MESSAGE = "target session was detached"


def _is_navigation_committed(current_url: str, requested_url: str) -> bool:
    return bool(current_url) and (
        current_url != "about:blank" or requested_url == "about:blank"
    )


def _target_closed_error(target_id: cdp.target.TargetID | None) -> RuntimeError:
    return RuntimeError(f"Target {target_id} closed before navigation completed")


def _is_navigated_or_closed_error(error: ProtocolException) -> bool:
    message = error.message or ""
    if error.code == NAVIGATED_OR_CLOSED_ERROR_CODE:
        return message.startswith(NAVIGATED_OR_CLOSED_ERROR_MESSAGE)
    return error.code is None and message.startswith(SESSION_DETACHED_ERROR_MESSAGE)


def _get_elapsed(started: float) -> float:
    return asyncio.get_running_loop().time() - started


def _user_agent_platform(user_agent: str) -> str | None:
    """
    the platform of the chrome sending the given user agent, named as in its
    Sec-CH-UA-Platform hint, or None when unknown
    """
    # "Linux" also appears in the user agents of android and chrome os
    for token, platform_name in (
        ("Windows", "Windows"),
        ("Macintosh", "macOS"),
        ("Android", "Android"),
        ("CrOS", "Chrome OS"),
        ("Linux", "Linux"),
    ):
        if token in user_agent:
            return platform_name
    return None


def _host_platform() -> str | None:
    """the platform running this process, named as in chrome's Sec-CH-UA-Platform hint"""
    if sys.platform == "win32":
        return "Windows"
    if sys.platform == "darwin":
        return "macOS"
    if sys.platform.startswith("linux"):
        return "Linux"
    return None


if sys.platform == "win32":

    def _windows_platform_version() -> str:
        """
        the version of the Windows.Foundation.UniversalApiContract, which chrome
        reports as the platform version of windows: "<major>.<minor>.0"
        """
        import winreg

        build = sys.getwindowsversion().build
        if build < 17763:
            # the windows 10 releases before 1809, whose contract version chrome knows
            major = next(
                (
                    version
                    for release_build, version in (
                        (17134, 6),
                        (16299, 5),
                        (15063, 4),
                        (14393, 3),
                        (10586, 2),
                    )
                    if build >= release_build
                ),
                1,
            )
            return f"{major}.0.0"
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\WindowsRuntime\WellKnownContracts",
                0,
                winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY,
            ) as key:
                value, _ = winreg.QueryValueEx(
                    key, "Windows.Foundation.UniversalApiContract"
                )
        except OSError:
            # the highest version chrome knows, reported when the key is missing
            return "19.0.0"
        return f"{value >> 16}.{value & 0xFFFF}.0"


def _host_platform_version() -> str:
    """the Sec-CH-UA-Platform-Version hint of a chrome running on this host"""
    if sys.platform == "darwin":
        # major.minor.bugfix of the os, e.g. "15.5.0"
        parts = platform.mac_ver()[0].split(".")
        return ".".join((parts + ["0", "0"])[:3])
    if sys.platform == "win32":
        return _windows_platform_version()
    # chrome reports no platform version on linux
    return ""


def _host_architecture() -> str:
    """the Sec-CH-UA-Arch hint of a chrome running on this host: "x86" or "arm" """
    machine = platform.machine()
    if sys.platform == "win32":
        # an x86 or x64 chrome emulated on an arm64 windows reports "arm"
        machine = os.environ.get("PROCESSOR_ARCHITEW6432", machine)
    if machine.lower().startswith(("arm", "aarch")):
        return "arm"
    return "x86"


def _headless_user_agent(
    user_agent: str,
) -> tuple[str, cdp.emulation.UserAgentMetadata] | None:
    """
    the user agent and client hint metadata :py:meth:`Connection._prepare_headless`
    applies to the targets of a headless browser sending the given user agent, or
    None when that browser does not run on the platform of this process.

    the metadata only carries the fields the protocol requires: chrome fills in the
    others (brands, fullVersionList, bitness, wow64...) with its own values, which a
    headless chrome shares with a visible one. the platform version and architecture
    are those of this host, which launched the headless browser.
    """
    platform_name = _user_agent_platform(user_agent)
    if platform_name is None or platform_name != _host_platform():
        return None
    metadata = cdp.emulation.UserAgentMetadata(
        platform=platform_name,
        platform_version=_host_platform_version(),
        architecture=_host_architecture(),
        model="",
        mobile=False,
        # only recent chromes fill this one in when it is omitted
        form_factors=["Desktop"],
    )
    return user_agent.replace("Headless", ""), metadata


class Browser:
    """
    The Browser object is the "root" of the hierarchy and contains a reference
    to the browser parent process.
    there should usually be only 1 instance of this.

    All opened tabs, extra browser screens and resources will not cause a new Browser process,
    but rather create additional :class:`zendriver.Tab` objects.

    So, besides starting your instance and first/additional tabs, you don't actively use it a lot under normal conditions.

    Tab objects will represent and control
     - tabs (as you know them)
     - browser windows (new window)
     - iframe
     - background processes

    note:
    the Browser object is not instantiated by __init__ but using the asynchronous :meth:`zendriver.Browser.create` method.

    note:
    in Chromium based browsers, there is a parent process which keeps running all the time, even if
    there are no visible browser windows. sometimes it's stubborn to close it, so make sure after using
    this library, the browser is correctly and fully closed/exited/killed.

    """

    _process: subprocess.Popen[bytes] | None
    _process_pid: int | None
    _process_stderr: util._ProcessStderr | None
    _http: HTTPApi | None = None
    _cookies: CookieJar | None = None
    _update_target_info_mutex: asyncio.Lock

    config: Config
    connection: Connection | None

    @classmethod
    async def create(
        cls,
        config: Config | None = None,
        *,
        user_data_dir: PathLike | None = None,
        headless: bool = False,
        user_agent: str | None = None,
        browser_executable_path: PathLike | None = None,
        browser: BrowserType = "auto",
        browser_args: List[str] | None = None,
        sandbox: bool = True,
        lang: str | None = None,
        host: str | None = None,
        port: int | None = None,
        screen: Screen | None = None,
        **kwargs: Any,
    ) -> Browser:
        """
        entry point for creating an instance
        """
        if not config:
            config = Config(
                user_data_dir=user_data_dir,
                headless=headless,
                user_agent=user_agent,
                browser_executable_path=browser_executable_path,
                browser=browser,
                browser_args=browser_args or [],
                sandbox=sandbox,
                lang=lang,
                host=host,
                port=port,
                screen=screen,
                **kwargs,
            )
        instance = cls(config)
        await instance.start()
        asyncio_atexit.register(instance._atexit_cleanup)
        return instance

    async def _atexit_cleanup(self) -> None:
        # stop() unregisters atexit callbacks, which would mutate the list asyncio_atexit is iterating
        if not self.stopped:
            await self._stop()
        await self._cleanup_temporary_profile()

    def __init__(self, config: Config):
        """
        constructor. to create a instance, use :py:meth:`Browser.create(...)`

        :param config:
        """

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            raise RuntimeError(
                "{0} objects of this class are created using await {0}.create()".format(
                    self.__class__.__name__
                )
            )
        # weakref.finalize(self, self._quit, self)

        # each instance gets it's own copy so this class gets a copy that it can
        # use to help manage the browser instance data (needed for multiple browsers)
        self.config = copy.deepcopy(config)

        self.targets: List[Connection] = []
        """current targets (all types)"""
        self._update_target_info_mutex = asyncio.Lock()
        self._unlisted_target_ids: set[cdp.target.TargetID] = set()
        self.info: ContraDict | None = None
        self._target = None
        self._process = None
        self._process_pid = None
        self._process_stderr = None
        self._is_updating = asyncio.Event()
        self.connection = None
        self._proxy_forwarders: List[ProxyForwarder] = []
        self._headless_user_agent: (
            tuple[str, cdp.emulation.UserAgentMetadata] | None
        ) = None
        """user agent and client hint metadata of a headless browser, built at startup"""
        logger.debug("Session object initialized: %s" % vars(self))

    @property
    def websocket_url(self) -> str:
        if not self.info:
            raise RuntimeError("Browser not yet started. use await browser.start()")

        url = urllib.parse.urlsplit(str(self.info.webSocketDebuggerUrl))
        return url._replace(netloc=f"{self.config.host}:{self.config.port}").geturl()

    @property
    def main_tab(self) -> tab.Tab | None:
        """returns the target which was launched with the browser"""
        results = sorted(self.targets, key=lambda x: x.type_ == "page", reverse=True)
        if len(results) > 0:
            result = results[0]
            if isinstance(result, tab.Tab):
                return result
        return None

    @property
    def tabs(self) -> List[tab.Tab]:
        """returns the current targets which are of type "page"
        :return:
        """
        return [
            target
            for target in self.targets
            if isinstance(target, tab.Tab) and target.type_ == "page"
        ]

    async def get_tab(self, text: str) -> tab.Tab | None:
        """
        returns the first tab whose url or title contains the given text (case-insensitive),
        or None if no tab matches
        """
        await self.update_targets()
        text = text.lower()
        for t in self.tabs:
            if t.target and (
                text in t.target.url.lower() or text in t.target.title.lower()
            ):
                return t
        return None

    @property
    def cookies(self) -> CookieJar:
        if not self._cookies:
            self._cookies = CookieJar(self)
        return self._cookies

    @property
    def stopped(self) -> bool:
        return not (self._process and self._process.poll() is None)

    async def wait(self, time: Union[float, int] = 1) -> Browser:
        """wait for <time> seconds. important to use, especially in between page navigation

        :param time:
        :return:
        """
        return await asyncio.sleep(time, result=self)

    sleep = wait
    """alias for wait"""

    async def _handle_target_update(
        self,
        event: Union[
            cdp.target.TargetInfoChanged,
            cdp.target.TargetDestroyed,
            cdp.target.TargetCreated,
            cdp.target.TargetCrashed,
        ],
    ) -> None:
        """this is an internal handler which updates the targets when chrome emits the corresponding event"""

        async with self._update_target_info_mutex:
            if isinstance(event, cdp.target.TargetInfoChanged):
                target_info = event.target_info

                current_tab = next(
                    (t for t in self.targets if t.target_id == target_info.target_id),
                    None,
                )
                if current_tab is None:
                    return
                current_target = current_tab.target

                if logger.getEffectiveLevel() <= 10:
                    changes = util.compare_target_info(current_target, target_info)
                    logger.debug(
                        "target %s changed: %s",
                        target_info.target_id,
                        ", ".join(
                            f"{key}: {old!r} => {new!r}" for key, old, new in changes
                        ),
                    )

                current_tab.target = target_info

            elif isinstance(event, cdp.target.TargetCreated):
                target_info = event.target_info
                if any(t.target_id == target_info.target_id for t in self.targets):
                    return
                new_target = self._create_tab(target_info)

                self.targets.append(new_target)
                self._unlisted_target_ids.add(target_info.target_id)

                logger.debug("target created: %s", new_target)

            elif isinstance(event, cdp.target.TargetDestroyed):
                self._unlisted_target_ids.discard(event.target_id)
                current_tab = next(
                    (t for t in self.targets if t.target_id == event.target_id), None
                )
                if current_tab is None:
                    return
                logger.debug("target destroyed: %s", current_tab)
                self.targets.remove(current_tab)

    async def _adopt_target(self, target_info: cdp.target.TargetInfo) -> Connection:
        """
        the target described by the given info, created if target discovery has not
        reported it yet (chrome attaches to a new target before announcing it)
        """
        async with self._update_target_info_mutex:
            for target in self.targets:
                if target.target_id == target_info.target_id:
                    return target
            new_target = self._create_tab(target_info)
            self.targets.append(new_target)
            self._unlisted_target_ids.add(target_info.target_id)
            logger.debug("target adopted: %s", new_target)
            return new_target

    async def _remove_target(self, target_id: cdp.target.TargetID) -> None:
        async with self._update_target_info_mutex:
            self._unlisted_target_ids.discard(target_id)
            for target in self.targets:
                if target.target_id == target_id:
                    logger.debug("target removed: %s", target)
            self.targets[:] = [t for t in self.targets if t.target_id != target_id]

    async def get(
        self, url: str = "about:blank", new_tab: bool = False, new_window: bool = False
    ) -> tab.Tab:
        """top level get. utilizes the first tab to retrieve given url.

        convenience function known from selenium.
        waits until the navigation commits and the committed document has been parsed
        (DOMContentLoaded), so its DOM, including ``document.body``, can be used right
        away. subresources such as images and stylesheets may still be loading.
        if the page navigates again before then, for example through a javascript
        redirect, it waits for the new document instead. downloads and aborted
        navigations (e.g. HTTP 204) commit no document, so for those it returns
        without waiting.

        :param url: the url to navigate to
        :param new_tab: open new tab
        :param new_window:  open new window
        :return: Page
        :raises asyncio.TimeoutError: when the navigation does not commit, or the
            committed document does not reach DOMContentLoaded, within
            NAVIGATION_TIMEOUT seconds
        :raises RuntimeError: when the tab closes before its navigation completes, for
            example when a new tab's url is a download
        :raises ProtocolException: when waiting for DOMContentLoaded fails for any other
            reason
        """
        if not self.connection:
            raise RuntimeError("Browser not yet started. use await browser.start()")

        started = asyncio.get_running_loop().time()
        logger.debug(
            "navigating to %s (new_tab=%s, new_window=%s, autodiscover_targets=%s)",
            url,
            new_tab,
            new_window,
            self.config.autodiscover_targets,
        )
        if not self.config.autodiscover_targets:
            if new_tab or new_window:
                if not self._should_open_blank_tab(url):
                    connection = await self._open_tab_without_discovery(url, new_window)
                    await self._wait_for_dom_content_loaded(connection)
                    return connection
                connection = await self._open_tab_without_discovery(
                    "about:blank", new_window
                )
                if await self._navigate_tab_without_discovery(connection, url):
                    await self._close_download_tab(connection)
                return connection
            connection, _ = self._get_first_tab()
            await self._navigate_tab_without_discovery(connection, url)
            return connection

        navigated_target_ids: set[cdp.target.TargetID] = set()
        destroyed_target_ids: set[cdp.target.TargetID] = set()
        changed = asyncio.Event()

        async def on_target_info_changed(event: cdp.target.TargetInfoChanged) -> None:
            # ignore TargetInfoChanged event from browser startup
            if event.target_info.url != "about:blank" or url == "about:blank":
                navigated_target_ids.add(event.target_info.target_id)
                changed.set()

        async def on_target_destroyed(event: cdp.target.TargetDestroyed) -> None:
            destroyed_target_ids.add(event.target_id)
            changed.set()

        async def wait_for_navigation(target_id: cdp.target.TargetID) -> None:
            while target_id not in navigated_target_ids:
                if target_id in destroyed_target_ids:
                    await self._remove_target(target_id)
                    raise _target_closed_error(target_id)
                changed.clear()
                await changed.wait()

        self.connection.add_handler(
            cdp.target.TargetInfoChanged, on_target_info_changed
        )
        self.connection.add_handler(cdp.target.TargetDestroyed, on_target_destroyed)
        try:
            if (new_tab or new_window) and not self._should_open_blank_tab(url):
                # create new target using the browser session
                target_id = await self.connection.send(
                    cdp.target.create_target(
                        url, new_window=new_window, enable_begin_frame_control=True
                    )
                )
                logger.debug(
                    "created target %s for %s after %.3fs",
                    target_id,
                    url,
                    _get_elapsed(started),
                )
                await asyncio.wait_for(
                    wait_for_navigation(target_id), NAVIGATION_TIMEOUT
                )
                logger.debug(
                    "navigation of target %s committed after %.3fs",
                    target_id,
                    _get_elapsed(started),
                )
                connection = await self._get_tab(target_id)
                connection.browser = self
                await self._wait_for_dom_content_loaded(connection)
                return connection

            if new_tab or new_window:
                target_id = await self.connection.send(
                    cdp.target.create_target(
                        "about:blank",
                        new_window=new_window,
                        enable_begin_frame_control=True,
                    )
                )
                connection = await self._get_tab(target_id)
                connection.browser = self
            else:
                connection, target_id = self._get_first_tab()
            # use the tab to navigate to new url
            _, loader_id, error_text, is_download = await connection.send(
                cdp.page.navigate(url)
            )
            logger.debug(
                "Page.navigate of target %s returned after %.3fs "
                "(loader_id=%s, error_text=%s, is_download=%s)",
                target_id,
                _get_elapsed(started),
                loader_id,
                error_text,
                is_download,
            )
            # Downloads and aborted navigations (e.g. HTTP 204) commit no new
            # document, so TargetInfoChanged never fires.
            if is_download and (new_tab or new_window):
                await self._close_download_tab(connection)
            if is_download or error_text == "net::ERR_ABORTED":
                return connection
            await asyncio.wait_for(wait_for_navigation(target_id), NAVIGATION_TIMEOUT)
            logger.debug(
                "navigation of target %s committed after %.3fs",
                target_id,
                _get_elapsed(started),
            )
            await self._wait_for_dom_content_loaded(connection)
            return connection
        finally:
            self.connection.remove_handlers(
                cdp.target.TargetInfoChanged, on_target_info_changed
            )
            self.connection.remove_handlers(
                cdp.target.TargetDestroyed, on_target_destroyed
            )

    def _should_open_blank_tab(self, url: str) -> bool:
        """chrome requests the url of a new target before its user agent is overridden"""
        return bool(self.config.headless) and url != "about:blank"

    async def _close_download_tab(self, connection: tab.Tab) -> None:
        await connection.close()
        raise _target_closed_error(connection.target_id)

    def _get_first_tab(self) -> tuple[tab.Tab, cdp.target.TargetID]:
        if not self.tabs:
            raise RuntimeError(
                "Browser has no open tab to navigate. Use new_tab=True to open one."
            )
        connection = self.tabs[0]
        connection.browser = self
        if connection.target_id is None:
            raise RuntimeError("Tab has no target to wait for navigation on")
        return connection, connection.target_id

    async def _navigate_tab_without_discovery(
        self, connection: tab.Tab, url: str
    ) -> bool:
        """returns whether the navigation turned into a download"""
        committed_urls: dict[cdp.network.LoaderId, str] = {}
        committed = asyncio.Event()

        async def on_frame_navigated(event: cdp.page.FrameNavigated) -> None:
            if event.frame.parent_id is None:
                committed_urls[event.frame.loader_id] = event.frame.url
                committed.set()

        async def wait_for_commit(loader_id: cdp.network.LoaderId) -> None:
            while loader_id not in committed_urls:
                committed.clear()
                await committed.wait()

        started = asyncio.get_running_loop().time()
        connection.add_handler(cdp.page.FrameNavigated, on_frame_navigated)
        try:
            _, loader_id, error_text, is_download = await connection.send(
                cdp.page.navigate(url)
            )
            logger.debug(
                "Page.navigate of target %s returned after %.3fs "
                "(loader_id=%s, error_text=%s, is_download=%s)",
                connection.target_id,
                _get_elapsed(started),
                loader_id,
                error_text,
                is_download,
            )
            if is_download or error_text == "net::ERR_ABORTED":
                return bool(is_download)
            if loader_id is not None:
                await asyncio.wait_for(wait_for_commit(loader_id), NAVIGATION_TIMEOUT)
                logger.debug(
                    "navigation of target %s committed after %.3fs",
                    connection.target_id,
                    _get_elapsed(started),
                )
        finally:
            connection.remove_handlers(cdp.page.FrameNavigated, on_frame_navigated)
        if loader_id is None:
            await connection.update_target()
        else:
            await self._update_target_url(connection, committed_urls[loader_id])
        await self._wait_for_dom_content_loaded(connection)
        return False

    async def _wait_for_dom_content_loaded(self, connection: tab.Tab) -> None:
        started = asyncio.get_running_loop().time()

        async def wait() -> bool:
            replaced = False
            while True:
                try:
                    await connection.send(
                        cdp.runtime.evaluate(
                            DOM_CONTENT_LOADED_SCRIPT, await_promise=True
                        )
                    )
                    return replaced
                except ProtocolException as e:
                    if not _is_navigated_or_closed_error(e):
                        raise
                    targets = await self._get_targets()
                    if not any(t.target_id == connection.target_id for t in targets):
                        if connection.target_id is not None:
                            await self._remove_target(connection.target_id)
                        raise _target_closed_error(connection.target_id) from e
                    logger.debug(
                        "document of target %s was replaced after %.3fs",
                        connection.target_id,
                        _get_elapsed(started),
                    )
                    replaced = True

        if await asyncio.wait_for(wait(), NAVIGATION_TIMEOUT):
            await connection.update_target()
        logger.debug(
            "target %s reached DOMContentLoaded after %.3fs",
            connection.target_id,
            _get_elapsed(started),
        )

    async def _update_target_url(self, connection: tab.Tab, committed_url: str) -> None:
        await connection.update_target()
        if connection.target is not None:
            connection.target.url = committed_url

    async def _open_tab_without_discovery(self, url: str, new_window: bool) -> tab.Tab:
        if not self.connection:
            raise RuntimeError("Browser not yet started. use await browser.start()")
        browser_connection = self.connection
        started = asyncio.get_running_loop().time()
        target_id = await browser_connection.send(
            cdp.target.create_target(
                url, new_window=new_window, enable_begin_frame_control=True
            )
        )
        logger.debug(
            "created target %s for %s after %.3fs",
            target_id,
            url,
            _get_elapsed(started),
        )
        try:
            connection = await self._get_tab(target_id)
        except RuntimeError:
            raise _target_closed_error(target_id) from None
        connection.browser = self
        changed = asyncio.Event()
        committed_urls: list[str] = []

        async def on_frame_navigated(event: cdp.page.FrameNavigated) -> None:
            if event.frame.parent_id is None and _is_navigation_committed(
                event.frame.url, url
            ):
                committed_urls.append(event.frame.url)
                changed.set()

        async def on_detached(event: cdp.target.DetachedFromTarget) -> None:
            if connection.closed:
                changed.set()

        connection.add_handler(cdp.page.FrameNavigated, on_frame_navigated)
        try:
            frame_tree = await connection.send(cdp.page.get_frame_tree())
            logger.debug(
                "frame tree of target %s read after %.3fs (url=%s)",
                target_id,
                _get_elapsed(started),
                frame_tree.frame.url,
            )
            browser_connection.add_handler(cdp.target.DetachedFromTarget, on_detached)
            if _is_navigation_committed(frame_tree.frame.url, url):
                committed_urls.append(frame_tree.frame.url)
            elif not connection.closed:
                await asyncio.wait_for(changed.wait(), NAVIGATION_TIMEOUT)
            if not connection.closed:
                logger.debug(
                    "navigation of target %s committed after %.3fs",
                    target_id,
                    _get_elapsed(started),
                )
                await self._update_target_url(connection, committed_urls[-1])
        except ProtocolException:
            if not connection.closed:
                raise
        finally:
            connection.remove_handlers(cdp.page.FrameNavigated, on_frame_navigated)
            browser_connection.remove_handlers(
                cdp.target.DetachedFromTarget, on_detached
            )
        if connection.closed:
            await self._remove_target(target_id)
            raise _target_closed_error(target_id)
        return connection

    async def create_context(
        self,
        url: str = "about:blank",
        *,
        new_window: bool = True,
        dispose_on_detach: bool = True,
        proxy_server: str | None = None,
        proxy_bypass_list: List[str] | None = None,
        proxy_ssl_context: ssl.SSLContext | None = None,
        origins_with_universal_network_access: List[str] | None = None,
    ) -> tab.Tab:
        """creates a new browser context, which is similar to an incognito profile, and opens a tab in it.

        each context can use its own proxy, while browser arguments apply one proxy to the whole browser.

        :param url: the url to open in the new tab
        :param new_window: open the tab in a new window
        :param dispose_on_detach: dispose the context when the debugging session disconnects
        :param proxy_server: proxy for this context, such as ``http://host:port`` or ``socks5://host:port``.
            credentials are supported for http, https and socks5 proxies, e.g. ``http://user:pass@host:port``.
            since chrome can not pass proxy credentials itself, zendriver then runs a local proxy which
            forwards to the given one. it is stopped when the browser is stopped.
        :param proxy_bypass_list: hosts which should not use the proxy, such as ``*.example.com``.
            chrome never proxies loopback addresses unless ``<-loopback>`` is included.
        :param proxy_ssl_context: ssl context for connecting to an authenticated https proxy
        :param origins_with_universal_network_access: origins to grant unlimited cross-origin access to
        :return: the tab opened in the new context
        """
        if not self.connection:
            raise RuntimeError("Browser not yet started. use await browser.start()")

        if proxy_server is not None:
            upstream = UpstreamProxy.from_url(proxy_server, proxy_ssl_context)
            if upstream is not None:
                forwarder = ProxyForwarder(upstream)
                await forwarder.start()
                self._proxy_forwarders.append(forwarder)
                proxy_server = forwarder.proxy_server

        context_id = await self.connection.send(
            cdp.target.create_browser_context(
                dispose_on_detach=dispose_on_detach,
                proxy_server=proxy_server,
                proxy_bypass_list=",".join(proxy_bypass_list)
                if proxy_bypass_list
                else None,
                origins_with_universal_network_access=origins_with_universal_network_access,
            )
        )
        target_id = await self.connection.send(
            cdp.target.create_target(
                "about:blank" if self._should_open_blank_tab(url) else url,
                browser_context_id=context_id,
                new_window=new_window,
            )
        )
        connection = await self._get_tab(target_id)
        if self._should_open_blank_tab(url):
            await connection.send(cdp.page.navigate(url))
        return connection

    async def start(self) -> Browser:
        """launches the actual browser"""
        if not self:
            raise ValueError(
                "Cannot be called as a class method. Use `await Browser.create()` to create a new instance"
            )

        if self._process or self._process_pid:
            if self._process and self._process.poll() is not None:
                return await self.create(config=self.config)
            warnings.warn("ignored! this call has no effect when already running.")
            return self

        connect_existing = False
        if self.config.host is not None and self.config.port is not None:
            connect_existing = True
        else:
            self.config.host = "127.0.0.1"
            self.config.port = util.free_port()

        if not connect_existing:
            logger.debug(
                "BROWSER EXECUTABLE PATH: %s", self.config.browser_executable_path
            )
            if not pathlib.Path(self.config.browser_executable_path).exists():
                raise FileNotFoundError(
                    (
                        """
                    ---------------------
                    Could not determine browser executable.
                    ---------------------
                    Make sure your browser is installed in the default location (path).
                    If you are sure about the browser executable, you can specify it using
                    the `browser_executable_path='{}` parameter."""
                    ).format(
                        "/path/to/browser/executable"
                        if is_posix
                        else "c:/path/to/your/browser.exe"
                    )
                )

        exe = self.config.browser_executable_path
        params = self.config()
        params.append("about:blank")

        logger.info(
            "starting\n\texecutable :%s\n\narguments:\n%s", exe, "\n\t".join(params)
        )
        if not connect_existing:
            self._process = util._start_process(exe, params, is_posix)
            self._process_pid = self._process.pid
            if self._process.stderr is not None:
                self._process_stderr = util._ProcessStderr(self._process.stderr, logger)

        self._http = HTTPApi((self.config.host, self.config.port))
        util.get_registered_instances().add(self)
        # try to connect immediately, then retry at the configured interval
        started = asyncio.get_running_loop().time()
        connected = await self.test_connection()
        for _ in range(self.config.browser_connection_max_tries):
            if connected:
                break
            await asyncio.sleep(self.config.browser_connection_timeout)
            connected = await self.test_connection()
        logger.debug(
            "browser connection test %s after %.3fs",
            "succeeded" if connected else "failed",
            _get_elapsed(started),
        )

        if not self.info:
            if self._process_stderr is not None:
                stderr = await self._process_stderr.get_text()
                logger.info(
                    "Browser stderr: %s", stderr if stderr else "No output from browser"
                )

            await self.stop()
            raise Exception(
                (
                    """
                ---------------------
                Failed to connect to browser
                ---------------------
                One of the causes could be when you are running as root or administrator.
                In that case you need to pass sandbox=False
                """
                )
            )

        if self._process_stderr is not None:
            self._process_stderr.stop_buffering()

        self.connection = Connection(self.websocket_url, _owner=self)

        if self.config.autodiscover_targets:
            logger.info("enabling autodiscover targets")

            # self.connection.add_handler(
            #     cdp.target.TargetInfoChanged, self._handle_target_update
            # )
            # self.connection.add_handler(
            #     cdp.target.TargetCreated, self._handle_target_update
            # )
            # self.connection.add_handler(
            #     cdp.target.TargetDestroyed, self._handle_target_update
            # )
            # self.connection.add_handler(
            #     cdp.target.TargetCreated, self._handle_target_update
            # )
            #
            self.connection.handlers[cdp.target.TargetInfoChanged] = [
                self._handle_target_update
            ]
            self.connection.handlers[cdp.target.TargetCreated] = [
                self._handle_target_update
            ]
            self.connection.handlers[cdp.target.TargetDestroyed] = [
                self._handle_target_update
            ]
            self.connection.handlers[cdp.target.TargetCrashed] = [
                self._handle_target_update
            ]
            await self.connection.send(cdp.target.set_discover_targets(discover=True))
        await self._load_extensions()
        await self.update_targets()
        if not connect_existing:
            await self._wait_for_initial_tab()
        if self.config.headless:
            await self._read_headless_user_agent()
        return self

    async def _load_extensions(self) -> None:
        """branded chrome 137+ ignores ``--load-extension``, so load extensions over CDP as well."""
        if self.connection is None:
            return
        for path in self.config.extensions:
            try:
                extension_id = await self.connection.send(
                    cdp.extensions.load_unpacked(path)
                )
            except ProtocolException as e:
                logger.warning(
                    "could not load extension %s through CDP, relying on --load-extension instead: %s",
                    path,
                    e,
                )
                continue
            logger.debug("loaded extension %s with id %s", path, extension_id)

    async def _wait_for_initial_tab(self) -> None:
        for _ in range(self.config.browser_connection_max_tries):
            if self.tabs:
                return
            await asyncio.sleep(self.config.browser_connection_timeout)
            await self.update_targets()

    async def _read_headless_user_agent(self) -> None:
        """
        read the user agent of the headless browser, for
        :py:meth:`Connection._prepare_headless` to override on every target without
        its "HeadlessChrome" token, the only thing telling a headless chrome from a
        visible one. the override carries client hint metadata (see
        :py:func:`_headless_user_agent`): without it, the browser would drop its
        client hints (the Sec-CH-UA* request headers and navigator.userAgentData),
        which no real chrome does.
        """
        if not self.connection:
            return
        _, _, _, user_agent, _ = await self.connection.send(cdp.browser.get_version())
        self._headless_user_agent = _headless_user_agent(user_agent)
        if self._headless_user_agent is None:
            logger.warning(
                "the headless browser does not run on the platform of this process "
                "(user agent: %s): its user agent override will drop the client hints",
                user_agent,
            )

    async def test_connection(self) -> bool:
        if not self._http:
            raise ValueError("HTTPApi not yet initialized")

        try:
            self.info = ContraDict(await self._http.get("version"), silent=True)
            return True
        except Exception:
            logger.debug("Could not start", exc_info=True)
            return False

    async def grant_all_permissions(self) -> None:
        """
        grant permissions for:
            accessibilityEvents
            audioCapture
            backgroundSync
            backgroundFetch
            clipboardReadWrite
            clipboardSanitizedWrite
            displayCapture
            durableStorage
            geolocation
            idleDetection
            localFonts
            midi
            midiSysex
            nfc
            notifications
            paymentHandler
            periodicBackgroundSync
            protectedMediaIdentifier
            sensors
            storageAccess
            topLevelStorageAccess
            videoCapture
            videoCapturePanTiltZoom
            wakeLockScreen
            wakeLockSystem
            windowManagement
        """
        if not self.connection:
            raise RuntimeError("Browser not yet started. use await browser.start()")

        permissions = list(cdp.browser.PermissionType)
        permissions.remove(cdp.browser.PermissionType.CAPTURED_SURFACE_CONTROL)
        await self.connection.send(cdp.browser.grant_permissions(permissions))

    async def tile_windows(
        self, windows: List[tab.Tab] | None = None, max_columns: int = 0
    ) -> List[List[int]]:
        import math

        import mss

        m = mss.mss()
        screen, screen_width, screen_height = 3 * (None,)
        if m.monitors and len(m.monitors) >= 1:
            screen = m.monitors[0]
            screen_width = screen["width"]
            screen_height = screen["height"]
        if not screen or not screen_width or not screen_height:
            warnings.warn("no monitors detected")
            return []
        await self.update_targets()
        distinct_windows = defaultdict(list)

        if windows:
            tabs = windows
        else:
            tabs = self.tabs
        for tab_ in tabs:
            window_id, bounds = await tab_.get_window()
            distinct_windows[window_id].append(tab_)

        num_windows = len(distinct_windows)
        req_cols = max_columns or int(num_windows * (19 / 6))
        req_rows = int(num_windows / req_cols)

        while req_cols * req_rows < num_windows:
            req_rows += 1

        box_w = math.floor((screen_width / req_cols) - 1)
        box_h = math.floor(screen_height / req_rows)

        distinct_windows_iter = iter(distinct_windows.values())
        grid = []
        for x in range(req_cols):
            for y in range(req_rows):
                try:
                    tabs = next(distinct_windows_iter)
                except StopIteration:
                    continue
                if not tabs:
                    continue
                tab_ = tabs[0]

                try:
                    pos = [x * box_w, y * box_h, box_w, box_h]
                    grid.append(pos)
                    await tab_.set_window_size(*pos)
                except Exception:
                    logger.info(
                        "could not set window size. exception => ", exc_info=True
                    )
                    continue
        return grid

    async def _get_targets(self) -> List[cdp.target.TargetInfo]:
        if not self.connection:
            raise RuntimeError("Browser not yet started. use await browser.start()")
        info = await self.connection.send(cdp.target.get_targets(), _is_update=True)
        return info

    async def _get_tab(self, target_id: cdp.target.TargetID) -> tab.Tab:
        """
        the TargetCreated handler may not have processed a newly created target yet,
        in which case the target is added by updating the targets
        """
        for _ in range(2):
            for target in self.targets:
                if target.target_id == target_id and isinstance(target, tab.Tab):
                    return target
            await self.update_targets()
        raise RuntimeError(f"target {target_id} not found")

    @property
    def headless_user_agent(
        self,
    ) -> tuple[str, cdp.emulation.UserAgentMetadata] | None:
        """
        the user agent and client hint metadata applied to the targets of a headless
        browser, or None when the browser does not run on the platform of this process
        (its user agent override then drops the client hints)
        """
        return self._headless_user_agent

    def _create_tab(self, target_info: cdp.target.TargetInfo) -> tab.Tab:
        return tab.Tab(
            (
                f"ws://{self.config.host}:{self.config.port}"
                f"/devtools/page"  # all types are 'page' internally in chrome apparently
                f"/{target_info.target_id}"
            ),
            target=target_info,
            browser=self,
        )

    async def update_targets(self) -> None:
        async with self._update_target_info_mutex:
            targets: List[cdp.target.TargetInfo]
            targets = await self._get_targets()
            target_ids = {t.target_id for t in targets}
            self._unlisted_target_ids -= target_ids
            known_target_ids = target_ids | self._unlisted_target_ids
            for target in self.targets:
                if target.target_id not in known_target_ids:
                    logger.debug("target no longer listed by Chrome: %s", target)
            self.targets[:] = [
                t for t in self.targets if t.target_id in known_target_ids
            ]
            for t in targets:
                for existing_tab in self.targets:
                    if existing_tab.target_id == t.target_id:
                        existing_tab.target.__dict__.update(t.__dict__)
                        break
                else:
                    self.targets.append(self._create_tab(t))

        await asyncio.sleep(0)

    async def __aenter__(self) -> Browser:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc_val: Any, exc_tb: Any
    ) -> None:
        if exc_type and exc_val:
            raise exc_type(exc_val)

    def __iter__(self) -> Browser:
        main_tab = self.main_tab
        if not main_tab:
            return self
        self._i = self.tabs.index(main_tab)
        return self

    def __reversed__(self) -> List[tab.Tab]:
        return list(reversed(list(self.tabs)))

    def __next__(self) -> tab.Tab:
        try:
            return self.tabs[self._i]
        except IndexError:
            del self._i
            raise StopIteration
        except AttributeError:
            del self._i
            raise StopIteration
        finally:
            if hasattr(self, "_i"):
                if self._i != len(self.tabs):
                    self._i += 1
                else:
                    del self._i

    async def stop(self, timeout: float = 3.0) -> None:
        """
        stop the browser.

        :param timeout: how long to wait for the browser process to exit after asking
            it to terminate, in seconds, before killing it
        """
        asyncio_atexit.unregister(self._atexit_cleanup)
        util.get_registered_instances().discard(self)
        await self._stop(timeout)

    async def _stop(self, timeout: float = 3.0) -> None:
        if not self.connection and not self._process:
            return

        for target in self.targets:
            await target.aclose()

        if self.connection and not self.connection.closed:
            try:
                await self.connection.send(cdp.browser.close())
            except Exception:
                logger.warning(
                    "Could not send the close command when stopping the browser. Likely the browser is already gone. Closing the connection."
                )
            await self.connection.aclose()
            logger.debug("closed the connection")

        for forwarder in self._proxy_forwarders:
            await forwarder.close()
        self._proxy_forwarders.clear()

        if self._process:
            try:
                self._process.terminate()
                logger.debug("gracefully stopping browser process")
                loop = asyncio.get_running_loop()
                started = loop.time()
                while self._process.poll() is None:
                    if loop.time() - started >= timeout:
                        logger.debug(
                            "browser process did not stop after %.3fs. killing it",
                            _get_elapsed(started),
                        )
                        self._process.kill()
                        logger.debug("killed browser process")
                        break
                    await asyncio.sleep(0.25)
                else:
                    logger.debug(
                        "browser process stopped after %.3fs", _get_elapsed(started)
                    )

                await asyncio.to_thread(self._process.wait)

            except ProcessLookupError:
                # ignore this well known race condition because it only means that
                # the process was not found while trying to terminate or kill it
                pass

            self._process = None
            self._process_pid = None
            self._process_stderr = None

        await self._cleanup_temporary_profile()

    async def _cleanup_temporary_profile(self) -> None:
        if not self.config or self.config.uses_custom_data_dir:
            return

        for attempt in range(5):
            try:
                shutil.rmtree(self.config.user_data_dir, ignore_errors=False)
                logger.debug(
                    "successfully removed temp profile %s" % self.config.user_data_dir
                )
            except FileNotFoundError:
                break
            except (PermissionError, OSError) as e:
                if attempt == 4:
                    logger.debug(
                        "problem removing data dir %s\nConsider checking whether it's there and remove it by hand\nerror: %s",
                        self.config.user_data_dir,
                        e,
                    )
                await asyncio.sleep(0.15)
                continue

    def __del__(self) -> None:
        pass


class CookieJar:
    def __init__(self, browser: Browser):
        self._browser = browser

    @overload
    async def get_all(
        self, requests_cookie_format: Literal[False] = False
    ) -> list[cdp.network.Cookie]: ...

    @overload
    async def get_all(
        self, requests_cookie_format: Literal[True]
    ) -> list[http.cookiejar.Cookie]: ...

    @overload
    async def get_all(
        self, requests_cookie_format: bool = False
    ) -> list[cdp.network.Cookie] | list[http.cookiejar.Cookie]: ...

    async def get_all(
        self, requests_cookie_format: bool = False
    ) -> list[cdp.network.Cookie] | list[http.cookiejar.Cookie]:
        """
        get all cookies

        :param requests_cookie_format: when True, returns python http.cookiejar.Cookie objects, compatible  with requests library and many others.
        :return:
        :rtype:

        """
        connection: Connection | None = None
        for tab_ in self._browser.tabs:
            if tab_.closed:
                continue
            connection = tab_
            break
        else:
            connection = self._browser.connection
        if not connection:
            raise RuntimeError("Browser not yet started. use await browser.start()")

        cookies = await connection.send(cdp.storage.get_cookies())
        if requests_cookie_format:
            return [_to_cookiejar_cookie(c) for c in cookies]
        return cookies

    async def set_all(self, cookies: List[cdp.network.CookieParam]) -> None:
        """
        set cookies

        :param cookies: list of cookies
        :return:
        :rtype:
        """
        connection: Connection | None = None
        for tab_ in self._browser.tabs:
            if tab_.closed:
                continue
            connection = tab_
            break
        else:
            connection = self._browser.connection
        if not connection:
            raise RuntimeError("Browser not yet started. use await browser.start()")

        await connection.send(cdp.storage.set_cookies(cookies))

    async def save(self, file: PathLike = ".session.dat", pattern: str = ".*") -> None:
        """
        save all cookies (or a subset, controlled by `pattern`) to a file to be restored later

        :param file:
        :param pattern: regex style pattern string.
               any cookie that has a  domain, key or value field which matches the pattern will be included.
               default = ".*"  (all)

               eg: the pattern "(cf|.com|nowsecure)" will include those cookies which:
                    - have a string "cf" (cloudflare)
                    - have ".com" in them, in either domain, key or value field.
                    - contain "nowsecure"
        :return:
        :rtype:
        """
        compiled_pattern = re.compile(pattern)
        save_path = pathlib.Path(file).resolve()

        cookies = await self.get_all(requests_cookie_format=False)
        included_cookies = []
        for cookie in cookies:
            for match in compiled_pattern.finditer(str(cookie.__dict__)):
                logger.debug(
                    "saved cookie for matching pattern '%s' => (%s: %s)",
                    compiled_pattern.pattern,
                    cookie.name,
                    cookie.value,
                )
                included_cookies.append(cookie)
                break
        with save_path.open("w+b") as save_file:
            pickle.dump(included_cookies, save_file)

    async def load(self, file: PathLike = ".session.dat", pattern: str = ".*") -> None:
        """
        load all cookies (or a subset, controlled by `pattern`) from a file created by :py:meth:`~save_cookies`.

        :param file:
        :param pattern: regex style pattern string.
               any cookie that has a  domain, key or value field which matches the pattern will be included.
               default = ".*"  (all)

               eg: the pattern "(cf|.com|nowsecure)" will include those cookies which:
                    - have a string "cf" (cloudflare)
                    - have ".com" in them, in either domain, key or value field.
                    - contain "nowsecure"
        :return:
        :rtype:
        """
        import re

        compiled_pattern = re.compile(pattern)
        save_path = pathlib.Path(file).resolve()
        with save_path.open("r+b") as save_file:
            cookies = pickle.load(save_file)
        included_cookies = []
        for cookie in cookies:
            for match in compiled_pattern.finditer(str(cookie.__dict__)):
                included_cookies.append(cookie)
                logger.debug(
                    "loaded cookie for matching pattern '%s' => (%s: %s)",
                    compiled_pattern.pattern,
                    cookie.name,
                    cookie.value,
                )
                break
        await self.set_all(included_cookies)

    async def clear(self) -> None:
        """
        clear current cookies

        note: this includes all open tabs/windows for this browser

        :return:
        :rtype:
        """
        connection: Connection | None = None
        for tab_ in self._browser.tabs:
            if tab_.closed:
                continue
            connection = tab_
            break
        else:
            connection = self._browser.connection
        if not connection:
            raise RuntimeError("Browser not yet started. use await browser.start()")

        await connection.send(cdp.storage.clear_cookies())


class HTTPApi:
    def __init__(self, addr: Tuple[str, int]):
        self.host, self.port = addr
        self.api = "http://%s:%d" % (self.host, self.port)
        self.headers = (
            {}
            if util.is_ip_or_localhost(self.host)
            else {"Host": f"localhost:{self.port}"}
        )

    async def get(self, endpoint: str) -> JsonValue:
        return await self._request(endpoint)

    async def post(self, endpoint: str, data: dict[str, str]) -> JsonValue:
        return await self._request(endpoint, method="POST", data=data)

    async def _request(
        self, endpoint: str, method: str = "GET", data: dict[str, str] | None = None
    ) -> JsonValue:
        url = urllib.parse.urljoin(
            self.api, f"json/{endpoint}" if endpoint else "/json"
        )
        if data and method.lower() == "get":
            raise ValueError("get requests cannot contain data")
        if not url:
            url = self.api + endpoint
        request = urllib.request.Request(url, headers=self.headers)
        request.method = method
        request.data = None
        if data:
            request.data = json.dumps(data).encode("utf-8")

        response = await asyncio.get_running_loop().run_in_executor(
            None, lambda: urllib.request.urlopen(request, timeout=10)
        )
        return cast(JsonValue, json.loads(response.read()))


def _to_cookiejar_cookie(cookie: cdp.network.Cookie) -> http.cookiejar.Cookie:
    return http.cookiejar.Cookie(
        version=0,
        name=cookie.name,
        value=cookie.value,
        port=None,
        port_specified=False,
        domain=cookie.domain,
        domain_specified=bool(cookie.domain),
        domain_initial_dot=cookie.domain.startswith("."),
        path=cookie.path,
        path_specified=bool(cookie.path),
        secure=cookie.secure,
        expires=(
            None if cookie.session or cookie.expires is None else int(cookie.expires)
        ),
        discard=cookie.session,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": ""} if cookie.http_only else {},
        rfc2109=False,
    )
