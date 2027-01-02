"""OneBot v11 adapter.

Two connection modes, both supported:

* **Forward (client)**: soapbot dials the protocol implementation
  (NapCat / Lagrange) at ``ws://host:port`` and consumes its event stream.
* **Reverse (server)**: soapbot listens and the protocol implementation dials
  us. This is the recommended mode behind NAT.

Design constraints:
- We implement the *protocol client* only. No QQ protocol reverse engineering.
- OneBot v11 message arrays are mapped to ``MessageSegment``; anything we do not
  understand degrades to plain text rather than raising.
- API calls are correlated by ``echo`` so concurrent sends cannot cross wires.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
import uuid
from secrets import SystemRandom
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve as ws_serve

from soapbot.core import ws_auth
from soapbot.core.adapter import Adapter, AdapterMeta, Capability
from soapbot.core.jsonguard import JsonTooDeepError, check_depth
from soapbot.core.message import (
    EventType,
    IncomingMessage,
    MessageReceipt,
    MessageScene,
    MessageSegment,
    OutgoingMessage,
    SegmentType,
    Sender,
)

logger = logging.getLogger(__name__)


def _log_url(url: str) -> str:
    """The URL minus the parts that can carry a credential.

    OneBot implementations commonly take ``?access_token=`` (or userinfo) in the
    WebSocket URL. Logging the address as configured wrote that token into the info
    log on every reconnect — and so into the panel's log ring, where the general
    redactor does not recognise an ``access_token=`` query parameter.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        netloc = f"[{host}]" if ":" in host else host
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return "?"


