"""OneBot 11 bridge backend: translation, credentials and the end-to-end wire.

The bridge is the only "personal account" path this repository ships, and it contains
no QQ login: it connects to a runtime the operator installed and trusted. These tests
pin the two contracts it must not blur — the OneBot shape it consumes and the
soapbot.protocol shape it produces — plus the credential rules (token mandatory,
loopback by default).
"""

from __future__ import annotations

import asyncio
import json

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from soapbot.protocol import contract
from soapbot.protocol.end_service import ProtocolEndService
from soapbot.protocol.onebot_backend import (
    BLOCKED_ACTIONS,
    OneBot11Backend,
    blocked_action,
    segments_from_onebot,
    segments_to_onebot,
)

BOT_TOKEN = "contract-token"
ONEBOT_TOKEN = "onebot-secret"


def test_onebot_text_and_at_become_contract_segments() -> None:
    segments = segments_from_onebot(
        [
            {"type": "at", "data": {"qq": "10000"}},
            {"type": "text", "data": {"text": " hello"}},
        ]
    )
    assert segments == [
        {"type": "at", "qq": "10000"},
        {"type": "text", "text": " hello"},
    ]
    # The result is a proposal: the contract still validates it before the wire.
    assert contract.segments_to_wire(contract.segments_from_wire(segments)) == segments


def test_onebot_media_paths_never_cross_the_bridge() -> None:
    """A host path is not a url and not base64; the contract forbids ``path``."""
    segments = segments_from_onebot(
        [
            {"type": "image", "data": {"file": "/opt/soapbot/data/a.png"}},
            {"type": "image", "data": {"url": "https://example.com/a.png"}},
            {"type": "record", "data": {"file": "base64://QUJD"}},
            # OneBot segment types the contract cannot express are dropped, not
            # forwarded with their original data.
            {"type": "json", "data": {"data": "{}"}},
        ]
    )
    assert segments == [
        {"type": "image", "url": "https://example.com/a.png"},
        {"type": "record", "base64": "QUJD"},
    ]


def test_contract_segments_become_onebot_message_array() -> None:
    onebot = segments_to_onebot(
        [
            {"type": "reply", "id": "m-1"},
            {"type": "at", "all": True},
            {"type": "text", "text": "hi"},
            {"type": "image", "base64": "QUJD"},
        ]
    )
    assert onebot == [
        {"type": "reply", "data": {"id": "m-1"}},
        {"type": "at", "data": {"qq": "all"}},
        {"type": "text", "data": {"text": "hi"}},
        {"type": "image", "data": {"file": "base64://QUJD"}},
    ]


def test_the_runtime_token_is_mandatory() -> None:
    with pytest.raises(ValueError, match="ONEBOT_BRIDGE_TOKEN"):
        OneBot11Backend("ws://127.0.0.1:3001", token="")


def test_a_non_loopback_runtime_needs_an_explicit_opt_in_and_tls() -> None:
    with pytest.raises(ValueError, match="not loopback"):
        OneBot11Backend("ws://10.0.0.5:3001", token=ONEBOT_TOKEN)
    with pytest.raises(ValueError, match="wss"):
        OneBot11Backend("ws://10.0.0.5:3001", token=ONEBOT_TOKEN, allow_remote=True)
    backend = OneBot11Backend("wss://bot.example/onebot", token=ONEBOT_TOKEN, allow_remote=True)
    assert backend.url.startswith("wss://")


# ------------------------------------------------------------------ end to end


