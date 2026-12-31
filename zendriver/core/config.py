import ctypes
import logging
import math
import os
import pathlib
import secrets
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from typing import Any, List, Literal, Optional, Union

__all__ = [
    "Config",
    "Screen",
    "find_executable",
    "temp_profile_dir",
    "is_root",
    "is_posix",
    "PathLike",
]

logger = logging.getLogger(__name__)
is_posix = sys.platform.startswith(("darwin", "cygwin", "linux", "linux2"))

PathLike = Union[str, pathlib.Path]
AUTO = None

BrowserType = Literal["chrome", "brave", "msedge", "auto"]


@dataclass(frozen=True)
class Screen:
    """
    The screen a headless browser reports to pages.

    In headless mode, Chrome gives the browser a virtual 800x600 screen at scale 1
    with 24-bit color, which has nothing to do with the host and is a common
    headless tell. Pass a ``Screen`` as the ``screen`` option of :class:`Config`
    or :func:`zendriver.start` to describe the screen the browser should report
    instead, for example ``Screen(1920, 1080)``.

    The screen is applied process-wide through Chrome's own headless switches
    (``--screen-info`` and ``--force-color-profile``), without any CDP emulation,
    so every page, cross-site iframe, worker and popup reports the same screen,
    and Chrome lays its window out on that screen exactly as it does when visible.

    The option only takes effect in headless mode. Chrome versions older than 142
    ignore ``--screen-info`` and keep their 800x600 screen.

    :param width: screen width in CSS pixels, as reported by ``screen.width``
    :param height: screen height in CSS pixels, as reported by ``screen.height``
    :param device_pixel_ratio: scale factor, as reported by ``window.devicePixelRatio``.
           Chrome accepts 0.5 and above
    :param color_depth: bits per pixel, as reported by ``screen.colorDepth``.
           Common values are 24 and 30 (wide gamut and HDR screens)
    :param work_area_insets: space taken by the menu bar, dock or task bar, as
           ``(top, right, bottom, left)`` in CSS pixels. It is excluded from
           ``screen.availWidth``, ``screen.availHeight`` and the window placement
    :param wide_gamut: report a Display P3 color space, so that the
           ``(color-gamut: p3)`` media query matches
    :param hdr: report an HDR screen, so that the ``(dynamic-range: high)`` media
           query matches. Implies ``wide_gamut``. On some platforms, such as Linux,
           Chrome then reports a ``color_depth`` of 24 whatever is set
    """

    width: int
    height: int
    device_pixel_ratio: float = 1.0
    color_depth: int = 24
    work_area_insets: tuple[int, int, int, int] = (0, 0, 0, 0)
    wide_gamut: bool = False
    hdr: bool = False

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("Screen width and height must be positive")
        if self.device_pixel_ratio < 0.5:
            raise ValueError("Screen device_pixel_ratio must be at least 0.5")
        if self.color_depth < 1:
            raise ValueError("Screen color_depth must be at least 1")
        if len(self.work_area_insets) != 4:
            raise ValueError(
                "Screen work_area_insets must be a (top, right, bottom, left) tuple"
            )
        top, right, bottom, left = self.work_area_insets
        if min(self.work_area_insets) < 0:
            raise ValueError("Screen work_area_insets cannot be negative")
        if top + bottom >= self.height or left + right >= self.width:
            raise ValueError("Screen work_area_insets must leave room for a work area")

    def _physical(self, css_pixels: int) -> int:
        return math.floor(css_pixels * self.device_pixel_ratio)

    def browser_args(self) -> list[str]:
        """
        The Chrome switches describing this screen, for headless mode.

        Chrome's ``--screen-info`` switch takes physical pixels, so sizes and
        insets are multiplied by the device pixel ratio and rounded down, since
        Chrome rounds them up when converting back to CSS pixels.
        """
        top, right, bottom, left = self.work_area_insets
        screen_info = [
            f"{self._physical(self.width)}x{self._physical(self.height)}",
            f"devicePixelRatio={self.device_pixel_ratio:g}",
            f"colorDepth={self.color_depth}",
        ]
        for name, inset in (
            ("workAreaTop", top),
            ("workAreaRight", right),
            ("workAreaBottom", bottom),
            ("workAreaLeft", left),
        ):
            if inset:
                screen_info.append(f"{name}={self._physical(inset)}")
        args = ["--screen-info={%s}" % " ".join(screen_info)]

        if self.hdr:
            args.append("--force-color-profile=hdr10")
        elif self.wide_gamut:
            args.append("--force-color-profile=display-p3-d65")
        return args


