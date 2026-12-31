# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.45.1] — 2026-12-31

### Fixed
- Scheduled task runs no longer ask the core for a connector session with the task's identity token.
  The core always refused it, which logged `presence exchange refused (401)` on every run. Tools
  still run without presence in these runs, as before: connectors that need the person in the chat
  stay blocked. Chat turns are unchanged.

## [0.45.0] — 2026-12-23

### Added
- Skills in the Agent Skills format (the one Claude uses): a folder with `SKILL.md` (front matter
  `name` lowercase-hyphen up to 64, `description` up to 1,024) plus any other files — reference
  `.md`/`.html`, templates, images, scripts. `import_file()` takes a `.zip` of the folder (or one
  enclosing folder) or a `SKILL.md`; `export_file()` returns `<slug>.zip` (or `<slug>.md` when the
  skill has no other files). Uploaded front matter is kept as written (`license`, `allowed-tools`...).
- Versions: every content change makes a new, immutable version (`versions()`, `restore()` adds a
  version copying an old one). Skills saved before 0.45 get their v1 on first read.
- Files live in the agent's bucket by SHA-256 (`<storage prefix>skills/<agent_id>/blobs/<sha>`), so
  an unchanged file is stored once across versions; `SKILL.md` stays in the database.
  `files()`, `read_file()`, `bundle()` (what a sandbox gets in `/skills/<slug>/`), `usage()`.
  Limits: 30 MB and 500 files per version, 2 GB per agent (all versions, each file once).
  Uploads refuse `..`/absolute paths, links, encrypted or suspiciously compressed archives, and
  files that look like they hold a secret.
- Trash: `delete()` moves a skill to the trash for 30 days (`trash()`, `untrash()`, `purge()`);
  a background clean-up (every 6 h) purges expired ones and deletes files no version uses.
- Secrets the skill's scripts use, declared in `SKILL.md` (`metadata.secrets`); each person allows
  them one by one (`grant_secret()`, `revoke_secret()`, `granted_secrets()`).
- `save(..., files={path: text | None})` lets the agent add, replace or remove text files.
- Frames: `skill.upload.chunk` + `skill.import` (chunked upload, 1 MB pieces), `skill.files`,
  `skill.file`, `skill.export` (pieces), `skill.versions`, `skill.restore`, `skill.trash`,
  `skill.untrash`, `skill.purge`, `skill.secrets`, `skill.secret.grant`, `skill.secret.revoke`;
  answers come in `skill.result` (with `ack_id`) before the `ack`. `skill.list.result` adds
  `files_enabled`, `storage_used_bytes`, `storage_limit_bytes`; `skill.update` accepts `secrets`.

### Changed
- `delete()` / `skill.delete` move the skill to the trash instead of deleting it at once.
- Skill descriptions may be up to 1,024 characters and instructions up to 100,000.
- New dependency: `pyyaml` (front matter).

## [0.44.0] — 2026-12-21

### Added
- Agent-wide skills (`scope="agent"`): written only by who configures the agent
  (`AgentSkills(..., configurator=True)`; the router sets it from `can_configure_settings` on
  dashboard sessions) and followed for everyone who uses the agent — any channel, guests and
  anonymous people included. Listed only to configurators (`skill.list.result.can_manage_agent`).
  `catalog()` puts them first; `load()` reads them for everyone.
- `share(skill_id, "agent")` / `skill.update {scope: "agent"}` promote a personal skill to the
  agent (configurators only); `skill.create {scope: "agent"}` adds one directly.
- `load(skill_id, count_use=False)` reads a followed skill without counting a use (thread replay).

## [0.43.0] — 2026-12-21

### Added
- Skills that people add to one agent. `memory.skills` (`AgentSkills`) lists, loads, saves,
  updates, shares and deletes them; they live in the agent's database (`{prefix}skills`), scoped
  like long-term memory: personal to one person, or shared with the workspace. Whatever the agent
  saves is personal; moving a skill to the workspace is always a person's action (`share`).
  Personal skill: its owner edits it; workspace skill: managers and its author.
- `catalog()` gives the enabled skills for the prompt (name + description, at most 40);
  `load(skill_id)` returns the instructions and counts the use. Disabled skills stay listed but
  leave the catalog.
- Skills move between agents as `.md` files: `skill_to_markdown` / `parse_skill_markdown`
  (front matter `name` + `description`, then the instructions; Anthropic `SKILL.md` files load).
  Names are unique per scope (saving the same name updates it); instructions up to 20,000
  characters; content that looks like an API key, token or private key is refused.
- Frames `skill.list` / `skill.create` (fields or `markdown` upload) / `skill.update` (edit,
  enable/disable, `scope: "workspace"` to share) / `skill.delete`, and `skill.list.result` /
  `skill.upsert` / `skill.deleted` to the owner's sockets (or the whole workspace). Skills built
  into an agent's image are never listed. `AGENT_SKILLS_ENABLED=false` turns the feature off.
  See `docs/skills.md`.

## [0.42.0] — 2026-12-20

### Added
- `send.carousel(items=[...], message="")` sends one durable `carousel` event with 1–20 ordered
  cards; `send.card(title, variant=..., **fields)` builds one (a priced card defaults to `product`,
  others to `generic`). Variants: product, image, article, profile, place, generic. Cards are data
  only: every link and image must be a public HTTPS URL without credentials, and the payload is
  validated before it is stored, broadcast and replayed. See `docs/carousel.md`.
- `carousel` joins the event types; metrics record the card count.

## [0.41.2] — 2026-12-18

### Fixed
- Analytics reach Core again for runtimes that do not set `analytics_webhook_url`. The default was
  `https://api.dooers.ai/api/webhooks/analytics`: no `/v2`, so Core answered 404 and every batch was
  lost, and always prod, even for runtimes deployed against dev. The default is now
  `AGENT_CORE_BASE_URL` + `/api/v2/webhooks/analytics`. An explicit URL still wins.

## [0.41.1] — 2026-12-15

### Fixed
- Opening a thread no longer freezes the agent. Signing attachment URLs (`exists` + IAM `signBlob`)
  ran blocking storage calls on the event loop, one attachment at a time, so a thread with many files
  stalled every WebSocket of the replica (connects timed out, uploads waited, threads did not load).
  Hydration now runs in a worker pool, in parallel; the storage client and the signing credential are
  built once per process; signed URLs are reused while half of their TTL is left, and `exists` results
  are cached (hits 15 min, misses 20 s; promotion and thread delete clear them).
- `chat_upload` writes the durable copy off the event loop.

## [0.41.0] — 2026-12-14

### Added
- `send.video(url, filename, mime_type, *, ref_id=None, size_bytes=None, duration=None)`: an assistant
  video the chat plays inline (`video` part, re-signed on replay through `ref_id`). On WhatsApp it is sent as a document.

## [0.40.0] — 2026-12-11

### Added
- `AgentConfig.chat_upload_document_extensions`: extra extensions an agent accepts as `document` in chat uploads
  (e.g. `.zip`, `.eml`, `.odt`). Opt-in; default `None` keeps the built-in list.

### Fixed
- Chat uploads of `.doc` and `.ppt` (and their MIME types) are recognized as `document`. The web document picker
  already offered them, but the upload was refused as an unrecognized type.

