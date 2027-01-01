"""Deployable soapbot.protocol v1 end, with a pluggable backend.

The contract (``docs/protocol-contract.md``) says what the wire looks like; this module
is the *server* half of it. It owns everything that is protocol, not platform:

* loopback listener, mandatory bearer token (constant-time), fixed ``/v1`` path;
* hello/hello_ok with version and capability negotiation;
* action parsing, validation and error mapping;
* event framing with a monotonic sequence and a single-client rule.

What it deliberately does **not** own is a QQ login. That is the backend: a subclass of
:class:`ProtocolBackend` that connects to whatever platform the operator trusts and calls
:meth:`ProtocolEndService.publish_message` for inbound events. This repository ships one
backend — :class:`soapbot.protocol.reference_end.ReferenceBackend`, an in-memory fake
used by tests and as a starting point — and no real login backend, because every
third-party personal-account protocol has either been retired or cannot be verified.

Running it:

    python -m soapbot.protocol.end_service --token "$SOAPBOT_PROTOCOL_TOKEN"

``--backend module:Class`` loads an operator-supplied backend. That import executes the
operator's code, which is the point of a skeleton — but it is also why the default is
the reference backend and why the unit runs with the sandbox directives in
``deploy/soapbot-protocol-end.service``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import importlib
import json
import logging
import os
import sys
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from soapbot.core import ws_auth
from soapbot.protocol import contract

logger = logging.getLogger(__name__)

PROTOCOL_PATH = "/v1"
_CLOSE_UNAUTHORIZED = 1008
_CLOSE_BUSY = 1013
#: A client that authenticated but never sends hello would otherwise hold the single
#: slot forever (a half-open TCP connection looks exactly like a slow peer).
_HELLO_TIMEOUT = 10.0
#: Transport keepalive. The contract's own heartbeat is end→client and says nothing about
#: whether the *client* is still there; with keepalive off, a peer that vanished behind a
#: proxy (no FIN delivered) kept the single slot until the kernel gave up on TCP — and the
#: bot's reconnects were all answered 1013 "already connected" in the meantime.
_PING_INTERVAL = 20.0
_PING_TIMEOUT = 20.0
#: How many recent actions the end keeps for diagnostics. The record used to grow for the
#: life of the process and hold every ``send_message`` body — base64 images and voice
#: included: message content retained in memory with no consumer reading it.
RECEIVED_ACTION_WINDOW = 64
#: Longest string kept in a recorded action; anything longer is replaced by a marker.
RECEIVED_ACTION_STRING = 128
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class ProtocolBackend(ABC):
    """What a platform integration must implement to sit behind the contract.

    The service hands the backend the validated arguments and expects a plain value
    back; raising :class:`contract.ContractError` maps to a machine-readable error
    result, and any other exception becomes ``internal`` without leaking its message
    to the peer.
    """

    #: Capability names advertised in ``hello_ok``. A backend that cannot send images
    #: should not list ``send.image``: the adapter degrades segments per capability.
    capabilities: frozenset[str] = frozenset(c.value for c in contract.WireCapability)

    async def start(self, end: ProtocolEndService) -> None:  # noqa: B027 - optional hook
        """Called once before the listener starts. Store ``end`` to publish events."""

    async def stop(self) -> None:  # noqa: B027 - optional hook
        """Called once after the listener stops."""

    @abstractmethod
    async def send_message(
        self,
        *,
        scene: str,
        target: str,
        segments: list[dict[str, Any]],
        reply_to: str,
    ) -> str:
        """Deliver one message; return the platform message id."""

    @abstractmethod
    async def get_login_info(self) -> dict[str, Any]:
        """Return ``{"user_id": ..., "nickname": ...}`` for the logged-in account."""

    @abstractmethod
    async def get_group_info(self, group_id: str) -> dict[str, Any]: ...

    @abstractmethod
    async def get_group_member_info(
        self, group_id: str, user_id: str
    ) -> dict[str, Any]: ...


@dataclass
class ProtocolEndService:
    """The protocol v1 server. Owns the socket; delegates platform work to ``backend``."""

    token: str
    backend: ProtocolBackend
    host: str = "127.0.0.1"
    port: int = 6701
    self_id: str = ""
    nickname: str = ""
    heartbeat_interval: float = 30.0
    """Seconds between heartbeats; 0 disables them (tests drive frames explicitly)."""

    _server: Server | None = None
    _ws: ServerConnection | None = None
    #: True from "this connection passed auth and is about to handshake" until it is
    #: either accepted (``_ws`` set) or gone. Claimed before the first ``await`` so two
    #: simultaneous clients cannot both see an empty slot and both complete hello.
    _claiming: bool = False
    _connected: asyncio.Event = field(default_factory=asyncio.Event)
    _seq: int = 0
    _heartbeat_task: asyncio.Task[Any] | None = None
    rejected_auth: int = 0
    received_actions: list[dict[str, Any]] = field(default_factory=list)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if not self.token:
            raise ValueError("protocol end requires a token")
        if self.host not in _LOOPBACK_HOSTS:
            # The end speaks plain ws:// and carries the token in a header. Binding a
            # routable address would put that token on the network in clear text, so
            # remote deployments must terminate TLS in front of a loopback end.
            raise ValueError(
                f"protocol end refuses non-loopback host {self.host!r}; keep 127.0.0.1 "
                "and expose it through a TLS proxy if soapbot runs on another machine"
            )
        await self.backend.start(self)
        try:
            self._server = await serve(
                self._handle,
                self.host,
                self.port,
                max_size=contract.MAX_FRAME_BYTES,
                ping_interval=_PING_INTERVAL,
                ping_timeout=_PING_TIMEOUT,
                # Header-only bearer, refused during the upgrade. The handler re-checks.
                process_request=lambda connection, request: ws_auth.reject_handshake(
                    connection, request, self.token, allow_query=False
                ),
            )
        except BaseException:
            # The backend already started (it may be holding a websocket, a task or a
            # socket of its own). A failed start that leaves it running orphans that
            # resource, and the caller has no way to reach it: `stop()` is only called
            # on a service that started. Undo the half-start before propagating.
            with contextlib.suppress(Exception):
                await self.backend.stop()
            raise
        sockets = list(self._server.sockets)
        self.port = sockets[0].getsockname()[1]
        if self.heartbeat_interval > 0:
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        logger.info("protocol end listening on %s", self.url)

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}{PROTOCOL_PATH}"

    async def wait_connected(self, timeout: float = 5.0) -> None:
        await asyncio.wait_for(self._connected.wait(), timeout=timeout)

    async def stop(self) -> None:
        task, self._heartbeat_task = self._heartbeat_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        ws, self._ws = self._ws, None
        if ws is not None:
            await ws.close()
        server, self._server = self._server, None
        if server is not None:
            server.close()
            await server.wait_closed()
        self._connected.clear()
        await self.backend.stop()

    async def _heartbeat_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval)
                if self._ws is None:
                    # No client: a heartbeat has nowhere to go. Skip rather than die —
                    # backends can run for hours between soapbot restarts.
                    continue
                try:
                    await self.publish_heartbeat()
                except Exception:
                    logger.debug("protocol end heartbeat skipped", exc_info=True)
        except asyncio.CancelledError:
            raise

    # ------------------------------------------------------------------- handshake
    async def _handle(self, ws: ServerConnection) -> None:
        request = ws.request
        if request is None:
            await ws.close(code=_CLOSE_UNAUTHORIZED, reason="no request")
            return
        header = request.headers.get("Authorization", "")
        expected = f"Bearer {self.token}"
        if not hmac.compare_digest(header.encode(), expected.encode()):
            self.rejected_auth += 1
            await ws.close(code=_CLOSE_UNAUTHORIZED, reason="unauthorized")
            return
        if request.path != PROTOCOL_PATH:
            await ws.close(code=_CLOSE_UNAUTHORIZED, reason="wrong path")
            return
        if self._ws is not None or self._claiming:
            await ws.close(code=_CLOSE_BUSY, reason="already connected")
            return
        # Claim the single slot before the first await: the check above must not be
        # separated from the claim by a handshake, or two near-simultaneous clients
        # both see an empty slot and both receive hello_ok.
        self._claiming = True
        try:
            try:
                raw_hello = await asyncio.wait_for(ws.recv(), timeout=_HELLO_TIMEOUT)
            except (TimeoutError, ConnectionClosed):
                # A client that authenticated and left (or stalled) before hello is not
                # an error worth a traceback; the slot is released by the finally below.
                return
            try:
                contract.parse_hello(contract.parse_frame(raw_hello))
            except contract.ContractError as exc:
                await ws.send(
                    json.dumps({"type": "error", "code": exc.code, "message": str(exc)[:200]})
                )
                await ws.close(code=_CLOSE_UNAUTHORIZED, reason=exc.code)
                return

            await ws.send(
                json.dumps(
                    contract.build_hello_ok(
                        user_id=self.self_id
                        or str((await self._login()).get("user_id", "")),
                        nickname=self.nickname,
                        capabilities=self.backend.capabilities,
                    )
                )
            )
            self._ws = ws
            self._connected.set()
            try:
                async for raw in ws:
                    if self._ws is not ws:
                        # The slot was released by a failed push or taken by a newer
                        # client; this connection must not drive backend actions any
                        # more even though its read loop has not noticed yet.
                        break
                    await self._on_frame(ws, raw)
            except Exception as exc:
                logger.info("protocol end: client disconnected reason=%s", type(exc).__name__)
            finally:
                # Conditional on still owning the slot: ``_push`` may already have
                # released it (and a newer client may have taken it). Clearing
                # unconditionally would wipe the new client's "connected" signal.
                if self._ws is ws:
                    self._ws = None
                    self._connected.clear()
        finally:
            self._claiming = False

    async def _login(self) -> dict[str, Any]:
        try:
            info = await self.backend.get_login_info()
        except Exception:
            return {}
        return info if isinstance(info, dict) else {}

    # -------------------------------------------------------------------- actions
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
            action_id = str(payload.get("id") or "")
            if action_id:
                await ws.send(
                    json.dumps(
                        contract.build_result(action_id, ok=False, code=exc.code, message=str(exc))
                    )
                )
            else:
                await ws.close(code=_CLOSE_UNAUTHORIZED, reason=exc.code)
            return
        self._record_action(action)
        result = await self._dispatch(action)
        await ws.send(json.dumps(result))

    def _record_action(self, action: contract.Action) -> None:
        """Keep a bounded, content-free trace of what the end was asked to do."""
        self.received_actions.append(
            {"action": action.action, "params": _compact(action.params)}
        )
        excess = len(self.received_actions) - RECEIVED_ACTION_WINDOW
        if excess > 0:
            del self.received_actions[:excess]

    async def _dispatch(self, action: contract.Action) -> dict[str, Any]:
        try:
            if action.action == "send_message":
                return await self._send_message(action)
            if action.action == "get_login_info":
                return contract.build_result(action.id, ok=True, data=await self.backend.get_login_info())
            if action.action == "get_group_info":
                group_id = _param_text(action.params, "group_id")
                return contract.build_result(
                    action.id, ok=True, data=await self.backend.get_group_info(group_id)
                )
            if action.action == "get_group_member_info":
                group_id = _param_text(action.params, "group_id")
                user_id = _param_text(action.params, "user_id")
                return contract.build_result(
                    action.id,
                    ok=True,
                    data=await self.backend.get_group_member_info(group_id, user_id),
                )
        except contract.ContractError as exc:
            return contract.build_result(action.id, ok=False, code=exc.code, message=str(exc))
        except NotImplementedError as exc:
            return contract.build_result(
                action.id,
                ok=False,
                code="unsupported_capability",
                message=str(exc) or action.action,
            )
        except Exception as exc:
            # No traceback and no exception text: a backend that puts message content
            # or a URL into its exception must not have it land in our log. The class
            # name is enough to tell "platform down" from "bug in backend".
            logger.error(
                "protocol end backend failed action=%s error=%s",
                action.action,
                type(exc).__name__,
            )
            return contract.build_result(
                action.id, ok=False, code="internal", message="backend failure", retryable=True
            )
        return contract.build_result(
            action.id, ok=False, code="unsupported_action", message=action.action
        )

    async def _send_message(self, action: contract.Action) -> dict[str, Any]:
        params = action.params
        unknown = set(params) - {"scene", "target", "segments", "reply_to"}
        if unknown:
            raise contract.ContractError("bad_request", f"unknown send_message field(s): {sorted(unknown)}")
        scene = str(params.get("scene") or "")
        if scene not in ("group", "private"):
            raise contract.ContractError("bad_request", "scene must be group or private")
        target = _param_text(params, "target")
        reply_to = _optional_id(params, "reply_to")
        # Round-trip through the contract parser so the backend receives segments that
        # are structurally valid, not merely whatever JSON the peer sent.
        segments = contract.segments_to_wire(contract.segments_from_wire(params.get("segments")))
        message_id = await self.backend.send_message(
            scene=scene,
            target=target,
            segments=segments,
            reply_to=reply_to,
        )
        if not isinstance(message_id, str) or not message_id:
            raise contract.ContractError("internal", "backend returned no message id")
        self._log_sent(scene, segments)
        return contract.build_result(action.id, ok=True, data={"message_id": message_id})

    def _log_sent(self, scene: str, segments: list[dict[str, Any]]) -> None:
        # Metadata only: the contract forbids message text (and media URLs) in logs;
        # target ids are PII as well, so the segment count is the useful signal.
        logger.info("protocol end sent scene=%s segments=%d", scene, len(segments))

    # --------------------------------------------------------------------- events
    async def publish_message(
        self,
        *,
        scene: str,
        sender_id: str,
        segments: list[dict[str, Any]] | None = None,
        group_id: str = "",
        group_name: str = "",
        sender_name: str = "",
        sender_card: str = "",
        sender_role: str = "member",
        message_id: str = "",
        time_value: float | None = None,
    ) -> int:
        """Publish one inbound message. Backends call this; tests call it directly."""
        self._seq += 1
        payload = contract.build_message_event(
            self._seq,
            contract.ContractMessage(
                message_id=message_id or f"m-{self._seq}",
                time=time.time() if time_value is None else time_value,
                scene=scene,
                self_id=self.self_id,
                sender_id=sender_id,
                sender_name=sender_name,
                sender_card=sender_card,
                sender_role=sender_role,
                group_id=group_id,
                group_name=group_name,
                segments=(),
            ),
        )
        if segments is not None:
            # Validated, then written into the frame the builder produced: the builder
            # takes MessageSegment objects, while backends speak the wire shape.
            payload["message"]["segments"] = contract.segments_to_wire(
                contract.segments_from_wire(segments)
            )
        await self._push(payload)
        return self._seq

    async def publish_heartbeat(self) -> int:
        self._seq += 1
        await self._push(
            contract.build_heartbeat(
                self._seq, self_id=self.self_id, nickname=self.nickname, time_value=time.time()
            )
        )
        return self._seq

    async def _push(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise RuntimeError("no client is connected")
        try:
            await ws.send(json.dumps(payload))
        except ConnectionClosed as exc:
            # The client loop has not noticed yet: it is parked in ``recv``, and a peer
            # that vanished without a FIN delivers nothing to a sender. Release the
            # slot here instead of at the price of one more failed heartbeat, and speak
            # the callers' language — ``ConnectionClosed`` is not a ``RuntimeError``, so
            # a bridge that caught only RuntimeError treated a dead client as a fatal
            # error and dropped its own connection to the platform.
            if self._ws is ws:
                self._ws = None
                self._connected.clear()
            raise RuntimeError("client is gone") from exc

    async def send_raw(self, payload: dict[str, Any]) -> None:
        """Send an already-built frame. Tests use this to drive malformed input."""
        await self._push(payload)


def _compact(value: Any) -> Any:
    """Copy an action's params without long strings: shape kept, content dropped."""
    if isinstance(value, str):
        if len(value) > RECEIVED_ACTION_STRING:
            return f"<{len(value)} chars omitted>"
        return value
    if isinstance(value, dict):
        return {str(key): _compact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_compact(item) for item in value]
    return value


