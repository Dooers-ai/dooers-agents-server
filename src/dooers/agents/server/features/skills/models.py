"""Skills: playbooks that people (or the agent, when asked) add to one agent.

A skill is Markdown instructions loaded on demand — the prompt lists only its name and
description, and the agent reads the body before doing that kind of work. Skills belong to one
agent: they live in the agent's own database, scoped like long-term memory
(:class:`~dooers.agents.server.features.memory.models.MemoryOwner`):

* ``user`` — one person's skill inside one workspace;
* ``workspace`` — shared with every member of the workspace (an explicit human action);
* ``agent`` — set by whoever configures the agent (its creator, org admins) and followed for
  everyone who uses it, in any channel, guests included. Only those people see it.

To reuse a skill in another agent, download it as a ``.md`` file and upload it there
(:func:`skill_to_markdown` / :func:`parse_skill_markdown`).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from dooers.agents.server.features.memory.models import MemoryOwner

SkillScope = Literal["user", "workspace", "agent"]
SKILL_SCOPES: tuple[str, ...] = ("user", "workspace", "agent")

SKILL_MAX_NAME_CHARS = 80
SKILL_MAX_DESCRIPTION_CHARS = 300
SKILL_MAX_BODY_CHARS = 20000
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


def _yaml_value(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner
    return value


def skill_to_markdown(name: str, description: str, body: str) -> str:
    """The file a skill is downloaded as (front matter + instructions), ``SKILL.md`` style."""
    return f"---\nname: {_yaml_value(name)}\ndescription: {_yaml_value(description)}\n---\n\n{body.strip()}\n"


def parse_skill_markdown(text: str, *, fallback_name: str = "") -> tuple[str, str, str]:
    """``(name, description, body)`` from an uploaded ``.md`` skill. Raises :class:`SkillError`."""
    raw = str(text or "").replace("\r\n", "\n").lstrip("\ufeff")
    meta: dict[str, str] = {}
    body = raw
    if raw.startswith("---\n"):
        end = raw.find("\n---", 4)
        if end == -1:
            raise SkillError("the file opens a front matter block (---) but never closes it")
        header = raw[4:end]
        body = raw[end + 4 :]
        if body.startswith("\n") or body == "":
            body = body[1:]
        else:
            # "---" must be a line of its own.
            raise SkillError("the front matter block must end with a line containing only ---")
        for line in header.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, sep, value = line.partition(":")
            if not sep:
                continue
            meta[key.strip().lower()] = _unquote(value)
    name = meta.get("name") or meta.get("title") or meta.get("id") or fallback_name
    description = meta.get("description", "")
    return normalize_name(name), normalize_description(description), normalize_body(body)
