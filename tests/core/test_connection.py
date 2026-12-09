import asyncio
import json
from collections.abc import AsyncIterator, Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import zendriver as zd
from zendriver import cdp
from zendriver.core.connection import ProtocolException

VERSION = {
    "protocolVersion": "1.3",
    "product": "Chrome/130.0.0.0",
    "revision": "@abc",
    "userAgent": "Mozilla/5.0",
    "jsVersion": "13.0",
}


class FakeChrome:
    def __init__(self, connection: zd.Connection):
        self.connection = connection
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        websocket = MagicMock()
        websocket.send = AsyncMock(
            side_effect=lambda message: self.sent.put_nowait(json.loads(message))
        )
        connection.websocket = websocket
        connection._inbox = self.inbox

    async def get_command(self) -> dict[str, Any]:
        return await asyncio.wait_for(self.sent.get(), timeout=5)

    def send_response(self, command: dict[str, Any]) -> None:
        self.inbox.put_nowait({"id": command["id"], "result": VERSION})


@pytest.fixture
async def chrome() -> AsyncIterator[FakeChrome]:
    connection = zd.Connection("ws://127.0.0.1:1/devtools/browser/test")
    yield FakeChrome(connection)
    if connection.listener is not None:
        connection.listener.cancel()


async def test_send_timeout_raises(chrome: FakeChrome) -> None:
    with pytest.raises(asyncio.TimeoutError, match="Browser.getVersion"):
        await chrome.connection.send(cdp.browser.get_version(), timeout=0.1)


async def test_send_timeout_removes_pending_command(chrome: FakeChrome) -> None:
    with pytest.raises(asyncio.TimeoutError):
        await chrome.connection.send(cdp.browser.get_version(), timeout=0.1)

    assert chrome.connection.mapper == {}


async def test_send_ignores_late_response_after_timeout(chrome: FakeChrome) -> None:
    with pytest.raises(asyncio.TimeoutError):
        await chrome.connection.send(cdp.browser.get_version(), timeout=0.1)
    timed_out_command = await chrome.get_command()

    command = asyncio.create_task(
        chrome.connection.send(cdp.browser.get_version(), timeout=5)
    )
    next_command = await chrome.get_command()
    chrome.send_response(timed_out_command)
    chrome.send_response(next_command)

    protocol_version, product, *_ = await command
    assert (protocol_version, product) == ("1.3", "Chrome/130.0.0.0")
    assert chrome.connection.mapper == {}
    assert chrome.connection.listener is not None
    assert chrome.connection.listener.running


async def test_send_without_timeout_waits_for_response(chrome: FakeChrome) -> None:
    command = asyncio.create_task(chrome.connection.send(cdp.browser.get_version()))
    sent_command = await chrome.get_command()
    await asyncio.sleep(0.3)
    assert not command.done()
    assert list(chrome.connection.mapper) == [sent_command["id"]]

    chrome.send_response(sent_command)

    protocol_version, *_ = await asyncio.wait_for(command, timeout=5)
    assert protocol_version == "1.3"
    assert chrome.connection.mapper == {}


async def test_send_cancel_removes_pending_command(chrome: FakeChrome) -> None:
    command = asyncio.create_task(chrome.connection.send(cdp.browser.get_version()))
    await chrome.get_command()

    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command

    assert chrome.connection.mapper == {}


async def test_send_raises_serialization_error(chrome: FakeChrome) -> None:
    protocol: Any = "ctap2"
    options = cdp.web_authn.VirtualAuthenticatorOptions(
        protocol=protocol,
        transport=cdp.web_authn.AuthenticatorTransport.INTERNAL,
    )

    with pytest.raises(AttributeError, match="to_json"):
        await chrome.connection.send(
            cdp.web_authn.add_virtual_authenticator(options), timeout=5
        )

    assert chrome.sent.empty()
    assert chrome.connection.mapper == {}


async def test_send_raises_response_parse_error(chrome: FakeChrome) -> None:
    def get_missing_field() -> Generator[dict[str, Any], dict[str, Any], Any]:
        result = yield {"method": "Browser.getVersion", "params": {}}
        return result["missing"]

    command = asyncio.create_task(
        chrome.connection.send(get_missing_field(), timeout=5)
    )
    chrome.send_response(await chrome.get_command())

    with pytest.raises(KeyError, match="missing"):
        await command
    assert chrome.connection.listener is not None
    assert chrome.connection.listener.running


async def test_protocol_exception_includes_error_data(chrome: FakeChrome) -> None:
    command = asyncio.create_task(
        chrome.connection.send(cdp.browser.get_version(), timeout=5)
    )
    sent_command = await chrome.get_command()
    chrome.inbox.put_nowait(
        {
            "id": sent_command["id"],
            "error": {
                "code": -32602,
                "message": "Invalid parameters",
                "data": "Failed to deserialize params.credential.privateKey",
            },
        }
    )

    with pytest.raises(ProtocolException) as exc_info:
        await command
    assert exc_info.value.data == "Failed to deserialize params.credential.privateKey"
    assert "Invalid parameters: Failed to deserialize params.credential.privateKey" in (
        str(exc_info.value)
    )
    assert "[code: -32602]" in str(exc_info.value)