class _FakeOneBot:
    """A minimal forward-WS runtime: answers actions and pushes one group message."""

    def __init__(self) -> None:
        self.server = None
        self.port = 0
        self.received: list[dict] = []
        self.client = None
        self.connected = asyncio.Event()

    async def _handle(self, ws) -> None:
        if ws.request.headers.get("Authorization") != f"Bearer {ONEBOT_TOKEN}":
            await ws.close(code=1008, reason="unauthorized")
            return
        self.client = ws
        self.connected.set()
        async for raw in ws:
            payload = json.loads(raw)
            action = payload.get("action")
            echo = payload.get("echo")
            self.received.append(payload)
            if action == "get_login_info":
                data = {"user_id": 10000, "nickname": "onebot-runtime"}
            elif action in ("send_group_msg", "send_private_msg"):
                data = {"message_id": "ob-1"}
            elif action == "get_group_info":
                data = {"group_id": payload["params"]["group_id"], "group_name": "g"}
            elif action == "get_group_member_info":
                data = {"user_id": payload["params"]["user_id"], "nickname": "m"}
            else:
                await ws.send(
                    json.dumps(
                        {
                            "status": "failed",
                            "retcode": 1404,
                            "data": None,
                            "echo": echo,
                        }
                    )
                )
                continue
            await ws.send(
                json.dumps({"status": "ok", "retcode": 0, "data": data, "echo": echo})
            )

    async def push_group_message(self, text: str = "hello") -> None:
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
                    "message": [
                        {"type": "at", "data": {"qq": "10000"}},
                        {"type": "text", "data": {"text": text}},
                    ],
                    "sender": {"nickname": "bob", "card": "", "role": "member"},
                }
            )
        )


async def _contract_client(url: str):
    return await connect(
        url,
        additional_headers={"Authorization": f"Bearer {BOT_TOKEN}"},
        max_size=contract.MAX_FRAME_BYTES,
        open_timeout=5,
        ping_interval=None,
    )


async def _hello(ws) -> contract.HelloOk:
    await ws.send(json.dumps(contract.build_hello(client_version="test")))
    return contract.parse_hello_ok(contract.parse_frame(await ws.recv()))


async def test_a_onebot_wire_message_reaches_the_soapbot_client() -> None:
    fake = _FakeOneBot()
    fake.server = await serve(fake._handle, "127.0.0.1", 0, ping_interval=None)
    fake.port = next(iter(fake.server.sockets)).getsockname()[1]
    backend = OneBot11Backend(
        f"ws://127.0.0.1:{fake.port}", token=ONEBOT_TOKEN, action_timeout=5
    )
    end = ProtocolEndService(token=BOT_TOKEN, backend=backend, heartbeat_interval=0)
    await end.start()
    client = await _contract_client(end.url)
    try:
        hello = await _hello(client)
        assert hello.user_id == "10000", "identity comes from the runtime's login info"

        await fake.push_group_message("from onebot")
        frame = contract.parse_frame(await asyncio.wait_for(client.recv(), timeout=5))
        assert frame["type"] == "event" and frame["event"] == "message"
        _seq, message = contract.parse_message_event(frame)
        assert message.scene == "group"
        assert message.group_id == "123456"
        assert message.sender_id == "20001"
        assert [segment.type.value for segment in message.segments] == ["at", "text"]
    finally:
        await client.close()
        await end.stop()
        fake.server.close()
        await fake.server.wait_closed()


async def test_a_contract_send_becomes_onebot_send_group_msg() -> None:
    fake = _FakeOneBot()
    fake.server = await serve(fake._handle, "127.0.0.1", 0, ping_interval=None)
    fake.port = next(iter(fake.server.sockets)).getsockname()[1]
    backend = OneBot11Backend(
        f"ws://127.0.0.1:{fake.port}", token=ONEBOT_TOKEN, action_timeout=5
    )
    end = ProtocolEndService(token=BOT_TOKEN, backend=backend, heartbeat_interval=0)
    await end.start()
    client = await _contract_client(end.url)
    try:
        await _hello(client)
        action_id = "a-send"
        await client.send(
            json.dumps(
                contract.build_action(
                    action_id,
                    "send_message",
                    {
                        "scene": "group",
                        "target": "123456",
                        "segments": [{"type": "text", "text": "pong"}],
                        "reply_to": "m-1",
                    },
                )
            )
        )
        frame = contract.parse_frame(await asyncio.wait_for(client.recv(), timeout=5))
        result = contract.parse_result(frame, expected_id=action_id)
        assert result.ok and result.data["message_id"] == "ob-1"

        sent = [call for call in fake.received if call.get("action") == "send_group_msg"]
        assert sent and sent[0]["params"]["group_id"] == "123456"
        assert sent[0]["params"]["message"] == [
            {"type": "reply", "data": {"id": "m-1"}},
            {"type": "text", "data": {"text": "pong"}},
        ]
    finally:
        await client.close()
        await end.stop()
        fake.server.close()
        await fake.server.wait_closed()


