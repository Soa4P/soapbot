"""The conformance suite, and proof that it is not vacuous.

A gate that passes everything is indistinguishable from no gate. These tests run the
suite against the reference end (must be clean) and against deliberately broken ends
(must fail exactly the check that describes the break).
"""

from __future__ import annotations

import asyncio
import contextlib
import json

from websockets.asyncio.server import serve

from soapbot.protocol import contract
from soapbot.protocol.conformance import run_conformance
from soapbot.protocol.reference_end import ReferenceProtocolEnd

TOKEN = "conf-token"


async def test_the_reference_end_passes_every_check() -> None:
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    try:
        report = await run_conformance(end.url, TOKEN)
        assert report.ok, [c.to_dict() for c in report.checks if c.status == "fail"]
        assert report.implementation["self_id"] == "10000"
        assert all(check.status != "fail" for check in report.checks)
        assert any(check.status == "pass" for check in report.checks)
        # Every check carries the behaviour it expects, so --verbose can explain a
        # failure instead of only printing "fail".
        assert all(check.expected for check in report.checks)
    finally:
        await end.stop()


def test_the_report_shape_is_stable() -> None:
    from soapbot.protocol.conformance import Check, ConformanceReport

    report = ConformanceReport(
        url="ws://x/v1",
        checks=[Check("a", "pass", expected="x"), Check("b", "fail", "why", "y")],
        implementation={"self_id": "1"},
    )
    body = report.to_dict()
    assert body["ok"] is False
    assert body["counts"] == {"pass": 1, "fail": 1, "skip": 0}
    assert body["checks"][1]["detail"] == "why"
    assert body["checks"][1]["expected"] == "y"


class _BrokenEnd:
    """A hand-rolled end with individual contract properties switched off."""

    def __init__(
        self,
        *,
        check_token: bool = True,
        check_path: bool = True,
        check_version: bool = True,
        refuse_unknown: bool = True,
        send_message_id: bool = True,
    ) -> None:
        self.check_token = check_token
        self.check_path = check_path
        self.check_version = check_version
        self.refuse_unknown = refuse_unknown
        self.send_message_id = send_message_id
        self._server = None
        self.port = 0

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v1"

    async def start(self) -> None:
        self._server = await serve(
            self._handle, "127.0.0.1", 0, max_size=contract.MAX_FRAME_BYTES, ping_interval=None
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, ws) -> None:
        if self.check_token:
            header = ws.request.headers.get("Authorization", "")
            if header != f"Bearer {TOKEN}":
                await ws.close(code=1008, reason="unauthorized")
                return
        if self.check_path and ws.request.path != "/v1":
            await ws.close(code=1008, reason="wrong path")
            return
        try:
            hello = contract.parse_frame(await ws.recv())
        except contract.ContractError:
            await ws.close(code=1008)
            return
        if self.check_version and hello.get("version") != contract.PROTOCOL_VERSION:
            await ws.send(
                json.dumps({"type": "error", "code": "version_mismatch", "message": "no"})
            )
            await ws.close(code=1008)
            return
        await ws.send(
            json.dumps(
                contract.build_hello_ok(
                    user_id="9",
                    capabilities=frozenset({"events.group", "send.text"}),
                )
            )
        )
        try:
            async for raw in ws:
                frame = contract.parse_frame(raw)
                action_id = str(frame.get("id") or "")
                action = frame.get("action")
                if action == "get_login_info":
                    answer = contract.build_result(action_id, ok=True, data={"user_id": "9"})
                elif action in ("get_group_info", "get_group_member_info"):
                    answer = contract.build_result(action_id, ok=True, data={"message_id": "1"})
                elif action == "send_message":
                    # The defect when switched off: "ok" with nothing to reply to or recall.
                    data = {"message_id": "1"} if self.send_message_id else {}
                    answer = contract.build_result(action_id, ok=True, data=data)
                elif self.refuse_unknown:
                    answer = contract.build_result(
                        action_id, ok=False, code="unsupported_action", message=str(action)
                    )
                else:
                    # The defect: an unknown action reported as success.
                    answer = contract.build_result(action_id, ok=True, data={})
                await ws.send(json.dumps(answer))
        except Exception:
            pass


async def test_a_permissive_token_check_is_caught() -> None:
    end = _BrokenEnd(check_token=False)
    await end.start()
    try:
        report = await run_conformance(end.url, TOKEN)
        failed = {check.name for check in report.checks if check.status == "fail"}
        assert "auth.wrong_token_rejected" in failed
        assert report.ok is False
    finally:
        await end.stop()


