from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from dooers.agents.server.config import AgentConfig
from dooers.agents.server.exceptions import HandlerError, UnsupportedContentTypeError
from dooers.agents.server.features.analytics.agent_analytics import AgentAnalytics
from dooers.agents.server.features.analytics.models import AnalyticsEvent
from dooers.agents.server.features.settings.agent_settings import AgentSettings
from dooers.agents.server.handlers.content_policy import (
    accepts_video,
    format_allowed_content_policy_denial,
    is_video_mime,
)
from dooers.agents.server.handlers.context import AgentContext
from dooers.agents.server.handlers.incoming import AgentIncoming
from dooers.agents.server.handlers.memory import AgentMemory
from dooers.agents.server.handlers.send import AgentEvent, AgentSend
from dooers.agents.server.persistence.base import Persistence
from dooers.agents.server.protocol.carousel import CarouselEventData
from dooers.agents.server.protocol.models import (
    AudioPart,
    ChatContext,
    ContactPart,
    ContentPart,
    DocumentPart,
    ImagePart,
    Run,
    TextPart,
    Thread,
    ThreadEvent,
    User,
    VideoPart,
    WireC2S_ContentPart,
    WireS2C_AudioPart,
    WireS2C_ChartEventData,
    WireS2C_ContactPart,
    WireS2C_ContentPart,
    WireS2C_DocumentPart,
    WireS2C_FormCheckboxElement,
    WireS2C_FormFileElement,
    WireS2C_FormRadioElement,
    WireS2C_FormSelectElement,
    WireS2C_FormTextareaElement,
    WireS2C_FormTextElement,
    WireS2C_ImagePart,
    WireS2C_TextPart,
    WireS2C_VideoPart,
    WorkspaceQueueCatalog,
    deserialize_s2c_part,
)
from dooers.agents.server.storage.channel_media_ingest import prepare_inline_media_part
from dooers.agents.server.storage.chat_artifacts import (
    chat_storage_service_ready,
    promote_orphan_chat_artifact_if_present,
    put_chat_artifact,
    try_fetch_upload_entry_from_blob,
)
from dooers.agents.server.storage.chat_upload_file_policy import (
    PERSIST_CHAT_ATTACHMENTS_FIELD,
    enforce_allowed_chat_file_kind,
)
from dooers.agents.server.thread_queue import queue_for_create, resolve_thread_queue
from dooers.tools.connectors.runtime import TurnContext, bind_turn, reset_turn
from dooers.tools.whatsapp.runtime import bind_handler_context, reset_handler_context

if TYPE_CHECKING:
    from dooers.agents.server.features.analytics.collector import AnalyticsCollector
    from dooers.agents.server.features.memory.api import MemoryNotifier
    from dooers.agents.server.features.memory.store import MemoryStore
    from dooers.agents.server.features.settings.broadcaster import SettingsBroadcaster
    from dooers.agents.server.features.settings.models import SettingsSchema
    from dooers.agents.server.features.skills.api import SkillNotifier
    from dooers.agents.server.features.skills.store import SkillStore
    from dooers.agents.server.runs import ActiveRun, RunRegistry
    from dooers.agents.server.upload_store import UploadStore

from dooers.agents.server.upload_store import UploadEntry

#: What a password field of a form response looks like once stored or broadcast.
SECRET_MASK = "********"

logger = logging.getLogger("agents")

#: Streaming deltas are coalesced: one ``event.delta`` frame at most every this many seconds…
STREAM_FLUSH_SECONDS = 0.05
#: …or as soon as this many characters are buffered.
STREAM_FLUSH_CHARS = 512


class _RunCancelled(Exception):
    """Internal: stop requested between handler events."""


@dataclass
class _OpenStream:
    event_id: str
    kind: str  # "text" | "reasoning"
    author: str
    created_at: datetime
    run_id: str | None
    text: str = ""
    pending: str = ""
    seq: int = 0
    last_flush: float = 0.0


class UploadReferenceError(ValueError):
    """Raised when a ref_id cannot be resolved from the upload store."""


def _generate_id() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(UTC)


def _user_author_display(user: User) -> str | None:
    """Display name for persisted user message events (Cosmos/Postgres `author` field).

    Never falls back to `user_id` — for guests the id is an opaque `guest:<hex>`
    token that is not meaningful to managers viewing the thread. Guest display
    info arrives on the `User` already (enriched from thread metadata upstream).
    """
    if user.user_name and str(user.user_name).strip():
        return str(user.user_name).strip()
    if user.user_email and str(user.user_email).strip():
        return str(user.user_email).strip()
    return None


def _enrich_user_from_metadata(user: User, metadata: dict[str, Any] | None) -> User:
    """Populate missing user_name / user_email from thread metadata.

    Anonymous public-chat visitors supply name/email/phone via the pre-chat
    form, which is persisted as thread metadata. The visitor's `User` object
    (built from the validation webhook) has empty name/email — this helper
    merges the metadata so stored events carry the visitor's display info.
    """
    if not metadata:
        return user
    patches: dict[str, Any] = {}
    if not user.user_name and metadata.get("guest_name"):
        patches["user_name"] = str(metadata["guest_name"])
    if not user.user_email and metadata.get("guest_email"):
        patches["user_email"] = str(metadata["guest_email"])
    if not patches:
        return user
    return user.model_copy(update=patches)


Handler = Callable[
    [AgentIncoming, AgentSend, AgentMemory, AgentAnalytics, AgentSettings],
    AsyncGenerator[AgentEvent, None],
]


@dataclass
class HandlerContext:
    handler: Handler
    agent_id: str
    message: str
    organization_id: str = ""
    workspace_id: str = ""
    channel: str = "dooers-platform"
    channel_meta: dict[str, Any] | None = None
    user: User = None  # type: ignore[assignment]
    thread_id: str | None = None
    thread_title: str | None = None
    content: list[WireC2S_ContentPart | dict[str, Any]] | None = None
    data: dict[str, Any] | None = None
    client_event_id: str | None = None
    event_type: str = "message"
    metadata: dict[str, Any] | None = None
    chat_context: ChatContext | None = None
    #: Requested queue on ``event.create`` for a new thread (None = unqueued).
    queue: str | None = None
    #: Catalog slugs from Core for this workspace connection (empty = no catalog).
    allowed_queues: list[str] | None = None
    #: Handshake queue roster copied onto ``incoming.context.queues``.
    queues: list[WorkspaceQueueCatalog] = field(default_factory=list)
    #: Actor stored for the inbound event (``setup`` / ``ingest``). Default user.
    persist_actor: str = "user"
    persist_author: str | None = None
    #: Presence JWT from ``event.create`` for connector tools; never persisted.
    presence_token: str | None = field(default=None, repr=False)
    #: Non-human origin of the turn (``{"type": "task", ...}``); copied to ``incoming.context.trigger``.
    trigger: dict[str, Any] | None = None

    def __post_init__(self):
        if self.user is None:
            self.user = User(user_id="")


@dataclass
class PipelineResult:
    thread: Thread
    user_event: ThreadEvent
    is_new_thread: bool
    handler_content: list[ContentPart] | None = None