def test_the_six_credential_actions_are_on_the_block_list() -> None:
    """Losing the account is the one outcome no config change can undo.

    All six hand over something that is a login credential in disguise; `get_cookies`
    alone is enough to resume the session elsewhere.
    """
    for name in (
        "get_cookies",
        "get_credentials",
        "get_csrf_token",
        "get_clientkey",
        "get_rkey_server",
        "request_decrypt_key",
    ):
        assert blocked_action(name), f"{name} must never be sent"

    # A vendor namespace is not a permission: runtimes expose extensions that way.
    assert blocked_action("napcat.get_cookies")
    assert blocked_action("GET_COOKIES")
    # And the names this bridge legitimately uses are not blocked by accident.
    assert not blocked_action("get_login_info")
    assert not blocked_action("send_group_msg")


async def test_a_blocked_action_never_reaches_the_socket() -> None:
    """The check must run before the frame is sent, not after.

    Refusing after sending would already have asked the runtime for the credential;
    "no request left the process" is the property that makes the block meaningful.
    """

    class _WS:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, payload: str) -> None:
            self.sent.append(payload)

    backend = OneBot11Backend("ws://127.0.0.1:3001", token=ONEBOT_TOKEN)
    ws = _WS()
    backend._ws = ws  # type: ignore[assignment]  # test double: only send() is used

    with pytest.raises(RuntimeError, match="blocked"):
        await backend._call("get_cookies", {})

    assert ws.sent == []
    assert BLOCKED_ACTIONS, "the list itself must not be empty"

# ---------------------------------------------------------------- reverse WS mode


def _free_port() -> int:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _wait_listening(backend: OneBot11Backend, timeout: float = 2.0) -> None:
    """Wait for the reverse listener to accept, not just for serve() to return."""
    await asyncio.wait_for(backend._listening.wait(), timeout=timeout)


async def _wait_for_ws(backend: OneBot11Backend, timeout: float = 2.0) -> None:
    for _ in range(200):
        if backend._ws is not None:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("reverse listener never registered a connection")


async def test_reverse_mode_rejects_a_missing_or_wrong_token() -> None:
    from websockets.exceptions import InvalidStatus

    backend = OneBot11Backend("ws://127.0.0.1:1", token=ONEBOT_TOKEN)
    backend.reverse_port = _free_port()
    await backend._start_reverse()
    await _wait_listening(backend)
    try:
        for url, headers in (
            (f"ws://127.0.0.1:{backend.reverse_port}/", None),
            (
                f"ws://127.0.0.1:{backend.reverse_port}/?access_token=nope",
                None,
            ),
            (
                f"ws://127.0.0.1:{backend.reverse_port}/",
                {"Authorization": "Bearer nope"},
            ),
        ):
            # Refused during the upgrade: the peer gets 401 and never a WebSocket.
            with pytest.raises(InvalidStatus) as rejected:
                await connect(url, additional_headers=headers)
            assert rejected.value.response.status_code == 401
    finally:
        await backend.stop()


async def test_reverse_mode_accepts_a_bearer_header_and_serves_actions() -> None:
    backend = OneBot11Backend("ws://127.0.0.1:1", token=ONEBOT_TOKEN)
    backend.reverse_port = _free_port()
    await backend._start_reverse()
    await _wait_listening(backend)
    ws = await connect(
        f"ws://127.0.0.1:{backend.reverse_port}/",
        additional_headers={"Authorization": f"Bearer {ONEBOT_TOKEN}"},
    )
    try:
        await _wait_for_ws(backend)

        async def responder() -> None:
            raw = await ws.recv()
            payload = json.loads(raw)
            await ws.send(
                json.dumps(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "data": {"user_id": "10000", "nickname": "reverse-runtime"},
                        "echo": payload["echo"],
                    }
                )
            )

        task = asyncio.create_task(responder())
        data = await backend._call("get_login_info", {})
        await task

        assert data["user_id"] == "10000"
    finally:
        await ws.close()
        await backend.stop()


