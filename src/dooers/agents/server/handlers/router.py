from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol

import bcrypt

from dooers.agents.server.auth_validation import AuthValidationClient
from dooers.agents.server.broadcast import (
    PipelineBroadcaster,
    broadcast_thread_upsert,
    make_memory_notifier,
    make_skill_notifier,
)
from dooers.agents.server.config import AgentConfig
from dooers.agents.server.exceptions import HandlerError, UnsupportedContentTypeError
from dooers.agents.server.features.settings.models import (
    SettingsFieldVisibility,
    SettingsSchema,
    is_personal_user,
    merge_user_values,
    normalize_setting_value,
    user_settings_key,
)
from dooers.agents.server.handlers.pipeline import Handler, HandlerContext, HandlerPipeline, UploadReferenceError
from dooers.agents.server.handlers.thread_artifacts import list_thread_artifacts
from dooers.agents.server.persistence.base import Persistence
from dooers.agents.server.protocol.frames import (
    AckPayload,
    C2S_AnalyticsSubscribe,
    C2S_AnalyticsUnsubscribe,
    C2S_Connect,
    C2S_EventCreate,
    C2S_EventList,
    C2S_Feedback,
    C2S_MemoryCreate,
    C2S_MemoryDelete,
    C2S_MemoryList,
    C2S_MemoryPrefsGet,
    C2S_MemoryPrefsUpdate,
    C2S_MemoryUpdate,
    C2S_Ping,
    C2S_RunCancel,
    C2S_SettingsMergeServiceSecrets,
    C2S_SettingsPatch,
    C2S_SettingsPublicSchema,
    C2S_SettingsSeed,
    C2S_SettingsSubscribe,
    C2S_SettingsUnsubscribe,
    C2S_SkillCreate,
    C2S_SkillDelete,
    C2S_SkillExport,
    C2S_SkillFile,
    C2S_SkillFiles,
    C2S_SkillImport,
    C2S_SkillList,
    C2S_SkillPurge,
    C2S_SkillRestore,
    C2S_SkillSecretGrant,
    C2S_SkillSecretRevoke,
    C2S_SkillSecrets,
    C2S_SkillTrash,
    C2S_SkillUntrash,
    C2S_SkillUpdate,
    C2S_SkillUploadChunk,
    C2S_SkillVersions,
    C2S_ThreadArtifactsList,
    C2S_ThreadDelete,
    C2S_ThreadList,
    C2S_ThreadParticipantsAdd,
    C2S_ThreadSearch,
    C2S_ThreadSubscribe,
    C2S_ThreadUnsubscribe,
    C2S_ThreadUpdate,
    ClientToServer,
    EventListResultPayload,
    FeedbackAckPayload,
    MemoryListResultPayload,
    MemoryPrefsPayload,
    S2C_Ack,
    S2C_EventListResult,
    S2C_FeedbackAck,
    S2C_MemoryListResult,
    S2C_MemoryPrefs,
    S2C_Pong,
    S2C_SettingsPublicSchemaResult,
    S2C_SkillListResult,
    S2C_SkillResult,
    S2C_ThreadArtifactsListResult,
    S2C_ThreadDeleted,
    S2C_ThreadListResult,
    S2C_ThreadSearchResult,
    S2C_ThreadSnapshot,
    S2C_ThreadUpsert,
    ServerToClient,
    SettingsPublicSchemaResultPayload,
    SkillListResultPayload,
    SkillResultPayload,
    ThreadArtifactsListResultPayload,
    ThreadDeletedPayload,
    ThreadListResultPayload,
    ThreadSearchResultPayload,
    ThreadSnapshotPayload,
    ThreadUpsertPayload,
)
from dooers.agents.server.protocol.models import Thread, ThreadEvent, User, WorkspaceQueueCatalog
from dooers.agents.server.protocol.parser import serialize_frame
from dooers.agents.server.registry import ConnectionRegistry
from dooers.agents.server.thread_access import (
    ThreadViewGrantStore,
    actor_id_is_participant,
    attach_thread_access,
    resolve_list_scope,
    resolve_thread_access,
    thread_supervision_mode_from_settings,
    thread_supervision_requires_reason,
    user_is_thread_participant,
)
from dooers.agents.server.thread_queue import QueueValidationError
from dooers.agents.server.version import PACKAGE_VERSION, SERVER_NAME

if TYPE_CHECKING:
    from dooers.agents.server.features.analytics.collector import AnalyticsCollector
    from dooers.agents.server.features.memory.api import MemoryNotifier
    from dooers.agents.server.features.memory.store import MemoryStore
    from dooers.agents.server.features.settings.broadcaster import SettingsBroadcaster
    from dooers.agents.server.features.skills.api import SkillNotifier
    from dooers.agents.server.features.skills.store import SkillStore
    from dooers.agents.server.runs import RunRegistry
    from dooers.agents.server.upload_store import UploadStore

logger = logging.getLogger("agents")

#: ``run.cancel`` closes a ``running`` row no process owns only after this long (crash recovery).
STALE_RUN_SECONDS = 10 * 60


class WebSocketProtocol(Protocol):
    async def receive_text(self) -> str: ...
    async def send_text(self, data: str) -> None: ...
    async def close(self, code: int = 1000) -> None: ...


# Re-export for tests that still import from router
_user_is_thread_participant = user_is_thread_participant


def _can_access_thread(user: User, thread: Thread, *, connection_workspace_id: str) -> bool:
    return resolve_thread_access(user, thread, connection_workspace_id=connection_workspace_id).read


def _generate_id() -> str:
    return str(uuid.uuid4())


def _queue_catalog_slugs(queues: list[WorkspaceQueueCatalog]) -> list[str] | None:
    slugs = [queue.slug for queue in queues if queue.slug]
    return slugs or None


# Latest page on first subscribe. Older events come from event.list / loadOlderEvents.
_THREAD_SNAPSHOT_LIMIT = 500

# Longest title search the server accepts (thread.search).
_THREAD_SEARCH_MAX_QUERY = 200


def _now() -> datetime:
    return datetime.now(UTC)


def _resolve_channel(metadata: dict[str, Any] | None) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(metadata, dict):
        return "dooers-platform", None
    raw = metadata.get("channel")
    channel = str(raw).strip() if raw is not None else ""
    if not channel:
        channel = "dooers-platform"
    raw_meta = metadata.get("channel_meta")
    channel_meta = raw_meta if isinstance(raw_meta, dict) else None
    return channel, channel_meta


def _can_access_creator_settings(user: User, *, agent_owner_user_id: str | None) -> bool:
    """Creator-level settings: org owner/manager, or the platform agent owner user."""
    # The actual org role: ``organization_role`` may be lowered for thread supervision.
    if (user.organization_member_role or user.organization_role) in ("owner", "manager"):
        return True
    if agent_owner_user_id and user.user_id == agent_owner_user_id:
        return True
    return False


def _can_edit_own_settings(user: User | None) -> bool:
    """USER fields are personal: any signed-in dashboard user edits their own values."""
    return bool(user and user.connection_type == "dashboard" and is_personal_user(user.user_id))


def _can_configure_runtime_settings(user: User | None, *, can_configure_settings: bool) -> bool:
    """Runtime settings require an authenticated dashboard session with agent configure access."""
    return bool(user and user.connection_type == "dashboard" and can_configure_settings)