@dataclass
class _TurnState:
    """What the event loop keeps across one turn; shared with the turn's emitter."""

    context: HandlerContext
    result: PipelineResult
    thread_id: str
    c2s_content_type: str
    current_run_id: str | None = None
    current_agent_id: str | None = None
    current_run_started_at: datetime | None = None
    #: Text/reasoning streams still open (``stream_id`` → draft), finalized on ``text``/``run_end``/turn end.
    streams: dict[str, _OpenStream] = field(default_factory=dict)
    #: The registered run of this turn, when a ``RunRegistry`` is wired (stop button).
    active: ActiveRun | None = None
    #: Set once the handler is done (normally or not); the emitter then drops events (see ``_emit``).
    closed: bool = False
    #: One ``_apply_event`` at a time: the loop and the emitter (tool tasks) never interleave their writes.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class HandlerPipeline:
    def __init__(
        self,
        persistence: Persistence,
        broadcast_callback: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        analytics_collector: AnalyticsCollector | None = None,
        settings_broadcaster: SettingsBroadcaster | None = None,
        settings_schema: SettingsSchema | None = None,
        assistant_name: str = "Assistant",
        upload_store: UploadStore | None = None,
        allowed_content_types: frozenset[str] | None = None,
        content_policy_denial_message: str | None = None,
        agent_config: AgentConfig | None = None,
        whatsapp_outbound: Callable[[AgentEvent, HandlerContext], Awaitable[dict[str, Any] | None]] | None = None,
        run_registry: RunRegistry | None = None,
        memory_store: MemoryStore | None = None,
        memory_notifier: MemoryNotifier | None = None,
        skill_store: SkillStore | None = None,
        skill_notifier: SkillNotifier | None = None,
    ):
        self._run_registry = run_registry
        self._memory_store = memory_store
        self._memory_notifier = memory_notifier
        self._skill_store = skill_store
        self._skill_notifier = skill_notifier
        self._persistence = persistence
        self._broadcast_callback = broadcast_callback
        self._analytics_collector = analytics_collector
        self._settings_broadcaster = settings_broadcaster
        self._settings_schema = settings_schema
        self._assistant_name = assistant_name
        self._upload_store = upload_store
        self._allowed_content_types = allowed_content_types
        self._content_policy_denial_message = (content_policy_denial_message or "").strip() or None
        self._agent_config = agent_config
        self._whatsapp_outbound = whatsapp_outbound

    async def setup(self, context: HandlerContext) -> PipelineResult:
        now = _now()
        thread_id = context.thread_id
        is_new_thread = False

        if not thread_id:
            thread_id = _generate_id()
            # Enrich with the metadata from this EventCreate (first message on
            # a new thread carries the pre-chat form data). Owner/users get
            # the visitor's display name/email so manager views don't show
            # raw `guest:<hex>` ids.
            enriched_user = _enrich_user_from_metadata(context.user, context.metadata)
            agent_user = User(user_id=context.agent_id, user_name=self._assistant_name)
            thread = Thread(
                id=thread_id,
                agent_id=context.agent_id,
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
                owner=enriched_user,
                users=[enriched_user, agent_user] if enriched_user.user_id else [agent_user],
                title=context.thread_title,
                metadata=context.metadata,
                queue=queue_for_create(
                    context.queue,
                    workspace_id=context.workspace_id,
                    allowed=context.allowed_queues,
                ),
                created_at=now,
                updated_at=now,
                last_event_at=now,
            )
            context = replace(context, user=enriched_user)
            await self._persistence.create_thread(thread)
            is_new_thread = True

            await self._broadcast(
                context.agent_id,
                {
                    "type": "thread.upsert",
                    "thread": thread,
                },
            )

            await self._track_event(
                context.agent_id,
                AnalyticsEvent.THREAD_CREATED.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )
        else:
            thread = await self._persistence.get_thread(thread_id)
            if thread:
                if thread.agent_id != context.agent_id:
                    raise PermissionError(f"Thread {thread_id} belongs to different agent")
                # Enrich the session user with the thread's stored guest
                # metadata so subsequent messages persist the visitor's
                # display name/email on each event.
                context = replace(context, user=_enrich_user_from_metadata(context.user, thread.metadata))
            else:
                # Auto-create thread for deterministic IDs (e.g., dispatch with pre-computed thread_id)
                enriched_user = _enrich_user_from_metadata(context.user, context.metadata)
                agent_user = User(user_id=context.agent_id, user_name=self._assistant_name)
                thread = Thread(
                    id=thread_id,
                    agent_id=context.agent_id,
                    organization_id=context.organization_id,
                    workspace_id=context.workspace_id,
                    owner=enriched_user,
                    users=[enriched_user, agent_user] if enriched_user.user_id else [agent_user],
                    title=context.thread_title,
                    metadata=context.metadata,
                    queue=queue_for_create(
                        context.queue,
                        workspace_id=context.workspace_id,
                        allowed=context.allowed_queues,
                    ),
                    created_at=now,
                    updated_at=now,
                    last_event_at=now,
                )
                context = replace(context, user=enriched_user)
                await self._persistence.create_thread(thread)
                is_new_thread = True

                await self._broadcast(
                    context.agent_id,
                    {
                        "type": "thread.upsert",
                        "thread": thread,
                    },
                )

                await self._track_event(
                    context.agent_id,
                    AnalyticsEvent.THREAD_CREATED.value,
                    thread_id=thread_id,
                    user_id=context.user.user_id,
                    organization_id=context.organization_id,
                    workspace_id=context.workspace_id,
                )

        if context.content:
            handler_parts, storage_parts = await self._resolve_content_parts_async(
                context.content,
                agent_id=context.agent_id,
                thread_id=thread_id,
            )
        else:
            text = context.message or ""
            handler_parts = [TextPart(text=text)]
            storage_parts = [WireS2C_TextPart(text=text)]

        user_event_id = _generate_id()
        author = context.persist_author
        if author is None and context.persist_actor == "user":
            author = _user_author_display(context.user)
        elif author is None and context.persist_actor == "assistant":
            author = self._assistant_name
        stored_data = context.data
        if context.event_type == "form.response" and context.data:
            # Password fields reach the handler (context.data) but are never stored or broadcast.
            stored_data = await self._mask_secret_form_values(context.data)
        user_event = ThreadEvent(
            id=user_event_id,
            thread_id=thread_id,
            run_id=None,
            type=context.event_type,
            actor=context.persist_actor,  # type: ignore[arg-type]
            author=author,
            user=context.user if context.persist_actor == "user" else User(user_id=""),
            content=storage_parts if context.event_type != "form.response" else None,
            data=self._with_inbound_source_data(stored_data, context),
            created_at=now,
            client_event_id=context.client_event_id,
        )
        await self._persistence.create_event(user_event)

        await self._broadcast(
            context.agent_id,
            {
                "type": "event.append",
                "thread_id": thread_id,
                "events": [user_event],
            },
        )

        return PipelineResult(
            thread=thread,
            user_event=user_event,
            is_new_thread=is_new_thread,
            handler_content=handler_parts,
        )

    async def execute(
        self,
        context: HandlerContext,
        result: PipelineResult,
    ) -> AsyncGenerator[AgentEvent, None]:
        thread_id = result.thread.id
        thread = result.thread

        handler_content = result.handler_content or []
        c2s_content_type = getattr(handler_content[0], "type", "text") if handler_content else "text"
        message = self._extract_message(handler_content)
        agent_context = AgentContext(
            thread_id=thread_id,
            agent_id=context.agent_id,
            event_id=result.user_event.id,
            organization_id=context.organization_id,
            workspace_id=context.workspace_id,
            channel=context.channel or "dooers-platform",
            channel_meta=context.channel_meta,
            user=context.user,
            thread_title=thread.title,
            thread_created_at=thread.created_at,
            queue=thread.queue,
            queues=list(context.queues),
            chat_context=context.chat_context,
            trigger=context.trigger,
            participants=[u for u in (thread.users or []) if u.user_id and u.user_id != context.agent_id],
        )
        incoming = AgentIncoming(
            message=message,
            content=handler_content,
            context=agent_context,
        )

        # Populate form response fields if this is a form.response event
        if result.user_event.type == "form.response" and context.data:
            incoming.form_data = context.data.get("values")
            incoming.form_cancelled = context.data.get("cancelled", False)
            incoming.form_event_id = context.data.get("form_event_id")

        send = AgentSend()
        memory = self._build_memory(context, thread_id=thread_id, event_id=result.user_event.id)

        analytics = self._create_analytics(
            agent_id=context.agent_id,
            thread_id=thread_id,
            user_id=context.user.user_id,
            organization_id=context.organization_id,
            workspace_id=context.workspace_id,
        )

        settings = self._create_settings(agent_id=context.agent_id, user_id=context.user.user_id)

        state = _TurnState(
            context=context,
            result=result,
            thread_id=thread_id,
            c2s_content_type=c2s_content_type,
        )

        policy_denial: str | None = None
        if result.user_event.type == "message":
            policy_denial = format_allowed_content_policy_denial(
                parts=handler_content,
                allowed=self._allowed_content_types,
                message_template=self._content_policy_denial_message,
            )

        async def _handler_event_stream():
            send_local = AgentSend()
            if policy_denial:
                yield send_local.run_start(agent_id=context.agent_id)
                yield send_local.text(policy_denial, author=self._assistant_name)
                yield send_local.run_end(status="failed", error="content_policy")
                return
            async for ev in context.handler(incoming, send, memory, analytics, settings):
                yield ev

        runtime_tokens = bind_handler_context(
            persistence=self._persistence,
            agent_id=context.agent_id,
        )
        turn_token = bind_turn(
            TurnContext(
                agent_id=context.agent_id,
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
                thread_id=thread_id,
                user_id=context.user.user_id or None,
                channel=context.channel or "dooers-platform",
                presence_token=context.presence_token,
                interactive=context.trigger is None,
                persistence=self._persistence,
                emit=partial(self._emit, state=state),
                **_chat_connectors(context.chat_context),
            )
        )
        active = state.active = self._register_active_run(thread_id, context.agent_id)
        agent_context._active_run = active
        handler_stream = _handler_event_stream()
        try:
            while True:
                if active is not None and active.cancel_requested:
                    raise _RunCancelled()
                if active is not None:
                    active.in_handler = True
                try:
                    event = await handler_stream.__anext__()
                except StopAsyncIteration:
                    break
                finally:
                    if active is not None:
                        active.in_handler = False
                if active is not None and active.cancel_requested:
                    # Stop requested while the handler produced this event: drop it.
                    raise _RunCancelled()
                async with state.lock:
                    await self._apply_event(event, state)
                yield event

            async with state.lock:
                # Under the lock: a tool task still emitting waits, then finds the turn closed.
                await self._finalize_open_streams(state.streams, context=context, thread_id=thread_id)
                state.closed = True

            if result.user_event.run_id is None:
                await self._track_event(
                    context.agent_id,
                    AnalyticsEvent.MESSAGE_C2S.value,
                    thread_id=thread_id,
                    user_id=context.user.user_id,
                    run_id=None,
                    event_id=result.user_event.id,
                    data={"type": c2s_content_type},
                    organization_id=context.organization_id,
                    workspace_id=context.workspace_id,
                )

        except (_RunCancelled, asyncio.CancelledError) as exc:
            state.closed = True
            requested = active is not None and active.cancel_requested
            if isinstance(exc, asyncio.CancelledError):
                if not requested:
                    # Shutdown / caller cancellation: record it, then let the cancellation propagate.
                    await self._close_canceled_run(state, handler_stream, reason="interrupted")
                    raise
                task = asyncio.current_task()
                if task is not None:
                    task.uncancel()
            await self._close_canceled_run(
                state, handler_stream, reason=(active.cancel_reason if active else None) or "user_canceled"
            )
        except Exception as e:
            state.closed = True
            with contextlib.suppress(Exception):
                await self._finalize_open_streams(state.streams, context=context, thread_id=thread_id, interrupted=True)
            if result.user_event.run_id is None:
                await self._track_event(
                    context.agent_id,
                    AnalyticsEvent.MESSAGE_C2S.value,
                    thread_id=thread_id,
                    user_id=context.user.user_id,
                    run_id=None,
                    event_id=result.user_event.id,
                    data={"type": c2s_content_type},
                    organization_id=context.organization_id,
                    workspace_id=context.workspace_id,
                )

            logger.error("[agents] handler error: %s", e, exc_info=True)

            await self._track_event(
                context.agent_id,
                AnalyticsEvent.ERROR_OCCURRED.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=state.current_run_id,
                data={"error": str(e), "type": type(e).__name__},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

            error_now = _now()

            if state.current_run_id:
                run = Run(
                    id=state.current_run_id,
                    thread_id=thread_id,
                    agent_id=state.current_agent_id,
                    status="failed",
                    started_at=error_now,
                    ended_at=error_now,
                    error=str(e),
                )
                await self._persistence.update_run(run)
                await self._broadcast(
                    context.agent_id,
                    {
                        "type": "run.upsert",
                        "run": run,
                    },
                )

            error_event = ThreadEvent(
                id=_generate_id(),
                thread_id=thread_id,
                run_id=state.current_run_id,
                type="message",
                actor="system",
                content=[WireS2C_TextPart(text=str(e))],
                created_at=error_now,
            )
            await self._persistence.create_event(error_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [error_event],
                },
            )
            await self._update_thread_last_event(thread_id, error_now)

            raise HandlerError(str(e), original=e) from e
        finally:
            state.closed = True
            if active is not None and self._run_registry is not None:
                self._run_registry.unregister(active)
            reset_turn(turn_token)
            reset_handler_context(runtime_tokens)

    async def _emit(self, event: AgentEvent, state: _TurnState) -> None:
        """The turn's side-channel emitter (``TurnContext.emit``).

        Tasks created during the turn copy its context and can call this after the handler
        finished (normally or not). Such late events are dropped with a warning, never raised,
        so a tool task that outlives the turn cannot write into a closed run or crash. While
        the loop is applying a yielded event, this waits for it (``state.lock``).
        """
        async with state.lock:
            if state.closed:
                logger.warning(
                    "[agents] emit after turn end dropped: send_type=%s thread=%s",
                    event.send_type,
                    state.thread_id,
                )
                return
            await self._apply_event(event, state)

    async def _apply_event(self, event: AgentEvent, state: _TurnState) -> None:
        """Persist and broadcast one handler event: the body of the ``execute`` loop, also run
        by the turn's emitter (``_emit``) for events sent outside the handler's ``yield``."""
        context = state.context
        result = state.result
        thread_id = state.thread_id
        c2s_content_type = state.c2s_content_type
        current_run_id = state.current_run_id
        current_agent_id = state.current_agent_id
        streams = state.streams
        event_now = _now()

        if event.send_type in ("text_delta", "reasoning_delta"):
            await self._on_stream_delta(
                streams, event, context=context, thread_id=thread_id, run_id=current_run_id, now=event_now
            )
            return

        if event.send_type == "run_start":
            current_run_id = state.current_run_id = _generate_id()
            current_agent_id = state.current_agent_id = event.data.get("agent_id")
            state.current_run_started_at = event_now
            if state.active is not None:
                state.active.run_id = current_run_id
            run = Run(
                id=current_run_id,
                thread_id=thread_id,
                agent_id=current_agent_id,
                status="running",
                started_at=event_now,
            )
            await self._persistence.create_run(run)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "run.upsert",
                    "run": run,
                },
            )

            result.user_event.run_id = current_run_id
            await self._persistence.update_event(result.user_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [result.user_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_C2S.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=result.user_event.id,
                data={"type": c2s_content_type},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "run_end":
            await self._finalize_open_streams(streams, context=context, thread_id=thread_id)
            if current_run_id:
                run = Run(
                    id=current_run_id,
                    thread_id=thread_id,
                    agent_id=current_agent_id,
                    status=event.data.get("status", "succeeded"),
                    started_at=state.current_run_started_at or event_now,
                    ended_at=event_now,
                    error=event.data.get("error"),
                )
                await self._persistence.update_run(run)
                await self._broadcast(
                    context.agent_id,
                    {
                        "type": "run.upsert",
                        "run": run,
                    },
                )
                state.current_run_id = None
                state.current_agent_id = None

        elif event.send_type == "text" and streams.get(event.data.get("stream_id") or "") is not None:
            await self._finalize_stream(
                streams.pop(event.data["stream_id"]),
                context=context,
                thread_id=thread_id,
                final_text=event.data.get("text"),
                source_event=event,
            )

        elif event.send_type == "reasoning" and streams.get(event.data.get("stream_id") or "") is not None:
            await self._finalize_stream(
                streams.pop(event.data["stream_id"]),
                context=context,
                thread_id=thread_id,
                final_text=event.data.get("text"),
                source_event=event,
            )

        elif event.send_type == "text":
            event_id = _generate_id()
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="message",
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                content=[WireS2C_TextPart(text=event.data["text"])],
                data=self._assistant_delivery_data(context),
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._dispatch_whatsapp_outbound(event, context, thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"type": "text"},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "reasoning":
            # Assistant reasoning: separate event type (kept out of `content`
            # so it never feeds memory.get_history / the LLM). Not dispatched
            # to external channels (WhatsApp) — internal display only.
            thread_event = ThreadEvent(
                id=_generate_id(),
                thread_id=thread_id,
                run_id=current_run_id,
                type="reasoning",
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                data={"text": event.data["text"]},
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )

        elif event.send_type == "audio":
            event_id = _generate_id()
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="message",
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                content=[
                    WireS2C_AudioPart(
                        url=event.data["url"],
                        mime_type=event.data.get("mime_type"),
                        duration=event.data.get("duration"),
                    )
                ],
                data=self._assistant_delivery_data(context),
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._dispatch_whatsapp_outbound(event, context, thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"type": "audio"},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "image":
            event_id = _generate_id()
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="message",
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                content=[
                    WireS2C_ImagePart(
                        url=event.data["url"],
                        mime_type=event.data.get("mime_type"),
                        alt=event.data.get("alt"),
                        filename=event.data.get("filename"),
                        ref_id=event.data.get("ref_id"),
                    )
                ],
                data=self._assistant_delivery_data(context),
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._dispatch_whatsapp_outbound(event, context, thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"type": "image"},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "document":
            event_id = _generate_id()
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="message",
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                content=[
                    WireS2C_DocumentPart(
                        url=event.data["url"],
                        filename=event.data["filename"],
                        mime_type=event.data["mime_type"],
                        size_bytes=event.data.get("size_bytes"),
                        ref_id=event.data.get("ref_id"),
                    )
                ],
                data=self._assistant_delivery_data(context),
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._dispatch_whatsapp_outbound(event, context, thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"type": "document"},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "video":
            event_id = _generate_id()
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="message",
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                content=[
                    WireS2C_VideoPart(
                        url=event.data["url"],
                        filename=event.data["filename"],
                        mime_type=event.data["mime_type"],
                        size_bytes=event.data.get("size_bytes"),
                        duration=event.data.get("duration"),
                        ref_id=event.data.get("ref_id"),
                    )
                ],
                data=self._assistant_delivery_data(context),
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._dispatch_whatsapp_outbound(event, context, thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"type": "video"},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "contact":
            event_id = _generate_id()
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="message",
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                content=[
                    WireS2C_ContactPart(
                        display_name=event.data.get("display_name") or "",
                        vcard=event.data.get("vcard"),
                        phones=event.data.get("phones") or [],
                    )
                ],
                data=self._assistant_delivery_data(context),
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._dispatch_whatsapp_outbound(event, context, thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"type": "contact"},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "template":
            template_name = str(event.data.get("template_name") or "").strip()
            template_language = str(event.data.get("template_language") or "").strip()
            display = f"[template: {template_name} ({template_language})]"
            event_id = _generate_id()
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="message",
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                content=[WireS2C_TextPart(text=display)],
                data={
                    **(self._assistant_delivery_data(context) or {}),
                    "template": {
                        "name": template_name,
                        "language": template_language,
                        "components": event.data.get("template_components") or [],
                    },
                },
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._dispatch_whatsapp_outbound(event, context, thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"type": "template", "name": template_name},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "form":
            event_id = _generate_id()
            elements_raw = event.data.get("elements", [])
            form_element_models = {
                "text_input": WireS2C_FormTextElement,
                "textarea_input": WireS2C_FormTextareaElement,
                "select_input": WireS2C_FormSelectElement,
                "radio_input": WireS2C_FormRadioElement,
                "checkbox_input": WireS2C_FormCheckboxElement,
                "file_input": WireS2C_FormFileElement,
            }
            validated_elements = []
            for el in elements_raw:
                el_type = el.get("type", "")
                model_cls = form_element_models.get(el_type)
                if model_cls:
                    validated_elements.append(model_cls(**el).model_dump(exclude_unset=True))
                else:
                    logger.warning("Unknown form element type: %s", el_type)
                    validated_elements.append(el)

            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="form",
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                content=None,
                data={
                    "message": event.data.get("message", ""),
                    "elements": validated_elements,
                    "submit_label": event.data.get("submit_label", "Send"),
                    "cancel_label": event.data.get("cancel_label", "Cancel"),
                    "size": event.data.get("size", "medium"),
                },
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"type": "form"},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type in ("chart", "carousel"):
            event_id = _generate_id()
            if event.send_type == "carousel":
                payload = CarouselEventData.model_validate(event.data).model_dump(exclude_none=True)
                metrics = {"type": "carousel", "count": len(payload["items"])}
            else:
                payload = WireS2C_ChartEventData(**event.data).model_dump(exclude_unset=True)
                metrics = {"type": "chart", "chart_type": payload.get("chart_type")}
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type=event.send_type,
                actor="assistant",
                author=event.data.get("author") or self._assistant_name,
                content=None,
                data=payload,
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data=metrics,
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "tool_call":
            event_id = _generate_id()
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="tool.call",
                actor="assistant",
                data={
                    "id": event.data["id"],
                    "name": event.data["name"],
                    "display_name": event.data.get("display_name"),
                    "args": event.data["args"],
                },
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.TOOL_CALLED.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"name": event.data["name"]},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "tool_result":
            thread_event = ThreadEvent(
                id=_generate_id(),
                thread_id=thread_id,
                run_id=current_run_id,
                type="tool.result",
                actor="tool",
                data={
                    "id": event.data.get("id"),
                    "name": event.data["name"],
                    "display_name": event.data.get("display_name"),
                    "args": event.data.get("args"),
                    "result": event.data["result"],
                },
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )

        elif event.send_type == "tool_transaction":
            event_id = _generate_id()
            thread_event = ThreadEvent(
                id=event_id,
                thread_id=thread_id,
                run_id=current_run_id,
                type="tool.transaction",
                actor="assistant",
                data={
                    "id": event.data["id"],
                    "name": event.data["name"],
                    "display_name": event.data.get("display_name"),
                    "args": event.data["args"],
                    "result": event.data["result"],
                },
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.TOOL_CALLED.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=current_run_id,
                event_id=event_id,
                data={"name": event.data["name"]},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )

        elif event.send_type == "event_update":
            target_event_id = event.data["event_id"]
            existing_event = await self._persistence.get_event(target_event_id)
            if not existing_event:
                logger.warning("[agents] event_update: event %s not found", target_event_id)
            else:
                existing_event.content = [deserialize_s2c_part(p) for p in event.data["content"]]
                await self._persistence.update_event(existing_event)
                await self._broadcast(
                    context.agent_id,
                    {
                        "type": "event.append",
                        "thread_id": existing_event.thread_id,
                        "events": [existing_event],
                    },
                )

        elif event.send_type == "thread_update":
            thread = await self._persistence.get_thread(thread_id)
            if thread:
                if event.data.get("title") is not None:
                    thread.title = event.data["title"]
                previous_queue = thread.queue
                if "queue" in event.data:
                    try:
                        thread.queue = resolve_thread_queue(
                            event.data.get("queue"),
                            workspace_id=thread.workspace_id,
                            allowed=context.allowed_queues,
                        )
                    except ValueError:
                        logger.warning(
                            "[agents] thread_update rejected queue=%s thread=%s",
                            event.data.get("queue"),
                            thread_id,
                        )
                    else:
                        if thread.queue != previous_queue:
                            queue_event = ThreadEvent(
                                id=_generate_id(),
                                thread_id=thread_id,
                                run_id=current_run_id,
                                type="thread.update",
                                actor="system",
                                author=self._assistant_name,
                                user=User(user_id=context.agent_id, user_name=self._assistant_name),
                                data={
                                    "field": "queue",
                                    "from": previous_queue,
                                    "to": thread.queue,
                                },
                                created_at=event_now,
                            )
                            await self._persistence.create_event(queue_event)
                            await self._broadcast(
                                context.agent_id,
                                {
                                    "type": "event.append",
                                    "thread_id": thread_id,
                                    "events": [queue_event],
                                },
                            )
                thread.updated_at = event_now
                await self._persistence.update_thread(thread)
                await self._broadcast(
                    context.agent_id,
                    {
                        "type": "thread.upsert",
                        "thread": thread,
                    },
                )

        elif event.send_type == "participant_add":
            from dooers.agents.server.thread_access import actor_id_is_participant

            thread = await self._persistence.get_thread(thread_id)
            if not thread:
                logger.warning("[agents] participant_add: thread %s not found", thread_id)
            else:
                # Lazy backfill agent on old threads before manage check.
                if not actor_id_is_participant(context.agent_id, thread):
                    await self._persistence.upsert_thread_participant(
                        thread_id,
                        User(user_id=context.agent_id, user_name=self._assistant_name),
                    )
                    thread = await self._persistence.get_thread(thread_id) or thread
                if not actor_id_is_participant(context.agent_id, thread):
                    logger.warning(
                        "[agents] participant_add denied: agent %s not a participant of %s",
                        context.agent_id,
                        thread_id,
                    )
                else:
                    raw = event.data.get("user") or {}
                    new_user = User(
                        user_id=str(raw.get("user_id") or ""),
                        user_name=raw.get("user_name"),
                        user_email=raw.get("user_email"),
                        identity_ids=list(raw.get("identity_ids") or []),
                    )
                    if new_user.user_id or new_user.user_email:
                        await self._persistence.upsert_thread_participant(thread_id, new_user)
                        updated = await self._persistence.get_thread(thread_id)
                        if updated:
                            await self._broadcast(
                                context.agent_id,
                                {
                                    "type": "thread.upsert",
                                    "thread": updated,
                                },
                            )

        elif event.send_type == "connector_interaction":
            thread_event = ThreadEvent(
                id=_generate_id(),
                thread_id=thread_id,
                run_id=current_run_id,
                type="connector.interaction",
                actor="system",
                data=event.data,
                created_at=event_now,
            )
            await self._persistence.create_event(thread_event)
            await self._broadcast(
                context.agent_id,
                {
                    "type": "event.append",
                    "thread_id": thread_id,
                    "events": [thread_event],
                },
            )

        if event.send_type not in ("thread_update", "participant_add"):
            await self._update_thread_last_event(thread_id, event_now)

    # --- run control -------------------------------------------------------------------

    def _register_active_run(self, thread_id: str, agent_id: str) -> ActiveRun | None:
        if self._run_registry is None:
            return None
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        return self._run_registry.register(thread_id=thread_id, agent_id=agent_id, task=task)

    async def _close_canceled_run(self, state: _TurnState, handler_stream: Any, *, reason: str) -> None:
        context = state.context
        thread_id = state.thread_id
        run_id = state.current_run_id
        with contextlib.suppress(BaseException):
            await handler_stream.aclose()
        await self._finalize_open_streams(state.streams, context=context, thread_id=thread_id, interrupted=True)
        now = _now()
        if run_id:
            run = Run(
                id=run_id,
                thread_id=thread_id,
                agent_id=state.current_agent_id,
                status="canceled",
                started_at=state.current_run_started_at or now,
                ended_at=now,
                error=reason,
            )
            await self._persistence.update_run(run)
            await self._broadcast(context.agent_id, {"type": "run.upsert", "run": run})
        await self._track_event(
            context.agent_id,
            AnalyticsEvent.RUN_CANCELED.value,
            thread_id=thread_id,
            user_id=context.user.user_id,
            run_id=run_id,
            data={"reason": reason},
            organization_id=context.organization_id,
            workspace_id=context.workspace_id,
        )
        logger.info("[agents] run canceled thread=%s run=%s reason=%s", thread_id, run_id, reason)

    # --- long-term memory bound to the turn ---------------------------------------------

    def _build_memory(self, context: HandlerContext, *, thread_id: str, event_id: str) -> AgentMemory:
        from dooers.agents.server.features.memory.api import LongTermMemory
        from dooers.agents.server.features.memory.models import MemoryOwner

        user = context.user or User(user_id="")
        owner = MemoryOwner(
            agent_id=context.agent_id,
            organization_id=context.organization_id or "",
            workspace_id=context.workspace_id or "",
            user_id=user.user_id or "",
            user_name=user.user_name or "",
        )
        long_term = LongTermMemory(
            self._memory_store,
            owner,
            notifier=self._memory_notifier,
            thread_id=thread_id,
            event_id=event_id,
        )
        from dooers.agents.server.features.skills.api import AgentSkills

        skills = AgentSkills(self._skill_store, owner, notifier=self._skill_notifier, thread_id=thread_id)
        return AgentMemory(thread_id=thread_id, persistence=self._persistence, long_term=long_term, skills=skills)

    # --- streaming ----------------------------------------------------------------------

    def _stream_thread_event(
        self,
        stream: _OpenStream,
        *,
        context: HandlerContext,
        thread_id: str,
        text: str,
        streaming: bool,
        interrupted: bool = False,
    ) -> ThreadEvent:
        if stream.kind == "reasoning":
            data: dict[str, Any] = {"text": text}
            if interrupted:
                data["interrupted"] = True
            return ThreadEvent(
                id=stream.event_id,
                thread_id=thread_id,
                run_id=stream.run_id,
                type="reasoning",
                actor="assistant",
                author=stream.author,
                data=data,
                created_at=stream.created_at,
                streaming=streaming,
                finalized=None if streaming else True,
            )
        delivery = self._assistant_delivery_data(context) or {}
        if interrupted:
            delivery = {**delivery, "interrupted": True}
        return ThreadEvent(
            id=stream.event_id,
            thread_id=thread_id,
            run_id=stream.run_id,
            type="message",
            actor="assistant",
            author=stream.author,
            content=[WireS2C_TextPart(text=text)],
            data=delivery or None,
            created_at=stream.created_at,
            streaming=streaming,
            finalized=None if streaming else True,
        )

    async def _on_stream_delta(
        self,
        streams: dict[str, _OpenStream],
        event: AgentEvent,
        *,
        context: HandlerContext,
        thread_id: str,
        run_id: str | None,
        now: datetime,
    ) -> None:
        stream_id = str(event.data.get("stream_id") or "")
        delta = str(event.data.get("delta") or "")
        if not stream_id:
            return
        stream = streams.get(stream_id)
        if stream is None:
            if not delta:
                return
            stream = _OpenStream(
                event_id=_generate_id(),
                kind="reasoning" if event.send_type == "reasoning_delta" else "text",
                author=event.data.get("author") or self._assistant_name,
                created_at=now,
                run_id=run_id,
                text=delta,
                last_flush=time.monotonic(),
            )
            streams[stream_id] = stream
            draft = self._stream_thread_event(stream, context=context, thread_id=thread_id, text=delta, streaming=True)
            await self._broadcast(context.agent_id, {"type": "event.append", "thread_id": thread_id, "events": [draft]})
            return
        if not delta:
            return
        stream.text += delta
        stream.pending += delta
        if time.monotonic() - stream.last_flush >= STREAM_FLUSH_SECONDS or len(stream.pending) >= STREAM_FLUSH_CHARS:
            await self._flush_stream(stream, context=context, thread_id=thread_id)

    async def _flush_stream(self, stream: _OpenStream, *, context: HandlerContext, thread_id: str) -> None:
        if not stream.pending:
            return
        stream.seq += 1
        payload = {
            "type": "event.delta",
            "thread_id": thread_id,
            "event_id": stream.event_id,
            "run_id": stream.run_id,
            "kind": stream.kind,
            "delta": stream.pending,
            "seq": stream.seq,
        }
        stream.pending = ""
        stream.last_flush = time.monotonic()
        await self._broadcast(context.agent_id, payload)

    async def _finalize_stream(
        self,
        stream: _OpenStream,
        *,
        context: HandlerContext,
        thread_id: str,
        final_text: str | None = None,
        source_event: AgentEvent | None = None,
        interrupted: bool = False,
    ) -> ThreadEvent:
        text = final_text if final_text is not None else stream.text
        thread_event = self._stream_thread_event(
            stream, context=context, thread_id=thread_id, text=text, streaming=False, interrupted=interrupted
        )
        await self._persistence.create_event(thread_event)
        if stream.kind == "text" and text.strip():
            outbound = source_event or AgentEvent(send_type="text", data={"text": text, "author": stream.author})
            if outbound.data.get("text") != text:
                outbound = AgentEvent(send_type="text", data={**outbound.data, "text": text})
            await self._dispatch_whatsapp_outbound(outbound, context, thread_event)
        await self._broadcast(context.agent_id, {"type": "event.append", "thread_id": thread_id, "events": [thread_event]})
        if stream.kind == "text":
            await self._track_event(
                context.agent_id,
                AnalyticsEvent.MESSAGE_S2C.value,
                thread_id=thread_id,
                user_id=context.user.user_id,
                run_id=stream.run_id,
                event_id=stream.event_id,
                data={"type": "text", "streamed": True, "interrupted": interrupted},
                organization_id=context.organization_id,
                workspace_id=context.workspace_id,
            )
        await self._update_thread_last_event(thread_id, _now())
        return thread_event

    async def _finalize_open_streams(
        self,
        streams: dict[str, _OpenStream],
        *,
        context: HandlerContext,
        thread_id: str,
        interrupted: bool = False,
    ) -> None:
        for stream_id in list(streams):
            stream = streams.pop(stream_id)
            if not stream.text.strip() and not interrupted:
                continue
            await self._finalize_stream(stream, context=context, thread_id=thread_id, interrupted=interrupted)

    async def _dispatch_whatsapp_outbound(
        self,
        event: AgentEvent,
        context: HandlerContext,
        thread_event: ThreadEvent | None = None,
    ) -> None:
        if not self._whatsapp_outbound:
            return
        outbound_event = self._resolve_whatsapp_event(event, context)
        if not outbound_event.data.get("whatsapp"):
            logger.debug(
                "[agents] whatsapp outbound skipped: channel=%s send_type=%s reason=no_route",
                context.channel,
                event.send_type,
            )
            return
        logger.debug(
            "[agents] whatsapp outbound: channel=%s send_type=%s has_route=true",
            context.channel,
            event.send_type,
        )
        outcome = await self._whatsapp_outbound(outbound_event, context)
        await self._record_whatsapp_delivery(thread_event, outcome)

    async def _record_whatsapp_delivery(self, thread_event: ThreadEvent | None, outcome: Any) -> None:
        if thread_event is None or not isinstance(outcome, dict):
            return
        status = str(outcome.get("status") or "").strip()
        if status not in {"accepted", "failed"}:
            return
        data = dict(thread_event.data or {})
        delivery = dict(data.get("delivery") or {})
        delivery["status"] = status
        wa_message_id = str(outcome.get("wa_message_id") or "").strip()
        if wa_message_id:
            delivery["wa_message_id"] = wa_message_id
        if outcome.get("error_code") is not None:
            delivery["error_code"] = outcome.get("error_code")
        message = str(outcome.get("error_message") or "").strip()
        if message:
            delivery["error_message"] = message[:500]
        data["delivery"] = delivery
        thread_event.data = data
        await self._persistence.update_event(thread_event)

    @staticmethod
    def _resolve_whatsapp_event(event: AgentEvent, context: HandlerContext) -> AgentEvent:
        if event.data.get("whatsapp"):
            return event
        if (context.channel or "").strip() != "whatsapp":
            return event
        channel_meta = context.channel_meta if isinstance(context.channel_meta, dict) else {}
        whatsapp = channel_meta.get("whatsapp")
        if not isinstance(whatsapp, dict):
            return event
        to_e164 = str(whatsapp.get("to_e164") or context.user.user_id or "").strip()
        instance_id = str(whatsapp.get("instance_id") or "").strip()
        if not to_e164 or not instance_id:
            logger.debug(
                "[agents] whatsapp route unresolved: channel=whatsapp user_id=%s to_e164=%s instance_id=%s",
                context.user.user_id,
                to_e164,
                instance_id,
            )
            return event
        return AgentEvent(
            send_type=event.send_type,
            data={
                **event.data,
                "whatsapp": {"to_e164": to_e164, "instance_id": instance_id},
            },
        )

    @staticmethod
    def _assistant_delivery_data(context: HandlerContext) -> dict[str, Any] | None:
        channel = (context.channel or "").strip()
        if not channel or channel == "dooers-platform":
            return None

        delivery: dict[str, Any] = {"channel": channel}
        channel_meta = context.channel_meta if isinstance(context.channel_meta, dict) else {}
        if channel == "whatsapp":
            whatsapp = channel_meta.get("whatsapp")
            if isinstance(whatsapp, dict):
                to_e164 = str(whatsapp.get("to_e164") or context.user.user_id or "").strip()
                if to_e164:
                    delivery["to_e164"] = to_e164
                instance_id = str(whatsapp.get("instance_id") or "").strip()
                if instance_id:
                    delivery["instance_id"] = instance_id
        elif channel == "dooers-public-chat":
            public_chat_label = str(channel_meta.get("public_chat_label") or "").strip()
            if not public_chat_label:
                nested_meta = channel_meta.get("public_chat")
                if isinstance(nested_meta, dict):
                    public_chat_label = str(nested_meta.get("label") or "").strip()
            if public_chat_label:
                delivery["public_chat_label"] = public_chat_label

        return {"delivery": delivery}

    @staticmethod
    def _inbound_source_data(context: HandlerContext) -> dict[str, Any] | None:
        channel = (context.channel or "").strip()
        if not channel or channel == "dooers-platform":
            return None
        source: dict[str, Any] = {"channel": channel}
        channel_meta = context.channel_meta if isinstance(context.channel_meta, dict) else {}
        if channel == "whatsapp":
            whatsapp = channel_meta.get("whatsapp")
            if isinstance(whatsapp, dict):
                from_e164 = str(whatsapp.get("from_e164") or context.user.user_id or "").strip()
                if from_e164:
                    source["from_e164"] = from_e164
                to_e164 = str(
                    whatsapp.get("agent_phone_e164") or whatsapp.get("to_e164") or ""
                ).strip()
                if to_e164:
                    source["to_e164"] = to_e164
                instance_id = str(whatsapp.get("instance_id") or "").strip()
                if instance_id:
                    source["instance_id"] = instance_id
                if "from_me" in whatsapp:
                    source["from_me"] = bool(whatsapp.get("from_me"))
                if "self_chat" in whatsapp:
                    source["self_chat"] = bool(whatsapp.get("self_chat"))
                wa_mid = str(whatsapp.get("wa_message_id") or "").strip()
                if wa_mid:
                    source["wa_message_id"] = wa_mid
        elif channel == "dooers-public-chat":
            public_chat_label = str(channel_meta.get("public_chat_label") or "").strip()
            if not public_chat_label:
                nested_meta = channel_meta.get("public_chat")
                if isinstance(nested_meta, dict):
                    public_chat_label = str(nested_meta.get("label") or "").strip()
            if public_chat_label:
                source["public_chat_label"] = public_chat_label
        return {"source": source}

    async def _mask_secret_form_values(self, data: dict) -> dict:
        """``data`` with the values of the answered form's ``password`` fields replaced by a mask.

        The field types come from the stored form event (``form_event_id``), never from the client.
        """
        values = data.get("values")
        form_event_id = data.get("form_event_id")
        if not isinstance(values, dict) or not form_event_id:
            return data
        try:
            form_event = await self._persistence.get_event(str(form_event_id))
        except Exception:  # noqa: BLE001 — unknown form: mask nothing rather than fail the turn
            logger.warning("form.response: could not load form %s to mask secrets", form_event_id, exc_info=True)
            return data
        elements = ((form_event.data or {}).get("elements") or []) if form_event else []
        secret = {e.get("name") for e in elements if isinstance(e, dict) and e.get("input_type") == "password"}
        if not secret & set(values):
            return data
        masked = {k: (SECRET_MASK if k in secret and v not in (None, "") else v) for k, v in values.items()}
        return {**data, "values": masked}

    @classmethod
    def _with_inbound_source_data(
        cls, base_data: dict[str, Any] | None, context: HandlerContext
    ) -> dict[str, Any] | None:
        source_data = cls._inbound_source_data(context)
        if not base_data:
            return source_data
        if not source_data:
            return base_data
        return {**base_data, **source_data}

    async def _broadcast(self, agent_id: str, payload: dict[str, Any]) -> None:
        if self._broadcast_callback:
            await self._broadcast_callback(agent_id, payload)

    async def _track_event(
        self,
        agent_id: str,
        event: str,
        *,
        thread_id: str | None = None,
        user_id: str | None = None,
        run_id: str | None = None,
        event_id: str | None = None,
        data: dict[str, Any] | None = None,
        organization_id: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        if self._analytics_collector:
            await self._analytics_collector.track(
                event=event,
                agent_id=agent_id,
                thread_id=thread_id,
                user_id=user_id,
                run_id=run_id,
                event_id=event_id,
                data=data,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )

    async def _update_thread_last_event(self, thread_id: str, timestamp: datetime) -> None:
        thread = await self._persistence.get_thread(thread_id)
        if thread:
            thread.last_event_at = timestamp
            thread.updated_at = timestamp
            await self._persistence.update_thread(thread)

    def _create_analytics(
        self,
        agent_id: str,
        thread_id: str,
        user_id: str | None,
        organization_id: str | None,
        workspace_id: str | None,
    ) -> AgentAnalytics:
        if self._analytics_collector:
            return AgentAnalytics(
                agent_id=agent_id,
                thread_id=thread_id,
                user_id=user_id,
                run_id=None,
                collector=self._analytics_collector,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )

        class NoopCollector:
            async def track(self, **kwargs) -> None:
                pass

            async def feedback(self, **kwargs) -> None:
                pass

        return AgentAnalytics(
            agent_id=agent_id,
            thread_id=thread_id,
            user_id=user_id,
            run_id=None,
            collector=NoopCollector(),  # type: ignore
            organization_id=organization_id,
            workspace_id=workspace_id,
        )

    def _create_settings(self, agent_id: str, user_id: str | None = None) -> AgentSettings:
        if self._settings_schema and self._settings_broadcaster:
            return AgentSettings(
                agent_id=agent_id,
                schema=self._settings_schema,
                persistence=self._persistence,
                broadcaster=self._settings_broadcaster,
                user_id=user_id,
            )

        from dooers.agents.server.features.settings.models import SettingsSchema

        class NoopBroadcaster:
            async def broadcast_snapshot(self, **kwargs) -> None:
                pass

            async def broadcast_patch(self, **kwargs) -> None:
                pass

        class NoopPersistence:
            async def get_settings(self, agent_id: str) -> dict:
                return {}

            async def update_setting(self, agent_id: str, field_id: str, value) -> None:
                pass

            async def set_settings(self, agent_id: str, values: dict) -> None:
                pass

        return AgentSettings(
            agent_id=agent_id,
            schema=SettingsSchema(fields=[]),
            persistence=NoopPersistence(),  # type: ignore
            broadcaster=NoopBroadcaster(),  # type: ignore
        )

    @staticmethod
    def _wire_filename_for_chat_blob_key(data: dict[str, Any], part_type: str) -> str:
        fn = data.get("filename")
        if isinstance(fn, str) and fn.strip():
            return fn.strip()
        if part_type == "image":
            return "image"
        if part_type == "audio":
            return "audio"
        return "file"

    async def _resolve_upload_entry_for_ref(
        self,
        ref_id: str,
        *,
        agent_id: str,
        thread_id: str | None,
        data: dict[str, Any],
        part_type: str,
    ) -> UploadEntry:
        """Prefer in-process upload store; fall back to durable chat artifact blob."""
        entry: UploadEntry | None = None
        if self._upload_store:
            entry = self._upload_store.consume(ref_id)
        if self._agent_config and chat_storage_service_ready(self._agent_config):
            wire_fn = self._wire_filename_for_chat_blob_key(data, part_type)
            mime_raw = data.get("mime_type")
            mime_hint = mime_raw.strip() if isinstance(mime_raw, str) else None
            # Always promote when we have a thread id, even if this replica already
            # resolved bytes from the in-memory upload store. Otherwise the durable
            # object stays only under ``no-thread/`` and later hydration signs a
            # thread-scoped URL for an object that does not exist (GCS still returns
            # a signed URL string without verifying the blob).
            if (thread_id or "").strip():
                await asyncio.to_thread(
                    partial(
                        promote_orphan_chat_artifact_if_present,
                        self._agent_config,
                        agent_id=agent_id,
                        thread_id=thread_id,
                        ref_id=ref_id,
                        filename=wire_fn,
                        mime_hint=mime_hint,
                    )
                )
            if entry is None:
                entry = await asyncio.to_thread(
                    partial(
                        try_fetch_upload_entry_from_blob,
                        self._agent_config,
                        agent_id=agent_id,
                        thread_id=thread_id,
                        ref_id=ref_id,
                        filename=wire_fn,
                        mime_hint=mime_hint,
                    )
                )
        if entry is None:
            raise UploadReferenceError(f"Upload reference '{ref_id}' not found or expired")
        return entry

    async def _resolve_content_parts_async(
        self,
        parts: list[WireC2S_ContentPart | dict[str, Any]],
        *,
        agent_id: str,
        thread_id: str | None,
    ) -> tuple[list[ContentPart], list[WireS2C_ContentPart]]:
        """Resolve C2S wire content parts into handler format (with bytes) and
        storage format (metadata only, no bytes).

        Returns (handler_parts, storage_parts).
        """
        handler_parts: list[ContentPart] = []
        storage_parts: list[WireS2C_ContentPart] = []
        persist = False
        if any(
            bool(getattr(part, "data_base64", None) if not isinstance(part, dict) else part.get("data_base64"))
            for part in parts
        ):
            persist = await self._should_persist_attachments(agent_id)

        for part in parts:
            if hasattr(part, "model_dump"):
                data = part.model_dump()
            elif isinstance(part, dict):
                data = dict(part)
            else:
                raise ValueError(f"Unsupported content part: {type(part)}")

            data = await self._ingest_inline_media_part(
                data,
                agent_id=agent_id,
                thread_id=thread_id,
                persist=persist,
            )

            part_type = data.get("type")

            video_ok = accepts_video(self._allowed_content_types)
            if part_type == "video" and not video_ok:
                raise UnsupportedContentTypeError(
                    "Video attachments are not supported yet. Send text, audio, images, or documents.",
                )

            if part_type == "text":
                handler_parts.append(TextPart(text=data["text"]))
                storage_parts.append(WireS2C_TextPart(text=data["text"]))

            elif part_type in ("audio", "image", "document", "video") and data.get("ref_id"):
                # WebSocket path — upload store first, then durable blob (replica / TTL)
                ref_id = data["ref_id"]
                entry = await self._resolve_upload_entry_for_ref(
                    ref_id,
                    agent_id=agent_id,
                    thread_id=thread_id,
                    data=data,
                    part_type=part_type,
                )

                if part_type == "audio":
                    wire_url = data.get("url")
                    url_str = wire_url.strip() if isinstance(wire_url, str) else None
                    if url_str == "":
                        url_str = None
                    handler_parts.append(
                        AudioPart(
                            data=entry.data,
                            mime_type=entry.mime_type,
                            duration=data.get("duration"),
                            filename=entry.filename,
                            url=url_str,
                        )
                    )
                    storage_parts.append(
                        WireS2C_AudioPart(
                            mime_type=entry.mime_type,
                            duration=data.get("duration"),
                            filename=entry.filename,
                            url=url_str,
                            ref_id=ref_id,
                        )
                    )
                elif part_type == "image":
                    wire_url = data.get("url")
                    url_str = wire_url.strip() if isinstance(wire_url, str) else None
                    if url_str == "":
                        url_str = None
                    handler_parts.append(
                        ImagePart(
                            data=entry.data,
                            mime_type=entry.mime_type,
                            filename=entry.filename,
                            url=url_str,
                        )
                    )
                    storage_parts.append(
                        WireS2C_ImagePart(
                            mime_type=entry.mime_type,
                            filename=entry.filename,
                            url=url_str,
                            ref_id=ref_id,
                        )
                    )
                elif part_type == "video" or (video_ok and is_video_mime(entry.mime_type)):
                    # A video, or a video the chat sent as a document (clients older than the video
                    # part): the handler gets a VideoPart; history keeps the type the client sent.
                    wire_url = data.get("url")
                    url_str = wire_url.strip() if isinstance(wire_url, str) else None
                    if url_str == "":
                        url_str = None
                    handler_parts.append(
                        VideoPart(
                            data=entry.data,
                            mime_type=entry.mime_type,
                            filename=entry.filename,
                            size_bytes=entry.size_bytes,
                            duration=data.get("duration"),
                            url=url_str,
                        )
                    )
                    storage_cls = WireS2C_VideoPart if part_type == "video" else WireS2C_DocumentPart
                    storage_parts.append(
                        storage_cls(
                            mime_type=entry.mime_type,
                            filename=entry.filename,
                            size_bytes=entry.size_bytes,
                            url=url_str,
                            ref_id=ref_id,
                        )
                    )
                elif part_type == "document":
                    wire_url = data.get("url")
                    url_str = wire_url.strip() if isinstance(wire_url, str) else None
                    if url_str == "":
                        url_str = None
                    handler_parts.append(
                        DocumentPart(
                            data=entry.data,
                            mime_type=entry.mime_type,
                            filename=entry.filename,
                            size_bytes=entry.size_bytes,
                            url=url_str,
                        )
                    )
                    storage_parts.append(
                        WireS2C_DocumentPart(
                            mime_type=entry.mime_type,
                            filename=entry.filename,
                            size_bytes=entry.size_bytes,
                            url=url_str,
                            ref_id=ref_id,
                        )
                    )

            elif part_type in ("audio", "image", "document", "video") and not data.get("ref_id") and data.get("url"):
                durl = data["url"]
                url_str = durl.strip() if isinstance(durl, str) else None
                if not url_str:
                    raise ValueError("url required for URL-only content part")
                if part_type == "audio":
                    handler_parts.append(
                        AudioPart(
                            data=b"",
                            mime_type=data.get("mime_type") or "application/octet-stream",
                            duration=data.get("duration"),
                            filename=data.get("filename"),
                            url=url_str,
                        )
                    )
                    storage_parts.append(
                        WireS2C_AudioPart(
                            mime_type=data.get("mime_type"),
                            duration=data.get("duration"),
                            filename=data.get("filename"),
                            url=url_str,
                        )
                    )
                elif part_type == "image":
                    handler_parts.append(
                        ImagePart(
                            data=b"",
                            mime_type=data.get("mime_type") or "image/*",
                            filename=data.get("filename"),
                            url=url_str,
                        )
                    )
                    storage_parts.append(
                        WireS2C_ImagePart(
                            mime_type=data.get("mime_type"),
                            filename=data.get("filename"),
                            url=url_str,
                        )
                    )
                elif part_type == "video" or (video_ok and is_video_mime(data.get("mime_type"))):
                    handler_parts.append(
                        VideoPart(
                            data=b"",
                            mime_type=data.get("mime_type") or "video/*",
                            filename=data.get("filename"),
                            size_bytes=data.get("size_bytes"),
                            duration=data.get("duration"),
                            url=url_str,
                        )
                    )
                    storage_cls = WireS2C_VideoPart if part_type == "video" else WireS2C_DocumentPart
                    storage_parts.append(
                        storage_cls(
                            mime_type=data.get("mime_type"),
                            filename=data.get("filename") or ("file" if part_type != "video" else None),
                            size_bytes=data.get("size_bytes"),
                            url=url_str,
                        )
                    )
                else:
                    fn = (data.get("filename") or "file") or "file"
                    handler_parts.append(
                        DocumentPart(
                            data=b"",
                            mime_type=data.get("mime_type") or "application/octet-stream",
                            filename=fn,
                            size_bytes=int(data.get("size_bytes") or 0),
                            url=url_str,
                        )
                    )
                    storage_parts.append(
                        WireS2C_DocumentPart(
                            mime_type=data.get("mime_type"),
                            filename=fn,
                            size_bytes=data.get("size_bytes"),
                            url=url_str,
                        )
                    )

            elif part_type == "contact":
                c = ContactPart(
                    display_name=(data.get("display_name") or "").strip(),
                    vcard=data.get("vcard"),
                    phones=data.get("phones") or [],
                )
                handler_parts.append(c)
                storage_parts.append(
                    WireS2C_ContactPart(
                        display_name=c.display_name,
                        vcard=c.vcard,
                        phones=c.phones,
                    )
                )

            elif part_type == "audio" and "data" in data:
                # Dispatch path — bytes passed directly
                durl = data.get("url")
                url_str = durl.strip() if isinstance(durl, str) else None
                if url_str == "":
                    url_str = None
                handler_parts.append(
                    AudioPart(
                        data=data["data"],
                        mime_type=data.get("mime_type", ""),
                        duration=data.get("duration"),
                        filename=data.get("filename"),
                        url=url_str,
                    )
                )
                storage_parts.append(
                    WireS2C_AudioPart(
                        mime_type=data.get("mime_type"),
                        duration=data.get("duration"),
                        filename=data.get("filename"),
                        url=url_str,
                    )
                )

            elif part_type == "image" and "data" in data:
                durl = data.get("url")
                url_str = durl.strip() if isinstance(durl, str) else None
                if url_str == "":
                    url_str = None
                handler_parts.append(
                    ImagePart(
                        data=data["data"],
                        mime_type=data.get("mime_type", ""),
                        filename=data.get("filename"),
                        url=url_str,
                    )
                )
                storage_parts.append(
                    WireS2C_ImagePart(
                        mime_type=data.get("mime_type"),
                        filename=data.get("filename"),
                        url=url_str,
                    )
                )

            elif part_type == "document" and "data" in data:
                durl = data.get("url")
                url_str = durl.strip() if isinstance(durl, str) else None
                if url_str == "":
                    url_str = None
                handler_parts.append(
                    DocumentPart(
                        data=data["data"],
                        mime_type=data.get("mime_type", ""),
                        filename=data.get("filename", ""),
                        size_bytes=data.get("size_bytes", 0),
                        url=url_str,
                    )
                )
                storage_parts.append(
                    WireS2C_DocumentPart(
                        mime_type=data.get("mime_type"),
                        filename=data.get("filename"),
                        size_bytes=data.get("size_bytes"),
                        url=url_str,
                    )
                )

            else:
                raise UnsupportedContentTypeError(
                    f"Unsupported content type {part_type!r}. Only text, audio, image, document, and contact are supported.",
                )

        return handler_parts, storage_parts

    async def _should_persist_attachments(self, agent_id: str) -> bool:
        cfg = self._agent_config
        if not cfg or not bool(getattr(cfg, "store_chat_uploads", False)):
            return False
        if not chat_storage_service_ready(cfg):
            return False
        try:
            values = await self._persistence.get_settings(agent_id)
        except Exception:
            logger.exception("persist_chat_attachments read failed agent_id=%s", agent_id)
            return False
        return bool(values.get(PERSIST_CHAT_ATTACHMENTS_FIELD))

    async def _ingest_inline_media_part(
        self,
        data: dict[str, Any],
        *,
        agent_id: str,
        thread_id: str | None,
        persist: bool,
    ) -> dict[str, Any]:
        prepared = prepare_inline_media_part(data)
        inline = prepared.pop("_inline_bytes", None)
        if not isinstance(inline, (bytes, bytearray)) or not inline:
            return prepared
        blob = bytes(inline)
        if self._upload_store is not None:
            try:
                ref_id = self._upload_store.store(
                    blob,
                    str(prepared.get("filename") or "file"),
                    str(prepared.get("mime_type") or "application/octet-stream"),
                )
            except ValueError:
                logger.warning("inline media exceeds upload store limit; keeping in-memory bytes")
                prepared["data"] = blob
                return prepared
            prepared["ref_id"] = ref_id
            if persist:
                await self._persist_inline_artifact(
                    agent_id=agent_id,
                    thread_id=thread_id,
                    ref_id=ref_id,
                    data=prepared,
                    blob=blob,
                )
            return prepared
        prepared["data"] = blob
        return prepared

    async def _persist_inline_artifact(
        self,
        *,
        agent_id: str,
        thread_id: str | None,
        ref_id: str,
        data: dict[str, Any],
        blob: bytes,
    ) -> None:
        cfg = self._agent_config
        if not cfg:
            return
        filename = str(data.get("filename") or "file")
        mime = str(data.get("mime_type") or "application/octet-stream")
        try:
            enforce_allowed_chat_file_kind(
                filename=filename,
                mime_type=mime,
                allowed_raw=getattr(cfg, "allowed_content_types", None),
                extra_document_extensions=getattr(cfg, "chat_upload_document_extensions", None),
            )
        except ValueError:
            logger.info(
                "skip durable persist for disallowed/unknown kind filename=%s mime=%s",
                filename,
                mime,
            )
            return
        try:
            await asyncio.to_thread(
                partial(
                    put_chat_artifact,
                    cfg,
                    data=blob,
                    content_type=mime,
                    agent_id=agent_id,
                    thread_id=thread_id,
                    ref_id=ref_id,
                    filename=filename,
                )
            )
        except Exception:
            logger.exception("Chat artifact blob upload failed for inline channel media ref_id=%s", ref_id)

    def _extract_message(self, content: list[ContentPart]) -> str:
        texts = []
        for part in content:
            if isinstance(part, TextPart):
                texts.append(part.text)
            elif isinstance(part, ContactPart):
                line = part.display_name.strip() or "Contact"
                texts.append(f"{line} [contact card]")
        joined = " ".join(t for t in texts if t and str(t).strip()).strip()
        if joined:
            return joined
        fallback: list[str] = []
        for part in content:
            if isinstance(part, ImagePart):
                fallback.append("[image]")
            elif isinstance(part, AudioPart):
                fallback.append("[audio]")
            elif isinstance(part, DocumentPart):
                fallback.append(f"[document: {part.filename or 'file'}]")
        return " ".join(fallback)


def _chat_connectors(chat_context: ChatContext | None) -> dict[str, tuple[str, ...]]:
    """``chat_context.connectors`` as the turn's ``connectors_off`` / ``connectors_use`` (clean slugs)."""
    switches = chat_context.connectors if chat_context is not None else None
    if switches is None:
        return {}

    def clean(slugs: list[str]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(s.strip() for s in slugs if isinstance(s, str) and s.strip()))

    return {"connectors_off": clean(switches.off), "connectors_use": clean(switches.use)}
