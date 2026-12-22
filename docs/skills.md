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

There is no sharing between agents: download the skill as `.md` and upload it in the other agent.

## In a handler

```python
async def handler(incoming, send, memory, analytics, settings):
    skills = memory.skills  # AgentSkills, bound to this person
    catalog = await skills.catalog()             # enabled: agent-wide first, then personal, workspace
    prompt_part = format_skill_catalog(catalog)    # "- `sk_…` (agent|personal|workspace) Name — description"
    record = await skills.load("sk_…")           # instructions (None if disabled / not for this person)
    if skills.available:  # a signed-in person (guests only follow agent-wide skills)
        record, created = await skills.save(name, description, body)  # always personal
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
