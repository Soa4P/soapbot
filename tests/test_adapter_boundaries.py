"""Connection-boundary behaviour of the adapters, the runtime and the protocol end.

Each test here pins a failure that was measured against a real peer or a fake socket
and that the per-adapter suites walked past: they restart the end before any message
was seen, or feed only well-formed frames, or time out the worker without the dispatch
layer's own deadline around it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosedOK

import soapbot.adapters.onebot11 as onebot11
import soapbot.adapters.protocol_v1 as protocol_v1
import soapbot.protocol.end_service as end_service
from soapbot.adapters.onebot11 import OneBot11Adapter, _log_url
from soapbot.adapters.protocol_v1 import ProtocolV1Adapter
from soapbot.core.adapter import Capability
from soapbot.core.message import (
    EventType,
    IncomingMessage,
    MessageScene,
    MessageSegment,
    OutgoingMessage,
    SegmentType,
    Sender,
)
from soapbot.core.runtime import BotRuntime
from soapbot.protocol import contract
from soapbot.protocol.end_service import (
    RECEIVED_ACTION_STRING,
    RECEIVED_ACTION_WINDOW,
    ProtocolEndService,
)
from soapbot.protocol.onebot_backend import OneBot11Backend
from soapbot.protocol.reference_end import ReferenceBackend, ReferenceProtocolEnd
from soapbot.security.audit import get_audit_log

TOKEN = "boundary-token"
BOT_TOKEN = "boundary-bot-token"
ONEBOT_TOKEN = "boundary-onebot-token"
# A stand-in for a credential in a URL; never a real token.
URL_SECRET = "DUMMY-URL-SECRET-000"


async def _wait(predicate, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition was not met in time")


# ------------------------------------------------------- protocol v1 adapter
async def test_events_after_an_end_restart_are_not_dropped_by_a_stale_seq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The end's ``seq`` restarts at 1; the adapter's must not remember the old run.

    Before the fix the first N events after a protocol-end restart were logged as "seq
    did not advance" and dropped, where N is everything seen before the restart.
    """
    monkeypatch.setattr(protocol_v1, "_RECONNECT_BASE_S", 0.05)
    monkeypatch.setattr(protocol_v1, "_RECONNECT_MAX_S", 0.2)
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    port = end.port
    adapter = ProtocolV1Adapter(access_token=TOKEN, ws_url=end.url, reconnect=True)
    events: list[IncomingMessage] = []
    adapter.on_event(lambda event: events.append(event) or asyncio.sleep(0))
    try:
        await adapter.start()
        await end.wait_connected()
        for index in range(3):
            await end.push_group_message(f"before-{index}", message_id=f"m-before-{index}")
        await _wait(lambda: len(events) == 3)

        await end.stop()
        await _wait(lambda: not adapter.health.online, timeout=3.0)
        replacement = ReferenceProtocolEnd(token=TOKEN, port=port)
        await replacement.start()
        try:
            await _wait(lambda: adapter.health.online, timeout=5.0)
            await replacement.wait_connected()
            # Seq 1 on a fresh end, while the adapter last saw seq 3.
            await replacement.push_group_message("after", message_id="m-after")
            await _wait(lambda: len(events) == 4)
            assert events[-1].message_id == "m-after"
        finally:
            await replacement.stop()
    finally:
        await adapter.stop()
        await end.stop()


async def test_segments_degrade_to_what_the_end_advertises() -> None:
    """``hello_ok.capabilities`` is the end's word on what it can carry.

    It used to be parsed and then ignored: an image went to an end without
    ``send.image`` as-is, the end refused the whole frame, and the reply was lost
    instead of the image becoming its text placeholder.
    """
    end = ReferenceProtocolEnd(token=TOKEN)
    end.backend.capabilities = frozenset({"events.group", "send.text"})
    await end.start()
    adapter = ProtocolV1Adapter(access_token=TOKEN, ws_url=end.url, reconnect=False)
    try:
        await adapter.start()
        await end.wait_connected()
        assert adapter.health.extra["end_capabilities"] == ["events.group", "send.text"]

        receipt = await adapter.send(
            OutgoingMessage(
                scene=MessageScene.GROUP,
                group_id="123456",
                segments=[
                    MessageSegment.text("look"),
                    MessageSegment.image("https://example.com/a.png"),
                ],
                reply_to="m-1",
            )
        )
        assert receipt.ok
        sent = end.sent_messages[-1]
        assert [segment["text"] for segment in sent.segments] == ["look", "[图片]"]
        # ``send.reply`` was not advertised either, so the quote is not requested.
        assert sent.reply_to == ""
    finally:
        await adapter.stop()
        await end.stop()


