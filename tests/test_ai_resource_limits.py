"""Per-turn resource limits (审计 S-AIM-11).

Two unbounded paths were measured in the audit:

* the tool loop executed **every** call the model returned — each with its own handler
  timeout and a 1200-character note appended to the system prompt;
* ``_prepare_vision`` described **every** image in a message — one vision-provider call
  each, while the quota stage charges the message once — and Pillow's decode has no
  hard pixel cap (its default threshold only warns).

The tests pin the three caps where they actually apply, plus the per-image failure
path: an oversized image must be skipped with a note, not fail the whole turn.
"""

from __future__ import annotations

import asyncio
import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image

import soapbot.ai.vision as vision
from soapbot.ai import stages as stages_mod
from soapbot.ai.compressor import CompressionConfig, ContextCompressor
from soapbot.ai.engine import MAX_IMAGES_PER_MESSAGE, AIEngine
from soapbot.ai.persona import Persona, PersonaStore
from soapbot.ai.stages import MAX_TOOL_CALLS_PER_TURN, ModelStage
from soapbot.ai.vision import DescriptionCache, ImageTooLargeError, prepare_image
from soapbot.core.message import MessageSegment


def _png(size: tuple[int, int] = (80, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (20, 100, 220)).save(buf, format="PNG")
    return buf.getvalue()


def _image_segment() -> MessageSegment:
    return MessageSegment.image("", b64=base64.b64encode(_png()).decode())


def _engine(router) -> AIEngine:
    store = PersonaStore()
    store.add(Persona(id="tester", name="测试", system_prompt="你是测试助手。"))
    store.set_default("tester")
    return AIEngine(
        router=router,
        personas=store,
        compressor=ContextCompressor(
            CompressionConfig(max_prompt_tokens=2000, reserve_for_reply=500)
        ),
        descriptions=DescriptionCache(),
        default_max_tokens=100,
    )


@pytest.mark.asyncio
async def test_tool_calls_per_turn_are_bounded() -> None:
    calls = [
        {"function": {"name": f"t{i}", "arguments": "{}"}}
        for i in range(MAX_TOOL_CALLS_PER_TURN + 3)
    ]

    class _Tools:
        def __init__(self) -> None:
            self.invoked: list[str] = []

        async def invoke(self, name, arguments, *, principal=None, session_key=""):
            self.invoked.append(name)
            return "ok"

    tools = _Tools()
    stage = ModelStage(engine=None, tools=tools)
    ctx = SimpleNamespace(extras={}, event=SimpleNamespace(session_key="s"))

    note, _ran = await stage._run_tools(ctx, calls, principal=None)

    assert tools.invoked == [f"t{i}" for i in range(MAX_TOOL_CALLS_PER_TURN)]
    assert ctx.extras["tools_used"] == tools.invoked
    assert "未执行" in note and str(len(calls) - MAX_TOOL_CALLS_PER_TURN) in note


@pytest.mark.asyncio
async def test_a_slow_tool_is_reported_as_not_completed(monkeypatch) -> None:
    """A hung in-process tool must not hold the reply (owner decision: 15s/call)."""
    monkeypatch.setattr(stages_mod, "TOOL_CALL_TIMEOUT_S", 0.05)

    class _Tools:
        async def invoke(self, name, arguments, *, principal=None, session_key=""):
            await asyncio.sleep(1.0)
            return "should never be read"

    stage = ModelStage(engine=None, tools=_Tools())
    ctx = SimpleNamespace(extras={}, event=SimpleNamespace(session_key="s", trace_id="t"))

    note, _ran = await stage._run_tools(
        ctx, [{"function": {"name": "slow", "arguments": "{}"}}], principal=None
    )

    assert "未完成" in note and "结果未知" in note
    assert ctx.extras["tools_used"] == []


@pytest.mark.asyncio
async def test_the_turn_budget_stops_later_calls(monkeypatch) -> None:
    """45s total per turn: once spent, the rest are refused and said so.

    The first call consumes the whole budget and is cut off by the per-call cap; the
    second must never start. Values are generous enough that a slow CI runner cannot
    race the check before the first invocation (a 0.1s budget was flaky exactly there).
    """
    monkeypatch.setattr(stages_mod, "TOOL_TURN_BUDGET_S", 2.0)
    monkeypatch.setattr(stages_mod, "TOOL_CALL_TIMEOUT_S", 5.0)

    class _Tools:
        def __init__(self) -> None:
            self.invoked: list[str] = []

        async def invoke(self, name, arguments, *, principal=None, session_key=""):
            self.invoked.append(name)
            await asyncio.sleep(2.2)
            return "ok"

    tools = _Tools()
    stage = ModelStage(engine=None, tools=tools)
    ctx = SimpleNamespace(extras={}, event=SimpleNamespace(session_key="s", trace_id="t"))

    note, _ran = await stage._run_tools(
        ctx,
        [
            {"function": {"name": "first", "arguments": "{}"}},
            {"function": {"name": "second", "arguments": "{}"}},
        ],
        principal=None,
    )

    assert tools.invoked == ["first"], "the second call must not run after the budget"
    assert "预算" in note and "未执行" in note


def test_an_oversized_image_header_is_refused_before_decoding(monkeypatch) -> None:
    # Shrinking the cap proves the check reads it; building a real 40 MP image in a
    # test would itself be the allocation the cap exists to prevent.
    monkeypatch.setattr(vision, "MAX_PIXELS", 10)

    with pytest.raises(ImageTooLargeError):
        prepare_image(_png())


@pytest.mark.asyncio
async def test_prepare_vision_caps_the_number_of_images(monkeypatch, provider_router) -> None:
    engine = _engine(provider_router)

    async def _no_description(payload) -> str:
        return ""

    monkeypatch.setattr(engine, "describe_image", _no_description)

    images = [_image_segment() for _ in range(MAX_IMAGES_PER_MESSAGE + 2)]
    parts, _descs = await engine._prepare_vision(images)

    image_parts = [p for p in parts if p.get("type") == "image_url"]
    notes = [p.get("text", "") for p in parts if p.get("type") == "text"]
    assert len(image_parts) == MAX_IMAGES_PER_MESSAGE
    assert any("其余 2 张未处理" in text for text in notes)


@pytest.mark.asyncio
async def test_prepare_vision_skips_a_bomb_instead_of_failing_the_turn(
    monkeypatch, provider_router
) -> None:
    engine = _engine(provider_router)

    def _boom(raw: bytes):
        raise ImageTooLargeError("too many pixels")

    monkeypatch.setattr("soapbot.ai.engine.prepare_image", _boom)

    parts, _descs = await engine._prepare_vision([_image_segment()])

    notes = [p.get("text", "") for p in parts if p.get("type") == "text"]
    assert any("超过解码上限" in text for text in notes)
