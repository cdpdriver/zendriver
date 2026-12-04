import asyncio
import json
import threading
import warnings

import pytest

from zendriver import cdp
from zendriver.core.connection import (
    CDPCommand,
    Connection,
    EventTransaction,
    ProtocolException,
    Transaction,
)


class DummyWebSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        self.sent.append(message)


def _assert_cdp_command_serialization_without_loop() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)

        cmd_no_params = CDPCommand(cdp.runtime.run_if_waiting_for_debugger())
        assert cmd_no_params.method == "Runtime.runIfWaitingForDebugger"
        assert cmd_no_params.params == []
        assert cmd_no_params.id is None
        assert cmd_no_params.session_id is None
        assert json.loads(cmd_no_params.message) == {
            "method": "Runtime.runIfWaitingForDebugger",
            "params": [],
            "id": None,
        }

        cmd_no_params.id = 7
        assert json.loads(cmd_no_params.message) == {
            "method": "Runtime.runIfWaitingForDebugger",
            "params": [],
            "id": 7,
        }

        cmd_no_params.session_id = "session-123"
        assert json.loads(cmd_no_params.message) == {
            "method": "Runtime.runIfWaitingForDebugger",
            "params": [],
            "id": 7,
            "sessionId": "session-123",
        }

        cmd_with_params = CDPCommand(
            cdp.target.detach_from_target(session_id=cdp.target.SessionID("child-1")),
            id=42,
            session_id="parent-1",
        )
        assert cmd_with_params.method == "Target.detachFromTarget"
        assert cmd_with_params.params == {"sessionId": "child-1"}
        assert json.loads(cmd_with_params.message) == {
            "method": "Target.detachFromTarget",
            "params": {"sessionId": "child-1"},
            "id": 42,
            "sessionId": "parent-1",
        }

        cmd_eval = CDPCommand(cdp.runtime.evaluate(expression="1 + 1"), id=99)
        assert json.loads(cmd_eval.message) == {
            "method": "Runtime.evaluate",
            "params": {"expression": "1 + 1"},
            "id": 99,
        }


def test_cdp_command_serializes_without_event_loop() -> None:
    _assert_cdp_command_serialization_without_loop()

    failures: list[BaseException] = []

    def run_in_clean_thread() -> None:
        try:
            with pytest.raises(RuntimeError, match="no current event loop"):
                asyncio.Future()
            _assert_cdp_command_serialization_without_loop()
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=run_in_clean_thread)
    thread.start()
    thread.join()

    assert not failures


async def test_send_without_response_requires_open_websocket() -> None:
    conn = Connection("ws://127.0.0.1:9222/devtools/browser/test")

    with pytest.raises(ProtocolException, match="connection was closed"):
        await conn._send_without_response(
            cdp.runtime.run_if_waiting_for_debugger(), "session-1"
        )


async def test_send_without_response_uses_cdp_command_without_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = Connection("ws://127.0.0.1:9222/devtools/browser/test")
    ws = DummyWebSocket()
    monkeypatch.setattr(conn, "websocket", ws)

    def fail_transaction(*args: object, **kwargs: object) -> object:
        raise AssertionError("Transaction must not be instantiated")

    monkeypatch.setattr("zendriver.core.connection.Transaction", fail_transaction)

    await conn._send_without_response(
        cdp.runtime.run_if_waiting_for_debugger(), "session-abc"
    )
    await conn._send_without_response(
        cdp.target.detach_from_target(session_id=cdp.target.SessionID("child-1")),
        None,
    )

    assert conn.mapper == {}
    assert [json.loads(msg) for msg in ws.sent] == [
        {
            "method": "Runtime.runIfWaitingForDebugger",
            "params": [],
            "id": 1,
            "sessionId": "session-abc",
        },
        {
            "method": "Target.detachFromTarget",
            "params": {"sessionId": "child-1"},
            "id": 2,
        },
    ]


async def test_transaction_preserves_future_contract_and_delegates_message() -> None:
    tx = Transaction(
        cdp.target.attach_to_target(cdp.target.TargetID("target-1"), flatten=True),
        loop=asyncio.get_running_loop(),
    )

    assert isinstance(tx, asyncio.Future)
    assert not tx.done()
    assert tx.method == "Target.attachToTarget"
    assert tx.params == {"targetId": "target-1", "flatten": True}
    assert tx.id is None
    assert tx.session_id is None
    assert "status: pending" in repr(tx)

    tx.id = 10
    tx.session_id = "sess-1"
    assert json.loads(tx.message) == {
        "method": "Target.attachToTarget",
        "params": {"targetId": "target-1", "flatten": True},
        "id": 10,
        "sessionId": "sess-1",
    }

    tx(result={"sessionId": "attached-sess"})
    assert tx.done()
    assert not tx.has_exception
    assert "status: finished" in repr(tx)
    assert await tx == cdp.target.SessionID("attached-sess")


async def test_transaction_sets_protocol_exception_on_error_response() -> None:
    tx = Transaction(cdp.runtime.run_if_waiting_for_debugger())
    tx(error={"code": -32000, "message": "boom"})

    assert tx.done()
    assert tx.has_exception
    assert "success: False" in repr(tx)

    with pytest.raises(ProtocolException, match="boom"):
        await tx


async def test_event_transaction_preserves_future_contract() -> None:
    event_tx = EventTransaction("sample-event")

    assert isinstance(event_tx, asyncio.Future)
    assert event_tx.done()
    assert not event_tx.has_exception
    assert event_tx.event == "sample-event"
    assert event_tx.value == "sample-event"
    assert "EventTransaction" in repr(event_tx)
    assert await event_tx == "sample-event"