async def test_get_self_does_not_call_an_action_the_end_did_not_advertise() -> None:
    end = ReferenceProtocolEnd(token=TOKEN)
    end.backend.capabilities = frozenset({"events.group", "send.text"})
    await end.start()
    adapter = ProtocolV1Adapter(access_token=TOKEN, ws_url=end.url, reconnect=False)
    try:
        await adapter.start()
        await end.wait_connected()
        adapter._nickname = ""  # take the lazy lookup path
        info = await adapter.get_self()
        assert info.self_id == "10000", "identity comes from the handshake instead"
        assert [record["action"] for record in end.service.received_actions] == []
    finally:
        await adapter.stop()
        await end.stop()


# ------------------------------------------------------------ onebot11 adapter
def test_a_tokenless_reverse_listener_does_not_vouch_for_its_clients() -> None:
    """A listener trusts whoever connects; only a pipe the adapter dialed may be
    trusted on loopback alone. The default bind used to be "trusted" in reverse mode,
    contradicting the startup warning that such events are refused."""
    reverse = OneBot11Adapter(account_id="1", mode="reverse", allow_unauthenticated_reverse=True)
    assert reverse._transport_authenticated is False
    anywhere = OneBot11Adapter(
        account_id="1", mode="reverse", host="0.0.0.0", allow_unauthenticated_reverse=True
    )
    assert anywhere._transport_authenticated is False
    with_token = OneBot11Adapter(account_id="1", mode="reverse", access_token="t0ken")
    assert with_token._transport_authenticated is True
    # Unchanged: the forward pipe never leaves the machine.
    forward = OneBot11Adapter(account_id="1", mode="forward", ws_url="ws://127.0.0.1:3001")
    assert forward._transport_authenticated is True

    event = reverse._to_notice(
        {"post_type": "notice", "notice_type": "group_ban", "group_id": "1", "user_id": "2"}
    )
    assert event is not None and event.transport_authenticated is False


class _FrameSocket:
    """Yields the given frames, then ends. An exception instance is raised instead."""

    def __init__(self, frames: list[Any]) -> None:
        self._frames = list(frames)

    def __aiter__(self) -> Any:
        return self

    async def __anext__(self) -> Any:
        if not self._frames:
            raise StopAsyncIteration
        item = self._frames.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self, *_a: Any, **_k: Any) -> None:
        return None


