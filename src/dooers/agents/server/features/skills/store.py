"""Skill storage: PostgreSQL (production) and in-process (tests / local dev)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from dooers.agents.server.features.memory.models import MemoryOwner
from dooers.agents.server.features.skills.models import SkillRecord, name_key, skill_scope_key

if TYPE_CHECKING:
    from dooers.agents.server.persistence.postgres import PostgresPersistence

_UPDATABLE = {"name", "description", "body", "enabled", "scope", "organization_id", "workspace_id", "user_id"}


def _now() -> datetime:
    return datetime.now(UTC)


def new_skill_id() -> str:
    return f"sk_{uuid.uuid4().hex[:16]}"


class SkillStore(Protocol):
    async def migrate(self) -> None: ...
    async def create(self, record: SkillRecord) -> SkillRecord: ...
    async def get(self, skill_id: str) -> SkillRecord | None: ...
    async def update(self, skill_id: str, fields: dict[str, Any]) -> SkillRecord | None: ...
    async def delete(self, skill_id: str) -> bool: ...
    async def find_by_name(self, owner: MemoryOwner, scope: str, name: str) -> SkillRecord | None: ...
    async def list(
        self, owner: MemoryOwner, *, scopes: tuple[str, ...] = ("user", "workspace"), enabled_only: bool = False
    ) -> list[SkillRecord]: ...
    async def touch(self, skill_id: str) -> None: ...


def _visible(record: SkillRecord, owner: MemoryOwner, scopes: tuple[str, ...]) -> bool:
    if record.scope not in scopes:
        return False
    if record.scope == "workspace" and not owner.workspace_id:
        return False
    key = skill_scope_key(owner, record.scope)
    return (record.agent_id, record.organization_id, record.workspace_id, record.user_id) == key


_SCOPE_ORDER = {"agent": 0, "user": 1, "workspace": 2}


def _order(records: list[SkillRecord]) -> list[SkillRecord]:
    # The agent's own skills first, then personal, then the workspace's; most used and most recent first.
    return sorted(records, key=lambda r: (_SCOPE_ORDER.get(r.scope, 3), -r.use_count, -r.updated_at.timestamp()))


class InMemorySkillStore:
    """Process-local store. Loses data on restart — use for tests and offline development only."""

    def __init__(self) -> None:
        self._rows: dict[str, SkillRecord] = {}

    async def migrate(self) -> None:
        return None

    async def create(self, record: SkillRecord) -> SkillRecord:
        self._rows[record.id] = record.model_copy()
        return record

    async def get(self, skill_id: str) -> SkillRecord | None:
        row = self._rows.get(skill_id)
        return row.model_copy() if row else None

    async def update(self, skill_id: str, fields: dict[str, Any]) -> SkillRecord | None:
        row = self._rows.get(skill_id)
        if row is None:
            return None
        clean = {k: v for k, v in fields.items() if k in _UPDATABLE}
        updated = row.model_copy(update={**clean, "updated_at": _now()})
        self._rows[skill_id] = updated
        return updated.model_copy()

    async def delete(self, skill_id: str) -> bool:
        return self._rows.pop(skill_id, None) is not None

    async def find_by_name(self, owner: MemoryOwner, scope: str, name: str) -> SkillRecord | None:
        key = name_key(name)
        for row in self._rows.values():
            if _visible(row, owner, (scope,)) and name_key(row.name) == key:
                return row.model_copy()
        return None

    async def list(self, owner, *, scopes=("user", "workspace"), enabled_only=False):
        rows = [r for r in self._rows.values() if _visible(r, owner, scopes) and (r.enabled or not enabled_only)]
        return [r.model_copy() for r in _order(rows)]

    async def touch(self, skill_id: str) -> None:
        row = self._rows.get(skill_id)
        if row is not None:
            self._rows[skill_id] = row.model_copy(update={"use_count": row.use_count + 1, "last_used_at": _now()})


class PostgresSkillStore:
    """Rows in ``{prefix}skills`` on the SDK persistence pool."""

    _COLUMNS = (
        "id, agent_id, organization_id, workspace_id, user_id, scope, name, description, body, enabled, "
        "created_by, author_id, author_name, source_thread_id, use_count, created_at, updated_at, last_used_at"
    )

    def __init__(self, persistence: PostgresPersistence) -> None:
        self._p = persistence
        self._table = f"{persistence._prefix}skills"
        self._idx = persistence._prefix

    def _pool(self):
        pool = self._p._pool
        if pool is None:
            raise RuntimeError("AgentServer database is not connected")
        return pool

    async def migrate(self) -> None:
        async with self._pool().acquire() as conn:
            await conn.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    organization_id TEXT NOT NULL DEFAULT '',
                    workspace_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT 'user',
                    name TEXT NOT NULL,
                    name_key TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    created_by TEXT,
                    author_id TEXT NOT NULL DEFAULT '',
                    author_name TEXT NOT NULL DEFAULT '',
                    source_thread_id TEXT,
                    use_count INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_used_at TIMESTAMPTZ
                )
            """)
            await conn.execute(f"""
                CREATE INDEX IF NOT EXISTS idx_{self._idx}skills_owner
                    ON {self._table}(agent_id, organization_id, workspace_id, user_id, scope)
            """)

    @staticmethod
    def _row(row: Any) -> SkillRecord:
        return SkillRecord(**dict(row))

    @staticmethod
    def _owner_clause(owner: MemoryOwner, scopes: tuple[str, ...], start: int) -> tuple[str, list[Any]]:
        parts: list[str] = []
        args: list[Any] = []
        n = start
        for scope in scopes:
            if scope == "workspace" and not owner.workspace_id:
                continue
            agent, org, ws, user = skill_scope_key(owner, scope)
            parts.append(
                f"(scope = ${n} AND agent_id = ${n + 1} AND organization_id = ${n + 2} AND workspace_id = ${n + 3} AND user_id = ${n + 4})"
            )
            args.extend([scope, agent, org, ws, user])
            n += 5
        if not parts:
            return "FALSE", []
        return "(" + " OR ".join(parts) + ")", args

    async def create(self, record: SkillRecord) -> SkillRecord:
        async with self._pool().acquire() as conn:
            await conn.execute(
                f"""
                INSERT INTO {self._table} (
                    id, agent_id, organization_id, workspace_id, user_id, scope, name, name_key, description, body,
                    enabled, created_by, author_id, author_name, source_thread_id, use_count, created_at, updated_at,
                    last_used_at
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19)
                """,
                record.id,
                record.agent_id,
                record.organization_id,
                record.workspace_id,
                record.user_id,
                record.scope,
                record.name,
                name_key(record.name),
                record.description,
                record.body,
                record.enabled,
                record.created_by,
                record.author_id,
                record.author_name,
                record.source_thread_id,
                record.use_count,
                record.created_at,
                record.updated_at,
                record.last_used_at,
            )
        return record

    async def get(self, skill_id: str) -> SkillRecord | None:
        async with self._pool().acquire() as conn:
            row = await conn.fetchrow(f"SELECT {self._COLUMNS} FROM {self._table} WHERE id = $1", skill_id)
        return self._row(row) if row else None

    async def update(self, skill_id: str, fields: dict[str, Any]) -> SkillRecord | None:
        clean = {k: v for k, v in fields.items() if k in _UPDATABLE}
        if "name" in clean:
            clean["name_key"] = name_key(str(clean["name"]))
        sets = [f"{key} = ${i}" for i, key in enumerate(clean, start=2)]
        sets.append("updated_at = NOW()")
        async with self._pool().acquire() as conn:
            row = await conn.fetchrow(
                f"UPDATE {self._table} SET {', '.join(sets)} WHERE id = $1 RETURNING {self._COLUMNS}",
                skill_id,
                *clean.values(),
            )
        return self._row(row) if row else None

    async def delete(self, skill_id: str) -> bool:
        async with self._pool().acquire() as conn:
            status = await conn.execute(f"DELETE FROM {self._table} WHERE id = $1", skill_id)
        return status.endswith(" 1")

    async def find_by_name(self, owner: MemoryOwner, scope: str, name: str) -> SkillRecord | None:
        clause, args = self._owner_clause(owner, (scope,), 2)
        async with self._pool().acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {self._COLUMNS} FROM {self._table} WHERE name_key = $1 AND {clause} LIMIT 1",
                name_key(name),
                *args,
            )
        return self._row(row) if row else None

    async def list(self, owner, *, scopes=("user", "workspace"), enabled_only=False):
        clause, args = self._owner_clause(owner, scopes, 1)
        enabled_sql = " AND enabled" if enabled_only else ""
        async with self._pool().acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {self._COLUMNS} FROM {self._table}
                WHERE {clause}{enabled_sql}
                ORDER BY CASE scope WHEN 'agent' THEN 0 WHEN 'user' THEN 1 ELSE 2 END, use_count DESC, updated_at DESC
                LIMIT 500
                """,
                *args,
            )
        return [self._row(r) for r in rows]

    async def touch(self, skill_id: str) -> None:
        async with self._pool().acquire() as conn:
            await conn.execute(
                f"UPDATE {self._table} SET use_count = use_count + 1, last_used_at = NOW() WHERE id = $1",
                skill_id,
            )
