# Skills added to an agent

A skill is a playbook in Markdown: a name, a description saying when to use it, and the
instructions. The agent's prompt lists only the name and description of each skill; the agent
loads the instructions before doing that kind of work (progressive disclosure).

Skills built into an agent's image (files in its repository) are the agent's own business and are
never sent to the UI. This page is about the skills **people add** to one agent — by asking the
agent ("save this as a skill") or in the chat panel (write one, or upload a `.md` file).

## Ownership

Skills belong to **one agent** and live in its database (`{prefix}skills`, created on boot when
`database_auto_migrate` is on). Inside the agent they are scoped like long-term memory:

| scope | who sees it | who edits/deletes it |
|---|---|---|
| `user` | the person, in that workspace | the person |
| `workspace` | every member of the workspace | workspace managers, org owners/managers, and its author |
| `agent` | only who configures the agent (creator, org admins) — but **followed for everyone** who uses it, in any channel, guests and anonymous people included | who configures the agent |

Agent-wide skills are the agent's own playbooks, set in its advanced settings. The agent never
creates one by itself: a configurator writes or uploads it, or promotes a personal skill
(`share(skill_id, "agent")`). `AgentSkills(..., configurator=True)` marks that person; the router
sets it from the connect's `can_configure_settings` (dashboard sessions only).

There is no sharing between agents: download the skill (`.zip`, or `.md` when it has no other
files) and upload it in the other agent — or in Claude, since the format is the same.

## Folder format (Agent Skills)

A skill is a folder with `SKILL.md` at its root and any other files:

```
pdf-forms/
  SKILL.md            # front matter (name, description) + instructions
  reference/fields.md # read on demand
  templates/form.html
  scripts/fill.py     # run in the sandbox from /skills/pdf-forms/
  assets/logo.png
```

`SKILL.md` front matter follows the Agent Skills rules: `name` lowercase letters, digits and
hyphens (up to 64, no `anthropic`/`claude`), `description` up to 1,024 characters. Our extras go
under `metadata`: `title` (display name when it differs from `name`) and `secrets` (names of the
person's secrets the scripts use, e.g. `[GITHUB_TOKEN]`). Other keys (`license`, `allowed-tools`...)
are kept as uploaded.

- **Storage.** `SKILL.md` of each version is in the database (`{prefix}skill_versions`); the other
  files are in the agent's bucket by SHA-256 (`<storage prefix>skills/<agent_id>/blobs/<sha>`), so
  a file shared by several versions is stored once. Without a bucket, skills can only hold `SKILL.md`.
- **Limits.** 30 MB and 500 files per version; 2 GB per agent counting every version (each file
  once). Uploads refuse `..`/absolute paths, links, encrypted or suspiciously compressed archives
  and files that look like they hold a secret.
- **Versions.** Every content change makes an immutable version; `restore(skill_id, n)` adds a new
  version copying version `n`. Enabling/disabling or sharing does not make a version.
- **Trash.** `delete()` moves a skill to the trash for 30 days (`trash()`, `untrash()`, `purge()`);
  a clean-up every 6 hours purges expired skills and deletes files no version uses.
- **Secrets.** A skill only declares secret names; each person allows each one
  (`grant_secret`/`revoke_secret`) and the agent passes only `granted_secrets()` to the scripts.

## In a handler

```python
async def handler(incoming, send, memory, analytics, settings):
    skills = memory.skills  # AgentSkills, bound to this person
    catalog = await skills.catalog()             # enabled: agent-wide first, then personal, workspace
    prompt_part = format_skill_catalog(catalog)    # "- `sk_…` (agent|personal|workspace) Name — description"
    record = await skills.load("sk_…")           # instructions (None if disabled / not for this person)
    if skills.available:  # a signed-in person (guests only follow agent-wide skills)
        record, created = await skills.save(name, description, body)  # always personal
        # files of a followed skill: tree, one file, or everything for a sandbox
        files = await skills.files("sk_…", follow=True)
        content, mime = await skills.read_file("sk_…", "reference/fields.md", follow=True)
        record, bundle = await skills.bundle("sk_…")   # [("SKILL.md", b"..."), ("scripts/fill.py", b"..."), ...]
        allowed = await skills.granted_secrets("sk_…") # secrets this person allowed for its scripts
```

`save` replaces the skill with the same name (case-insensitive) in that scope. `share(skill_id)`
moves a personal skill to the workspace; call it only from a person's action (a form button or
the panel), never from a model's own decision.

Limits: name 80 characters, description 300, instructions 20,000, 100 skills per scope. Text that
looks like an API key, token or private key is refused (`SkillError`).

## File format

```markdown
---
name: "Weekly sales report"
description: "When someone asks for the weekly sales report"
---

1. ...
```

`parse_skill_markdown` also reads Anthropic `SKILL.md` files (extra keys are ignored).

## Frames

| client → server | payload |
|---|---|
| `skill.list` | `{}` |
| `skill.create` | `{name, description, body, scope?}` or `{markdown, filename?, scope?}` |
| `skill.update` | `{skill_id, name?, description?, body?, enabled?, scope?: "workspace" \| "agent"}` |
| `skill.delete` | `{skill_id}` |

Server → client: `skill.list.result` (`skills`, `available`, `can_manage_workspace`,
`can_manage_agent`, `in_workspace`), `skill.upsert` (`skill`), `skill.deleted` (`skill_id`). Writes are acknowledged
with `ack` (`INVALID_PAYLOAD`, `NOT_FOUND`, `FORBIDDEN`, `SKILLS_UNAVAILABLE`).
