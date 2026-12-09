import asyncio
import gc
import http.cookiejar
import http.server
import logging
import pathlib
import pickle
import socket
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import psutil
import pytest
from psutil import Process
from pytest_mock import MockerFixture

import zendriver as zd
from tests.conftest import CreateBrowser
from tests.sample_data import sample_file
from zendriver import cdp
from zendriver.core import util
from zendriver.core.browser import HTTPApi
from zendriver.core.connection import ProtocolException, _get_connect_address

logger = logging.getLogger(__name__)

# these tests exercise the browser lifecycle (e.g. stopping it)
pytestmark = pytest.mark.fresh_browser


async def test_connection_error_raises_exception_and_logs_stderr(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = zd.Config(
        browser_executable_path=sys.executable,
        browser_connection_max_tries=1,
        browser_connection_timeout=0.05,
    )
    with caplog.at_level("INFO"):
        with pytest.raises(Exception, match="Failed to connect to browser"):
            await zd.start(config)
    assert "Browser stderr:" in caplog.text
    assert "No output from browser" not in caplog.text


def start_python_process(script: str) -> subprocess.Popen[bytes]:
    return util._start_process(
        sys.executable, ["-c", script], is_posix=sys.platform != "win32"
    )


async def stop_python_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.kill()
    await asyncio.to_thread(process.wait)


async def test_process_stderr_keeps_end_of_large_output_without_blocking() -> None:
    script = (
        "import sys; "
        "chunk = 'x' * (1024 * 1024); "
        "sys.stdout.write(chunk); sys.stdout.flush(); "
        "sys.stderr.write(chunk + 'last line'); sys.stderr.flush()"
    )
    process = start_python_process(script)
    assert process.stderr is not None
    stderr = util._ProcessStderr(process.stderr, logger)
    try:
        returncode = await asyncio.to_thread(process.wait, 5)
        captured = await stderr.get_text(timeout=5)
        stderr.stop_buffering()
        after_stop = await stderr.get_text()
    finally:
        await stop_python_process(process)

    assert returncode == 0
    assert len(captured) == 2**16
    assert captured.endswith("last line")
    assert after_stop == ""


async def test_process_stderr_returns_output_from_running_process() -> None:
    script = (
        "import sys, time; "
        "sys.stderr.write('fatal startup error\\n'); "
        "sys.stderr.flush(); "
        "time.sleep(30)"
    )
    process = start_python_process(script)
    assert process.stderr is not None
    stderr = util._ProcessStderr(process.stderr, logger)
    try:
        text = ""
        for _ in range(50):
            text = await stderr.get_text(timeout=0.05)
            if text:
                break
        assert process.poll() is None
        assert "fatal startup error" in text
    finally:
        await stop_python_process(process)


async def test_process_stderr_logs_each_line_at_debug_after_buffering_stops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    script = (
        "import sys, time; "
        "time.sleep(0.15); "
        "sys.stderr.write('first warning\\nsecond '); sys.stderr.flush(); "
        "time.sleep(0.05); "
        "sys.stderr.write('warning\\n'); sys.stderr.flush()"
    )
    with caplog.at_level("DEBUG", logger=__name__):
        process = start_python_process(script)
        assert process.stderr is not None
        stderr = util._ProcessStderr(process.stderr, logger)
        stderr.stop_buffering()
        try:
            returncode = await asyncio.to_thread(process.wait, 5)
            await stderr.get_text(timeout=5)
        finally:
            await stop_python_process(process)

    messages = [
        record.getMessage() for record in caplog.records if record.name == __name__
    ]
    assert returncode == 0
    assert messages == [
        "Browser stderr: first warning",
        "Browser stderr: second warning",
    ]


async def test_get_content_gets_html_content(browser: zd.Browser) -> None:
    page = await browser.get(sample_file("groceries.html"))
    content = await page.get_content()
    assert content.lower().startswith("<!doctype html>")


async def test_update_target_sets_target_title(browser: zd.Browser) -> None:
    page = await browser.get(sample_file("groceries.html"))
    await page.wait_for_ready_state("complete")
    await page.update_target()
    assert page.target
    assert page.target.title == "Grocery List"


async def test_browser_stop_can_be_called_on_a_closed_connection(
    browser: zd.Browser,
) -> None:
    await browser.get(sample_file("groceries.html"))

    assert browser.connection is not None
    assert not browser.connection.closed

    await browser.connection.aclose()

    assert browser.connection.closed

    await browser.stop()
    assert browser.stopped


async def test_browser_stop_can_be_called_multiple_times(browser: zd.Browser) -> None:
    await browser.get(sample_file("groceries.html"))

    await browser.stop()
    assert browser.stopped

    await browser.stop()
    assert browser.stopped


async def test_browser_stop_exits_gracefully_without_kill(
    browser: zd.Browser, mocker: MockerFixture
) -> None:
    assert browser._process is not None
    kill = mocker.spy(browser._process, "kill")

    await browser.stop(timeout=30)

    assert browser.stopped
    kill.assert_not_called()


async def test_browser_is_garbage_collected_after_stop(
    create_browser: type[CreateBrowser], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    browser = await zd.start(create_browser().config)
    await browser.get(sample_file("groceries.html"))
    await browser.stop()

    browser_ref = weakref.ref(browser)
    del browser
    gc.collect()

    assert browser_ref() is None


async def test_browser_stopped_is_true_after_calling_stop(browser: zd.Browser) -> None:
    await browser.get(sample_file("groceries.html"))
    await browser.stop()
    assert browser.stopped


async def test_browser_stopped_is_true_when_stopped_externally(
    browser: zd.Browser,
) -> None:
    await browser.get(sample_file("groceries.html"))
    assert not browser.stopped
    process = browser._process
    process_id = browser._process_pid

    # Check that we got the browser process info.
    assert process
    assert process_id

    psproc = Process(process_id)

    if browser.connection:
        # Stop the browser without using browser.stop() function to emulate a headful browser being closed by the user."
        await browser.connection.send(cdp.browser.close())
        await browser.connection.aclose()

    wait_attempts = 100
    wait_timeout = 0.2

    # "Wait up to {wait_timeout * wait_attempts} seconds for the process to terminate"
    for _ in range(wait_attempts):
        if not psproc.is_running():
            break
        try:
            psproc.wait(wait_timeout)
        except (TimeoutError, subprocess.TimeoutExpired, psutil.TimeoutExpired):
            # So many different exceptions... Why lib authors, why?
            continue

    assert not psproc.is_running()
    assert browser.stopped

    await browser.stop()


async def test_cookies_save_writes_only_the_cookies_matching_the_pattern(
    browser: zd.Browser,
    tmp_path: pathlib.Path,
) -> None:
    await browser.cookies.set_all(
        [
            cdp.network.CookieParam(
                name="wanted", value="nowsecure", domain="example.com", path="/"
            ),
            cdp.network.CookieParam(
                name="ignored", value="somethingelse", domain="example.com", path="/"
            ),
        ]
    )

    save_file = tmp_path / "cookies.dat"
    await browser.cookies.save(save_file, pattern="nowsecure")

    with save_file.open("rb") as f:
        saved = pickle.load(f)

    assert [cookie.name for cookie in saved] == ["wanted"]


async def test_cookies_save_and_load_round_trip(
    browser: zd.Browser,
    tmp_path: pathlib.Path,
) -> None:
    await browser.cookies.set_all(
        [
            cdp.network.CookieParam(
                name="kept", value="yes", domain="example.com", path="/"
            )
        ]
    )

    save_file = tmp_path / "cookies.dat"
    await browser.cookies.save(save_file)

    await browser.cookies.clear()
    assert await browser.cookies.get_all() == []

    await browser.cookies.load(save_file)

    restored = {cookie.name: cookie.value for cookie in await browser.cookies.get_all()}
    assert restored.get("kept") == "yes"


async def test_cookies_get_all_in_requests_cookie_format(
    browser: zd.Browser,
) -> None:
    await browser.cookies.set_all(
        [
            cdp.network.CookieParam(
                name="session_cookie",
                value="yes",
                domain="example.com",
                path="/",
                http_only=True,
            ),
            cdp.network.CookieParam(
                name="persistent_cookie",
                value="yes",
                domain="example.com",
                path="/",
                expires=cdp.network.TimeSinceEpoch(4102444800),
            ),
        ]
    )

    cookies = {
        cookie.name: cookie
        for cookie in await browser.cookies.get_all(requests_cookie_format=True)
    }

    session_cookie = cookies["session_cookie"]
    assert isinstance(session_cookie, http.cookiejar.Cookie)
    assert session_cookie.expires is None
    assert not session_cookie.is_expired()
    assert session_cookie.has_nonstandard_attr("HttpOnly")
    assert cookies["persistent_cookie"].expires is not None
    assert not cookies["persistent_cookie"].is_expired()
    assert not cookies["persistent_cookie"].has_nonstandard_attr("HttpOnly")


async def test_browser_starts_with_lang_option(
    create_browser: type[CreateBrowser],
) -> None:
    """Setting `lang` used to raise ValueError from Browser.start (#262)."""
    async with create_browser(lang="de-DE") as browser:
        assert "--lang=de-DE" in browser.config()
        page = await browser.get("about:blank")
        assert await page.evaluate("1 + 1") == 2


async def test_headless_browser_reports_configured_screen(
    create_browser: type[CreateBrowser],
) -> None:
    """Headless Chrome reports an 800x600 screen unless told otherwise (#294)."""
    screen = zd.Screen(
        1512,
        982,
        device_pixel_ratio=2,
        color_depth=30,
        work_area_insets=(33, 0, 0, 0),
        wide_gamut=True,
    )
    async with create_browser(headless=True, screen=screen) as browser:
        page = await browser.get("about:blank")
        reported = await page.evaluate(
            """({
                width: screen.width,
                height: screen.height,
                availWidth: screen.availWidth,
                availHeight: screen.availHeight,
                availTop: screen.availTop,
                colorDepth: screen.colorDepth,
                devicePixelRatio: window.devicePixelRatio,
                wideGamut: matchMedia('(color-gamut: p3)').matches,
                hdr: matchMedia('(dynamic-range: high)').matches,
            })"""
        )

    assert reported == {
        "width": 1512,
        "height": 982,
        "availWidth": 1512,
        "availHeight": 949,
        "availTop": 33,
        "colorDepth": 30,
        "devicePixelRatio": 2,
        "wideGamut": True,
        "hdr": False,
    }


async def test_headless_browser_reports_hdr_screen(
    create_browser: type[CreateBrowser],
) -> None:
    async with create_browser(
        headless=True, screen=zd.Screen(1920, 1080, hdr=True)
    ) as browser:
        page = await browser.get("about:blank")
        reported = await page.evaluate(
            """({
                wideGamut: matchMedia('(color-gamut: p3)').matches,
                hdr: matchMedia('(dynamic-range: high)').matches,
            })"""
        )

    assert reported == {"wideGamut": True, "hdr": True}


async def test_headless_browser_reports_exact_screen_with_fractional_scale(
    create_browser: type[CreateBrowser],
) -> None:
    screen = zd.Screen(
        1365, 768, device_pixel_ratio=1.5, work_area_insets=(24, 0, 0, 0)
    )
    async with create_browser(headless=True, screen=screen) as browser:
        page = await browser.get("about:blank")
        reported = await page.evaluate(
            "[screen.width, screen.height, screen.availHeight, screen.availTop]"
        )

    assert reported == [1365, 768, 744, 24]


async def test_iframe_target_can_be_connected_to(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    """Connecting to iframe targets used to fail with a 404 (#275)."""
    await browser.get(cross_site_iframe_url)

    iframe_target = None
    for _ in range(50):
        iframe_target = next(
            (
                t
                for t in browser.targets
                if isinstance(t, zd.Tab) and t.type_ == "iframe"
            ),
            None,
        )
        if iframe_target is not None:
            break
        await asyncio.sleep(0.1)

    assert iframe_target is not None, "no iframe target was discovered"
    assert iframe_target.websocket_url.endswith(
        f"/devtools/page/{iframe_target.target_id}"
    )

    await iframe_target.select("#child")
    text = await iframe_target.evaluate("document.getElementById('child').innerText")
    assert text == "hello from iframe"


async def test_start_waits_for_initial_tab(
    create_browser: type[CreateBrowser], mocker: MockerFixture, headless: bool
) -> None:
    get_targets = zd.Browser._get_targets
    calls = 0

    async def get_targets_without_initial_tab(
        self: zd.Browser,
    ) -> list[cdp.target.TargetInfo]:
        nonlocal calls
        calls += 1
        targets = await get_targets(self)
        return targets if calls > 1 else [t for t in targets if t.type_ != "page"]

    mocker.patch.object(zd.Browser, "_get_targets", get_targets_without_initial_tab)
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = False
    async with browser_context as browser:
        assert len(browser.tabs) == 1


async def test_pending_commands_fail_when_browser_process_dies(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    assert browser.connection is not None
    assert browser._process_pid is not None

    process = Process(browser._process_pid)
    process.suspend()
    browser_command = asyncio.create_task(
        browser.connection.send(cdp.browser.get_version())
    )
    tab_command = asyncio.create_task(tab.send(cdp.page.get_frame_tree()))
    await asyncio.sleep(0.5)
    assert not browser_command.done()
    assert not tab_command.done()

    process.kill()
    results = await asyncio.wait_for(
        asyncio.gather(browser_command, tab_command, return_exceptions=True),
        timeout=10,
    )

    assert all(isinstance(result, Exception) for result in results)


async def test_pending_commands_fail_when_connection_is_closed(
    browser: zd.Browser,
) -> None:
    await browser.get(sample_file("groceries.html"))
    assert browser.connection is not None
    assert browser._process_pid is not None

    process = Process(browser._process_pid)
    process.suspend()
    try:
        browser_command = asyncio.create_task(
            browser.connection.send(cdp.browser.get_version())
        )
        await asyncio.sleep(0.5)
        assert not browser_command.done()

        await browser.connection.aclose()

        with pytest.raises(ProtocolException):
            await asyncio.wait_for(browser_command, timeout=10)
    finally:
        process.resume()


async def test_send_timeout_when_browser_does_not_respond(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    assert browser.connection is not None
    assert browser._process_pid is not None

    browser_pending = set(browser.connection.mapper)
    tab_pending = set(tab.mapper)
    process = Process(browser._process_pid)
    process.suspend()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await browser.connection.send(cdp.browser.get_version(), timeout=0.5)
        with pytest.raises(asyncio.TimeoutError):
            await tab.send(cdp.page.get_frame_tree(), timeout=0.5)
        assert set(browser.connection.mapper) <= browser_pending
        assert set(tab.mapper) <= tab_pending
    finally:
        process.resume()

    _, product, *_ = await asyncio.wait_for(
        browser.connection.send(cdp.browser.get_version()), timeout=10
    )
    frame_tree = await asyncio.wait_for(tab.send(cdp.page.get_frame_tree()), timeout=10)
    assert product
    assert frame_tree.frame.url == sample_file("groceries.html")


async def test_get_tab_matches_url_and_title(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")

    assert await browser.get_tab("groceries.html") is tab
    assert await browser.get_tab("grocery list") is tab
    assert await browser.get_tab("does-not-exist") is None


@pytest.fixture
def navigation_edge_case_url() -> Iterator[str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/204":
                self.send_response(204)
                self.end_headers()
                return
            if self.path == "/download":
                body = b"hello"
                self.send_response(200)
                self.send_header("Content-Disposition", "attachment; filename=test.txt")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/redirect":
                time.sleep(0.1)
                self.send_response(302)
                self.send_header("Location", "/redirected")
                self.end_headers()
                return
            if self.path == "/partial":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<html><head><title>Partial</title></head>")
                self.wfile.flush()
                time.sleep(1)
                self.wfile.write(b"<body><h1>Partial</h1></body></html>")
                return
            if self.path == "/js-redirect":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    b"<html><head><script>"
                    b"setTimeout(() => location.replace('/partial'), 500);"
                    b"</script>"
                )
                self.wfile.flush()
                time.sleep(3)
                self.wfile.write(b"</head><body><h1>Old</h1></body></html>")
                return
            if self.path == "/slow":
                time.sleep(0.25)
            if self.path == "/pushstate":
                body = (
                    b"<html><head><title>PS</title>"
                    b"<script>history.pushState({}, '', '/pushed');</script>"
                    b"</head><body><h1>PS</h1></body></html>"
                )
            elif self.path == "/redirected":
                body = (
                    b"<html><head><title>Redirected</title></head>"
                    b"<body><h1>Redirected</h1></body></html>"
                )
            else:
                body = b"<html><head><title>Page</title></head><body><h1>OK</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            logger.debug(format, *args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


async def test_tab_close_with_autodiscover_targets_disabled(
    create_browser: type[CreateBrowser], headless: bool
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = False
    async with browser_context as browser:
        assert browser.connection is not None
        target_id = await browser.connection.send(
            cdp.target.create_target("about:blank")
        )
        new_tab = await browser._get_tab(target_id)
        open_tabs = len(browser.tabs)

        await asyncio.wait_for(new_tab.close(), timeout=15)
        assert len(browser.tabs) == open_tabs - 1
        assert new_tab not in browser.tabs


async def test_browser_get_with_autodiscover_targets_disabled(
    create_browser: type[CreateBrowser], headless: bool, navigation_edge_case_url: str
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = False
    async with browser_context as browser:
        page_url = f"{navigation_edge_case_url}/page"
        tab = await asyncio.wait_for(browser.get(page_url), timeout=15)
        assert tab.url == page_url
        await tab.wait_for_ready_state("complete")
        assert await tab.evaluate("document.querySelector('h1').innerText") == "OK"

        fragment_tab = await asyncio.wait_for(
            browser.get(f"{page_url}#section"), timeout=15
        )
        assert fragment_tab is tab
        assert tab.url == f"{page_url}#section"

        new_tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/slow", new_tab=True), timeout=15
        )
        assert new_tab is not tab
        assert new_tab.url == f"{navigation_edge_case_url}/slow"
        await new_tab.wait_for_ready_state("complete")
        assert await new_tab.evaluate("document.querySelector('h1').innerText") == "OK"

        blank_tab = await asyncio.wait_for(
            browser.get("about:blank", new_tab=True), timeout=15
        )
        assert blank_tab is not new_tab

        for extra in (blank_tab, new_tab):
            await asyncio.wait_for(extra.close(), timeout=15)
            assert extra not in browser.tabs


@pytest.mark.parametrize("autodiscover", [True, False])
async def test_browser_get_new_tab_preserves_history_with_push_state(
    create_browser: type[CreateBrowser],
    headless: bool,
    navigation_edge_case_url: str,
    autodiscover: bool,
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = autodiscover
    async with browser_context as browser:
        tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/pushstate", new_tab=True),
            timeout=15,
        )
        await tab.wait_for_ready_state("complete", timeout=5)
        assert await tab.evaluate("location.pathname") == "/pushed"
        current, entries = await tab.send(cdp.page.get_navigation_history())
        expected_urls = ["about:blank"] if headless else []
        expected_urls += [
            f"{navigation_edge_case_url}/pushstate",
            f"{navigation_edge_case_url}/pushed",
        ]
        assert [entry.url for entry in entries] == expected_urls
        assert current == len(expected_urls) - 1


@pytest.mark.parametrize("autodiscover", [True, False])
async def test_browser_get_redirect_and_new_window(
    create_browser: type[CreateBrowser],
    headless: bool,
    navigation_edge_case_url: str,
    autodiscover: bool,
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = autodiscover
    async with browser_context as browser:
        redirected_url = f"{navigation_edge_case_url}/redirected"
        tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/redirect"), timeout=15
        )
        await tab.wait_for_ready_state("complete")
        assert tab.url == redirected_url
        assert (
            await tab.evaluate("document.querySelector('h1').innerText") == "Redirected"
        )

        new_tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/redirect", new_tab=True),
            timeout=15,
        )
        await new_tab.wait_for_ready_state("complete")
        assert new_tab is not tab
        assert new_tab.url == redirected_url

        new_window_tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/redirect", new_window=True),
            timeout=15,
        )
        await new_window_tab.wait_for_ready_state("complete")
        assert new_window_tab not in (tab, new_tab)
        assert new_window_tab.url == redirected_url
        tab_window_id, _ = await tab.get_window()
        new_window_id, _ = await new_window_tab.get_window()
        assert new_window_id != tab_window_id


@pytest.mark.parametrize("autodiscover", [True, False])
async def test_browser_get_waits_for_dom_content_loaded(
    create_browser: type[CreateBrowser],
    headless: bool,
    navigation_edge_case_url: str,
    autodiscover: bool,
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = autodiscover
    async with browser_context as browser:
        url = f"{navigation_edge_case_url}/partial"
        tab = await asyncio.wait_for(browser.get(url), timeout=15)
        assert await tab.evaluate("document.body !== null")

        new_tab = await asyncio.wait_for(browser.get(url, new_tab=True), timeout=15)
        assert await new_tab.evaluate("document.body !== null")


@pytest.mark.parametrize("autodiscover", [True, False])
async def test_browser_get_waits_for_dom_content_loaded_after_js_redirect(
    create_browser: type[CreateBrowser],
    headless: bool,
    navigation_edge_case_url: str,
    autodiscover: bool,
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = autodiscover
    async with browser_context as browser:
        tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/js-redirect"), timeout=15
        )

        assert tab.url == f"{navigation_edge_case_url}/partial"
        assert await tab.evaluate("document.body !== null")


@pytest.mark.parametrize("autodiscover", [True, False])
async def test_browser_get_new_tab_raises_when_target_closes_during_open(
    create_browser: type[CreateBrowser],
    headless: bool,
    navigation_edge_case_url: str,
    autodiscover: bool,
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = autodiscover
    async with browser_context as browser:
        assert browser.connection is not None
        await browser.connection.send(cdp.browser.set_download_behavior("deny"))
        initial_tabs = len(browser.tabs)
        with pytest.raises(RuntimeError, match="closed before navigation completed"):
            await asyncio.wait_for(
                browser.get(f"{navigation_edge_case_url}/download", new_tab=True),
                timeout=15,
            )
        assert len(browser.tabs) == initial_tabs


async def test_browser_get_does_not_hang_on_aborted_or_download_navigations(
    browser: zd.Browser, navigation_edge_case_url: str, tmp_path: pathlib.Path
) -> None:
    assert browser.connection is not None
    await browser.connection.send(
        cdp.browser.set_download_behavior("allow", download_path=str(tmp_path))
    )
    tab = await asyncio.wait_for(
        browser.get(f"{navigation_edge_case_url}/page"), timeout=15
    )
    await tab.wait_for_ready_state("complete")
    assert await tab.evaluate("document.querySelector('h1').innerText") == "OK"

    # neither of these commits a document, so TargetInfoChanged never fires for them
    for path in ("/204", "/download"):
        await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}{path}"),
            timeout=15,
        )


async def test_browser_get_same_document_navigation_updates_url(
    browser: zd.Browser, navigation_edge_case_url: str
) -> None:
    await browser.get(f"{navigation_edge_case_url}/page")

    tab = await asyncio.wait_for(
        browser.get(f"{navigation_edge_case_url}/page#section"), timeout=15
    )

    assert tab.url == f"{navigation_edge_case_url}/page#section"


@pytest.mark.parametrize(
    "host, expected",
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("192.168.1.10", True),
        ("localhost", True),
        ("LOCALHOST.", True),
        ("chrome.localhost", True),
        ("host.docker.internal", False),
        ("chrome", False),
        ("notlocalhost", False),
    ],
)
def test_is_ip_or_localhost(host: str, expected: bool) -> None:
    assert util.is_ip_or_localhost(host) is expected


@pytest.mark.parametrize(
    "reported_url",
    [
        "ws://localhost/devtools/browser/abc",
        "ws://127.0.0.1:9222/devtools/browser/abc",
        "ws://host.docker.internal:9222/devtools/browser/abc",
    ],
)
async def test_websocket_url_uses_configured_host_and_port(reported_url: str) -> None:
    browser = zd.Browser(zd.Config(host="host.docker.internal", port=9222))
    browser.info = zd.ContraDict({"webSocketDebuggerUrl": reported_url}, silent=True)

    assert (
        browser.websocket_url == "ws://host.docker.internal:9222/devtools/browser/abc"
    )


@pytest.mark.parametrize(
    "host, expected_host_header",
    [
        ("127.0.0.1", "127.0.0.1:9222"),
        ("localhost", "localhost:9222"),
        ("host.docker.internal", "localhost:9222"),
    ],
)
async def test_http_api_sends_host_header_accepted_by_chrome(
    mocker: MockerFixture, host: str, expected_host_header: str
) -> None:
    urlopen = mocker.patch(
        "urllib.request.urlopen",
        return_value=MagicMock(read=MagicMock(return_value=b"{}")),
    )

    await HTTPApi((host, 9222)).get("version")

    request = urlopen.call_args.args[0]
    assert request.full_url == f"http://{host}:9222/json/version"
    assert (request.get_header("Host") or request.host) == expected_host_header


@pytest.mark.parametrize(
    "websocket_url, expected",
    [
        (
            "ws://127.0.0.1:9222/devtools/browser/abc",
            ("ws://127.0.0.1:9222/devtools/browser/abc", {}),
        ),
        (
            "ws://localhost:9222/devtools/page/abc",
            ("ws://localhost:9222/devtools/page/abc", {}),
        ),
        (
            "ws://host.docker.internal:9222/devtools/browser/abc",
            (
                "ws://localhost:9222/devtools/browser/abc",
                {"host": "host.docker.internal", "port": 9222},
            ),
        ),
    ],
)
def test_get_connect_address(
    websocket_url: str, expected: tuple[str, dict[str, Any]]
) -> None:
    assert _get_connect_address(websocket_url) == expected


async def test_start_connects_to_existing_browser_by_host_name(
    browser: zd.Browser, mocker: MockerFixture
) -> None:
    getaddrinfo = socket.getaddrinfo

    def resolve_test_host(host: str, *args: Any, **kwargs: Any) -> Any:
        return getaddrinfo(
            "127.0.0.1" if host == "devtools.test" else host, *args, **kwargs
        )

    mocker.patch("socket.getaddrinfo", side_effect=resolve_test_host)
    port = browser.config.port
    remote = await zd.start(zd.Config(host="devtools.test", port=port))

    assert remote.websocket_url.startswith(f"ws://devtools.test:{port}/devtools/")
    tab = await remote.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    assert await tab.evaluate("document.title") == "Grocery List"
    await remote.stop()


async def test_add_extension_loads_extension(
    create_browser: type[CreateBrowser], headless: bool
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.add_extension(
        pathlib.Path(__file__).parents[1] / "sample_data" / "extension"
    )
    async with browser_context as browser:
        tab = await browser.get(sample_file("groceries.html"))
        await tab.wait_for_ready_state("complete")
        assert (
            await tab.evaluate("document.documentElement.dataset.zendriverExtension")
            == "loaded"
        )