## [0.39.0] — 2026-12-10

### Added

- `dooers.tools.connectors`: `ToolSet.export(name, arguments, format="csv"|"json", columns=None,
  max_rows=None)` asks the connector service for every page of a read tool's listing at once, without
  the 32 KB cut of a normal call, and returns the file (`content["export"]` with `data`, `rows`,
  `columns`, `pages`, `complete`, `stopped_reason`, and `available_columns` when `columns` was given).
  The agent keeps the file and shows the model only a summary. Approval and connect cards work as in a
  normal call; write tools are refused by the service. `ToolSet.tool_spec(name)` returns a tool's list
  item, also for tools not loaded yet.

## [0.38.0] — 2026-12-10

### Added

- Video attachments, opt-in. An agent that lists `video` in `AgentConfig.allowed_content_types`
  (e.g. `"text,audio,image,document,video"`) receives a `VideoPart` (`data`, `mime_type`, `filename`,
  `size_bytes`, `duration`, `url`) in `incoming.content`. New wire parts `WireC2S_VideoPart` /
  `WireS2C_VideoPart` (`type: "video"`).
  - `POST /uploads` recognizes `video/*` (and `.mp4`, `.mov`… by extension) as the kind `video`.
  - A video that a chat client sends as a `document` (clients without the video part) reaches an
    opted-in agent as a `VideoPart`; the thread history keeps the `document` part the client sent.
  - History, memory and LLM input show it as `[video: <filename>] <url>`: models do not get the bytes.
  - WhatsApp inline media is unchanged (no video yet).

### Unchanged for every other agent

- Without `video` in the allowlist, nothing changes: a `video` part is still rejected at ingest, a video
  sent as a document stays a `DocumentPart`, and an allowlisted upload of a video is refused (the message
  now says «video» instead of "not recognized").
- `allowed_content_types="video"` alone used to parse as "no allowlist"; it is now an allowlist of
  `video` only. List every kind the agent takes.

## [0.37.3] — 2026-12-07

### Fixed