def _onebot_group_message(**overrides: Any) -> bytes:
    payload: dict[str, Any] = {
        "post_type": "message",
        "message_type": "group",
        "group_id": 1,
        "user_id": 2,
        "self_id": 10,
        "message_id": 5,
        "time": 1,
        "message": [{"type": "text", "data": {"text": "hi"}}],
        "sender": {"nickname": "a", "role": "member"},
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


async def test_the_reader_survives_malformed_frames_and_keeps_reading() -> None:
    """One odd frame used to end the reader (``payload.get`` on ``null``), so the
    peer needed a reconnect — reverse: a fresh dial — over a single bad line."""
    adapter = OneBot11Adapter(account_id="10", ws_url="ws://127.0.0.1:1/")
    events: list[IncomingMessage] = []
    adapter.on_event(lambda event: events.append(event) or asyncio.sleep(0))
    over_deep = b"[" * 200 + b"]" * 200
    socket = _FrameSocket(
        [
            b"null",
            b"[]",
            b"1",
            b"{not json",
            b"\xff\xfe",  # not UTF-8
            over_deep,
            _onebot_group_message(sender="not-an-object", time="not-a-number", message_id=7),
            _onebot_group_message(message_id=8),
        ]
    )
    await adapter._reader_loop(socket)
    await adapter.drain_handlers(timeout=2.0)
    assert [event.message_id for event in events] == ["7", "8"]
    # The odd frame was translated with defaults rather than refused outright.
    assert events[0].sender.nickname == ""


def test_the_connection_log_omits_url_credentials() -> None:
    assert _log_url(f"ws://127.0.0.1:3001?access_token={URL_SECRET}") == "ws://127.0.0.1:3001"
    assert _log_url("ws://user:pw@127.0.0.1:3001/ws#frag") == "ws://127.0.0.1:3001/ws"
    assert _log_url("ws://127.0.0.1") == "ws://127.0.0.1"
    assert _log_url("ws://[::1]:3001") == "ws://[::1]:3001"
    assert _log_url("ws://[::1") == "?"


async def test_forward_connect_dials_the_configured_url_but_logs_it_without_the_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialled: list[str] = []

    async def fake_connect(url: str, **_kwargs: Any) -> _FrameSocket:
        dialled.append(url)
        return _FrameSocket([])

    async def no_self_info() -> None:
        return None

    monkeypatch.setattr(onebot11, "ws_connect", fake_connect)
    captured: list[logging.LogRecord] = []

    class _Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    grab = _Grab(level=logging.INFO)
    module_logger = logging.getLogger("soapbot.adapters.onebot11")
    previous_level = module_logger.level
    module_logger.setLevel(logging.INFO)
    module_logger.addHandler(grab)
    adapter = OneBot11Adapter(
        account_id="1",
        mode="forward",
        ws_url=f"ws://127.0.0.1:3001?access_token={URL_SECRET}",
        reconnect=False,
    )
    adapter._refresh_self_info = no_self_info  # type: ignore[method-assign]
    try:
        await adapter.start()
        await adapter.stop()
    finally:
        module_logger.removeHandler(grab)
        module_logger.setLevel(previous_level)
    # Dialled as configured; logged without the part that is a credential.
    assert dialled == [f"ws://127.0.0.1:3001?access_token={URL_SECRET}"]
    lines = [
        record.getMessage() for record in captured if "forward connected" in record.getMessage()
    ]
    assert lines and "ws://127.0.0.1:3001" in lines[0]
    assert URL_SECRET not in " ".join(record.getMessage() for record in captured)


def test_degrade_can_be_narrowed_to_what_the_peer_supports() -> None:
    adapter = OneBot11Adapter(account_id="1", ws_url="ws://127.0.0.1:1/")
    segments = [MessageSegment.text("a"), MessageSegment.image("https://example.com/a.png")]
    own = adapter.degrade(segments)
    assert [segment.type for segment in own] == [SegmentType.TEXT, SegmentType.IMAGE]
    narrowed = adapter.degrade(segments, supported=lambda cap: cap is Capability.TEXT)
    assert [segment.plain() for segment in narrowed] == ["a", "[图片]"]


# --------------------------------------------------------------------- runtime
class _NoticePlugins:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []
        self.sender: Any = None
        self.media_sender: Any = None

    def install_sender(self, sender: Any) -> None:
        self.sender = sender

    def install_media_sender(self, sender: Any) -> None:
        self.media_sender = sender

    def has_notice_hooks(self) -> bool:
        return True

    async def on_notice(self, *, caller: Any, notice: dict[str, Any]) -> None:
        self.calls.append((caller, notice))


def _notice(*, authenticated: bool) -> IncomingMessage:
    return IncomingMessage(
        adapter="onebot11",
        message_id="",
        scene=MessageScene.GROUP,
        sender=Sender(user_id="555"),
        segments=[],
        group_id="777",
        timestamp=0.0,
        raw={"notice": {"type": "group_ban", "group_id": "777"}},
        event_type=EventType.NOTICE,
        transport_authenticated=authenticated,
    )


async def test_a_notice_from_an_unauthenticated_transport_never_reaches_plugin_hooks() -> None:
    """Notices skip the guard stage by design, so the transport's verdict is their
    only gate. It used to be unchecked, and a forged group id drove ``on_notice``."""
    plugins = _NoticePlugins()
    runtime = BotRuntime(plugins=plugins)

    await runtime._on_notice(_notice(authenticated=False))
    assert plugins.calls == []

    await runtime._on_notice(_notice(authenticated=True))
    assert len(plugins.calls) == 1
    assert plugins.calls[0][1]["type"] == "group_ban"

    refused = [
        row
        for row in get_audit_log().recent(kind="authz", limit=50)
        if row.get("action") == "notice" and row.get("outcome") == "deny"
    ]
    assert refused, "the refusal is an authorization decision and must be audited"


# ---------------------------------------------------------------- protocol end
class _DeadSocket:
    """A socket whose peer vanished: every send raises ``ConnectionClosed``."""

    async def send(self, _frame: str) -> None:
        raise ConnectionClosedOK(None, None)


class _RecordingSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, frame: str) -> None:
        self.sent.append(frame)


async def test_a_dead_client_releases_the_single_slot_when_a_send_finds_it() -> None:
    end = ProtocolEndService(token=TOKEN, backend=ReferenceBackend())
    end._ws = _DeadSocket()
    end._connected.set()
    with pytest.raises(RuntimeError, match="client is gone"):
        await end.publish_heartbeat()
    assert end._ws is None
    assert not end._connected.is_set()


