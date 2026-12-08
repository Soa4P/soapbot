"""soapbot protocol v1: the wire contract itself.

These are contract tests, not adapter tests: every case here is a frame that must be
refused (or a field that must round-trip) regardless of which protocol end sent it.
The strictness is the security property — a lenient parser turns a malformed peer into
a pipeline event.
"""

from __future__ import annotations

import json

import pytest

import soapbot.protocol.contract as contract
from soapbot.core.message import MessageSegment, SegmentType


# ------------------------------------------------------------------ frames
def test_a_frame_must_be_json_and_an_object() -> None:
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_frame("{not json")
    assert exc.value.code == "bad_json"
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_frame(b"[1, 2, 3]")
    assert exc.value.code == "bad_request"


def test_an_oversized_frame_is_refused_before_parsing() -> None:
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_frame("x" * (contract.MAX_FRAME_BYTES + 1))
    assert exc.value.code == "payload_too_large"


def test_a_deeply_nested_frame_is_refused() -> None:
    deep = json.dumps({"a": [[[[[[[[[[[[[[[[[[[[1]]]]]]]]]]]]]]]]]]]]})
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_frame(deep)
    assert exc.value.code == "too_deep"


# ---------------------------------------------------------------- handshake
def test_hello_round_trips() -> None:
    hello = contract.parse_hello(contract.parse_frame(json.dumps(contract.build_hello(client_version="1.2.3"))))
    assert hello.version == contract.PROTOCOL_VERSION
    assert hello.client_version == "1.2.3"


def test_a_wrong_version_is_refused() -> None:
    payload = contract.build_hello()
    payload["version"] = 99
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_hello(payload)
    assert exc.value.code == "version_mismatch"


def test_a_wrong_protocol_name_is_refused() -> None:
    payload = contract.build_hello()
    payload["protocol"] = "onebot"
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_hello(payload)
    assert exc.value.code == "bad_request"


def test_an_unknown_capability_is_refused() -> None:
    payload = contract.build_hello()
    payload["capabilities"] = ["send.magic"]
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_hello(payload)
    assert exc.value.code == "bad_request"


def test_hello_ok_round_trips_and_names_the_implementation() -> None:
    frame = contract.build_hello_ok(
        user_id="10000",
        nickname="end",
        capabilities=frozenset({"events.group", "send.text"}),
    )
    ok = contract.parse_hello_ok(contract.parse_frame(json.dumps(frame)))
    assert ok.user_id == "10000"
    assert "events.group" in ok.capabilities


def test_hello_ok_with_a_different_version_is_refused() -> None:
    frame = contract.build_hello_ok(user_id="1", capabilities=frozenset())
    frame["version"] = 2
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_hello_ok(frame)
    assert exc.value.code == "version_mismatch"


# ------------------------------------------------------------------ actions
def test_unknown_actions_are_refused_at_build_and_parse() -> None:
    with pytest.raises(contract.ContractError) as exc:
        contract.build_action("id", "shell", {})
    assert exc.value.code == "unsupported_action"

    parsed = contract.parse_frame(json.dumps(contract.build_action("id", "send_message", {})))
    parsed["action"] = "shell"
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_action(parsed)
    assert exc.value.code == "unsupported_action"


def test_a_result_must_match_the_request_id() -> None:
    frame = contract.build_result("a", ok=True, data={"message_id": "1"})
    with pytest.raises(contract.ContractError) as exc:
        contract.parse_result(frame, expected_id="b")
    assert exc.value.code == "bad_request"


def test_result_errors_use_known_codes_only() -> None:
    frame = contract.build_result("a", ok=False, code="made_up", message="x")
    parsed = contract.parse_result(frame, expected_id="a")
    # build_result normalises an unknown code rather than forwarding it.
    assert parsed.code == "internal"

    raw = {"type": "result", "id": "a", "ok": False, "error": {"code": "made_up", "message": "x", "retryable": False}}
    with pytest.raises(contract.ContractError):
        contract.parse_result(raw, expected_id="a")


# ----------------------------------------------------------------- segments
def test_a_text_segment_round_trips() -> None:
    wire = contract.segments_to_wire([MessageSegment.text("hello")])
    assert wire == [{"type": "text", "text": "hello"}]
    assert contract.segments_from_wire(wire)[0].data["text"] == "hello"


def test_an_image_may_carry_a_url_or_base64_but_never_a_path() -> None:
    assert contract.segments_to_wire([MessageSegment.image("https://x/y.png")]) == [
        {"type": "image", "url": "https://x/y.png"}
    ]
    assert contract.segments_to_wire([MessageSegment.image("", b64="QUJD")]) == [
        {"type": "image", "base64": "QUJD"}
    ]
    with pytest.raises(contract.ContractError) as exc:
        contract.segments_to_wire([MessageSegment.image("", path="/etc/passwd")])
    assert exc.value.code == "bad_segment"
    with pytest.raises(contract.ContractError):
        contract.segments_to_wire([MessageSegment.image("file:///etc/passwd")])