async def test_a_skipped_path_check_is_caught() -> None:
    end = _BrokenEnd(check_path=False)
    await end.start()
    try:
        report = await run_conformance(end.url, TOKEN)
        failed = {check.name for check in report.checks if check.status == "fail"}
        assert "transport.wrong_path_rejected" in failed
    finally:
        await end.stop()


async def test_an_end_that_ignores_the_version_is_caught() -> None:
    end = _BrokenEnd(check_version=False)
    await end.start()
    try:
        report = await run_conformance(end.url, TOKEN)
        failed = {check.name for check in report.checks if check.status == "fail"}
        assert "handshake.version_mismatch_rejected" in failed
    finally:
        await end.stop()


async def test_fake_success_on_an_unknown_action_is_caught() -> None:
    end = _BrokenEnd(refuse_unknown=False)
    await end.start()
    try:
        report = await run_conformance(end.url, TOKEN)
        failed = {check.name for check in report.checks if check.status == "fail"}
        assert "actions.unknown_action_rejected" in failed
    finally:
        await end.stop()


# --------------------------------------------------------------- opt-in checks
# ``--send-test`` and ``--wait-event`` are what an operator runs to prove real traffic
# (docs/protocol-server-checklist.md step 3). Without these tests neither path had ever
# executed: a silent end hung to the outer 30s timeout and the documented
# ``--wait-event 30`` reported a bare TimeoutError instead of the check's own message.

_CONFORMANCE_TEXT = "soapbot conformance check"


async def _push_after_send_check(end: ReferenceProtocolEnd) -> None:
    """Keep pushing one inbound message once the suite has sent its test message.

    The event check is the only one after ``send_message``, so gating on the sent text
    keeps events away from the handshake checks, which read the frame after ``hello``
    literally. The end only exposes a client after ``hello_ok``, and ``_push`` refuses
    when there is none, so a push can never land before a handshake completes.
    """
    while not any(m.text() == _CONFORMANCE_TEXT for m in end.sent_messages):
        await asyncio.sleep(0.02)
    while True:
        with contextlib.suppress(Exception):
            await end.push_group_message("inbound from the end")
        await asyncio.sleep(0.05)


async def test_send_and_event_checks_pass_against_the_reference_end() -> None:
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    pusher = asyncio.create_task(_push_after_send_check(end))
    try:
        report = await run_conformance(end.url, TOKEN, send_test="group:123456", wait_event=5)
        by_name = {check.name: check for check in report.checks}
        assert by_name["actions.send_message"].status == "pass", by_name["actions.send_message"]
        assert by_name["actions.send_message"].detail.startswith("message_id=ref-")
        assert by_name["events.message_delivery"].status == "pass", by_name[
            "events.message_delivery"
        ]
        assert "scene=group" in by_name["events.message_delivery"].detail
        assert report.ok, [c.to_dict() for c in report.checks if c.status == "fail"]
        assert all(check.status != "skip" for check in report.checks)
        sent = [m for m in end.sent_messages if m.text() == _CONFORMANCE_TEXT]
        assert [(m.scene, m.target) for m in sent] == [("group", "123456")]
    finally:
        pusher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pusher
        await end.stop()


async def test_a_malformed_send_target_fails_without_sending() -> None:
    end = ReferenceProtocolEnd(token=TOKEN)
    await end.start()
    try:
        report = await run_conformance(end.url, TOKEN, send_test="channel:1")
        by_name = {check.name: check for check in report.checks}
        assert by_name["actions.send_message"].status == "fail"
        assert "group:123 or private:456" in by_name["actions.send_message"].detail
        assert not any(m.text() == _CONFORMANCE_TEXT for m in end.sent_messages)
    finally:
        await end.stop()


async def test_a_silent_end_fails_the_event_check_within_the_wait() -> None:
    end = _BrokenEnd()
    await end.start()
    try:
        started = asyncio.get_running_loop().time()
        report = await run_conformance(end.url, TOKEN, wait_event=0.5)
        by_name = {check.name: check for check in report.checks}
        delivery = by_name["events.message_delivery"]
        assert delivery.status == "fail"
        # The check's own verdict, not the outer timeout's bare TimeoutError.
        assert "no message event within" in delivery.detail, delivery.detail
        assert asyncio.get_running_loop().time() - started < 25
    finally:
        await end.stop()


async def test_a_send_without_a_message_id_is_caught() -> None:
    end = _BrokenEnd(send_message_id=False)
    await end.start()
    try:
        report = await run_conformance(end.url, TOKEN, send_test="group:1")
        failed = {check.name for check in report.checks if check.status == "fail"}
        assert "actions.send_message" in failed
    finally:
        await end.stop()
