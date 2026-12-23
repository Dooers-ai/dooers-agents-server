"""Integration: the long-term memory store against a real PostgreSQL.

Runs only when ``AGENT_TEST_POSTGRES_DSN`` points at a disposable database, e.g.
``postgresql://postgres@127.0.0.1:55432/sdk_test``.
"""

from __future__ import annotations

import os
import uuid
from urllib.parse import urlparse

import pytest

from dooers.agents.server.features.memory import LongTermMemory, MemoryOwner, PostgresMemoryStore
from dooers.agents.server.persistence.postgres import PostgresPersistence

DSN = os.environ.get("AGENT_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENT_TEST_POSTGRES_DSN not set")


@pytest.fixture
async def persistence():
    url = urlparse(DSN)
    p = PostgresPersistence(
        host=url.hostname or "127.0.0.1",
        port=url.port or 5432,
        user=url.username or "postgres",
        database=url.path.lstrip("/"),
        password=url.password or "",
        table_prefix=f"t{uuid.uuid4().hex[:8]}_",
    )
    await p.connect()
    await p.migrate()
    try:
        yield p
    finally:
        async with p._pool.acquire() as conn:
            for table in ("memories", "memory_prefs", "threads", "events", "runs", "settings", "analytics_events"):
                await conn.execute(f"DROP TABLE IF EXISTS {p._prefix}{table} CASCADE")
        await p.disconnect()


async def test_memory_store_sql(persistence):
    store = PostgresMemoryStore(persistence)
    await store.migrate()
    await store.migrate()  # idempotent
    alice = LongTermMemory(store, MemoryOwner("a1", "o1", "w1", "alice"))
    bob = LongTermMemory(store, MemoryOwner("a1", "o1", "w1", "bob"))
    first = await alice.remember("Prefere relatórios curtos em tópicos", kind="preference", tags=["estilo"])
    again = await alice.remember("prefere relatórios CURTOS em tópicos!", tags=["formato"])
    assert again.id == first.id and set(again.tags) == {"estilo", "formato"}
    await alice.remember("Trabalha com finanças corporativas na Acme")
    await alice.remember("O fechamento contábil é no dia 25", scope="workspace", pinned=True)

    found = await alice.recall("qual área de finanças?")
    assert found[0].content.startswith("O fechamento") or "finanças" in found[0].content  # pinned first, then relevance
    assert any("finanças" in m.content for m in found)
    bob_view, _ = await bob.list()
    assert [m.content for m in bob_view] == ["O fechamento contábil é no dia 25"]
    page, more = await alice.list(limit=2)
    assert len(page) == 2 and more is True
    filtered, _ = await alice.list(query="acme")
    assert [m.content for m in filtered] == ["Trabalha com finanças corporativas na Acme"]

    updated = await alice.update(first.id, content="Prefere relatórios em tabelas", pinned=True)
    assert updated and updated.pinned and updated.content == "Prefere relatórios em tabelas"
    assert await alice.forget(first.id) is True
    assert await alice.get(first.id) is None
    assert await bob.forget(filtered[0].id) is False

    prefs = await alice.set_preferences(custom_instructions="Responda em tópicos", about_me="CFO")
    assert prefs.custom_instructions == "Responda em tópicos"
    assert (await alice.preferences()).about_me == "CFO"
    assert (await bob.preferences()).custom_instructions == ""


async def test_memory_author_columns_and_sharing_sql(persistence):
    store = PostgresMemoryStore(persistence)
    # A table from an earlier 0.26 build, without the author columns, is upgraded in place.
    async with persistence._pool.acquire() as conn:
        await conn.execute(
            f"CREATE TABLE {persistence._prefix}memories (id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, "
            "organization_id TEXT NOT NULL DEFAULT '', workspace_id TEXT NOT NULL DEFAULT '', "
            "user_id TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL DEFAULT 'user', kind TEXT NOT NULL DEFAULT 'fact', "
            "content TEXT NOT NULL, dedupe_key TEXT NOT NULL DEFAULT '', tags TEXT[] NOT NULL DEFAULT '{}', "
            "pinned BOOLEAN NOT NULL DEFAULT FALSE, source_thread_id TEXT, source_event_id TEXT, created_by TEXT, "
            "use_count INTEGER NOT NULL DEFAULT 0, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), last_used_at TIMESTAMPTZ, expires_at TIMESTAMPTZ, "
            "deleted_at TIMESTAMPTZ)"
        )
    await store.migrate()
    ana = LongTermMemory(store, MemoryOwner("a1", "o1", "w1", "ana", user_name="Ana"))
    bruno = LongTermMemory(store, MemoryOwner("a1", "o1", "w1", "bruno"))
    personal = await ana.remember("O time usa Notion para specs")
    assert (await ana.get(personal.id)).author_name == "Ana"

    shared = await ana.share(personal.id)
    assert shared is not None and shared.scope == "workspace" and shared.author_id == "ana"
    assert await ana.get(personal.id) is None
    seen, _ = await bruno.list()
    assert [(m.content, m.author_name) for m in seen] == [("O time usa Notion para specs", "Ana")]
    assert bruno.can_modify(seen[0], manager=False) is False
    assert ana.can_modify(seen[0], manager=False) is True
    assert bruno.can_modify(seen[0], manager=True) is True