class Router:
    def __init__(
        self,
        persistence: Persistence,
        handler: Handler,
        registry: ConnectionRegistry,
        subscriptions: dict[str, set[str]],
        analytics_collector: AnalyticsCollector | None = None,
        settings_broadcaster: SettingsBroadcaster | None = None,
        settings_schema: SettingsSchema | None = None,
        agent_seed_secret: str = "",
        assistant_name: str = "Assistant",
        analytics_subscriptions: dict[str, set[str]] | None = None,
        settings_subscriptions: dict[str, set[str]] | None = None,
        settings_ws_context: dict[str, dict[str, Any]] | None = None,
        upload_store: UploadStore | None = None,
        auth_validator: AuthValidationClient | None = None,
        allowed_content_types: frozenset[str] | None = None,
        content_policy_denial_message: str | None = None,
        hydrate_thread_events_for_client: (Callable[[list[ThreadEvent], Thread], Awaitable[list[ThreadEvent]]] | None) = None,
        agent_config: AgentConfig | None = None,
        whatsapp_outbound: Any = None,
        view_grants: ThreadViewGrantStore | None = None,
        run_registry: RunRegistry | None = None,
        memory_store: MemoryStore | None = None,
        memory_notifier: MemoryNotifier | None = None,
        skill_store: SkillStore | None = None,
        skill_notifier: SkillNotifier | None = None,
        pipeline_broadcaster: PipelineBroadcaster | None = None,
        background_turns: bool | None = None,
    ):
        self._run_registry = run_registry
        self._memory_store = memory_store
        self._memory_notifier = memory_notifier or make_memory_notifier(registry)
        self._skill_store = skill_store
        self._skill_notifier = skill_notifier or make_skill_notifier(registry)
        #: Skill uploads in progress on this socket: upload_id -> pieces received so far.
        self._skill_uploads: dict[str, bytearray] = {}
        self._pipeline_broadcaster = pipeline_broadcaster or PipelineBroadcaster(
            registry=registry,
            persistence=persistence,
            subscriptions=subscriptions,
            hydrate=hydrate_thread_events_for_client,
        )
        #: Run ``event.create`` turns off the receive loop so pings, ``run.cancel`` and other
        #: frames are served while the agent works. Defaults on when a run registry is wired
        #: (``AgentServer.handle``); routers built by hand keep the old inline behaviour.
        self._background_turns = run_registry is not None if background_turns is None else background_turns
        #: One queue (and one worker task) per thread: a thread's turns keep their order, while
        #: different threads run in parallel — a long answer in one chat does not hold the others.
        self._turn_queues: dict[str, asyncio.Queue[tuple[WebSocketProtocol, C2S_EventCreate]]] = {}
        self._turn_workers: dict[str, asyncio.Task] = {}
        max_parallel = getattr(agent_config, "max_parallel_turns", 4) if agent_config is not None else 4
        self._turn_slots = asyncio.Semaphore(max(1, int(max_parallel or 1)))
        self._thread_locks: dict[str, asyncio.Lock] = {}
        self._persistence = persistence
        self._handler = handler
        self._registry = registry
        self._subscriptions = subscriptions

        self._analytics_collector = analytics_collector
        self._settings_broadcaster = settings_broadcaster
        self._settings_schema = settings_schema
        self._agent_seed_secret = (agent_seed_secret or "").strip()
        self._assistant_name = assistant_name
        self._analytics_subscriptions = analytics_subscriptions if analytics_subscriptions is not None else {}
        self._settings_subscriptions = settings_subscriptions if settings_subscriptions is not None else {}
        self._settings_ws_context = settings_ws_context if settings_ws_context is not None else {}
        self._view_grants = view_grants if view_grants is not None else ThreadViewGrantStore()

        self._auth_validator: AuthValidationClient | None = auth_validator

        self._ws: WebSocketProtocol | None = None
        self._ws_id: str = _generate_id()
        self._agent_id: str | None = None
        self._user: User | None = None
        self._organization_id: str = ""
        self._workspace_id: str = ""
        self._workspace_queues: list[WorkspaceQueueCatalog] = []
        self._agent_owner_user_id: str | None = None
        self._can_configure_settings: bool = False
        self._subscribed_threads: set[str] = set()
        self._rate_limits: dict[str, Any] = {}
        self._event_timestamps: deque[float] = deque()
        self._closed = False

        self._hydrate_thread_events = hydrate_thread_events_for_client
        self._agent_config = agent_config
        self._whatsapp_outbound = whatsapp_outbound

        self._pipeline = HandlerPipeline(
            persistence=persistence,
            broadcast_callback=self._broadcast_to_agent_dict,
            analytics_collector=analytics_collector,
            settings_broadcaster=settings_broadcaster,
            settings_schema=settings_schema,
            assistant_name=assistant_name,
            upload_store=upload_store,
            allowed_content_types=allowed_content_types,
            content_policy_denial_message=content_policy_denial_message,
            agent_config=agent_config,
            whatsapp_outbound=whatsapp_outbound,
            run_registry=run_registry,
            memory_store=memory_store,
            memory_notifier=self._memory_notifier,
            skill_store=skill_store,
            skill_notifier=self._skill_notifier,
        )

    @property
    def closed(self) -> bool:
        """True once this router closed the socket (rejected handshake); stop reading from it."""
        return self._closed

    async def _hydrate_events_for_client(
        self,
        events: list[ThreadEvent],
        thread: Thread | None,
    ) -> list[ThreadEvent]:
        if not self._hydrate_thread_events or not thread:
            return events
        return await self._hydrate_thread_events(events, thread)

    async def _send(self, ws: WebSocketProtocol, frame: ServerToClient) -> None:
        """Send a frame; ignore closed sockets (client often disconnects after PATCH before slow hooks finish)."""
        try:
            await ws.send_text(serialize_frame(frame))
        except RuntimeError as e:
            if "close" in str(e).lower():
                return
            raise
        except Exception as e:
            if type(e).__name__ in ("WebSocketDisconnect", "ConnectionClosedOK", "ConnectionClosedError"):
                return
            raise

    async def _send_ack(
        self,
        ws: WebSocketProtocol,
        ack_id: str,
        ok: bool = True,
        error: dict[str, str] | None = None,
        server: dict[str, str] | None = None,
    ) -> None:
        frame = S2C_Ack(
            id=_generate_id(),
            payload=AckPayload(ack_id=ack_id, ok=ok, error=error, server=server),
        )
        await self._send(ws, frame)

    async def _broadcast_to_agent(self, frame: ServerToClient) -> None:
        """Broadcast a frame to all connections for the current agent."""
        if not self._agent_id:
            return
        if isinstance(frame, S2C_ThreadUpsert):
            await broadcast_thread_upsert(self._registry, self._agent_id, frame.payload.thread)
            return
        message = serialize_frame(frame)
        await self._registry.broadcast(self._agent_id, message)

    async def _broadcast_to_agent_except_self(self, ws: WebSocketProtocol, frame: ServerToClient) -> None:
        """Broadcast a frame to all connections for the current agent except this one."""
        if not self._agent_id:
            return
        message = serialize_frame(frame)
        await self._registry.broadcast_except(self._agent_id, ws, message)

    async def _broadcast_to_agent_dict(self, agent_id: str, payload: dict[str, Any]) -> None:
        """Pipeline payload → S2C frames, delivered only to sockets allowed to see the thread."""
        await self._pipeline_broadcaster(agent_id, payload)

    async def route(self, ws: WebSocketProtocol, frame: ClientToServer) -> None:
        self._ws = ws
        match frame:
            case C2S_Connect():
                await self._handle_connect(ws, frame)
            case C2S_ThreadList():
                await self._handle_thread_list(ws, frame)
            case C2S_ThreadSearch():
                await self._handle_thread_search(ws, frame)
            case C2S_ThreadSubscribe():
                await self._handle_thread_subscribe(ws, frame)
            case C2S_ThreadUnsubscribe():
                await self._handle_thread_unsubscribe(ws, frame)
            case C2S_ThreadDelete():
                await self._handle_thread_delete(ws, frame)
            case C2S_ThreadParticipantsAdd():
                await self._handle_thread_participants_add(ws, frame)
            case C2S_ThreadUpdate():
                await self._handle_thread_update(ws, frame)
            case C2S_EventCreate():
                if self._background_turns:
                    self._enqueue_turn(ws, frame)
                else:
                    await self._handle_event_create(ws, frame)
            case C2S_EventList():
                await self._handle_event_list(ws, frame)
            case C2S_ThreadArtifactsList():
                await self._handle_thread_artifacts_list(ws, frame)
            case C2S_AnalyticsSubscribe():
                await self._handle_analytics_subscribe(ws, frame)
            case C2S_AnalyticsUnsubscribe():
                await self._handle_analytics_unsubscribe(ws, frame)
            case C2S_Feedback():
                await self._handle_feedback(ws, frame)

            case C2S_SettingsSubscribe():
                await self._handle_settings_subscribe(ws, frame)
            case C2S_SettingsUnsubscribe():
                await self._handle_settings_unsubscribe(ws, frame)
            case C2S_SettingsPatch():
                await self._handle_settings_patch(ws, frame)
            case C2S_SettingsPublicSchema():
                await self._handle_settings_public_schema(ws, frame)
            case C2S_SettingsSeed():
                await self._handle_settings_seed(ws, frame)
            case C2S_SettingsMergeServiceSecrets():
                await self._handle_settings_merge_service_secrets(ws, frame)

            case C2S_RunCancel():
                await self._handle_run_cancel(ws, frame)
            case C2S_MemoryList():
                await self._handle_memory_list(ws, frame)
            case C2S_MemoryCreate():
                await self._handle_memory_create(ws, frame)
            case C2S_MemoryUpdate():
                await self._handle_memory_update(ws, frame)
            case C2S_MemoryDelete():
                await self._handle_memory_delete(ws, frame)
            case C2S_MemoryPrefsGet():
                await self._handle_memory_prefs_get(ws, frame)
            case C2S_MemoryPrefsUpdate():
                await self._handle_memory_prefs_update(ws, frame)
            case C2S_SkillList():
                await self._handle_skill_list(ws, frame)
            case C2S_SkillCreate():
                await self._handle_skill_create(ws, frame)
            case C2S_SkillUpdate():
                await self._handle_skill_update(ws, frame)
            case C2S_SkillDelete():
                await self._handle_skill_delete(ws, frame)
            case C2S_SkillUploadChunk():
                await self._handle_skill_upload_chunk(ws, frame)
            case C2S_SkillImport():
                await self._handle_skill_import(ws, frame)
            case (
                C2S_SkillFiles()
                | C2S_SkillFile()
                | C2S_SkillExport()
                | C2S_SkillVersions()
                | C2S_SkillRestore()
                | C2S_SkillTrash()
                | C2S_SkillUntrash()
                | C2S_SkillPurge()
                | C2S_SkillSecrets()
                | C2S_SkillSecretGrant()
                | C2S_SkillSecretRevoke()
            ):
                await self._handle_skill_request(ws, frame)

            case C2S_Ping():
                await self._handle_ping(ws, frame)

    async def _handle_ping(self, ws: WebSocketProtocol, frame: C2S_Ping) -> None:
        await self._send(
            ws,
            S2C_Pong(id=_generate_id(), payload={}),
        )

    def _discard_feature_subscriptions(self, agent_id: str) -> None:
        """Remove this socket from the analytics/settings subscription maps for ``agent_id``."""
        for subscriptions in (self._analytics_subscriptions, self._settings_subscriptions):
            if agent_id in subscriptions:
                subscriptions[agent_id].discard(self._ws_id)
                if not subscriptions[agent_id]:
                    del subscriptions[agent_id]
        self._settings_ws_context.pop(self._ws_id, None)

    # --- background turns --------------------------------------------------------------

    def _enqueue_turn(self, ws: WebSocketProtocol, frame: C2S_EventCreate) -> None:
        """Queue a turn behind the earlier turns of the same thread.

        A message without ``thread_id`` opens a new thread, so it gets a queue of its own. Each
        worker runs in its own task, which keeps per-turn context (RAG scope, sandbox session,
        OTEL span) isolated: it lives in ContextVars / task-keyed maps.
        """
        key = frame.payload.thread_id or f"new:{frame.id}"
        queue = self._turn_queues.get(key)
        if queue is None:
            queue = asyncio.Queue()
            self._turn_queues[key] = queue
        queue.put_nowait((ws, frame))
        worker = self._turn_workers.get(key)
        if worker is None or worker.done():
            self._turn_workers[key] = asyncio.create_task(self._turn_worker_loop(key), name=f"dooers-turns-{self._ws_id}-{key}")

    async def _turn_worker_loop(self, key: str) -> None:
        queue = self._turn_queues[key]
        while True:
            try:
                ws, frame = queue.get_nowait()
            except asyncio.QueueEmpty:
                # No await between the check and the removal: a turn queued meanwhile cannot be lost.
                self._turn_queues.pop(key, None)
                self._turn_workers.pop(key, None)
                return
            try:
                async with self._turn_slots:
                    await self._handle_event_create(ws, frame)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — one failed turn must not stop the thread's queue
                logger.exception("[agents] background turn failed ws=%s thread=%s", self._ws_id, key)

    async def wait_idle(self) -> None:
        """Wait until every queued turn of this connection finished (tests, graceful shutdown)."""
        while self._turn_workers:
            await asyncio.gather(*list(self._turn_workers.values()), return_exceptions=True)

    def _stop_turn_worker(self) -> None:
        """On disconnect: drop turns that never started, let the ones in flight finish."""
        for queue in self._turn_queues.values():
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

    # --- run control ---------------------------------------------------------------------

    async def _handle_run_cancel(self, ws: WebSocketProtocol, frame: C2S_RunCancel) -> None:
        if not self._agent_id:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "NOT_CONNECTED", "message": "Must connect first"})
            return
        thread_id = (frame.payload.thread_id or "").strip()
        thread = await self._persistence.get_thread(thread_id) if thread_id else None
        if thread is None or thread.agent_id != self._agent_id:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "NOT_FOUND", "message": "Thread not found"})
            return
        user = self._user or User(user_id="")
        access = resolve_thread_access(user, thread, connection_workspace_id=self._workspace_id)
        if not (access.write or access.manage):
            await self._send_ack(ws, frame.id, ok=False, error={"code": "FORBIDDEN", "message": "Cannot stop runs on this thread"})
            return
        signalled = 0
        if self._run_registry is not None:
            signalled = self._run_registry.cancel(thread_id, run_id=frame.payload.run_id, reason="user_canceled", by=user.user_id or None)
        if signalled == 0:
            signalled = await self._cancel_stale_runs(thread_id, frame.payload.run_id)
        if signalled == 0:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "RUN_NOT_FOUND", "message": "No active run on this thread"})
            return
        logger.info("[agents] run.cancel thread=%s run=%s by=%s", thread_id, frame.payload.run_id, user.user_id)
        await self._send_ack(ws, frame.id)

    async def _cancel_stale_runs(self, thread_id: str, run_id: str | None) -> int:
        """Close ``running`` rows nobody in this process executes and that are clearly abandoned
        (crash or redeploy mid-run) so the UI stops waiting forever."""
        from dooers.agents.server.protocol.models import Run

        try:
            runs = await self._persistence.list_runs(thread_id=thread_id, status="running", limit=20)
        except Exception:  # noqa: BLE001
            return 0
        now = datetime.now(UTC)
        closed = 0
        for run in runs:
            if run_id and run.id != run_id:
                continue
            if (now - run.started_at).total_seconds() < STALE_RUN_SECONDS:
                continue
            ended = Run(
                id=run.id,
                thread_id=run.thread_id,
                agent_id=run.agent_id,
                status="canceled",
                started_at=run.started_at,
                ended_at=now,
                error="stale_run",
            )
            await self._persistence.update_run(ended)
            await self._broadcast_to_agent_dict(self._agent_id or "", {"type": "run.upsert", "run": ended})
            closed += 1
        return closed

    # --- long-term memory ------------------------------------------------------------------

    def _memory_owner(self):
        from dooers.agents.server.features.memory.models import MemoryOwner

        user = self._user or User(user_id="")
        return MemoryOwner(
            agent_id=self._agent_id or "",
            organization_id=self._organization_id,
            workspace_id=self._workspace_id,
            user_id=user.user_id or "",
            user_name=user.user_name or "",
        )

    def _memory_api(self):
        from dooers.agents.server.features.memory.api import LongTermMemory

        return LongTermMemory(self._memory_store, self._memory_owner(), notifier=self._memory_notifier)

    def _can_manage_workspace_memory(self) -> bool:
        user = self._user or User(user_id="")
        if not self._workspace_id:
            return False
        return user.system_role == "admin" or user.organization_role in ("owner", "manager") or user.workspace_role == "manager"

    async def _memory_guard(self, ws: WebSocketProtocol, frame_id: str):
        if not self._agent_id:
            await self._send_ack(ws, frame_id, ok=False, error={"code": "NOT_CONNECTED", "message": "Must connect first"})
            return None
        api = self._memory_api()
        if not api.available:
            await self._send_ack(
                ws, frame_id, ok=False, error={"code": "MEMORY_UNAVAILABLE", "message": "Long-term memory is not available"}
            )
            return None
        return api

    async def _handle_memory_list(self, ws: WebSocketProtocol, frame: C2S_MemoryList) -> None:
        api = self._memory_api()
        if not self._agent_id or not api.available:
            await self._send(
                ws,
                S2C_MemoryListResult(
                    id=_generate_id(),
                    payload=MemoryListResultPayload(memories=[], available=False),
                ),
            )
            return
        try:
            offset = max(0, int(frame.payload.cursor or 0))
        except ValueError:
            offset = 0
        limit = max(1, min(int(frame.payload.limit or 50), 200))
        records, has_more = await api.list(scope=frame.payload.scope, query=frame.payload.query, limit=limit, offset=offset)
        await self._send(
            ws,
            S2C_MemoryListResult(
                id=_generate_id(),
                payload=MemoryListResultPayload(
                    memories=records,
                    cursor=str(offset + len(records)) if has_more else None,
                    has_more=has_more,
                    available=True,
                    can_manage_workspace=self._can_manage_workspace_memory(),
                ),
            ),
        )

    async def _handle_memory_create(self, ws: WebSocketProtocol, frame: C2S_MemoryCreate) -> None:
        api = await self._memory_guard(ws, frame.id)
        if api is None:
            return
        payload = frame.payload
        # Any member may add to the workspace memory from the panel: it is an explicit choice
        # ("Workspace" in the form), never inferred. Without a workspace there is no one to share with.
        if payload.scope == "workspace" and not self._workspace_id:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "FORBIDDEN", "message": "No workspace to share with"})
            return
        try:
            await api.remember(
                payload.content,
                scope=payload.scope,
                kind=payload.kind,
                tags=payload.tags,
                pinned=payload.pinned,
                created_by=f"user:{api.owner.user_id}",
            )
        except ValueError as e:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "INVALID_PAYLOAD", "message": str(e)})
            return
        await self._send_ack(ws, frame.id)

    async def _memory_target(self, ws: WebSocketProtocol, frame_id: str, memory_id: str):
        api = await self._memory_guard(ws, frame_id)
        if api is None:
            return None, None
        record = await api.get(memory_id)
        if record is None:
            await self._send_ack(ws, frame_id, ok=False, error={"code": "NOT_FOUND", "message": "Memory not found"})
            return None, None
        if not api.can_modify(record, manager=self._can_manage_workspace_memory()):
            await self._send_ack(
                ws,
                frame_id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Only managers and its author edit a workspace memory"},
            )
            return None, None
        return api, record

    async def _handle_memory_update(self, ws: WebSocketProtocol, frame: C2S_MemoryUpdate) -> None:
        api, record = await self._memory_target(ws, frame.id, frame.payload.memory_id)
        if api is None or record is None:
            return
        if frame.payload.scope == "workspace" and record.scope == "user":
            shared = await api.share(record.id)
            if shared is None:
                await self._send_ack(ws, frame.id, ok=False, error={"code": "FORBIDDEN", "message": "No workspace to share with"})
            else:
                await self._send_ack(ws, frame.id)
            return
        try:
            await api.update(
                record.id,
                content=frame.payload.content,
                tags=frame.payload.tags,
                pinned=frame.payload.pinned,
                kind=frame.payload.kind,
            )
        except ValueError as e:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "INVALID_PAYLOAD", "message": str(e)})
            return
        await self._send_ack(ws, frame.id)

    async def _handle_memory_delete(self, ws: WebSocketProtocol, frame: C2S_MemoryDelete) -> None:
        api, record = await self._memory_target(ws, frame.id, frame.payload.memory_id)
        if api is None or record is None:
            return
        await api.forget(record.id)
        await self._send_ack(ws, frame.id)

    async def _send_prefs(self, recipients: list[WebSocketProtocol], prefs: Any, available: bool) -> None:
        frame = S2C_MemoryPrefs(id=_generate_id(), payload=MemoryPrefsPayload(prefs=prefs, available=available))
        for target in recipients:
            await self._send(target, frame)

    async def _handle_memory_prefs_get(self, ws: WebSocketProtocol, frame: C2S_MemoryPrefsGet) -> None:
        api = self._memory_api()
        prefs = await api.preferences()
        await self._send_prefs([ws], prefs, api.available and bool(self._agent_id))

    async def _handle_memory_prefs_update(self, ws: WebSocketProtocol, frame: C2S_MemoryPrefsUpdate) -> None:
        api = await self._memory_guard(ws, frame.id)
        if api is None:
            return
        prefs = await api.set_preferences(
            enabled=frame.payload.enabled,
            custom_instructions=frame.payload.custom_instructions,
            about_me=frame.payload.about_me,
        )
        await self._send_ack(ws, frame.id)
        recipients = self._registry.connections_for_user(self._agent_id or "", api.owner.user_id) or [ws]
        await self._send_prefs(recipients, prefs, True)

    # --- skills ----------------------------------------------------------------------------

    def _skills_api(self):
        from dooers.agents.server.features.skills.api import AgentSkills

        return AgentSkills(
            self._skill_store,
            self._memory_owner(),
            notifier=self._skill_notifier,
            configurator=_can_configure_runtime_settings(self._user, can_configure_settings=self._can_configure_settings),
        )

    async def _skills_guard(self, ws: WebSocketProtocol, frame_id: str):
        if not self._agent_id:
            await self._send_ack(ws, frame_id, ok=False, error={"code": "NOT_CONNECTED", "message": "Must connect first"})
            return None
        api = self._skills_api()
        if not api.available:
            await self._send_ack(ws, frame_id, ok=False, error={"code": "SKILLS_UNAVAILABLE", "message": "Skills are not available"})
            return None
        return api

    async def _handle_skill_list(self, ws: WebSocketProtocol, frame: C2S_SkillList) -> None:
        api = self._skills_api()
        available = bool(self._agent_id) and api.available
        used, limit = await api.usage() if available else (0, 0)
        await self._send(
            ws,
            S2C_SkillListResult(
                id=_generate_id(),
                payload=SkillListResultPayload(
                    skills=await api.list() if available else [],
                    available=available,
                    can_manage_workspace=self._can_manage_workspace_memory(),
                    can_manage_agent=available and api.configurator,
                    in_workspace=bool(self._workspace_id),
                    files_enabled=available and self._skill_store is not None and self._skill_store.blobs.available,
                    storage_used_bytes=used,
                    storage_limit_bytes=limit,
                ),
            ),
        )

    async def _handle_skill_create(self, ws: WebSocketProtocol, frame: C2S_SkillCreate) -> None:
        from dooers.agents.server.features.skills.models import SkillError

        api = await self._skills_guard(ws, frame.id)
        if api is None:
            return
        payload = frame.payload
        manager = self._can_manage_workspace_memory()
        created_by = f"user:{api.owner.user_id}"
        try:
            if payload.markdown is not None:
                stem = (payload.filename or "").rsplit("/", 1)[-1]
                stem = stem[:-3] if stem.lower().endswith(".md") else stem
                await api.import_markdown(payload.markdown, scope=payload.scope, fallback_name=stem, created_by=created_by, manager=manager)
            else:
                await api.save(
                    payload.name or "",
                    payload.description or "",
                    payload.body or "",
                    scope=payload.scope,
                    created_by=created_by,
                    manager=manager,
                )
        except SkillError as e:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "INVALID_PAYLOAD", "message": str(e)})
            return
        await self._send_ack(ws, frame.id)

    async def _skill_target(self, ws: WebSocketProtocol, frame_id: str, skill_id: str):
        api = await self._skills_guard(ws, frame_id)
        if api is None:
            return None, None
        record = await api.get(skill_id)
        if record is None:
            await self._send_ack(ws, frame_id, ok=False, error={"code": "NOT_FOUND", "message": "Skill not found"})
            return None, None
        if not api.can_modify(record, manager=self._can_manage_workspace_memory()):
            await self._send_ack(
                ws,
                frame_id,
                ok=False,
                error={
                    "code": "FORBIDDEN",
                    "message": "Only who configures the agent edits its skills"
                    if record.scope == "agent"
                    else "Only managers and its author edit a workspace skill",
                },
            )
            return None, None
        return api, record

    async def _handle_skill_update(self, ws: WebSocketProtocol, frame: C2S_SkillUpdate) -> None:
        from dooers.agents.server.features.skills.models import SkillError

        api, record = await self._skill_target(ws, frame.id, frame.payload.skill_id)
        if api is None or record is None:
            return
        try:
            if frame.payload.scope in ("workspace", "agent") and record.scope == "user":
                if await api.share(record.id, frame.payload.scope) is None:
                    await self._send_ack(ws, frame.id, ok=False, error={"code": "FORBIDDEN", "message": "Nowhere to share with"})
                    return
            await api.update(
                record.id,
                name=frame.payload.name,
                description=frame.payload.description,
                body=frame.payload.body,
                enabled=frame.payload.enabled,
                secrets=frame.payload.secrets,
            )
        except SkillError as e:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "INVALID_PAYLOAD", "message": str(e)})
            return
        await self._send_ack(ws, frame.id)

    async def _handle_skill_delete(self, ws: WebSocketProtocol, frame: C2S_SkillDelete) -> None:
        api, record = await self._skill_target(ws, frame.id, frame.payload.skill_id)
        if api is None or record is None:
            return
        await api.delete(record.id)
        await self._send_ack(ws, frame.id)

    _SKILL_CHUNK_BYTES = 1024 * 1024
    _SKILL_EXPORT_PIECE = 512 * 1024

    async def _skill_result(self, ws: WebSocketProtocol, ack_id: str, data: dict[str, Any]) -> None:
        await self._send(ws, S2C_SkillResult(id=_generate_id(), payload=SkillResultPayload(ack_id=ack_id, data=data)))

    async def _handle_skill_upload_chunk(self, ws: WebSocketProtocol, frame: C2S_SkillUploadChunk) -> None:
        import base64
        import binascii

        from dooers.agents.server.features.skills.models import SKILL_MAX_BUNDLE_BYTES

        if await self._skills_guard(ws, frame.id) is None:
            return
        payload = frame.payload
        try:
            piece = base64.b64decode(payload.data, validate=True)
        except (binascii.Error, ValueError):
            await self._send_ack(ws, frame.id, ok=False, error={"code": "INVALID_PAYLOAD", "message": "piece is not base64"})
            return
        if len(piece) > self._SKILL_CHUNK_BYTES:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "INVALID_PAYLOAD", "message": "piece larger than 1 MB"})
            return
        if payload.index == 0:
            if len(self._skill_uploads) >= 3 and payload.upload_id not in self._skill_uploads:
                self._skill_uploads.pop(next(iter(self._skill_uploads)))
            self._skill_uploads[payload.upload_id] = bytearray()
        buffer = self._skill_uploads.get(payload.upload_id)
        if buffer is None:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "NOT_FOUND", "message": "upload not started"})
            return
        if len(buffer) + len(piece) > SKILL_MAX_BUNDLE_BYTES:
            self._skill_uploads.pop(payload.upload_id, None)
            await self._send_ack(ws, frame.id, ok=False, error={"code": "INVALID_PAYLOAD", "message": "the file is larger than 30 MB"})
            return
        buffer.extend(piece)
        await self._send_ack(ws, frame.id)

    async def _handle_skill_import(self, ws: WebSocketProtocol, frame: C2S_SkillImport) -> None:
        from dooers.agents.server.features.skills.models import SkillError

        api = await self._skills_guard(ws, frame.id)
        if api is None:
            return
        data = self._skill_uploads.pop(frame.payload.upload_id, None)
        if data is None:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "NOT_FOUND", "message": "upload not found"})
            return
        try:
            record, created = await api.import_file(
                bytes(data),
                filename=frame.payload.filename,
                scope=frame.payload.scope,
                created_by=f"user:{api.owner.user_id}",
                manager=self._can_manage_workspace_memory(),
            )
        except SkillError as e:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "INVALID_PAYLOAD", "message": str(e)})
            return
        await self._skill_result(ws, frame.id, {"skill": record.model_dump(mode="json"), "created": created})
        await self._send_ack(ws, frame.id)

    async def _handle_skill_request(self, ws: WebSocketProtocol, frame: Any) -> None:
        """Reads and actions on one skill: files, versions, export, trash, secret permissions."""
        import base64

        from dooers.agents.server.features.skills.models import SkillError

        api = await self._skills_guard(ws, frame.id)
        if api is None:
            return
        ref = frame.payload
        kind = frame.type
        manager = self._can_manage_workspace_memory()

        def fail(code: str, message: str):
            return self._send_ack(ws, frame.id, ok=False, error={"code": code, "message": message})

        try:
            if kind == "skill.trash":
                skills = await api.trash()
                await self._skill_result(ws, frame.id, {"skills": [r.model_dump(mode="json") for r in skills]})
            elif kind in ("skill.secrets", "skill.secret.grant", "skill.secret.revoke"):
                # Any person who follows the skill manages their own permissions for it.
                record = await api.load(ref.skill_id, count_use=False) or await api.get(ref.skill_id)
                if record is None:
                    return await fail("NOT_FOUND", "Skill not found")
                if kind == "skill.secret.grant" and not await api.grant_secret(record.id, ref.secret or ""):
                    return await fail("INVALID_PAYLOAD", "this skill does not use that secret")
                if kind == "skill.secret.revoke":
                    await api.revoke_secret(record.id, ref.secret or "")
                await self._skill_result(
                    ws,
                    frame.id,
                    {"skill_id": record.id, "declared": record.secrets, "granted": await api.granted_secrets(record.id)},
                )
            elif kind in ("skill.untrash", "skill.purge"):
                record = await api.get(ref.skill_id, include_trash=True)
                if record is None or record.deleted_at is None:
                    return await fail("NOT_FOUND", "Skill not in the trash")
                if not api.can_modify(record, manager=manager):
                    return await fail("FORBIDDEN", "You cannot change this skill")
                if kind == "skill.untrash":
                    await api.untrash(record.id)
                else:
                    await api.purge(record.id)
            else:
                record = await api.get(ref.skill_id)
                if record is None:
                    return await fail("NOT_FOUND", "Skill not found")
                if kind == "skill.files":
                    files = await api.files(record.id, version=ref.version) or []
                    await self._skill_result(
                        ws,
                        frame.id,
                        {
                            "skill_id": record.id,
                            "version": ref.version or record.version,
                            "files": [f.model_dump() for f in files],
                        },
                    )
                elif kind == "skill.file":
                    found = await api.read_file(record.id, ref.path or "", version=ref.version)
                    if found is None:
                        return await fail("NOT_FOUND", "File not found")
                    content, mime = found
                    if len(content) > 5 * 1024 * 1024:
                        return await fail("TOO_LARGE", "File too large to preview; download the skill instead")
                    await self._skill_result(
                        ws,
                        frame.id,
                        {
                            "skill_id": record.id,
                            "path": ref.path,
                            "mime": mime,
                            "size": len(content),
                            "data": base64.b64encode(content).decode(),
                        },
                    )
                elif kind == "skill.versions":
                    versions = await api.versions(record.id)
                    await self._skill_result(
                        ws,
                        frame.id,
                        {
                            "skill_id": record.id,
                            "active": record.version,
                            "versions": [
                                {
                                    "number": v.number,
                                    "created_at": v.created_at.isoformat(),
                                    "created_by": v.created_by,
                                    "author_name": v.author_name,
                                    "note": v.note,
                                    "file_count": len(v.files),
                                    "total_bytes": v.total_bytes,
                                }
                                for v in versions
                            ],
                        },
                    )
                elif kind == "skill.export":
                    exported = await api.export_file(record.id, version=ref.version)
                    if exported is None:
                        return await fail("NOT_FOUND", "Version not found")
                    filename, content, mime = exported
                    size = self._SKILL_EXPORT_PIECE
                    total = max(1, -(-len(content) // size))
                    for index in range(total):
                        await self._skill_result(
                            ws,
                            frame.id,
                            {
                                "filename": filename,
                                "mime": mime,
                                "size": len(content),
                                "index": index,
                                "total": total,
                                "data": base64.b64encode(content[index * size : (index + 1) * size]).decode(),
                            },
                        )
                elif kind == "skill.restore":
                    if not api.can_modify(record, manager=manager):
                        return await fail("FORBIDDEN", "You cannot change this skill")
                    await api.restore(record.id, int(ref.number or 0))
        except SkillError as e:
            return await fail("INVALID_PAYLOAD", str(e))
        await self._send_ack(ws, frame.id)

    async def cleanup(self) -> None:
        self._stop_turn_worker()
        logger.info(
            "[agents] router cleanup: ws=%s, agent=%s, had_analytics_sub=%s",
            self._ws_id,
            self._agent_id,
            self._ws_id in self._analytics_subscriptions.get(self._agent_id or "", set()),
        )
        if self._agent_id:
            await self._registry.unregister(self._agent_id, self._ws)

            self._discard_feature_subscriptions(self._agent_id)

        self._settings_ws_context.pop(self._ws_id, None)
        self._event_timestamps.clear()

        if self._ws_id in self._subscriptions:
            del self._subscriptions[self._ws_id]

    async def _reject_connect(self, ws: WebSocketProtocol, frame_id: str, code: str, message: str, *, agent_id: str | None = None) -> None:
        """Refuse a handshake: drop any session state, ack the error and close the socket."""
        if self._agent_id:
            await self._registry.unregister(self._agent_id, ws)
            self._discard_feature_subscriptions(self._agent_id)
        self._ws = None
        self._agent_id = None
        self._user = None
        self._organization_id = ""
        self._workspace_id = ""
        self._workspace_queues = []
        self._agent_owner_user_id = None
        self._can_configure_settings = False
        self._rate_limits = {}
        self._subscriptions.pop(self._ws_id, None)
        self._subscribed_threads.clear()

        logger.info("[agents] connect rejected agent=%s code=%s reason=%s", agent_id, code, message)
        await self._send_ack(ws, frame_id, ok=False, error={"code": code, "message": message})
        self._closed = True
        try:
            await ws.close(code=1008)
        except Exception:
            pass

    async def _handle_connect(self, ws: WebSocketProtocol, frame: C2S_Connect) -> None:
        # Reset per-connection rate-limit state so a second C2S_Connect on the
        # same session starts clean.
        self._rate_limits = {}
        self._event_timestamps.clear()

        agent_id = frame.payload.agent_id
        organization_id = frame.payload.organization_id
        workspace_id = frame.payload.workspace_id
        incoming_user = frame.payload.user

        is_anonymous = not (incoming_user and incoming_user.user_id)

        user: User | None
        rate_limits: dict[str, Any] = {}
        agent_owner_user_id: str | None = None
        can_configure_settings = False
        workspace_queues: list[WorkspaceQueueCatalog] = []

        if is_anonymous:
            if self._auth_validator is None:
                await self._reject_connect(
                    ws, frame.id, "ANONYMOUS_NOT_ALLOWED", "Anonymous connections are not accepted on this server", agent_id=agent_id
                )
                return

            result = await self._auth_validator.validate(
                auth_token=frame.payload.auth_token,
                agent_id=agent_id,
                guest_user_id=(incoming_user.user_id if incoming_user else ""),
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
            if not result.valid or result.user is None:
                await self._reject_connect(ws, frame.id, "CONNECTION_REJECTED", result.reason or "rejected", agent_id=agent_id)
                return
            if result.agent_id and result.agent_id != agent_id:
                await self._reject_connect(
                    ws, frame.id, "CONNECTION_REJECTED", "agent session does not match connection", agent_id=agent_id
                )
                return

            user = result.user
            # For guest visitors, the webhook has no display info to return —
            # the visitor's name/email/phone exist only on the pre-chat form,
            # which the frontend carries in the connect frame. Merge those
            # display fields in. Identity (user_id), roles, and org/workspace
            # still come from the webhook; this only fills in visible labels.
            if user.connection_type == "guest" and incoming_user is not None:
                patches: dict[str, Any] = {}
                if not user.user_name and incoming_user.user_name:
                    patches["user_name"] = incoming_user.user_name
                if not user.user_email and incoming_user.user_email:
                    patches["user_email"] = incoming_user.user_email
                if patches:
                    user = user.model_copy(update=patches)
            rate_limits = result.rate_limits
            agent_owner_user_id = result.agent_owner_user_id
            can_configure_settings = result.can_configure_settings
            organization_id = result.organization_id or organization_id
            # Empty string is a valid personal/direct-chat workspace; do not
            # fall back via truthiness ("" or frame_ws would pick frame_ws).
            if result.workspace_id is not None:
                workspace_id = result.workspace_id
            workspace_queues = list(result.workspace_queues or [])
        else:
            # Authenticated path: when an auth validator is configured, the
            # validator auto-detects JWT vs opaque token. Core-issued JWTs are
            # verified by a trusted core (agent_core_base_url or a known Dooers
            # core), never an arbitrary URL; opaque tokens use auth_validation_url.
            # The webhook response is the sole source of truth — no merging
            # with frame data.
            if self._auth_validator is not None and incoming_user is not None and incoming_user.user_id:
                try:
                    result = await self._auth_validator.validate(
                        auth_token=frame.payload.auth_token,
                        agent_id=agent_id,
                        guest_user_id="",
                        organization_id=organization_id,
                        workspace_id=workspace_id,
                        user_id=incoming_user.user_id,
                    )
                except Exception:
                    logger.exception("[agents] dashboard auth validation raised")
                    await self._reject_connect(ws, frame.id, "CONNECTION_REJECTED", "auth validation error", agent_id=agent_id)
                    return

                if not result.valid or result.user is None:
                    await self._reject_connect(ws, frame.id, "CONNECTION_REJECTED", result.reason or "rejected", agent_id=agent_id)
                    return
                if result.agent_id and result.agent_id != agent_id:
                    await self._reject_connect(
                        ws, frame.id, "CONNECTION_REJECTED", "agent session does not match connection", agent_id=agent_id
                    )
                    return

                user = result.user
                organization_id = result.organization_id or organization_id
                # Empty string is a valid personal/direct-chat workspace.
                if result.workspace_id is not None:
                    workspace_id = result.workspace_id
                workspace_queues = list(result.workspace_queues or [])
                agent_owner_user_id = result.agent_owner_user_id
                can_configure_settings = result.can_configure_settings
                rate_limits = result.rate_limits or {}
            else:
                # No validator configured — trust the frame identity (legacy).
                user = incoming_user

        self._agent_id = agent_id
        self._organization_id = organization_id
        self._workspace_id = workspace_id
        self._user = user
        self._rate_limits = rate_limits
        self._agent_owner_user_id = agent_owner_user_id
        self._can_configure_settings = can_configure_settings
        self._workspace_queues = workspace_queues
        self._ws = ws
        await self._registry.register(
            agent_id,
            ws,
            user=self._user or User(user_id=""),
            workspace_id=self._workspace_id,
            ws_id=self._ws_id,
        )
        self._subscriptions[self._ws_id] = set()
        await self._send_ack(
            ws,
            frame.id,
            server={"name": SERVER_NAME, "version": PACKAGE_VERSION},
        )

    async def _list_threads_page(
        self,
        *,
        cursor: str | None,
        limit: int | None,
        queue: str | None,
        title_query: str | None = None,
    ) -> tuple[list[Thread], str | None, int]:
        """One page of the threads this connection may see, plus the total on the first page."""
        user = self._user or User(user_id="")
        scope = resolve_list_scope(user, workspace_id=self._workspace_id)
        # Build complete identity set for thread filtering
        all_identity_ids = [uid for uid in [user.user_id, *(user.identity_ids or [])] if uid]
        page_size = limit or 30
        threads = await self._persistence.list_threads(
            agent_id=self._agent_id,
            organization_id=self._organization_id,
            workspace_id=self._workspace_id,
            user_id=user.user_id,
            cursor=cursor,
            limit=page_size + 1,
            scope=scope,
            user_email=user.user_email,
            identity_ids=all_identity_ids or None,
            queue=queue,
            title_query=title_query,
        )
        has_more = len(threads) > page_size
        if has_more:
            threads = threads[:page_size]

        threads = [attach_thread_access(t, user, connection_workspace_id=self._workspace_id) for t in threads]

        if cursor:
            total_count = 0
        else:
            total_count = await self._persistence.count_threads(
                agent_id=self._agent_id,
                organization_id=self._organization_id,
                workspace_id=self._workspace_id,
                user_id=user.user_id,
                scope=scope,
                user_email=user.user_email,
                identity_ids=all_identity_ids or None,
                queue=queue,
                title_query=title_query,
            )

        last = threads[-1] if has_more else None
        next_cursor = f"{last.last_event_at.isoformat()}|{last.id}" if last else None
        return threads, next_cursor, total_count

    async def _handle_thread_list(self, ws: WebSocketProtocol, frame: C2S_ThreadList) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        threads, cursor, total_count = await self._list_threads_page(
            cursor=frame.payload.cursor,
            limit=frame.payload.limit,
            queue=frame.payload.queue,
        )
        result = S2C_ThreadListResult(
            id=_generate_id(),
            payload=ThreadListResultPayload(
                threads=threads,
                cursor=cursor,
                total_count=total_count,
            ),
        )
        await self._send(ws, result)

    async def _handle_thread_search(self, ws: WebSocketProtocol, frame: C2S_ThreadSearch) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        # NUL can't reach Postgres text; drop it rather than fail the query.
        query = frame.payload.query.replace("\x00", "").strip()
        if not query or len(query) > _THREAD_SEARCH_MAX_QUERY:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={
                    "code": "INVALID_QUERY",
                    "message": f"query must have 1 to {_THREAD_SEARCH_MAX_QUERY} characters",
                },
            )
            return

        # A failing search must not take the socket (and the open chat) down with it.
        try:
            threads, cursor, total_count = await self._list_threads_page(
                cursor=frame.payload.cursor,
                limit=frame.payload.limit,
                queue=frame.payload.queue,
                title_query=query,
            )
        except Exception:
            logger.exception("thread.search failed for agent %s", self._agent_id)
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "SEARCH_FAILED", "message": "thread search failed"},
            )
            return
        result = S2C_ThreadSearchResult(
            id=_generate_id(),
            payload=ThreadSearchResultPayload(
                query=query,
                threads=threads,
                cursor=cursor,
                total_count=total_count,
            ),
        )
        await self._send(ws, result)

    async def _handle_thread_subscribe(
        self,
        ws: WebSocketProtocol,
        frame: C2S_ThreadSubscribe,
    ) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        thread_id = frame.payload.thread_id
        thread = await self._persistence.get_thread(thread_id)

        if not thread:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_FOUND", "message": "Thread not found"},
            )
            return

        if thread.agent_id != self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Thread belongs to different agent"},
            )
            return

        user = self._user or User(user_id="")
        access = resolve_thread_access(user, thread, connection_workspace_id=self._workspace_id)
        if not access.read:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Not allowed to read this thread"},
            )
            return

        # Elevated (non-participant) read may require a same-day grant or access_reason,
        # depending on threadSupervision mode (strict / operational / open).
        if not user_is_thread_participant(user, thread):
            settings_values = await self._persistence.get_settings(self._agent_id)
            mode = thread_supervision_mode_from_settings(settings_values if isinstance(settings_values, dict) else None)
            needs_reason = thread_supervision_requires_reason(mode, workspace_id=thread.workspace_id or "")
            if needs_reason:
                has_grant = self._view_grants.has_valid_grant(user.user_id, thread_id)
                reason = (frame.payload.access_reason or "").strip()
                if not has_grant:
                    if not reason:
                        await self._send_ack(
                            ws,
                            frame.id,
                            ok=False,
                            error={
                                "code": "ACCESS_REASON_REQUIRED",
                                "message": "Provide access_reason to open this thread in supervision mode",
                            },
                        )
                        return
                    self._view_grants.put_grant(user.user_id, thread_id)
                    logger.info(
                        "[agents] elevated thread.view user=%s thread=%s mode=%s reason_len=%d",
                        user.user_id,
                        thread_id,
                        mode,
                        len(reason),
                    )

        after_event_id = frame.payload.after_event_id
        if after_event_id:
            # Gap recovery after reconnect: only events newer than the last one
            # the client already has. Do not rewrite older-page pagination.
            events = await self._persistence.get_events(
                thread_id,
                after_event_id=after_event_id,
                limit=_THREAD_SNAPSHOT_LIMIT,
                order="asc",
            )
            has_more = False
        else:
            # Chat opens at the tail. Oldest-first + limit hid the rest of long
            # coding turns (tool.call/result storms) and broke load-older, which
            # only pages backward.
            events = await self._persistence.get_events(
                thread_id,
                limit=_THREAD_SNAPSHOT_LIMIT + 1,
                order="desc",
            )
            has_more = len(events) > _THREAD_SNAPSHOT_LIMIT
            if has_more:
                events = events[:_THREAD_SNAPSHOT_LIMIT]
            events.reverse()
        events = await self._hydrate_events_for_client(events, thread)

        self._subscribed_threads.add(thread_id)
        self._subscriptions[self._ws_id].add(thread_id)

        thread_out = attach_thread_access(thread, user, connection_workspace_id=self._workspace_id)
        snapshot = S2C_ThreadSnapshot(
            id=_generate_id(),
            payload=ThreadSnapshotPayload(thread=thread_out, events=events, has_more=has_more),
        )
        await self._send(ws, snapshot)

    async def _handle_thread_unsubscribe(
        self,
        ws: WebSocketProtocol,
        frame: C2S_ThreadUnsubscribe,
    ) -> None:
        thread_id = frame.payload.thread_id
        self._subscribed_threads.discard(thread_id)
        if self._ws_id in self._subscriptions:
            self._subscriptions[self._ws_id].discard(thread_id)
        await self._send_ack(ws, frame.id)

    async def _handle_thread_delete(self, ws: WebSocketProtocol, frame: C2S_ThreadDelete) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        thread_id = frame.payload.thread_id
        thread = await self._persistence.get_thread(thread_id)

        if not thread:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_FOUND", "message": "Thread not found"},
            )
            return

        if thread.agent_id != self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Thread belongs to different agent"},
            )
            return

        user = self._user or User(user_id="")
        access = resolve_thread_access(user, thread, connection_workspace_id=self._workspace_id)
        if not access.manage:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Not allowed to delete this thread"},
            )
            return

        if self._agent_config:
            try:
                from dooers.agents.server.storage.chat_artifacts import delete_chat_artifacts_for_thread

                await asyncio.to_thread(
                    partial(
                        delete_chat_artifacts_for_thread,
                        self._agent_config,
                        agent_id=thread.agent_id,
                        thread_id=thread_id,
                    )
                )
            except Exception:
                logger.exception(
                    "chat artifact cleanup failed for thread=%s agent=%s (DB delete still proceeds)",
                    thread_id,
                    thread.agent_id,
                )

        await self._persistence.delete_thread(thread_id)
        logger.info(
            "[agents] thread.delete user=%s thread=%s agent=%s",
            user.user_id,
            thread_id,
            thread.agent_id,
        )

        self._subscribed_threads.discard(thread_id)
        if self._ws_id in self._subscriptions:
            self._subscriptions[self._ws_id].discard(thread_id)

        deleted_frame = S2C_ThreadDeleted(
            id=_generate_id(),
            payload=ThreadDeletedPayload(thread_id=thread_id),
        )
        await self._broadcast_to_agent(deleted_frame)

        await self._send_ack(ws, frame.id)

    async def _handle_thread_participants_add(
        self,
        ws: WebSocketProtocol,
        frame: C2S_ThreadParticipantsAdd,
    ) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        thread_id = frame.payload.thread_id
        thread = await self._persistence.get_thread(thread_id)
        if not thread:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_FOUND", "message": "Thread not found"},
            )
            return

        if thread.agent_id != self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Thread belongs to different agent"},
            )
            return

        # Lazy backfill: ensure serving agent is listed as a participant on old rows.
        if not actor_id_is_participant(self._agent_id, thread):
            await self._persistence.upsert_thread_participant(
                thread_id,
                User(user_id=self._agent_id, user_name=self._assistant_name),
            )
            thread = await self._persistence.get_thread(thread_id) or thread

        user = self._user or User(user_id="")
        access = resolve_thread_access(user, thread, connection_workspace_id=self._workspace_id)
        if not access.manage:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Not allowed to add participants"},
            )
            return

        new_user = frame.payload.user
        if not (new_user.user_id or new_user.user_email):
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "INVALID_PAYLOAD", "message": "Participant needs user_id or user_email"},
            )
            return

        await self._persistence.upsert_thread_participant(thread_id, new_user)
        updated = await self._persistence.get_thread(thread_id)
        if not updated:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_FOUND", "message": "Thread not found after update"},
            )
            return

        logger.info(
            "[agents] thread.participant.add actor=%s thread=%s added=%s",
            user.user_id,
            thread_id,
            new_user.user_id or new_user.user_email,
        )

        thread_out = attach_thread_access(updated, user, connection_workspace_id=self._workspace_id)
        upsert = S2C_ThreadUpsert(
            id=_generate_id(),
            payload=ThreadUpsertPayload(thread=thread_out),
        )
        await self._broadcast_to_agent(upsert)
        await self._send_ack(ws, frame.id)

    async def _handle_thread_update(self, ws: WebSocketProtocol, frame: C2S_ThreadUpdate) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        thread_id = frame.payload.thread_id
        thread = await self._persistence.get_thread(thread_id)
        if not thread:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_FOUND", "message": "Thread not found"},
            )
            return

        if thread.agent_id != self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Thread belongs to different agent"},
            )
            return

        user = self._user or User(user_id="")
        access = resolve_thread_access(user, thread, connection_workspace_id=self._workspace_id)
        if not (access.write or access.manage):
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Not allowed to update this thread"},
            )
            return

        from dooers.agents.server.thread_queue import resolve_thread_queue

        try:
            new_queue = resolve_thread_queue(
                frame.payload.queue,
                workspace_id=thread.workspace_id,
                allowed=_queue_catalog_slugs(self._workspace_queues),
            )
        except ValueError as exc:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "INVALID_PAYLOAD", "message": str(exc)},
            )
            return

        previous_queue = thread.queue
        if new_queue != previous_queue:
            thread.queue = new_queue
            thread.updated_at = datetime.now(UTC)
            await self._persistence.update_thread(thread)
            queue_event = ThreadEvent(
                id=_generate_id(),
                thread_id=thread_id,
                type="thread.update",
                actor="system",
                author=user.user_name or user.user_email or user.user_id,
                user=user,
                data={"field": "queue", "from": previous_queue, "to": new_queue},
                created_at=datetime.now(UTC),
            )
            await self._persistence.create_event(queue_event)
            await self._broadcast_to_agent_dict(
                self._agent_id or "",
                {"type": "event.append", "thread_id": thread_id, "events": [queue_event]},
            )

        thread_out = attach_thread_access(thread, user, connection_workspace_id=self._workspace_id)
        upsert = S2C_ThreadUpsert(
            id=_generate_id(),
            payload=ThreadUpsertPayload(thread=thread_out),
        )
        await self._broadcast_to_agent(upsert)
        await self._send_ack(ws, frame.id)

    async def _handle_event_create(self, ws: WebSocketProtocol, frame: C2S_EventCreate) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        msgs_per_min = int(self._rate_limits.get("messagesPerMinute") or 0)
        if msgs_per_min > 0:
            now = time.monotonic()
            cutoff = now - 60.0
            while self._event_timestamps and self._event_timestamps[0] < cutoff:
                self._event_timestamps.popleft()
            if len(self._event_timestamps) >= msgs_per_min:
                await self._send_ack(
                    ws,
                    frame.id,
                    ok=False,
                    error={"code": "RATE_LIMITED", "message": f"Limit {msgs_per_min}/min exceeded"},
                )
                return
            self._event_timestamps.append(now)

        content_parts = list(frame.payload.event.content)

        user = self._user or User(user_id="")

        # Existing threads require write; check before setup so we do not persist a forbidden message.
        existing_thread_id = (frame.payload.thread_id or "").strip()
        if existing_thread_id:
            existing = await self._persistence.get_thread(existing_thread_id)
            if existing is None:
                await self._send_ack(
                    ws,
                    frame.id,
                    ok=False,
                    error={"code": "NOT_FOUND", "message": "Thread not found"},
                )
                return
            if existing.agent_id != self._agent_id:
                await self._send_ack(
                    ws,
                    frame.id,
                    ok=False,
                    error={"code": "FORBIDDEN", "message": "Thread belongs to different agent"},
                )
                return
            access = resolve_thread_access(user, existing, connection_workspace_id=self._workspace_id)
            if not access.write:
                await self._send_ack(
                    ws,
                    frame.id,
                    ok=False,
                    error={
                        "code": "FORBIDDEN",
                        "message": "Read-only supervision — add yourself as a participant to send",
                    },
                )
                return

        raw_metadata = frame.payload.metadata if isinstance(frame.payload.metadata, dict) else None
        channel, channel_meta = _resolve_channel(raw_metadata)
        logger.debug(
            "[agents] event.create channel resolved thread_id=%s channel=%s has_channel_meta=%s",
            frame.payload.thread_id,
            channel,
            bool(channel_meta),
        )
        context = HandlerContext(
            handler=self._handler,
            agent_id=self._agent_id,
            message="",
            organization_id=self._organization_id,
            workspace_id=self._workspace_id,
            channel=channel,
            channel_meta=channel_meta,
            user=user,
            thread_id=frame.payload.thread_id,
            content=content_parts,
            data=frame.payload.event.data,
            client_event_id=frame.payload.client_event_id,
            event_type=frame.payload.event.type,
            metadata=raw_metadata if not frame.payload.thread_id else None,
            chat_context=frame.payload.chat_context,
            queue=frame.payload.queue if not frame.payload.thread_id else None,
            allowed_queues=_queue_catalog_slugs(self._workspace_queues),
            queues=list(self._workspace_queues),
            presence_token=frame.payload.presence_token,
        )

        try:
            result = await self._pipeline.setup(context)
        except UploadReferenceError as e:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "UPLOAD_NOT_FOUND", "message": str(e)},
            )
            return
        except UnsupportedContentTypeError as e:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "UNSUPPORTED_CONTENT_TYPE", "message": str(e)},
            )
            return
        except QueueValidationError as e:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "INVALID_PAYLOAD", "message": str(e)},
            )
            return
        except ValueError:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_FOUND", "message": "Thread not found"},
            )
            return
        except PermissionError:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Thread belongs to different agent"},
            )
            return

        if result.is_new_thread:
            self._subscribed_threads.add(result.thread.id)
            self._subscriptions[self._ws_id].add(result.thread.id)

        # Upsert participant only when the sender has write (participants / new thread owners).
        if user.user_id or user.user_email:
            await self._persistence.upsert_thread_participant(result.thread.id, user)

        await self._send_ack(ws, frame.id)

        from dooers.agents.server.observability.otel import start_tracker

        tracker = start_tracker(
            thread_id=result.thread.id,
            event_id=result.user_event.id,
            agent_id=context.agent_id,
            thread_title=result.thread.title,
            organization_id=context.organization_id,
            workspace_id=context.workspace_id,
            channel=context.channel,
            user_id=context.user.user_id or None,
            user_name=context.user.user_name or None,
            user_email=context.user.user_email or None,
        )
        # Turns of one thread never overlap. The per-thread queues already order them, except the
        # first message of a new thread (queued as ``new:<frame>``) and a follow-up that already
        # carries the new thread's id — this lock covers that window.
        lock = self._thread_locks.setdefault(result.thread.id, asyncio.Lock())
        try:
            async with lock:
                async for _event in self._pipeline.execute(context, result):
                    pass
        except HandlerError:
            tracker.fail()
            # Pipeline already handled cleanup (error event, run failure, broadcast)
        finally:
            tracker.end()
            if not lock.locked() and self._thread_locks.get(result.thread.id) is lock:
                self._thread_locks.pop(result.thread.id, None)

    async def _handle_event_list(self, ws: WebSocketProtocol, frame: C2S_EventList) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        payload = frame.payload
        thread = await self._persistence.get_thread(payload.thread_id)
        if not thread:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_FOUND", "message": "Thread not found"},
            )
            return
        if thread.agent_id != self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Thread belongs to different agent"},
            )
            return
        user = self._user or User(user_id="")
        if not resolve_thread_access(user, thread, connection_workspace_id=self._workspace_id).read:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Not allowed to read this thread"},
            )
            return

        limit = payload.limit
        events = await self._persistence.get_events(
            payload.thread_id,
            before_event_id=payload.before_event_id,
            limit=limit + 1,
            order="desc",
        )

        has_more = len(events) > limit
        if has_more:
            events = events[:limit]

        # Reverse to chronological order
        events.reverse()

        events = await self._hydrate_events_for_client(events, thread)

        cursor = events[0].id if events and has_more else None
        result = S2C_EventListResult(
            id=_generate_id(),
            payload=EventListResultPayload(
                thread_id=payload.thread_id,
                events=events,
                cursor=cursor,
                has_more=has_more,
            ),
        )
        await self._send(ws, result)

    async def _handle_thread_artifacts_list(
        self,
        ws: WebSocketProtocol,
        frame: C2S_ThreadArtifactsList,
    ) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        thread_id = frame.payload.thread_id
        thread = await self._persistence.get_thread(thread_id)
        if not thread:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_FOUND", "message": "Thread not found"},
            )
            return

        if thread.agent_id != self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Thread belongs to different agent"},
            )
            return

        user = self._user or User(user_id="")
        if not resolve_thread_access(user, thread, connection_workspace_id=self._workspace_id).read:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Not allowed to read this thread"},
            )
            return

        artifacts, cursor, has_more = await list_thread_artifacts(
            self._persistence,
            thread_id,
            thread,
            cursor=frame.payload.cursor,
            limit=frame.payload.limit,
            direction=frame.payload.direction,
            hydrate_events=self._hydrate_events_for_client,
        )
        result = S2C_ThreadArtifactsListResult(
            id=_generate_id(),
            payload=ThreadArtifactsListResultPayload(
                thread_id=thread_id,
                artifacts=artifacts,
                cursor=cursor,
                has_more=has_more,
            ),
        )
        await self._send(ws, result)

    async def _handle_analytics_subscribe(
        self,
        ws: WebSocketProtocol,
        frame: C2S_AnalyticsSubscribe,
    ) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        agent_id = frame.payload.agent_id
        if agent_id != self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Cannot subscribe to other agent's analytics"},
            )
            return

        if agent_id not in self._analytics_subscriptions:
            self._analytics_subscriptions[agent_id] = set()
        self._analytics_subscriptions[agent_id].add(self._ws_id)

        logger.info(
            "[agents] analytics subscribed: ws=%s, agent=%s, total_subscribers=%d",
            self._ws_id,
            agent_id,
            len(self._analytics_subscriptions[agent_id]),
        )

        await self._send_ack(ws, frame.id)

    async def _handle_analytics_unsubscribe(
        self,
        ws: WebSocketProtocol,
        frame: C2S_AnalyticsUnsubscribe,
    ) -> None:
        agent_id = frame.payload.agent_id
        logger.info(
            "[agents] analytics unsubscribed: ws=%s, agent=%s",
            self._ws_id,
            agent_id,
        )
        if agent_id in self._analytics_subscriptions:
            self._analytics_subscriptions[agent_id].discard(self._ws_id)
            if not self._analytics_subscriptions[agent_id]:
                del self._analytics_subscriptions[agent_id]

        await self._send_ack(ws, frame.id)

    async def _handle_feedback(
        self,
        ws: WebSocketProtocol,
        frame: C2S_Feedback,
    ) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        if self._analytics_collector:
            user = self._user or User(user_id="")
            # Derive thread_id only when the feedback directly targets a thread.
            thread_id = frame.payload.target_id if frame.payload.target_type == "thread" else None
            await self._analytics_collector.feedback(
                feedback_type=frame.payload.feedback,
                target_type=frame.payload.target_type,
                target_id=frame.payload.target_id,
                agent_id=self._agent_id,
                user_id=user.user_id,
                reason=frame.payload.reason,
                classification=frame.payload.classification,
                thread_id=thread_id,
                organization_id=self._organization_id,
                workspace_id=self._workspace_id,
            )

        ack = S2C_FeedbackAck(
            id=_generate_id(),
            payload=FeedbackAckPayload(
                target_type=frame.payload.target_type,
                target_id=frame.payload.target_id,
                feedback=frame.payload.feedback,
                ok=True,
            ),
        )
        await self._send(ws, ack)

    async def _handle_settings_subscribe(
        self,
        ws: WebSocketProtocol,
        frame: C2S_SettingsSubscribe,
    ) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        agent_id = frame.payload.agent_id
        if agent_id != self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Cannot subscribe to other agent's settings"},
            )
            return

        if not self._settings_schema:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONFIGURED", "message": "No settings schema configured"},
            )
            return

        audience = frame.payload.audience
        if audience == "creator":
            if not self._user or not _can_access_creator_settings(
                self._user,
                agent_owner_user_id=self._agent_owner_user_id,
            ):
                await self._send_ack(
                    ws,
                    frame.id,
                    ok=False,
                    error={
                        "code": "FORBIDDEN",
                        "message": "Creator-level settings require org admin or agent owner",
                    },
                )
                return
        elif not _can_edit_own_settings(self._user):
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={
                    "code": "FORBIDDEN",
                    "message": "Personal settings require a signed-in dashboard session",
                },
            )
            return

        if agent_id not in self._settings_subscriptions:
            self._settings_subscriptions[agent_id] = set()
        self._settings_subscriptions[agent_id].add(self._ws_id)

        self._settings_ws_context[self._ws_id] = {
            "agent_id": agent_id,
            "audience": audience,
            "ws": ws,
        }

        if self._settings_broadcaster:
            values = await self._persistence.get_settings(agent_id)
            if audience != "creator" and self._user and is_personal_user(self._user.user_id):
                # The person sees their own values for USER fields, the agent's for the rest.
                own = await self._persistence.get_settings(user_settings_key(agent_id, self._user.user_id))
                values = merge_user_values(values, own, self._settings_schema)
            await self._settings_broadcaster.broadcast_snapshot_to_ws(
                agent_id=agent_id,
                ws=ws,
                schema=self._settings_schema,
                values=values,
                audience=audience,
            )

        await self._send_ack(ws, frame.id)

    async def _handle_settings_unsubscribe(
        self,
        ws: WebSocketProtocol,
        frame: C2S_SettingsUnsubscribe,
    ) -> None:
        agent_id = frame.payload.agent_id
        if agent_id in self._settings_subscriptions:
            self._settings_subscriptions[agent_id].discard(self._ws_id)
            if not self._settings_subscriptions[agent_id]:
                del self._settings_subscriptions[agent_id]

        self._settings_ws_context.pop(self._ws_id, None)

        await self._send_ack(ws, frame.id)

    async def _handle_settings_patch(
        self,
        ws: WebSocketProtocol,
        frame: C2S_SettingsPatch,
    ) -> None:
        if not self._agent_id:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONNECTED", "message": "Must connect first"},
            )
            return

        if not self._settings_schema:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONFIGURED", "message": "No settings schema configured"},
            )
            return

        field_id = frame.payload.field_id
        value = frame.payload.value

        field = self._settings_schema.get_field(field_id)
        if not field:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_FOUND", "message": f"Unknown field: {field_id}"},
            )
            return

        if field.readonly:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "READONLY", "message": f"Field '{field_id}' is readonly"},
            )
            return

        if field.visibility == SettingsFieldVisibility.INTERNAL:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "INTERNAL", "message": f"Field '{field_id}' is internal"},
            )
            return

        ctx = self._settings_ws_context.get(self._ws_id)
        effective_audience = ctx.get("audience", "user") if ctx else "user"
        if effective_audience == "creator":
            if not self._user or not _can_access_creator_settings(
                self._user,
                agent_owner_user_id=self._agent_owner_user_id,
            ):
                await self._send_ack(
                    ws,
                    frame.id,
                    ok=False,
                    error={"code": "FORBIDDEN", "message": "Creator settings access was denied"},
                )
                return
        elif not _can_edit_own_settings(self._user):
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={
                    "code": "FORBIDDEN",
                    "message": "Personal settings require a signed-in dashboard session",
                },
            )
            return
        if field.visibility == SettingsFieldVisibility.CREATOR and effective_audience != "creator":
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={
                    "code": "FORBIDDEN",
                    "message": "Subscribe with audience=creator before patching creator settings",
                },
            )
            return
        if field.visibility == SettingsFieldVisibility.USER and effective_audience not in (
            "user",
            "creator",
        ):
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={
                    "code": "FORBIDDEN",
                    "message": "Subscribe with audience=user or audience=creator before patching user settings",
                },
            )
            return

        if field.visibility == SettingsFieldVisibility.USER and effective_audience == "user" and not field.user_editable:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={
                    "code": "FORBIDDEN",
                    "message": "This field is fixed at template level; only the agent owner or organization admin can change it",
                },
            )
            return

        try:
            value = normalize_setting_value(field, value)
        except ValueError as exc:
            await self._send_ack(ws, frame.id, ok=False, error={"code": "INVALID_VALUE", "message": str(exc)})
            return

        if effective_audience != "creator":
            # A USER field saved from the chat settings page is this person's own value: it does
            # not change what anyone else gets. Only this connection hears the patch.
            assert self._user is not None
            await self._persistence.update_setting(user_settings_key(self._agent_id, self._user.user_id), field_id, value)
            if self._settings_broadcaster:
                await self._settings_broadcaster.send_patch_to_ws(ws, agent_id=self._agent_id, field_id=field_id, value=value)
            await self._send_ack(ws, frame.id)
            return

        await self._persistence.update_setting(self._agent_id, field_id, value)

        if self._settings_broadcaster:
            await self._settings_broadcaster.broadcast_patch(
                agent_id=self._agent_id,
                field_id=field_id,
                value=value,
                schema=self._settings_schema,
            )

        await self._send_ack(ws, frame.id)

    async def _handle_settings_public_schema(
        self,
        ws: WebSocketProtocol,
        frame: C2S_SettingsPublicSchema,
    ) -> None:
        if not self._settings_schema:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "NOT_CONFIGURED", "message": "No settings schema configured"},
            )
            return
        schema = self._settings_schema
        # Use only the authenticated connection's installation. Public fields contain
        # defaults and options, never an automatic dump of saved settings.
        if type(schema).for_instance is not SettingsSchema.for_instance:
            if not self._agent_id:
                await self._send_ack(ws, frame.id, ok=False, error={"code": "NOT_CONNECTED", "message": "Must connect first"})
                return
            values = await self._persistence.get_settings(self._agent_id)
            schema = schema.model_copy(deep=True).for_instance(values or {})
        public = schema.to_public_http_dict()
        logger.info(
            "[agents] settings.public_schema id=%s fields=%s",
            frame.id,
            len(public.get("fields") or []),
        )
        result = S2C_SettingsPublicSchemaResult(
            id=frame.id,
            payload=SettingsPublicSchemaResultPayload(schema=public),
        )
        await self._send(ws, result)

    async def _seed_secret_authorized(self, worker_id: str, seed_secret: str) -> bool:
        incoming = seed_secret.encode("utf-8")
        stored = await self._persistence.get_worker_seed_hash_bytes(worker_id)
        bootstrap = (self._agent_seed_secret or "").strip()

        if stored is not None:
            if bcrypt.checkpw(incoming, stored):
                return True
            if bootstrap and seed_secret == bootstrap:
                return True
            return False
        if bootstrap:
            return seed_secret == bootstrap
        return len(seed_secret) > 0

    async def _handle_settings_merge_service_secrets(
        self,
        ws: WebSocketProtocol,
        frame: C2S_SettingsMergeServiceSecrets,
    ) -> None:
        worker_id = frame.payload.worker_id
        patch = frame.payload.patch or {}
        patch_keys = list(patch.keys())
        logger.info(
            "[agents] settings.merge_service_secrets worker_id=%s patch_keys=%s",
            worker_id,
            patch_keys,
        )
        if not patch:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "INVALID", "message": "patch must not be empty"},
            )
            return

        if not await self._seed_secret_authorized(worker_id, frame.payload.seed_secret):
            logger.warning(
                "[agents] settings.merge_service_secrets forbidden (invalid seed_secret) worker_id=%s",
                worker_id,
            )
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Invalid seed_secret"},
            )
            return

        await self._persistence.merge_service_secrets(worker_id, patch)
        await self._send_ack(ws, frame.id)

    async def _handle_settings_seed(
        self,
        ws: WebSocketProtocol,
        frame: C2S_SettingsSeed,
    ) -> None:
        """
        Authorize seed using a bcrypt hash stored per worker_id in the runtime DB (not in core).
        Core sends the creator's API key in `seed_secret`; on first success we persist a hash so
        later seeds must match. Optional `next_seed_secret` rotates the stored hash after apply.
        If AGENT_SEED_SECRET is set, it can still authorize (bootstrap / legacy).

        Also stores the plaintext runtime API key in ``service_secrets`` so OTEL can mint
        ``otel:write`` tokens without a separate ``settings.merge_service_secrets`` push from core.
        """
        worker_id = frame.payload.worker_id
        raw_values = frame.payload.values
        value_keys = list(raw_values.keys()) if isinstance(raw_values, dict) else []
        logger.info(
            "[agents] settings.seed received worker_id=%s value_key_count=%d keys=%s",
            worker_id,
            len(value_keys),
            value_keys,
        )
        if not await self._seed_secret_authorized(worker_id, frame.payload.seed_secret):
            logger.warning(
                "[agents] settings.seed forbidden (invalid seed_secret) worker_id=%s",
                worker_id,
            )
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "FORBIDDEN", "message": "Invalid seed_secret"},
            )
            return

        payload = frame.payload
        raw_values = payload.values if isinstance(payload.values, dict) else {}
        merge = bool(payload.merge)
        next_rot = (payload.next_seed_secret or "").strip()
        key_rotation_only = bool(next_rot) and not merge and len(raw_values) == 0

        if key_rotation_only:
            # Runtime API key rotation: update bcrypt hash only; do not wipe settings.
            pass
        elif merge:
            current = await self._persistence.get_settings(worker_id)
            merged = {**current, **raw_values}
            await self._persistence.set_settings(worker_id, merged)
        else:
            await self._persistence.set_settings(worker_id, raw_values)

        to_store = (payload.next_seed_secret or payload.seed_secret or "").strip()
        if not to_store:
            await self._send_ack(
                ws,
                frame.id,
                ok=False,
                error={"code": "INVALID", "message": "seed_secret must not be empty"},
            )
            return

        new_hash = bcrypt.hashpw(to_store.encode("utf-8"), bcrypt.gensalt())
        await self._persistence.set_worker_seed_hash_bytes(worker_id, new_hash)

        # Core already sent this key as seed_secret — keep plaintext for OTEL token mint
        # (same credential verifyWorkerRuntimeCredential checks). Rotation uses next_seed_secret.
        from dooers.agents.server.observability.service_token import RUNTIME_API_KEY_SECRET_NAME

        await self._persistence.merge_service_secrets(worker_id, {RUNTIME_API_KEY_SECRET_NAME: to_store})

        await self._send_ack(ws, frame.id)
        logger.info("[agents] settings.seed completed (ack ok) worker_id=%s", worker_id)