def _timestamp(raw: Any) -> float:
    """``time`` as a float, or now. An odd ``time`` on one frame is not worth the reader."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return time.time()
    return value if math.isfinite(value) else time.time()

#: First reconnect delay, doubled per failed attempt up to ``_RECONNECT_MAX_S``.
#:
#: One second is short enough that a NapCat restart is invisible to the group, and the
#: cap keeps a protocol side that is down for an hour from being hammered.
_RECONNECT_BASE_S = 1.0
_RECONNECT_MAX_S = 30.0
#: Reconnect backoff jitter. Not a secret, but SystemRandom keeps every source of
#: randomness in the package cryptographically strong so a static gate has one answer.
_JITTER = SystemRandom()

#: How long a socket may be silent before it is probed, in seconds.
#:
#: A group that is talking produces frames constantly, so this only elapses on a quiet
#: group or a dead socket — which is the distinction that matters. Thirty seconds is
#: short enough that a dropped connection is noticed while the conversation is still
#: live, and long enough that a quiet group is not probed needlessly.
_LIVENESS_WINDOW_S = 30.0

_CAPABILITIES = frozenset(
    {
        Capability.TEXT,
        Capability.IMAGE,
        Capability.AT,
        Capability.REPLY,
        Capability.FACE,
        Capability.RECORD,
        Capability.VIDEO,
        Capability.FILE,
        Capability.FORWARD,
        Capability.RECALL,
        Capability.MUTE,
        Capability.KICK,
        Capability.GROUP_LIST,
        # OneBot has no rate limit of its own beyond the reported 5 msg/s, and each
        # send is an ordinary message, so sentence-by-sentence delivery is safe here.
        Capability.PROGRESSIVE,
    }
)

_SEG_TYPE_MAP = {
    "text": SegmentType.TEXT,
    "image": SegmentType.IMAGE,
    "at": SegmentType.AT,
    "reply": SegmentType.REPLY,
    "face": SegmentType.FACE,
    "record": SegmentType.RECORD,
    "video": SegmentType.VIDEO,
    "file": SegmentType.FILE,
    "forward": SegmentType.FORWARD,
}


def parse_message_array(raw: Any) -> list[MessageSegment]:
    """Convert a OneBot message array (or CQ string) into segments."""
    segments: list[MessageSegment] = []

    if isinstance(raw, str):
        # Protocol implementations may return a CQ-code string. We do not parse
        # CQ codes exhaustively; text passes through so nothing is lost.
        if raw:
            segments.append(MessageSegment.text(raw))
        return segments

    if not isinstance(raw, list):
        return segments

    for item in raw:
        if not isinstance(item, dict):
            continue
        raw_type = str(item.get("type", ""))
        data = item.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        seg_type = _SEG_TYPE_MAP.get(raw_type)
        if seg_type is None:
            text = data.get("text")
            if text:
                segments.append(MessageSegment.text(str(text)))
            continue
        segments.append(MessageSegment(seg_type, dict(data)))
    return segments


def segments_to_message_array(segments: list[MessageSegment]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for seg in segments:
        out.append({"type": str(seg.type), "data": dict(seg.data)})
    return out


class OneBot11Adapter(Adapter):
    meta = AdapterMeta(
        name="onebot11",
        display_name="OneBot v11",
        protocol="OneBot v11",
        docs_url="https://github.com/botuniverse/onebot-11",
        notes="需自备协议端（NapCat / Lagrange）。个人号有封号风险。",
    )
    capabilities = _CAPABILITIES

    def __init__(
        self,
        *,
        account_id: str,
        mode: str = "forward",
        ws_url: str = "",
        host: str = "127.0.0.1",
        port: int = 6700,
        access_token: str = "",
        reconnect: bool = True,
        allow_unauthenticated_reverse: bool = False,
        allow_query_token: bool = False,
    ) -> None:
        super().__init__()
        self.account_id = account_id
        self.mode = mode
        self.ws_url = ws_url
        self.host = host
        self.port = port
        self.access_token = access_token
        self.reconnect = reconnect
        self.allow_unauthenticated_reverse = allow_unauthenticated_reverse
        #: Off by default: query strings end up in proxy logs and history. Reverse-mode
        #: OneBot implementations that cannot set a header can be admitted by opting in.
        self.allow_query_token = allow_query_token

        self._ws: Any = None
        self._reader_task: asyncio.Task[Any] | None = None
        """The live reader, tracked apart from ``_tasks`` so the supervisor cannot wait
        on itself — it is a member of that set too."""
        self._url = ws_url or f"ws://{host}:{port}"
        """Resolved forward URL. Kept so the supervisor reconnects to the same place."""
        self._server: Any = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._send_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._self_info = {"user_id": account_id, "nickname": ""}
        # S-MSG-03: a token is what authenticates a transport — direction does not.
        # A forward connection without a token used to be marked authenticated, so a
        # MITM (or a hijacked protocol end) could forge user_id/owner actions. Loopback
        # stays trusted without a token: the pipe never leaves the machine.
        #
        # That exemption is for the forward pipe only. In reverse mode ``_url`` is the
        # *listen* address, so testing it for loopback trusted every connection on the
        # default bind — while ``_start_reverse`` and its startup warning promise that a
        # tokenless listener marks its events unauthenticated and the guard refuses them.
        self._transport_authenticated = bool(access_token) or (
            mode == "forward" and self._ws_host_loopback()
        )
        """Trusted only with a token, or on a loopback pipe the adapter dialed itself."""

    def _ws_host_loopback(self) -> bool:
        from urllib.parse import urlparse

        try:
            return (urlparse(self._url).hostname or "") in ("127.0.0.1", "localhost", "::1")
        except ValueError:
            return False

    # ------------------------------------------------------------------ lifecycle
    def _spawn_supervisor(self) -> None:
        """Start the reconnect loop and keep a strong reference to its task."""
        task = asyncio.create_task(self._supervise_forward())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def start(self) -> None:
        self._closed = False
        if self.mode == "reverse":
            await self._start_reverse()
            return
        # Forward mode is supervised: the first connect is awaited so a bad URL or a
        # refused port still fails startup loudly, then the supervisor owns the
        # connection for the rest of the adapter's life.
        #
        # The supervisor must exist on the FAILURE path too. It used to be created only
        # after a successful dial, so a bot that booted while the protocol end was down
        # never acquired one: startup raised, ``runtime.start`` logged "adapter start
        # failed", and the adapter then sat offline for ever — even after NapCat came
        # back. Recovering required a human to restart the bot, which is what made a
        # protocol-side outage look like "the bot randomly dies". Spawn before
        # re-raising: at that point ``_ws`` is None and the supervisor will dial again.
        try:
            await self._start_forward()
        except BaseException:
            self.health.online = False
            if self.reconnect:
                self._spawn_supervisor()
            raise
        if self.reconnect:
            self._spawn_supervisor()

    async def _start_forward(self) -> None:
        url = self._url
        headers = {}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        self._ws = await ws_connect(url, additional_headers=headers, max_size=16 * 1024 * 1024)
        self.health.online = True
        self.health.connected_at = time.time()
        self.health.last_seen_at = time.time()
        self.health.last_error = ""
        logger.info(
            "onebot11 forward connected url=%s account=%s", _log_url(url), self.account_id
        )
        task = asyncio.create_task(self._reader_loop(self._ws))
        self._tasks.add(task)
        # Tracked separately from ``_tasks``: the handler set also holds the supervisor,
        # and a supervisor that waits on "any pending task" would wait on itself.
        self._reader_task = task
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(self._forget_reader)
        await self._refresh_self_info()

    def _forget_reader(self, task: asyncio.Task[Any]) -> None:
        if self._reader_task is task:
            self._reader_task = None

    async def _supervise_forward(self) -> None:
        """Keep the forward connection up for as long as the adapter is meant to run.

        ``reconnect=True`` was accepted by the constructor and **never read**. The
        reader loop set ``online = False`` and returned, so the first dropped socket —
        a NapCat restart, a network blip, a laptop sleeping — left the bot permanently
        offline with no log line saying so. That is the "适配器和 QQ 又掉了" the
        operator kept reporting: not a flaky connection, a connection with no second
        attempt.

        Backoff is exponential with a cap and jitter. The jitter matters: a protocol
        side that restarts and a bot that retries on a fixed interval will keep meeting
        at the same phase, and the retry storm is what gets an account rate-limited.
        """
        attempt = 0
        while not self._closed:
            try:
                # ``start()`` already dialled once so a bad URL fails startup loudly.
                # Dialling again here would open a *second* socket to the same peer and
                # orphan the first reader — two connections, one of them invisible.
                if self._ws is None:
                    await self._start_forward()
                attempt = 0
                # ``_start_forward`` returns as soon as the reader task is scheduled;
                # wait for it to finish so a dropped socket is noticed here.
                await self._wait_for_reader()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.health.online = False
                self.health.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "onebot11 forward connect failed account=%s attempt=%d err=%s",
                    self.account_id,
                    attempt + 1,
                    exc,
                )
            if self._closed or not self.reconnect:
                break
            attempt += 1
            self.health.reconnect_attempts += 1
            delay = min(_RECONNECT_MAX_S, _RECONNECT_BASE_S * (2 ** (attempt - 1)))
            delay *= 0.5 + _JITTER.random()  # jitter: half to one-and-a-half
            self.health.last_error = f"reconnecting in {delay:.1f}s (attempt {attempt})"
            logger.info(
                "onebot11 reconnecting account=%s in %.1fs (attempt %d)",
                self.account_id,
                delay,
                attempt,
            )
            # A thousand identical "WinError 1225" WARNINGs are not a diagnosis. On
            # the real outage the operator saw 1025 of them and no indication that the
            # protocol end had been killed and QQ needed a fresh login. Escalate at a
            # few thresholds with the two concrete things worth checking, then stay
            # quiet apart from occasional reminders.
            if attempt in (5, 20, 100) or (attempt >= 200 and attempt % 500 == 0):
                logger.error(
                    "onebot11 protocol end still unreachable after %d attempts; "
                    "check NapCat is running and QQ is logged in (WebUI on :6099), "
                    "and that its scheduled task has ExecutionTimeLimit=PT0S. last=%s",
                    attempt,
                    self.health.last_error,
                )
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise

    async def _wait_for_reader(self) -> None:
        """Block until the current reader task ends, or the adapter is closed.

        Also runs the liveness probe. Waiting only on the reader is not enough: a
        half-open socket never ends the reader — ``async for raw in ws`` simply never
        yields again — so the bot sits here forever believing it is connected. That is
        precisely the seventeen-hour outage this file's supervisor exists to prevent,
        and a reader that never returns would have survived the first fix.
        """
        task = self._reader_task
        if task is None or task.done():
            # The reader already ended (a socket that died before this was called).
            # The handle must still be cleared, or the supervisor sees a live ``_ws``,
            # skips the dial and spins here forever without ever reconnecting.
            await self._drop_socket()
            return

        reader = asyncio.create_task(asyncio.wait({task}, return_when=asyncio.FIRST_COMPLETED))
        try:
            while not self._closed:
                # Wake up at least as often as the liveness window, so a silent socket
                # is noticed within one interval rather than at the next message.
                done, _pending = await asyncio.wait({reader}, timeout=_LIVENESS_WINDOW_S)
                if reader in done:
                    break
                if await self._probe_alive():
                    continue
                logger.warning(
                    "onebot11 liveness probe failed account=%s — treating the socket as "
                    "dead and reconnecting",
                    self.account_id,
                )
                break
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader

        # The socket is gone either way.
        await self._drop_socket()

    async def _drop_socket(self) -> None:
        """Close the current socket and clear the handle so a dial is attempted again."""
        ws = self._ws
        self._ws = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    async def _probe_alive(self) -> bool:
        """One cheap round trip. ``get_status`` is the least invasive OneBot API there is.

        A real API call rather than a websocket ping: NapCat can answer pings at the
        transport layer while its QQ session is gone, and a bot that reports healthy
        while its account is logged out is the same false green light as not probing.
        """
        try:
            await self._call("get_status", {}, timeout=10.0)
        except Exception as exc:
            self.health.last_error = f"liveness: {type(exc).__name__}: {exc}"
            self.health.online = False
            return False
        self.health.last_seen_at = time.time()
        self.health.online = True
        return True

    async def _start_reverse(self) -> None:
        """Listen for a reverse-WS client and *authenticate it before trusting it*.

        SECURITY — this was the single most dangerous hole in the system:

        A reverse listener that accepts any client lets an arbitrary network peer
        speak the OneBot protocol directly. Such a peer can fabricate a message
        with ``role="owner"``, ``user_id`` of the real operator, or a group id that
        is on the allow-list, and the bot would then run the full pipeline on it.
        Every downstream control — whitelist, roles, memory scope — assumes the
        transport told the truth about *who* sent what. If the transport is open,
        all of those controls are advisory only.

        So the client must present ``Authorization: Bearer <access_token>`` (or
        ``?access_token=`` as OneBot implementations commonly send it). With no
        token configured the listener refuses to start unless the operator has
        explicitly opted in via ``allow_unauthenticated_reverse`` — and even then
        events are marked ``transport_authenticated=False`` so the guard stage
        refuses to grant them any permission.
        """
        if not self.access_token and not self.allow_unauthenticated_reverse:
            raise RuntimeError(
                "反向 WebSocket 拒绝以无鉴权模式启动：请设置 access_token（推荐），"
                "或显式设置 allow_unauthenticated_reverse=True 并自行确保网络隔离。"
                "开放的反向端口等于把整个流水线暴露给任意网络对端。"
            )
        if not self.access_token:
            logger.warning(
                "onebot11 reverse listener starting WITHOUT authentication; "
                "events will be treated as unauthenticated and denied by the guard stage"
            )

        async def handler(ws: Any) -> None:
            if not self._client_authorized(ws):
                logger.warning(
                    "onebot11 reverse connection rejected: missing/invalid access token "
                    "peer=%s",
                    getattr(ws, "remote_address", "?"),
                )
                await ws.close(code=1008, reason="unauthorized")
                return

            if self._ws is not None and not self._closed:
                # A second live client would race on self._ws and interleave API
                # responses. Only one protocol implementation may be attached.
                logger.warning("onebot11 reverse: rejecting second concurrent client")
                await ws.close(code=1013, reason="already connected")
                return

            logger.info("onebot11 reverse client connected account=%s", self.account_id)
            self._ws = ws
            self.health.online = True
            self.health.connected_at = time.time()
            self.health.last_error = ""
            reader_task = asyncio.create_task(self._reader_loop(ws))
            self._reader_task = reader_task
            self._tasks.add(reader_task)
            reader_task.add_done_callback(self._tasks.discard)
            reader_task.add_done_callback(self._forget_reader)
            try:
                await self._refresh_self_info()
                # Same liveness contract as the forward supervisor: a reverse socket
                # can be half-open too (NapCat's WS stays up while the QQ session is
                # logged out), and websockets' own ping/pong would still answer. Each
                # liveness window issues one get_status while the socket stays quiet;
                # on failure the socket is closed so the runtime dials again.
                while not self._closed and not reader_task.done():
                    await asyncio.wait({reader_task}, timeout=_LIVENESS_WINDOW_S)
                    if reader_task.done():
                        break
                    if not await self._probe_alive():
                        logger.warning(
                            "onebot11 reverse liveness probe failed account=%s — "
                            "closing silent socket",
                            self.account_id,
                        )
                        # Release the slot before the close handshake starts: waiting
                        # for the peer to acknowledge would otherwise reject the
                        # runtime's immediate reconnect with 1013.
                        if self._ws is ws:
                            self._ws = None
                        with contextlib.suppress(Exception):
                            await ws.close()
                        break
            finally:
                if not reader_task.done():
                    # Let the reader end on its own after the socket closed so a
                    # message already being dispatched is not cancelled mid-emit;
                    # only cancel if it does not stop within a bounded grace.
                    await asyncio.wait({reader_task}, timeout=1.0)
                if not reader_task.done():
                    reader_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await reader_task
                # S-MSG-09: without this the slot kept pointing at a closed socket, so
                # the *next* reconnect was refused with 1013 "already connected" and the
                # adapter stayed dead until the process restarted — a plain protocol-end
                # restart was enough to trigger it. Only clear our own socket: a newer
                # client may already have taken the slot. ``online`` is guarded the same
                # way: a newer client accepted during the slot-release window must not
                # be marked offline by this obsolete handler's unwind.
                if self._ws is ws:
                    self._ws = None
                    self.health.online = False
                elif self._ws is None:
                    self.health.online = False

        self._server = await ws_serve(
            handler,
            self.host,
            self.port,
            max_size=16 * 1024 * 1024,
            # Refuse the upgrade itself when a token is configured; the handler check
            # below stays as defence in depth. No token means the explicit
            # unauthenticated opt-in path, which must not be rejected here.
            process_request=(
                lambda connection, request: ws_auth.reject_handshake(
                    connection, request, self.access_token,
                    allow_query=self.allow_query_token,
                )
                if self.access_token
                else None
            ),
        )
        logger.info("onebot11 reverse listening on %s:%s", self.host, self.port)

    def _client_authorized(self, ws: Any) -> bool:
        """Shared header/query check; the handler re-runs it after the upgrade."""
        if not self.access_token:
            return self.allow_unauthenticated_reverse
        request = getattr(ws, "request", None)
        headers = getattr(request, "headers", None) if request is not None else None
        path = str(getattr(request, "path", "") or "") if request is not None else ""
        allowed, _reason = ws_auth.request_authorized(
            headers, path, self.access_token, allow_query=self.allow_query_token
        )
        return allowed

    async def stop(self) -> None:
        self._closed = True
        # Let in-flight pipelines finish before tearing down the socket: a
        # half-finished reply would otherwise be dropped silently.
        await self.drain_handlers(timeout=3.0)
        self._reader_task = None
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
            self._ws = None
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        self.health.online = False
        logger.info("onebot11 stopped account=%s", self.account_id)

    # ------------------------------------------------------------------ io
    async def _reader_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                # Any frame is proof of life; the liveness probe only has to cover the
                # quiet stretches.
                self.health.last_seen_at = time.time()
                try:
                    # Depth first: ``json.loads`` raises RecursionError — not a
                    # ValueError — on a few thousand nested brackets, and that would
                    # end this reader like any other error below.
                    check_depth(raw)
                    payload = json.loads(raw)
                except JsonTooDeepError:
                    logger.warning("onebot11 over-deep frame dropped")
                    continue
                except ValueError:
                    # Covers JSONDecodeError and a frame that is not valid UTF-8.
                    logger.warning("onebot11 non-json frame dropped")
                    continue
                if not isinstance(payload, dict):
                    # ``null``, ``[]`` or a bare scalar used to reach ``payload.get`` and
                    # end the reader with an AttributeError, so one malformed frame cost
                    # a reconnect (reverse: a fresh dial from the protocol side).
                    logger.warning("onebot11 non-object frame dropped")
                    continue
                await self._dispatch(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.health.last_error = str(exc)
            self.health.online = False
            logger.warning("onebot11 reader ended account=%s err=%s", self.account_id, exc)
        finally:
            # Only report offline for our own socket (or an empty slot): an obsolete
            # reader exiting during a reverse handover must not mark the new socket
            # offline.
            if self._ws is ws or self._ws is None:
                self.health.online = False

    async def _dispatch(self, payload: dict[str, Any]) -> None:
        # API responses carry ``echo``; events carry ``post_type``.
        echo = payload.get("echo")
        if echo is not None and echo in self._pending:
            fut = self._pending.pop(echo)
            if not fut.done():
                fut.set_result(payload)
            return

        post_type = payload.get("post_type")
        if post_type == "meta_event":
            meta_type = payload.get("meta_event_type")
            if meta_type == "lifecycle" and payload.get("sub_type") == "connect":
                await self._refresh_self_info()
            return
        if post_type == "notice":
            notice = self._to_notice(payload)
            if notice is not None:
                await self.emit(notice)
            return
        if post_type != "message":
            return

        event = self._to_incoming(payload)
        if event is not None:
            await self.emit(event)

    def _to_notice(self, payload: dict[str, Any]) -> IncomingMessage | None:
        """Translate a OneBot ``notice`` post into the shared event model.

        Previously every notice was discarded by ``if post_type != "message":
        return``. That single line meant a plugin declaring the ``notice``
        capability could register ``ctx.on_notice`` and never be called: the
        adapter never produced a notice, the adapter base never forwarded one, and
        ``PluginManager.on_notice`` had no caller. Three independent breaks, each
        invisible because the other two also failed.

        Scope: group notices only. A OneBot notice also covers friend recalls and
        private file uploads; those name a user rather than a group, and the plugin
        API's ``CallerContext`` is built around a session that a group notice can
        describe unambiguously. Refusing the rest keeps "who is in this session"
        answerable instead of guessed.
        """
        notice_type = str(payload.get("notice_type", ""))
        group_id = str(payload.get("group_id", "") or "")
        if not group_id:
            return None

        user_id = str(payload.get("user_id", "") or "")
        operator_id = str(payload.get("operator_id", "") or "")
        target_id = str(payload.get("target_id", "") or "")

        # ``notice`` is what a plugin hook receives: a flat, JSON-safe dict with a
        # stable key set. The raw payload stays on ``.raw`` but is not the contract,
        # so a protocol quirk cannot silently change what plugins see.
        notice: dict[str, Any] = {
            "type": notice_type,
            "sub_type": str(payload.get("sub_type", "") or ""),
            "group_id": group_id,
            "user_id": user_id,
            "operator_id": operator_id,
            "target_id": target_id,
            "adapter": self.meta.name,
            "self_id": str(payload.get("self_id", self.account_id)),
        }
        if notice_type == "group_upload":
            raw_file = payload.get("file")
            notice["file_name"] = str(raw_file.get("name", "")) if isinstance(raw_file, dict) else ""

        return IncomingMessage(
            adapter=self.meta.name,
            # Notices have no message id; using one would collide with the real
            # message table and make reply-quoting point at nothing.
            message_id="",
            scene=MessageScene.GROUP,
            sender=Sender(user_id=user_id or operator_id),
            segments=[],
            group_id=group_id,
            self_id=str(payload.get("self_id", self.account_id)),
            timestamp=_timestamp(payload.get("time")),
            raw={"payload": payload, "notice": notice},
            event_type=EventType.NOTICE,
            transport_authenticated=self._transport_authenticated,
        )

    def _to_incoming(self, payload: dict[str, Any]) -> IncomingMessage | None:
        message_type = payload.get("message_type")
        # Type-checked rather than trusted: ``sender`` and ``time`` come off the wire,
        # and a list or a string where an object was expected used to escape as an
        # AttributeError/ValueError from inside the reader loop.
        sender_raw = payload.get("sender")
        sender_raw = sender_raw if isinstance(sender_raw, dict) else {}
        user_id = str(payload.get("user_id", ""))
        sender = Sender(
            user_id=user_id,
            nickname=str(sender_raw.get("nickname", "")),
            card=str(sender_raw.get("card", "")),
            role=str(sender_raw.get("role", "member")),
        )

        if message_type == "group":
            scene = MessageScene.GROUP
        elif message_type == "private":
            scene = MessageScene.PRIVATE
        else:
            return None  # guild/channel messages are out of scope by design

        return IncomingMessage(
            adapter=self.meta.name,
            message_id=str(payload.get("message_id", "")),
            scene=scene,
            sender=sender,
            segments=parse_message_array(payload.get("message")),
            group_id=str(payload.get("group_id", "")),
            group_name=str(sender_raw.get("group_name", "")),
            self_id=str(payload.get("self_id", self.account_id)),
            timestamp=_timestamp(payload.get("time")),
            raw=payload,
            event_type=EventType.MESSAGE,
            transport_authenticated=self._transport_authenticated,
        )

    async def _call(self, action: str, params: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        if self._ws is None:
            raise RuntimeError("onebot11 not connected")
        echo = uuid.uuid4().hex
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        try:
            async with self._send_lock:
                await self._ws.send(json.dumps({"action": action, "params": params, "echo": echo}))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(echo, None)

    async def _refresh_self_info(self) -> None:
        try:
            resp = await self._call("get_login_info", {}, timeout=10.0)
            data = resp.get("data") or {}
            if data:
                self._self_info = {"user_id": str(data.get("user_id", self.account_id)),
                                   "nickname": str(data.get("nickname", ""))}
        except Exception as exc:  # protocol implementation may not be ready yet
            logger.debug("onebot11 get_login_info failed: %s", exc)

    async def get_self(self) -> Any:
        from soapbot.core.adapter import AccountInfo

        return AccountInfo(
            self_id=str(self._self_info.get("user_id", self.account_id)),
            nickname=str(self._self_info.get("nickname", "")),
            adapter=self.meta.name,
        )

    async def send(self, message: OutgoingMessage) -> MessageReceipt:
        segments = self.degrade(message.segments)
        array = segments_to_message_array(segments)

        if message.reply_to and self.supports(Capability.REPLY):
            array.insert(0, {"type": "reply", "data": {"id": message.reply_to}})

        try:
            if message.scene is MessageScene.GROUP:
                resp = await self._call(
                    "send_group_msg", {"group_id": int(message.group_id), "message": array}
                )
            else:
                resp = await self._call(
                    "send_private_msg", {"user_id": int(message.user_id), "message": array}
                )
        except Exception as exc:
            logger.error("onebot11 send failed target=%s err=%s", message.target_id, exc)
            return MessageReceipt(ok=False, error=str(exc))

        if resp.get("status") == "failed" or resp.get("retcode") not in (0, 1, None):
            return MessageReceipt(ok=False, error=str(resp.get("wording") or resp.get("retcode")))
        data = resp.get("data") or {}
        return MessageReceipt(ok=True, message_id=str(data.get("message_id", "")))

    # -------------------------------------------------------------- moderation
    async def recall(self, message_id: str) -> MessageReceipt:
        """Delete one message by id.

        OneBot's ``delete_msg`` is group-agnostic: the id alone identifies the
        message, so this method cannot itself verify that the message belongs to
        the group the command came from. That check lives in the command handler,
        which looks the id up in this session's archive first — see
        ``MemoryStore.find_message``. Stated here because a reader of this file
        would otherwise reasonably assume the protocol enforced it.
        """
        try:
            resp = await self._call("delete_msg", {"message_id": int(message_id)})
        except ValueError:
            return MessageReceipt(ok=False, error="消息 ID 格式不正确")
        except Exception as exc:
            logger.warning("onebot11 delete_msg failed id=%s err=%s", message_id, exc)
            return MessageReceipt(ok=False, error=str(exc))
        if resp.get("retcode") not in (0, 1, None):
            return MessageReceipt(ok=False, error=str(resp.get("wording") or resp.get("retcode")))
        return MessageReceipt(ok=True)

    async def set_group_ban(
        self, group_id: str, user_id: str, duration_seconds: int
    ) -> MessageReceipt:
        """Mute for ``duration_seconds``; ``0`` unmutes.

        The duration is clamped here as well as in the command layer. Two clamps is
        not redundancy for its own sake: this method is also reachable from an HTTP
        admin route and from a plugin surface, and the one guarantee that must hold
        regardless of the caller is "nobody gets muted for a decade because a
        caller passed a raw number".
        """
        duration = max(0, min(int(duration_seconds), 30 * 24 * 3600))
        try:
            resp = await self._call(
                "set_group_ban",
                {
                    "group_id": int(group_id),
                    "user_id": int(user_id),
                    "duration": duration,
                },
            )
        except ValueError:
            return MessageReceipt(ok=False, error="群号或 QQ 号格式不正确")
        except Exception as exc:
            logger.warning("onebot11 set_group_ban failed group=%s err=%s", group_id, exc)
            return MessageReceipt(ok=False, error=str(exc))
        if resp.get("retcode") not in (0, 1, None):
            return MessageReceipt(ok=False, error=str(resp.get("wording") or resp.get("retcode")))
        return MessageReceipt(ok=True)

    async def set_group_kick(
        self, group_id: str, user_id: str, *, reject_add_request: bool = False
    ) -> MessageReceipt:
        """Remove a member. ``reject_add_request`` also blocks re-entry.

        Defaults to False: a kick is reversible by re-joining, a block is not, and
        the reversible option is the right default for an action triggered from a
        chat message where the caller may have misread a nickname.
        """
        try:
            resp = await self._call(
                "set_group_kick",
                {
                    "group_id": int(group_id),
                    "user_id": int(user_id),
                    # OneBot spellings differ across implementations
                    # (``reject_add_request`` vs ``reject_add`` vs nothing at all).
                    # Sending the common one and tolerating rejection is worse than
                    # sending nothing: a protocol端 that ignores the key silently
                    # downgrades a block to a kick.
                    "reject_add_request": bool(reject_add_request),
                },
            )
        except ValueError:
            return MessageReceipt(ok=False, error="群号或 QQ 号格式不正确")
        except Exception as exc:
            logger.warning("onebot11 set_group_kick failed group=%s err=%s", group_id, exc)
            return MessageReceipt(ok=False, error=str(exc))
        if resp.get("retcode") not in (0, 1, None):
            return MessageReceipt(ok=False, error=str(resp.get("wording") or resp.get("retcode")))
        return MessageReceipt(ok=True)

    async def get_group_list(self) -> list[dict[str, Any]]:
        try:
            resp = await self._call("get_group_list", {}, timeout=10.0)
        except Exception as exc:
            logger.warning("onebot11 get_group_list failed: %s", exc)
            return []
        out: list[dict[str, Any]] = []
        for row in resp.get("data") or []:
            if not isinstance(row, dict):
                continue
            out.append(
                {
                    "group_id": str(row.get("group_id", "")),
                    "group_name": str(row.get("group_name", "")),
                }
            )
        return out
