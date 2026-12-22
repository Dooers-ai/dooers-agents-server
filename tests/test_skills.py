"""Skills people add to one agent: API, .md files and skill.* frames."""

from __future__ import annotations

import json

import pytest

from dooers.agents.server.features.memory import MemoryOwner
from dooers.agents.server.features.skills import (
    AgentSkills,
    InMemorySkillStore,
    SkillError,
    SkillsUnavailableError,
    format_skill_catalog,
    parse_skill_markdown,
    skill_to_markdown,
)
from dooers.agents.server.handlers.router import Router
from dooers.agents.server.protocol.models import User
from dooers.agents.server.protocol.parser import parse_frame
from dooers.agents.server.registry import ConnectionRegistry
from dooers.agents.server.runs import RunRegistry
from tests.fakes import FakeSocket, MemoryPersistence

BODY = "1. Abra a planilha.\n2. Some a coluna C.\n\n- Responda em tópicos."


def _api(store, user="u1", workspace="w1", notifier=None, name="") -> AgentSkills:
    owner = MemoryOwner(agent_id="a1", organization_id="o1", workspace_id=workspace, user_id=user, user_name=name)
    return AgentSkills(store, owner, notifier=notifier)


async def test_save_upserts_by_name_and_keeps_markdown_body():
    store = InMemorySkillStore()
    api = _api(store)
    first, created = await api.save("Relatório semanal", "Quando pedirem o relatório da semana", BODY)
    again, created_again = await api.save("relatório  SEMANAL", "Relatório de vendas da semana", BODY + "\n3. Envie.")
    assert created and not created_again and again.id == first.id
    assert again.body.endswith("3. Envie.") and "\n\n- Responda" in again.body
    assert first.id.startswith("sk_") and first.created_by == "assistant"
    assert [s.id for s in await api.catalog()] == [first.id]


async def test_personal_skills_are_private_and_workspace_skills_shared():
    store = InMemorySkillStore()
    alice, bob = _api(store, "alice"), _api(store, "bob")
    mine, _ = await alice.save("Minha", "uso pessoal", BODY)
    team, _ = await alice.save("Do time", "uso do time", BODY, scope="workspace")
    assert [s.id for s in await bob.list()] == [team.id]
    assert await bob.get(mine.id) is None and await bob.delete(mine.id) is False
    assert await _api(store, "alice", workspace="w2").list() == []
    with pytest.raises(SkillError):
        await _api(store, workspace="").save("x", "y", BODY, scope="workspace")


async def test_disabled_skills_leave_the_catalog_and_cannot_be_loaded():
    store = InMemorySkillStore()
    api = _api(store)
    skill, _ = await api.save("Pesquisa", "pesquisas de mercado", BODY)
    await api.update(skill.id, enabled=False)
    assert await api.catalog() == [] and len(await api.list()) == 1
    assert await api.load(skill.id) is None
    await api.update(skill.id, enabled=True)
    loaded = await api.load(skill.id)
    assert loaded is not None and (await api.get(skill.id)).use_count == 1


async def test_validation_and_secrets():
    api = _api(InMemorySkillStore())
    with pytest.raises(SkillError):
        await api.save("", "d", BODY)
    with pytest.raises(SkillError):
        await api.save("n", "", BODY)
    with pytest.raises(SkillError):
        await api.save("n", "d", "x" * 20001)
    with pytest.raises(SkillError, match="secrets"):
        await api.save("n", "d", "Use a chave sk-ant-abcdefghijklmnopqrstuvwxyz123456")
    skill, _ = await api.save("n", "d", BODY)
    with pytest.raises(SkillError, match="secrets"):
        await api.update(skill.id, body="token ghp_abcdefghijklmnopqrstuvwxyz0123456789")


async def test_guest_and_missing_store_are_unavailable():
    assert _api(InMemorySkillStore(), user="guest:abc").available is False
    assert await _api(None).list() == []
    with pytest.raises(SkillsUnavailableError):
        await _api(None).save("n", "d", BODY)


async def test_share_moves_skill_and_name_clash_is_refused():
    events: list[tuple[str, str]] = []

    async def notify(action, record, user_id):
        events.append((action, record.scope))

    store = InMemorySkillStore()
    ana = _api(store, "ana", notifier=notify)
    personal, _ = await ana.save("Proposta", "propostas comerciais", BODY)
    shared = await ana.share(personal.id)
    assert shared is not None and shared.id == personal.id and shared.scope == "workspace" and shared.user_id == ""
    assert events[-2:] == [("deleted", "user"), ("upsert", "workspace")]
    other, _ = await ana.save("Proposta", "outra", BODY)
    with pytest.raises(SkillError):
        await ana.share(other.id)