- `dooers.tools.tasks`: when the core refuses the turn's proof of presence (the message's handshake
  is too old for a long turn), the error says so (`code="PRESENCE_EXPIRED"`): retrying in the same
  turn fails, the person has to send a new message. Before, the model read "invalid or expired
  presence token" and told the person it was a temporary platform error. Core now accepts the chat
  handshake for 10 minutes in this exchange (dooers-service-core#376), so this is rare.

- `dooers.tools.sandbox`: a sandbox that expired at its TTL (or was deleted) raises the new
  `SandboxGone` and its cached id is dropped, so the next `sandbox.open()` for the thread creates a new
  one. Before, the process kept the dead id forever and every call failed with 409 "busy or
  unavailable" until the agent restarted. Deleting a gone sandbox is a no-op.

## [0.37.2] — 2026-12-06

### Changed

- Database connections (PostgreSQL and Dooers-managed AlloyDB) set `application_name=dooers-agents-server`,
  so `pg_stat_activity` and Query Insights tell agent sessions apart from Dooers services that log in
  with the same tenant login (e.g. managed RAG).

## [0.37.1] — 2026-12-03

### Fixed

- A file argument that is a list (e-mail `attachments`) goes as a list of links; 0.37.0 only swapped a
  single file and sent the ids of a list as they were.

## [0.37.0] — 2026-12-03

### Added

- **Files of the conversation in connector tools.** `connectors.tools(files=resolver)`: `resolver` is
  `async (ref) -> str | None`, the id (or name) the model wrote for a file of the conversation turned
  into a temporary HTTPS link the connector service can download (`None`: no such file). With it, the
  SDK tells the service it can do this (`capabilities: ["file_args"]`, on list and search) and the
  service offers tools that take a file (each says which arguments in `file_args`, e.g. OneDrive
  `upload_file`). Before a call, those arguments go as the links; an unknown file comes back
  `invalid_arguments` without reaching the service. Without `files` nothing changes: the service
  leaves those tools out. `FileResolver` is the resolver's type.

## [0.36.0] — 2026-12-03

### Added

- `connectors.list(on_behalf_of=..., unattended=True)`: the connectors and tools the agent could use
  with nobody in the chat (a scheduled task, a webhook), as the platform will answer then, even when
  the person is in the chat now. Tools missing for `person_required` or
  `needs_approval_without_presence` need the person to let this agent use them when they are not
  in the chat. Lets an agent warn at scheduling time instead of failing when the task runs.
- `ConnectorTransport.post(..., presence=False)` sends no `connector_session`.

## [0.35.0] — 2026-11-30

### Added

- **The person's connector switches per conversation.** `ChatContext.connectors`
  (`ChatConnectors(off=[...], use=[...])`, connector slugs) arrives on every message from the
  web composer. `connectors.tools()` leaves out the tools of connectors turned `off` (a call to one
  comes back `denied`), and in search mode shows the tools of connectors called with `@` (`use`)
  right away, as if pinned. `connectors.search()` skips connectors turned off. The server keeps no
  state: the client sends the conversation's switches every turn. Agents do nothing to get it.
- `TurnContext.connectors_off` / `connectors_use`; `ChatConnectors` exported from
  `dooers.agents.server`.

## [0.34.0] — 2026-11-30

### Added

- **Connector tool search.** Above 30 connector tools, `connectors.tools()` no longer hands the model
  every tool: it offers `search_tools` (ranked by the platform, by keyword and meaning, only among the
  tools this agent may use) and `load_tools`. A loaded tool joins `ToolSet.specs` and stays loaded for
  the rest of the thread (in this process). Call `openai()` / `anthropic()` / … on every model call:
  the list changes. A tool called straight from the search results also runs (and gets loaded).
- Each search shows a "Buscar ferramentas" card in the chat (query and tools found).
- When nothing usable answers, `search_tools` returns `not_available_yet`: connectors of the
  organization that match but this agent cannot use (`not_enabled`) or nobody added
  (`not_connected`), with the connectors page URL, so the model says how to get them instead of
  "it does not exist".
- The tools this agent used most in the last 30 days (`recent_uses` in the list) start loaded.
- `tools(search=None|True|False, pinned=[...])`: force the mode, and pin tools (or whole connectors by
  slug) the model always sees.
- `connectors.search(query, limit=8)`: the ranked tools without a model; `ToolSet.search()`,
  `ToolSet.load()`, `ToolSet.all_specs`, `visible_tools`, `loaded`, `searching`.
- `langchain()` / `openai_agents()` fix the tools when the agent is built: in search mode they get
  `search_tools` (results with `input_schema`) and `call_tool(name, arguments)` instead of `load_tools`.

Needs dooers-connector-service with `POST /v1/tools/search`; nothing changes below 30 tools.

## [0.33.0] — 2026-11-25

### Changed

- **`USER` settings are personal.** A value saved on the chat settings page (`audience=user`)
  belongs to that person: stored under `<agent_id>::user::<user_id>` in the same settings
  table (no migration), never broadcast to others, and editable by any signed-in dashboard
  user (configure permission no longer required for `audience=user`).
- `settings.get()` / `get_all()` in the handler return the turn user's values for `USER`
  fields: own value → agent value → schema default. Guests and service turns get the agent's.
- The Studio (`audience=creator`) still sets the agent-wide value, which is now the default
  for people who have not saved their own. `on_settings_updated` receives the scoped key
  for personal writes.

## [0.32.0] — 2026-11-25

### Added

- `SettingsFieldType.MULTISELECT`: several `options`, `value` is a list. `settings.patch`
  validates it (unknown option → `INVALID_VALUE`; duplicates dropped; option order kept).
- `hint` on `SettingsField` and `SettingsFieldGroup`: help text that UIs show as an (i)
  icon next to the label. Requires dooers-agents-client 0.25 to render.

## [0.31.0] — 2026-11-24

Platform support for frontier, multi-user agents. Every new frame is additive; clients must
check the server version (servers before 0.31.0 close the socket on an unknown frame type).

### Added

- **Token streaming.** `send.text_delta(delta, stream_id=)` / `send.reasoning_delta(...)` stream an
  assistant message while it is generated; `send.text(text, stream_id=)` /
  `send.reasoning(text, stream_id=)` finalize it (same event id). The first delta broadcasts
  `event.append` with `streaming: true`, the next ones a new S2C frame **`event.delta`**
  (`thread_id`, `event_id`, `kind`, `delta`, `seq`, coalesced every ~50 ms / 512 chars), and the
  final message is persisted and broadcast with `finalized: true`. Streams left open are
  finalized at `run_end`, on handler errors and on cancellation. `send.new_stream_id()` helper.
  WhatsApp and other channels only receive the final text.
- **Stop a run.** C2S **`run.cancel`** `{thread_id, run_id?}` (participants or thread managers).
  The pipeline interrupts the handler at its current `await` (never in the middle of its own
  persistence), keeps the streamed text with `data.interrupted = true`, and records the run as
  `canceled`. `incoming.context.cancelled` for cooperative checks; `AgentServer.cancel_run()` and
  `AgentServer.run_registry` for REST/dispatch runs. A `running` row nobody owns for 10 minutes
  (crash/redeploy) is closed by `run.cancel` too.
- **Turns no longer block the socket.** `AgentServer.handle` runs `event.create` turns on a
  per-connection worker (same one-at-a-time order as before), so pings, `run.cancel`,
  subscriptions and settings frames are served while the agent works, and a turn finishes even
  if the browser disconnects. Routers built by hand keep the inline behaviour.
- **Thread metadata isolation**: `thread.upsert` (title, participants, dates) now reaches only sockets
  that may read the thread; before, every socket connected to the agent got it and the client added
  other people's new chats to the sidebar. Sockets without a session receive nothing.
- **Parallel threads**: turns run off the WebSocket receive loop, one queue per thread — the turns of a
  thread keep their order, different threads run in parallel (up to `max_parallel_turns`, env
  `AGENT_MAX_PARALLEL_TURNS`, default 4, per connection). A long answer in one chat no longer holds
  the others. Per-turn context (RAG scope, sandbox session, OTEL span) stays per task.
- **Long-term memory** (`features/memory`): tables `{prefix}memories` (scopes `user` /
  `workspace`, kinds, tags, pinned, usage, expiry, soft delete) and `{prefix}memory_prefs`
  (enabled, custom instructions, "about me"). Handler API `memory.long_term`
  (`remember` with de-duplication, `recall` ranked by full-text relevance + pinning + usage +
  recency, `list`, `update`, `forget`, `preferences`, `set_preferences`); owners always come from
  the turn context. WebSocket: `memory.list | create | update | delete | prefs.get |
  prefs.update` → `memory.list.result`, `memory.upsert`, `memory.deleted`, `memory.prefs`.
  Personal (`user`) memory is private; `workspace` memory is shared with the workspace members.
  Every memory records its author (`author_id`, `author_name`); a workspace memory is editable by
  managers and by its author. Moving a personal memory to the workspace is an explicit action
  (`LongTermMemory.share()`, or `memory.update` with `scope: "workspace"`), never the model's own
  call. `AgentContext.participants` / `is_shared` let handlers keep personal memory out of threads
  other people read. Guests have no memory.
  `format_memories_for_prompt()` helper.
- **Scheduled tasks** (`dooers.tools.tasks`): reminders and recurring work live on the Dooers
  Tasks service, which fires them with Cloud Tasks (agents on Cloud Run scale to zero, so an
  in-process poller cannot be trusted). `tasks.schedule(title=, instruction=, due_at=,
  recurrence=)` (`freq` hourly/daily/weekly/monthly, `interval`, `byWeekday`, `byMonthday`,
  `atTime`, `timezone`, `until`, `count`), `list`, `get`, `reschedule`, `cancel`. The task acts for
  the person of the turn: the SDK exchanges the turn's core-signed handshake token
  (`presence_token`) plus the runtime API key for a `tasks-service-core` token `on_behalf_of` that
  person; personal tasks (default) need no workspace. When the time comes the core re-checks
  that the person may still use the agent and calls **`AgentServer.run_task(handler,
  authorization=, body=)`** (mount it at `POST /internal/tasks/run`): the token must be a core
  handshake with `purpose: "task"`; the run is skipped unless it is the task's current one; the
  handler runs in the task's conversation as that person with
  `incoming.context.trigger = {"type": "task", "task_id", "run_id", "title", "due_at",
  "recurring"}`, and the outcome (last text as summary, or the error) is reported back. Rejections
  raise `TaskRunRejected(status, message)`. Configured by `DOOERS_TASKS_SERVICE_URL`. Each run of
  a recurring task is recorded as a closed subtask of the series: `tasks.runs(task_id)`. Workspace
  tasks: `on_success_status` / `on_failure_status` (custom status ids) for each run's outcome.
  `ConnectionContext.purpose` / `AuthValidationResult.purpose` (`chat` | `task`);
  `dispatch(..., presence_token=)`.
- **Durable agent artifacts.** `AgentServer.store_artifact(...)` uploads generated files to chat
  storage and returns a `ref_id`; `send.document(..., ref_id=, size_bytes=)` and
  `send.image(..., ref_id=, filename=)` persist it so the URL is re-signed on every replay.
- `ChatContext.timezone` and `ChatContext.locale`; `incoming.context.timezone`.
- `dispatch(..., chat_context=, trigger=, actor=, data=)`.
- **`dooers.tools.sandbox`**: managed sandbox client (`open`, `exec`, `write_file`, `read_file`,
  `close`) authenticated with a Core service token (`sandbox-service` / `sandbox:exec`), one
  sandbox per thread. Configured by `DOOERS_SANDBOX_SERVICE_URL`.
- Config: `memory_enabled` (`AGENT_MEMORY_ENABLED`). Analytics events `run.canceled`, `task.run`.

### Fixed

- **Thread events no longer reach every socket of the agent.** `event.append`, `run.upsert` and
  `event.delta` (pipeline, REST dispatch and `BroadcastManager.send_event`) go only to sockets
  subscribed to the thread or whose user participates in it. Before, an agent shared by an
  organization streamed each person's conversation to everyone connected to it.
- The tool execution context (RAG, sandbox) now reaches child tasks, so parallel tool calls
  started with `asyncio.gather` keep the agent/workspace/user scope.
- Building `AgentIncoming` outside a running event loop no longer raises `RuntimeError`.
- `run.upsert` at the end of a run keeps the original `started_at`.
- Inbound events recorded with a non-user actor (`ingest`, scheduled tasks) no longer fail validation.

## [0.30.0] — 2026-11-24

### Added

- A feedback frame can send `clear`. Clicking a thumb that is already on
  records `feedback.clear` for that message instead of another like or dislike.

## [0.29.0] — 2026-11-23

### Changed

- Reading other people's threads (supervision) now follows the platform permission
  `thread:view_others`, which the organization grants through a custom role. Being an org
  manager or a workspace manager is no longer enough. The core sends the permission list
  in the connection context (`user.permissions`); with it present and without the
  permission, the runtime never elevates, whatever the roles say. Cores that predate
  permissions keep the previous role rules.
- Creator settings follow the member's actual org role (`organization.member_role`),
  since `organization.role` may now be lowered for thread supervision.

### Fixed

- Building an incoming message outside a running event loop (sync code, tests) no
  longer raises `RuntimeError: no running event loop`; the RAG execution context is
  simply not bound there.

## [0.28.0] — 2026-11-21

### Added

- A like or dislike on a message stores the thread id and the message text
  with the vote. The text is copied from the event the agent already saved.
  `export_agent_feedback` uses that copy, and still looks up the local event
  when an older row does not have it.

## [0.27.0] — 2026-11-20

### Added

- Analytics batches sent to Core carry a short-lived `analytics:write` service
  token when the agent runtime key can mint one. If the mint fails, the batch
  is still delivered without the header, so a Core that has not started
  requiring the token keeps accepting it.
- `export_agent_feedback`: a host can expose feedback download to a customer
  system. The caller authenticates with `ANALYTICS_EXPORT_SECRET` (`Authorization:
  Bearer`). The agent reads `GET /api/v2/analytics/agent/feedback` on Core with
  `analytics:read` and adds `thread_id` and `message` from the local event.

## [0.26.0] — 2026-11-16

### Added

- `dooers.tools.connectors`: tools from the organization's connectors (Google Calendar,
  GitHub, ...), executed by Dooers from inside a handler turn. `await connectors.tools()`
  returns a `ToolSet` with what this agent may use with this person right now, as
  `openai()`, `openai_responses()`, `anthropic()` or `gemini()` definitions, or as
  self-running `langchain()` / `openai_agents()` tools (both import their package lazily;
  there is no new required dependency). `await toolset.run(call)` executes an OpenAI,
  Responses, Anthropic or Gemini tool call and returns the result message in the same
  format (a `(name, arguments)` tuple or a legacy `{"name", "arguments"}` call returns the
  plain result). It never raises for connector, network or permission errors: the LLM gets
  `status` and a short `message`. `toolset.bind(name, **values)` fixes arguments in code
  and removes them from the schema the LLM sees.
