"""Search mode: ``search_tools`` / ``load_tools`` instead of every tool, the most used preloaded, pins and memory."""

from __future__ import annotations

import json

import pytest

from dooers.tools import connectors
from dooers.tools.connectors import toolset
from dooers.tools.connectors.toolset import LOAD_TOOL, SEARCH_TOOL, ToolSet

OK = {"status": "ok", "content": {"id": "e1"}, "truncated": False, "message": "Feito.", "interaction": None, "connect_url": None}


def spec(slug: str, tool: str, *, uses: int | None = None, state: str = "always_allow") -> dict:
    item = {
        "name": f"{slug}__{tool}",
        "connector": {"id": f"id-{slug}", "slug": slug, "name": slug.title(), "icon": "x", "type": slug},
        "tool": tool,
        "title": tool.replace("_", " ").title(),
        "description": f"{slug.title()}: does {tool}",
        "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": []},
        "read_only": True,
        "destructive": False,
        "state": state,
        "status": "ready",
    }
    if uses is not None:
        item["recent_uses"] = uses
    return item


MANY = [spec(f"svc{i}", f"tool_{j}") for i in range(8) for j in range(5)]  # 40 tools: above the threshold


@pytest.fixture(autouse=True)
def _fresh_threads():
    toolset.reset_search_state()
    yield
    toolset.reset_search_state()


def names(tools: list[dict]) -> list[str]:
    return [tool["function"]["name"] for tool in tools]


async def test_small_sets_keep_every_tool(svc, turn):
    svc.list.return_value = {"tools": MANY[:30]}
    ts = await connectors.tools()
    assert not ts.searching
    assert names(ts.openai()) == [s["name"] for s in MANY[:30]]


async def test_above_the_threshold_the_model_gets_search_and_load(svc, turn):
    svc.list.return_value = {"tools": MANY}
    ts = await connectors.tools()
    assert ts.searching
    assert names(ts.openai()) == [SEARCH_TOOL, LOAD_TOOL]
    description = ts.openai()[0]["function"]["description"]
    assert "Svc0 (svc0, 5 tools)" in description and "load_tools" in description
    # Every tool can still run (the model may call one straight from the search results).
    assert len(ts.names) == 42 and ts.names[:2] == [SEARCH_TOOL, LOAD_TOOL]


async def test_search_then_load_then_call(svc, turn):
    svc.list.return_value = {"tools": MANY}
    svc.search.return_value = {"tools": [{**MANY[7], "score": 0.03}, {**MANY[3], "score": 0.02}], "semantic": True}
    svc.execute.return_value = OK
    ts = await connectors.tools(only=["svc0", "svc1"], read_only=True)

    found = await ts.run(("search_tools", {"query": "  do tool 2  ", "limit": 50}))
    sent = svc.search.calls[0].json()
    assert (sent["query"], sent["limit"], sent["only"], sent["read_only"]) == ("do tool 2", 20, ["svc0", "svc1"], True)
    assert sent["context"]["agent_id"] == "agent-1"
    assert found["status"] == "ok"
    assert [t["name"] for t in found["content"]["tools"]] == ["svc1__tool_2", "svc0__tool_3"]
    assert found["content"]["tools"][0] == {
        "name": "svc1__tool_2",
        "title": "Tool 2",
        "description": "Svc1: does tool_2",
        "loaded": False,
    }

    loaded = await ts.run(("load_tools", {"names": ["svc1__tool_2", "nope"]}))
    assert loaded["content"] == {"loaded": ["svc1__tool_2"], "not_found": ["nope"]}
    assert names(ts.openai()) == [SEARCH_TOOL, LOAD_TOOL, "svc1__tool_2"]
    assert ts.anthropic()[2]["input_schema"] == MANY[7]["input_schema"]

    out = await ts.run({"id": "c1", "type": "function", "function": {"name": "svc1__tool_2", "arguments": '{"q": "x"}'}})
    assert json.loads(out["content"])["status"] == "ok"
    assert svc.execute.calls[0].json()["name"] == "svc1__tool_2"


async def test_a_tool_called_without_loading_runs_and_stays_loaded(svc, turn):
    svc.list.return_value = {"tools": MANY}
    svc.execute.return_value = OK
    ts = await connectors.tools()
    out = await ts.run(("svc5__tool_1", {}))
    assert out["status"] == "ok"
    assert "svc5__tool_1" in ts.visible_tools


async def test_unknown_tool_points_to_search(svc, turn):
    svc.list.return_value = {"tools": MANY}
    ts = await connectors.tools()
    out = await ts.run(("svc9__tool_1", {}))
    assert out["status"] == "denied" and "search_tools" in out["message"]
    assert svc.execute.calls == []


async def test_the_most_used_tools_start_loaded_and_pins_always_show(svc, turn):
    tools = [*MANY]
    tools[10] = spec("svc2", "tool_0", uses=3)
    tools[20] = spec("svc4", "tool_0", uses=9)
    svc.list.return_value = {"tools": tools}
    ts = await connectors.tools(pinned=["svc7"])
    assert ts.visible_tools == [
        "svc7__tool_0", "svc7__tool_1", "svc7__tool_2", "svc7__tool_3", "svc7__tool_4",
        "svc4__tool_0", "svc2__tool_0",
    ]  # fmt: skip


async def test_loaded_tools_are_remembered_for_the_thread(svc, turn):
    svc.list.return_value = {"tools": MANY}
    first = await connectors.tools()
    await first.run(("load_tools", {"names": ["svc3"]}))  # a connector slug loads all of its tools
    assert len(first.loaded) == 5
    second = await connectors.tools()
    assert second.visible_tools == first.visible_tools


