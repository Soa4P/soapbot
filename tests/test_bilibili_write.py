"""The Bilibili write surface: four verbs, each behind its own guardrail.

The claims being pinned here, one per test group:

* **Stop before the network.** ``dry_run`` previews; ``confirm=False`` refuses;
  the switch off refuses; a cookie without ``bili_jct`` is named as such. None of
  these may consume the daily budget or reach an HTTP client.
* **Every verb goes where it says.** Comment/like/coin post to ``api.bilibili.com``
  with ``csrf`` from the cookie and the numeric ``aid`` (a bvid is resolved through
  the view endpoint first); dynamic is the only verb that goes to the vc host.
* **Limits are structural.** A second comment inside ten seconds is refused; the
  daily caps are persisted, so a new writer (a restart) does not refill them.
* **The audit sees the verb and the length, never the text.** A plugin can leak a
  message into a chat, but the audit trail must not become a transcript.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar

import pytest

from soapbot.bilibili import write as write_mod
from soapbot.bilibili.client import BilibiliRiskControlError
from soapbot.bilibili.write import (
    BilibiliWriteCapError,
    BilibiliWriteConfirmError,
    BilibiliWriteDisabledError,
    BilibiliWriteLimitError,
    BilibiliWriteLoginError,
    BilibiliWriter,
    WriteLedger,
)
from soapbot.plugins.manifest import Capability
from soapbot.plugins.sandbox import CapabilityDeniedError, CapabilityGrant, CapabilityGuard
from soapbot.plugins.surfaces import SurfaceRouter

COOKIE = "SESSDATA=sess-value; bili_jct=csrf-value; DedeUserID=1"


class _FakeResponse:
    def __init__(self, *, status_code: int = 200, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload if payload is not None else {"code": 0, "data": {}}

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    """Records GET/POST; answers with one canned payload (or a per-path answer)."""

    calls: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, *, payload: dict | None = None, status_code: int = 200) -> None:
        self._payload = payload if payload is not None else {"code": 0, "data": {"rpid": 7}}
        self._status = status_code

    async def get(self, url, *, params=None, headers=None):
        _FakeClient.calls.append(
            {"method": "GET", "url": url, "params": dict(params or {}), "headers": dict(headers or {})}
        )
        if "web-interface/view" in url:
            return _FakeResponse(payload={"code": 0, "data": {"aid": 12345}})
        return _FakeResponse(payload=self._payload, status_code=self._status)

    async def post(self, url, *, data=None, headers=None):
        _FakeClient.calls.append(
            {"method": "POST", "url": url, "data": dict(data or {}), "headers": dict(headers or {})}
        )
        return _FakeResponse(payload=self._payload, status_code=self._status)

    async def aclose(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    _FakeClient.calls = []


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _writer(
    tmp_path: Path | None = None,
    *,
    cookie: str = COOKIE,
    enabled: bool = True,
    clock: _Clock | None = None,
    payload: dict | None = None,
    status_code: int = 200,
) -> BilibiliWriter:
    ledger = WriteLedger(tmp_path / "bilibili-write.json") if tmp_path else WriteLedger(None)
    fake = _FakeClient(payload=payload, status_code=status_code)
    return BilibiliWriter(
        cookie_provider=lambda: cookie,
        ledger=ledger,
        client_factory=lambda: fake,  # type: ignore[arg-type]
        enabled=lambda: enabled,
        clock=clock or _Clock(),
    )


# --------------------------------------------------------------------- dry run / confirm


async def test_dry_run_previews_without_the_network_or_a_confirm(tmp_path: Path) -> None:
    writer = _writer(tmp_path)

    result = await writer.write("comment", target="av12345", text="hello", dry_run=True)

    assert result["dry_run"] is True
    assert result["action"] == "comment"
    assert result["chars"] == 5
    assert result["remaining_today"] == write_mod.OP_LIMITS["comment"].per_day
    assert _FakeClient.calls == []


async def test_a_real_write_requires_confirm(tmp_path: Path) -> None:
    writer = _writer(tmp_path)

    with pytest.raises(BilibiliWriteConfirmError):
        await writer.write("comment", target="av12345", text="hello")

    assert _FakeClient.calls == []
    assert writer._ledger.remaining("comment") == write_mod.OP_LIMITS["comment"].per_day


async def test_the_switch_off_refuses_before_anything_else(tmp_path: Path) -> None:
    writer = _writer(tmp_path, enabled=False)

    with pytest.raises(BilibiliWriteDisabledError):
        await writer.write("like", target="av12345", confirm=True)

    assert _FakeClient.calls == []


async def test_a_cookie_without_bili_jct_is_named(tmp_path: Path) -> None:
    writer = _writer(tmp_path, cookie="SESSDATA=only-session")

    with pytest.raises(BilibiliWriteLoginError, match="bili_jct"):
        await writer.write("comment", target="av12345", text="hi", confirm=True)

    assert _FakeClient.calls == []


async def test_an_unknown_action_is_refused(tmp_path: Path) -> None:
    writer = _writer(tmp_path)

    with pytest.raises(ValueError, match="未知的写操作"):
        await writer.write("delete_everything", target="av1", confirm=True)


# --------------------------------------------------------------------- the wire


async def test_comment_posts_to_the_comment_endpoint(tmp_path: Path) -> None:
    writer = _writer(tmp_path)

    result = await writer.write("comment", target="av12345", text="nice video", confirm=True)

    assert len(_FakeClient.calls) == 1
    call = _FakeClient.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://api.bilibili.com/x/v2/reply/add"
    assert call["data"] == {
        "oid": "12345",
        "type": "1",
        "message": "nice video",
        "plat": "1",
        "csrf": "csrf-value",
    }
    assert call["headers"]["Cookie"] == COOKIE
    assert result["rpid"] == 7


async def test_a_bvid_is_resolved_to_aid_first(tmp_path: Path) -> None:
    writer = _writer(tmp_path)

    await writer.write("like", target="BV1xx411c7mD", on=True, confirm=True)

    methods = [c["method"] for c in _FakeClient.calls]
    assert methods == ["GET", "POST"]
    assert _FakeClient.calls[0]["url"] == "https://api.bilibili.com/x/web-interface/view"
    assert _FakeClient.calls[0]["params"] == {"bvid": "BV1xx411c7mD"}
    assert _FakeClient.calls[1]["url"] == "https://api.bilibili.com/x/web-interface/archive/like"
    assert _FakeClient.calls[1]["data"] == {"aid": "12345", "like": "1", "csrf": "csrf-value"}


async def test_unlike_uses_the_platform_spelling(tmp_path: Path) -> None:
    writer = _writer(tmp_path)

    await writer.write("like", target="av12345", on=False, confirm=True)

    assert _FakeClient.calls[-1]["data"]["like"] == "2"


async def test_dynamic_is_the_only_verb_on_the_vc_host(tmp_path: Path) -> None:
    writer = _writer(tmp_path)

    result = await writer.write("dynamic", text="今天也好想写代码", confirm=True)

    call = _FakeClient.calls[-1]
    assert call["url"] == "https://api.vc.bilibili.com/dynamic_svr/v1/dynamic_svr/create"
    assert call["data"] == {"dynamic": "今天也好想写代码", "type": "4", "csrf": "csrf-value"}
    # No aid resolution: a dynamic is not attached to a video.
    assert len(_FakeClient.calls) == 1
    assert result["dynamic_id"] is None


async def test_coin_is_bounded_per_call(tmp_path: Path) -> None:
    writer = _writer(tmp_path)

    with pytest.raises(ValueError, match="1–"):
        await writer.write("coin", target="av12345", count=3, confirm=True)

    assert _FakeClient.calls == []


# --------------------------------------------------------------------- limits


async def test_a_second_comment_inside_ten_seconds_is_refused(tmp_path: Path) -> None:
    clock = _Clock()
    writer = _writer(tmp_path, clock=clock)

    await writer.write("comment", target="av12345", text="first", confirm=True)
    with pytest.raises(BilibiliWriteLimitError):
        await writer.write("comment", target="av12345", text="second", confirm=True)

    clock.advance(11)
    await writer.write("comment", target="av12345", text="third", confirm=True)
    posts = [c for c in _FakeClient.calls if c["method"] == "POST"]
    assert len(posts) == 2


async def test_the_daily_ledger_survives_a_new_writer(tmp_path: Path) -> None:
    ledger_path = tmp_path / "bilibili-write.json"
    clock = _Clock()
    first = _writer(tmp_path, clock=clock)
    for index in range(3):
        clock.advance(11)
        await first.write("comment", target="av12345", text=f"c{index}", confirm=True)

    # A restart: a new writer, same ledger file, a clock far ahead so the hourly
    # window is irrelevant. Only the persisted daily count may stop it.
    restarted = _writer(tmp_path, clock=_Clock())
    assert restarted._ledger.remaining("comment") == write_mod.OP_LIMITS["comment"].per_day - 3
    await restarted.write("comment", target="av12345", text="after restart", confirm=True)
    assert json.loads(ledger_path.read_text(encoding="utf-8"))["counts"]["comment"] == 4


async def test_a_target_that_does_not_resolve_does_not_burn_the_daily_budget(
    tmp_path: Path,
) -> None:
    """A typo'd BV number must cost a failed request, not one of the day's comments."""
    ledger = WriteLedger(tmp_path / "ledger.json")

    class _Missing(_FakeClient):
        async def get(self, url, *, params=None, headers=None):
            _FakeClient.calls.append({"method": "GET", "url": url, "params": dict(params or {})})
            return _FakeResponse(payload={"code": -404, "data": None})

    writer = BilibiliWriter(
        cookie_provider=lambda: COOKIE,
        ledger=ledger,
        client_factory=lambda: _Missing(),  # type: ignore[arg-type]
        enabled=lambda: True,
        clock=_Clock(),
    )

    with pytest.raises(Exception, match="视频不存在"):
        await writer.write("comment", target="BV1notavideo", text="hi", confirm=True)

    assert ledger.remaining("comment") == write_mod.OP_LIMITS["comment"].per_day


async def test_a_successful_write_reports_the_budget_left_after_it(tmp_path: Path) -> None:
    writer = _writer(tmp_path)

    result = await writer.write("comment", target="av12345", text="hi", confirm=True)

    assert result["remaining_today"] == write_mod.OP_LIMITS["comment"].per_day - 1


async def test_the_coin_daily_cap_counts_amounts_not_calls(tmp_path: Path) -> None:
    ledger = WriteLedger(tmp_path / "ledger.json")
    clock = _Clock()
    writer = BilibiliWriter(
        cookie_provider=lambda: COOKIE,
        ledger=ledger,
        client_factory=lambda: _FakeClient(),  # type: ignore[arg-type]
        enabled=lambda: True,
        clock=clock,
    )

    for count in (2, 2, 1):
        clock.advance(6)
        await writer.write("coin", target="av12345", count=count, confirm=True)
    with pytest.raises(BilibiliWriteCapError):
        clock.advance(6)
        await writer.write("coin", target="av12345", count=1, confirm=True)

    assert ledger.remaining("coin") == 0


# --------------------------------------------------------------------- platform answers


async def test_risk_control_is_its_own_error_at_http_level(tmp_path: Path) -> None:
    writer = _writer(tmp_path, status_code=412)

    with pytest.raises(BilibiliRiskControlError):
        await writer.write("comment", target="av12345", text="hi", confirm=True)


async def test_risk_control_is_its_own_error_in_the_body(tmp_path: Path) -> None:
    writer = _writer(tmp_path, payload={"code": -412, "message": "risk"})

    with pytest.raises(BilibiliRiskControlError):
        await writer.write("comment", target="av12345", text="hi", confirm=True)


@pytest.mark.parametrize(
    ("code", "message"),
    [(-101, "没有登录"), (-111, "CSRF")],
)
async def test_login_failures_say_what_to_fix(tmp_path: Path, code: int, message: str) -> None:
    writer = _writer(tmp_path, payload={"code": code, "message": "x"})

    with pytest.raises(BilibiliWriteLoginError, match=message):
        await writer.write("comment", target="av12345", text="hi", confirm=True)


async def test_too_many_requests_maps_to_the_limit_error(tmp_path: Path) -> None:
    writer = _writer(tmp_path, payload={"code": -509, "message": "too fast"})

    with pytest.raises(BilibiliWriteLimitError):
        await writer.write("comment", target="av12345", text="hi", confirm=True)


# --------------------------------------------------------------------- the surface


class _Audit:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def record(self, **kwargs: Any) -> None:
        self.records.append(kwargs)


def _router(*caps: Capability, writer: BilibiliWriter | None = None, audit: _Audit | None = None):
    grant = CapabilityGrant(
        plugin="bili-writer", declared=frozenset(caps), approved=frozenset(caps)
    )
    return SurfaceRouter(
        guard=CapabilityGuard(grant, audit=audit or _Audit()),
        plugin="bili-writer",
        audit=audit or _Audit(),
        bilibili_writer=writer,
    )


async def test_the_write_surface_needs_its_own_capability(tmp_path: Path) -> None:
    router = _router(Capability.BILIBILI, writer=_writer(tmp_path))

    with pytest.raises(CapabilityDeniedError):
        await router.dispatch(
            "bilibili.write", {"action": "comment", "target": "av1", "text": "x", "confirm": True}, None
        )


async def test_the_audit_records_the_verb_and_the_length_not_the_text(tmp_path: Path) -> None:
    audit = _Audit()
    writer = _writer(tmp_path)
    router = _router(Capability.BILIBILI_WRITE, writer=writer, audit=audit)

    await router.dispatch(
        "bilibili.write",
        {"action": "comment", "target": "av12345", "text": "秘密的评论正文", "confirm": True},
        None,
    )

    assert audit.records, "a successful write must be in the trail"
    detail = audit.records[-1]["detail"]
    assert "verb=comment" in detail
    assert "chars=7" in detail
    assert "秘密的评论正文" not in detail
    assert "csrf-value" not in detail


async def test_a_refused_write_is_recorded_as_deny(tmp_path: Path) -> None:
    audit = _Audit()
    router = _router(Capability.BILIBILI_WRITE, writer=_writer(tmp_path), audit=audit)

    with pytest.raises(BilibiliWriteConfirmError):
        await router.dispatch(
            "bilibili.write",
            {"action": "comment", "target": "av12345", "text": "x", "confirm": False},
            None,
        )

    assert audit.records[-1]["outcome"] == "deny"


async def test_the_surface_reads_on_as_a_boolean_not_an_identity(tmp_path: Path) -> None:
    """``on=0`` must mean "unlike": ``is not False`` treated 0 as True in self-review."""
    router = _router(Capability.BILIBILI_WRITE, writer=_writer(tmp_path))

    await router.dispatch(
        "bilibili.write",
        {"action": "like", "target": "av12345", "on": 0, "confirm": True},
        None,
    )

    assert _FakeClient.calls[-1]["data"]["like"] == "2"


async def test_the_surface_is_wired_for_both_modes() -> None:
    from soapbot.plugins import supervisor as sup
    from soapbot.plugins.supervisor import _CHILD_WORKER
    from soapbot.plugins.surfaces import _SURFACE_TABLE

    assert "bilibili.write" in _SURFACE_TABLE
    assert "bilibili.write" in sup.ALLOWED_SURFACES
    assert "async def bili_write(self" in _CHILD_WORKER
