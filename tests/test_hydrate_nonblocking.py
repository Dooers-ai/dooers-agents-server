"""Opening a thread must not block the event loop nor re-sign every attachment."""

import asyncio
import threading
import time
from datetime import UTC, datetime

import pytest

from dooers.agents.server.config import AgentConfig
from dooers.agents.server.protocol.models import (
    Thread,
    ThreadEvent,
    User,
    WireS2C_DocumentPart,
    WireS2C_TextPart,
)
from dooers.agents.server.storage import chat_artifacts
from dooers.agents.server.storage.hydrate import hydrate_thread_events

ORG_PREFIX = "agents/org-1/"


@pytest.fixture(autouse=True)
def _clear_caches():
    chat_artifacts.clear_chat_artifact_caches()
    yield
    chat_artifacts.clear_chat_artifact_caches()


def _cfg() -> AgentConfig:
    return AgentConfig(
        database_type="postgres",
        chat_storage_service="dooers",
        dooers_storage_prefix=ORG_PREFIX,
        gcp_storage_bucket="b",
    )


def _thread() -> Thread:
    now = datetime.now(UTC)
    return Thread(id="t1", agent_id="a1", owner=User(user_id="u1"), created_at=now, updated_at=now, last_event_at=now)


def _events(n: int) -> list[ThreadEvent]:
    out = []
    for i in range(n):
        out.append(
            ThreadEvent(
                id=f"ev{i}",
                thread_id="t1",
                type="message",
                actor="user",
                content=[
                    WireS2C_TextPart(text=f"msg {i}"),
                    WireS2C_DocumentPart(filename=f"f{i}.pdf", mime_type="application/pdf", ref_id=f"r{i}"),
                ],
                created_at=datetime.now(UTC),
            )
        )
    return out


@pytest.mark.asyncio
async def test_hydrate_runs_off_loop_in_parallel_and_keeps_order(monkeypatch):
    loop_thread = threading.get_ident()
    sign_threads: set[int] = set()

    def fake_exists(_cfg, key):
        return "/t1/" in key

    def slow_sign(_cfg, key):
        sign_threads.add(threading.get_ident())
        time.sleep(0.2)
        return f"https://signed/{key.rsplit('/', 2)[-2]}"

    monkeypatch.setattr("dooers.agents.server.storage.hydrate.chat_artifact_object_exists", fake_exists)
    monkeypatch.setattr("dooers.agents.server.storage.hydrate.sign_chat_artifact_read_url", slow_sign)

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    t = asyncio.create_task(ticker())
    started = time.monotonic()
    out = await hydrate_thread_events(_cfg(), _events(16), _thread())
    elapsed = time.monotonic() - started
    t.cancel()

    # 16 × 0.2 s serially would be 3.2 s; in parallel it is about one sign.
    assert elapsed < 1.5
    assert ticks >= 10, "event loop was blocked while signing"
    assert loop_thread not in sign_threads
    assert [ev.content[1].url for ev in out] == [f"https://signed/r{i}" for i in range(16)]
    assert all(ev.content[0].text == f"msg {i}" for i, ev in enumerate(out))


@pytest.mark.asyncio
async def test_hydrate_failure_keeps_part(monkeypatch):
    def boom(_cfg, key):
        raise RuntimeError("storage down")

    monkeypatch.setattr("dooers.agents.server.storage.hydrate.chat_artifact_object_exists", boom)
    out = await hydrate_thread_events(_cfg(), _events(2), _thread())
    assert [ev.content[1].url for ev in out] == [None, None]


def test_signed_url_and_exists_are_cached(monkeypatch):
    calls = {"sign": 0, "exists": 0}

    def fake_sign(bucket, key, *, expiration_minutes):
        calls["sign"] += 1
        return f"https://signed/{key}?n={calls['sign']}"

    def fake_exists(bucket, key):
        calls["exists"] += 1
        return True

    monkeypatch.setattr(chat_artifacts.gcs, "generate_signed_get_url_via_iam", fake_sign)
    monkeypatch.setattr(chat_artifacts, "_gcs_blob_exists", fake_exists)
    cfg = _cfg()
    key = f"{ORG_PREFIX}chat-artifacts/v1/a1/t1/r1/doc.pdf"

    first = chat_artifacts.sign_chat_artifact_read_url(cfg, key)
    assert chat_artifacts.sign_chat_artifact_read_url(cfg, key) == first
    assert calls["sign"] == 1
    assert chat_artifacts.chat_artifact_object_exists(cfg, key)
    assert chat_artifacts.chat_artifact_object_exists(cfg, key)
    assert calls["exists"] == 1


def test_missing_object_is_rechecked_soon(monkeypatch):
    state = {"exists": False, "calls": 0}

    def fake_exists(bucket, key):
        state["calls"] += 1
        return state["exists"]

    monkeypatch.setattr(chat_artifacts, "_gcs_blob_exists", fake_exists)
    monkeypatch.setattr(chat_artifacts, "_EXISTS_MISS_SECONDS", 0)
    cfg = _cfg()
    key = f"{ORG_PREFIX}chat-artifacts/v1/a1/t1/r1/doc.pdf"
    assert not chat_artifacts.chat_artifact_object_exists(cfg, key)
    state["exists"] = True
    assert chat_artifacts.chat_artifact_object_exists(cfg, key)
    assert state["calls"] == 2


def test_thread_delete_drops_cached_entries(monkeypatch):
    monkeypatch.setattr(chat_artifacts.gcs, "generate_signed_get_url_via_iam", lambda b, k, **kw: f"https://s/{k}")
    monkeypatch.setattr(chat_artifacts.gcs, "delete_blobs_with_prefix", lambda b, p: 1)
    cfg = _cfg()
    key = f"{ORG_PREFIX}chat-artifacts/v1/a1/t1/r1/doc.pdf"
    chat_artifacts.sign_chat_artifact_read_url(cfg, key)
    assert len(chat_artifacts._SIGNED_URLS._data) == 1
    chat_artifacts.delete_chat_artifacts_for_thread(cfg, agent_id="a1", thread_id="t1")
    assert len(chat_artifacts._SIGNED_URLS._data) == 0


def test_storage_client_is_built_once(monkeypatch):
    import sys
    import types

    from dooers.agents.server.storage import gcs

    built: list[object] = []

    class _Client:
        def __init__(self, **kwargs):
            built.append(self)

    storage = types.ModuleType("google.cloud.storage")
    storage.Client = _Client
    cloud = types.ModuleType("google.cloud")
    cloud.storage = storage
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.storage", storage)
    gcs.reset_clients()
    try:
        assert gcs._get_default_client() is gcs._get_default_client()
        assert len(built) == 1
    finally:
        gcs.reset_clients()
