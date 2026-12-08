import asyncio
import json
import typing
from typing import Any, Union
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typing_extensions import assert_type

import zendriver as zd
from zendriver import cdp
from zendriver.core.browser import HTTPApi
from zendriver.core.connection import ProtocolException


def make_tab() -> zd.Tab:
    target = cdp.target.TargetInfo(
        target_id=cdp.target.TargetID("target-1"),
        type_="page",
        title="Test",
        url="about:blank",
        attached=True,
        can_access_opener=False,
    )
    return zd.Tab("ws://127.0.0.1:1/devtools/page/test", target)


def make_element(tab: zd.Tab) -> zd.Element:
    node = cdp.dom.Node(
        node_id=cdp.dom.NodeId(1),
        backend_node_id=cdp.dom.BackendNodeId(1),
        node_type=1,
        node_name="VIDEO",
        local_name="video",
        node_value="",
    )
    return zd.Element(node, tab)


def get_json_values() -> list[zd.JsonValue]:
    return []


def test_json_value_supports_runtime_type_operations() -> None:
    assert zd.JsonValue | None == zd.JsonValue
    assert typing.get_type_hints(get_json_values)["return"] == list[zd.JsonValue]


async def test_tab_evaluate_returns_json_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tab = make_tab()
    by_value_remote = cdp.runtime.RemoteObject(type_="string", value="hello")
    deep_remote = cdp.runtime.RemoteObject(
        type_="object",
        deep_serialized_value=cdp.runtime.DeepSerializedValue(
            type_="object", value=[["a", {"type": "number", "value": 1}]]
        ),
    )
    monkeypatch.setattr(
        tab,
        "send",
        AsyncMock(side_effect=[(by_value_remote, None), (deep_remote, None)]),
    )

    by_value = assert_type(await tab.evaluate("'hello'"), zd.JsonValue)
    deep = assert_type(
        await tab.evaluate("({a: 1})", return_by_value=False), zd.JsonValue
    )

    assert by_value == "hello"
    assert deep == [["a", {"type": "number", "value": 1}]]


async def test_tab_js_dumps_overloads(monkeypatch: pytest.MonkeyPatch) -> None:
    tab = make_tab()
    remote = cdp.runtime.RemoteObject(type_="object", value={"a": 1})
    monkeypatch.setattr(
        tab, "send", AsyncMock(side_effect=[(remote, None), (remote, None)])
    )

    by_value = assert_type(await tab.js_dumps("window"), zd.JsonValue)
    raw = assert_type(
        await tab.js_dumps("window", return_by_value=False),
        tuple[cdp.runtime.RemoteObject, Union[cdp.runtime.ExceptionDetails, None]],
    )

    assert by_value == {"a": 1}
    assert raw == (remote, None)


async def test_element_apply_overloads() -> None:
    resolved = cdp.runtime.RemoteObject(
        type_="object", object_id=cdp.runtime.RemoteObjectId("obj-1")
    )
    call_result = cdp.runtime.RemoteObject(type_="string", value="ok")
    tab = MagicMock(spec=zd.Tab)
    tab.send = AsyncMock(side_effect=[resolved, (call_result, None)] * 3)
    element = make_element(tab)

    by_value = assert_type(await element.apply("(e) => 'ok'"), zd.JsonValue)
    raw = assert_type(
        await element.apply("(e) => e", return_by_value=False),
        cdp.runtime.RemoteObject,
    )
    called = assert_type(await element("play"), zd.JsonValue)

    assert by_value == "ok"
    assert raw is call_result
    assert called == "ok"


async def test_element_apply_raises_on_exception_details() -> None:
    resolved = cdp.runtime.RemoteObject(
        type_="object", object_id=cdp.runtime.RemoteObjectId("obj-1")
    )
    thrown = cdp.runtime.RemoteObject(type_="object", value={})
    exception_details = cdp.runtime.ExceptionDetails(
        exception_id=1, text="Uncaught", line_number=0, column_number=0
    )
    tab = MagicMock(spec=zd.Tab)
    tab.send = AsyncMock(side_effect=[resolved, (thrown, exception_details)])

    with pytest.raises(ProtocolException):
        await make_element(tab).apply("(e) => { throw new Error('x') }")


async def test_awaiting_connection_and_element_returns_self(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tab = make_tab()
    monkeypatch.setattr(tab, "update_target", AsyncMock())
    monkeypatch.setattr(tab, "listener", MagicMock(idle=MagicMock(wait=AsyncMock())))
    element = make_element(MagicMock(spec=zd.Tab))
    monkeypatch.setattr(element, "update", AsyncMock(return_value=element))

    assert assert_type(await tab, zd.Tab) is tab
    assert assert_type(await tab.wait(), zd.Tab) is tab
    assert assert_type(await element, zd.Element) is element


async def test_http_api_returns_json_value() -> None:
    api = HTTPApi(("127.0.0.1", 9222))
    response = MagicMock()
    response.read.return_value = json.dumps({"Browser": "Chrome/130"}).encode()

    with patch("urllib.request.urlopen", return_value=response):
        version = assert_type(await api.get("version"), zd.JsonValue)
        posted = assert_type(
            await api.post("new", {"url": "about:blank"}), zd.JsonValue
        )

    assert version == {"Browser": "Chrome/130"}
    assert posted == {"Browser": "Chrome/130"}


async def test_send_oneshot_returns_none_on_protocol_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = zd.Connection("ws://127.0.0.1:1/devtools/browser/test")
    connection.websocket = MagicMock()
    monkeypatch.setattr(connection, "_send_transaction", AsyncMock())

    async def fail_next_transaction() -> None:
        while not connection.mapper:
            await asyncio.sleep(0)
        transaction = next(iter(connection.mapper.values()))
        transaction.set_exception(ProtocolException("unsupported"))

    task = asyncio.create_task(fail_next_transaction())
    result = await connection._send_oneshot(cdp.browser.get_version())
    await task

    assert_type(result, Union[tuple[str, str, str, str, str], None])
    assert result is None


def test_dynamic_accessors_stay_any() -> None:
    contradict = zd.ContraDict({"a": "x"})
    element = make_element(MagicMock(spec=zd.Tab))

    assert_type(contradict.a, Any)
    assert_type(element["href"], Any)
    assert_type(zd.util.cdp_get_module("page").enable, Any)
    assert contradict.a == "x"
    assert zd.util.cdp_get_module("page") is cdp.page