def test_a_segment_with_both_url_and_base64_is_refused() -> None:
    with pytest.raises(contract.ContractError):
        contract.segments_from_wire([{"type": "image", "url": "https://x", "base64": "QUJD"}])


def test_at_and_all_are_mutually_exclusive() -> None:
    assert contract.segments_to_wire([MessageSegment.at("123")]) == [{"type": "at", "qq": "123"}]
    assert contract.segments_to_wire([MessageSegment(SegmentType.AT, {"qq": "all"})]) == [
        {"type": "at", "all": True}
    ]
    with pytest.raises(contract.ContractError):
        contract.segments_from_wire([{"type": "at", "qq": "1", "all": True}])
    with pytest.raises(contract.ContractError):
        contract.segments_from_wire([{"type": "at", "all": False}])


def test_integer_ids_from_core_segments_are_coerced() -> None:
    """``MessageSegment.at(123)`` is public API; a TypeError at send time would be ours."""
    assert contract.segments_to_wire([MessageSegment.at(123)]) == [{"type": "at", "qq": "123"}]
    face = MessageSegment(SegmentType.FACE, {"id": 14})
    assert contract.segments_to_wire([face]) == [{"type": "face", "id": "14"}]


def test_a_record_may_carry_base64_through_the_core_file_field() -> None:
    wire = contract.segments_to_wire([MessageSegment.record("QUJD")])
    assert wire == [{"type": "record", "base64": "QUJD"}]


def test_unknown_segment_fields_and_types_are_refused() -> None:
    with pytest.raises(contract.ContractError) as exc:
        contract.segments_from_wire([{"type": "text", "text": "x", "path": "/tmp"}])
    assert exc.value.code == "bad_request"
    with pytest.raises(contract.ContractError) as exc:
        contract.segments_from_wire([{"type": "video", "url": "https://x"}])
    assert exc.value.code == "bad_segment"


def test_segment_and_text_limits_are_enforced() -> None:
    too_many = [MessageSegment.text("x") for _ in range(contract.MAX_SEGMENTS + 1)]
    with pytest.raises(contract.ContractError):
        contract.segments_to_wire(too_many)
    too_long = [MessageSegment.text("x" * (contract.MAX_SEGMENT_TEXT + 1))]
    with pytest.raises(contract.ContractError):
        contract.segments_to_wire(too_long)


def test_file_segments_need_a_name_and_one_source() -> None:
    wire = contract.segments_to_wire(
        [MessageSegment(SegmentType.FILE, {"name": "a.txt", "url": "https://x/a.txt"})]
    )
    assert wire == [{"type": "file", "name": "a.txt", "url": "https://x/a.txt"}]
    with pytest.raises(contract.ContractError):
        contract.segments_to_wire([MessageSegment(SegmentType.FILE, {"name": "a.txt"})])


# ------------------------------------------------------------------ messages
def _message(**overrides) -> contract.ContractMessage:
    base = {
        "message_id": "m1",
        "time": 100.0,
        "scene": "group",
        "self_id": "10000",
        "sender_id": "20001",
        "sender_name": "bob",
        "sender_role": "member",
        "group_id": "123456",
        "group_name": "g",
        "segments": (MessageSegment.text("hi"),),
    }
    base.update(overrides)
    return contract.ContractMessage(**base)


def test_a_message_event_round_trips() -> None:
    frame = contract.build_message_event(1, _message())
    seq, parsed = contract.parse_message_event(contract.parse_frame(json.dumps(frame)))
    assert seq == 1
    assert parsed.message_id == "m1"
    assert parsed.scene == "group"
    assert parsed.sender_id == "20001"
    assert parsed.group_id == "123456"
    assert parsed.segments[0].data["text"] == "hi"


def test_a_group_message_without_a_group_id_is_refused() -> None:
    frame = contract.build_message_event(1, _message(group_id=""))
    with pytest.raises(contract.ContractError):
        contract.parse_message_event(frame)


def test_message_fields_are_bounded_and_known() -> None:
    frame = contract.build_message_event(1, _message())
    frame["message"]["extra"] = "x"
    with pytest.raises(contract.ContractError):
        contract.parse_message_event(frame)

    frame = contract.build_message_event(1, _message(sender_role="god"))
    with pytest.raises(contract.ContractError):
        contract.parse_message_event(frame)

    frame = contract.build_message_event(0, _message())
    with pytest.raises(contract.ContractError):
        contract.parse_message_event(frame)


def test_a_heartbeat_round_trips() -> None:
    frame = contract.build_heartbeat(3, self_id="1", nickname="n", time_value=5.0)
    seq, user_id, nickname = contract.parse_heartbeat(frame)
    assert (seq, user_id, nickname) == (3, "1", "n")