async def test_loading_is_capped_and_the_oldest_leaves_first(svc, turn):
    svc.list.return_value = {"tools": MANY}
    ts = await connectors.tools()
    ts.load([s["name"] for s in MANY[:35]])
    assert len(ts.loaded) == toolset.MAX_LOADED
    assert ts.loaded[0] == MANY[5]["name"] and ts.loaded[-1] == MANY[34]["name"]


async def test_search_failure_reaches_the_model_as_a_status(svc, turn):
    import httpx

    svc.list.return_value = {"tools": MANY}
    svc.search.return_value = httpx.Response(503, json={"detail": "Serviço de autorização indisponível"})
    ts = await connectors.tools()
    out = await ts.run(("search_tools", {"query": "x"}))
    assert out["status"] == "provider_error"
    bad = await ts.run(("search_tools", {"query": "  "}))
    assert bad["status"] == "invalid_arguments"


async def test_forced_modes(svc, turn):
    svc.list.return_value = {"tools": MANY[:3]}
    assert (await connectors.tools(search=True)).searching
    svc.list.return_value = {"tools": MANY}
    assert not (await connectors.tools(search=False)).searching
    svc.list.return_value = {"tools": []}
    assert not (await connectors.tools(search=True)).searching  # nothing to search


async def test_bind_keeps_search_state(svc, turn):
    svc.list.return_value = {"tools": MANY}
    ts = await connectors.tools(pinned=["svc0__tool_0"])
    ts.load(["svc1__tool_1"])
    bound = ts.bind("svc1__tool_1", q="fixo")
    assert bound.searching and bound.visible_tools == ["svc0__tool_0", "svc1__tool_1"]
    schema = next(s for s in bound.specs if s["name"] == "svc1__tool_1")["input_schema"]
    assert "q" not in schema["properties"]


async def test_static_frameworks_get_search_and_call_tool_with_schemas(svc, turn):
    pytest.importorskip("langchain_core")
    svc.list.return_value = {"tools": MANY}
    svc.search.return_value = {"tools": [MANY[0]], "semantic": True}
    svc.execute.return_value = OK
    ts = await connectors.tools()
    lc = ts.langchain()
    assert [t.name for t in lc] == ["search_tools", "call_tool"]
    found = json.loads(await lc[0].coroutine(query="tool 0"))
    assert found["content"]["tools"][0]["input_schema"] == MANY[0]["input_schema"]
    ran = json.loads(await lc[1].coroutine(name="svc0__tool_0", arguments={"q": "x"}))
    assert ran["status"] == "ok"
    assert svc.execute.calls[0].json()["arguments"] == {"q": "x"}


async def test_connectors_search_returns_ranked_items(svc, turn):
    svc.search.return_value = {"tools": [{**MANY[1], "score": 0.5}], "semantic": True}
    found = await connectors.search("tool 1", limit=3)
    assert [(t["name"], t["score"]) for t in found] == [("svc0__tool_1", 0.5)]
    assert svc.search.calls[0].json()["limit"] == 3


def test_toolset_without_search_is_unchanged():
    ts = ToolSet(MANY[:2])
    assert ts.specs == MANY[:2] and ts.names == [MANY[0]["name"], MANY[1]["name"]] and not ts.searching


async def test_each_search_shows_a_card_in_the_chat(svc, turn):
    svc.list.return_value = {"tools": MANY}
    svc.search.return_value = {"tools": [MANY[2]], "semantic": True, "suggestions": []}
    ts = await connectors.tools()
    await ts.run({"id": "s1", "type": "function", "function": {"name": "search_tools", "arguments": '{"query": "pedidos"}'}})
    cards = [(e.send_type, e.data.get("name"), e.data.get("display_name")) for e in turn.emitted]
    assert cards == [("tool_call", "search_tools", "Buscar ferramentas"), ("tool_result", "search_tools", "Buscar ferramentas")]
    assert turn.emitted[0].data["args"] == {"query": "pedidos"}
    assert turn.emitted[0].data["id"] == turn.emitted[1].data["id"] == "s1"
    assert turn.emitted[1].data["result"]["content"] == {"tools": ["svc0__tool_2"]}


async def test_services_not_available_yet_reach_the_model_with_where_to_fix(svc, turn):
    svc.list.return_value = {"tools": MANY}
    azure = {
        "type": "azure_devops",
        "name": "Azure DevOps",
        "description": "Repos e pipelines.",
        "status": "not_connected",
        "url": "https://app.test/organization/o1/settings?tab=connectors",
    }
    svc.search.return_value = {"tools": [], "semantic": True, "suggestions": [azure, {"name": "x", "status": "weird"}]}
    ts = await connectors.tools()
    out = await ts.run(("search_tools", {"query": "repos do azure devops"}))
    assert out["status"] == "ok"
    assert out["content"] == {"tools": [], "not_available_yet": [azure]}
    assert "admin" in out["message"] and "não existem" in out["message"]


async def test_a_broken_emitter_never_breaks_the_search(svc, turn):
    async def broken(event):
        raise RuntimeError("socket closed")

    object.__setattr__(turn.ctx, "emit", broken)
    svc.list.return_value = {"tools": MANY}
    svc.search.return_value = {"tools": [MANY[0]], "semantic": True}
    ts = await connectors.tools()
    out = await ts.run(("search_tools", {"query": "x"}))
    assert out["status"] == "ok" and out["content"]["tools"][0]["name"] == "svc0__tool_0"
