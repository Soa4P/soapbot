"""soapbot protocol v1 — the wire contract between soapbot and a protocol end.

Why a contract instead of another vendor adapter
------------------------------------------------
Every personal-QQ protocol end this project depended on has an end-of-life story:
go-cqhttp archived, SnowLuma gone, NapCat's upstream cleared. An adapter written
against one of them inherits that lifecycle. This module defines a small, versioned
contract instead: soapbot depends on *the contract*, and whichever end the operator
chooses (a self-built one, a vetted build, a bridge) implements it.

The contract is deliberately narrow. It carries what the pipeline already consumes
(``IncomingMessage`` / ``OutgoingMessage``) and nothing else: no login, no account
control, no plugin surface. Extending it means a new capability name and a version
bump, not a silent shape change.

Security model
--------------
A protocol end holds a logged-in session, so it is a trust root as much as any
adapter: whoever can complete the handshake can assert user ids and group ids. The
contract therefore makes authentication structural, not optional:

* forward WebSocket only — soapbot dials the end, which listens on loopback;
* a non-empty bearer token is mandatory (no "loopback is enough" mode);
* the end must answer ``hello`` with the same protocol version before any event is
  accepted; the adapter marks every event ``transport_authenticated`` only after
  that exchange.

Frames are strict JSON: unknown keys are refused, sizes are bounded, and segments
may not reference host paths — a path would be read on *the end's* machine, which
is not necessarily the bot's.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from soapbot.core.jsonguard import JsonTooDeepError, check_depth
from soapbot.core.message import MessageSegment, SegmentType

PROTOCOL_NAME = "soapbot.protocol"
PROTOCOL_VERSION = 1

#: One frame, decoded. The adapter also sets this as the WebSocket ``max_size``, so a
#: peer that ignores the limit is closed by the transport before JSON parsing.
MAX_FRAME_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 12

MAX_SEGMENTS = 20
MAX_SEGMENT_TEXT = 4096
MAX_MESSAGE_TEXT = 8000
MAX_BASE64_CHARS = 2 * 1000 * 1000
MAX_ID_CHARS = 128
MAX_NAME_CHARS = 200


class ContractError(ValueError):
    """A frame or field that does not belong to protocol v1.

    ``code`` is stable and machine-readable; it is what a conformance report and an
    operator-facing error line quote. ``str(exc)`` is the human sentence.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class WireCapability(StrEnum):
    """What an end can do. Advertised in ``hello_ok``; absent means unsupported."""

    EVENTS_GROUP = "events.group"
    EVENTS_PRIVATE = "events.private"
    SEND_TEXT = "send.text"
    SEND_IMAGE = "send.image"
    SEND_AT = "send.at"
    SEND_REPLY = "send.reply"
    SEND_FACE = "send.face"
    SEND_RECORD = "send.record"
    SEND_FILE = "send.file"
    GET_LOGIN_INFO = "action.get_login_info"
    GET_GROUP_INFO = "action.get_group_info"
    GET_GROUP_MEMBER_INFO = "action.get_group_member_info"


KNOWN_CAPABILITIES: frozenset[str] = frozenset(c.value for c in WireCapability)

ACTIONS: frozenset[str] = frozenset(
    {"send_message", "get_login_info", "get_group_info", "get_group_member_info"}
)

#: Action → the capability an end must advertise to receive it.
ACTION_CAPABILITY: dict[str, str] = {
    "get_login_info": WireCapability.GET_LOGIN_INFO.value,
    "get_group_info": WireCapability.GET_GROUP_INFO.value,
    "get_group_member_info": WireCapability.GET_GROUP_MEMBER_INFO.value,
}

ERROR_CODES: frozenset[str] = frozenset(
    {
        "bad_request",
        "bad_json",
        "bad_segment",
        "payload_too_large",
        "too_deep",
        "unsupported_action",
        "unsupported_capability",
        "not_authenticated",
        "rate_limited",
        "internal",
        "version_mismatch",
    }
)


