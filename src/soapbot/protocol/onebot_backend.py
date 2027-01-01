"""OneBot 11 backend for the deployable soapbot.protocol end (bring-your-own runtime).

This is the *bridge* between a locally installed OneBot 11 implementation and the
soapbot protocol v1 contract. It deliberately contains no QQ login: the operator runs
whatever OneBot 11 compatible runtime they trust (a self-built one, or a vetted
deployment), and this backend translates events/actions in both directions. Nothing
from that runtime is bundled, imported or vendored here.

Transport rules mirror the contract's own:

* the OneBot runtime is expected on loopback; a non-loopback URL requires ``wss://``
  and an explicit opt-in (the access token travels in an ``Authorization`` header);
* the access token is mandatory — no "loopback so no auth" mode;
* inbound frames are bounded (size by ``websockets``; depth checked before parsing);
* outbound/inbound payloads are logged as counts and ids, never message text.

Config is environment-only so the token has one place to live:

    SOAPBOT_ONEBOT_URL=ws://127.0.0.1:3001
    SOAPBOT_ONEBOT_BRIDGE_TOKEN=<the token the runtime was started with>
    SOAPBOT_ONEBOT_ALLOW_REMOTE=1        # only with wss://, optional

Run it as the end's backend:

    python -m soapbot.protocol.end_service --backend onebot11
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve as ws_serve

from soapbot.core import ws_auth
from soapbot.core.jsonguard import depth_of
from soapbot.protocol import contract
from soapbot.protocol.end_service import ProtocolBackend, ProtocolEndService

logger = logging.getLogger(__name__)

TOKEN_ENV = "SOAPBOT_ONEBOT_BRIDGE_TOKEN"
URL_ENV = "SOAPBOT_ONEBOT_URL"
ALLOW_REMOTE_ENV = "SOAPBOT_ONEBOT_ALLOW_REMOTE"
#: Port for reverse WS: the runtime connects *to us* instead of us dialing it. Many
#: OneBot implementations only implement this direction, and refusing to support it
#: made "use OneBot" mean "find a runtime that dials out". 0/empty = forward mode.
REVERSE_PORT_ENV = "SOAPBOT_ONEBOT_REVERSE_PORT"
#: Opt-in: admit ``?access_token=`` on the reverse listener for runtimes that cannot set
#: a header. Off by default because URLs are logged and cached.
ALLOW_QUERY_TOKEN_ENV = "SOAPBOT_ONEBOT_ALLOW_QUERY_TOKEN"
DEFAULT_URL = "ws://127.0.0.1:3001"
ACTION_TIMEOUT = 20.0
RECONNECT_INITIAL = 1.0
RECONNECT_MAX = 30.0
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: OneBot segment types this bridge forwards. Anything else (``json``/``xml``/
#: ``mface``/... ) is dropped: the contract has no meaning for it, and passing it
#: through would hand soapbot a shape it never validated.
_SUPPORTED_IN = frozenset({"text", "image", "record", "at", "reply", "face", "file"})


def _bounded(value: Any, limit: int) -> str:
    return str(value or "")[:limit]


def _media_file(file_value: Any) -> str:
    """Map OneBot's ``file`` field to the contract's url/base64 alternatives."""
    raw = str(file_value or "").strip()
    if raw.startswith("base64://"):
        return raw
    if raw.startswith(("http://", "https://")):
        return raw
    # A host path (``/opt/...`` or ``file://``) never crosses the contract: the
    # protocol end and the adapter do not necessarily share a filesystem.
    return ""


def segments_from_onebot(message: Any) -> list[dict[str, Any]]:
    """Translate a OneBot message (string or segment array) to contract wire segments.

    Drops segments the contract cannot represent and caps the list. Callers still run
    the result through ``contract.segments_from_wire`` before publishing, so this
    function's output is a proposal, not a trust boundary.
    """
    if isinstance(message, str):
        raw_segments: list[Any] = [{"type": "text", "data": {"text": message}}]
    elif isinstance(message, list):
        raw_segments = message
    else:
        return []
    out: list[dict[str, Any]] = []
    for item in raw_segments:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        raw_data = item.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        if kind not in _SUPPORTED_IN:
            continue
        if kind == "text":
            text = _bounded(data.get("text"), contract.MAX_SEGMENT_TEXT)
            if text:
                out.append({"type": "text", "text": text})
        elif kind == "at":
            qq = str(data.get("qq") or "")
            if qq == "all":
                out.append({"type": "at", "all": True})
            elif qq:
                out.append({"type": "at", "qq": qq})
        elif kind in ("image", "record"):
            url = _bounded(data.get("url"), 2048)
            file_value = _media_file(data.get("file"))
            if url.startswith(("http://", "https://")):
                out.append({"type": kind, "url": url})
            elif file_value.startswith("base64://"):
                out.append({"type": kind, "base64": file_value[len("base64://"):]})
            elif file_value:
                out.append({"type": kind, "url": file_value})
        elif kind == "reply":
            message_id = _bounded(data.get("id"), contract.MAX_ID_CHARS)
            if message_id:
                out.append({"type": "reply", "id": message_id})
        elif kind == "face":
            face_id = _bounded(data.get("id"), contract.MAX_ID_CHARS)
            if face_id:
                out.append({"type": "face", "id": face_id})
        elif kind == "file":
            name = _bounded(data.get("name") or data.get("file"), contract.MAX_NAME_CHARS)
            file_value = _media_file(data.get("file"))
            if not name:
                continue
            if file_value.startswith("base64://"):
                out.append(
                    {"type": "file", "name": name, "base64": file_value[len("base64://"):]}
                )
            elif file_value:
                out.append({"type": "file", "name": name, "url": file_value})
        if len(out) >= contract.MAX_SEGMENTS:
            break
    return out


def segments_to_onebot(segments: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate contract wire segments (already validated) to OneBot's array form."""
    out: list[dict[str, Any]] = []
    for segment in segments:
        kind = segment.get("type")
        if kind == "text":
            out.append({"type": "text", "data": {"text": str(segment.get("text", ""))}})
        elif kind in ("image", "record"):
            file_value = segment.get("url") or (
                f"base64://{segment['base64']}" if segment.get("base64") else ""
            )
            out.append({"type": kind, "data": {"file": file_value}})
        elif kind == "at":
            qq = "all" if segment.get("all") else str(segment.get("qq", ""))
            out.append({"type": "at", "data": {"qq": qq}})
        elif kind == "reply":
            out.append({"type": "reply", "data": {"id": str(segment.get("id", ""))}})
        elif kind == "face":
            out.append({"type": "face", "data": {"id": str(segment.get("id", ""))}})
        elif kind == "file":
            file_value = segment.get("url") or (
                f"base64://{segment['base64']}" if segment.get("base64") else ""
            )
            out.append(
                {
                    "type": "file",
                    "data": {"file": file_value, "name": str(segment.get("name", ""))},
                }
            )
    return out


