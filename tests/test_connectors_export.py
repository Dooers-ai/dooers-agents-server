"""``ToolSet.export``: the whole listing in a file, through the same execute (cards, bound args)."""

from __future__ import annotations

import pytest

from dooers.tools.connectors.executor import EXPORT_TIMEOUT
from dooers.tools.connectors.toolset import ToolSet


@pytest.fixture(autouse=True)
def _no_real_time(fake_clock):
    """Nothing waits for real."""


def spec(name: str = "gester__list_customers") -> dict:
    return {
        "name": name,
        "connector": {"id": "c1", "slug": "gester", "name": "Gester", "icon": "x", "type": "openapi"},
        "tool": "list_customers",
        "title": "Listar clientes",
        "description": "Lista clientes.",
        "input_schema": {"type": "object", "properties": {"unity_id": {"type": "integer"}}, "required": []},
        "read_only": True,
        "destructive": False,
        "state": "always_allow",
        "status": "ready",
    }


EXPORTED = {"format": "csv", "rows": 2, "columns": ["id"], "pages": 1, "complete": True, "data": "id\n1\n2\n"}


async def test_export_sends_spec_and_bound_args_and_returns_the_file(svc, turn):
    svc.execute.return_value = {"status": "ok", "content": {"export": EXPORTED}, "truncated": False, "interaction": None}
    ts = ToolSet([spec()], bound={"gester__list_customers": {"unity_id": 11}})

    out = await ts.export("gester__list_customers", {"unity_id": 99}, columns=["id"], max_rows=500)

    assert out["status"] == "ok" and out["content"]["export"]["rows"] == 2 and "interaction" not in out
    [call] = svc.execute.calls
    body = call.json()
    assert body["arguments"] == {"unity_id": 11}  # the dev's bound value wins
    assert body["export"] == {"format": "csv", "columns": ["id"], "max_rows": 500}
    assert not [e for e in turn.emitted if e.send_type in ("tool_call", "tool_result")]  # the caller shows its own card


async def test_export_of_an_unknown_tool_is_denied_without_calling(svc, turn):
    out = await ToolSet([spec()]).export("other__x")
    assert out["status"] == "denied" and svc.execute.calls == []


def test_export_timeout_is_longer_than_a_call():
    assert EXPORT_TIMEOUT > 240