- `connectors.call(connector, tool, arguments)` runs one tool without an LLM and raises
  `ConnectionRequired` (with `connect_url`), `ApprovalDeclined`, `InteractionTimeout`,
  `PermissionDenied`, `InvalidArguments` or `ConnectorError`. `connectors.list()` shows
  each connector with its tools and, under `unavailable`, the tools left out and why
  (`needs_approval_without_presence`, `person_required`, `blocked`).
- When a call needs the person (connect an account, approve the action), the SDK writes a
  `connector.interaction` card to the chat, waits for the answer (180 s to connect, 120 s
  to approve, or `interaction_timeout` for both) and runs the call again on its own. A 5xx
  or network error during the wait is retried until the deadline.
  `ToolSet` calls are recorded in the thread as `tool.call` / `tool.result`, titled with the
  tool's catalog title. These events
  are written outside the handler's `yield`, so `dispatch().collect()` does not return
  them.
- `event.create` accepts an optional top-level `presence_token`. The SDK exchanges it with
  the core for a short-lived `connector_session` and never stores it. Older clients that
  don't send it only reach connectors that don't need the person.
- The person's identity is only sent when the code passes `on_behalf_of`; the SDK never
  takes it from the channel or the metadata.
- Configuration: `DOOERS_CONNECTOR_SERVICE_URL` (injected by Dooers Host). Guide:
  [`docs/connectors.md`](docs/connectors.md).

## [0.25.2] — 2026-11-03

### Fixed

- Turns are exported again when the agent runs on FastAPI 0.162 or newer. That FastAPI
  traces every WebSocket connection by default ("WS /ws"), so the turn span became its
  child; export only fires when a root span ends, so every turn waited for the socket to
  close and was then dropped under a root without `agent.id` ("turn missing agent.id"),
  silently and with the LLM spans and their key-source marks. The turn span is now always
  the root of its own trace, whatever span is open around it.

## [0.25.1] — 2026-11-01

### Fixed

- A WhatsApp delivery receipt no longer walks a bubble backwards. `read` stays
  `read` when a late `delivered` arrives, and `failed` is not cleared by a later
  progress status. `delivered` and `read` still advance an `accepted` send.

## [0.25.0] — 2026-10-29

### Added

- `thread.search` (C2S) / `thread.search.result` (S2C): search every thread the
  connection may see by title, not just the page already loaded. Same scope,
  queue filter and `last_event_at|id` cursor as `thread.list`; case-insensitive
  substring match (`ILIKE` on Postgres/AlloyDB with `%`/`_` matched literally,
  `CONTAINS(..., true)` on Cosmos). The query is trimmed and must have 1 to 200
  characters, otherwise the server acks `ok=false` with `INVALID_QUERY`; a search
  that fails in the database acks `SEARCH_FAILED` instead of closing the socket. The
  result echoes `query` so clients can drop answers to an older search.
  Clients must check the server version first: servers before 0.25.0 close the
  socket on an unknown frame type.

## [0.24.5] — 2026-10-29

### Fixed

- A long turn no longer loses the attributes that say which key paid for each
  LLM call. OTel caps a span at 128 attributes by default and evicts the oldest
  one when it fills up, so `dooers.llm.key_source`, `dooers.llm.endpoint`,
  `llm.system` and `input.value` were dropped from the later calls of turns with
  many messages and tools — the usage screen then read the turn as "mixed
  origin" and had no request/response payload to show. Spans now allow 512
  attributes.

## [0.24.4] — 2026-10-28

### Added

- WhatsApp outbound records `delivery.status` and `delivery.wa_message_id` on the
  thread event. A synchronous tools error (for example Meta 131047, outside the
  24h window) is stored before the console broadcast. An asynchronous refusal
  posted back as a `delivery_receipt` (for example Meta 130497) updates that
  same event and is pushed to open consoles with `event.append`.

## [0.24.3] — 2026-10-16

### Fixed

- A rejected handshake no longer leaves session state; the socket is closed.
  Rejections are logged with agent, code and reason.
- `AgentServer.handle` exits cleanly after a rejected handshake instead of
  logging an error.

## [0.24.2] — 2026-10-14

### Added

- Managed chat storage (`chat_storage_service="dooers"`) mints a V4 read URL
  for audio, image, and document replay. Signing uses the runtime service
  account (`iam.signBlob`), and the object key includes `DOOERS_STORAGE_PREFIX`
  so the URL stays inside the org's bucket grant. Keys outside that prefix are
  not signed. Creator-managed `gcp` / `azure` buckets are unchanged.

