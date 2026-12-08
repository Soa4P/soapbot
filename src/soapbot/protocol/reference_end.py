"""Reference protocol end for soapbot protocol v1.

Two jobs:

* **Test fixture.** ``ReferenceProtocolEnd`` runs on an ephemeral loopback port, speaks
  the full contract, and exposes ``push_group_message`` / ``push_private_message`` so
  adapter tests and end-to-end pipeline tests have a real peer instead of a stub.
* **Scaffold.** A self-built protocol end (or a bridge to a vetted backend) starts
  from this file: the framing, handshake, capability advertisement and action table
  are all here. What is deliberately missing is a QQ login — that is the part nobody
  can hand you, and bundling a third-party implementation is exactly what this
  contract exists to avoid.

It implements the contract completely but *never* connects to anything itself: no
outbound sockets, no credentials, no filesystem writes.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve

from soapbot.protocol import contract

logger = logging.getLogger(__name__)

PROTOCOL_PATH = "/v1"
MAX_CLIENTS = 1
_CLOSE_UNAUTHORIZED = 1008
_CLOSE_BUSY = 1013


@dataclass
class _SentMessage:
    scene: str
    target: str
    segments: list[dict[str, Any]]
    reply_to: str = ""

    def text(self) -> str:
        return "".join(
            str(item.get("text", "")) for item in self.segments if item.get("type") == "text"
        )


@dataclass
class ReferenceProtocolEnd:
    """In-memory protocol end: no login, no network egress, full v1 surface."""

    token: str
    self_id: str = "10000"
    nickname: str = "reference-end"
    host: str = "127.0.0.1"
    port: int = 0
    heartbeat_interval: float = 0.0
    """Seconds between heartbeats; 0 disables them (tests drive frames explicitly)."""

    _server: Server | None = None
    _ws: ServerConnection | None = None
    _connected: asyncio.Event = field(default_factory=asyncio.Event)
    _seq: int = 0
    sent_messages: list[_SentMessage] = field(default_factory=list)
    received_actions: list[dict[str, Any]] = field(default_factory=list)
    rejected_auth: int = 0
    _heartbeat_task: asyncio.Task[Any] | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if not self.token:
            raise ValueError("reference end requires a token")
        self._server = await serve(
            self._handle,
            self.host,
            self.port,
            max_size=contract.MAX_FRAME_BYTES,
            ping_interval=None,
        )
        sockets = list(self._server.sockets)
        self.port = sockets[0].getsockname()[1]
        if self.heartbeat_interval > 0:
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        logger.info("reference protocol end listening on %s", self.url)

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}{PROTOCOL_PATH}"

    async def wait_connected(self, timeout: float = 5.0) -> None:
        await asyncio.wait_for(self._connected.wait(), timeout=timeout)

    async def stop(self) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            self._heartbeat_task = None
        ws, self._ws = self._ws, None
        if ws is not None:
            await ws.close()
        server, self._server = self._server, None
        if server is not None:
            server.close()
            await server.wait_closed()
        self._connected.clear()

    async def _heartbeat_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval)
                await self.push_heartbeat()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("heartbeat stopped", exc_info=True)

    # ------------------------------------------------------------------- handshake
    def _authorised(self, header: str) -> bool:
        expected = f"Bearer {self.token}"
        # Constant time on the whole header: the token is the only credential this end
        # has, and a length-dependent compare is a timing oracle.
        return hmac.compare_digest(header.encode(), expected.encode())

    async def _handle(self, ws: ServerConnection) -> None:
        request = ws.request
        if request is None:
            # No request object means the upgrade did not come through HTTP the way
            # this server expects; fail closed instead of trusting an empty header.
            await ws.close(code=_CLOSE_UNAUTHORIZED, reason="no request")
            return
        if not self._authorised(request.headers.get("Authorization", "")):
            self.rejected_auth += 1
            await ws.close(code=_CLOSE_UNAUTHORIZED, reason="unauthorized")
            return
        if request.path != PROTOCOL_PATH:
            await ws.close(code=_CLOSE_UNAUTHORIZED, reason="wrong path")
            return
        if self._ws is not None:
            await ws.close(code=_CLOSE_BUSY, reason="already connected")
            return

        try:
            hello = contract.parse_hello(contract.parse_frame(await ws.recv()))
        except contract.ContractError as exc:
            await ws.send(
                json.dumps({"type": "error", "code": exc.code, "message": str(exc)[:200]})
            )
            await ws.close(code=_CLOSE_UNAUTHORIZED, reason=exc.code)
            return

        await ws.send(
            json.dumps(
                contract.build_hello_ok(
                    user_id=self.self_id,
                    nickname=self.nickname,
                    capabilities=frozenset(c.value for c in contract.WireCapability),
                )
            )
        )
        logger.info("reference end: client %s hello (v%d)", hello.client_name, hello.version)
        self._ws = ws
        self._connected.set()
        try:
            async for raw in ws:
                await self._on_frame(ws, raw)
        except Exception:
            logger.debug("reference end: client loop ended", exc_info=True)
        finally:
            if self._ws is ws:
                self._ws = None
            self._connected.clear()

    async def _on_frame(self, ws: ServerConnection, raw: str | bytes) -> None:
        try:
            payload = contract.parse_frame(raw)
        except contract.ContractError as exc:
            await ws.close(code=_CLOSE_UNAUTHORIZED, reason=exc.code)
            return
        if payload.get("type") != "action":
            await ws.close(code=_CLOSE_UNAUTHORIZED, reason="expected action")
            return
        try:
            action = contract.parse_action(payload)
        except contract.ContractError as exc:
            # A malformed action is answered, not fatal: the client can retry, and the
            # error is what a conformance report quotes.
            action_id = str(payload.get("id") or "")
            if action_id:
                await ws.send(json.dumps(contract.build_result(action_id, ok=False, code=exc.code, message=str(exc))))
            else:
                await ws.close(code=_CLOSE_UNAUTHORIZED, reason=exc.code)
            return
        self.received_actions.append({"action": action.action, "params": action.params})
        result = await self._dispatch(action)
        await ws.send(json.dumps(result))

    async def _dispatch(self, action: contract.Action) -> dict[str, Any]:
        try:
            if action.action == "send_message":
                return self._send_message(action)
            if action.action == "get_login_info":
                return contract.build_result(
                    action.id,
                    ok=True,
                    data={"user_id": self.self_id, "nickname": self.nickname},
                )
            if action.action == "get_group_info":
                group_id = _param_text(action.params, "group_id")
                return contract.build_result(
                    action.id,
                    ok=True,
                    data={"group_id": group_id, "name": "reference group", "member_count": 3},
                )
            if action.action == "get_group_member_info":
                group_id = _param_text(action.params, "group_id")
                user_id = _param_text(action.params, "user_id")
                return contract.build_result(
                    action.id,
                    ok=True,
                    data={"group_id": group_id, "user_id": user_id, "nickname": "member", "role": "member"},
                )
        except contract.ContractError as exc:
            return contract.build_result(action.id, ok=False, code=exc.code, message=str(exc))
        return contract.build_result(
            action.id, ok=False, code="unsupported_action", message=action.action
        )

    def _send_message(self, action: contract.Action) -> dict[str, Any]:
        params = action.params
        unknown = set(params) - {"scene", "target", "segments", "reply_to"}
        if unknown:
            raise contract.ContractError("bad_request", f"unknown send_message field(s): {sorted(unknown)}")
        scene = str(params.get("scene") or "")
        if scene not in ("group", "private"):
            raise contract.ContractError("bad_request", "scene must be group or private")
        target = str(params.get("target") or "").strip()
        if not target:
            raise contract.ContractError("bad_request", "target must not be empty")
        segments = contract.segments_to_wire(contract.segments_from_wire(params.get("segments")))
        message_id = f"ref-{len(self.sent_messages) + 1}"
        self.sent_messages.append(
            _SentMessage(
                scene=scene,
                target=target,
                segments=segments,
                reply_to=str(params.get("reply_to") or ""),
            )
        )
        return contract.build_result(action.id, ok=True, data={"message_id": message_id})

    # ---------------------------------------------------------------- event push
    async def _push(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise RuntimeError("no client is connected")
        await ws.send(json.dumps(payload))

    async def push_group_message(
        self,
        text: str,
        *,
        group_id: str = "123456",
        user_id: str = "20001",
        nickname: str = "tester",
        role: str = "member",
        message_id: str = "",
        mention_self: bool = False,
        segments: list[Any] | None = None,
    ) -> int:
        self._seq += 1
        payload = contract.build_message_event(
            self._seq,
            contract.ContractMessage(
                message_id=message_id or f"msg-{self._seq}",
                time=time.time(),
                scene="group",
                self_id=self.self_id,
                sender_id=user_id,
                sender_name=nickname,
                sender_role=role,
                group_id=group_id,
                group_name="reference group",
                segments=tuple(segments or []),
            ),
        )
        if segments is None:
            from soapbot.core.message import MessageSegment

            built = []
            if mention_self:
                built.append(MessageSegment.at(self.self_id))
            built.append(MessageSegment.text(text))
            payload["message"]["segments"] = contract.segments_to_wire(built)
        await self._push(payload)
        return self._seq

    async def push_private_message(
        self,
        text: str,
        *,
        user_id: str = "20001",
        nickname: str = "tester",
        message_id: str = "",
    ) -> int:
        self._seq += 1
        payload = contract.build_message_event(
            self._seq,
            contract.ContractMessage(
                message_id=message_id or f"msg-{self._seq}",
                time=time.time(),
                scene="private",
                self_id=self.self_id,
                sender_id=user_id,
                sender_name=nickname,
                segments=(),
            ),
        )
        from soapbot.core.message import MessageSegment

        payload["message"]["segments"] = contract.segments_to_wire(
            [MessageSegment.text(text)]
        )
        await self._push(payload)
        return self._seq

    async def push_heartbeat(self) -> int:
        self._seq += 1
        await self._push(
            contract.build_heartbeat(
                self._seq, self_id=self.self_id, nickname=self.nickname, time_value=time.time()
            )
        )
        return self._seq

    # ---------------------------------------------------------------- assertions
    def last_sent_text(self) -> str:
        return self.sent_messages[-1].text() if self.sent_messages else ""


def _param_text(params: dict[str, Any], name: str) -> str:
    value = str(params.get(name) or "").strip()
    if not value:
        raise contract.ContractError("bad_request", f"{name} must not be empty")
    return value


async def _serve_forever(end: ReferenceProtocolEnd) -> None:
    await end.start()
    print(f"listening on {end.url}")
    try:
        await asyncio.Event().wait()
    finally:
        await end.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a soapbot protocol v1 reference end.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6701)
    parser.add_argument(
        "--token",
        default=os.environ.get("SOAPBOT_PROTOCOL_TOKEN", ""),
        help="shared bearer token (or SOAPBOT_PROTOCOL_TOKEN)",
    )
    parser.add_argument("--self-id", default="10000")
    parser.add_argument("--nickname", default="reference-end")
    args = parser.parse_args(argv)
    if not args.token:
        print("--token (or SOAPBOT_PROTOCOL_TOKEN) is required", file=sys.stderr)
        return 2

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    end = ReferenceProtocolEnd(
        token=args.token,
        self_id=args.self_id,
        nickname=args.nickname,
        host=args.host,
        port=args.port,
    )
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve_forever(end))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
