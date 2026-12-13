"""The soapbot protocol v1 adapter, against a real reference end.

Every test here runs a real WebSocket peer on loopback: the point is the adapter's
behaviour at the boundary (auth, handshake, dedup, reconnect), not a stubbed method.
"""

from __future__ import annotations

import asyncio

import pytest
from websockets.exceptions import InvalidStatus

import soapbot.adapters.protocol_v1 as protocol_v1
from soapbot.adapters import create
from soapbot.adapters.protocol_v1 import ProtocolV1Adapter
from soapbot.core.adapter import Capability
from soapbot.core.message import MessageScene, MessageSegment, OutgoingMessage
from soapbot.protocol import contract
from soapbot.protocol.reference_end import ReferenceProtocolEnd

TOKEN = "test-token-123"


def _adapter(url: str, **kwargs) -> ProtocolV1Adapter:
    return ProtocolV1Adapter(access_token=TOKEN, ws_url=url, reconnect=False, **kwargs)


async def _wait(predicate, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition was not met in time")


# ------------------------------------------------------------------ identity
def test_the_adapter_declares_its_identity_and_capabilities() -> None:
    adapter = ProtocolV1Adapter(access_token=TOKEN)
    assert adapter.meta.name == "soapbot_protocol"
    assert adapter.meta.protocol == "soapbot/v1"
    assert Capability.TEXT in adapter.capabilities
    assert Capability.IMAGE in adapter.capabilities
    assert Capability.PROGRESSIVE not in adapter.capabilities


def test_the_registry_knows_the_kind() -> None:
    adapter = create("soapbot_protocol", access_token=TOKEN)
    assert isinstance(adapter, ProtocolV1Adapter)


# -------------------------------------------------------------------- config
def test_a_token_is_mandatory() -> None:
    with pytest.raises(ValueError, match="access_token"):
        ProtocolV1Adapter(access_token="")


def test_a_remote_end_needs_an_explicit_opt_in_and_tls() -> None:
    with pytest.raises(ValueError, match="allow_remote"):
        ProtocolV1Adapter(access_token=TOKEN, ws_url="ws://example.com:6701")
    with pytest.raises(ValueError, match="wss"):
        ProtocolV1Adapter(access_token=TOKEN, ws_url="ws://example.com:6701", allow_remote=True)
    # wss + explicit opt-in is the supported remote shape.
    adapter = ProtocolV1Adapter(
        access_token=TOKEN, ws_url="wss://example.com:6701", allow_remote=True
    )
    assert adapter.meta.name == "soapbot_protocol"


def test_the_url_is_pinned_to_the_contract_path_and_refuses_query_credentials() -> None:
    adapter = ProtocolV1Adapter(access_token=TOKEN, ws_url="ws://127.0.0.1:6701")
    assert adapter._url == "ws://127.0.0.1:6701/v1"
    with pytest.raises(ValueError, match="query"):
        ProtocolV1Adapter(access_token=TOKEN, ws_url="ws://127.0.0.1:6701/v1?token=x")


# --------------------------------------------------------------------- live
async def test_a_message_becomes_an_authenticated_event_and_send_reaches_the_end() -> None:
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    adapter = _adapter(end.url)
    events = []
    adapter.on_event(lambda event: events.append(event) or asyncio.sleep(0))
    try:
        await adapter.start()
        await end.wait_connected()
        assert (await adapter.get_self()).self_id == "10000"

        await end.push_group_message("hi", mention_self=True)
        await _wait(lambda: events)
        event = events[0]
        assert event.adapter == "soapbot_protocol"
        assert event.scene is MessageScene.GROUP
        assert event.session_key == "soapbot_protocol:group:123456"
        assert event.addresses_me
        assert event.transport_authenticated is True

        receipt = await adapter.send(
            OutgoingMessage(
                scene=MessageScene.GROUP,
                group_id="123456",
                segments=[MessageSegment.text("pong")],
                reply_to=event.message_id,
            )
        )
        assert receipt.ok and receipt.message_id.startswith("ref-")
        assert end.last_sent_text() == "pong"
        assert end.sent_messages[-1].reply_to == event.message_id
    finally:
        await adapter.stop()
        await end.stop()


async def test_a_wrong_token_fails_the_handshake() -> None:
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    adapter = ProtocolV1Adapter(access_token="wrong", ws_url=end.url, reconnect=False)
    try:
        # Refused during the upgrade: 401 (InvalidStatus), not a 101 whose connection
        # closes immediately. The peer never reached the message loop.
        with pytest.raises(InvalidStatus) as rejected:
            await adapter.start()
        assert rejected.value.response.status_code == 401
        assert adapter.health.online is False
    finally:
        await adapter.stop()
        await end.stop()


async def test_a_duplicate_message_id_is_emitted_once() -> None:
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    adapter = _adapter(end.url)
    events = []
    adapter.on_event(lambda event: events.append(event) or asyncio.sleep(0))
    try:
        await adapter.start()
        await end.wait_connected()
        await end.push_group_message("one", message_id="dup-1")
        await _wait(lambda: len(events) == 1)
        await end.push_group_message("two", message_id="dup-1")
        await asyncio.sleep(0.2)
        assert len(events) == 1
    finally:
        await adapter.stop()
        await end.stop()


async def test_a_non_advancing_seq_is_dropped() -> None:
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    adapter = _adapter(end.url)
    events = []
    adapter.on_event(lambda event: events.append(event) or asyncio.sleep(0))
    try:
        await adapter.start()
        await end.wait_connected()
        await end.push_group_message("newer", message_id="m-newer")
        await _wait(lambda: len(events) == 1)
        # Replay an older seq: a reconnecting peer may replay, but within one
        # connection a lower seq must not re-enter the pipeline.
        stale = contract.build_message_event(
            1,
            contract.ContractMessage(
                message_id="m-stale",
                time=0.0,
                scene="group",
                self_id="10000",
                sender_id="20001",
                group_id="123456",
                segments=(MessageSegment.text("stale"),),
            ),
        )
        await end._push(stale)
        await asyncio.sleep(0.2)
        assert len(events) == 1
    finally:
        await adapter.stop()
        await end.stop()


async def test_a_path_segment_is_refused_by_send_not_sent() -> None:
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    adapter = _adapter(end.url)
    try:
        await adapter.start()
        await end.wait_connected()
        receipt = await adapter.send(
            OutgoingMessage(
                scene=MessageScene.PRIVATE,
                user_id="20001",
                segments=[MessageSegment.image("", path="/etc/passwd")],
            )
        )
        assert receipt.ok is False
        assert "bad_segment" in receipt.error
        assert end.sent_messages == []
    finally:
        await adapter.stop()
        await end.stop()


async def test_the_adapter_reconnects_after_the_end_restarts(monkeypatch) -> None:
    monkeypatch.setattr(protocol_v1, "_RECONNECT_BASE_S", 0.05)
    monkeypatch.setattr(protocol_v1, "_RECONNECT_MAX_S", 0.2)
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    port = end.port
    adapter = ProtocolV1Adapter(access_token=TOKEN, ws_url=end.url, reconnect=True)
    events = []
    adapter.on_event(lambda event: events.append(event) or asyncio.sleep(0))
    try:
        await adapter.start()
        await end.wait_connected()

        await end.stop()
        await _wait(lambda: not adapter.health.online, timeout=3.0)

        replacement = ReferenceProtocolEnd(token=TOKEN, port=port)
        await replacement.start()
        try:
            await _wait(lambda: adapter.health.online, timeout=5.0)
            await replacement.wait_connected()
            await replacement.push_group_message("back", message_id="m-back")
            await _wait(lambda: events, timeout=3.0)
        finally:
            await replacement.stop()
    finally:
        await adapter.stop()
        await end.stop()