## [0.24.1] — 2026-10-13

### Fixed

- `thread.upsert` now includes each connection's own `access` (`read` / `write` /
  `manage`). Live creates, queue moves, and participant changes no longer omit
  access or copy the actor's flags onto every socket. List and snapshot were
  already per connection; the wire shape is unchanged.

## [0.24.0] — 2026-10-08

### Added

- Workspace **thread queues**: optional `Thread.queue` slug (null when unset).
  `thread.list` accepts `queue`. New `thread.update` frame (write/manage)
  and `send.update_thread(queue=...)`. Core catalog arrives on connect as
  `workspace.queues` (slug list, unchanged for older SDKs) plus
  `workspace.queue_catalog` (`slug`, `name`, `members` with `user_id` / name /
  email / `identity_ids` / primitive SSO `claims`). The roster is copied to
  `incoming.context.queues` each turn. Unknown slugs are rejected when the
  catalog is present.
- Timeline event `thread.update` when the queue changes.
- `event.create` accepts optional `queue` for a new thread. Omit it (or pass
  null) to leave the thread unqueued — including in a workspace.
- `thread.list` `queue=__none__` returns threads with no queue.
- WhatsApp inbound HMAC may include the same `queues` / `queue_catalog`
  snapshot. Pass it through `parse_inbound_queue_catalog(body)` into
  `dispatch(..., queues=)` / `ingest(..., queues=)` so
  `incoming.context.queues` is populated without a WebSocket handshake.

## [0.23.4] — 2026-10-05

### Security

- **Core tokens are validated only against a trusted core.** Dashboard and
  public-chat JWTs issued by dooers-service-core are sent to
  `AGENT_CORE_BASE_URL` when it is set. When it is not set, they go to the
  Dooers core that issued them, but only if the token's `validation_url` is
  exactly a known Dooers core endpoint; anything else goes to the platform
  default `https://api.dooers.ai`. Upgrading is strongly recommended.

### Compatibility

- No configuration change is required. Agents on production or on the
  Dooers development core keep validating exactly where they did before.
- `AuthValidationClient` accepts an optional `core_base_url` argument.

## [0.23.3] — 2026-10-03

### Fixed

- `thread.subscribe` now snapshots the **latest** events (up to 500) and sets
  `has_more` when older history remains. The previous oldest-first `limit=100`
  hid the end of long turns (coding tool storms) and broke `event.list` /
  `loadOlderEvents`, which only pages backward. Reconnect with `after_event_id`
  still fills only the gap.

## [0.23.2] — 2026-10-03

### Fixed

- Postgres (and Cosmos) `create_event` now strips U+0000 from event `content`/`data` before
  write. Sandbox tool output can carry a NUL; Postgres `text`/`jsonb` reject it and the turn
  aborted with `UntranslatableCharacterError`. Existing events without a NUL are unchanged.
- Treat Starlette `WebSocketDisconnected` as a normal client drop (same as `WebSocketDisconnect`),
  so a reconnect no longer logs a handle-loop error.

## [0.23.0] — 2026-09-21

### Added

