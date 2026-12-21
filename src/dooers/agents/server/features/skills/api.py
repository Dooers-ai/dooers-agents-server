"""Handler-facing skills of one agent, bound to one person (agent + org + workspace + user)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from dooers.agents.server.features.memory.models import MemoryOwner
from dooers.agents.server.features.skills.models import (
    SKILL_MAX_PER_OWNER,
    SKILL_SCOPES,
    SkillError,
    SkillRecord,
    check_no_secrets,
    name_key,
    normalize_body,
    normalize_description,
    normalize_name,
    parse_skill_markdown,
    skill_to_markdown,
)
from dooers.agents.server.features.skills.store import SkillStore, new_skill_id

logger = logging.getLogger(__name__)

#: Called after a write so open sockets refresh (``skill.upsert`` / ``skill.deleted``).
SkillNotifier = Callable[[str, SkillRecord | None, str | None], Awaitable[None]]

#: Skills listed in the agent's prompt (name + description only); the rest stay in the panel.
CATALOG_LIMIT = 40


class SkillsUnavailableError(RuntimeError):
    """Raised when skills cannot be used for this turn (no store, guest)."""


class AgentSkills:
    """``memory.skills`` inside a handler.

    The owner always comes from the trusted turn context: a model tool passes only a name,
    description, body or ``skill_id``. Whatever the agent saves is personal; moving a skill to
    the workspace is a person's action (:meth:`share`, from a button or the panel).
    """

    def __init__(
        self,
        store: SkillStore | None,
        owner: MemoryOwner,
        *,
        notifier: SkillNotifier | None = None,
        thread_id: str | None = None,
    ) -> None:
        self._store = store
        self._owner = owner
        self._notify = notifier
        self._thread_id = thread_id

    @property
    def owner(self) -> MemoryOwner:
        return self._owner

    @property
    def available(self) -> bool:
        return self._store is not None and not self._owner.is_anonymous

    def _require(self) -> SkillStore:
        if self._store is None:
            raise SkillsUnavailableError("skills are not configured for this agent")
        if self._owner.is_anonymous:
            raise SkillsUnavailableError("skills are not available for anonymous users")
        return self._store

    def _scope(self, scope: str | None) -> str:
        value = (scope or "user").strip().lower()
        if value not in SKILL_SCOPES:
            raise SkillError(f"scope must be one of {', '.join(SKILL_SCOPES)}")
        if value == "workspace" and not self._owner.workspace_id:
            raise SkillError("this conversation has no workspace to share the skill with")
        return value

    # --- reading ------------------------------------------------------------------------

    async def list(self, *, enabled_only: bool = False) -> list[SkillRecord]:
        if not self.available:
            return []
        return await self._require().list(self._owner, enabled_only=enabled_only)

    async def catalog(self, *, limit: int = CATALOG_LIMIT) -> list[SkillRecord]:
        """Enabled skills for the prompt: personal first, then the workspace's, most used first."""
        return (await self.list(enabled_only=True))[: max(0, limit)]

    async def get(self, skill_id: str) -> SkillRecord | None:
        if not self.available:
            return None
        record = await self._require().get(str(skill_id or "").strip())
        if record is None or not self.owns(record):
            return None
        return record

    async def load(self, skill_id: str) -> SkillRecord | None:
        """Read a skill to follow it now (counts as a use). Disabled skills are not loaded."""
        record = await self.get(skill_id)
        if record is None or not record.enabled:
            return None
        try:
            await self._require().touch(record.id)
        except Exception:  # noqa: BLE001 — usage counters never fail a turn
            logger.exception("skill touch failed")
        return record

    async def export(self, skill_id: str) -> str | None:
        """The skill as a ``.md`` file (front matter + instructions)."""
        record = await self.get(skill_id)
        return skill_to_markdown(record.name, record.description, record.body) if record else None

    # --- writing ------------------------------------------------------------------------

    async def save(
        self,
        name: str,
        description: str,
        body: str,
        *,
        scope: str = "user",
        created_by: str = "assistant",
        manager: bool = False,
    ) -> tuple[SkillRecord, bool]:
        """Create a skill, or update the one with the same name in that scope.

        Returns ``(record, created)``. The agent's own saves use the default ``scope="user"``.
        """
        store = self._require()
        clean_name = normalize_name(name)
        clean_desc = normalize_description(description)
        clean_body = normalize_body(body)
        check_no_secrets(clean_name, clean_desc, clean_body)
        scope_value = self._scope(scope)
        existing = await store.find_by_name(self._owner, scope_value, clean_name)
        if existing is not None:
            if not self.can_modify(existing, manager=manager):
                raise SkillError("a workspace skill with this name already exists; only managers and its author edit it")
            updated = await store.update(existing.id, {"name": clean_name, "description": clean_desc, "body": clean_body})
            record = updated or existing
            await self._emit("upsert", record)
            return record, False
        if len(await store.list(self._owner, scopes=(scope_value,))) >= SKILL_MAX_PER_OWNER:
            raise SkillError(f"limit of {SKILL_MAX_PER_OWNER} skills reached; delete one first")
        now = datetime.now(UTC)
        agent, org, ws, user = self._owner.scope_key(scope_value)
        record = SkillRecord(
            id=new_skill_id(),
            agent_id=agent,
            organization_id=org,
            workspace_id=ws,
            user_id=user,
            scope=scope_value,  # type: ignore[arg-type]
            name=clean_name,
            description=clean_desc,
            body=clean_body,
            created_by=created_by,
            author_id=self._owner.user_id,
            author_name=self._owner.user_name,
            source_thread_id=self._thread_id,
            created_at=now,
            updated_at=now,
        )
        await store.create(record)
        await self._emit("upsert", record)
        return record, True

    async def import_markdown(
        self,
        text: str,
        *,
        scope: str = "user",
        fallback_name: str = "",
        created_by: str = "",
        manager: bool = False,
    ) -> tuple[SkillRecord, bool]:
        """Add a skill from an uploaded ``.md`` file (same name in that scope → replaced)."""
        name, description, body = parse_skill_markdown(text, fallback_name=fallback_name)
        return await self.save(
            name,
            description,
            body,
            scope=scope,
            created_by=created_by or f"user:{self._owner.user_id}",
            manager=manager,
        )

    async def update(
        self,
        skill_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        body: str | None = None,
        enabled: bool | None = None,
    ) -> SkillRecord | None:
        store = self._require()
        record = await self.get(skill_id)
        if record is None:
            return None
        fields: dict[str, Any] = {}
        if name is not None:
            fields["name"] = normalize_name(name)
            if name_key(fields["name"]) != name_key(record.name):
                clash = await store.find_by_name(self._owner, record.scope, fields["name"])
                if clash is not None and clash.id != record.id:
                    raise SkillError("another skill already has this name")
        if description is not None:
            fields["description"] = normalize_description(description)
        if body is not None:
            fields["body"] = normalize_body(body)
        check_no_secrets(*(str(v) for k, v in fields.items() if k in ("name", "description", "body")))
        if enabled is not None:
            fields["enabled"] = bool(enabled)
        if not fields:
            return record
        updated = await store.update(record.id, fields)
        if updated is not None:
            await self._emit("upsert", updated)
        return updated

    async def delete(self, skill_id: str) -> bool:
        store = self._require()
        record = await self.get(skill_id)
        if record is None:
            return False
        deleted = await store.delete(record.id)
        if deleted:
            await self._emit("deleted", record)
        return deleted

    async def share(self, skill_id: str) -> SkillRecord | None:
        """Move one of the caller's personal skills into the workspace (every member's agent uses it).

        Always an explicit human action — a button in the chat or the panel. Returns ``None`` when
        it is not the caller's personal skill or there is no workspace; raises :class:`SkillError`
        when the workspace already has a skill with that name.
        """
        store = self._require()
        record = await self.get(skill_id)
        if record is None or record.scope != "user" or not self._owner.workspace_id:
            return None
        if await store.find_by_name(self._owner, "workspace", record.name) is not None:
            raise SkillError("the workspace already has a skill with this name; rename this one first")
        _, _, ws, user = self._owner.scope_key("workspace")
        moved = await store.update(record.id, {"scope": "workspace", "workspace_id": ws, "user_id": user})
        if moved is None:
            return None
        # Personal → workspace: the owner's other tabs drop it, every member's tabs add it.
        await self._emit("deleted", record)
        await self._emit("upsert", moved)
        return moved

    # --- permissions --------------------------------------------------------------------

    def can_modify(self, record: SkillRecord, *, manager: bool) -> bool:
        """Personal skill: its owner. Workspace skill: managers, and the person who added it."""
        if not self.owns(record):
            return False
        if record.scope != "workspace":
            return True
        return manager or (bool(record.author_id) and record.author_id == self._owner.user_id)

    def owns(self, record: SkillRecord) -> bool:
        if record.scope == "workspace" and not self._owner.workspace_id:
            return False
        key = self._owner.scope_key(record.scope)
        return (record.agent_id, record.organization_id, record.workspace_id, record.user_id) == key

    async def _emit(self, action: str, record: SkillRecord) -> None:
        if self._notify is None:
            return
        try:
            await self._notify(action, record, self._owner.user_id)
        except Exception:  # noqa: BLE001 — notification must never fail a write
            logger.exception("skill notification failed")


def format_skill_catalog(records: list[SkillRecord]) -> str:
    """One line per skill (id, scope, name — description) for a system prompt."""
    lines = []
    for record in records:
        tag = "workspace" if record.scope == "workspace" else "personal"
        lines.append(f"- `{record.id}` ({tag}) {record.name} — {record.description}")
    return "\n".join(lines)