async def test_a_second_reverse_connection_is_refused() -> None:
    from websockets.exceptions import ConnectionClosed

    backend = OneBot11Backend("ws://127.0.0.1:1", token=ONEBOT_TOKEN)
    backend.reverse_port = _free_port()
    await backend._start_reverse()
    await _wait_listening(backend)
    first = await connect(
        f"ws://127.0.0.1:{backend.reverse_port}/",
        additional_headers={"Authorization": f"Bearer {ONEBOT_TOKEN}"},
    )
    try:
        await _wait_for_ws(backend)
        second = await connect(
            f"ws://127.0.0.1:{backend.reverse_port}/",
            additional_headers={"Authorization": f"Bearer {ONEBOT_TOKEN}"},
        )
        with pytest.raises(ConnectionClosed) as closed:
            await second.recv()
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 1013
    finally:
        await first.close()
        await backend.stop()

async def test_reverse_mode_does_not_start_the_outbound_reconnect_loop() -> None:
    """The runtime owns reconnection in reverse mode.

    Starting the dial loop anyway would have us open an outbound connection to
    SOAPBOT_ONEBOT_URL (default 127.0.0.1:3001) alongside the listener — a second
    runtime socket nobody configured, and two sockets means two echo tables.
    """

    class _End:
        self_id = ""
        nickname = ""

        async def publish_message(self, **_kwargs: object) -> None:
            return None

    backend = OneBot11Backend("ws://127.0.0.1:1", token=ONEBOT_TOKEN)
    backend.reverse_port = _free_port()
    start = asyncio.create_task(backend.start(_End()))
    await _wait_listening(backend)
    ws = await connect(
        f"ws://127.0.0.1:{backend.reverse_port}/",
        additional_headers={"Authorization": f"Bearer {ONEBOT_TOKEN}"},
    )
    try:
        await _wait_for_ws(backend)

        async def responder() -> None:
            raw = await ws.recv()
            payload = json.loads(raw)
            await ws.send(
                json.dumps(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "data": {"user_id": "10000", "nickname": "reverse-runtime"},
                        "echo": payload["echo"],
                    }
                )
            )

        task = asyncio.create_task(responder())
        await asyncio.wait_for(start, timeout=5)
        await task

        assert backend._run_task is None, "reverse mode must not dial out"
    finally:
        await ws.close()
        await backend.stop()


async def test_a_disconnected_runtime_is_no_longer_reported_as_connected() -> None:
    """``_connected`` is the reverse-mode "a runtime is attached" flag.

    It was set on connect and never cleared, so after a runtime dropped the flag still
    claimed a connection and the next waiter would proceed to ``_call`` against a dead
    socket. Observed here as: connect, close from the runtime side, and the flag must
    fall on its own.
    """
    backend = OneBot11Backend("ws://127.0.0.1:1", token=ONEBOT_TOKEN)
    backend.reverse_port = _free_port()
    await backend._start_reverse()
    await _wait_listening(backend)
    ws = await connect(
        f"ws://127.0.0.1:{backend.reverse_port}/",
        additional_headers={"Authorization": f"Bearer {ONEBOT_TOKEN}"},
    )
    try:
        await _wait_for_ws(backend)
        assert backend._connected.is_set()
        await ws.close()
        for _ in range(200):
            if not backend._connected.is_set() and backend._ws is None:
                break
            await asyncio.sleep(0.01)
        assert backend._ws is None
        assert not backend._connected.is_set(), (
            "a closed runtime must clear the connected flag, not leave a phantom"
        )
    finally:
        await backend.stop()
