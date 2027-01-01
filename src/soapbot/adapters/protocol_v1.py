"""Adapter for the soapbot protocol v1 (see ``docs/protocol-contract.md``).

The adapter is the *client* half of the contract: it dials a protocol end on
loopback, authenticates with a mandatory bearer token, completes a versioned
handshake, then turns contract events into ``IncomingMessage`` and contract actions
into deliveries.

Why this exists: every vendor protocol end this project used has been retired or
cleared upstream. A versioned contract makes the end replaceable — the adapter never
knows whether it is talking to a self-built end, a vetted bridge, or the reference
implementation used in tests.

Trust: a protocol end is the trust root for identities, exactly like the OneBot end
it replaces. What the contract adds is that the trust is *structural*: the token is
mandatory, the version is checked, the address is loopback by default, and events are
not emitted until the handshake succeeded.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
import uuid
from collections import deque
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import connect as ws_connect

from soapbot.core.adapter import (
    AccountInfo,
    Adapter,
    AdapterMeta,
    Capability,
    EventType,
)
from soapbot.core.message import (
    IncomingMessage,
    MessageReceipt,
    MessageScene,
    OutgoingMessage,
    Sender,
)
from soapbot.protocol import contract

logger = logging.getLogger(__name__)

_RECONNECT_BASE_S = 1.0
_RECONNECT_MAX_S = 30.0
_HANDSHAKE_TIMEOUT_S = 10.0
_ACTION_TIMEOUT_S = 20.0
#: No frame (event, heartbeat or reply) in this window means the socket is dead even
#: if the TCP handle still looks open.
_LIVENESS_WINDOW_S = 90.0
#: How many message ids the duplicate filter remembers. A protocol end that re-sends
#: a message after reconnect must not produce a second reply; unbounded memory is not
#: an option, so the window is generous but finite.
_DEDUP_WINDOW = 2048

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: Adapter capability → the wire capability an end must advertise before the adapter
#: sends that segment. ``hello_ok.capabilities`` is where the end says what it can do
#: ("absent means unsupported", ``docs/protocol-contract.md``); the adapter used to
#: parse the set and then send everything anyway, so an end without ``send.image``
#: answered ``unsupported_capability`` and the *whole* reply was lost where the image
#: should have become a text placeholder.
_CAPABILITY_TO_WIRE: dict[Capability, contract.WireCapability] = {
    Capability.IMAGE: contract.WireCapability.SEND_IMAGE,
    Capability.AT: contract.WireCapability.SEND_AT,
    Capability.REPLY: contract.WireCapability.SEND_REPLY,
    Capability.FACE: contract.WireCapability.SEND_FACE,
    Capability.RECORD: contract.WireCapability.SEND_RECORD,
    Capability.FILE: contract.WireCapability.SEND_FILE,
}


class ProtocolV1Adapter(Adapter):
    """Client for soapbot protocol v1."""

    meta = AdapterMeta(
        name="soapbot_protocol",
        display_name="soapbot protocol v1",
        protocol="soapbot/v1",
        docs_url="https://github.com/Soa4P/soapbot/blob/master/docs/protocol-contract.md",
        notes="Forward WebSocket to a protocol end; loopback and token by default.",
    )
    #: The segment types this adapter can carry. The end may advertise fewer; that is
    #: what ``capabilities`` on the wire is for, and ``degrade()`` covers the rest.
    capabilities = frozenset(
        {
            Capability.TEXT,
            Capability.IMAGE,
            Capability.AT,
            Capability.REPLY,
            Capability.FACE,
            Capability.RECORD,
            Capability.FILE,
        }
    )

    def __init__(
        self,
        *,
        account_id: str = "",
        ws_url: str = "",
        host: str = "127.0.0.1",
        port: int = 6701,
        access_token: str = "",
        reconnect: bool = True,
        allow_remote: bool = False,
    ) -> None:
        super().__init__()
        self.account_id = str(account_id)
        self.access_token = str(access_token or "").strip()
        if not self.access_token:
            # There is no loopback-is-enough mode on purpose: a tokenless end is a
            # found socket away from being anyone's.
            raise ValueError(
                "soapbot_protocol requires access_token; set it in adapters.yaml "
                "(env:... is preferred) — an unauthenticated protocol end is refused"
            )
        self._url = self._normalise_url(ws_url or f"ws://{host}:{port}")
        self._scheme, self._host = self._parse_url(self._url)
        if self._scheme not in ("ws", "wss"):
            raise ValueError("soapbot_protocol url must be ws:// or wss://")
        self._loopback = self._host in _LOOPBACK_HOSTS
        if not self._loopback:
            if not allow_remote:
                raise ValueError(
                    "soapbot_protocol url is not loopback; set allow_remote: true "
                    "explicitly (and prefer wss://) if the end runs on another host"
                )
            if self._scheme != "wss":
                raise ValueError(
                    "soapbot_protocol refuses cleartext ws:// to a remote host; "
                    "use wss:// so the token is not on the wire"
                )
        self.reconnect = bool(reconnect)

        self._ws: Any = None
        self._pending: dict[str, asyncio.Future[contract.ActionResult]] = {}
        self._send_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._reader_task: asyncio.Task[Any] | None = None
        self._closed = False
        self._seq = 0
        self._seen: deque[str] = deque(maxlen=_DEDUP_WINDOW)
        self._seen_set: set[str] = set()
        self._self_id = self.account_id
        self._nickname = ""
        self._end_capabilities: frozenset[str] = frozenset()
        self._transport_authenticated = False

    @staticmethod
    def _parse_url(url: str) -> tuple[str, str]:
        parts = urlsplit(url)
        return parts.scheme.lower(), (parts.hostname or "").lower().rstrip(".")

    @staticmethod
    def _normalise_url(url: str) -> str:
        """Pin the contract path and refuse URL-borne credentials.

        ``ws://host:port`` (the common config) expands to ``/v1``. A query string is
        refused rather than forwarded: query tokens end up in proxy logs, and the
        contract only defines ``Authorization: Bearer``.
        """
        parts = urlsplit(url)
        if parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError(
                "soapbot_protocol url must not carry a query, fragment or userinfo; "
                "put the token in access_token"
            )
        path = parts.path or "/v1"
        if path == "/":
            path = "/v1"
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self._closed = False
        try:
            await self._start_forward()
        except BaseException:
            self.health.online = False
            if self.reconnect:
                self._spawn_supervisor()
            raise
        if self.reconnect:
            self._spawn_supervisor()

    def _spawn_supervisor(self) -> None:
        task = asyncio.create_task(self._supervise_forward())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _start_forward(self) -> None:
        headers = {"Authorization": f"Bearer {self.access_token}"}
        self._ws = await ws_connect(
            self._url,
            additional_headers=headers,
            max_size=contract.MAX_FRAME_BYTES,
            open_timeout=_HANDSHAKE_TIMEOUT_S,
        )
        try:
            await self._handshake()
        except BaseException:
            await self._close_socket()
            raise
        self.health.online = True
        self.health.connected_at = time.time()
        self.health.last_seen_at = time.time()
        self.health.last_error = ""
        logger.info(
            "soapbot protocol connected url=%s account=%s end=%s",
            self._url,
            self.account_id,
            self._nickname or "?",
        )
        task = asyncio.create_task(self._reader_loop(self._ws))
        self._tasks.add(task)
        self._reader_task = task
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(self._forget_reader)

    def _forget_reader(self, task: asyncio.Task[Any]) -> None:
        if self._reader_task is task:
            self._reader_task = None

    async def _handshake(self) -> None:
        hello = contract.build_hello(capabilities=frozenset())
        await self._ws.send(json.dumps(hello))
        raw = await asyncio.wait_for(self._ws.recv(), timeout=_HANDSHAKE_TIMEOUT_S)
        payload = contract.parse_frame(raw)
        if payload.get("type") == "error":
            raise RuntimeError(f"protocol end refused the handshake: {payload.get('code')}")
        hello_ok = contract.parse_hello_ok(payload)
        # ``seq`` is the end's process-local counter, so a restarted end counts from 1
        # again. Measured against the last value seen on the *previous* connection, every
        # event was "not advancing" until the new end had counted that high — which, on
        # an idle link, the end's own heartbeat manages once per interval. The counter
        # therefore guards one connection only; a replay across reconnects is caught by
        # the persistent ``_seen`` window instead.
        self._seq = 0
        self._end_capabilities = hello_ok.capabilities
        self.health.extra["end_capabilities"] = sorted(self._end_capabilities)
        self._self_id = hello_ok.user_id or self.account_id
        self._nickname = hello_ok.nickname
        # The version was accepted and the end named itself; from here the connection
        # is the authenticated protocol surface. Anything before this point is not.
        self._transport_authenticated = True

    async def _supervise_forward(self) -> None:
        attempt = 0
        while not self._closed:
            try:
                if self._ws is None:
                    await self._start_forward()
                attempt = 0
                await self._wait_for_reader()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.health.last_error = f"{type(exc).__name__}: {exc}"[:200]
                logger.warning("soapbot protocol dial failed: %s", self.health.last_error)
            if self._closed:
                break
            attempt += 1
            self.health.reconnect_attempts += 1
            delay = min(
                _RECONNECT_MAX_S, _RECONNECT_BASE_S * (2 ** min(attempt - 1, 5))
            )
            # Jitter from the OS CSPRNG: the value is not a secret, but ``random`` is
            # the module scanners (rightly) flag in security-sensitive files, and the
            # cost of the stronger source is irrelevant at one call per retry.
            delay *= secrets.SystemRandom().uniform(0.5, 1.5)
            if attempt in (5, 20, 100):
                logger.warning(
                    "soapbot protocol still reconnecting after %d attempts (next in %.1fs)",
                    attempt,
                    delay,
                )
            await asyncio.sleep(delay)

    async def _wait_for_reader(self) -> None:
        """Wait for the reader; wake up periodically to check that frames still flow."""
        while not self._closed:
            reader = self._reader_task
            if reader is None:
                return
            try:
                await asyncio.wait_for(asyncio.shield(reader), timeout=_LIVENESS_WINDOW_S)
            except TimeoutError:
                silent_for = time.time() - (self.health.last_seen_at or 0)
                if silent_for >= _LIVENESS_WINDOW_S:
                    logger.warning(
                        "soapbot protocol silent for %.0fs; treating the socket as dead",
                        silent_for,
                    )
                    self.health.last_error = "protocol end silent; reconnecting"
                    await self._close_socket()
                    return
                continue
            # The reader finished on its own (peer closed, protocol violation, socket
            # error). Clearing the handle is what lets the supervisor dial again; without
            # it `_start_forward` is skipped because `_ws` is still set.
            await self._close_socket()
            return

    async def stop(self) -> None:
        self._closed = True
        await self.drain_handlers(timeout=3.0)
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            # CancelledError is a BaseException: awaiting a cancelled task with a
            # suppress(Exception) would re-raise it out of stop().
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._close_socket()
        self.health.online = False

    async def _close_socket(self) -> None:
        ws, self._ws = self._ws, None
        self._reader_task = None
        self._transport_authenticated = False
        self.health.online = False
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RuntimeError("connection closed"))
        self._pending.clear()
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    # -------------------------------------------------------------------- inbound
    async def _reader_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                self.health.last_seen_at = time.time()
                if isinstance(raw, bytes) and len(raw) > contract.MAX_FRAME_BYTES:
                    logger.warning("soapbot protocol frame exceeds the size limit")
                    await ws.close(code=1009)
                    return
                try:
                    payload = contract.parse_frame(raw)
                except contract.ContractError as exc:
                    logger.warning("soapbot protocol frame refused: %s", exc.code)
                    await ws.close(code=1008, reason=exc.code)
                    return
                try:
                    await self._dispatch(payload)
                except contract.ContractError as exc:
                    logger.warning("soapbot protocol payload refused: %s", exc.code)
                    await ws.close(code=1008, reason=exc.code)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.health.last_error = f"{type(exc).__name__}: {exc}"[:200]
            logger.warning("soapbot protocol reader stopped: %s", self.health.last_error)
        finally:
            self.health.online = False

    async def _dispatch(self, payload: dict[str, Any]) -> None:
        kind = payload.get("type")
        if kind == "result":
            action_id = str(payload.get("id") or "")
            future = self._pending.get(action_id)
            if future is None or future.done():
                logger.debug("soapbot protocol result for unknown action id")
                return
            future.set_result(contract.parse_result(payload, expected_id=action_id))
            return
        if kind != "event":
            raise contract.ContractError("bad_request", f"unexpected frame type {kind!r}")
        event = payload.get("event")
        if event == "heartbeat":
            contract.parse_heartbeat(payload)
            return
        if event == "message":
            seq, message = contract.parse_message_event(payload)
            if seq <= self._seq:
                # A reconnect may replay; a lower seq within one connection is a
                # protocol violation and must not re-enter the pipeline.
                logger.debug("soapbot protocol event seq did not advance; dropped")
                return
            self._seq = seq
            if message.message_id in self._seen_set:
                return
            if len(self._seen) == _DEDUP_WINDOW:
                self._seen_set.discard(self._seen[0])
            self._seen.append(message.message_id)
            self._seen_set.add(message.message_id)
            await self.emit(self._to_incoming(message))
            return
        raise contract.ContractError("bad_request", f"unexpected event {event!r}")

    def _to_incoming(self, message: contract.ContractMessage) -> IncomingMessage:
        scene = MessageScene.GROUP if message.scene == "group" else MessageScene.PRIVATE
        return IncomingMessage(
            adapter=self.meta.name,
            message_id=message.message_id,
            scene=scene,
            sender=Sender(
                user_id=message.sender_id,
                nickname=message.sender_name,
                card=message.sender_card,
                role=message.sender_role,
            ),
            segments=list(message.segments),
            group_id=message.group_id,
            group_name=message.group_name,
            self_id=message.self_id or self._self_id,
            timestamp=message.time or time.time(),
            raw={"protocol": contract.PROTOCOL_NAME},
            event_type=EventType.MESSAGE,
            # Set explicitly, never by default: the default exists for in-process
            # construction only, and a network peer must not inherit it.
            transport_authenticated=self._transport_authenticated and self.health.online,
        )

    # ------------------------------------------------------------------- outbound
    def _end_supports(self, cap: Capability) -> bool:
        """Whether the connected end can carry ``cap`` right now.

        The class-level ``capabilities`` is what this adapter can render on a complete
        end; the end's ``hello_ok`` narrows it. Text is never narrowed: it is the one
        segment the contract requires every end to carry, and degrading it would leave
        nothing to send.
        """
        wire = _CAPABILITY_TO_WIRE.get(cap)
        if wire is None:
            return cap in self.capabilities
        return wire.value in self._end_capabilities

    def _end_advertises(self, action: str) -> bool:
        """Whether the end declared the capability ``action`` is gated on.

        An action with no capability mapping is treated as not advertised: the gate is
        for the few optional actions above, and an unmapped future one should be refused
        until someone decides which capability covers it.
        """
        wire = contract.wire_action_capability(action)
        return bool(wire) and wire in self._end_capabilities

    async def _call(
        self, action: str, params: dict[str, Any], *, timeout: float = _ACTION_TIMEOUT_S
    ) -> contract.ActionResult:
        ws = self._ws
        if ws is None:
            raise RuntimeError("protocol end is not connected")
        action_id = uuid.uuid4().hex
        future: asyncio.Future[contract.ActionResult] = asyncio.get_running_loop().create_future()
        self._pending[action_id] = future
        try:
            async with self._send_lock:
                await ws.send(json.dumps(contract.build_action(action_id, action, params)))
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(action_id, None)

    async def send(self, message: OutgoingMessage) -> MessageReceipt:
        # Degraded against what *this end* advertised, not against the adapter's own
        # full set: an image sent to an end without ``send.image`` is refused as a whole
        # frame, whereas degraded here it arrives as its text placeholder.
        segments = self.degrade(message.segments, supported=self._end_supports)
        try:
            wire = contract.segments_to_wire(segments)
        except contract.ContractError as exc:
            return MessageReceipt(ok=False, error=f"{exc.code}: {exc}")
        params: dict[str, Any] = {
            "scene": "group" if message.scene is MessageScene.GROUP else "private",
            "target": message.target_id,
            "segments": wire,
        }
        if message.reply_to and self._end_supports(Capability.REPLY):
            params["reply_to"] = message.reply_to
        try:
            result = await self._call("send_message", params)
        except Exception as exc:
            return MessageReceipt(ok=False, error=f"{type(exc).__name__}: {exc}")
        if not result.ok:
            return MessageReceipt(ok=False, error=f"{result.code}: {result.message}"[:200])
        message_id = str(result.data.get("message_id") or "")
        return MessageReceipt(ok=bool(message_id), message_id=message_id)

    async def get_self(self) -> AccountInfo:
        # An end that did not declare ``action.get_login_info`` would answer
        # ``unsupported_capability``; the handshake already named the account, so the
        # call is skipped rather than attempted and swallowed.
        if (
            not self._nickname
            and self._ws is not None
            and self._end_advertises("get_login_info")
        ):
            try:
                result = await self._call("get_login_info", {})
            except Exception:
                result = None
            if result is not None and result.ok:
                self._self_id = str(result.data.get("user_id") or self._self_id)
                self._nickname = str(result.data.get("nickname") or "")
        return AccountInfo(
            self_id=self._self_id or self.account_id,
            nickname=self._nickname,
            adapter=self.meta.name,
        )