async def test_recorded_actions_are_bounded_and_keep_no_message_bodies() -> None:
    end = ProtocolEndService(token=TOKEN, backend=ReferenceBackend())
    socket = _RecordingSocket()
    long_text = "x" * (RECEIVED_ACTION_STRING + 50)
    for index in range(RECEIVED_ACTION_WINDOW + 6):
        await end._on_frame(
            socket,
            json.dumps(
                contract.build_action(
                    f"a-{index}",
                    "send_message",
                    {
                        "scene": "group",
                        "target": "1",
                        "segments": [{"type": "text", "text": long_text}],
                    },
                )
            ),
        )
    assert len(end.received_actions) == RECEIVED_ACTION_WINDOW
    recorded_text = end.received_actions[0]["params"]["segments"][0]["text"]
    assert "x" not in recorded_text and str(len(long_text)) in recorded_text
    # Only the diagnostic copy is compacted; the platform still got the message.
    assert end.backend.sent_messages[-1].segments[0]["text"] == long_text


async def test_the_end_enables_transport_keepalive(monkeypatch: pytest.MonkeyPatch) -> None:
    """With keepalive off, a client that vanished without a FIN kept the single
    slot until the kernel gave up on TCP; every bot reconnect was refused 1013."""
    seen: dict[str, Any] = {}
    real_serve = end_service.serve

    async def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return await real_serve(*args, **kwargs)

    monkeypatch.setattr(end_service, "serve", spy)
    end = ProtocolEndService(token=TOKEN, backend=ReferenceBackend())
    await end.start()
    try:
        assert seen.get("ping_interval") and seen["ping_interval"] > 0
        assert seen.get("ping_timeout") and seen["ping_timeout"] > 0
    finally:
        await end.stop()


# --------------------------------------------------------------------- bridge
class _FakeRuntime:
    """A minimal OneBot forward-WS runtime: answers actions, pushes on demand."""

    def __init__(self) -> None:
        self.server: Any = None
        self.port = 0
        self.client: Any = None
        self.connected = asyncio.Event()

    async def _handle(self, ws: Any) -> None:
        if ws.request.headers.get("Authorization") != f"Bearer {ONEBOT_TOKEN}":
            await ws.close(code=1008, reason="unauthorized")
            return
        self.client = ws
        self.connected.set()
        async for raw in ws:
            payload = json.loads(raw)
            await ws.send(
                json.dumps(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "data": {"user_id": 10000, "nickname": "onebot-runtime"},
                        "echo": payload.get("echo"),
                    }
                )
            )

    async def start(self) -> None:
        self.server = await serve(self._handle, "127.0.0.1", 0, ping_interval=None)
        self.port = next(iter(self.server.sockets)).getsockname()[1]

    async def push_group_message(self, text: str) -> None:
        assert self.client is not None
        await self.client.send(
            json.dumps(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "message_id": 777,
                    "time": 1765000000,
                    "self_id": 10000,
                    "user_id": 20001,
                    "group_id": 123456,
                    "message": [{"type": "text", "data": {"text": text}}],
                    "sender": {"nickname": "bob", "role": "member"},
                }
            )
        )

    async def stop(self) -> None:
        self.server.close()
        await self.server.wait_closed()


async def test_the_bridge_reader_survives_a_client_that_vanished_mid_forward() -> None:
    """``ConnectionClosed`` is not a ``RuntimeError``. It escaped the forward, ended
    the bridge's own reader, and the runtime connection was reported gone."""
    runtime = _FakeRuntime()
    await runtime.start()
    backend = OneBot11Backend(
        f"ws://127.0.0.1:{runtime.port}", token=ONEBOT_TOKEN, action_timeout=5
    )
    end = ProtocolEndService(token=BOT_TOKEN, backend=backend, heartbeat_interval=0)
    await end.start()
    try:
        # Forward mode dials during ``start()``; the runtime is attached by now.
        assert backend._ws is not None

        async def gone(**_kwargs: Any) -> int:
            raise ConnectionClosedOK(None, None)

        end.publish_message = gone  # type: ignore[method-assign]
        await runtime.push_group_message("lost")
        await asyncio.sleep(0.2)
        assert backend._ws is not None, "the reader died on one failed forward"
        assert await backend.get_login_info() == {
            "user_id": "10000",
            "nickname": "onebot-runtime",
        }
    finally:
        await end.stop()
        await runtime.stop()