class Config:
    """
    Config object
    """

    def __init__(
        self,
        user_data_dir: Optional[PathLike] = AUTO,
        headless: Optional[bool] = False,
        browser_executable_path: Optional[PathLike] = AUTO,
        browser: BrowserType = "auto",
        browser_args: Optional[List[str]] = AUTO,
        sandbox: Optional[bool] = True,
        lang: Optional[str] = None,
        host: str | None = AUTO,
        port: int | None = AUTO,
        expert: bool | None = AUTO,
        browser_connection_timeout: float = 0.25,
        browser_connection_max_tries: int = 10,
        user_agent: Optional[str] = None,
        disable_webrtc: Optional[bool] = True,
        disable_webgl: Optional[bool] = False,
        screen: Optional[Screen] = None,
        **kwargs: Any,
    ):
        """
        creates a config object.
        Can be called without any arguments to generate a best-practice config, which is recommended.

        calling the object, eg :  myconfig() , will return the list of arguments which
        are provided to the browser.

        additional arguments can be added using the :py:obj:`~add_argument method`

        Instances of this class are usually not instantiated by end users.

        :param user_data_dir: the data directory to use (must be unique if using multiple browsers)
        :param headless: set to True for headless mode
        :param browser_executable_path: specify browser executable, instead of using autodetect
        :param browser: which browser to use. Can be "chrome", "brave" or "auto". Default is "auto".
        :param browser_args: forwarded to browser executable. eg : ["--some-chromeparam=somevalue", "some-other-param=someval"]
        :param sandbox: disables sandbox
        :param lang: language string to use other than the default "en-US,en;q=0.9"
        :param user_agent: custom user-agent string
        :param expert: when set to True, enabled "expert" mode.
               This conveys, the inclusion of parameters: --disable-site-isolation-trials,
               as well as some scripts and patching useful for debugging (for example, ensuring shadow-root is always in "open" mode)
        :param screen: the :class:`Screen` a headless browser should report to pages,
               instead of Chrome's 800x600 default. Ignored when not headless

        :param kwargs:
        """

        if not browser_args:
            browser_args = []

        # defer creating a temp user data dir until the browser requests it so
        # config can be used/reused as a template for multiple browser instances
        self._user_data_dir: str | None = None
        self._custom_data_dir = False
        if user_data_dir:
            self.user_data_dir = str(user_data_dir)

        if not browser_executable_path:
            browser_executable_path = find_executable(browser)

        self._browser_args = browser_args
        self.browser_executable_path = browser_executable_path
        self.headless = headless
        self.user_agent = user_agent
        self.sandbox = sandbox
        self.host = host
        self.port = port
        self.expert = expert
        self.disable_webrtc = disable_webrtc
        self.disable_webgl = disable_webgl
        self.screen = screen
        self._extensions: list[PathLike] = []

        if sandbox and is_root():
            logger.info(
                "detected root or administrator usage, auto disabling sandbox mode"
            )
            self.sandbox = False

        self.autodiscover_targets = True
        self.lang = lang

        self.browser_connection_timeout = browser_connection_timeout
        self.browser_connection_max_tries = browser_connection_max_tries

        # other keyword args will be accessible by attribute
        self.__dict__.update(kwargs)
        super().__init__()
        self._default_browser_args = [
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-service-autorun",
            "--no-default-browser-check",
            "--homepage=about:blank",
            "--no-pings",
            "--password-store=basic",
            "--disable-infobars",
            "--disable-breakpad",
            "--disable-dev-shm-usage",
            "--disable-features=IsolateOrigins,DisableLoadExtensionCommandLineSwitch,site-per-process",
            "--disable-session-crashed-bubble",
            "--disable-search-engine-choice-screen",
        ]

    @property
    def browser_args(self) -> List[str]:
        return sorted(self._default_browser_args + self._browser_args)

    @property
    def user_data_dir(self) -> str:
        """
        Get the user data dir or lazily create a new one if unset.

        Returns:
            str: User data directory (used for Chrome profile)
        """
        if not self._user_data_dir:
            self._user_data_dir = temp_profile_dir()
            self._custom_data_dir = False

        return self._user_data_dir

    @user_data_dir.setter
    def user_data_dir(self, path: PathLike) -> None:
        if path:
            self._user_data_dir = str(path)
            self._custom_data_dir = True
        else:
            self._user_data_dir = None
            self._custom_data_dir = False

    @property
    def uses_custom_data_dir(self) -> bool:
        return self._custom_data_dir

    def add_extension(self, extension_path: PathLike) -> None:
        """
        adds an extension to load, you could point extension_path
        to a folder (containing the manifest), or extension file (crx)

        :param extension_path:
        :return:
        :rtype:
        """
        path = pathlib.Path(extension_path)

        if not path.exists():
            raise FileNotFoundError("could not find anything here: %s" % str(path))

        if path.is_file():
            tf = tempfile.mkdtemp(prefix="extension_", suffix=secrets.token_hex(4))
            with zipfile.ZipFile(path, "r") as z:
                z.extractall(tf)
                self._extensions.append(tf)

        elif path.is_dir():
            for item in path.rglob("manifest.*"):
                path = item.parent
            self._extensions.append(path.resolve())

    @property
    def extensions(self) -> list[str]:
        return [str(path) for path in self._extensions]

    # def __getattr__(self, item):
    #     if item not in self.__dict__:

    def __call__(self) -> list[str]:
        # the host and port will be added when starting
        # the browser, as by the time it starts, the port
        # is probably already taken
        args = self._default_browser_args.copy()

        args += ["--user-data-dir=%s" % self.user_data_dir]
        args += ["--disable-session-crashed-bubble"]
        if self.expert:
            args += ["--disable-site-isolation-trials"]
        if self._browser_args:
            args.extend([arg for arg in self._browser_args if arg not in args])
        if self.headless:
            args.append("--headless=new")
            if self.screen:
                args.extend(self.screen.browser_args())
        if self.user_agent:
            args.append(f"--user-agent={self.user_agent}")
        if self.lang:
            args.append(f"--lang={self.lang}")
        if not self.sandbox:
            args.append("--no-sandbox")
        if self.host:
            args.append("--remote-debugging-host=%s" % self.host)
        if self.port:
            args.append("--remote-debugging-port=%s" % self.port)
        if self.disable_webrtc:
            args += [
                "--webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--force-webrtc-ip-handling-policy",
            ]
        if self.disable_webgl:
            args += ["--disable-webgl", "--disable-webgl2"]
        if self._extensions:
            args.append("--enable-unsafe-extension-debugging")
            args.append("--load-extension=%s" % ",".join(self.extensions))

        return merge_disable_features_args(args)

    def add_argument(self, arg: str) -> None:
        if any(
            x in arg.lower()
            for x in [
                "headless",
                "data-dir",
                "data_dir",
                "no-sandbox",
                "no_sandbox",
                "lang",
            ]
        ):
            raise ValueError(
                '"%s" not allowed. please use one of the attributes of the Config object to set it'
                % arg
            )
        self._browser_args.append(arg)

    def __repr__(self) -> str:
        s = f"{self.__class__.__name__}"
        for k, v in ({**self.__dict__, **self.__class__.__dict__}).items():
            if k[0] == "_":
                continue
            if not v:
                continue
            if isinstance(v, property):
                v = getattr(self, k)
            if callable(v):
                continue
            s += f"\n\t{k} = {v}"
        return s

    #     d = self.__dict__.copy()
    #     d.pop("browser_args")
    #     d["browser_args"] = self()
    #     return d


