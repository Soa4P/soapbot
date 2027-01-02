"""Second follow-up batch: SSE stream caps/cadence, tool schema shape, encrypted shim.

Small but concrete boundaries left after the previous rounds: unbounded SSE streams
(each polls the archive three times per tick), non-object/NaN tool schemas, the
deployment backup shim ignoring the configured passphrase, and a reverse-liveness
close that kept the slot until after the close handshake.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

import soapbot.adapters.onebot11 as onebot11
from soapbot.adapters.onebot11 import OneBot11Adapter
from soapbot.api.chat import _StreamSlots, event_stream
from soapbot.plugins.context import _validated_tool_parameters

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


# ----------------------------------------------------------------- SSE limits
def test_stream_slots_bound_per_account_and_total() -> None:
    slots = _StreamSlots(max_total=3, max_per_account=2)
    assert slots.acquire("a") and slots.acquire("a")
    assert not slots.acquire("a"), "per-account cap reached"
    assert slots.acquire("b")
    assert not slots.acquire("c"), "total cap reached"
    slots.release("a")
    slots.release("a")
    assert slots.acquire("c")
    assert slots._by_account == {"b": 1, "c": 1}


async def test_event_stream_revalidates_on_a_cadence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("soapbot.api.chat.STREAM_INTERVAL_SECONDS", 0)
    calls = 0

    async def revalidate() -> bool:
        nonlocal calls
        calls += 1
        return calls < 3

    class _Mem:
        async def messages_since(self, session_key: str, after_id: int = 0, limit: int = 100):
            return []

    class _Req:
        async def is_disconnected(self) -> bool:
            return False

    frames: list[str] = []
    async for chunk in event_stream(
        _Mem(), _Req(), "s", 0, revalidate=revalidate, revalidate_every=3
    ):
        frames.append(chunk)
    # Revalidation runs on ticks 0, 3 and 6 (where it fails); ticks 1,2,4,5 yield.
    assert calls == 3
    assert len(frames) == 6


# -------------------------------------------------------------- tool parameters
def test_tool_parameters_must_be_a_finite_json_object() -> None:
    assert _validated_tool_parameters(None) == {"type": "object", "properties": {}}
    assert _validated_tool_parameters({"type": "object"}) == {"type": "object"}
    with pytest.raises(ValueError, match="JSON object"):
        _validated_tool_parameters(["not", "an", "object"])
    with pytest.raises(ValueError, match="JSON-serialisable"):
        _validated_tool_parameters({"x": float("nan")})
    with pytest.raises(ValueError, match="JSON-serialisable"):
        _validated_tool_parameters({"x": float("inf")})


# ------------------------------------------------------------ encrypted shim
def _load_backup_shim():
    spec = importlib.util.spec_from_file_location("backup_shim2", SCRIPTS / "backup.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


def test_the_backup_shim_uses_the_configured_passphrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from soapbot.backup import is_encrypted
    from soapbot.config import settings

    monkeypatch.setattr(settings, "backup_passphrase", SecretStr("correct-horse-battery"))
    module = _load_backup_shim()
    data = tmp_path / "data"
    config = tmp_path / "config"
    data.mkdir()
    config.mkdir()
    (data / "note.txt").write_text("hello", encoding="utf-8")
    (config / "adapters.yaml").write_text("adapters: []\n", encoding="utf-8")
    out = tmp_path / "backup.zip"
    code = module.main(["--data-dir", str(data), "--config-dir", str(config), "--out", str(out)])
    assert code == 0
    assert out.is_file() and is_encrypted(out), "configured encryption was not applied"


# ------------------------------------------------------- reverse slot release
async def test_reverse_probe_releases_the_slot_before_closing_the_socket(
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

    class _WS:
        def __init__(self) -> None:
            self.request = SimpleNamespace(
                headers={"Authorization": "Bearer t0ken"}, path="/onebot/v11/ws"
            )
            self.remote_address = ("127.0.0.1", 1)
            self.slot_was_clear_in_close = False
            self._stop = asyncio.Event()

        def __aiter__(self) -> Any:
            return self

        async def __anext__(self) -> Any:
            await self._stop.wait()
            raise StopAsyncIteration

        async def close(self, *_a: Any, **_k: Any) -> None:
            self.slot_was_clear_in_close = adapter._ws is None
            self._stop.set()

    ws = _WS()
    try:
        await asyncio.wait_for(captured["handler"](ws), timeout=3.0)
        assert ws.slot_was_clear_in_close, "slot was still occupied during the close handshake"
        assert adapter._ws is None
    finally:
        await adapter.stop()
