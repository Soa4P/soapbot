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
from soapbot.ai.token_budget import DailyTokenBudget, SessionTokenBudget, estimate_tokens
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


# --------------------------------------------------------------- daily (deployment) cap


def test_a_daily_budget_of_zero_means_unlimited() -> None:
    budget = DailyTokenBudget(0)

    assert budget.enabled is False
    assert budget.exceeded() is False
    assert budget.charge(10_000) == 0


def test_the_daily_count_is_persisted_and_a_restart_does_not_refill_it(tmp_path) -> None:
    """The point of the daily cap: a new conversation or a restart must not reset it."""
    path = tmp_path / "llm-usage.json"
    today = lambda: "2026-12-13"  # noqa: E731 - one-line clock, test-local

    first = DailyTokenBudget(100, path=path, today=today)
    first.charge(30)
    assert path.is_file()

    restarted = DailyTokenBudget(100, path=path, today=today)
    assert restarted.used() == 30
    assert restarted.exceeded() is False
    assert restarted.snapshot() == {
        "enabled": True,
        "limit": 100,
        "used": 30,
        "remaining": 70,
        "date": "2026-12-13",
        "persisted": True,
    }


def test_the_daily_count_rolls_over_on_a_new_date(tmp_path) -> None:
    current = {"day": "2026-12-13"}
    budget = DailyTokenBudget(100, path=tmp_path / "llm-usage.json", today=lambda: current["day"])
    budget.charge(100)
    assert budget.exceeded() is True

    current["day"] = "2026-12-14"

    assert budget.used() == 0
    assert budget.exceeded() is False


def test_an_unreadable_daily_ledger_starts_fresh_instead_of_breaking_every_call(
    tmp_path,
) -> None:
    path = tmp_path / "llm-usage.json"
    path.write_text("{not json", encoding="utf-8")

    budget = DailyTokenBudget(100, path=path, today=lambda: "2026-12-13")

    assert budget.used() == 0
    budget.charge(5)
    assert DailyTokenBudget(100, path=path, today=lambda: "2026-12-13").used() == 5


@pytest.mark.asyncio
async def test_an_exhausted_daily_budget_refuses_before_the_model_call() -> None:
    engine = _Engine()
    daily = DailyTokenBudget(10)
    daily.charge(10)
    stage = ModelStage(engine=engine, daily_budget=daily)
    ctx = _ctx()

    result = await stage.run(ctx)

    assert engine.calls == 0, "the model must not be called once the day's cap is spent"
    assert ctx.extras["daily_budget_exhausted"] is True
    assert ctx.extras["token_budget_exhausted"] is True
    assert "额度" in ctx.model_reply
    assert result.halt is False


@pytest.mark.asyncio
async def test_the_daily_budget_is_charged_per_round_like_the_session_one() -> None:
    engine = _Engine(tokens=60)
    daily = DailyTokenBudget(100)
    stage = ModelStage(engine=engine, daily_budget=daily)
    per_round = 60 + estimate_tokens("回复")

    await stage.run(_ctx())
    assert daily.used() == per_round

    ctx = _ctx()
    await stage.run(ctx)
    assert engine.calls == 2, f"{per_round} < 100, so a second turn is still allowed"
    assert daily.used() == per_round * 2

    ctx = _ctx()
    await stage.run(ctx)
    assert engine.calls == 2, f"{per_round * 2} >= 100, so the third turn is refused"
    assert ctx.extras["daily_budget_exhausted"] is True