def merge_disable_features_args(args: list[str]) -> list[str]:
    """Chrome only uses the last --disable-features switch, so combine all of them into one."""
    prefix = "--disable-features="
    features: list[str] = []
    other_args: list[str] = []
    for arg in args:
        if arg.startswith(prefix):
            for feature in arg.removeprefix(prefix).split(","):
                if feature and feature not in features:
                    features.append(feature)
        else:
            other_args.append(arg)
    if features:
        other_args.append(prefix + ",".join(features))
    return other_args


def is_root() -> bool:
    """
    helper function to determine if user trying to launch chrome
    as root (or as administrator on windows), which needs the sandbox disabled
    :return:
    :rtype:
    """
    if sys.platform == "win32":
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    else:
        return os.getuid() == 0


def temp_profile_dir() -> str:
    """generate a temp dir (path)"""
    path = os.path.normpath(tempfile.mkdtemp(prefix="uc_"))
    return path


def find_binary(candidates: list[str]) -> str | None:
    rv: list[str] = []
    for candidate in candidates:
        if os.path.exists(candidate) and os.access(candidate, os.X_OK):
            logger.debug("%s is a valid candidate... " % candidate)
            rv.append(candidate)
        else:
            logger.debug(
                "%s is not a valid candidate because don't exist or not executable "
                % candidate
            )

    winner: str | None = None
    if rv and len(rv) > 1:
        # assuming the shortest path wins
        winner = min(rv, key=lambda x: len(x))

    elif len(rv) == 1:
        winner = rv[0]

    return winner


