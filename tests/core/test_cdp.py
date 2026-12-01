import json

from zendriver import cdp
from zendriver.core.connection import Transaction


async def test_set_auto_attach_serializes_target_filter() -> None:
    target_filter = cdp.target.TargetFilter(
        [
            cdp.target.FilterEntry(type_="worker", exclude=False),
            cdp.target.FilterEntry(exclude=True),
        ]
    )
    tx = Transaction(
        cdp.target.set_auto_attach(
            auto_attach=True,
            wait_for_debugger_on_start=True,
            flatten=True,
            filter_=target_filter,
        )
    )
    tx.id = 1

    assert json.loads(tx.message) == {
        "id": 1,
        "method": "Target.setAutoAttach",
        "params": {
            "autoAttach": True,
            "waitForDebuggerOnStart": True,
            "flatten": True,
            "filter": [
                {"type": "worker", "exclude": False},
                {"exclude": True},
            ],
        },
    }


def test_target_filter_from_json() -> None:
    raw: list[cdp.util.T_JSON_DICT] = [
        {"type": "worker", "exclude": False},
        {"exclude": True},
    ]

    parsed = cdp.target.TargetFilter.from_json(raw)

    assert isinstance(parsed, cdp.target.TargetFilter)
    assert list(parsed) == [
        cdp.target.FilterEntry(type_="worker", exclude=False),
        cdp.target.FilterEntry(exclude=True),
    ]
    assert parsed.to_json() == raw


def test_array_of_strings_json_conversion() -> None:
    parsed = cdp.dom_snapshot.ArrayOfStrings.from_json([0, 3])

    assert isinstance(parsed, cdp.dom_snapshot.ArrayOfStrings)
    assert all(isinstance(item, cdp.dom_snapshot.StringIndex) for item in parsed)
    assert parsed.to_json() == [0, 3]
