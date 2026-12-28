"""Skill storage: PostgreSQL (production) and in-process (tests / local dev)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from dooers.agents.server.features.memory.models import MemoryOwner
from dooers.agents.server.features.skills.blobs import InMemorySkillBlobStore, NoSkillBlobStore, SkillBlobStore
from dooers.agents.server.features.skills.models import SkillFile, SkillRecord, SkillVersion, name_key, skill_scope_key

if TYPE_CHECKING:
    from dooers.agents.server.persistence.postgres import PostgresPersistence

_UPDATABLE = {
    "name",
    "description",
    "body",
    "enabled",
    "scope",
    "organization_id",
    "workspace_id",
    "user_id",
    "slug",
    "version",
    "file_count",
    "total_bytes",
    "secrets",
    "deleted_at",
}


def _now() -> datetime:
    return datetime.now(UTC)


def new_skill_id() -> str:
    return f"sk_{uuid.uuid4().hex[:16]}"


class SkillStore(Protocol):
    #: Files of skill versions (bucket). ``available`` is False when the agent has none.
    blobs: SkillBlobStore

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
    async def list_trash(self, owner: MemoryOwner, *, scopes: tuple[str, ...]) -> list[SkillRecord]: ...
    async def add_version(self, version: SkillVersion) -> None: ...
    async def get_version(self, skill_id: str, number: int) -> SkillVersion | None: ...
    async def list_versions(self, skill_id: str) -> list[SkillVersion]: ...
    async def file_sizes(self, agent_id: str) -> dict[str, int]: ...
    async def expired_trash(self, before: datetime) -> list[SkillRecord]: ...
    async def purge(self, skill_id: str) -> None: ...
    async def agent_ids(self) -> list[str]: ...
    async def granted(self, skill_id: str, user_id: str) -> list[str]: ...
    async def grant(self, skill_id: str, user_id: str, secret: str) -> None: ...
    async def revoke(self, skill_id: str, user_id: str, secret: str) -> None: ...


def _visible(record: SkillRecord, owner: MemoryOwner, scopes: tuple[str, ...], *, trash: bool = False) -> bool:
    if (record.deleted_at is not None) != trash:
        return False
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

    def __init__(self, blobs: SkillBlobStore | None = None) -> None:
        self._rows: dict[str, SkillRecord] = {}
        self._versions: dict[tuple[str, int], SkillVersion] = {}
        self._grants: set[tuple[str, str, str]] = set()
        self.blobs: SkillBlobStore = blobs if blobs is not None else InMemorySkillBlobStore()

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

    async def list_trash(self, owner, *, scopes):
        rows = [r for r in self._rows.values() if _visible(r, owner, scopes, trash=True)]
        return [r.model_copy() for r in sorted(rows, key=lambda r: r.deleted_at or _now(), reverse=True)]

    async def add_version(self, version: SkillVersion) -> None:
        self._versions[(version.skill_id, version.number)] = version.model_copy()

    async def get_version(self, skill_id: str, number: int) -> SkillVersion | None:
        row = self._versions.get((skill_id, number))
        return row.model_copy() if row else None

    async def list_versions(self, skill_id: str) -> list[SkillVersion]:
        rows = [v for (sid, _), v in self._versions.items() if sid == skill_id]
        return [v.model_copy() for v in sorted(rows, key=lambda v: v.number, reverse=True)]

    async def file_sizes(self, agent_id: str) -> dict[str, int]:
        sizes: dict[str, int] = {}
        for version in self._versions.values():
            if version.agent_id == agent_id:
                for f in version.files:
                    sizes[f.sha256] = f.size
        return sizes

    async def expired_trash(self, before: datetime) -> list[SkillRecord]:
        return [r.model_copy() for r in self._rows.values() if r.deleted_at is not None and r.deleted_at < before]

    async def purge(self, skill_id: str) -> None:
        self._rows.pop(skill_id, None)
        for key in [k for k in self._versions if k[0] == skill_id]:
            self._versions.pop(key, None)
        self._grants = {g for g in self._grants if g[0] != skill_id}

    async def agent_ids(self) -> list[str]:
        return sorted({r.agent_id for r in self._rows.values()} | {v.agent_id for v in self._versions.values()})

    async def granted(self, skill_id: str, user_id: str) -> list[str]:
        return sorted(s for (sid, uid, s) in self._grants if sid == skill_id and uid == user_id)

    async def grant(self, skill_id: str, user_id: str, secret: str) -> None:
        self._grants.add((skill_id, user_id, secret))

    async def revoke(self, skill_id: str, user_id: str, secret: str) -> None:
        self._grants.discard((skill_id, user_id, secret))


class PostgresSkillStore:
    """Rows in ``{prefix}skills`` on the SDK persistence pool."""

    _COLUMNS = (
        "id, agent_id, organization_id, workspace_id, user_id, scope, name, description, body, enabled, "
        "created_by, author_id, author_name, source_thread_id, use_count, created_at, updated_at, last_used_at, "
        "slug, version, file_count, total_bytes, secrets, deleted_at"
    )
    _VERSION_COLUMNS = "skill_id, agent_id, number, skill_md, files, total_bytes, created_by, author_name, note, created_at"

    def __init__(self, persistence: PostgresPersistence, blobs: SkillBlobStore | None = None) -> None:
        self._p = persistence
        self._table = f"{persistence._prefix}skills"
        self._versions = f"{persistence._prefix}skill_versions"
        self._grants = f"{persistence._prefix}skill_secret_grants"
        self._idx = persistence._prefix
        self.blobs: SkillBlobStore = blobs if blobs is not None else NoSkillBlobStore()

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
            # 0.45: Agent Skills folders — versions, files, trash, declared secrets.
            for ddl in (
                "slug TEXT NOT NULL DEFAULT ''",
                "version INTEGER NOT NULL DEFAULT 1",
                "file_count INTEGER NOT NULL DEFAULT 0",
                "total_bytes BIGINT NOT NULL DEFAULT 0",
                "secrets JSONB NOT NULL DEFAULT '[]'::jsonb",
                "deleted_at TIMESTAMPTZ",
            ):
                await conn.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS {ddl}")
            await conn.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._versions} (
                    skill_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    skill_md TEXT NOT NULL,
                    files JSONB NOT NULL DEFAULT '[]'::jsonb,
                    total_bytes BIGINT NOT NULL DEFAULT 0,
                    created_by TEXT,
                    author_name TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (skill_id, number)
                )
            """)
            await conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{self._idx}skill_versions_agent ON {self._versions}(agent_id)")
            await conn.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._grants} (
                    skill_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    secret TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (skill_id, user_id, secret)
                )
            """)

    @staticmethod
    def _row(row: Any) -> SkillRecord:
        data = dict(row)
        if isinstance(data.get("secrets"), str):
            data["secrets"] = json.loads(data["secrets"] or "[]")
        return SkillRecord(**data)

    @staticmethod
    def _version_row(row: Any) -> SkillVersion:
        data = dict(row)
        files = data.get("files")
        if isinstance(files, str):
            files = json.loads(files or "[]")
        data["files"] = [SkillFile(**f) for f in files or []]
        return SkillVersion(**data)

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
                    last_used_at, slug, version, file_count, total_bytes, secrets, deleted_at
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24::jsonb,$25)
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
                record.slug,
                record.version,
                record.file_count,
                record.total_bytes,
                json.dumps(record.secrets),
                record.deleted_at,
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
        if "secrets" in clean:
            clean["secrets"] = json.dumps(list(clean["secrets"] or []))
        sets = [f"{key} = ${i}::jsonb" if key == "secrets" else f"{key} = ${i}" for i, key in enumerate(clean, start=2)]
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
                f"SELECT {self._COLUMNS} FROM {self._table} WHERE name_key = $1 AND deleted_at IS NULL AND {clause} LIMIT 1",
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
                WHERE {clause}{enabled_sql} AND deleted_at IS NULL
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

    async def list_trash(self, owner, *, scopes):
        clause, args = self._owner_clause(owner, scopes, 1)
        async with self._pool().acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {self._COLUMNS} FROM {self._table} WHERE {clause} AND deleted_at IS NOT NULL ORDER BY deleted_at DESC LIMIT 200",
                *args,
            )
        return [self._row(r) for r in rows]

    async def add_version(self, version: SkillVersion) -> None:
        async with self._pool().acquire() as conn:
            await conn.execute(
                f"""
                INSERT INTO {self._versions} ({self._VERSION_COLUMNS})
                VALUES ($1,$2,$3,$4,$5::jsonb,$6,$7,$8,$9,$10)
                ON CONFLICT (skill_id, number) DO NOTHING
                """,
                version.skill_id,
                version.agent_id,
                version.number,
                version.skill_md,
                json.dumps([f.model_dump() for f in version.files]),
                version.total_bytes,
                version.created_by,
                version.author_name,
                version.note,
                version.created_at,
            )

    async def get_version(self, skill_id: str, number: int) -> SkillVersion | None:
        async with self._pool().acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {self._VERSION_COLUMNS} FROM {self._versions} WHERE skill_id = $1 AND number = $2",
                skill_id,
                int(number),
            )
        return self._version_row(row) if row else None

    async def list_versions(self, skill_id: str) -> list[SkillVersion]:
        async with self._pool().acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {self._VERSION_COLUMNS} FROM {self._versions} WHERE skill_id = $1 ORDER BY number DESC",
                skill_id,
            )
        return [self._version_row(r) for r in rows]

    async def file_sizes(self, agent_id: str) -> dict[str, int]:
        async with self._pool().acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT DISTINCT f->>'sha256' AS sha, (f->>'size')::bigint AS size
                FROM {self._versions}, jsonb_array_elements(files) AS f
                WHERE agent_id = $1
                """,
                agent_id,
            )
        return {r["sha"]: int(r["size"] or 0) for r in rows}

    async def expired_trash(self, before: datetime) -> list[SkillRecord]:
        async with self._pool().acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {self._COLUMNS} FROM {self._table} WHERE deleted_at IS NOT NULL AND deleted_at < $1 LIMIT 500",
                before,
            )
        return [self._row(r) for r in rows]

    async def purge(self, skill_id: str) -> None:
        async with self._pool().acquire() as conn, conn.transaction():
            await conn.execute(f"DELETE FROM {self._grants} WHERE skill_id = $1", skill_id)
            await conn.execute(f"DELETE FROM {self._versions} WHERE skill_id = $1", skill_id)
            await conn.execute(f"DELETE FROM {self._table} WHERE id = $1", skill_id)

    async def agent_ids(self) -> list[str]:
        async with self._pool().acquire() as conn:
            rows = await conn.fetch(f"SELECT agent_id FROM {self._table} UNION SELECT agent_id FROM {self._versions}")
        return sorted(r["agent_id"] for r in rows)

    async def granted(self, skill_id: str, user_id: str) -> list[str]:
        async with self._pool().acquire() as conn:
            rows = await conn.fetch(
                f"SELECT secret FROM {self._grants} WHERE skill_id = $1 AND user_id = $2 ORDER BY secret",
                skill_id,
                user_id,
            )
        return [r["secret"] for r in rows]

    async def grant(self, skill_id: str, user_id: str, secret: str) -> None:
        async with self._pool().acquire() as conn:
            await conn.execute(
                f"INSERT INTO {self._grants} (skill_id, user_id, secret) VALUES ($1,$2,$3) ON CONFLICT DO NOTHING",
                skill_id,
                user_id,
                secret,
            )

    async def revoke(self, skill_id: str, user_id: str, secret: str) -> None:
        async with self._pool().acquire() as conn:
            await conn.execute(
                f"DELETE FROM {self._grants} WHERE skill_id = $1 AND user_id = $2 AND secret = $3",
                skill_id,
                user_id,
                secret,
            )
