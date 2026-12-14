"""Per-turn read + egress tool combinations require owner approval.

A turn that already ran a read-class tool must obtain an explicit approval before
running an egress-class tool (and the mirror order). These tests pin the gate at
the stage boundary, the gate's fail-closed timeout/cancel paths, the whitelist
payload (no argument values), and the notifier's category-aware dedup/rendering.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from soapbot.ai.stages import ModelStage
from soapbot.budget.events import (
    APPROVAL_BUS,
    APPROVED,
    CANCELLED,
    CATEGORY_BUDGET,
    CATEGORY_TOOL_COMBINATION,
    DENIED,
    EXPIRED,
    REQUESTED,
    ApprovalEvent,
)
from soapbot.core.message import MessageSegment
from soapbot.notifications.dispatcher import ApprovalNotifier
from soapbot.security.audit import AuditLog
from soapbot.security.provenance import MODEL, MODEL_TAINTED
from soapbot.security.tool_approval import ToolApprovalGate


@pytest.fixture(autouse=True)
def _clear_bus():
    APPROVAL_BUS.clear()
    yield
    APPROVAL_BUS.clear()


def _call(name: str, arguments: dict | None = None) -> dict:
    return {"function": {"name": name, "arguments": json.dumps(arguments or {})}}


class _Engine:
    """Scripted model: one response per round, then a final text response."""

    def __init__(self, rounds: list[list[dict]]) -> None:
        self._rounds = rounds
        self.rounds = 0

    async def respond(self, request):
        index = self.rounds
        self.rounds += 1
        calls = self._rounds[index] if index < len(self._rounds) else []
        return SimpleNamespace(
            text="" if calls else "done",
            persona_id="t",
            provider="fake",
            prompt_tokens=1,
            completion_tokens=0,
            compression={},
            image_descriptions=[],
            tool_calls=calls,
        )


class _Tools:
    def __init__(self, classes: dict[str, str]) -> None:
        self.classes = classes
        self.calls: list[tuple[str, dict]] = []
        self.origins: list[str] = []

    def available_for(self, principal):
        return [{"type": "function", "function": {"name": name, "parameters": {}}} for name in self.classes]

    def tool_class(self, name: str) -> str:
        return self.classes.get(name, "egress")

    async def invoke(self, name, arguments, *, principal=None, session_key=""):
        self.calls.append((name, dict(arguments)))
        self.origins.append(getattr(getattr(arguments, "provenance", None), "origin", ""))
        return f"{name}-result"


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        extras={},
        locale="zh-CN",
        adapter=SimpleNamespace(supports=lambda capability: False),
        event=SimpleNamespace(
            session_key="qq:group:1",
            trace_id="t-1",
            group_name="",
            sender=SimpleNamespace(display_name="tester"),
            segments=[MessageSegment.text("hi")],
        ),
        usage={},
        model_reply="",
    )


async def _wait_pending(gate: ToolApprovalGate, count: int = 1) -> list[dict]:
    for _ in range(300):
        pending = gate.pending()
        if len(pending) >= count:
            return pending
        await asyncio.sleep(0.01)
    raise AssertionError("approval request never became pending")


async def test_read_then_egress_waits_for_owner_approval_and_runs_after() -> None:
    audit = AuditLog()
    gate = ToolApprovalGate(timeout_s=5.0, audit=audit)
    tools = _Tools({"lookup": "read", "publish": "egress"})
    engine = _Engine([[_call("lookup"), _call("publish", {"body": "top-secret-body"})]])
    stage = ModelStage(engine=engine, tools=tools, approvals=gate)
    events: list[ApprovalEvent] = []

    async def capture(event: ApprovalEvent) -> None:
        events.append(event)

    APPROVAL_BUS.subscribe(capture)
    ctx = _ctx()
    task = asyncio.create_task(stage.run(ctx))
    pending = await _wait_pending(gate)

    assert [name for name, _ in tools.calls] == ["lookup"]
    assert pending[0]["tool"] == "publish"
    assert pending[0]["tool_class"] == "egress"
    assert pending[0]["prior_class"] == "read"
    # Values never leave the runtime: neither the pending view nor event payloads
    # may carry the arguments the model supplied.
    assert "top-secret-body" not in json.dumps(pending, ensure_ascii=False)
    request_events = [e for e in events if e.kind == REQUESTED]
    assert len(request_events) == 1
    assert "top-secret-body" not in json.dumps(request_events[0].to_dict(), ensure_ascii=False)
    assert request_events[0].category == CATEGORY_TOOL_COMBINATION
    assert request_events[0].amount_minor == 0

    await gate.decide(pending[0]["id"], approve=True, actor_id="owner-1", actor_name="Owner")
    await task

    assert [name for name, _ in tools.calls] == ["lookup", "publish"]
    assert [e.kind for e in events] == [REQUESTED, APPROVED]
    assert all(e.category == CATEGORY_TOOL_COMBINATION for e in events)
    audit_entries = audit.recent()
    assert any(
        e["action"] == "tool_combination" and e["outcome"] == "allow" for e in audit_entries
    )
    assert "top-secret-body" not in json.dumps(audit_entries, ensure_ascii=False)
    assert ctx.extras["tool_classes"] == "egress,read"


async def test_denial_blocks_the_second_class_and_is_sticky_for_the_turn() -> None:
    gate = ToolApprovalGate(timeout_s=5.0, audit=AuditLog())
    tools = _Tools({"lookup": "read", "publish": "egress", "post": "egress"})
    engine = _Engine(
        [[_call("lookup"), _call("publish"), _call("post")]]
    )
    stage = ModelStage(engine=engine, tools=tools, approvals=gate)
    events: list[ApprovalEvent] = []

    async def capture(event: ApprovalEvent) -> None:
        events.append(event)

    APPROVAL_BUS.subscribe(capture)
    task = asyncio.create_task(stage.run(_ctx()))
    pending = await _wait_pending(gate)
    await gate.decide(pending[0]["id"], approve=False, actor_id="owner-1")
    await task

    assert [name for name, _ in tools.calls] == ["lookup"]
    # A refusal is sticky: the second egress call is refused without a new prompt.
    assert [e.kind for e in events] == [REQUESTED, DENIED]
    assert gate.pending() == []


async def test_timeout_fails_closed_and_publishes_expired() -> None:
    audit = AuditLog()
    gate = ToolApprovalGate(timeout_s=0.05, audit=audit)
    tools = _Tools({"lookup": "read", "publish": "egress"})
    engine = _Engine([[_call("lookup"), _call("publish")]])
    stage = ModelStage(engine=engine, tools=tools, approvals=gate)
    events: list[ApprovalEvent] = []

    async def capture(event: ApprovalEvent) -> None:
        events.append(event)

    APPROVAL_BUS.subscribe(capture)
    await stage.run(_ctx())

    assert [name for name, _ in tools.calls] == ["lookup"]
    assert [e.kind for e in events] == [REQUESTED, EXPIRED]
    assert gate.pending() == []
    assert any(
        e["action"] == "tool_combination"
        and e["outcome"] == "deny"
        and "expired" in e["detail"]
        for e in audit.recent()
    )


async def test_cancelling_the_turn_clears_the_pending_request() -> None:
    gate = ToolApprovalGate(timeout_s=30.0, audit=AuditLog())
    events: list[ApprovalEvent] = []

    async def capture(event: ApprovalEvent) -> None:
        events.append(event)

    APPROVAL_BUS.subscribe(capture)
    task = asyncio.create_task(
        gate.request(
            session_key="qq:group:1",
            tool="publish",
            tool_class="egress",
            prior_class="read",
        )
    )
    await _wait_pending(gate)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert gate.pending() == []
    assert [e.kind for e in events] == [REQUESTED, CANCELLED]


@pytest.mark.parametrize(
    ("names", "classes"),
    [
        (["lookup", "recall"], {"lookup": "read", "recall": "read"}),
        (["publish", "post"], {"publish": "egress", "post": "egress"}),
    ],
)
async def test_same_class_calls_never_require_approval(names, classes) -> None:
    gate = ToolApprovalGate(timeout_s=0.05, audit=AuditLog())
    tools = _Tools(classes)
    engine = _Engine([[_call(names[0]), _call(names[1])]])
    stage = ModelStage(engine=engine, tools=tools, approvals=gate)
    events: list[ApprovalEvent] = []

    async def capture(event: ApprovalEvent) -> None:
        events.append(event)

    APPROVAL_BUS.subscribe(capture)
    await stage.run(_ctx())

    assert [name for name, _ in tools.calls] == names
    assert events == []


async def test_cross_round_mix_still_asks_and_keeps_the_tainted_tag() -> None:
    """Round 1 read, round 2 egress: the gate fires even though taint also applies."""
    gate = ToolApprovalGate(timeout_s=5.0, audit=AuditLog())
    tools = _Tools({"lookup": "read", "publish": "egress"})
    engine = _Engine([[_call("lookup")], [_call("publish")]])
    stage = ModelStage(engine=engine, tools=tools, approvals=gate)
    task = asyncio.create_task(stage.run(_ctx()))
    pending = await _wait_pending(gate)
    await gate.decide(pending[0]["id"], approve=True, actor_id="owner-1")
    await task

    assert [name for name, _ in tools.calls] == ["lookup", "publish"]
    assert tools.origins == [MODEL, MODEL_TAINTED]


async def test_egress_then_read_also_requires_approval() -> None:
    """The rule is the *combination*, not just read-before-write ordering."""
    gate = ToolApprovalGate(timeout_s=0.05, audit=AuditLog())
    tools = _Tools({"publish": "egress", "lookup": "read"})
    engine = _Engine([[_call("publish"), _call("lookup")]])
    stage = ModelStage(engine=engine, tools=tools, approvals=gate)
    events: list[ApprovalEvent] = []

    async def capture(event: ApprovalEvent) -> None:
        events.append(event)

    APPROVAL_BUS.subscribe(capture)
    await stage.run(_ctx())

    assert [name for name, _ in tools.calls] == ["publish"]
    assert [e.kind for e in events] == [REQUESTED, EXPIRED]
    assert events[0].prior_class == "egress"
    assert events[0].tool_class == "read"


async def test_notifier_keeps_tool_events_separate_from_budget_events() -> None:
    """Same numeric request id in different categories must not dedup each other."""
    sent: list[tuple[str, str]] = []

    class _Runtime:
        async def _send_via_adapter(self, session_key: str, text: str) -> None:
            sent.append((session_key, text))

    settings = SimpleNamespace(
        notify_session_key="onebot11:private:9",
        notify_webhook_url="",
        notify_webhook_secret=SecretStr("unused"),
    )
    notifier = ApprovalNotifier(_Runtime(), settings=settings, audit=AuditLog()).start()
    try:
        budget_event = ApprovalEvent(
            kind=REQUESTED,
            request_id=1,
            session_key="qq:group:1",
            amount_minor=100,
            currency="CNY",
            purpose="materials",
            category=CATEGORY_BUDGET,
        )
        tool_event = ApprovalEvent(
            kind=REQUESTED,
            request_id=1,
            session_key="qq:group:1",
            amount_minor=0,
            currency="",
            purpose="publish: read -> egress",
            category=CATEGORY_TOOL_COMBINATION,
            tool="publish",
            tool_class="egress",
            prior_class="read",
        )
        await APPROVAL_BUS.publish(budget_event)
        await APPROVAL_BUS.publish(tool_event)
        await APPROVAL_BUS.publish(tool_event)

        assert len(sent) == 2
        assert "工具审批" in sent[1][1]
        assert "publish" in sent[1][1]
        assert len(sent[1][1]) <= 500
        feed = notifier.feed()
        assert len(feed["events"]) == 2
        assert feed["events"][1]["category"] == CATEGORY_TOOL_COMBINATION
        assert feed["events"][1]["tool"] == "publish"
    finally:
        notifier.stop()