def _bounded_text(value: Any, *, field_name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ContractError("bad_request", f"{field_name} must be a string")
    if len(value) > limit:
        raise ContractError("bad_request", f"{field_name} exceeds {limit} characters")
    return value


def _bounded_id(value: Any, *, field_name: str) -> str:
    # Platform ids arrive as strings on the wire, but core segments built by plugins
    # may carry ints (``MessageSegment.at(123)`` is public API). Coercing here keeps
    # that from turning into a TypeError at send time.
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    text = _bounded_text(value, field_name=field_name, limit=MAX_ID_CHARS)
    if not text.strip():
        raise ContractError("bad_request", f"{field_name} must not be empty")
    return text


def _no_unknown_keys(payload: dict[str, Any], allowed: set[str], *, field_name: str) -> None:
    extra = set(payload) - allowed
    if extra:
        raise ContractError(
            "bad_request", f"{field_name} has unknown field(s): {', '.join(sorted(extra))}"
        )


def _exact_keys(payload: dict[str, Any], allowed: set[str], *, field_name: str) -> None:
    _no_unknown_keys(payload, allowed, field_name=field_name)
    missing = allowed - set(payload)
    if missing:
        raise ContractError(
            "bad_request", f"{field_name} is missing field(s): {', '.join(sorted(missing))}"
        )


def parse_frame(raw: str | bytes) -> dict[str, Any]:
    """Decode one frame with the contract's size/depth/JSON rules.

    Depth is checked on the bytes *before* ``json.loads`` recurses, the same reason
    the plugin index does it: a deeply nested document raises RecursionError, which is
    a RuntimeError rather than the JSONDecodeError every caller catches.
    """
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(data) > MAX_FRAME_BYTES:
        raise ContractError("payload_too_large", f"frame exceeds {MAX_FRAME_BYTES} bytes")
    try:
        check_depth(data, limit=MAX_JSON_DEPTH)
    except JsonTooDeepError as exc:
        raise ContractError("too_deep", str(exc)) from exc
    try:
        payload = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ContractError("bad_json", f"frame is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ContractError("bad_request", "frame must be a JSON object")
    return payload


# --------------------------------------------------------------------- handshake
@dataclass(frozen=True, slots=True)
class Hello:
    version: int
    capabilities: frozenset[str]
    client_name: str = "soapbot"
    client_version: str = ""


@dataclass(frozen=True, slots=True)
class HelloOk:
    version: int
    capabilities: frozenset[str]
    user_id: str
    nickname: str = ""
    limits: dict[str, int] = field(default_factory=dict)


def build_hello(
    *, client_version: str = "", capabilities: frozenset[str] | None = None
) -> dict[str, Any]:
    return {
        "type": "hello",
        "protocol": PROTOCOL_NAME,
        "version": PROTOCOL_VERSION,
        "client": {"name": "soapbot", "version": client_version},
        # The client's own capabilities: what it can *consume*. The end need not use
        # them in v1, but sending them keeps the field from becoming write-only.
        "capabilities": sorted(capabilities or ()),
    }


def parse_hello(payload: dict[str, Any]) -> Hello:
    _exact_keys(
        payload,
        {"type", "protocol", "version", "client", "capabilities"},
        field_name="hello",
    )
    if payload.get("type") != "hello":
        raise ContractError("bad_request", "expected a hello frame")
    if payload.get("protocol") != PROTOCOL_NAME:
        raise ContractError("bad_request", f"protocol must be {PROTOCOL_NAME!r}")
    version = payload.get("version")
    if version != PROTOCOL_VERSION:
        raise ContractError("version_mismatch", f"unsupported protocol version {version!r}")
    client = payload.get("client")
    if not isinstance(client, dict):
        raise ContractError("bad_request", "hello.client must be an object")
    _exact_keys(client, {"name", "version"}, field_name="hello.client")
    capabilities = _parse_capabilities(payload.get("capabilities"), field_name="hello.capabilities")
    return Hello(
        version=PROTOCOL_VERSION,
        capabilities=capabilities,
        client_name=_bounded_text(client.get("name"), field_name="client.name", limit=80),
        client_version=_bounded_text(
            client.get("version"), field_name="client.version", limit=80
        ),
    )


def _parse_capabilities(raw: Any, *, field_name: str) -> frozenset[str]:
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise ContractError("bad_request", f"{field_name} must be a list of strings")
    unknown = sorted(set(raw) - KNOWN_CAPABILITIES)
    if unknown:
        raise ContractError(
            "bad_request", f"{field_name} names unknown capabilities: {', '.join(unknown)}"
        )
    return frozenset(raw)


def build_hello_ok(
    *,
    user_id: str,
    nickname: str = "",
    capabilities: frozenset[str],
) -> dict[str, Any]:
    return {
        "type": "hello_ok",
        "protocol": PROTOCOL_NAME,
        "version": PROTOCOL_VERSION,
        "capabilities": sorted(capabilities),
        "self": {"user_id": user_id, "nickname": nickname},
        "limits": {
            "max_frame_bytes": MAX_FRAME_BYTES,
            "max_segments": MAX_SEGMENTS,
            "max_segment_text": MAX_SEGMENT_TEXT,
        },
    }


def parse_hello_ok(payload: dict[str, Any]) -> HelloOk:
    _exact_keys(
        payload,
        {"type", "protocol", "version", "capabilities", "self", "limits"},
        field_name="hello_ok",
    )
    if payload.get("type") != "hello_ok":
        raise ContractError("bad_request", "expected a hello_ok frame")
    if payload.get("protocol") != PROTOCOL_NAME:
        # An end answering a different protocol is the drift this field exists to catch.
        raise ContractError("version_mismatch", "end speaks a different protocol name")
    version = payload.get("version")
    if version != PROTOCOL_VERSION:
        raise ContractError("version_mismatch", f"unsupported protocol version {version!r}")
    capabilities = _parse_capabilities(
        payload.get("capabilities"), field_name="hello_ok.capabilities"
    )
    who = payload.get("self")
    if not isinstance(who, dict):
        raise ContractError("bad_request", "hello_ok.self must be an object")
    _exact_keys(who, {"user_id", "nickname"}, field_name="hello_ok.self")
    limits = payload.get("limits")
    if not isinstance(limits, dict) or any(
        not isinstance(value, int) or value <= 0 for value in limits.values()
    ):
        raise ContractError("bad_request", "hello_ok.limits must map names to positive integers")
    return HelloOk(
        version=PROTOCOL_VERSION,
        capabilities=capabilities,
        user_id=_bounded_id(who.get("user_id"), field_name="self.user_id"),
        nickname=_bounded_text(who.get("nickname"), field_name="self.nickname", limit=MAX_NAME_CHARS),
        limits=dict(limits),
    )


# ------------------------------------------------------------------------ actions
@dataclass(frozen=True, slots=True)
class Action:
    id: str
    action: str
    params: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ActionResult:
    id: str
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    code: str = ""
    message: str = ""
    retryable: bool = False


def build_action(action_id: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ContractError("unsupported_action", f"unknown action {action!r}")
    return {"type": "action", "id": action_id, "action": action, "params": params}


def parse_action(payload: dict[str, Any]) -> Action:
    _exact_keys(payload, {"type", "id", "action", "params"}, field_name="action")
    if payload.get("type") != "action":
        raise ContractError("bad_request", "expected an action frame")
    action = _bounded_text(payload.get("action"), field_name="action.action", limit=80)
    if action not in ACTIONS:
        raise ContractError("unsupported_action", f"unknown action {action!r}")
    params = payload.get("params")
    if not isinstance(params, dict):
        raise ContractError("bad_request", "action.params must be an object")
    return Action(
        id=_bounded_id(payload.get("id"), field_name="action.id"),
        action=action,
        params=params,
    )


def build_result(
    action_id: str,
    *,
    ok: bool,
    data: dict[str, Any] | None = None,
    code: str = "",
    message: str = "",
    retryable: bool = False,
) -> dict[str, Any]:
    if ok:
        return {"type": "result", "id": action_id, "ok": True, "data": data or {}}
    return {
        "type": "result",
        "id": action_id,
        "ok": False,
        "error": {
            "code": code if code in ERROR_CODES else "internal",
            "message": message[:300],
            "retryable": bool(retryable),
        },
    }


def parse_result(payload: dict[str, Any], *, expected_id: str) -> ActionResult:
    if payload.get("type") != "result":
        raise ContractError("bad_request", "expected a result frame")
    action_id = _bounded_id(payload.get("id"), field_name="result.id")
    if action_id != expected_id:
        raise ContractError("bad_request", "result id does not match the request")
    ok = payload.get("ok")
    if not isinstance(ok, bool):
        raise ContractError("bad_request", "result.ok must be a boolean")
    if ok:
        _exact_keys(payload, {"type", "id", "ok", "data"}, field_name="result")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ContractError("bad_request", "result.data must be an object")
        return ActionResult(id=action_id, ok=True, data=data)
    _exact_keys(payload, {"type", "id", "ok", "error"}, field_name="result")
    error = payload.get("error")
    if not isinstance(error, dict):
        raise ContractError("bad_request", "result.error must be an object")
    _exact_keys(error, {"code", "message", "retryable"}, field_name="result.error")
    code = _bounded_text(error.get("code"), field_name="error.code", limit=40)
    if code not in ERROR_CODES:
        raise ContractError("bad_request", f"unknown error code {code!r}")
    return ActionResult(
        id=action_id,
        ok=False,
        code=code,
        message=_bounded_text(error.get("message"), field_name="error.message", limit=300),
        retryable=bool(error.get("retryable")),
    )


# --------------------------------------------------------------------- segments
_WIRE_SEGMENTS = {
    SegmentType.TEXT: "text",
    SegmentType.IMAGE: "image",
    SegmentType.AT: "at",
    SegmentType.REPLY: "reply",
    SegmentType.FACE: "face",
    SegmentType.RECORD: "record",
    SegmentType.FILE: "file",
}

_SEGMENT_FIELDS: dict[str, set[str]] = {
    "text": {"type", "text"},
    "image": {"type", "url", "base64"},
    "at": {"type", "qq", "all"},
    "reply": {"type", "id"},
    "face": {"type", "id"},
    "record": {"type", "url", "base64"},
    "file": {"type", "name", "url", "base64"},
}


def _check_base64(value: str) -> str:
    if len(value) > MAX_BASE64_CHARS:
        raise ContractError("payload_too_large", "base64 payload exceeds the contract limit")
    return value


def segments_to_wire(segments: list[MessageSegment]) -> list[dict[str, Any]]:
    """Convert core segments to contract segments, refusing anything v1 cannot carry."""
    if len(segments) > MAX_SEGMENTS:
        raise ContractError("bad_segment", f"more than {MAX_SEGMENTS} segments")
    out: list[dict[str, Any]] = []
    total_text = 0
    for seg in segments:
        wire_type = _WIRE_SEGMENTS.get(seg.type)
        if wire_type is None:
            raise ContractError("bad_segment", f"segment type {seg.type} is not in v1")
        data = seg.data
        if seg.type is SegmentType.TEXT:
            text = _bounded_text(data.get("text", ""), field_name="text", limit=MAX_SEGMENT_TEXT)
            total_text += len(text)
            if total_text > MAX_MESSAGE_TEXT:
                raise ContractError("bad_segment", "message text exceeds the contract limit")
            out.append({"type": "text", "text": text})
            continue
        if seg.type in (SegmentType.IMAGE, SegmentType.RECORD):
            url = str(data.get("url") or "").strip()
            b64 = str(data.get("base64") or "").strip()
            if seg.type is SegmentType.RECORD:
                raw_file = str(data.get("file") or "").strip()
                if raw_file.startswith("base64://"):
                    b64 = raw_file[len("base64://") :]
            if url and b64:
                raise ContractError("bad_segment", f"{wire_type} must carry url or base64, not both")
            if not url and not b64:
                # A path would be read on the end's machine; it never crosses the wire.
                raise ContractError("bad_segment", f"{wire_type} needs url or base64 (paths are refused)")
            if url:
                if not url.lower().startswith(("http://", "https://")):
                    raise ContractError("bad_segment", f"{wire_type}.url must be http(s)")
                out.append({"type": wire_type, "url": url})
            else:
                out.append({"type": wire_type, "base64": _check_base64(b64)})
            continue
        if seg.type is SegmentType.AT:
            # Core segments encode "everyone" as {"qq": "all"} (OneBot's spelling);
            # the contract gives it a boolean field because "all" is not an id.
            if data.get("all") or str(data.get("qq") or "").strip().lower() == "all":
                out.append({"type": "at", "all": True})
            else:
                out.append(
                    {"type": "at", "qq": _bounded_id(data.get("qq"), field_name="at.qq")}
                )
            continue
        if seg.type in (SegmentType.REPLY, SegmentType.FACE):
            out.append({"type": wire_type, "id": _bounded_id(data.get("id"), field_name=f"{wire_type}.id")})
            continue
        if seg.type is SegmentType.FILE:
            name = _bounded_text(data.get("name", ""), field_name="file.name", limit=MAX_NAME_CHARS)
            url = str(data.get("url") or "").strip()
            b64 = str(data.get("base64") or "").strip()
            if not name:
                raise ContractError("bad_segment", "file needs a name")
            if bool(url) == bool(b64):
                raise ContractError("bad_segment", "file needs exactly one of url or base64")
            entry: dict[str, Any] = {"type": "file", "name": name}
            if url:
                if not url.lower().startswith(("http://", "https://")):
                    raise ContractError("bad_segment", "file.url must be http(s)")
                entry["url"] = url
            else:
                entry["base64"] = _check_base64(b64)
            out.append(entry)
            continue
    return out


def _require_one(payload: dict[str, Any], names: tuple[str, ...], *, field_name: str) -> str:
    present = [name for name in names if name in payload]
    if len(present) != 1:
        raise ContractError(
            "bad_segment", f"{field_name} needs exactly one of {', '.join(names)}"
        )
    return present[0]


def segments_from_wire(raw: Any) -> list[MessageSegment]:
    """Parse contract segments into core segments; strict about fields and caps."""
    if not isinstance(raw, list):
        raise ContractError("bad_segment", "segments must be a list")
    if len(raw) > MAX_SEGMENTS:
        raise ContractError("bad_segment", f"more than {MAX_SEGMENTS} segments")
    out: list[MessageSegment] = []
    total_text = 0
    for item in raw:
        if not isinstance(item, dict):
            raise ContractError("bad_segment", "segment must be an object")
        wire_type = item.get("type")
        if not isinstance(wire_type, str) or wire_type not in _SEGMENT_FIELDS:
            raise ContractError("bad_segment", f"unknown segment type {wire_type!r}")
        _no_unknown_keys(item, _SEGMENT_FIELDS[wire_type], field_name=f"segment.{wire_type}")
        if wire_type == "text":
            text = _bounded_text(item.get("text"), field_name="text", limit=MAX_SEGMENT_TEXT)
            total_text += len(text)
            if total_text > MAX_MESSAGE_TEXT:
                raise ContractError("bad_segment", "message text exceeds the contract limit")
            out.append(MessageSegment.text(text))
        elif wire_type == "image":
            which = _require_one(item, ("url", "base64"), field_name="image")
            if which == "url":
                out.append(MessageSegment.image(_bounded_text(item["url"], field_name="image.url", limit=2048)))
            else:
                out.append(MessageSegment.image("", b64=_check_base64(str(item["base64"]))))
        elif wire_type == "record":
            which = _require_one(item, ("url", "base64"), field_name="record")
            if which == "url":
                out.append(MessageSegment.record("", url=_bounded_text(item["url"], field_name="record.url", limit=2048)))
            else:
                out.append(MessageSegment.record(_check_base64(str(item["base64"]))))
        elif wire_type == "at":
            which = _require_one(item, ("qq", "all"), field_name="at")
            if which == "all":
                if item["all"] is not True:
                    raise ContractError("bad_segment", "at.all must be true when present")
                out.append(MessageSegment(SegmentType.AT, {"qq": "all"}))
            else:
                out.append(MessageSegment.at(_bounded_id(item["qq"], field_name="at.qq")))
        elif wire_type == "reply":
            out.append(MessageSegment.reply(_bounded_id(item.get("id"), field_name="reply.id")))
        elif wire_type == "face":
            out.append(
                MessageSegment(SegmentType.FACE, {"id": _bounded_id(item.get("id"), field_name="face.id")})
            )
        elif wire_type == "file":
            name = _bounded_text(item.get("name"), field_name="file.name", limit=MAX_NAME_CHARS)
            which = _require_one(item, ("url", "base64"), field_name="file")
            payload: dict[str, Any] = {"name": name}
            if which == "url":
                payload["url"] = _bounded_text(item["url"], field_name="file.url", limit=2048)
            else:
                payload["base64"] = _check_base64(str(item["base64"]))
            out.append(MessageSegment(SegmentType.FILE, payload))
    return out


# ----------------------------------------------------------------------- messages
@dataclass(frozen=True, slots=True)
class ContractMessage:
    message_id: str
    time: float
    scene: str
    self_id: str
    sender_id: str
    sender_name: str = ""
    sender_card: str = ""
    sender_role: str = "member"
    group_id: str = ""
    group_name: str = ""
    segments: tuple[MessageSegment, ...] = ()


def build_message_event(seq: int, message: ContractMessage) -> dict[str, Any]:
    return {
        "type": "event",
        "event": "message",
        "seq": seq,
        "message": {
            "message_id": message.message_id,
            "time": message.time,
            "scene": message.scene,
            "self_id": message.self_id,
            "sender": {
                "user_id": message.sender_id,
                "nickname": message.sender_name,
                "card": message.sender_card,
                "role": message.sender_role,
            },
            "group_id": message.group_id,
            "group_name": message.group_name,
            "segments": segments_to_wire(list(message.segments)),
        },
    }


def parse_message_event(payload: dict[str, Any]) -> tuple[int, ContractMessage]:
    if payload.get("event") != "message":
        raise ContractError("bad_request", "expected a message event")
    _exact_keys(payload, {"type", "event", "seq", "message"}, field_name="event")
    seq = payload.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise ContractError("bad_request", "event.seq must be a positive integer")
    message = payload.get("message")
    if not isinstance(message, dict):
        raise ContractError("bad_request", "event.message must be an object")
    _exact_keys(
        message,
        {
            "message_id",
            "time",
            "scene",
            "self_id",
            "sender",
            "group_id",
            "group_name",
            "segments",
        },
        field_name="event.message",
    )
    scene = message.get("scene")
    if scene not in ("group", "private"):
        raise ContractError("bad_request", "message.scene must be group or private")
    sender = message.get("sender")
    if not isinstance(sender, dict):
        raise ContractError("bad_request", "message.sender must be an object")
    _exact_keys(sender, {"user_id", "nickname", "card", "role"}, field_name="message.sender")
    role = sender.get("role", "member")
    if role not in ("owner", "admin", "member"):
        raise ContractError("bad_request", "sender.role must be owner/admin/member")
    time_value = message.get("time")
    if not isinstance(time_value, (int, float)) or isinstance(time_value, bool):
        raise ContractError("bad_request", "message.time must be a number")
    group_id = _bounded_text(message.get("group_id", ""), field_name="group_id", limit=MAX_ID_CHARS)
    if scene == "group" and not group_id:
        raise ContractError("bad_request", "a group message needs group_id")
    return seq, ContractMessage(
        message_id=_bounded_id(message.get("message_id"), field_name="message_id"),
        time=float(time_value),
        scene=scene,
        self_id=_bounded_text(message.get("self_id", ""), field_name="self_id", limit=MAX_ID_CHARS),
        sender_id=_bounded_id(sender.get("user_id"), field_name="sender.user_id"),
        sender_name=_bounded_text(
            sender.get("nickname", ""), field_name="sender.nickname", limit=MAX_NAME_CHARS
        ),
        sender_card=_bounded_text(
            sender.get("card", ""), field_name="sender.card", limit=MAX_NAME_CHARS
        ),
        sender_role=role,
        group_id=group_id,
        group_name=_bounded_text(
            message.get("group_name", ""), field_name="group_name", limit=MAX_NAME_CHARS
        ),
        segments=tuple(segments_from_wire(message.get("segments"))),
    )


def build_heartbeat(seq: int, *, self_id: str, nickname: str = "", time_value: float = 0.0) -> dict[str, Any]:
    return {
        "type": "event",
        "event": "heartbeat",
        "seq": seq,
        "time": float(time_value),
        "self": {"user_id": self_id, "nickname": nickname},
    }


def parse_heartbeat(payload: dict[str, Any]) -> tuple[int, str, str]:
    _exact_keys(payload, {"type", "event", "seq", "time", "self"}, field_name="heartbeat")
    seq = payload.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise ContractError("bad_request", "heartbeat.seq must be a positive integer")
    who = payload.get("self")
    if not isinstance(who, dict):
        raise ContractError("bad_request", "heartbeat.self must be an object")
    _exact_keys(who, {"user_id", "nickname"}, field_name="heartbeat.self")
    return (
        seq,
        _bounded_text(who.get("user_id", ""), field_name="self.user_id", limit=MAX_ID_CHARS),
        _bounded_text(who.get("nickname", ""), field_name="self.nickname", limit=MAX_NAME_CHARS),
    )


def wire_action_capability(action: str) -> str:
    return ACTION_CAPABILITY.get(action, "")
