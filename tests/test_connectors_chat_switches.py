"""The person's connector switches for the conversation (``chat_context.connectors``)."""

from __future__ import annotations

import dataclasses

import pytest

from dooers.agents.server.handlers.pipeline import _chat_connectors
from dooers.agents.server.protocol.models import ChatConnectors, ChatContext
from dooers.tools import connectors
from dooers.tools.connectors import toolset
from dooers.tools.connectors.runtime import bind_turn

from .test_connectors_search import MANY, names, spec


@pytest.fixture(autouse=True)
def _fresh_threads():
    toolset.reset_search_state()
    yield
    toolset.reset_search_state()


@pytest.fixture
def switches(turn):
    """Rebind the active turn with the given switches (inside the test's own context, discarded with it)."""

    def apply(off=(), use=()):
        bind_turn(dataclasses.replace(turn.ctx, connectors_off=tuple(off), connectors_use=tuple(use)))

    return apply


async def test_connectors_turned_off_leave_the_tool_list(svc, switches):
    switches(off=["gmail"])
    svc.list.return_value = {"tools": [spec("agenda", "create_event"), spec("gmail", "send"), spec("gmail", "search")]}
    ts = await connectors.tools()
    assert names(ts.openai()) == ["agenda__create_event"]
    out = await ts.run({"id": "c1", "type": "function", "function": {"name": "gmail__send", "arguments": "{}"}})
    assert '"denied"' in out["content"]
    assert svc.execute.calls == []


async def test_connectors_called_with_at_are_visible_in_search_mode(svc, switches):
    switches(use=["svc6"])
    svc.list.return_value = {"tools": MANY}
    ts = await connectors.tools()
    assert ts.searching
    assert ts.visible_tools == [f"svc6__tool_{j}" for j in range(5)]


async def test_a_connector_both_off_and_called_stays_off(svc, switches):
    switches(off=["svc6"], use=["svc6"])
    svc.list.return_value = {"tools": MANY}
    ts = await connectors.tools()
    assert not any(name.startswith("svc6__") for name in ts.names)
    assert ts.visible_tools == []


async def test_search_skips_connectors_turned_off(svc, switches):
    switches(off=["svc0"])
    svc.search.return_value = {"tools": [{**MANY[1], "score": 0.9}, {**MANY[6], "score": 0.5}]}
    found = await connectors.search("tool 1")
    assert [t["name"] for t in found] == ["svc1__tool_1"]


async def test_without_switches_nothing_changes(svc, turn):
    svc.list.return_value = {"tools": MANY[:3]}
    ts = await connectors.tools()
    assert names(ts.openai()) == [s["name"] for s in MANY[:3]]


def test_chat_context_switches_become_clean_turn_slugs():
    ctx = ChatContext(connectors=ChatConnectors(off=[" gmail ", "gmail", ""], use=["agenda"]))
    assert _chat_connectors(ctx) == {"connectors_off": ("gmail",), "connectors_use": ("agenda",)}
    assert _chat_connectors(None) == {}
    assert _chat_connectors(ChatContext()) == {}


def test_chat_context_parses_the_wire_shape():
    ctx = ChatContext.model_validate({"llm_model": "glm", "connectors": {"off": ["gmail"]}})
    assert ctx.connectors is not None and ctx.connectors.off == ["gmail"] and ctx.connectors.use == []