#: OneBot 11 actions this bridge must never send, whatever a future call path builds.
#:
#: None of these are reachable today: every action name below is a literal in this
#: module. The set exists because "the name is a literal" is a property of the current
#: code, not a boundary — the moment someone adds a generic passthrough (a debug
#: endpoint, a plugin surface, "just relay whatever the model asked for"), these names
#: become reachable, and the consequences are not recoverable by editing config:
#:
#: * credential actions hand over the account (`get_cookies` is a login token);
#: * presence actions take the bot offline or make it look like a different client;
#: * social actions act as the account owner in public, mostly irreversibly.
#:
#: Names are compared after stripping an optional vendor prefix (`napcat.get_cookies`),
#: because runtimes namespace their extensions that way and a prefix is not a
#: permission.
BLOCKED_ACTIONS: frozenset[str] = frozenset(
    {
        # account credentials — one of these is enough to take the account over
        "get_cookies",
        "get_credentials",
        "get_csrf_token",
        "get_clientkey",
        "get_rkey_server",
        "request_decrypt_key",
        # presence / lifecycle
        "bot_exit",
        "set_online_status",
        "set_diy_online_status",
        "set_input_status",
        # public, mostly irreversible social actions performed as the owner
        "send_like",
        "set_qzone_ban",
        "delete_qzone_msg",
    }
)


def blocked_action(action: str) -> bool:
    """True when ``action`` is on the never-send list, vendor prefix ignored."""
    name = str(action or "").strip()
    return name.rsplit(".", 1)[-1].lower() in BLOCKED_ACTIONS