- **Which key paid for each LLM call, for any provider.** Every LLM span now carries:
  - `dooers.llm.key_source` — `dooers` when the request carries a Dooers key (`dk_live_…`: the call
    went through the Dooers gateway and is billed to the organization's wallet); `third_party` for
    anything else — another provider's key, or no key at all (e.g. Vertex with Google credentials).
  - `dooers.llm.endpoint` — host the request went to (e.g. `llm.dooers.ai`, `api.openai.com`,
    `generativelanguage.googleapis.com`).

  Read from the outgoing HTTP request itself (httpx, httpx2 and aiohttp), so it does not depend on
  the provider or client: OpenAI, Anthropic, Gemini (`google-genai`) and the Agents SDK's LiteLLM
  models (`litellm/gemini/…`, `litellm/anthropic/…`) are all tagged. The key is looked for in
  `Authorization: Bearer`, `x-api-key`, `x-goog-api-key`, `api-key` and `?key=`. Only LLM spans are
  tagged (`openinference.span.kind = LLM`, from any instrumentor); a tool's HTTP call is not.
  The key itself is never recorded, not even partially. Tagging is best-effort: a failure never
  changes or breaks the LLM call. No agent code changes — it comes with the `observability` extra.
- `google-genai` calls are now instrumented (`openinference-instrumentation-google-genai`, in the
  `observability` extra): they get LLM spans with model and tokens like OpenAI and Anthropic.

### Fixed

- An instrumentor whose client library is not installed was reported `active` (openinference only
  logs a DependencyConflict and patches nothing); it is now reported `skipped`.

### Known limitations

- A call with no LLM span has nothing to tag: LiteLLM called directly (outside the Agents SDK) and
  other frameworks without an openinference instrumentor here.
- Clients that do not send over httpx / httpx2 / aiohttp are not tagged: `requests` (e.g.
  `google-genai` on Vertex with mTLS client certificates, boto3), gRPC, websockets (Realtime).

### Changed

- Dev dependency group now includes `openai`, `anthropic`, `google-genai` and `aiohttp` (the
  observability tests drive the real clients over a fake HTTP transport or a local server). The
  lockfile moves `openinference-instrumentation-anthropic` to 2.1.5 — 1.x no longer imports with
  `anthropic` ≥ 1.0.

## [0.22.1] — 2026-09-11

### Added

- **Thread supervision modes** (`strict` / `operational` / `open`) via seeded
  `__dooers_thread_supervision_mode` (or `AGENT_THREAD_SUPERVISION_MODE` env).
  Controls when elevated subscribe requires `access_reason`:
  - `strict`: always (default)
  - `operational`: only personal 1:1 (empty `workspace_id`)
  - `open`: never

## [0.22.0] — 2026-09-10

### Added

- **Thread access capabilities** (`read` / `write` / `manage`) on list/snapshot via `thread.access`.
- **Org owner/manager supervision** of personal 1:1 threads (empty `workspace_id`): list + read + manage; write only after joining as participant.
- **`thread.participants.add`** C2S frame and **`send.add_participant()`** for runtime (agent must be in `users`).
- **Same-day elevated view grants** in-process (`ThreadViewGrantStore`, TTL end of UTC day). Elevated subscribe requires `access_reason` when no grant exists.
- New threads include the serving **agent_id** in `users`.

### Changed

- **BREAKING (behavior):** Personal inbox no longer forces `member` list scope for org elevated roles. System admin non-participants are read-only. `event.create` on existing threads requires `write`. `thread.delete` requires `manage`.
- Organization list scope with empty connection workspace lists **personal threads only**.

## [0.21.0] — 2026-09-06

### Added

- **`AgentConfig.whatsapp_peer_message`** (`ignore` | `register` | `dispatch`, default `register`) for WhatsApp human/`fromMe` peer messages on third-party chats.
- **`AgentServer.ingest(...)`** — persist a channel message on a thread without running the handler (used by `register`).

## [0.20.1] — 2026-08-31

### Added

- **`input_type="date"`** on `send.form_text` / wire `text_input` — native date picker contract; values and defaults use `YYYY-MM-DD`.

## [0.19.5] — 2026-08-26

### Added

- **Runtime API key env fallback.** RAG and OTEL resolve credentials from `service_secrets.dooers_runtime_api_key` when present, otherwise fall back to `AGENT_SEED_SECRET` (process env or `AgentConfig.agent_seed_secret`). Supports template-as-agent hosts that never receive `settings.seed` for credentials.

## [0.19.4] — 2026-08-26

### Added

- **Managed RAG tools (`dooers.tools.rag`).** Handler-turn helpers for upload/search/list/delete against `dooers-service-rag`, binding deterministic agent/workspace/user context outside LLM arguments.
- **Core JWT auth for RAG.** Transport mints `rag-service` tokens (`rag:read` / `rag:write`) via the agent runtime API key — same identity contract as OTEL.

### Changed

- **`ServiceTokenClient` accepts audience and scopes.** Cache keys include audience/scopes so OTEL and RAG tokens do not collide.

## [0.19.3] — 2026-08-25

### Fixed

- **Observability extra resolves a modern OpenTelemetry stack.** `[observability]` now requires `opentelemetry-api/sdk/exporter>=1.33` and `opentelemetry-instrumentation>=0.54b0`, avoiding the broken combo where OTEL 1.27's instrumentor needs `pkg_resources` that setuptools 84 no longer ships. That failure used to be swallowed, so turn requests still appeared in observability without LLM model/token child spans.

### Changed

- **LLM auto-instrumentation failures are loud.** If OpenAI / Anthropic / OpenAI Agents instrumentors fail to activate, the SDK logs a clear `WARNING` (and exposes `llm_instrumentation_status()`). Creators still only need `pip/uv add "dooers-agents-server[observability]"` — no OTEL imports in agent code.

## [0.19.2] — 2026-08-20

### Fixed

- **OTEL export for agents-first / 1:1 chat.** Mint tokens via `POST /identity/service-token/agent`, cache per agent+workspace, and export personal turns (empty `workspace_id`) with an org-scoped write token.

## [0.19.1] — 2026-08-18

### Fixed

- **`settings.public_schema.result`** serializes the payload key as ``schema`` (not ``schema_``), so clients can read the field catalog for the chat model picker.

### Added

- **`chat_context.reasoning_effort`.** Optional per-turn Responses API effort (`none` / `low` / `medium` / `high`). `apply_chat_llm_override` copies an allowlisted value onto the settings dict for the handler.

## [0.19.0] — 2026-08-18

### Added

- **`event.create` `chat_context`.** Optional per-turn execution hints (currently `llm_model`) on the WebSocket create payload. The pipeline copies them to `incoming.context.chat_context` for every message (unlike `metadata`, which is only persisted on thread create).
- **Reserved settings field `llm_models`.** Helpers `resolve_chat_llm_override` / `apply_chat_llm_override` accept a chat override only when it matches that field's `select` options. `AgentSettings.schema` exposes the schema for handlers.

## [0.11.1] — 2026-06-18

### Added

- **WebSocket heartbeat** — `ping` / `pong` frames so clients can keep long-lived connections alive through proxies and load balancers.

## [0.11.0] — 2026-06-17

### Changed

- **BREAKING — package rename.** The PyPI distribution is renamed **`dooers-agents-server` → `dooers-agents`** and the importable module is renamed **`dooers` → `dooers_agents`**. Update imports: `from dooers import AgentServer` → `from dooers_agents import AgentServer`. The public API is otherwise unchanged. Previously published versions remain available on PyPI under the old `dooers-agents-server` name; new releases publish as `dooers-agents`.

## [0.10.2] — 2026-05-13

### Added

- **First-class WhatsApp channel routing.** New `dooers.features.channels.whatsapp` package with deterministic thread-id derivation, per-instance outbound HTTP delivery, and HMAC-signed tool callbacks. Inbound `event.create` payloads carry **`channel`** / **`channel_meta`** (router, pipeline, `send`) so external channel events are persisted with delivery/source metadata for auditing.
- **Persistence support for channel metadata** in PostgreSQL and Cosmos backends — thread events now round-trip the channel descriptor.
- **`fastapi_whatsapp_webhook.py` example** demonstrating the end-to-end inbound webhook → agent → outbound flow.

### Fixed

- **WhatsApp tools base URL:** read from **`DOOERS_WHATSAPP_TOOLS_BASE`** and append `/whatsapp` when the value is origin-only, so `POST /api/v1/messages` matches the tools service mount. Outbound skip reasons are now logged at `INFO` instead of being silent.

## [0.10.1] — 2026-05-12

### Changed

- **Naming**: `AgentConfig.chat_artifact_storage` → **`chat_storage_service`** (env **`CHAT_STORAGE_SERVICE`**). Template **`rag_archive_storage`** / **`RAG_ARCHIVE_STORAGE`** → **`rag_storage_service`** / **`RAG_STORAGE_SERVICE`**. Helper **`chat_artifact_storage_ready`** → **`chat_storage_service_ready`**.
- **Storage selectors**: Removed **`auto`** for **`CHAT_STORAGE_SERVICE`** and **`RAG_STORAGE_SERVICE`** — use **`none`** | **`gcp`** | **`azure`** explicitly.
- **Template**: **`STORE_RAG_UPLOADS`** (bool) gates RAG **original file** blob uploads (`upload_archive_bytes`); **`RAG_PIPELINE`** remains the **vector** pipeline only.

### Added

- **Chat blob storage in the SDK**: `AgentConfig` gains `store_chat_uploads`, `chat_storage_service`, `gcp_storage_bucket`, `azure_storage_connection_string`, `azure_storage_container`, and `chat_artifact_signed_url_ttl_minutes` (env defaults mirror `GCP_BUCKET_NAME`, `AZURE_*`, `CHAT_STORAGE_SERVICE`, `STORE_CHAT_UPLOADS`). Chat routing is **not** inherited from `rag_storage_service` / `RAG_STORAGE_SERVICE` (template).
- **`dooers.storage`**: deterministic keys, optional GCS/Azure upload and signed read URLs, and automatic **thread event hydration** (signed `url` on media parts with `ref_id`) for `thread.subscribe`, `event.list`, and `event.append` broadcasts.
- **`AgentServer.chat_upload(...)`** (HTTP chat/form pipeline: unified gating for durable blobs) and **`AgentServer.store_chat_uploads`**.
- **`AgentServer.upload(...)`** unchanged: in-process staging only (`ref_id`).
- **Optional dependency group** `[storage]` (`google-cloud-storage`, `azure-storage-blob`).

### Removed

- **`AgentConfig.hydrate_thread_events_for_client`** and **`HydrateThreadEventsForClient`** — superseded by built-in hydration when storage is configured.

### Changed (follow-up)

- **WebSocket `ref_id` resolution** tries the in-process upload store first, then **downloads the chat artifact from GCS/Azure** when configured (same object key as upload), so a different replica or an expired memory entry can still attach the file if it was durably stored.
- **Orphan durable uploads** (object key under `no-thread/` because the client had no thread id at upload time) are **promoted** to the real thread path before blob fetch when `thread_id` is known: copy to the thread-scoped key, then delete the `no-thread` object with **up to five delete attempts** (exponential backoff). Failed deletes after a successful copy leave both objects; resolution still uses the thread key.

## [0.9.2] — 2026-04-27

Security patch hardening JWT-driven validation URL handling. The SDK
extracts `validation_url` from the JWT payload without verifying the
token signature, so an honest client could be tricked into pointing the
SDK at an attacker-controlled host. This release adds a strict allowlist
on the host in that claim. A full fix (signature verification or a
trusted authoritative resolver) is coming with the upcoming auth rework.

### Security

- **`AuthValidationClient.validate()` now rejects any `validation_url`
  whose host is not `dooers.ai` or a `*.dooers.ai` subdomain**, requires
  `https`, and disallows URLs containing userinfo. Rejected URLs are
  logged and surface as `reason="validation_url_not_allowed"` without
  any outbound HTTP call. The operator-configured legacy validation URL
  is unaffected.

### Compatibility

Fully backward compatible for legitimate dashboard JWTs minted by
`dooers-service-core`, which always point at `*.dooers.ai`.

## [0.9.1] — 2026-04-23

Patch release fixing a production bug in the Postgres worker-seed
persistence path and improving observability around settings frames.

### Fixed

- **`agent_settings` seed-hash SQL referenced a non-existent `worker_id`
  column.** `get_worker_seed_hash_bytes()` and
  `set_worker_seed_hash_bytes()` in `persistence/postgres.py` now query
  and upsert `seed_secret_hash` by `agent_id` (the table's primary key);
  the worker UUID remains the stored value. Before this fix,
  `settings.seed` frames failed after the WebSocket accepted them,
  surfacing as 500s on seed rotation.

### Changed

- **`settings.seed` handler logs at INFO** on start, forbidden, and
  completion so the rotation path is visible in production logs.
- **WebSocket `handle` loop logs parse failures and unexpected errors at
  WARNING with `exc_info=True`**, replacing the previous silent
  swallow — unexpected frame errors now carry a full traceback.

### Compatibility

Fully backward compatible. No schema or wire changes.

## [0.9.0] — 2026-04-17

Additive release focused on authentication and guest-visitor UX. The SDK
now auto-discovers its validation URL from the JWT carried in the connect
frame, so agents no longer need `AUTH_VALIDATION_URL` configured for
dashboard sessions (the config stays for public-chat opaque session tokens
only). The validation webhook returns a richer `ConnectionContext` with
nested `user` / `organization` / `workspace` / `agent` / `policies`
objects, and threads can now carry opaque `metadata` supplied on creation.

### Added

- **Self-describing JWT validation.** `AuthValidationClient.validate()`
  base64-decodes the JWT payload, reads the `validation_url` claim, and
  POSTs the token to that URL. No env var, no config coupling — the
  backend tells the SDK where to verify. Opaque session tokens still fall
  back to the configured `auth_validation_url`.
- **`ConnectionContext` response parsing.** New Pydantic models
  (`ConnectionUser`, `ConnectionOrganization`, `ConnectionWorkspace`,
  `ConnectionAgent`, `ConnectionPolicies`, `ConnectionContext`) mirror
  the nested validation response. `AuthValidationResult` exposes
  `connection_type`, `agent_id`, `agent_owner_user_id`, and
  `organization_plan`.
- **`User.connection_type`** (str, default `"dashboard"`) — distinguishes
  `"dashboard"` / `"public_authenticated"` / `"guest"` sessions. Handlers
  can read it off `context.user` to branch UX (e.g., title prefixes,
  feature gating).
- **`Thread.metadata`** (`dict[str, Any] | None`) — opaque key/value
  store attached on thread creation. `EventCreatePayload` accepts
  `metadata?: dict` which the pipeline persists onto the thread row and
  ignores on subsequent events. Intended for per-thread context the
  agent needs (pre-chat form values, routing hints, external IDs).
- **`AgentMemory.get_thread()`** — handlers can read the current
  `Thread` (including `metadata`) on any invocation.
- **`metadata JSONB` column** on the threads table, auto-migrated via
  `ALTER TABLE … ADD COLUMN IF NOT EXISTS` on startup.
- **Guest display-field merge** on the anonymous connect path. When
  `connection_type == "guest"` and the webhook returns empty
  `user_name` / `user_email`, the router fills them in from the connect
  frame so stored events carry the visitor's label instead of rendering
  as `guest:<hex>`. Identity, roles, and scope remain webhook-authoritative.

### Changed

- **`AuthValidationClient` is always constructed** now, even without a
  configured URL. The JWT path doesn't need one — it reads from the
  token. The configured URL is only used as a legacy fallback for
  opaque tokens.
- **Authenticated connect path trusts only the webhook response** for
  identity and roles. The previous `result.field or incoming_user.field`
  fallback chain was removed — a frontend that tampers with the frame
  can no longer inject a fake role because the merge never happens.
  Connections are rejected outright if validation fails, rather than
  silently falling back to frame-supplied data.
- **`_user_author_display()` no longer falls back to `user_id`.** Guest
  IDs are opaque (`guest:<hex>`) and not meaningful to managers; the
  field is left null when name/email are both unavailable.
- **`SettingsPublicSchemaResultPayload.schema`** renamed to `schema_`
  (with `Field(alias="schema")`) to silence the Pydantic BaseModel
  shadowing warning. Wire shape unchanged.

### Compatibility

Fully additive. Existing handlers continue to work — new fields default
to safe values. Agents that still rely on the legacy flat validation
response (flat `user.*` + `organizationId` fields) are still supported
via the `_validate_legacy` fallback path, though new backends should
emit the nested `ConnectionContext` shape.

## [0.8.0] — 2026-04-14

Additive release on top of 0.7.0 — no new breaking changes. Bundles the
upload-URL processing + settings-update callback work alongside the public
chat webhook delegation and guest-thread cleanup shipped in 0.7.0.

### Added

- **Upload URL propagation on content parts.** `AudioPart`, `ImagePart`, and
  `DocumentPart` (both the wire C2S types and the handler-facing types) gain
  an optional `url: str | None` field. When the frontend upload endpoint
  persists the file (e.g., to an object store) and returns a `public_url`
  in the upload response, the client echoes it into subsequent `event.create`
  frames. The SDK's `HandlerPipeline` plumbs the `url` through the wire →
  handler format → storage path unchanged. Handlers can read
  `message.content[i].url` to access the public URL when available.
- **`AgentConfig.on_settings_updated` callback hook.** New optional callback
  fired after every `Persistence.update_setting()` / `set_settings()`
  invocation. Receives `(agent_id, field_id, old_value, new_value)` and is
  awaited. Errors inside the callback are caught and logged at warning level,
  never block the settings write. Useful for invalidating external caches,
  emitting audit events, or triggering configuration-change webhooks.
- **`OnSettingsUpdated` type alias** exported from `dooers` for type-hinting
  the callback: `Callable[[str, str, Any, Any], Awaitable[None]]`.
- **New `AgentMemory.get_history()` formats.** Three additional output
  formats alongside the existing `openai`/`anthropic`/`google`/`cohere`/`voyage`:
  - `"langchain"` — renders as LangChain-compatible message dicts.
  - `"openai_completions"` — classic OpenAI Chat Completions shape.
  - `"openai_responses"` — the newer OpenAI Responses API shape.
  All three render multimodal content (images, audio, documents) using the
  new `url` field when present, falling back to inline text references when
  a URL is not available.
- **`bcrypt>=4.2.0`** added as a runtime dependency (used by forthcoming
  settings field encryption).
- **New handler API reference doc** at `docs/sdk-handler-reference.md`
  (Portuguese) — 442 lines covering the handler contract, `AgentOn`,
  `AgentSend`, `AgentMemory`, `AgentSettings`, and `AgentAnalytics` surfaces.

### Changed

- **`handlers/pipeline.py` internal reformat.** The file was reflowed by the
  formatter as part of the upload-URL work. The line count jumped from ~2000
  to ~2100, but the semantic delta is ~140 lines that plumb `url` through the
  pipeline. Handler lifecycle (setup → execute → teardown), thread/event
  upsert ordering, analytics integration, settings broadcaster integration,
  and upload store integration are all preserved. No public API change.
- **`handlers/send.py` formatter-only reshuffle.** ~600 lines of diff, zero
  semantic changes. `AgentSend` public methods unchanged.

### Not changed from 0.7.0

- Anonymous connect rejection behavior: still fail-closed unless
  `AgentConfig.auth_validation_url` is set.
- `Persistence.delete_idle_guest_threads` still required (Postgres implements
  natively, Cosmos raises `NotImplementedError` with guidance to use Cosmos
  container TTL).
- Sliding-window rate limiter on `event.create` for validated sessions —
  still a no-op for authenticated direct connects.

### Migration from 0.7.0 → 0.8.0

**No breaking changes.** If you're on 0.7.0, upgrading to 0.8.0 is purely
additive:

- All new fields are optional.
- `AgentConfig.on_settings_updated` defaults to `None` (no callback).
- The `url` field on content parts defaults to `None`; existing handlers
  that ignore the field continue to work unchanged.
- New `get_history()` formats are opt-in; existing format strings still work.
- `handlers/pipeline.py` and `handlers/send.py` have no public API changes.

### Migration from 0.6.0 or earlier → 0.8.0

If you're skipping 0.7.0, you inherit **all the breaking changes documented
in the 0.7.0 section below** in addition to the 0.8.0 additions:

- Anonymous WebSocket connects now require `auth_validation_url` to be set.
- `Persistence` protocol has a new required method `delete_idle_guest_threads`.

See the 0.7.0 migration notes below.

## [0.7.0] — 2026-04-14

### Breaking changes

- **Anonymous WebSocket connections are now rejected by default.** A connect frame with an empty `user_id` is NACK'd with `ANONYMOUS_NOT_ALLOWED` unless `AgentConfig.auth_validation_url` is set. Previously, such frames were silently accepted and the user ran with an empty identity. Set `auth_validation_url` to a validation endpoint (see `AuthValidationClient`) to re-enable anonymous connects via webhook delegation. This is fail-closed for security.
- **`Persistence` protocol has a new required method** `delete_idle_guest_threads(max_idle_seconds: int) -> int`. Custom `Persistence` subclasses must either implement this method or disable the background cleanup task by setting `AgentConfig.guest_thread_cleanup_interval_seconds = 0`. `PostgresPersistence` implements it natively using `SELECT ... FOR UPDATE SKIP LOCKED` inside a transaction. `CosmosPersistence` raises `NotImplementedError` with guidance to use Cosmos container TTL instead; the cleanup loop handles this by logging and retrying on the next interval.

### Added

- Generic `AUTH_VALIDATION_URL` webhook delegation for anonymous connect validation. When `AgentConfig.auth_validation_url` is set, the SDK posts `{authToken, agentId, guestUserId, organizationId, workspaceId}` to that URL on every anonymous connect and only accepts the connection when the webhook returns `valid: true` with a user payload.
- `AuthValidationClient` with long-lived reused `httpx.AsyncClient`, owned by `AgentServer`, closed in `AgentServer.close()`. Fail-closed on transport errors, 5xx responses, non-200 status codes, and malformed JSON.
- `AuthValidationResult` carries `organization_id` and `workspace_id` fields populated from the webhook response. The router prefers these over client-supplied frame values for anonymous connects, closing a spoofing gap where a client could claim arbitrary workspace membership.
- Per-session sliding-window rate limiter on `event.create`. Limits are per-session, configured via the `rateLimits.messagesPerMinute` field returned by the validation webhook. Authenticated direct connects (non-empty `user_id`) are unaffected — their `_rate_limits` stays empty and the limiter is a no-op.
- Periodic guest-thread TTL cleanup task in `AgentServer`. Deletes threads whose `owner.user_id` starts with `guest:` and whose `last_event_at` is older than the TTL. Default: 24-hour TTL, 1-hour interval. Disable by setting `AgentConfig.guest_thread_cleanup_interval_seconds = 0`.
- `Persistence.delete_idle_guest_threads(max_idle_seconds: int) -> int` — new protocol method with Postgres implementation (transactional with `SELECT ... FOR UPDATE SKIP LOCKED` to avoid races with concurrent writers). Returns the count of threads deleted.
- New `AgentConfig` fields (all additive, all with sensible defaults):
  - `auth_validation_url: str | None = None`
  - `auth_validation_timeout: float = 5.0`
  - `guest_thread_ttl_seconds: int = 86400`
  - `guest_thread_cleanup_interval_seconds: int = 3600`
- Guest role hardening: `AuthValidationClient.validate()` hardcodes `system_role="user"`, `organization_role="member"`, `workspace_role="member"` on the returned `User`, so a compromised or misconfigured validation webhook cannot escalate a guest's role.

### Fixed

- Per-connection rate-limit state (`_rate_limits`, `_event_timestamps`) is reset at the top of `_handle_connect` so a second `C2S_Connect` frame on the same WebSocket session starts clean.
- Guest cleanup loop uses `logger.exception` (not `logger.warning`) so tracebacks are captured in production logs when the cleanup query fails.
- `AgentServer.close()` narrows exception handling around the cleanup task's await so shutdown-time errors are logged rather than silently swallowed.

### Dependencies

- `httpx` — no change, already a prod dependency in 0.6.0.
- `respx` — new dev dependency used by `tests/test_auth_validation.py`. Not in `[project.dependencies]`, only in `[dependency-groups.dev]`. No impact on consumers.

### Migration

- **If you accept anonymous WebSocket connections (empty `user_id`):** set `AgentConfig.auth_validation_url` to an HTTP endpoint that validates the `auth_token` from the connect frame and returns a user payload. The expected response shape is:
  ```json
  {
    "valid": true,
    "user": { "user_id": "...", "user_email": "...", "user_name": "...", "identity_ids": [] },
    "rateLimits": { "messagesPerMinute": 20 },
    "organizationId": "...",
    "workspaceId": "...",
    "threadTtlHours": 24
  }
  ```
  Return `{ "valid": false, "reason": "..." }` to reject. Network errors, 5xx, non-200, and malformed JSON are all treated as `valid: false` by the client.

- **If you have a custom `Persistence` subclass:** implement `delete_idle_guest_threads(max_idle_seconds: int) -> int` OR set `AgentConfig.guest_thread_cleanup_interval_seconds = 0` to disable the background task. If your backend has no efficient query for this, you can raise `NotImplementedError` inside the method — the cleanup loop catches it, logs, and retries on the next interval.