async def test_skill_store_sql(persistence):
    from dooers.agents.server.features.skills import AgentSkills, PostgresSkillStore, SkillError

    store = PostgresSkillStore(persistence)
    await store.migrate()
    await store.migrate()  # idempotent
    try:
        ana = AgentSkills(store, MemoryOwner("a1", "o1", "w1", "ana", "Ana"))
        bob = AgentSkills(store, MemoryOwner("a1", "o1", "w1", "bob"))
        skill, created = await ana.save("Atas", "atas de reunião", "1. Liste decisões\n2. Donos")
        again, created_again = await ana.save("ATAS", "atas de reunião do time", "1. Decisões")
        assert created and not created_again and again.id == skill.id and again.body == "1. Decisões"
        assert await bob.list() == []
        shared = await ana.share(skill.id)
        assert shared is not None and shared.scope == "workspace" and shared.user_id == ""
        assert [s.id for s in await bob.catalog()] == [skill.id]
        await ana.update(skill.id, enabled=False)
        assert await bob.catalog() == [] and await bob.load(skill.id) is None
        await ana.update(skill.id, enabled=True, name="Atas de reunião")
        loaded = await bob.load(skill.id)
        assert loaded is not None and (await bob.get(skill.id)).use_count == 1
        outra, _ = await ana.save("Outra", "x", "y")
        await ana.save("Terceira", "x", "y")
        with pytest.raises(SkillError):
            await ana.update(outra.id, name="terceira")
        assert await ana.delete(skill.id) is True and await bob.get(skill.id) is None
        # Agent-wide: written by who configures the agent, followed by everyone (guests too), listed only to them.
        creator = AgentSkills(store, MemoryOwner("a1", "o1", "w1", "cris"), configurator=True)
        rule, _ = await creator.save("Tom de voz", "ao responder clientes", "Seja cordial.", scope="agent")
        guest = AgentSkills(store, MemoryOwner("a1", "o1", "", "guest:x"))
        assert [s.id for s in await guest.catalog()] == [rule.id] and await guest.load(rule.id) is not None
        assert (await bob.catalog())[0].id == rule.id and rule.id not in {s.id for s in await bob.list()}
        assert rule.id in {s.id for s in await creator.list()}
        promoted = await creator.share((await creator.save("Rascunho", "x", "y"))[0].id, "agent")
        assert promoted is not None and promoted.organization_id == "" and promoted.scope == "agent"
    finally:
        async with persistence._pool.acquire() as conn:
            for table in ("skills", "skill_versions", "skill_secret_grants"):
                await conn.execute(f"DROP TABLE IF EXISTS {persistence._prefix}{table}")


async def test_skill_versions_files_trash_and_grants_sql(persistence):
    import io
    import zipfile
    from datetime import UTC, datetime, timedelta

    from dooers.agents.server.features.skills import (
        AgentSkills,
        InMemorySkillBlobStore,
        PostgresSkillStore,
        collect_skill_garbage,
    )

    store = PostgresSkillStore(persistence, blobs=InMemorySkillBlobStore())
    await store.migrate()
    try:
        # A table from 0.44 (no version columns) gains them; its rows get a v1 when first read.
        ana = AgentSkills(store, MemoryOwner("a1", "o1", "w1", "ana", "Ana"))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("s/SKILL.md", "---\nname: pdf-forms\ndescription: d\nmetadata:\n  secrets: [GH_TOKEN]\n---\nRun x")
            archive.writestr("s/scripts/x.py", "print(1)")
        skill, created = await ana.import_file(buffer.getvalue(), filename="s.zip")
        assert created and skill.file_count == 1 and skill.secrets == ["GH_TOKEN"] and skill.slug == "pdf-forms"
        assert [f.path for f in await ana.files(skill.id)] == ["scripts/x.py"]
        assert (await ana.read_file(skill.id, "scripts/x.py"))[0] == b"print(1)"
        used, _ = await ana.usage()
        assert used == len(b"print(1)")
        v2 = await ana.update(skill.id, body="Run y")
        assert v2.version == 2 and (await ana.usage())[0] == used
        v3 = await ana.restore(skill.id, 1)
        assert v3.version == 3 and v3.body == "Run x"
        assert [v.number for v in await ana.versions(skill.id)] == [3, 2, 1]
        assert await ana.grant_secret(skill.id, "GH_TOKEN") and await ana.granted_secrets(skill.id) == ["GH_TOKEN"]
        await ana.revoke_secret(skill.id, "GH_TOKEN")
        assert await ana.granted_secrets(skill.id) == []
        assert await ana.delete(skill.id) and await ana.list() == []
        assert [s.id for s in await ana.trash()] == [skill.id]
        await ana.untrash(skill.id)
        await ana.delete(skill.id)
        purged, deleted = await collect_skill_garbage(store, now=datetime.now(UTC) + timedelta(days=31))
        assert purged == 1 and deleted == 1 and await store.get(skill.id) is None
        assert await store.list_versions(skill.id) == []
    finally:
        async with persistence._pool.acquire() as conn:
            for table in ("skills", "skill_versions", "skill_secret_grants"):
                await conn.execute(f"DROP TABLE IF EXISTS {persistence._prefix}{table}")
