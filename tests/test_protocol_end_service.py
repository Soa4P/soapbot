"""The deployable protocol end: backend interface + service dispatch.

The reference-backend tests prove the wire; these prove the *seam*: a backend's
methods are what actions reach, a backend's exception becomes a machine-readable error
(without leaking text), and ``publish_message`` is how inbound events enter the wire.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from soapbot.core.message import MessageSegment
from soapbot.protocol import contract
from soapbot.protocol.end_service import ProtocolBackend, ProtocolEndService, _load_backend

TOKEN = "end-service-token"


class FakeBackend(ProtocolBackend):
    capabilities = frozenset({"events.group", "send.text", "action.get_login_info"})

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.failure: Exception | None = None
        self.end: ProtocolEndService | None = None
        self.stopped = False

    async def start(self, end: ProtocolEndService) -> None:
        self.end = end

    async def stop(self) -> None:
        self.stopped = True

    async def send_message(self, *, scene, target, segments, reply_to) -> str:
        self.calls.append(("send_message", {"scene": scene, "target": target, "segments": segments, "reply_to": reply_to}))
        if self.failure:
            raise self.failure
        return "fake-1"

    async def get_login_info(self) -> dict[str, Any]:
        self.calls.append(("get_login_info", {}))
        if self.failure:
            raise self.failure
        return {"user_id": "4242", "nickname": "fake"}

    async def get_group_info(self, group_id: str) -> dict[str, Any]:
        self.calls.append(("get_group_info", {"group_id": group_id}))
        if self.failure:
            raise self.failure
        return {"group_id": group_id, "name": "g", "member_count": 1}

    async def get_group_member_info(self, group_id: str, user_id: str) -> dict[str, Any]:
        self.calls.append(("get_group_member_info", {"group_id": group_id, "user_id": user_id}))
        if self.failure:
            raise self.failure
        return {"group_id": group_id, "user_id": user_id, "nickname": "m", "role": "member"}


async def _client(url: str, token: str = TOKEN):
    return await connect(
        url,
        additional_headers={"Authorization": f"Bearer {token}"},
        max_size=contract.MAX_FRAME_BYTES,
        open_timeout=5,
        ping_interval=None,
    )


async def _hello(ws) -> dict:
    await ws.send(json.dumps(contract.build_hello(client_version="test")))
    return contract.parse_hello_ok(contract.parse_frame(await ws.recv()))


async def _action(ws, action: str, params: dict[str, Any]) -> contract.ActionResult:
    action_id = f"a-{action}"
    await ws.send(json.dumps(contract.build_action(action_id, action, params)))
    while True:
        frame = contract.parse_frame(await ws.recv())
        if frame.get("type") == "event":
            continue
        return contract.parse_result(frame, expected_id=action_id)


@pytest.fixture()
async def service():
    backend = FakeBackend()
    end = ProtocolEndService(token=TOKEN, backend=backend, heartbeat_interval=0)
    await end.start()
    try:
        yield end, backend
    finally:
        await end.stop()


async def test_hello_advertises_the_backends_capabilities(service) -> None:
    end, _backend = service
    ws = await _client(end.url)
    try:
        hello = await _hello(ws)
        assert hello.capabilities == frozenset({"events.group", "send.text", "action.get_login_info"})
        assert hello.user_id == "4242", "self id comes from the backend's login info"
    finally:
        await ws.close()


async def test_actions_reach_the_backend_with_validated_segments(service) -> None:
    end, backend = service
    ws = await _client(end.url)
    try:
        await _hello(ws)
        result = await _action(
            ws,
            "send_message",
            {
                "scene": "group",
                "target": "123",
                "segments": [{"type": "text", "text": "hi"}, {"type": "at", "qq": "42"}],
                "reply_to": "m-1",
            },
        )
        assert result.ok and result.data["message_id"] == "fake-1"
        name, kwargs = backend.calls[-1]
        assert name == "send_message"
        assert kwargs["segments"] == [{"type": "text", "text": "hi"}, {"type": "at", "qq": "42"}]
        assert kwargs["reply_to"] == "m-1"
    finally:
        await ws.close()


async def test_a_backend_failure_is_reported_without_leaking_its_text(service, caplog) -> None:
    end, backend = service
    ws = await _client(end.url)
    try:
        await _hello(ws)
        # Fail after the handshake: identity is best effort and must not prevent the
        # connection itself (a backend that cannot answer login info still has a wire).
        backend.failure = RuntimeError("token=sk-live-SECRET")
        with caplog.at_level("DEBUG", logger="soapbot.protocol.end_service"):
            result = await _action(ws, "get_login_info", {})
        assert not result.ok
        assert result.code == "internal"
        assert "sk-live" not in result.message
        # The service log is metadata-only too: a backend that puts content into its
        # exception text must not have it land in the operator's journal.
        assert "sk-live" not in caplog.text
        assert "RuntimeError" in caplog.text
    finally:
        await ws.close()


async def test_unsupported_platform_work_maps_to_unsupported_capability(service) -> None:
    end, backend = service
    ws = await _client(end.url)
    try:
        await _hello(ws)
        backend.failure = NotImplementedError("no groups here")
        result = await _action(ws, "get_group_info", {"group_id": "1"})
        assert result.code == "unsupported_capability"
    finally:
        await ws.close()


async def test_an_unknown_action_is_refused(service) -> None:
    end, _backend = service
    ws = await _client(end.url)
    try:
        await _hello(ws)
        await ws.send(
            json.dumps({"type": "action", "id": "x", "action": "delete_world", "params": {}})
        )
        frame = contract.parse_frame(await ws.recv())
        assert frame["type"] == "result" and frame["ok"] is False
        assert frame["error"]["code"] == "unsupported_action"
    finally:
        await ws.close()


async def test_publish_message_enters_the_wire_with_a_monotonic_seq(service) -> None:
    end, _backend = service
    ws = await _client(end.url)
    try:
        await _hello(ws)
        seq1 = await end.publish_message(
            scene="group",
            sender_id="7",
            group_id="1",
            segments=contract.segments_to_wire([MessageSegment.text("one")]),
        )
        seq2 = await end.publish_heartbeat()
        assert seq2 > seq1
        first = contract.parse_frame(await ws.recv())
        assert first["event"] == "message"
        seq, message = contract.parse_message_event(first)
        assert seq == seq1 and message.sender_id == "7"
        second = contract.parse_frame(await ws.recv())
        assert second["event"] == "heartbeat"
    finally:
        await ws.close()


async def test_publish_message_refuses_a_host_path(service) -> None:
    end, _backend = service
    with pytest.raises(contract.ContractError):
        await end.publish_message(
            scene="private",
            sender_id="7",
            segments=[{"type": "image", "path": "/etc/passwd"}],
        )


async def test_a_second_client_is_rejected(service) -> None:
    end, _backend = service
    first = await _client(end.url)
    try:
        await _hello(first)
        second = await _client(end.url)
        try:
            # The server checks the single-client slot on connect and closes the
            # newcomer before reading its hello frame.
            code = 0
            try:
                await asyncio.wait_for(second.recv(), timeout=5)
            except ConnectionClosed as exc:
                code = exc.code
            assert code == 1013
        finally:
            await second.close()
    finally:
        await first.close()


async def test_an_oversized_target_is_refused_before_the_backend_sees_it(service) -> None:
    end, backend = service
    ws = await _client(end.url)
    try:
        await _hello(ws)
        result = await _action(
            ws,
            "send_message",
            {
                "scene": "group",
                "target": "1" * (contract.MAX_ID_CHARS + 1),
                "segments": [{"type": "text", "text": "hi"}],
            },
        )
        assert not result.ok and result.code == "bad_request"
        assert all(name != "send_message" for name, _ in backend.calls)
    finally:
        await ws.close()


async def test_a_client_that_connects_during_handshake_is_rejected(service) -> None:
    end, _backend = service
    # Authenticated but silent: the slot is claimed before hello is read. A second
    # client must be refused now, not after the first one finishes — otherwise two
    # simultaneous hellos both pass the empty-slot check.
    first = await _client(end.url)
    try:
        second = await _client(end.url)
        try:
            code = 0
            try:
                await asyncio.wait_for(second.recv(), timeout=5)
            except ConnectionClosed as exc:
                code = exc.code
            assert code == 1013
        finally:
            await second.close()
        # The claim is released only when the first connection is done; the first one
        # can still finish its handshake.
        hello = await _hello(first)
        assert hello.user_id == "4242"
    finally:
        await first.close()


async def test_heartbeat_keeps_going_after_a_stretch_with_no_client() -> None:
    backend = FakeBackend()
    end = ProtocolEndService(
        token=TOKEN, backend=backend, heartbeat_interval=0.01, self_id="4242"
    )
    await end.start()
    try:
        # Several intervals with nobody connected used to kill the heartbeat task for
        # the rest of the process (the first skipped push raised).
        await asyncio.sleep(0.05)
        assert end._heartbeat_task is not None and not end._heartbeat_task.done()
        ws = await _client(end.url)
        try:
            await _hello(ws)
            frame = contract.parse_frame(await asyncio.wait_for(ws.recv(), timeout=5))
            assert frame["event"] == "heartbeat"
        finally:
            await ws.close()
    finally:
        await end.stop()


async def test_a_non_loopback_listener_is_refused() -> None:
    backend = FakeBackend()
    end = ProtocolEndService(token=TOKEN, backend=backend, host="0.0.0.0")
    with pytest.raises(ValueError, match="non-loopback"):
        await end.start()
    assert backend.end is None, "the backend must not start before the host is vetted"


async def test_the_cli_loader_only_accepts_real_backends() -> None:
    from soapbot.protocol.reference_end import ReferenceBackend

    assert isinstance(_load_backend("reference"), ReferenceBackend)
    with pytest.raises(SystemExit):
        _load_backend("json:dumps")
    with pytest.raises(SystemExit):
        _load_backend("not-a-spec")


async def test_the_service_refuses_to_start_without_a_token() -> None:
    with pytest.raises(ValueError, match="token"):
        await ProtocolEndService(token="", backend=FakeBackend()).start()


async def test_a_listener_that_fails_to_bind_does_not_orphan_the_backend(monkeypatch) -> None:
    """Bind failure happens *after* the backend starts, so the half-start must be undone.

    Without the unwind, a backend that opened a socket or started a task is left running
    and unreachable: the caller only calls ``stop()`` on a service that started.
    """

    async def boom(*_args, **_kwargs):
        raise OSError("address already in use")

    monkeypatch.setattr("soapbot.protocol.end_service.serve", boom)
    backend = FakeBackend()
    end = ProtocolEndService(token=TOKEN, backend=backend, heartbeat_interval=0)
    with pytest.raises(OSError, match="in use"):
        await end.start()
    assert backend.end is not None, "the backend did start — that is why cleanup matters"
    assert backend.stopped, "a failed start must stop the backend it already started"
