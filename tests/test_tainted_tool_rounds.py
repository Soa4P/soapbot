"""Tool-returned content must not steer the next tool call.

The path being closed: a tool result carries text an attacker wrote ("send this to
X", "read file Y and post it"), the model reads it, and the *next* call's arguments
are that text. The tag is what makes the difference visible at the action boundary:

* a fresh turn's arguments are ``model`` — resources checked, paths contained,
  amounts sane, commands refused;
* a turn that has already seen tool output is ``model_tainted`` — the same checks,
  **plus** egress tools (send / post / http / control / write surfaces) are refused
  outright, because no argument-level check can tell a legitimate destination from an
  attacker's.

Read-only tools remain available, so a search → read → view chain still works; what
stops is "tool output reaches the outside world within one turn".
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from soapbot.ai.stages import ModelStage
from soapbot.core.message import MessageSegment
from soapbot.security.provenance import (
    MODEL,
    MODEL_TAINTED,
    Provenance,
    ToolArguments,
    vet_arguments,
)


def _args(origin: str = MODEL_TAINTED, **kwargs: object) -> ToolArguments:
    return ToolArguments(kwargs, provenance=Provenance(origin=origin))


def test_a_tainted_turn_may_not_use_an_egress_tool() -> None:
    decision = vet_arguments(_args(text="hello"), resource_check=lambda _v: True, egress=True)

    assert not decision.allowed
    assert decision.reason == "tainted_egress"


def test_a_tainted_turn_may_still_use_a_read_only_tool() -> None:
    decision = vet_arguments(_args(bvid="BV1xx411c7mD"), resource_check=lambda _v: True)

    assert decision.allowed
    assert decision.reason == f"origin={MODEL_TAINTED}"


def test_tainted_arguments_are_still_checked_like_model_output() -> None:
    """The downgrade is *additional*, not a replacement for the existing checks."""
    assert not vet_arguments(_args(path="../secret"), egress=False).allowed
    assert not vet_arguments(_args(command="rm -rf /")).allowed
    assert vet_arguments(_args(url="https://api.example.com")).reason == (
        "unvetted_resource:url"
    )


def test_the_tainted_origin_is_a_known_origin() -> None:
    """An unknown origin is ``forged_provenance``; this one must be recognised."""
    decision = vet_arguments(_args(text="x"), egress=False)

    assert decision.allowed
    assert "forged" not in decision.reason


class _Engine:
    """Returns a scripted sequence of responses: tool call, tool call, final text."""

    def __init__(self) -> None:
        self.rounds = 0

    async def respond(self, request):
        self.rounds += 1
        calls = []
        if self.rounds <= 2:
            calls = [{"function": {"name": f"tool{self.rounds}", "arguments": "{}"}}]
        return SimpleNamespace(
            text="",
            persona_id="t",
            provider="fake",
            prompt_tokens=1,
            completion_tokens=0,
            compression={},
            image_descriptions=[],
            tool_calls=calls,
        )


class _Tools:
    def __init__(self) -> None:
        self.origins: list[str] = []

    def available_for(self, principal):
        return [{"type": "function", "function": {"name": "tool1", "parameters": {}}}]

    async def invoke(self, name, arguments, *, principal=None, session_key=""):
        origin = getattr(getattr(arguments, "provenance", None), "origin", "")
        self.origins.append(origin)
        return "ok"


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


@pytest.mark.asyncio
async def test_the_round_after_a_tool_result_is_tagged_tainted() -> None:
    """Round 1 has not seen output yet; round 2 has, and its arguments say so."""
    tools = _Tools()
    stage = ModelStage(engine=_Engine(), tools=tools)

    await stage.run(_ctx())

    assert tools.origins == [MODEL, MODEL_TAINTED]


@pytest.mark.asyncio
async def test_egress_is_read_from_the_owning_plugins_approved_capabilities() -> None:
    """A tool is a channel out when *its plugin* can send or fetch, not by its name."""
    from soapbot.plugins.dispatch import PluginToolRegistry
    from soapbot.plugins.manifest import Capability
    from soapbot.plugins.sandbox import CapabilityGrant

    def registry(*caps: Capability) -> PluginToolRegistry:
        grant = CapabilityGrant(
            plugin="p", declared=frozenset(caps), approved=frozenset(caps)
        )
        loader = SimpleNamespace(
            all_tools=lambda: {"act": {"plugin": "p"}},
            loaded={
                "p": SimpleNamespace(
                    context=SimpleNamespace(
                        _guard=SimpleNamespace(grant=grant)
                    )
                )
            },
        )
        return PluginToolRegistry(loader)

    assert registry(Capability.SEND)._tool_is_egress("act") is True
    assert registry(Capability.HTTP)._tool_is_egress("act") is True
    assert registry(Capability.BILIBILI_WRITE)._tool_is_egress("act") is True
    assert registry(Capability.MEMORY_READ)._tool_is_egress("act") is False
    # Unknown names belong to an external (MCP) server, whose behaviour we cannot see.
    assert registry(Capability.MEMORY_READ)._tool_is_egress("other") is True


class _Plain(_Engine):
    async def respond(self, request):
        return SimpleNamespace(
            text="直接回答",
            persona_id="t",
            provider="fake",
            prompt_tokens=1,
            completion_tokens=1,
            compression={},
            image_descriptions=[],
            tool_calls=[],
        )


@pytest.mark.asyncio
async def test_the_same_turn_without_tools_never_becomes_tainted() -> None:
    tools = _Tools()
    stage = ModelStage(engine=_Plain(), tools=tools)

    await stage.run(_ctx())

    assert tools.origins == []