def find_executable(browser: BrowserType = "auto") -> PathLike:
    """
    Finds the executable for the specified browser and returns its disk path.
    :param browser: The browser to find. Can be "chrome", "brave", "msedge" or "auto".

    :return: The path to the browser executable.
    """
    browsers_to_try = []
    if browser == "auto":
        browsers_to_try = ["chrome", "brave", "msedge"]
    elif browser in ["chrome", "brave", "msedge"]:
        browsers_to_try = [browser]
    else:
        raise ValueError("browser must be 'chrome', 'brave', 'msedge' or 'auto'")

    for browser_name in browsers_to_try:
        candidates = []
        if browser_name == "chrome":
            if is_posix:
                for item in os.environ["PATH"].split(os.pathsep):
                    for subitem in (
                        "google-chrome",
                        "chromium",
                        "chromium-browser",
                        "ungoogled-chromium-browser",
                        "ungoogled-chromium",
                        "chrome",
                        "google-chrome-stable",
                    ):
                        candidates.append(os.sep.join((item, subitem)))
                if "darwin" in sys.platform:
                    candidates += [
                        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                        "/Applications/Chromium.app/Contents/MacOS/Chromium",
                    ]
            else:
                for item2 in map(
                    os.environ.get,
                    (
                        "PROGRAMFILES",
                        "PROGRAMFILES(X86)",
                        "LOCALAPPDATA",
                        "PROGRAMW6432",
                    ),
                ):
                    if item2 is not None:
                        for subitem in (
                            "Google/Chrome/Application",
                            "Google/Chrome Beta/Application",
                            "Google/Chrome Canary/Application",
                            "Google/Chrome SxS/Application",
                        ):
                            candidates.append(
                                os.sep.join((item2, subitem, "chrome.exe"))
                            )
        elif browser_name == "msedge":
            if is_posix:
                # Wrappers in PATH may respect user flags, e.g.
                for item in os.environ["PATH"].split(os.pathsep):
                    for subitem in (
                        "microsoft-edge-stable",
                        "microsoft-edge-beta",
                        "microsoft-edge-canary",
                        "microsoft-edge",
                        "msedge",
                    ):
                        candidates.append(os.sep.join((item, subitem)))

                match sys.platform:
                    case "linux":
                        # Pick the wrapper scripts first to solve problems
                        candidates += [
                            "/opt/microsoft/msedge/microsoft-edge",
                            "/opt/microsoft/msedge/msedge",
                            "/opt/microsoft/msedge-beta/microsoft-edge-beta",
                            "/opt/microsoft/msedge-beta/msedge",
                            "/opt/microsoft/msedge-dev/microsoft-edge-dev",
                            "/opt/microsoft/msedge-dev/msedge",
                            "/opt/microsoft/msedge-canary/microsoft-edge-canary",
                            "/opt/microsoft/msedge-canary/msedge",
                        ]
                    case "darwin":
                        candidates += [
                            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                            "/Applications/Microsoft Edge Beta.app/Contents/MacOS/Microsoft Edge Beta",
                            "/Applications/Microsoft Edge Dev.app/Contents/MacOS/Microsoft Edge Dev",
                            "/Applications/Microsoft Edge Canary.app/Contents/MacOS/Microsoft Edge Canary",
                        ]
            else:
                for item2 in map(
                    os.environ.get,
                    (
                        "PROGRAMFILES",
                        "PROGRAMFILES(X86)",
                        "LOCALAPPDATA",
                        "PROGRAMW6432",
                    ),
                ):
                    if item2 is not None:
                        for subitem in ("Microsoft/Edge/Application",):
                            candidates.append(
                                os.sep.join((item2, subitem, "msedge.exe"))
                            )
        elif browser_name == "brave":
            if is_posix:
                for item in os.environ["PATH"].split(os.pathsep):
                    for subitem in (
                        "brave-browser",
                        "brave",
                    ):
                        candidates.append(os.sep.join((item, subitem)))
                if "darwin" in sys.platform:
                    candidates.append(
                        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"
                    )
            else:
                for item2 in map(
                    os.environ.get,
                    ("PROGRAMFILES", "PROGRAMFILES(X86)"),
                ):
                    if item2 is not None:
                        for subitem in ("BraveSoftware/Brave-Browser/Application",):
                            candidates.append(
                                os.sep.join((item2, subitem, "brave.exe"))
                            )
        winner = find_binary(candidates)
        if winner:
            return os.path.normpath(winner)

    raise FileNotFoundError(
        "could not find a valid browser binary. please make sure it is installed "
        "or use the keyword argument 'browser_executable_path=/path/to/your/browser' "
    )
