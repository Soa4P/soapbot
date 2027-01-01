"""The panel's read endpoint for the daily model token cap.

Two things a spend figure read by a browser can get wrong: letting anyone with a
session read the deployment's bill, and reporting a fresh zero because the writer
and the reader disagree about where the ledger lives. Both are pinned here.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from soapbot.api.admin import router as admin_router
from soapbot.api.auth import require_api_auth
from soapbot.config import settings


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "model_daily_token_budget", 1000)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    ledger = tmp_path / "llm-usage.json"
    ledger.write_text(
        json.dumps({"schema": 1, "date": time.strftime("%Y-%m-%d"), "tokens": 250}),
        encoding="utf-8",
    )

    app = FastAPI()
    app.include_router(admin_router)
    current = {"subject": "owner-1", "role": "owner", "mode": "token"}

    async def fake_auth() -> dict:
        return dict(current)

    app.dependency_overrides[require_api_auth] = fake_auth
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(client=client, current=current, ledger=ledger)


async def test_the_owner_reads_todays_usage(env) -> None:
    response = await env.client.get("/api/llm/usage")

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "enabled": True,
        "limit": 1000,
        "used": 250,
        "remaining": 750,
        "date": time.strftime("%Y-%m-%d"),
        "persisted": True,
    }


async def test_a_member_cannot_read_the_deployments_spend(env) -> None:
    env.current["role"] = "member"

    response = await env.client.get("/api/llm/usage")

    assert response.status_code == 403


async def test_an_unconfigured_install_reports_disabled(env, monkeypatch) -> None:
    monkeypatch.setattr(settings, "model_daily_token_budget", 0)

    response = await env.client.get("/api/llm/usage")

    assert response.status_code == 200
    assert response.json()["enabled"] is False
    assert response.json()["limit"] == 0
