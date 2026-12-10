"""A session that has spent its model budget stops calling the model.

The control is deliberately approximate (estimates and provider-reported usage), so the
tests pin the behaviour that matters: the check happens *before* the expensive call, the
charge accumulates across rounds, and ``0`` means "no ceiling" because that is what an
unconfigured install must get.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from soapbot.ai.stages import ModelStage
from soapbot.ai.token_budget import SessionTokenBudget, estimate_tokens
from soapbot.core.message import MessageSegment


def test_zero_means_unlimited() -> None:
    budget = SessionTokenBudget(0)

    assert budget.enabled is False
    assert budget.exceeded("s") is False
    assert budget.charge("s", 10_000) == 0


def test_the_ceiling_is_reached_exactly_at_the_limit() -> None:
    budget = SessionTokenBudget(100)

    budget.charge("s", 60)
    assert budget.exceeded("s") is False
    budget.charge("s", 40)
    assert budget.exceeded("s") is True
    assert budget.remaining("s") == 0


def test_sessions_are_counted_separately() -> None:
    budget = SessionTokenBudget(100)
    budget.charge("a", 100)

    assert budget.exceeded("a") is True
    assert budget.exceeded("b") is False


def test_the_session_map_is_bounded() -> None:
    """An attacker inventing session keys must not grow process memory."""
    budget = SessionTokenBudget(100, max_sessions=3)
    for index in range(10):
        budget.charge(f"s{index}", 1)

    assert len(budget._used) == 3
    assert budget.used("s9") == 1


def test_estimating_tokens_scales_with_length() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("a" * 400) > estimate_tokens("a" * 40)


def test_estimating_tokens_counts_chinese_per_character() -> None:
    """Four characters per token is English arithmetic; Chinese is ~one each.

    Using the English rate on a Chinese-first deployment undercounts by ~4x, which
    would turn a budget of N into roughly 4N characters of allowed reply.
    """
    assert estimate_tokens("你" * 100) == 100
    assert estimate_tokens("你" * 100) > estimate_tokens("a" * 100)


class _Engine:
    def __init__(self, tokens: int = 50) -> None:
        self.calls = 0
        self.tokens = tokens

    async def respond(self, request):
        self.calls += 1
        return SimpleNamespace(
            text="回复",
            persona_id="t",
            provider="fake",
            prompt_tokens=self.tokens,
            completion_tokens=0,
            compression={},
            image_descriptions=[],
            tool_calls=[],
        )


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
            segments=[MessageSegment.text("你好")],
        ),
        usage={},
        model_reply="",
    )


@pytest.mark.asyncio
async def test_an_exhausted_session_does_not_call_the_model() -> None:
    engine = _Engine()
    budget = SessionTokenBudget(10)
    budget.charge("qq:group:1", 10)
    stage = ModelStage(engine=engine, token_budget=budget)
    ctx = _ctx()

    result = await stage.run(ctx)

    assert engine.calls == 0, "the model must not be called once the budget is spent"
    assert ctx.extras["token_budget_exhausted"] is True
    assert "上限" in ctx.model_reply
    assert result.halt is False, "the refusal still has to reach the group"


@pytest.mark.asyncio
async def test_a_round_is_charged_and_the_next_turn_is_refused() -> None:
    engine = _Engine(tokens=60)
    budget = SessionTokenBudget(100)
    stage = ModelStage(engine=engine, token_budget=budget)

    # A reply that reports no completion usage is charged by its length: the
    # documented behaviour, and the difference between counting and not counting
    # streamed text at all.
    first = 60 + estimate_tokens("回复")

    await stage.run(_ctx())
    assert engine.calls == 1
    assert budget.used("qq:group:1") == first

    ctx = _ctx()
    await stage.run(ctx)
    assert engine.calls == 2, f"{first} < 100, so the second turn is still allowed"
    assert budget.used("qq:group:1") == first * 2

    ctx = _ctx()
    await stage.run(ctx)
    assert engine.calls == 2, f"{first * 2} >= 100, so the third turn is refused"
    assert ctx.extras["token_budget_exhausted"] is True


@pytest.mark.asyncio
async def test_without_a_budget_nothing_is_charged() -> None:
    engine = _Engine()
    stage = ModelStage(engine=engine)

    await stage.run(_ctx())

    assert engine.calls == 1
    assert stage.token_budget is None