def _param_text(params: dict[str, Any], name: str) -> str:
    return _bounded_param(params.get(name), name=name, required=True)


def _optional_id(params: dict[str, Any], name: str) -> str:
    return _bounded_param(params.get(name), name=name, required=False)


def _bounded_param(value: Any, *, name: str, required: bool) -> str:
    if value is None or value == "":
        if required:
            raise contract.ContractError("bad_request", f"{name} must not be empty")
        return ""
    if not isinstance(value, str):
        raise contract.ContractError("bad_request", f"{name} must be a string")
    text = value.strip()
    if not text and required:
        raise contract.ContractError("bad_request", f"{name} must not be empty")
    if len(text) > contract.MAX_ID_CHARS:
        # Same bound the contract puts on ids elsewhere; a 1 MiB "target" is not an id
        # and must not reach a backend that may paste it into a platform API.
        raise contract.ContractError(
            "bad_request", f"{name} exceeds {contract.MAX_ID_CHARS} characters"
        )
    return text


# -------------------------------------------------------------------------- CLI
def _load_backend(spec: str) -> ProtocolBackend:
    """``reference``, ``onebot11`` or ``module:Class``. The last executes operator code."""
    if spec in ("", "reference"):
        from soapbot.protocol.reference_end import ReferenceBackend

        return ReferenceBackend()
    if spec in ("onebot11", "onebot"):
        from soapbot.protocol.onebot_backend import OneBot11Backend

        return OneBot11Backend()
    module_name, _, class_name = spec.partition(":")
    if not module_name or not class_name:
        raise SystemExit(
            "--backend must be 'reference', 'onebot11' or 'module:Class'"
        )
    module = importlib.import_module(module_name)
    candidate = getattr(module, class_name, None)
    if candidate is None or not isinstance(candidate, type) or not issubclass(candidate, ProtocolBackend):
        raise SystemExit(f"--backend {spec!r} is not a ProtocolBackend subclass")
    backend: ProtocolBackend = candidate()
    return backend


