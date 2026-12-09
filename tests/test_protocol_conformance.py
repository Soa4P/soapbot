"""The conformance suite, and proof that it is not vacuous.

A gate that passes everything is indistinguishable from no gate. These tests run the
suite against the reference end (must be clean) and against deliberately broken ends
(must fail exactly the check that describes the break).
"""

from __future__ import annotations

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
    ) -> None:
        self.check_token = check_token
        self.check_path = check_path
        self.check_version = check_version
        self.refuse_unknown = refuse_unknown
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
                elif action in ("get_group_info", "get_group_member_info", "send_message"):
                    answer = contract.build_result(action_id, ok=True, data={"message_id": "1"})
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
