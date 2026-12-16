"""Conformance suite for soapbot protocol v1 ends.

An operator runs this before trusting a protocol end; CI runs it against the
reference end so the contract and the reference implementation cannot drift apart.
The suite is deliberately independent of the adapter: it speaks the wire protocol
itself, so a bug shared by adapter and end cannot make the check pass.

Checks are pass/fail/skip. ``send_message`` is skipped unless the operator names a
target: on a real end that action delivers a message, and a conformance run must not
send anything the operator did not ask for.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from soapbot.protocol import contract

#: What each check proves, in the terms a server implementer needs. Printed by
#: ``--verbose`` next to the observed result so a failure says which half of the
#: contract broke (close code, frame shape, field set) instead of only "fail".
EXPECTED: dict[str, str] = {
    "auth.wrong_token_rejected": "close 1008 (or HTTP 4xx) before any hello_ok",
    "auth.missing_token_rejected": "close 1008 (or HTTP 4xx) when no Authorization header is sent",
    "transport.wrong_path_rejected": "close 1008 for a path other than /v1",
    "transport.deep_frame_rejected": "close 1008/1009 for JSON nested beyond the depth limit",
    "transport.single_client_enforced": "second connection gets 1013; the first keeps working",
    "handshake.version_and_capabilities": "hello_ok with self.user_id and a capability set",
    "handshake.version_mismatch_rejected": "error frame code=version_mismatch then close 1008",
    "handshake.action_before_hello_rejected": "close 1008 (or an error) without ever sending hello_ok",
    "actions.login_and_group_lookup": "ok results for get_login_info/get_group_info/get_group_member_info",
    "actions.unknown_action_rejected": "result ok=false code=unsupported_action (or close 1008/1011)",
    "actions.segment_path_rejected": "result ok=false bad_segment/bad_request for a path segment",
    "transport.oversized_frame_rejected": "close 1009 or 1008 for a frame over 1 MiB",
    "actions.send_message": "ok result with a non-empty data.message_id",
    "events.message_delivery": "event=message with monotonic seq and a valid message object",
}


@dataclass
class Check:
    name: str
    status: str  # "pass" | "fail" | "skip"
    detail: str = ""
    expected: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "expected": self.expected,
        }


@dataclass
class ConformanceReport:
    url: str
    checks: list[Check] = field(default_factory=list)
    implementation: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(check.status != "fail" for check in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "url": self.url,
            "implementation": self.implementation,
            "counts": {
                "pass": sum(1 for c in self.checks if c.status == "pass"),
                "fail": sum(1 for c in self.checks if c.status == "fail"),
                "skip": sum(1 for c in self.checks if c.status == "skip"),
            },
            "checks": [check.to_dict() for check in self.checks],
        }


def _path_for(url: str, path: str) -> str:
    base = url.split("?", 1)[0].rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return f"{base}{path}"


async def _open(url: str, token: str) -> Any:
    return await connect(
        url,
        additional_headers={"Authorization": f"Bearer {token}"},
        max_size=contract.MAX_FRAME_BYTES,
        open_timeout=10,
        ping_interval=None,
    )


async def _expect_closed(ws: Any, *, timeout: float = 5.0) -> int:
    """Wait for the end to close the connection; return the close code."""
    try:
        await asyncio.wait_for(ws.recv(), timeout=timeout)
    except ConnectionClosed as exc:
        return exc.code
    raise AssertionError("the end sent data where a close was expected")


async def run_conformance(
    url: str,
    token: str,
    *,
    send_test: str = "",
    wait_event: float = 0.0,
) -> ConformanceReport:
    """Run every check against ``url``. Never raises for a failed check."""
    report = ConformanceReport(url=url)

    async def check(name: str, coro: Any, *, timeout: float = 30) -> None:
        expected = EXPECTED.get(name, "")
        try:
            detail = await asyncio.wait_for(coro, timeout=timeout)
            report.checks.append(Check(name, "pass", str(detail or ""), expected))
        except AssertionError as exc:
            report.checks.append(Check(name, "fail", str(exc), expected))
        except (TimeoutError, ConnectionClosed, InvalidStatus, OSError) as exc:
            report.checks.append(Check(name, "fail", f"{type(exc).__name__}: {exc}", expected))
        except contract.ContractError as exc:
            report.checks.append(Check(name, "fail", f"{exc.code}: {exc}", expected))
        except Exception as exc:
            report.checks.append(Check(name, "fail", f"{type(exc).__name__}: {exc}", expected))

    async def wrong_token() -> str:
        try:
            ws = await _open(url, token + "-wrong")
        except InvalidStatus as exc:
            # Rejecting the upgrade outright is also a valid refusal.
            return f"HTTP {exc.response.status_code}"
        try:
            code = await _expect_closed(ws)
            if code != 1008:
                raise AssertionError(f"wrong token closed with {code}, expected 1008")
            return "closed 1008"
        finally:
            await ws.close()

    async def wrong_path() -> str:
        try:
            ws = await _open(_path_for(url, "/not-v1"), token)
        except InvalidStatus as exc:
            return f"HTTP {exc.response.status_code}"
        try:
            code = await _expect_closed(ws)
            if code != 1008:
                raise AssertionError(f"wrong path closed with {code}, expected 1008")
            return "closed 1008"
        finally:
            await ws.close()

    async def handshake() -> str:
        ws = await _open(url, token)
        try:
            await ws.send(json.dumps(contract.build_hello(client_version="conformance")))
            hello_ok = contract.parse_hello_ok(contract.parse_frame(await ws.recv()))
            report.implementation = {
                "self_id": hello_ok.user_id,
                "nickname": hello_ok.nickname,
                "capabilities": ",".join(sorted(hello_ok.capabilities)),
            }
            return f"{len(hello_ok.capabilities)} capabilities"
        finally:
            await ws.close()

    async def version_mismatch() -> str:
        ws = await _open(url, token)
        try:
            bad = contract.build_hello()
            bad["version"] = contract.PROTOCOL_VERSION + 1
            await ws.send(json.dumps(bad))
            try:
                frame = contract.parse_frame(await asyncio.wait_for(ws.recv(), timeout=5))
            except ConnectionClosed as exc:
                if exc.code == 1008:
                    return "closed 1008"
                raise AssertionError(f"version mismatch closed with {exc.code}") from exc
            if frame.get("type") != "error" or frame.get("code") != "version_mismatch":
                raise AssertionError(f"unexpected answer to a wrong version: {frame!r}")
            return "error frame version_mismatch"
        finally:
            await ws.close()

    async def actions() -> str:
        ws = await _open(url, token)
        try:
            await ws.send(json.dumps(contract.build_hello()))
            contract.parse_hello_ok(contract.parse_frame(await ws.recv()))
            info = await _action(ws, "get_login_info", {})
            if not info.ok or not info.data.get("user_id"):
                raise AssertionError(f"get_login_info failed: {info.code} {info.message}")
            group = await _action(ws, "get_group_info", {"group_id": "1"})
            if not group.ok:
                raise AssertionError(f"get_group_info failed: {group.code}")
            member = await _action(
                ws, "get_group_member_info", {"group_id": "1", "user_id": "1"}
            )
            if not member.ok:
                raise AssertionError(f"get_group_member_info failed: {member.code}")
            return "three actions answered"
        finally:
            await ws.close()

    async def unknown_action() -> str:
        ws = await _open(url, token)
        try:
            await ws.send(json.dumps(contract.build_hello()))
            contract.parse_hello_ok(contract.parse_frame(await ws.recv()))
            await ws.send(
                json.dumps({"type": "action", "id": "conf-unknown", "action": "nope", "params": {}})
            )
            try:
                frame = contract.parse_frame(await asyncio.wait_for(ws.recv(), timeout=5))
            except ConnectionClosed as exc:
                if exc.code in (1008, 1011):
                    return f"closed {exc.code}"
                raise AssertionError(f"unknown action closed with {exc.code}") from exc
            if frame.get("type") != "result" or frame.get("ok") is not False:
                raise AssertionError(f"unknown action not refused: {frame!r}")
            return "result error"
        finally:
            await ws.close()

    async def oversized() -> str:
        ws = await _open(url, token)
        try:
            await ws.send(json.dumps(contract.build_hello()))
            contract.parse_hello_ok(contract.parse_frame(await ws.recv()))
            try:
                await ws.send("x" * (contract.MAX_FRAME_BYTES + 1024))
            except ConnectionClosed as exc:
                # The transport may notice the closure while the send is in flight.
                if exc.code in (1009, 1008):
                    return f"closed {exc.code}"
                raise AssertionError(f"oversized frame closed with {exc.code}") from exc
            code = await _expect_closed(ws, timeout=10)
            if code not in (1009, 1008):
                raise AssertionError(f"oversized frame closed with {code}")
            return f"closed {code}"
        finally:
            await ws.close()

    async def missing_token() -> str:
        try:
            ws = await connect(
                url,
                max_size=contract.MAX_FRAME_BYTES,
                open_timeout=10,
                ping_interval=None,
            )
        except InvalidStatus as exc:
            return f"HTTP {exc.response.status_code}"
        try:
            code = await _expect_closed(ws)
            if code != 1008:
                raise AssertionError(f"missing token closed with {code}, expected 1008")
            return "closed 1008"
        finally:
            await ws.close()

    async def deep_frame() -> str:
        """Depth is checked before parsing; a 20-deep frame must not be walked."""
        ws = await _open(url, token)
        try:
            await ws.send(json.dumps(contract.build_hello()))
            contract.parse_hello_ok(contract.parse_frame(await ws.recv()))
            nested: Any = "leaf"
            for _ in range(20):
                nested = [nested]
            await ws.send(
                json.dumps(
                    {
                        "type": "action",
                        "id": "conf-deep",
                        "action": "get_login_info",
                        "params": {"x": nested},
                    }
                )
            )
            code = await _expect_closed(ws, timeout=10)
            if code not in (1008, 1009):
                raise AssertionError(f"deep frame closed with {code}, expected 1008/1009")
            return f"closed {code}"
        finally:
            await ws.close()

    async def single_client() -> str:
        first = await _open(url, token)
        second = None
        try:
            await first.send(json.dumps(contract.build_hello()))
            contract.parse_hello_ok(contract.parse_frame(await first.recv()))
            second = await _open(url, token)
            code = await _expect_closed(second, timeout=5)
            if code != 1013:
                raise AssertionError(f"second client closed with {code}, expected 1013")
            result = await _action(first, "get_login_info", {})
            if not result.ok:
                raise AssertionError("the first client stopped working after a second arrived")
            return "second closed 1013, first still served"
        finally:
            if second is not None:
                await second.close()
            await first.close()

    async def before_hello() -> str:
        ws = await _open(url, token)
        try:
            await ws.send(
                json.dumps(contract.build_action("conf-early", "get_login_info", {}))
            )
            while True:
                try:
                    frame = contract.parse_frame(
                        await asyncio.wait_for(ws.recv(), timeout=5)
                    )
                except ConnectionClosed as exc:
                    if exc.code != 1008:
                        raise AssertionError(
                            f"pre-hello action closed with {exc.code}, expected 1008"
                        ) from exc
                    return "closed 1008 before hello_ok"
                if frame.get("type") == "hello_ok":
                    raise AssertionError("the end answered hello_ok before reading hello")
        finally:
            await ws.close()

    async def segment_path() -> str:
        """A host path in a segment is a contract violation, not something to read."""
        ws = await _open(url, token)
        try:
            await ws.send(json.dumps(contract.build_hello()))
            contract.parse_hello_ok(contract.parse_frame(await ws.recv()))
            result = await _action(
                ws,
                "send_message",
                {
                    "scene": "group",
                    "target": "1",
                    "segments": [{"type": "image", "path": "/etc/passwd"}],
                },
            )
            if result.ok:
                raise AssertionError("a segment with a host path was accepted")
            if result.code not in ("bad_segment", "bad_request"):
                raise AssertionError(f"path segment refused with {result.code!r}")
            return f"refused {result.code}"
        finally:
            await ws.close()

    async def send_message() -> str:
        if not send_test:
            return "skipped: pass --send-test target to enable"
        scene, _, target = send_test.partition(":")
        if scene not in ("group", "private") or not target:
            raise AssertionError("--send-test must look like group:123 or private:456")
        ws = await _open(url, token)
        try:
            await ws.send(json.dumps(contract.build_hello()))
            contract.parse_hello_ok(contract.parse_frame(await ws.recv()))
            result = await _action(
                ws,
                "send_message",
                {
                    "scene": scene,
                    "target": target,
                    "segments": [{"type": "text", "text": "soapbot conformance check"}],
                },
            )
            if not result.ok or not result.data.get("message_id"):
                raise AssertionError(f"send_message failed: {result.code} {result.message}")
            return f"message_id={result.data['message_id']}"
        finally:
            await ws.close()

    async def event_delivery() -> str:
        if wait_event <= 0:
            return "skipped: pass --wait-event SECONDS to enable"
        ws = await _open(url, token)
        try:
            await ws.send(json.dumps(contract.build_hello()))
            contract.parse_hello_ok(contract.parse_frame(await ws.recv()))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + wait_event
            while (remaining := deadline - loop.time()) > 0:
                # Bounded by the deadline itself: an end that sends nothing must fail
                # with this check's message, not hang until the outer check timeout.
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except TimeoutError:
                    break
                except ConnectionClosed as exc:
                    raise AssertionError(f"connection closed while waiting: {exc.code}") from exc
                frame = contract.parse_frame(raw)
                if frame.get("type") != "event" or frame.get("event") != "message":
                    continue
                seq, message = contract.parse_message_event(frame)
                return f"seq={seq} scene={message.scene}"
            raise AssertionError(f"no message event within {wait_event:.0f}s")
        finally:
            await ws.close()

    async def _action(ws: Any, action: str, params: dict[str, Any]) -> contract.ActionResult:
        action_id = f"conf-{action}"
        await ws.send(json.dumps(contract.build_action(action_id, action, params)))
        while True:
            frame = contract.parse_frame(await asyncio.wait_for(ws.recv(), timeout=10))
            if frame.get("type") == "event":
                continue  # a live end may interleave events; results are what we wait for
            return contract.parse_result(frame, expected_id=action_id)

    await check("auth.wrong_token_rejected", wrong_token())
    await check("auth.missing_token_rejected", missing_token())
    await check("transport.wrong_path_rejected", wrong_path())
    await check("transport.deep_frame_rejected", deep_frame())
    await check("transport.single_client_enforced", single_client())
    await check("handshake.version_and_capabilities", handshake())
    await check("handshake.version_mismatch_rejected", version_mismatch())
    await check("handshake.action_before_hello_rejected", before_hello())
    await check("actions.login_and_group_lookup", actions())
    await check("actions.unknown_action_rejected", unknown_action())
    await check("actions.segment_path_rejected", segment_path())
    await check("transport.oversized_frame_rejected", oversized())
    # ``send_message`` is the one check with a real side effect, so it is opt-in.
    if send_test:
        await check("actions.send_message", send_message())
    else:
        report.checks.append(
            Check(
                "actions.send_message",
                "skip",
                "pass --send-test target",
                EXPECTED["actions.send_message"],
            )
        )
    if wait_event > 0:
        # The operator's wait is the budget; the default 30s would cut a longer wait
        # short (the documented ``--wait-event 30`` hit it exactly).
        await check("events.message_delivery", event_delivery(), timeout=wait_event + 10)
    else:
        report.checks.append(
            Check(
                "events.message_delivery",
                "skip",
                "pass --wait-event SECONDS",
                EXPECTED["events.message_delivery"],
            )
        )
    return report