async def test_markdown_round_trip_and_files_without_front_matter():
    text = skill_to_markdown('Análise "ABC"', "Curva ABC: quando pedirem", BODY)
    assert parse_skill_markdown(text) == ('Análise "ABC"', "Curva ABC: quando pedirem", BODY)
    anthropic_style = "---\nname: pdf-forms\ndescription: Fill PDF forms\nlicense: MIT\n---\n# PDF\nSteps"
    assert parse_skill_markdown(anthropic_style) == ("pdf-forms", "Fill PDF forms", "# PDF\nSteps")
    with pytest.raises(SkillError):
        parse_skill_markdown("# Só corpo", fallback_name="sem-descricao")
    with pytest.raises(SkillError):
        parse_skill_markdown("---\nname: x\n")
    api = _api(InMemorySkillStore())
    skill, _ = await api.import_markdown(anthropic_style)
    assert skill.created_by == "user:u1"
    assert await api.export(skill.id) == skill_to_markdown("pdf-forms", "Fill PDF forms", "# PDF\nSteps")
    assert f"`{skill.id}` (personal) pdf-forms — Fill PDF forms" in format_skill_catalog([skill])


# --- frames ------------------------------------------------------------------------------


async def _noop(incoming, send, memory, analytics, settings):  # pragma: no cover
    if False:
        yield


async def _router(store, user: User):
    registry = ConnectionRegistry()
    subscriptions: dict[str, set[str]] = {}
    router = Router(
        persistence=MemoryPersistence(),
        handler=_noop,
        registry=registry,
        subscriptions=subscriptions,
        run_registry=RunRegistry(),
        skill_store=store,
    )
    ws = FakeSocket()
    router._agent_id, router._organization_id, router._workspace_id = "a1", "o1", "w1"
    router._user, router._ws = user, ws
    await registry.register("a1", ws, user=user, workspace_id="w1", ws_id=router._ws_id)
    subscriptions[router._ws_id] = set()
    return router, ws


def _frame(raw: dict):
    return parse_frame(json.dumps(raw))


async def test_skill_frames_crud_upload_share_and_permissions():
    store = InMemorySkillStore()
    ana = User(user_id="ana", user_name="Ana", workspace_role="member")
    router, ws = await _router(store, ana)

    await router.route(
        ws, _frame({"id": "c1", "type": "skill.create", "payload": {"name": "Atas", "description": "atas de reunião", "body": BODY}})
    )
    md = "---\nname: Follow-up\ndescription: e-mail de follow-up\n---\nEscreva curto."
    await router.route(ws, _frame({"id": "c2", "type": "skill.create", "payload": {"markdown": md, "filename": "follow-up.md"}}))
    await router.route(ws, _frame({"id": "c3", "type": "skill.create", "payload": {"markdown": "sem front matter"}}))
    acks = {f["payload"]["ack_id"]: f["payload"] for f in ws.frames("ack")}
    assert acks["c1"]["ok"] and acks["c2"]["ok"] and acks["c3"]["error"]["code"] == "INVALID_PAYLOAD"

    await router.route(ws, _frame({"id": "l1", "type": "skill.list", "payload": {}}))
    result = ws.frames("skill.list.result")[-1]["payload"]
    assert result["available"] and result["in_workspace"] and not result["can_manage_workspace"]
    by_name = {s["name"]: s for s in result["skills"]}
    assert set(by_name) == {"Atas", "Follow-up"}

    atas = by_name["Atas"]["id"]
    await router.route(ws, _frame({"id": "u1", "type": "skill.update", "payload": {"skill_id": atas, "enabled": False}}))
    await router.route(ws, _frame({"id": "s1", "type": "skill.update", "payload": {"skill_id": atas, "scope": "workspace"}}))
    assert ws.frames("ack")[-1]["payload"]["ok"] is True
    shared = ws.frames("skill.upsert")[-1]["payload"]["skill"]
    assert shared["scope"] == "workspace" and shared["enabled"] is False and shared["author_id"] == "ana"

    bruno = User(user_id="bruno", workspace_role="member")
    router_b, ws_b = await _router(store, bruno)
    await router_b.route(ws_b, _frame({"id": "d1", "type": "skill.delete", "payload": {"skill_id": atas}}))
    assert ws_b.frames("ack")[-1]["payload"]["error"]["code"] == "FORBIDDEN"
    carla = User(user_id="carla", workspace_role="manager")
    router_c, ws_c = await _router(store, carla)
    await router_c.route(ws_c, _frame({"id": "d2", "type": "skill.delete", "payload": {"skill_id": atas}}))
    assert ws_c.frames("ack")[-1]["payload"]["ok"] is True
    assert ws.frames("skill.deleted")[-1]["payload"]["skill_id"] == atas


async def test_skill_list_unavailable_without_store():
    router, ws = await _router(None, User(user_id="u1"))
    await router.route(ws, _frame({"id": "l1", "type": "skill.list", "payload": {}}))
    assert ws.frames("skill.list.result")[0]["payload"]["available"] is False
