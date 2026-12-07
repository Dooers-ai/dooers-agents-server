"""dooers.tools.sandbox: the create request carries the thread and the person the turn runs for."""

from __future__ import annotations

import json

import httpx
import pytest

from dooers.tools import sandbox
from dooers.tools.rag.runtime import bind_execution_context


@pytest.fixture
def captured(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"path": request.url.path, "body": json.loads(request.content or b"{}"), "auth": request.headers.get("authorization")})
        return httpx.Response(201, json={"id": "sbx_1"})

    real = httpx.AsyncClient
    monkeypatch.setattr(sandbox.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def bearer(context):
        return "core-token"

    monkeypatch.setattr(sandbox, "_bearer", bearer)
    monkeypatch.setenv("DOOERS_SANDBOX_SERVICE_URL", "https://sandbox.test")
    monkeypatch.setattr(sandbox, "_sessions", {})
    return seen


async def test_open_sends_thread_and_authenticated_user(captured):
    bind_execution_context(
        agent_id="agent-1", organization_id="org-1", workspace_id="ws-1", user_id="ana", channel="dooers-platform", thread_id="t1"
    )
    box = await sandbox.open(profile="documents")
    assert box.id == "sbx_1"
    body = captured[0]["body"]
    assert captured[0]["path"] == "/v1/sandboxes" and captured[0]["auth"] == "Bearer core-token"
    assert body["thread_id"] == "t1" and body["user_id"] == "ana" and body["profile"] == "documents"


async def test_guests_and_channels_are_not_recorded_as_users(captured):
    bind_execution_context(agent_id="agent-1", organization_id="org-1", user_id="guest:abc", channel="dooers-platform", thread_id="t2")
    await sandbox.open(profile="documents")
    assert captured[0]["body"]["user_id"] is None


@pytest.fixture
def service(monkeypatch):
    """A sandbox service whose first sandbox expires; creates hand out sbx_1, sbx_2, …"""
    state = {"created": 0, "gone": set(), "calls": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        state["calls"].append((request.method, path))
        if request.method == "POST" and path == "/v1/sandboxes":
            state["created"] += 1
            return httpx.Response(201, json={"id": f"sbx_{state['created']}"})
        sandbox_id = path.split("/")[3]
        if sandbox_id in state["gone"]:
            if request.method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(410, json={"detail": "sandbox expired"})
        if path.endswith("/files"):
            return httpx.Response(404, json={"detail": "file not found"})
        return httpx.Response(200, json={"exit_code": 0, "stdout": "ok", "stderr": ""})

    real = httpx.AsyncClient
    monkeypatch.setattr(sandbox.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def bearer(context):
        return "core-token"

    monkeypatch.setattr(sandbox, "_bearer", bearer)
    monkeypatch.setenv("DOOERS_SANDBOX_SERVICE_URL", "https://sandbox.test")
    monkeypatch.setattr(sandbox, "_sessions", {})
    return state


CTX = sandbox.SandboxContext("agent-1", "org-1", "", "app-x-ana", user_id="ana")


async def test_expired_sandbox_raises_gone_and_next_open_creates_a_new_one(service):
    box = await sandbox.open(profile="documents", context=CTX)
    assert (await box.exec(["true"])).ok
    service["gone"].add("sbx_1")
    for call in (lambda: box.exec(["true"]), lambda: box.write_file("a.txt", b"x")):
        with pytest.raises(sandbox.SandboxGone):
            await call()
    again = await sandbox.open(profile="documents", context=CTX)
    assert again.id == "sbx_2"
    assert (await again.exec(["true"])).ok


async def test_cached_box_is_reused_while_alive(service):
    first = await sandbox.open(profile="documents", context=CTX)
    second = await sandbox.open(profile="documents", context=CTX)
    assert first.id == second.id == "sbx_1"
    assert service["created"] == 1


async def test_missing_file_is_not_a_gone_sandbox(service):
    box = await sandbox.open(profile="documents", context=CTX)
    with pytest.raises(sandbox.SandboxFileMissing):
        await box.read_file("nope.txt")
    assert (await sandbox.open(profile="documents", context=CTX)).id == "sbx_1"


async def test_closing_a_gone_sandbox_is_fine(service):
    box = await sandbox.open(profile="documents", context=CTX)
    service["gone"].add("sbx_1")
    await box.close()
    assert (await sandbox.open(profile="documents", context=CTX)).id == "sbx_2"