async def _serve_forever(end: ProtocolEndService) -> None:
    await end.start()
    print(f"listening on {end.url}")
    try:
        await asyncio.Event().wait()
    finally:
        await end.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a soapbot.protocol v1 end.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6701)
    parser.add_argument(
        "--token",
        default=os.environ.get("SOAPBOT_PROTOCOL_TOKEN", ""),
        help="shared bearer token (or SOAPBOT_PROTOCOL_TOKEN)",
    )
    parser.add_argument(
        "--backend",
        default="reference",
        help=(
            "'reference' (in-memory demo), 'onebot11' (bridge to a local OneBot "
            "runtime) or 'module:ProtocolBackendSubclass'"
        ),
    )
    parser.add_argument("--self-id", default="")
    parser.add_argument("--nickname", default="")
    parser.add_argument("--heartbeat", type=float, default=30.0)
    args = parser.parse_args(argv)
    if not args.token:
        print("--token (or SOAPBOT_PROTOCOL_TOKEN) is required", file=sys.stderr)
        return 2

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    end = ProtocolEndService(
        token=args.token,
        backend=_load_backend(args.backend),
        host=args.host,
        port=args.port,
        self_id=args.self_id,
        nickname=args.nickname,
        heartbeat_interval=args.heartbeat,
    )
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve_forever(end))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
