"""Inject time-limited HTTPS URLs for persisted chat artifact parts (``ref_id``)."""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

from dooers.agents.server.config import AgentConfig
from dooers.agents.server.protocol.models import Thread, ThreadEvent
from dooers.agents.server.storage.chat_artifact_keys import build_chat_artifact_object_key
from dooers.agents.server.storage.chat_artifacts import (
    _managed_prefix,
    chat_artifact_object_exists,
    chat_storage_service_ready,
    sign_chat_artifact_read_url,
)

logger = logging.getLogger(__name__)

# Signing touches the network (``exists`` + IAM ``signBlob``) and the storage SDKs
# are blocking. Running them on the event loop froze every WebSocket of the
# replica while one thread with many attachments was being opened, so they run
# here, in parallel, and the loop stays free.
_HYDRATE_WORKERS = 16
_executor: ThreadPoolExecutor | None = None


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=_HYDRATE_WORKERS, thread_name_prefix="chat-artifact-sign")
    return _executor


def _needs_hydration(part: object) -> bool:
    return getattr(part, "type", None) in ("image", "audio", "document", "video") and bool(getattr(part, "ref_id", None))


def _default_filename_for_part(part_type: str, filename: str | None) -> str:
    if filename and str(filename).strip():
        return str(filename)
    if part_type == "image":
        return "image"
    if part_type == "audio":
        return "audio"
    return "file"


def _hydrate_media_part(
    cfg: AgentConfig,
    part: object,
    *,
    agent_id: str,
    thread_id: str,
) -> object:
    pt = getattr(part, "type", None)
    if pt not in ("image", "audio", "document", "video"):
        return part
    ref_id = getattr(part, "ref_id", None)
    if not ref_id:
        return part
    fn = _default_filename_for_part(str(pt), getattr(part, "filename", None))
    try:
        prefix = _managed_prefix(cfg)
        key = build_chat_artifact_object_key(
            agent_id=agent_id,
            thread_id=thread_id,
            ref_id=str(ref_id),
            filename=fn,
            prefix=prefix,
        )
        key_nt = build_chat_artifact_object_key(
            agent_id=agent_id,
            thread_id=None,
            ref_id=str(ref_id),
            filename=fn,
            prefix=prefix,
        )
        # Prefer signing only when ``blob.exists()`` succeeds so we do not mint GET
        # URLs for missing thread keys. Some bucket/IAM setups deny ``exists()`` to
        # workloads that can still sign V4 read URLs — fall back to signing ``no-thread/``
        # without an exists check so the UI gets a URL for orphan uploads.
        url: str | None = None
        if chat_artifact_object_exists(cfg, key):
            url = sign_chat_artifact_read_url(cfg, key)
        elif key_nt != key and chat_artifact_object_exists(cfg, key_nt):
            url = sign_chat_artifact_read_url(cfg, key_nt)
        elif key_nt != key:
            url = sign_chat_artifact_read_url(cfg, key_nt)
        if not url:
            url = sign_chat_artifact_read_url(cfg, key)
    except Exception:
        logger.exception("Chat artifact sign failed for thread=%s ref_id=%s", thread_id, ref_id)
        return part
    if not url:
        return part
    return part.model_copy(update={"url": url})


async def hydrate_thread_events(
    cfg: AgentConfig,
    events: list[ThreadEvent],
    thread: Thread,
) -> list[ThreadEvent]:
    """Used by the WebSocket router and live ``event.append`` broadcasts."""
    if not chat_storage_service_ready(cfg):
        return events
    aid = thread.agent_id
    tid = thread.id
    jobs: list[tuple[int, int, object]] = [
        (i, j, part) for i, ev in enumerate(events) for j, part in enumerate(ev.content or []) if _needs_hydration(part)
    ]
    if not jobs:
        return events
    loop = asyncio.get_running_loop()
    executor = _get_executor()
    results = await asyncio.gather(*(loop.run_in_executor(executor, _hydrate_parts_safe, cfg, part, aid, tid) for _, _, part in jobs))
    replaced: dict[tuple[int, int], object] = {(i, j): new for (i, j, _), new in zip(jobs, results, strict=True)}
    out: list[ThreadEvent] = []
    for i, ev in enumerate(events):
        if not ev.content or not any((i, j) in replaced for j in range(len(ev.content))):
            out.append(ev)
            continue
        new_parts = [replaced.get((i, j), p) for j, p in enumerate(ev.content)]
        out.append(ev.model_copy(update={"content": new_parts}))
    return out


def _hydrate_parts_safe(cfg: AgentConfig, part: object, agent_id: str, thread_id: str) -> object:
    try:
        return _hydrate_media_part(cfg, part, agent_id=agent_id, thread_id=thread_id)
    except Exception:
        logger.exception("Chat artifact hydrate failed for thread=%s", thread_id)
        return part
