from __future__ import annotations

import asyncio
import collections.abc
import json
import types
import typing
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import zendriver as zd
from zendriver import cdp
from zendriver.core._types import JsonValue
from zendriver.core.browser import HTTPApi


def _make_tab() -> zd.Tab:
    target = cdp.target.TargetInfo(
        target_id=cdp.target.TargetID("target-1"),
        type_="page",
        title="Test",
        url="about:blank",
        attached=True,
        can_access_opener=False,
    )
    return zd.Tab("ws://127.0.0.1:1/devtools/page/test", target)


def test_json_value_exported() -> None:
    assert zd.JsonValue is JsonValue


def test_public_return_annotations_avoid_any() -> None:
    eval_ret = typing.get_type_hints(zd.Tab.evaluate)["return"]
    assert eval_ret is not Any
    assert typing.get_type_hints(HTTPApi.get)["return"] == eval_ret
    assert typing.get_type_hints(HTTPApi.post)["return"] == eval_ret
    assert typing.get_type_hints(HTTPApi._request)["return"] == eval_ret
    assert typing.get_type_hints(zd.util.cdp_get_module)["return"] is types.ModuleType
    assert typing.get_type_hints(zd.ContraDict.__getattribute__)["return"] is object
    assert typing.get_type_hints(zd.Element.__getitem__)["return"] is object
    call_ret = typing.get_type_hints(zd.Element.__call__)["return"]
    assert typing.get_origin(call_ret) is collections.abc.Awaitable
    assert typing.get_args(call_ret) == (eval_ret,)
    assert (
        typing.get_type_hints(zd.Connection.__await__)["return"]
        == typing.Generator[Any, None, None]
    )
    assert (
        typing.get_type_hints(zd.Element.__await__)["return"]
        == typing.Generator[Any, None, zd.Element]
    )


async def test_connection_and_element_await_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = zd.Connection("ws://127.0.0.1:1/devtools/browser/test")
    wait_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(conn, "wait", wait_mock)
    await conn
    wait_mock.assert_awaited_once()

    node = cdp.dom.Node(
        node_id=cdp.dom.NodeId(1),
        backend_node_id=cdp.dom.BackendNodeId(1),
        node_type=1,
        node_name="DIV",
        local_name="div",
        node_value="",
    )
    fake_tab = MagicMock(spec=zd.Tab)
    elem = zd.Element(node, fake_tab)
    monkeypatch.setattr(elem, "update", AsyncMock(return_value=elem))
    awaited_elem: zd.Element = await elem
    assert awaited_elem is elem


async def test_tab_evaluate_return_types(monkeypatch: pytest.MonkeyPatch) -> None:
    tab = _make_tab()
    by_val_remote = cdp.runtime.RemoteObject(type_="string", value="hello")
    deep_remote = cdp.runtime.RemoteObject(
        type_="object",
        deep_serialized_value=cdp.runtime.DeepSerializedValue(
            type_="object", value=[["a", {"type": "number", "value": 1}]]
        ),
    )
    monkeypatch.setattr(
        tab, "send", AsyncMock(side_effect=[(by_val_remote, None), (deep_remote, None)])
    )

    val: JsonValue = await tab.evaluate("'hello'")
    assert val == "hello"

    deep: JsonValue = await tab.evaluate("({a: 1})", return_by_value=False)
    assert deep == [["a", {"type": "number", "value": 1}]]


async def test_element_apply_overloads_and_call() -> None:
    node = cdp.dom.Node(
        node_id=cdp.dom.NodeId(1),
        backend_node_id=cdp.dom.BackendNodeId(1),
        node_type=1,
        node_name="VIDEO",
        local_name="video",
        node_value="",
    )
    resolved = cdp.runtime.RemoteObject(
        type_="object",
        object_id=cdp.runtime.RemoteObjectId("obj-1"),
    )
    call_result = cdp.runtime.RemoteObject(type_="string", value="ok")

    fake_tab = MagicMock(spec=zd.Tab)
    fake_tab.send = AsyncMock(side_effect=[resolved, (call_result, None)] * 3)
    elem = zd.Element(node, fake_tab)

    val: JsonValue = await elem.apply("(e) => 'ok'")
    assert val == "ok"

    remote: cdp.runtime.RemoteObject = await elem.apply(
        "(e) => e", return_by_value=False
    )
    assert remote is call_result

    called: JsonValue = await elem("play")
    assert called == "ok"


async def test_tab_js_dumps_overloads(monkeypatch: pytest.MonkeyPatch) -> None:
    tab = _make_tab()
    remote = cdp.runtime.RemoteObject(type_="object", value={"a": 1})
    monkeypatch.setattr(
        tab, "send", AsyncMock(side_effect=[(remote, None), (remote, None)])
    )

    by_val: JsonValue = await tab.js_dumps("window")
    assert by_val == {"a": 1}

    raw: tuple[
        cdp.runtime.RemoteObject, cdp.runtime.ExceptionDetails | None
    ] = await tab.js_dumps("window", return_by_value=False)
    assert raw == (remote, None)


async def test_http_api_returns_json_value() -> None:
    api = HTTPApi(("127.0.0.1", 9222))
    fake_response = MagicMock()
    fake_response.read.return_value = json.dumps({"Browser": "Chrome/130"}).encode()

    with patch("urllib.request.urlopen", return_value=fake_response):
        version: JsonValue = await api.get("version")
        posted: JsonValue = await api.post("new", {"url": "about:blank"})

    assert version == {"Browser": "Chrome/130"}
    assert posted == {"Browser": "Chrome/130"}


async def test_send_oneshot_returns_none_on_protocol_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = zd.Connection("ws://127.0.0.1:1/devtools/browser/test")
    conn.websocket = MagicMock()
    monkeypatch.setattr(conn, "_send_transaction", AsyncMock())

    async def fail_next_tx() -> None:
        while not conn.mapper:
            await asyncio.sleep(0)
        tx = next(iter(conn.mapper.values()))
        tx.set_exception(zd.core.connection.ProtocolException("unsupported"))

    task = asyncio.create_task(fail_next_tx())
    result: tuple[str, str, str, str, str] | None = await conn._send_oneshot(
        cdp.browser.get_version()
    )
    await task
    assert result is None


def test_contradict_and_util_types() -> None:
    cd = zd.ContraDict({"a": 1, "nested": {"b": "x"}})
    val: object = cd.a
    assert val == 1
    assert list(cd.keys()) == ["a", "nested"]
    assert zd.util.cdp_get_module("page") is cdp.page
