"""Panel endpoints for deciding pending read + egress tool combinations.

Authority mirrors the spend-approval path: owner permission, a real credential for
decisions, a 404 for unknown/already-decided ids, and a 503 when the runtime was
assembled without a gate. Listing is metadata-only.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from soapbot.api.admin import router as admin_router
from soapbot.api.auth import require_api_auth
from soapbot.budget.events import APPROVAL_BUS, APPROVED, DENIED, REQUESTED, ApprovalEvent
from soapbot.security.audit import AuditLog
from soapbot.security.tool_approval import ToolApprovalGate


@pytest.fixture(autouse=True)
def _clear_bus():
    APPROVAL_BUS.clear()
    yield
    APPROVAL_BUS.clear()


@pytest.fixture
async def env(tmp_path, monkeypatch):
    gate = ToolApprovalGate(timeout_s=5.0, audit=AuditLog())
    runtime = SimpleNamespace(tool_approvals=gate)
    monkeypatch.setattr("soapbot.app.get_runtime", lambda: runtime)

    app = FastAPI()
    app.include_router(admin_router)
    current = {"subject": "owner-1", "display_name": "Owner", "role": "owner", "mode": "token"}

    async def fake_auth() -> dict:
        return dict(current)

    app.dependency_overrides[require_api_auth] = fake_auth
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(client=client, current=current, gate=gate, runtime=runtime)


async def _pending(env) -> tuple[asyncio.Task, list[dict]]:
    task = asyncio.create_task(
        env.gate.request(
            session_key="qq:group:1",
            tool="publish",
            tool_class="egress",
            prior_class="read",
            requester_id="user-1",
            requester_name="Tester",
        )
    )
    for _ in range(300):
        pending = env.gate.pending()
        if pending:
            return task, pending
        await asyncio.sleep(0.01)
    raise AssertionError("request never became pending")


async def test_owner_can_list_and_approve_a_pending_combination(env) -> None:
    events: list[ApprovalEvent] = []

    async def capture(event: ApprovalEvent) -> None:
        events.append(event)

    APPROVAL_BUS.subscribe(capture)
    task, pending = await _pending(env)
    listed = await env.client.get("/api/tool-approvals")
    assert listed.status_code == 200, listed.text
    assert listed.json()["count"] == 1
    request_id = pending[0]["id"]

    response = await env.client.post(
        f"/api/tool-approvals/{request_id}/approve", json={"note": "ok for this turn"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"
    assert await task is True
    assert [e.kind for e in events] == [REQUESTED, APPROVED]
    assert events[1].actor_id == "owner-1"
    assert events[1].note == "ok for this turn"
    assert env.gate.pending() == []


async def test_owner_can_deny(env) -> None:
    events: list[ApprovalEvent] = []

    async def capture(event: ApprovalEvent) -> None:
        events.append(event)

    APPROVAL_BUS.subscribe(capture)
    task, pending = await _pending(env)
    response = await env.client.post(
        f"/api/tool-approvals/{pending[0]['id']}/deny", json={"note": "no"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "denied"
    assert await task is False
    assert [e.kind for e in events] == [REQUESTED, DENIED]


async def test_member_cannot_list_or_decide(env) -> None:
    env.current["role"] = "member"
    listed = await env.client.get("/api/tool-approvals")
    assert listed.status_code == 403
    approved = await env.client.post("/api/tool-approvals/1/approve", json={})
    assert approved.status_code == 403


async def test_loopback_without_a_credential_cannot_decide(env) -> None:
    env.current["mode"] = "loopback"
    task, pending = await _pending(env)
    try:
        response = await env.client.post(
            f"/api/tool-approvals/{pending[0]['id']}/approve", json={}
        )
        assert response.status_code == 401
    finally:
        await env.gate.decide(pending[0]["id"], approve=False, actor_id="test")
        await task


async def test_unknown_or_already_decided_id_is_404(env) -> None:
    missing = await env.client.post("/api/tool-approvals/999/approve", json={})
    assert missing.status_code == 404
    task, pending = await _pending(env)
    first = await env.client.post(
        f"/api/tool-approvals/{pending[0]['id']}/approve", json={}
    )
    assert first.status_code == 200
    second = await env.client.post(
        f"/api/tool-approvals/{pending[0]['id']}/approve", json={}
    )
    assert second.status_code == 404
    await task


async def test_runtime_without_broker_is_503(env) -> None:
    env.runtime.tool_approvals = None
    listed = await env.client.get("/api/tool-approvals")
    assert listed.status_code == 503
    decided = await env.client.post("/api/tool-approvals/1/deny", json={})
    assert decided.status_code == 503