class OneBot11Backend(ProtocolBackend):
    """``ProtocolBackend`` that speaks OneBot 11 forward WS to an external runtime."""

    capabilities = frozenset(
        {
            "events.group",
            "events.private",
            "send.text",
            "send.image",
            "send.at",
            "send.reply",
            "send.face",
            "send.record",
            "send.file",
            "action.get_login_info",
            "action.get_group_info",
            "action.get_group_member_info",
        }
    )

    def __init__(
        self,
        url: str = "",
        *,
        token: str = "",
        allow_remote: bool | None = None,
        allow_query_token: bool | None = None,
        action_timeout: float = ACTION_TIMEOUT,
    ) -> None:
        self.url = (url or os.environ.get(URL_ENV, "") or DEFAULT_URL).strip()
        self.token = (token or os.environ.get(TOKEN_ENV, "")).strip()
        #: Off by default: query strings survive in proxy logs and history. OneBot
        #: implementations that can only send ``?access_token=`` must opt in.
        if allow_query_token is None:
            allow_query_token = os.environ.get(ALLOW_QUERY_TOKEN_ENV, "").strip() in (
                "1",
                "true",
                "yes",
            )
        self.allow_query_token = allow_query_token
        if allow_remote is None:
            allow_remote = os.environ.get(ALLOW_REMOTE_ENV, "").strip() in ("1", "true", "yes")
        self.allow_remote = allow_remote
        self.action_timeout = action_timeout
        raw_port = os.environ.get(REVERSE_PORT_ENV, "").strip()
        try:
            self.reverse_port = int(raw_port) if raw_port else 0
        except ValueError as exc:
            raise ValueError(f"{REVERSE_PORT_ENV} must be a port number") from exc
        self._server: Any = None
        self._connected = asyncio.Event()
        #: Set once the reverse listener is accepting. Callers that want to connect a
        #: runtime themselves (tests, a supervisor probing readiness) must wait for
        #: this: ``serve()`` returns before the socket is necessarily accepting, and
        #: connecting first fails with ECONNREFUSED on a fast runner.
        self._listening = asyncio.Event()
        self._end: ProtocolEndService | None = None
        self._ws: Any = None
        self._run_task: asyncio.Task[Any] | None = None
        self._reader_task: asyncio.Task[Any] | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._stopping = False
        self._login: dict[str, Any] = {}
        # Fail at construction: a misconfigured unit should not start an end that
        # accepts soapbot clients and then can never answer hello.
        self._validate_target()

    # ------------------------------------------------------------------ lifecycle
    async def start(self, end: ProtocolEndService) -> None:
        self._end = end
        if self.reverse_port:
            await self._start_reverse()
            # No outbound dial to fail on: wait for the runtime to connect, so a
            # misconfigured unit still fails at boot instead of answering hello with
            # an empty identity.
            try:
                await asyncio.wait_for(
                    self._connected.wait(), timeout=self.action_timeout
                )
            except TimeoutError as exc:
                raise RuntimeError(
                    f"no OneBot runtime connected to {REVERSE_PORT_ENV}={self.reverse_port} "
                    f"within {self.action_timeout:.0f}s"
                ) from exc
        else:
            # Fail fast at boot: a wrong URL/token should surface in the unit status,
            # not as a running end that can never answer hello.
            await asyncio.wait_for(self._connect(), timeout=self.action_timeout)
        self._login = await self._call("get_login_info", {})
        await self._adopt_identity()
        if not self.reverse_port:
            # Forward mode dials, so it needs a loop that re-dials. In reverse mode the
            # runtime owns reconnection; starting this task here would have us dial
            # SOAPBOT_ONEBOT_URL forever alongside the listener we just opened.
            self._run_task = asyncio.create_task(self._reconnect_loop())

    async def stop(self) -> None:
        self._stopping = True
        task, self._run_task = self._run_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._close_ws()
        server, self._server = self._server, None
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()
        self._fail_pending("backend stopped")

    def _validate_target(self) -> None:
        if not self.token:
            raise ValueError(f"OneBot backend requires {TOKEN_ENV} (no loopback-no-auth mode)")
        parts = urlsplit(self.url)
        if parts.scheme not in ("ws", "wss"):
            raise ValueError("SOAPBOT_ONEBOT_URL must be ws:// or wss://")
        host = (parts.hostname or "").lower()
        if not host:
            raise ValueError("SOAPBOT_ONEBOT_URL has no hostname")
        if host not in _LOOPBACK_HOSTS:
            if not self.allow_remote:
                raise ValueError(
                    "OneBot URL is not loopback; set SOAPBOT_ONEBOT_ALLOW_REMOTE=1 "
                    "and use wss:// if the runtime is on another machine"
                )
            if parts.scheme != "wss":
                raise ValueError("non-loopback OneBot URL must use wss:// (token on the wire)")

    async def _adopt_identity(self) -> None:
        if self._end is None or not isinstance(self._login, dict):
            return
        user_id = str(self._login.get("user_id") or "")
        if user_id and not self._end.self_id:
            self._end.self_id = user_id[: contract.MAX_ID_CHARS]
        nickname = str(self._login.get("nickname") or "")
        if nickname and not self._end.nickname:
            self._end.nickname = nickname[: contract.MAX_NAME_CHARS]

    # ------------------------------------------------------------------ transport
    async def _start_reverse(self) -> None:
        """Listen for the runtime instead of dialing it (reverse WS).

        Always loopback, whatever the configuration says: an externally reachable
        listener would let anyone who guesses the token feed events into the bot, and
        the token is the only thing standing between a stranger and the pipeline.

        One connection at a time, and a second one is refused rather than replacing the
        first: both would answer the same echoes, and the pending map is keyed by id.
        """
        if not 0 < self.reverse_port < 65536:
            raise ValueError(f"{REVERSE_PORT_ENV} must be a TCP port (1-65535)")

        async def handler(ws: Any) -> None:
            if not self._reverse_authorized(ws):
                await ws.close(code=1008, reason="unauthorized")
                return
            if self._ws is not None:
                await ws.close(code=1013, reason="runtime already connected")
                return
            self._ws = ws
            self._connected.set()
            # Stay inside the handler for the life of the socket: returning would close
            # the connection the reader is using.
            await self._read_loop(ws)

        self._server = await ws_serve(
            handler,
            "127.0.0.1",
            self.reverse_port,
            max_size=contract.MAX_FRAME_BYTES,
            ping_interval=30,
            ping_timeout=30,
            # Refused during the upgrade; the handler re-checks.
            process_request=lambda connection, request: ws_auth.reject_handshake(
                connection, request, self.token, allow_query=self.allow_query_token
            ),
        )
        self._listening.set()
        logger.info("onebot reverse listener on 127.0.0.1:%d", self.reverse_port)

    def _reverse_authorized(self, ws: Any) -> bool:
        """Shared header/query check.

        The query string is only read when ``allow_query_token`` was set: OneBot clients
        that cannot set a header are the reason the opt-in exists, not the default.
        """
        request = getattr(ws, "request", None)
        headers = getattr(request, "headers", None) if request is not None else None
        path = str(getattr(request, "path", "") or "") if request is not None else ""
        allowed, _reason = ws_auth.request_authorized(
            headers, path, self.token, allow_query=self.allow_query_token
        )
        return allowed

    async def _connect(self) -> None:
        await self._close_ws()
        ws = await ws_connect(
            self.url,
            additional_headers={"Authorization": f"Bearer {self.token}"},
            max_size=contract.MAX_FRAME_BYTES,
            open_timeout=self.action_timeout,
            ping_interval=30,
            ping_timeout=30,
        )
        self._ws = ws
        self._reader_task = asyncio.create_task(self._read_loop(ws))

    async def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        task, self._reader_task = self._reader_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    async def _reconnect_loop(self) -> None:
        delay = RECONNECT_INITIAL
        while not self._stopping:
            await asyncio.sleep(delay)
            if self._ws is not None or self._stopping:
                delay = RECONNECT_INITIAL
                continue
            try:
                await self._connect()
                self._login = await self._call("get_login_info", {})
                await self._adopt_identity()
                logger.info("OneBot backend reconnected")
                delay = RECONNECT_INITIAL
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "OneBot backend reconnect failed (%s); retrying in %.0fs",
                    type(exc).__name__,
                    delay,
                )
                await self._close_ws()
                self._fail_pending("reconnect failed")
                delay = min(delay * 2, RECONNECT_MAX)

    async def _read_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                try:
                    if depth_of(raw) > contract.MAX_JSON_DEPTH:
                        logger.warning("OneBot backend dropped an over-deep frame")
                        continue
                    payload = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                echo = payload.get("echo")
                if echo is not None:
                    self._resolve(str(echo), payload)
                elif payload.get("post_type") == "message":
                    await self._forward_message(payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("OneBot backend reader ended", exc_info=True)
        finally:
            if self._ws is ws:
                self._ws = None
                # ``_connected`` means "a runtime is attached", and it is what a
                # reverse-mode start waits on. Leaving it set after the reader ends
                # would keep reporting a connection that is gone — the next waiter
                # would proceed to ``_call`` against ``_ws is None`` and fail with a
                # message about the wrong thing.
                self._connected.clear()
            self._fail_pending("OneBot connection lost")

    def _resolve(self, echo: str, payload: dict[str, Any]) -> None:
        future = self._pending.pop(echo, None)
        if future is not None and not future.done():
            future.set_result(payload)

    def _fail_pending(self, reason: str) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(RuntimeError(reason))
        self._pending.clear()

    async def _call(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        # The single outbound exit. A blocked name never reaches the socket: refusing
        # after sending would already have asked the runtime to hand over the account.
        if blocked_action(action):
            raise RuntimeError(f"OneBot action {action} is blocked by policy")
        ws = self._ws
        if ws is None:
            raise RuntimeError("OneBot backend is not connected")
        self._next_id += 1
        echo = f"ob-{self._next_id}"
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[echo] = future
        try:
            await ws.send(json.dumps({"action": action, "params": params, "echo": echo}))
            payload = await asyncio.wait_for(future, timeout=self.action_timeout)
        finally:
            self._pending.pop(echo, None)
        # The adapter's success set, not a narrower one: a runtime may accept a call
        # asynchronously (retcode 1) and deliver it later; treating that as failure made
        # the bridge raise and the caller retry, which duplicates the message. A bool
        # retcode is not a number here even though ``False == 0``.
        retcode = payload.get("retcode")
        accepted = retcode is None or (
            not isinstance(retcode, bool) and retcode in (0, 1)
        )
        if str(payload.get("status") or "") == "failed" or not accepted:
            raise RuntimeError(f"OneBot action {action} failed")
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------- actions
    async def send_message(
        self,
        *,
        scene: str,
        target: str,
        segments: list[dict[str, Any]],
        reply_to: str,
    ) -> str:
        message = segments_to_onebot(segments)
        if reply_to:
            message.insert(0, {"type": "reply", "data": {"id": reply_to}})
        if scene == "group":
            data = await self._call(
                "send_group_msg", {"group_id": target, "message": message}
            )
        else:
            data = await self._call(
                "send_private_msg", {"user_id": target, "message": message}
            )
        message_id = data.get("message_id")
        if not isinstance(message_id, (str, int)) or str(message_id) == "":
            raise RuntimeError("OneBot send returned no message_id")
        logger.info("OneBot backend sent scene=%s segments=%d", scene, len(segments))
        return str(message_id)

    async def get_login_info(self) -> dict[str, Any]:
        data = await self._call("get_login_info", {})
        return {"user_id": str(data.get("user_id") or ""), "nickname": str(data.get("nickname") or "")}

    async def get_group_info(self, group_id: str) -> dict[str, Any]:
        return await self._call("get_group_info", {"group_id": group_id, "no_cache": True})

    async def get_group_member_info(self, group_id: str, user_id: str) -> dict[str, Any]:
        return await self._call(
            "get_group_member_info", {"group_id": group_id, "user_id": user_id, "no_cache": True}
        )

    # -------------------------------------------------------------------- events
    async def _forward_message(self, payload: dict[str, Any]) -> None:
        end = self._end
        if end is None:
            return
        scene = str(payload.get("message_type") or "")
        if scene not in ("group", "private"):
            return
        raw_sender = payload.get("sender")
        sender: dict[str, Any] = raw_sender if isinstance(raw_sender, dict) else {}
        segments = segments_from_onebot(payload.get("message"))
        if not segments:
            return
        try:
            await end.publish_message(
                scene=scene,
                sender_id=_bounded(payload.get("user_id") or sender.get("user_id"),
                                   contract.MAX_ID_CHARS),
                sender_name=_bounded(sender.get("nickname"), contract.MAX_NAME_CHARS),
                sender_card=_bounded(sender.get("card"), contract.MAX_NAME_CHARS),
                sender_role=_bounded(sender.get("role"), 16) or "member",
                group_id=_bounded(payload.get("group_id"), contract.MAX_ID_CHARS),
                group_name=_bounded(payload.get("group_name"), contract.MAX_NAME_CHARS),
                message_id=_bounded(payload.get("message_id"), contract.MAX_ID_CHARS),
                time_value=float(payload.get("time") or 0) or None,
                segments=segments,
            )
        except Exception as exc:
            # No soapbot client connected, a segment the contract refused, or a client
            # that vanished mid-send: the runtime keeps running either way — the next
            # message may find a connected peer. Anything but cancellation belongs here:
            # this coroutine *is* the reader for the OneBot socket, so one escaped
            # exception (``ConnectionClosed`` used to, being no RuntimeError) reported
            # the platform itself as gone and waited for it to dial again. Only the
            # type is logged: a contract error quotes the segment it refused.
            # Unexpected types (a TypeError from a future edit of the publish path) are
            # still kept from killing the reader, but logged at warning so they are not
            # silently lost at debug level.
            expected = isinstance(exc, (RuntimeError, contract.ContractError))
            (logger.debug if expected else logger.warning)(
                "OneBot backend dropped an inbound message err=%s", type(exc).__name__
            )
