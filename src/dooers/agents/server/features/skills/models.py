"""Skills: playbooks that people (or the agent, when asked) add to one agent.

A skill is Markdown instructions loaded on demand — the prompt lists only its name and
description, and the agent reads the body before doing that kind of work. Skills belong to one
agent: they live in the agent's own database, scoped like long-term memory
(:class:`~dooers.agents.server.features.memory.models.MemoryOwner`):

* ``user`` — one person's skill inside one workspace;
* ``workspace`` — shared with every member of the workspace (an explicit human action);
* ``agent`` — set by whoever configures the agent (its creator, org admins) and followed for
  everyone who uses it, in any channel, guests included. Only those people see it.

A skill follows the Agent Skills format (the one Claude uses): a folder with a ``SKILL.md`` at its
root (front matter ``name`` + ``description``, then the instructions) and, optionally, any other
files — reference ``.md``/``.html``, templates, images, scripts. Every change makes a new, immutable
version; the files of a version live in the agent's bucket by content hash (an unchanged file is
stored once), and ``SKILL.md`` itself is kept in the database. To reuse a skill elsewhere, download
it as a ``.zip`` (or ``.md`` when it has no other files) and upload it there.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from dooers.agents.server.features.memory.models import MemoryOwner

SkillScope = Literal["user", "workspace", "agent"]
SKILL_SCOPES: tuple[str, ...] = ("user", "workspace", "agent")

SKILL_MAX_NAME_CHARS = 80
#: Agent Skills ``name``: lowercase letters, digits and hyphens.
SKILL_MAX_SLUG_CHARS = 64
SKILL_MAX_DESCRIPTION_CHARS = 1024
SKILL_MAX_BODY_CHARS = 100_000
#: Files of one skill version (all files, uncompressed), like the Claude API.
SKILL_MAX_BUNDLE_BYTES = 30 * 1024 * 1024
SKILL_MAX_FILES = 500
SKILL_MAX_PATH_CHARS = 255
#: Bucket space of one agent's skills, every version counted once per distinct file.
SKILL_MAX_AGENT_BYTES = 2 * 1024 * 1024 * 1024
#: Deleted skills stay in the trash this long before they (and their files) are purged.
SKILL_TRASH_DAYS = 30
SKILL_MD = "SKILL.md"
#: Skills one person sees in one agent (their own + the workspace's). Keeps the catalog small.
SKILL_MAX_PER_OWNER = 100


class SkillRecord(BaseModel):
    id: str
    agent_id: str
    organization_id: str = ""
    workspace_id: str = ""
    #: Owner for ``user`` scope; ``""`` for ``workspace`` and ``agent`` scopes.
    user_id: str = ""
    scope: SkillScope = "user"
    name: str
    description: str = ""
    body: str
    #: Disabled skills stay in the panel but leave the agent's catalog.
    enabled: bool = True
    #: ``assistant`` when saved by the agent, ``user:<id>`` when written or uploaded in the UI.
    created_by: str | None = None
    #: The person the skill came from (who chatted, or who wrote it). On ``workspace`` skills
    #: this person may edit/delete it besides the managers.
    author_id: str = ""
    author_name: str = ""
    source_thread_id: str | None = None
    use_count: int = 0
    created_at: datetime
    updated_at: datetime
    last_used_at: datetime | None = None
    #: Agent Skills ``name`` (lowercase-hyphen): the folder name in a sandbox (``/skills/<slug>/``)
    #: and in the downloaded ``.zip``.
    slug: str = ""
    #: Active version number (1, 2, ...). Every content change makes a new version.
    version: int = 1
    #: Files besides ``SKILL.md`` in the active version, and their total size.
    file_count: int = 0
    total_bytes: int = 0
    #: Secret names the skill's scripts use (declared in ``SKILL.md``); each person allows them.
    secrets: list[str] = Field(default_factory=list)
    #: Set while the skill is in the trash.
    deleted_at: datetime | None = None

    @model_validator(mode="after")
    def _default_slug(self) -> SkillRecord:
        if not self.slug:
            self.slug = slugify(self.name)
        return self


class SkillFile(BaseModel):
    """One file of a skill version (``SKILL.md`` excluded: it lives in :attr:`SkillVersion.skill_md`)."""

    path: str
    sha256: str
    size: int
    mime: str = "application/octet-stream"


class SkillVersion(BaseModel):
    skill_id: str
    agent_id: str
    number: int
    #: Full ``SKILL.md`` text (front matter + instructions) of this version.
    skill_md: str
    files: list[SkillFile] = Field(default_factory=list)
    total_bytes: int = 0
    created_by: str | None = None
    author_name: str = ""
    #: Short note: ``uploaded``, ``edited``, ``restored from v3``...
    note: str = ""
    created_at: datetime


class SkillError(ValueError):
    """Invalid skill content (empty, too long, looks like it holds a secret, bad file)."""


_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bsk-(?:ant-|proj-|live_|test_)?[A-Za-z0-9_-]{24,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
]


def looks_like_secret(text: str) -> bool:
    return any(p.search(text or "") for p in _SECRET_PATTERNS)


def normalize_name(name: str) -> str:
    text = " ".join(str(name or "").split())
    if not text:
        raise SkillError("skill name is empty")
    if len(text) > SKILL_MAX_NAME_CHARS:
        raise SkillError(f"skill name exceeds {SKILL_MAX_NAME_CHARS} characters")
    return text


def normalize_description(description: str) -> str:
    text = " ".join(str(description or "").split())
    if not text:
        raise SkillError("skill description is empty: say when the agent should use it")
    if len(text) > SKILL_MAX_DESCRIPTION_CHARS:
        raise SkillError(f"skill description exceeds {SKILL_MAX_DESCRIPTION_CHARS} characters")
    return text


def normalize_body(body: str) -> str:
    text = str(body or "").replace("\r\n", "\n").strip()
    if not text:
        raise SkillError("skill instructions are empty")
    if len(text) > SKILL_MAX_BODY_CHARS:
        raise SkillError(f"skill instructions exceed {SKILL_MAX_BODY_CHARS} characters")
    return text


def check_no_secrets(*parts: str) -> None:
    if any(looks_like_secret(p) for p in parts):
        raise SkillError("skills must not contain secrets (API keys, tokens, private keys); keep them in the agent's secrets")


def skill_scope_key(owner: MemoryOwner, scope: str) -> tuple[str, str, str, str]:
    """(agent, org, workspace, user) a row of ``scope`` must match. Agent-wide skills belong to the agent alone."""
    if scope == "agent":
        return (owner.agent_id, "", "", "")
    return owner.scope_key(scope)


def name_key(name: str) -> str:
    """Case/spacing-insensitive key: one skill per name in each scope."""
    return " ".join(str(name or "").lower().split())


_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_RESERVED_SLUG_WORDS = ("anthropic", "claude")
_SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


def slugify(text: str) -> str:
    """An Agent Skills ``name`` from any title: ``"Resumo de Reunião"`` → ``resumo-de-reuniao``."""
    import unicodedata

    plain = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:SKILL_MAX_SLUG_CHARS].strip("-")
    for word in _RESERVED_SLUG_WORDS:
        slug = re.sub(rf"(^|-){word}(-|$)", r"\1\2", slug).strip("-")
        slug = re.sub(r"-{2,}", "-", slug)
    return slug or "skill"


def check_slug(slug: str) -> str:
    value = str(slug or "").strip()
    if not value or len(value) > SKILL_MAX_SLUG_CHARS or not _SLUG_RE.match(value):
        raise SkillError(f"skill name must be lowercase letters, digits and hyphens (up to {SKILL_MAX_SLUG_CHARS})")
    if any(word in value.split("-") for word in _RESERVED_SLUG_WORDS):
        raise SkillError("skill name cannot use the reserved words 'anthropic' or 'claude'")
    return value


def normalize_secret_names(values: Any) -> list[str]:
    if values is None or values == "":
        return []
    items = [values] if isinstance(values, str) else list(values) if isinstance(values, (list, tuple)) else None
    if items is None:
        raise SkillError("secrets must be a list of names like GITHUB_TOKEN")
    names: list[str] = []
    for item in items:
        for part in str(item).replace(",", " ").split():
            if not _SECRET_NAME_RE.match(part):
                raise SkillError(f"invalid secret name {part!r}: use UPPER_SNAKE_CASE like GITHUB_TOKEN")
            if part not in names:
                names.append(part)
    return names[:20]


class SkillMeta(BaseModel):
    """What ``SKILL.md`` says about the skill."""

    slug: str
    title: str
    description: str
    body: str
    secrets: list[str] = Field(default_factory=list)


def _split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    raw = str(text or "").replace("\r\n", "\n").lstrip("\ufeff")
    if not raw.startswith("---\n"):
        return {}, raw
    end = raw.find("\n---", 3)
    if end == -1:
        raise SkillError("the file opens a front matter block (---) but never closes it")
    header = raw[4:end]
    rest = raw[end + 4 :]
    if rest and not rest.startswith("\n"):
        raise SkillError("the front matter block must end with a line containing only ---")
    try:
        import yaml  # type: ignore[import-untyped]

        meta = yaml.safe_load(header) or {}
    except Exception as exc:  # noqa: BLE001 — any YAML error is a bad file
        raise SkillError(f"the front matter is not valid YAML: {exc}") from exc
    if not isinstance(meta, dict):
        raise SkillError("the front matter must be key: value pairs")
    return {str(k).strip().lower(): v for k, v in meta.items()}, rest[1:] if rest.startswith("\n") else rest


def parse_skill_md(text: str, *, fallback_name: str = "") -> SkillMeta:
    """Read a ``SKILL.md`` (Agent Skills front matter + instructions). Raises :class:`SkillError`.

    ``name`` may be an Agent Skills name (``pdf-forms``) or, in files written before, a free title;
    the display title comes from ``metadata.title`` (set by our downloads) or the name itself.
    Secret names the scripts use come from ``metadata.secrets`` (or a top-level ``secrets``).
    """
    meta, body = _split_front_matter(text)
    extra = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
    extra = {str(k).strip().lower(): v for k, v in extra.items()}
    raw_name = str(meta.get("name") or meta.get("title") or meta.get("id") or fallback_name or "").strip()
    title = str(extra.get("title") or "").strip() or raw_name
    slug = raw_name if _SLUG_RE.match(raw_name or "") else slugify(raw_name or title)
    description = meta.get("description", "")
    if isinstance(description, (list, dict)):
        raise SkillError("description must be text")
    secrets = normalize_secret_names(extra.get("secrets", meta.get("secrets")))
    return SkillMeta(
        slug=check_slug(slug),
        title=normalize_name(title),
        description=normalize_description(str(description or "")),
        body=normalize_body(body),
        secrets=secrets,
    )


def parse_skill_markdown(text: str, *, fallback_name: str = "") -> tuple[str, str, str]:
    """``(title, description, body)`` from a ``SKILL.md``/``.md`` skill. Raises :class:`SkillError`."""
    meta = parse_skill_md(text, fallback_name=fallback_name)
    return meta.title, meta.description, meta.body


def skill_to_markdown(name: str, description: str, body: str, *, slug: str = "", secrets: list[str] | None = None) -> str:
    """The ``SKILL.md`` of a skill: Agent Skills front matter (``name`` lowercase-hyphen,
    ``description``) plus ``metadata`` with our display title and declared secrets."""
    import yaml  # type: ignore[import-untyped]

    front: dict[str, Any] = {"name": slug or slugify(name), "description": description}
    metadata: dict[str, Any] = {}
    if name and name != front["name"]:
        metadata["title"] = name
    if secrets:
        metadata["secrets"] = list(secrets)
    if metadata:
        front["metadata"] = metadata
    header = yaml.safe_dump(front, allow_unicode=True, sort_keys=False, width=1000).strip()
    return f"---\n{header}\n---\n\n{body.strip()}\n"


def rewrite_skill_md(previous: str, *, title: str, slug: str, description: str, body: str, secrets: list[str] | None = None) -> str:
    """``previous`` with new name/description/body, keeping any other front matter keys an uploaded
    ``SKILL.md`` had (``license``, ``allowed-tools``, ``metadata``...)."""
    import yaml  # type: ignore[import-untyped]

    try:
        front, _ = _split_front_matter(previous)
    except SkillError:
        front = {}
    if not front:
        return skill_to_markdown(title, description, body, slug=slug, secrets=secrets)
    front = dict(front)
    front["name"] = slug
    front["description"] = description
    metadata = front.get("metadata") if isinstance(front.get("metadata"), dict) else {}
    metadata = dict(metadata)
    if title and title != slug:
        metadata["title"] = title
    else:
        metadata.pop("title", None)
    if secrets:
        metadata["secrets"] = list(secrets)
    else:
        metadata.pop("secrets", None)
    front.pop("secrets", None)
    if metadata:
        front["metadata"] = metadata
    else:
        front.pop("metadata", None)
    ordered = {"name": front.pop("name"), "description": front.pop("description"), **front}
    header = yaml.safe_dump(ordered, allow_unicode=True, sort_keys=False, width=1000).strip()
    return f"---\n{header}\n---\n\n{body.strip()}\n"
