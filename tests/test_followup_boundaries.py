"""Follow-up boundary fixes from the earlier read-only architecture reviews.

Covers the residual items: reverse-listen liveness probing, async-accepted OneBot
responses through the bridge, concurrent worker shutdown, crash-backoff decay, signed
index version coverage, bounded proxied tool schemas, and the backup shim verifying
what it wrote.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import soapbot.adapters.onebot11 as onebot11
from soapbot.adapters.onebot11 import OneBot11Adapter
from soapbot.plugins.context import PluginContext
from soapbot.plugins.index_client import IndexClient
from soapbot.plugins.index_signature import SignatureVerdict
from soapbot.plugins.sandbox import Capability, CapabilityGrant, CapabilityGuard
from soapbot.plugins.supervisor import (
    BACKOFF_BASE,
    RESTART_WINDOW_SECONDS,
    PluginSupervisor,
)
from soapbot.protocol.onebot_backend import OneBot11Backend

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


# --------------------------------------------------------- reverse liveness probe
class _ReverseWS:
    def __init__(self) -> None:
        self.request = SimpleNamespace(
            headers={"Authorization": "Bearer t0ken"}, path="/onebot/v11/ws"
        )
        self.remote_address = ("127.0.0.1", 12345)
        self.closed = False
        self._stop = asyncio.Event()

    def __aiter__(self) -> Any:
        return self

    async def __anext__(self) -> Any:
        await self._stop.wait()
        raise StopAsyncIteration

    async def close(self, *_a: Any, **_k: Any) -> None:
        self.closed = True
        self._stop.set()


async def test_the_reverse_listener_probes_liveness_and_closes_a_silent_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_serve(handler: Any, *_args: Any, **_kwargs: Any) -> Any:
        captured["handler"] = handler

        class _Server:
            def close(self) -> None:
                return None

            async def wait_closed(self) -> None:
                return None

        return _Server()

    async def noop() -> None:
        return None

    monkeypatch.setattr(onebot11, "ws_serve", fake_serve)
    monkeypatch.setattr(onebot11, "_LIVENESS_WINDOW_S", 0.02)
    adapter = OneBot11Adapter(account_id="1", mode="reverse", access_token="t0ken", port=6700)
    adapter._refresh_self_info = noop  # type: ignore[method-assign]

    async def dead_probe() -> bool:
        adapter.health.online = False
        return False

    adapter._probe_alive = dead_probe  # type: ignore[method-assign]
    await adapter.start()
    try:
        ws = _ReverseWS()
        task = asyncio.create_task(captured["handler"](ws))
        for _ in range(100):
            if ws.closed:
                break
            await asyncio.sleep(0.01)
        assert ws.closed, "a reverse socket that failed the liveness probe stayed open"
        await asyncio.wait_for(task, timeout=2.0)
        assert adapter._ws is None
        assert adapter.health.online is False
    finally:
        await adapter.stop()


# -------------------------------------------------------------- bridge retcode 1
async def test_the_bridge_treats_an_async_accepted_send_as_success() -> None:
    backend = OneBot11Backend("ws://127.0.0.1:3001", token="t0ken", action_timeout=2)
    replies: list[str] = []

    class _WS:
        async def send(self, raw: str) -> None:
            payload = json.loads(raw)
            echo = payload["echo"]
            replies.append(payload["action"])
            backend._resolve(
                echo,
                {"status": "ok", "retcode": 1, "data": {"user_id": 10000, "nickname": "n"}},
            )

    backend._ws = _WS()
    info = await backend.get_login_info()
    assert info == {"user_id": "10000", "nickname": "n"}
    assert replies == ["get_login_info"]
    backend._ws = None


# ---------------------------------------------------------- supervisor lifecycle
async def test_stop_all_stops_workers_concurrently() -> None:
    class _Worker:
        alive = True

        async def stop(self, *, timeout: float = 5.0) -> None:
            await asyncio.sleep(0.3)

    supervisor = PluginSupervisor()
    supervisor._workers = {"a": _Worker(), "b": _Worker(), "c": _Worker()}  # type: ignore[assignment]
    started = time.monotonic()
    await supervisor.stop_all(timeout=1.0)
    elapsed = time.monotonic() - started
    assert elapsed < 0.6, f"stop_all took {elapsed:.2f}s — workers were stopped serially"
    assert supervisor._workers == {}


async def test_backoff_decays_after_a_worker_has_stayed_up() -> None:
    class _Worker:
        alive = True
        last_error = ""
        started_at = time.time() - RESTART_WINDOW_SECONDS - 5

    supervisor = PluginSupervisor()
    worker = _Worker()
    supervisor._workers["p"] = worker  # type: ignore[assignment]
    supervisor._backoff["p"] = 8.0
    assert await supervisor.ensure_running("p") is worker
    assert supervisor._backoff["p"] == BACKOFF_BASE


# ------------------------------------------------------------ index versions
async def test_versions_are_ignored_when_the_signature_does_not_cover_them() -> None:
    plugins = json.dumps(
        {"plugins": [{"name": "weather", "versions": ["1.0.0"], "summary": "x"}]}
    ).encode()
    versions = json.dumps(
        {
            "versions": {
                "weather": [
                    {
                        "version": "1.0.0",
                        "digest": "a" * 64,
                        "download": "https://example.invalid/weather-1.0.0.zip",
                    }
                ]
            }
        }
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("plugin_versions.json"):
            return httpx.Response(200, content=versions)
        if request.url.path.endswith("plugins.json"):
            return httpx.Response(200, content=plugins)
        return httpx.Response(404)

    client = IndexClient(
        "https://example.invalid/plugins.json",
        timeout=1.0,
        ttl=900.0,
        transport=httpx.MockTransport(handler),
    )

    async def signed_plugins_only(_documents: dict[str, bytes]) -> SignatureVerdict:
        return SignatureVerdict(ok=True, key_id="k", covered=("plugins.json",))

    client._verify_signature = signed_plugins_only  # type: ignore[method-assign]
    snapshot = await client.snapshot()
    assert snapshot.signed is True
    assert snapshot.versions == {}
    assert any("版本清单" in warning for warning in snapshot.warnings)


# ----------------------------------------------------------- proxied tool schema
def test_proxied_tool_parameters_over_the_cap_are_refused() -> None:
    ctx = PluginContext(
        plugin="p",
        guard=CapabilityGuard(
            CapabilityGrant(
                plugin="p",
                declared=frozenset({Capability.TOOL}),
                approved=frozenset({Capability.TOOL}),
            ),
            audit=None,
        ),
    )
    big = {"type": "object", "properties": {"x": {"type": "string", "description": "y" * 9000}}}
    # Skipped with a warning, not raised: the same ready frame carries the worker's
    # other tools, and one over-cap schema must not abort their registration.
    ctx.register_proxied_tool(
        "big",
        worker=None,
        plugin="p",
        spec={"description": "d", "parameters": big},  # type: ignore[arg-type]
    )
    assert "big" not in ctx._tools
    ctx.register_proxied_tool(
        "small",
        worker=None,
        plugin="p",
        spec={"description": "d"},  # type: ignore[arg-type]
    )
    assert "small" in ctx._tools
    # Same cap on the in-process path: the schema reaches the model either way.
    with pytest.raises(ValueError, match="8 KiB"):
        ctx.tool("inline_big", description="d", parameters=big)


# ---------------------------------------------------------------- backup shim
def test_the_deployment_backup_shim_verifies_what_it_wrote(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("backup_shim", SCRIPTS / "backup.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    data = tmp_path / "data"
    config = tmp_path / "config"
    data.mkdir()
    config.mkdir()
    (data / "note.txt").write_text("hello", encoding="utf-8")
    (config / "adapters.yaml").write_text("adapters: []\n", encoding="utf-8")
    out = tmp_path / "backup.zip"
    code = module.main(["--data-dir", str(data), "--config-dir", str(config), "--out", str(out)])
    assert code == 0, "the shim must verify its own archive and succeed on a good one"
    assert out.is_file() and out.with_suffix(".zip.sha256").is_file()
