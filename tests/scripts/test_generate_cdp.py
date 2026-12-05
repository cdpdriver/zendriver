"""Tests for the CDP code generator in ``scripts/generate_cdp.py``."""

import ast
import importlib.util
import sys
import typing
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).parents[2]


def _load_generator() -> ModuleType:
    """Import ``scripts/generate_cdp.py``, which is not an importable package."""
    path = REPO_ROOT / "scripts" / "generate_cdp.py"
    spec = importlib.util.spec_from_file_location("generate_cdp", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


generate_cdp = _load_generator()


@pytest.mark.parametrize(
    ("cdp_name", "expected"),
    [
        # Python keywords must be mangled, or the generated module does not parse.
        ("or", "or_"),
        ("not", "not_"),
        ("in", "in_"),
        ("from", "from_"),
        ("class", "class_"),
        # ``None`` lower cases to ``none``, which is neither a keyword nor a builtin.
        ("None", "none"),
        # Builtins were already mangled.
        ("type", "type_"),
        ("filter", "filter_"),
        # Ordinary names are only converted to snake case.
        ("waitForDebuggerOnStart", "wait_for_debugger_on_start"),
        ("targetId", "target_id"),
        # Soft keywords are valid identifiers and stay as they are.
        ("match", "match"),
    ],
)
def test_snake_case_mangles_reserved_names(cdp_name: str, expected: str) -> None:
    assert generate_cdp.snake_case(cdp_name) == expected


def test_properties_named_after_keywords_generate_valid_code() -> None:
    """Mirrors ``ServiceWorker.ServiceWorkerRouterCondition``, which has both an
    ``or`` and a ``not`` property in Chrome's current protocol."""
    type_ = generate_cdp.CdpType.from_json(
        {
            "id": "ServiceWorkerRouterCondition",
            "type": "object",
            "properties": [
                {"name": "urlPattern", "type": "string", "optional": True},
                {
                    "name": "or",
                    "type": "array",
                    "items": {"$ref": "ServiceWorkerRouterCondition"},
                    "optional": True,
                },
                {
                    "name": "not",
                    "$ref": "ServiceWorkerRouterCondition",
                    "optional": True,
                },
            ],
        },
        "ServiceWorker",
    )

    code = type_.generate_code({f"ServiceWorker.{type_.id}": type_})

    # Raises SyntaxError before the fix, on `or:` and `if self.not is not None`.
    ast.parse(code)
    assert (
        "or_: typing.Optional[typing.List[ServiceWorkerRouterCondition]] = None" in code
    )
    assert "not_: typing.Optional[ServiceWorkerRouterCondition] = None" in code
    # Both are mangled everywhere they are referenced, not just in the field list.
    assert "if self.or_ is not None:" in code
    assert "if self.not_ is not None:" in code
    # The wire format keeps the original CDP names.
    assert "json['or'] = [i.to_json() for i in self.or_]" in code
    assert "json['not'] = self.not_.to_json()" in code
    assert "or_=[ServiceWorkerRouterCondition.from_json(i) for i in json['or']]" in code
    assert "not_=ServiceWorkerRouterCondition.from_json(json['not'])" in code

    ns: dict[str, typing.Any] = {
        "__future__": __import__("__future__"),
        "typing": typing,
        "dataclass": dataclass,
        "T_JSON_DICT": dict[str, typing.Any],
    }
    exec("from __future__ import annotations\n" + code, ns)
    cls = ns["ServiceWorkerRouterCondition"]
    raw = {
        "or": [{"urlPattern": "/a"}],
        "not": {"urlPattern": "/b"},
    }
    parsed = cls.from_json(raw)
    assert parsed.or_ == [cls(url_pattern="/a")]
    assert parsed.not_ == cls(url_pattern="/b")
    assert parsed.to_json() == raw


def test_command_and_event_parameters_named_after_keywords() -> None:
    command = generate_cdp.CdpCommand.from_json(
        {
            "name": "route",
            "parameters": [{"name": "from", "type": "string"}],
        },
        "Test",
    )
    event = generate_cdp.CdpEvent.from_json(
        {
            "name": "routed",
            "parameters": [{"name": "from", "type": "string"}],
        },
        "Test",
    )

    code = f"{command.generate_code()}\n\n{event.generate_code()}"
    ns: dict[str, typing.Any] = {
        "typing": typing,
        "dataclass": dataclass,
        "T_JSON_DICT": dict[str, typing.Any],
        "event_class": lambda _method: lambda cls: cls,
    }
    exec("from __future__ import annotations\n" + code, ns)

    cmd_payload = next(ns["route"](from_="/old"))
    assert cmd_payload == {"method": "Test.route", "params": {"from": "/old"}}

    evt = ns["Routed"].from_json({"from": "/old"})
    assert evt.from_ == "/old"


@pytest.mark.parametrize(
    ("cdp_member", "expected"),
    [
        # Upper case can never collide with a keyword, so these are not mangled.
        ("Import", "IMPORT"),
        ("continue", "CONTINUE"),
        ("None", "NONE"),
        # Builtin mangling is applied before upper casing, as it always was.
        ("open", "OPEN_"),
        ("hex", "HEX_"),
        ("sameSite", "SAME_SITE"),
    ],
)
def test_screaming_snake_case_keeps_enum_member_names(
    cdp_member: str, expected: str
) -> None:
    assert generate_cdp.screaming_snake_case(cdp_member) == expected
