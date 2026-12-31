"""Handler-facing skills of one agent, bound to one person (agent + org + workspace + user)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from dooers.agents.server.features.memory.models import MemoryOwner
from dooers.agents.server.features.skills.blobs import SkillBlobError
from dooers.agents.server.features.skills.bundle import (
    BundleEntry,
    build_bundle,
    check_bundle_secrets,
    looks_like_zip,
    manifest,
    normalize_path,
    read_zip,
    write_zip,
)
from dooers.agents.server.features.skills.models import (
    SKILL_MAX_AGENT_BYTES,
    SKILL_MAX_BUNDLE_BYTES,
    SKILL_MAX_FILES,
    SKILL_MAX_PER_OWNER,
    SKILL_MD,
    SKILL_SCOPES,
    SKILL_TRASH_DAYS,
    SkillError,
    SkillFile,
    SkillRecord,
    SkillVersion,
    check_no_secrets,
    name_key,
    normalize_body,
    normalize_description,
    normalize_name,
    normalize_secret_names,
    parse_skill_md,
    rewrite_skill_md,
    skill_scope_key,
    skill_to_markdown,
    slugify,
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

    Agent-wide skills (``scope="agent"``) are written only by whoever configures the agent
    (``configurator=True``: its creator, org admins) and are followed for everyone who uses it —
    any channel, guests and anonymous people included — but listed only to configurators.
    """

    def __init__(
        self,
        store: SkillStore | None,
        owner: MemoryOwner,
        *,
        notifier: SkillNotifier | None = None,
        thread_id: str | None = None,
        configurator: bool = False,
    ) -> None:
        self._store = store
        self._owner = owner
        self._notify = notifier
        self._thread_id = thread_id
        self._configurator = bool(configurator)

    @property
    def owner(self) -> MemoryOwner:
        return self._owner

    @property
    def available(self) -> bool:
        """Personal / workspace skills can be read and written (a signed-in person)."""
        return self._store is not None and not self._owner.is_anonymous

    @property
    def configurator(self) -> bool:
        """Whoever configures the agent: sees and edits its agent-wide skills."""
        return self._configurator and self.available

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
        if value == "agent" and not self.configurator:
            raise SkillError("only who configures the agent adds skills for everyone")
        return value

    def _listed_scopes(self) -> tuple[str, ...]:
        return ("agent", "user", "workspace") if self.configurator else ("user", "workspace")

    def _followed_scopes(self) -> tuple[str, ...]:
        # Everyone follows the agent's own skills; only signed-in people have personal/workspace ones.
        return ("agent",) if self._owner.is_anonymous else ("agent", "user", "workspace")

    # --- reading ------------------------------------------------------------------------

    async def list(self, *, enabled_only: bool = False) -> list[SkillRecord]:
        """Skills this person sees in a panel (agent-wide ones only for configurators)."""
        if not self.available:
            return []
        return await self._require().list(self._owner, scopes=self._listed_scopes(), enabled_only=enabled_only)

    async def catalog(self, *, limit: int = CATALOG_LIMIT) -> list[SkillRecord]:
        """Enabled skills the agent follows in this turn: the agent's own, personal, workspace."""
        if self._store is None:
            return []
        rows = await self._store.list(self._owner, scopes=self._followed_scopes(), enabled_only=True)
        return rows[: max(0, limit)]

    async def get(self, skill_id: str, *, include_trash: bool = False) -> SkillRecord | None:
        """A skill this person can see and manage (agent-wide ones only for configurators)."""
        if not self.available:
            return None
        record = await self._require().get(str(skill_id or "").strip())
        if record is None or not self.owns(record):
            return None
        if record.deleted_at is not None and not include_trash:
            return None
        if record.scope == "agent" and not self.configurator:
            return None
        return record

    async def _followed(self, skill_id: str) -> SkillRecord | None:
        if self._store is None:
            return None
        record = await self._store.get(str(skill_id or "").strip())
        if record is None or record.deleted_at is not None or not record.enabled:
            return None
        if record.scope not in self._followed_scopes() or not self.owns(record):
            return None
        return record

    async def load(self, skill_id: str, *, count_use: bool = True) -> SkillRecord | None:
        """Read a skill to follow it now (counts as a use unless ``count_use=False``, e.g. when
        replaying one already loaded in the thread). Disabled skills are not loaded.

        Agent-wide skills load for everyone, guests and anonymous people included.
        """
        record = await self._followed(skill_id)
        if record is None or not count_use:
            return record
        try:
            await self._store.touch(record.id)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 — usage counters never fail a turn
            logger.exception("skill touch failed")
        return record

    async def export(self, skill_id: str) -> str | None:
        """The skill's ``SKILL.md`` (front matter + instructions)."""
        record = await self.get(skill_id)
        if record is None:
            return None
        version = await self._current_version(record)
        return version.skill_md

    # --- versions and files --------------------------------------------------------------

    async def _current_version(self, record: SkillRecord) -> SkillVersion:
        """The active version; skills saved before versions existed get their v1 on first use."""
        store = self._store
        assert store is not None
        version = await store.get_version(record.id, record.version)
        if version is not None:
            return version
        version = SkillVersion(
            skill_id=record.id,
            agent_id=record.agent_id,
            number=record.version,
            skill_md=skill_to_markdown(record.name, record.description, record.body, slug=record.slug, secrets=record.secrets),
            created_by=record.created_by,
            author_name=record.author_name,
            note="",
            created_at=record.updated_at,
        )
        await store.add_version(version)
        return version

    async def versions(self, skill_id: str) -> list[SkillVersion]:
        record = await self.get(skill_id)
        if record is None:
            return []
        await self._current_version(record)
        return await self._require().list_versions(record.id)

    async def files(self, skill_id: str, *, follow: bool = False, version: int | None = None) -> list[SkillFile] | None:
        """Files of a skill version besides ``SKILL.md`` (``follow=True``: a skill the agent follows now)."""
        record = await (self._followed(skill_id) if follow else self.get(skill_id))
        if record is None:
            return None
        found = await self._version(record, version)
        return found.files if found else None

    async def _version(self, record: SkillRecord, number: int | None) -> SkillVersion | None:
        if number is None or number == record.version:
            return await self._current_version(record)
        return await self._store.get_version(record.id, int(number))  # type: ignore[union-attr]

    async def read_file(self, skill_id: str, path: str, *, follow: bool = False, version: int | None = None) -> tuple[bytes, str] | None:
        """``(content, mime)`` of one file of a skill (``SKILL.md`` included), or ``None``."""
        record = await (self._followed(skill_id) if follow else self.get(skill_id))
        if record is None:
            return None
        found = await self._version(record, version)
        if found is None:
            return None
        clean = normalize_path(path)
        if clean == SKILL_MD:
            return found.skill_md.encode(), "text/markdown"
        entry = next((f for f in found.files if f.path == clean), None)
        if entry is None:
            return None
        data = await self._store.blobs.get(record.agent_id, entry.sha256)  # type: ignore[union-attr]
        return (data, entry.mime) if data is not None else None

    async def bundle(self, skill_id: str, *, follow: bool = True) -> tuple[SkillRecord, list[tuple[str, bytes]]] | None:
        """Every file of the active version, ``SKILL.md`` first — what a sandbox gets in ``/skills/<slug>/``."""
        record = await (self._followed(skill_id) if follow else self.get(skill_id))
        if record is None:
            return None
        version = await self._current_version(record)
        out: list[tuple[str, bytes]] = [(SKILL_MD, version.skill_md.encode())]
        for entry in version.files:
            data = await self._store.blobs.get(record.agent_id, entry.sha256)  # type: ignore[union-attr]
            if data is None:
                raise SkillError(f"file {entry.path} of this skill is missing from storage")
            out.append((entry.path, data))
        return record, out

    async def export_file(self, skill_id: str, *, version: int | None = None) -> tuple[str, bytes, str] | None:
        """``(filename, content, mime)``: ``<slug>.zip`` (the Agent Skills folder) or ``<slug>.md``
        when the skill is ``SKILL.md`` alone."""
        record = await self.get(skill_id)
        if record is None:
            return None
        found = await self._version(record, version)
        if found is None:
            return None
        if not found.files:
            return f"{record.slug}.md", found.skill_md.encode(), "text/markdown"
        files = []
        for entry in found.files:
            data = await self._store.blobs.get(record.agent_id, entry.sha256)  # type: ignore[union-attr]
            if data is None:
                raise SkillError(f"file {entry.path} of this skill is missing from storage")
            files.append((entry.path, data))
        return f"{record.slug}.zip", write_zip(record.slug, found.skill_md, files), "application/zip"

    async def usage(self) -> tuple[int, int]:
        """``(bytes used by this agent's skill files, limit)`` — every version counted once per file."""
        if self._store is None:
            return 0, SKILL_MAX_AGENT_BYTES
        sizes = await self._store.file_sizes(self._owner.agent_id)
        return sum(sizes.values()), SKILL_MAX_AGENT_BYTES

    async def _store_files(self, agent_id: str, entries: list[BundleEntry]) -> list[SkillFile]:
        store = self._require()
        files = manifest(entries)
        if not files:
            return []
        if not store.blobs.available:
            raise SkillError("this agent has no file storage: upload just a SKILL.md, or ask its creator to enable storage")
        known = await store.file_sizes(agent_id)
        extra = sum({f.sha256: f.size for f in files if f.sha256 not in known}.values())
        if sum(known.values()) + extra > SKILL_MAX_AGENT_BYTES:
            raise SkillError(f"the agent's skills would use more than {SKILL_MAX_AGENT_BYTES // (1024**3)} GB; delete old skills first")
        try:
            for entry, meta in zip(entries, files, strict=True):
                if meta.sha256 not in known:
                    await store.blobs.put(agent_id, meta.sha256, entry.data, meta.mime)
        except SkillBlobError as exc:
            raise SkillError(str(exc)) from exc
        return files

    async def _write_version(
        self,
        record: SkillRecord,
        *,
        skill_md: str,
        files: list[SkillFile],
        note: str,
        created_by: str,
        first: bool,
    ) -> SkillRecord:
        """Store a new version of ``record`` (already validated) and point the skill at it."""
        store = self._require()
        meta = parse_skill_md(skill_md, fallback_name=record.name)
        number = 1 if first else record.version + 1
        version = SkillVersion(
            skill_id=record.id,
            agent_id=record.agent_id,
            number=number,
            skill_md=skill_md,
            files=files,
            total_bytes=sum(f.size for f in files),
            created_by=created_by,
            author_name=self._owner.user_name,
            note=note,
            created_at=datetime.now(UTC),
        )
        fields = {
            "name": meta.title,
            "slug": meta.slug,
            "description": meta.description,
            "body": meta.body,
            "secrets": meta.secrets,
            "version": number,
            "file_count": len(files),
            "total_bytes": version.total_bytes,
        }
        if first:
            record = record.model_copy(update={**fields})
            await store.create(record)
            await store.add_version(version)
            return record
        await self._current_version(record)
        await store.add_version(version)
        updated = await store.update(record.id, fields)
        return updated or record

    def _new_record(self, scope_value: str, *, name: str, created_by: str) -> SkillRecord:
        now = datetime.now(UTC)
        agent, org, ws, user = skill_scope_key(self._owner, scope_value)
        return SkillRecord(
            id=new_skill_id(),
            agent_id=agent,
            organization_id=org,
            workspace_id=ws,
            user_id=user,
            scope=scope_value,  # type: ignore[arg-type]
            name=name,
            body="-",
            created_by=created_by,
            author_id=self._owner.user_id,
            author_name=self._owner.user_name,
            source_thread_id=self._thread_id,
            created_at=now,
            updated_at=now,
        )

    async def _upsert(
        self,
        *,
        scope_value: str,
        title: str,
        build_md: Callable[[SkillRecord | None, str], str],
        files: list[SkillFile] | None,
        note: str,
        created_by: str,
        manager: bool,
    ) -> tuple[SkillRecord, bool]:
        """Create the skill named ``title`` in that scope, or add a version to the existing one.
        ``files=None`` keeps the files of the current version."""
        store = self._require()
        existing = await store.find_by_name(self._owner, scope_value, title)
        if existing is not None:
            if not self.can_modify(existing, manager=manager):
                raise SkillError("a skill with this name already exists there and you cannot edit it")
            current = await self._current_version(existing)
            skill_md = build_md(existing, current.skill_md)
            keep = current.files if files is None else files
            if skill_md == current.skill_md and [f.model_dump() for f in keep] == [f.model_dump() for f in current.files]:
                return existing, False
            record = await self._write_version(existing, skill_md=skill_md, files=keep, note=note, created_by=created_by, first=False)
            await self._emit("upsert", record)
            return record, False
        if len(await store.list(self._owner, scopes=(scope_value,))) >= SKILL_MAX_PER_OWNER:
            raise SkillError(f"limit of {SKILL_MAX_PER_OWNER} skills reached; delete one first")
        record = self._new_record(scope_value, name=title, created_by=created_by)
        record = await self._write_version(
            record, skill_md=build_md(None, ""), files=files or [], note=note, created_by=created_by, first=True
        )
        await self._emit("upsert", record)
        return record, True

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
        files: dict[str, str | None] | None = None,
        secrets: list[str] | None = None,
    ) -> tuple[SkillRecord, bool]:
        """Create a skill, or add a version to the one with the same name in that scope.

        ``files`` (text files the agent writes, e.g. ``{"scripts/run.py": "..."}``) are added to
        or replace the current ones; a ``None`` value removes that file. Returns ``(record, created)``.
        The agent's own saves use the default ``scope="user"``.
        """
        store = self._require()
        clean_name = normalize_name(name)
        clean_desc = normalize_description(description)
        clean_body = normalize_body(body)
        check_no_secrets(clean_name, clean_desc, clean_body)
        declared = normalize_secret_names(secrets) if secrets is not None else None
        scope_value = self._scope(scope)

        def build(existing: SkillRecord | None, previous: str) -> str:
            keep_secrets = declared if declared is not None else (existing.secrets if existing else [])
            slug = existing.slug if existing else slugify(clean_name)
            return rewrite_skill_md(previous, title=clean_name, slug=slug, description=clean_desc, body=clean_body, secrets=keep_secrets)

        new_files: list[SkillFile] | None = None
        if files:
            existing = await store.find_by_name(self._owner, scope_value, clean_name)
            current = await self._current_version(existing) if existing is not None else None
            by_path = {f.path: f for f in (current.files if current else [])}
            add: list[BundleEntry] = []
            for raw_path, text in files.items():
                path = normalize_path(raw_path)
                if path is None or path == SKILL_MD:
                    raise SkillError(f"invalid file path {raw_path!r}")
                if text is None:
                    by_path.pop(path, None)
                    continue
                add.append(BundleEntry(path, str(text).encode()))
            check_bundle_secrets(add)
            stored = await self._store_files(self._owner.agent_id, add)
            for entry in stored:
                by_path[entry.path] = entry
            if len(by_path) > SKILL_MAX_FILES or sum(f.size for f in by_path.values()) > SKILL_MAX_BUNDLE_BYTES:
                raise SkillError("the skill would exceed its file limits")
            new_files = sorted(by_path.values(), key=lambda f: f.path)
        return await self._upsert(
            scope_value=scope_value,
            title=clean_name,
            build_md=build,
            files=new_files,
            note="saved by the agent" if created_by == "assistant" else "edited",
            created_by=created_by,
            manager=manager,
        )

    async def import_file(
        self,
        data: bytes,
        *,
        filename: str = "",
        scope: str = "user",
        created_by: str = "",
        manager: bool = False,
    ) -> tuple[SkillRecord, bool]:
        """Add a skill from an upload: a ``.zip`` of the skill folder, or a ``SKILL.md``/``.md`` file.
        A skill with the same name in that scope gets a new version (its files replaced)."""
        if len(data) > SKILL_MAX_BUNDLE_BYTES:
            raise SkillError(f"the file is larger than {SKILL_MAX_BUNDLE_BYTES // (1024 * 1024)} MB")
        if looks_like_zip(data):
            skill_md, others = build_bundle(read_zip(data))
        else:
            try:
                skill_md = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SkillError("upload a .zip of the skill folder or a SKILL.md text file") from exc
            others = []
        stem = (filename or "").rsplit("/", 1)[-1]
        for suffix in (".zip", ".md", ".markdown"):
            if stem.lower().endswith(suffix):
                stem = stem[: -len(suffix)]
        if stem.upper() == "SKILL":
            stem = ""
        meta = parse_skill_md(skill_md, fallback_name=stem)
        check_no_secrets(meta.title, meta.description, meta.body)
        scope_value = self._scope(scope)
        files = await self._store_files(self._owner.agent_id, others)

        def build(existing: SkillRecord | None, previous: str) -> str:
            if not skill_md.lstrip("\ufeff").startswith("---"):
                return skill_to_markdown(meta.title, meta.description, meta.body, slug=meta.slug, secrets=meta.secrets)
            return skill_md.replace("\r\n", "\n").lstrip("\ufeff")

        return await self._upsert(
            scope_value=scope_value,
            title=meta.title,
            build_md=build,
            files=files,
            note="uploaded",
            created_by=created_by or f"user:{self._owner.user_id}",
            manager=manager,
        )

    async def import_markdown(
        self,
        text: str,
        *,
        scope: str = "user",
        fallback_name: str = "",
        created_by: str = "",
        manager: bool = False,
    ) -> tuple[SkillRecord, bool]:
        """Add a skill from an uploaded ``.md`` file (same name in that scope → new version)."""
        return await self.import_file(
            str(text or "").encode(),
            filename=f"{fallback_name}.md" if fallback_name else "",
            scope=scope,
            created_by=created_by,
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
        secrets: list[str] | None = None,
    ) -> SkillRecord | None:
        """Edit a skill: content changes make a new version; ``enabled`` alone does not."""
        store = self._require()
        record = await self.get(skill_id)
        if record is None:
            return None
        new_name = normalize_name(name) if name is not None else record.name
        if name_key(new_name) != name_key(record.name):
            clash = await store.find_by_name(self._owner, record.scope, new_name)
            if clash is not None and clash.id != record.id:
                raise SkillError("another skill already has this name")
        new_desc = normalize_description(description) if description is not None else record.description
        new_body = normalize_body(body) if body is not None else record.body
        new_secrets = normalize_secret_names(secrets) if secrets is not None else record.secrets
        check_no_secrets(new_name, new_desc, new_body)
        if (new_name, new_desc, new_body, new_secrets) != (record.name, record.description, record.body, record.secrets):
            current = await self._current_version(record)
            skill_md = rewrite_skill_md(
                current.skill_md, title=new_name, slug=record.slug, description=new_desc, body=new_body, secrets=new_secrets
            )
            record = await self._write_version(
                record,
                skill_md=skill_md,
                files=current.files,
                note="edited",
                created_by=f"user:{self._owner.user_id}",
                first=False,
            )
        if enabled is not None and bool(enabled) != record.enabled:
            record = await store.update(record.id, {"enabled": bool(enabled)}) or record
        await self._emit("upsert", record)
        return record

    async def restore(self, skill_id: str, number: int) -> SkillRecord | None:
        """Make an old version the current one (as a new version: history is never rewritten)."""
        record = await self.get(skill_id)
        if record is None:
            return None
        old = await self._version(record, int(number))
        if old is None:
            raise SkillError(f"version {number} does not exist")
        if old.number == record.version:
            return record
        record = await self._write_version(
            record,
            skill_md=old.skill_md,
            files=old.files,
            note=f"restored from v{old.number}",
            created_by=f"user:{self._owner.user_id}",
            first=False,
        )
        await self._emit("upsert", record)
        return record

    async def delete(self, skill_id: str) -> bool:
        """Move a skill to the trash (restorable for :data:`SKILL_TRASH_DAYS` days)."""
        store = self._require()
        record = await self.get(skill_id)
        if record is None:
            return False
        trashed = await store.update(record.id, {"deleted_at": datetime.now(UTC)})
        if trashed is not None:
            await self._emit("deleted", record)
        return trashed is not None

    async def trash(self) -> list[SkillRecord]:
        """Skills in this person's trash (agent-wide ones only for configurators)."""
        if not self.available:
            return []
        return await self._require().list_trash(self._owner, scopes=self._listed_scopes())

    async def untrash(self, skill_id: str) -> SkillRecord | None:
        store = self._require()
        record = await self.get(skill_id, include_trash=True)
        if record is None or record.deleted_at is None:
            return None
        clash = await store.find_by_name(self._owner, record.scope, record.name)
        if clash is not None:
            raise SkillError("another skill already has this name; rename or delete it first")
        restored = await store.update(record.id, {"deleted_at": None})
        if restored is not None:
            await self._emit("upsert", restored)
        return restored

    async def purge(self, skill_id: str) -> bool:
        """Delete a skill in the trash for good (its files go at the next clean-up)."""
        record = await self.get(skill_id, include_trash=True)
        if record is None or record.deleted_at is None:
            return False
        await self._require().purge(record.id)
        return True

    # --- secrets the skill's scripts use ------------------------------------------------

    async def granted_secrets(self, skill_id: str) -> list[str]:
        """Declared secrets this person allowed the skill's scripts to use."""
        record = await self._followed(skill_id)
        if record is None or self._owner.is_anonymous or not record.secrets:
            return []
        allowed = await self._store.granted(record.id, self._owner.user_id)  # type: ignore[union-attr]
        return [s for s in record.secrets if s in allowed]

    async def grant_secret(self, skill_id: str, secret: str) -> bool:
        """This person lets the skill's scripts use one of their secrets (a click, never the model)."""
        record = await self._followed(skill_id)
        if record is None or self._owner.is_anonymous or secret not in record.secrets:
            return False
        await self._require().grant(record.id, self._owner.user_id, secret)
        return True

    async def revoke_secret(self, skill_id: str, secret: str) -> bool:
        if self._store is None or self._owner.is_anonymous:
            return False
        record = await self._store.get(str(skill_id or "").strip())
        if record is None or not self.owns(record):
            return False
        await self._store.revoke(record.id, self._owner.user_id, secret)
        return True

    async def share(self, skill_id: str, scope: str = "workspace") -> SkillRecord | None:
        """Move one of the caller's personal skills to the workspace or, for configurators, to the agent.

        ``workspace``: every member's agent uses it. ``agent``: everyone who uses the agent, in any
        channel. Always an explicit human action — a button in the chat or the panel. Returns ``None``
        when it is not the caller's personal skill (or there is no workspace); raises
        :class:`SkillError` when the target already has a skill with that name or the caller may not
        write there.
        """
        store = self._require()
        target = self._scope(scope)
        if target == "user":
            return None
        record = await self.get(skill_id)
        if record is None or record.scope != "user":
            return None
        if await store.find_by_name(self._owner, target, record.name) is not None:
            where = "the agent" if target == "agent" else "the workspace"
            raise SkillError(f"{where} already has a skill with this name; rename this one first")
        _, org, ws, user = skill_scope_key(self._owner, target)
        moved = await store.update(record.id, {"scope": target, "organization_id": org, "workspace_id": ws, "user_id": user})
        if moved is None:
            return None
        # Personal → shared: the owner's other tabs drop it, the new audience's tabs add it.
        await self._emit("deleted", record)
        await self._emit("upsert", moved)
        return moved

    # --- permissions --------------------------------------------------------------------

    def can_modify(self, record: SkillRecord, *, manager: bool) -> bool:
        """Personal: its owner. Workspace: managers and its author. Agent-wide: who configures the agent."""
        if not self.owns(record):
            return False
        if record.scope == "agent":
            return self.configurator
        if record.scope != "workspace":
            return True
        return manager or (bool(record.author_id) and record.author_id == self._owner.user_id)

    def owns(self, record: SkillRecord) -> bool:
        """The record belongs to this agent and, for personal/workspace ones, to this person/workspace."""
        if record.scope == "workspace" and not self._owner.workspace_id:
            return False
        key = skill_scope_key(self._owner, record.scope)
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
        tag = {"workspace": "workspace", "agent": "agent"}.get(record.scope, "personal")
        lines.append(f"- `{record.id}` ({tag}) {record.name} — {record.description}")
    return "\n".join(lines)


async def collect_skill_garbage(store: SkillStore, *, now: datetime | None = None) -> tuple[int, int]:
    """Purge skills that stayed in the trash past :data:`SKILL_TRASH_DAYS`, then delete stored files
    no version references any more (only files older than a day, so an upload in progress is safe).
    Returns ``(skills purged, files deleted)``. Safe to run on every replica."""
    moment = now or datetime.now(UTC)
    purged = 0
    agents = set(await store.agent_ids())
    for record in await store.expired_trash(moment - timedelta(days=SKILL_TRASH_DAYS)):
        await store.purge(record.id)
        agents.add(record.agent_id)
        purged += 1
    deleted = 0
    if not store.blobs.available:
        return purged, deleted
    for agent_id in sorted(agents):
        referenced = await store.file_sizes(agent_id)
        for sha, updated_at in await store.blobs.list(agent_id):
            if sha in referenced or updated_at > moment - timedelta(days=1):
                continue
            try:
                await store.blobs.delete(agent_id, sha)
                deleted += 1
            except Exception:  # noqa: BLE001 — next run retries
                logger.warning("could not delete unused skill file %s", sha)
    return purged, deleted
