"""AI-backed pipeline stages: persona resolution, context, model call, safety."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time

from soapbot.ai.compressor import ContextCompressor
from soapbot.ai.engine import AIEngine, AIRequest, AIResult
from soapbot.ai.persona import PersonaStore
from soapbot.ai.streaming import SentenceAggregator
from soapbot.ai.token_budget import estimate_tokens
from soapbot.config import settings
from soapbot.core.adapter import Capability
from soapbot.core.message import MessageScene, MessageSegment, SegmentType
from soapbot.core.pipeline import PipelineContext, Stage, StageResult
from soapbot.core.progressive import ProgressiveSender
from soapbot.core.stages import _build_outgoing
from soapbot.core.text import INVISIBLE
from soapbot.i18n import t
from soapbot.providers.router import ProviderCooldownError
from soapbot.security.audit import get_audit_log
from soapbot.security.injection import (
    INJECTION_BLOCK_ON,
    PROMPT_MARKERS,
    injection_refusal,
    leaked_canary,
    looks_like_injection,
    redact,
)
from soapbot.security.provenance import (
    MODEL,
    MODEL_TAINTED,
    Provenance,
    ToolArguments,
)
from soapbot.voice.stt import render_prompt

logger = logging.getLogger(__name__)

MAX_TOOL_CALLS_PER_TURN = 8
"""Executed tool calls per assistant turn (audit S-AIM-11).
Nothing bounded this before: a model (or a relay) could return hundreds of calls, each
running a handler with its own timeout and each appending a 1200-character note to the
system prompt. Eight covers every real multi-tool turn and keeps one reply from turning
into an unbounded spend and an oversized prompt. The excess is reported to the model so
it can narrow the request instead of silently believing its calls ran.
"""

TOOL_CALL_TIMEOUT_S = 15.0
"""Wall clock for one tool call (owner decision, 2026-12-10).

Plugin workers had their own timeout; in-process tools and MCP sources had none, so a
hung handler could hold the whole reply. A timed-out call is reported as *not
completed* — the model must not present a result it never received.
"""

TOOL_TURN_BUDGET_S = 45.0
"""Total tool wall clock per assistant turn (three calls at the per-call cap)."""


class PersonaStage(Stage):
    """Resolve which persona card applies, and record it on the context."""

    name = "persona"

    def __init__(self, personas: PersonaStore) -> None:
        self.personas = personas

    async def run(self, ctx: PipelineContext) -> StageResult:
        persona, source = self.personas.resolve(
            group_id=ctx.event.group_id if ctx.event.scene is MessageScene.GROUP else "",
            user_id=ctx.event.sender.user_id,
        )
        if persona is not None:
            ctx.persona_id = persona.id
            ctx.persona_prompt = persona.system_prompt
            ctx.extras["persona_source"] = source
            ctx.extras["persona"] = persona
            # A card that names a language wins over the process default; a card that
            # says nothing leaves whatever the runtime set in place.
            if persona.locale:
                ctx.locale = persona.locale
        else:
            ctx.extras["persona_source"] = "none"
        return StageResult()


class ModelStage(Stage):
    """Call the AI engine and store the reply text on the context.

    Also runs the tool-call loop. Plugin tools were previously registered into a
    table nobody read: ``PluginToolRegistry.available_for`` had zero callers,
    ``AIRequest`` had no ``tools`` field, and the provider layer (which already
    serialised ``tools`` and parsed ``tool_calls``) therefore never received one.
    Every piece existed; the wire between them did not. A plugin could declare a
    tool, the WebUI would list it, and the model would never see it.
    """

    name = "model"

    #: How many rounds of "model asks for a tool, we answer, model continues" are
    #: allowed in one turn. Two is enough for "look something up, then summarise";
    #: a higher number turns one chat message into an unbounded spend, and a
    #: misbehaving model into a loop that bills the operator per iteration.
    MAX_TOOL_ROUNDS = 2

    def __init__(
        self,
        engine: AIEngine,
        compressor: ContextCompressor | None = None,
        *,
        tools=None,
        max_tool_rounds: int | None = None,
        streaming: bool = False,
        chunk_chars: int = 80,
        first_packet_deadline: float = 1.2,
        send_interval: float = 0.35,
        transcriber=None,
        token_budget=None,
        daily_budget=None,
        approvals=None,
    ) -> None:
        self.engine = engine
        self.compressor = compressor
        self.tools = tools
        if approvals is None:
            from soapbot.security.tool_approval import ToolApprovalGate

            approvals = ToolApprovalGate()
        self.approvals = approvals
        """Approval gate for read-class + egress-class combinations in one turn.

        A hand-built stage (tests) still gets a gate, so a mixed turn cannot
        bypass the gate merely because the assembler forgot to inject one.
        """
        self.transcriber = transcriber
        self.token_budget = token_budget
        """Optional :class:`soapbot.ai.token_budget.SessionTokenBudget`.

        ``None`` means ``SOAPBOT_MODEL_SESSION_TOKEN_BUDGET`` is 0, which is the
        default: a ceiling that stops replies is a deployment decision, not something
        an upgrade should switch on."""
        self.daily_budget = daily_budget
        """Optional :class:`soapbot.ai.token_budget.DailyTokenBudget`.

        Persisted deployment-wide ceiling (``SOAPBOT_MODEL_DAILY_TOKEN_BUDGET``). The
        session budget above is walkable by starting a new conversation; this one is
        not. Checked before each round and charged per round, like the session one."""
        """Optional inbound speech transcription. ``None`` keeps voice messages
        ignored, which is the behaviour before this feature existed — the alternative
        (answering a voice note with a guess about its contents) is worse than
        ignoring it, and silently answering nothing looks identical to a bug."""
        """Optional :class:`soapbot.plugins.dispatch.PluginToolRegistry`."""
        self.max_tool_rounds = (
            self.MAX_TOOL_ROUNDS if max_tool_rounds is None else max_tool_rounds
        )
        self.streaming = streaming
        """Opt-in. Progressive delivery changes the *shape* of what a group receives
        — several messages instead of one — so it is a deployment decision, not an
        implementation detail an operator should discover by counting messages."""
        self.chunk_chars = chunk_chars
        self.first_packet_deadline = first_packet_deadline
        self.send_interval = send_interval

    async def run(self, ctx: PipelineContext) -> StageResult:
        # A command already produced the reply; do not spend a model call on it.
        if ctx.extras.get("skip_model"):
            return StageResult()

        segments: list[MessageSegment] = ctx.extras.get("clean_segments") or ctx.event.segments
        user_text = "".join(
            s.plain() for s in segments if s.type is SegmentType.TEXT
        ).strip()
        images = [s for s in segments if s.type == SegmentType.IMAGE]

        persona = ctx.extras.get("persona")
        principal = ctx.extras.get("principal")

        # Transcribed speech is untrusted content that happens to have arrived as
        # audio: a member can say anything into a microphone. ``InjectionScreenStage``
        # cannot cover it — that stage runs before this one, and the text does not
        # exist until here — so the same screen and the same threshold are applied
        # locally. Skipping it would make "say it out loud" the way around a check
        # that every typed message has to pass.
        voice_stats = {"total": 0, "ok": 0, "failed": 0, "blocked": 0, "reasons": []}
        blocked_transcript = False
        if self.transcriber is not None:
            transcripts: list[str] = []
            for seg in segments:
                if seg.type is not SegmentType.RECORD:
                    continue
                voice_stats["total"] += 1
                result = await self.transcriber.transcribe_segment(seg)
                if result.ok:
                    voice_stats["ok"] += 1
                    suspicious, labels = looks_like_injection(result.text)
                    if suspicious:
                        ctx.extras.setdefault("injection_labels", []).extend(labels)
                        privileged = bool(getattr(principal, "is_privileged", False))
                        if not privileged and len(labels) >= INJECTION_BLOCK_ON:
                            voice_stats["blocked"] += 1
                            blocked_transcript = True
                            logger.warning(
                                "voice transcript quarantined trace=%s labels=%s",
                                ctx.event.trace_id,
                                labels[:4],
                            )
                            get_audit_log().record(
                                kind="injection",
                                action="detect_voice",
                                outcome="block",
                                principal=principal,
                                detail=",".join(labels[:4]),
                                trace_id=ctx.event.trace_id,
                                text_len=len(result.text),
                            )
                else:
                    voice_stats["failed"] += 1
                    voice_stats["reasons"].append(result.reason)
                transcripts.append(render_prompt(result, ctx.locale))

            if transcripts:
                # Joined once, in arrival order. Prepending inside the loop reversed a
                # message that carried more than one voice note: the second one came
                # out first.
                user_text = "\n".join([*transcripts, user_text]).strip()

        if voice_stats["total"]:
            # Observable in the trace page. A silent transcription failure is
            # indistinguishable from a user who said nothing.
            ctx.extras["voice"] = voice_stats
            if voice_stats["failed"]:
                logger.warning(
                    "voice transcription failed trace=%s reasons=%s",
                    ctx.event.trace_id,
                    voice_stats["reasons"],
                )

        if blocked_transcript:
            # Same shape as the screen stage: refuse in the reply, do not call the
            # model, and do not halt — the refusal still has to reach the group.
            ctx.model_reply = injection_refusal(ctx.locale, ctx.extras.get("injection_labels"))
            ctx.extras["skip_model"] = True
            ctx.extras["injection_blocked"] = True
            return StageResult()

        if not user_text and not images:
            return StageResult(halt=True, reason="empty_input")

        # Filtered, not merely gated: a tool the caller cannot use is not offered
        # at all, so the model cannot try, fail, and reveal its existence.
        available_tools: list[dict] = []
        if self.tools is not None:
            try:
                available_tools = self.tools.available_for(principal)
            except Exception as exc:  # pragma: no cover - registry must not break chat
                logger.warning("tool listing failed trace=%s: %s", ctx.event.trace_id, exc)

        notes: list[str] = []
        result = None
        rounds = 0
        #: Set once a tool has actually produced output in this turn. A fresh user
        #: message starts a fresh ModelStage turn, so the taint does not outlive the
        #: content that caused it.
        tainted = False

        session_key = ctx.event.session_key
        if self.daily_budget is not None and self.daily_budget.exceeded():
            # Deployment-wide, persisted: unlike the per-session ceiling below, a new
            # conversation does not get a new budget here.
            logger.warning(
                "daily token budget exhausted trace=%s used=%d limit=%d",
                ctx.event.trace_id,
                self.daily_budget.used(),
                self.daily_budget.limit,
            )
            get_audit_log().record(
                kind="budget",
                action="model_tokens_daily",
                outcome="deny",
                detail=(
                    f"deployment used {self.daily_budget.used()} of "
                    f"{self.daily_budget.limit} today"
                ),
                trace_id=ctx.event.trace_id,
            )
            ctx.model_reply = t("llm.daily_budget_exhausted", ctx.locale)
            ctx.extras["skip_model"] = True
            ctx.extras["token_budget_exhausted"] = True
            ctx.extras["daily_budget_exhausted"] = True
            ctx.usage = {"prompt_tokens": 0, "completion_tokens": 0}
            return StageResult()
        if self.token_budget is not None and self.token_budget.exceeded(session_key):
            # Checked before the round, not after: a ceiling that reports after the
            # expensive call is a log line, not a stop. The reply says why — a bot that
            # silently stops answering looks broken to the group.
            logger.warning(
                "model token budget exhausted trace=%s session_tokens=%d limit=%d",
                ctx.event.trace_id,
                self.token_budget.used(session_key),
                self.token_budget.limit,
            )
            get_audit_log().record(
                kind="budget",
                action="model_tokens",
                outcome="deny",
                detail=(
                    f"session used {self.token_budget.used(session_key)} of "
                    f"{self.token_budget.limit}"
                ),
                trace_id=ctx.event.trace_id,
            )
            ctx.model_reply = t("llm.budget_exhausted", ctx.locale)
            ctx.extras["skip_model"] = True
            ctx.extras["token_budget_exhausted"] = True
            ctx.usage = {"prompt_tokens": 0, "completion_tokens": 0}
            return StageResult()

        while True:
            req = AIRequest(
                session_key=ctx.event.session_key,
                user_text=user_text,
                persona=persona,
                images=images,
                group_name=ctx.event.group_name,
                sender_name=ctx.event.sender.display_name,
                recall_prompt=str(ctx.extras.get("recall_prompt") or ""),
                scene_card_prompt=str(ctx.extras.get("scene_card_prompt") or ""),
                scene_portrait_prompt=str(ctx.extras.get("scene_portrait_prompt") or ""),
                knowledge_prompt=str(ctx.extras.get("knowledge_prompt") or ""),
                # Tools are withdrawn on the final round: the model has had its
                # chances, and the remaining job is to answer with what it has.
                tools=available_tools if rounds < self.max_tool_rounds else [],
                tool_note="\n\n".join(notes),
            )
            # Stream only in a round where no tool can be requested. Tools are already
            # withdrawn on the final round (see above), so this is exactly the round
            # whose output cannot turn out to be a tool call after half of it has
            # already been delivered to the group.
            use_stream = (
                self.streaming
                and (not available_tools or rounds >= self.max_tool_rounds)
                and ctx.adapter.supports(Capability.PROGRESSIVE)
            )
            try:
                result = (
                    await self._stream_reply(ctx, req)
                    if use_stream
                    else await self.engine.respond(req)
                )
            except ProviderCooldownError as exc:
                # Every provider is in cooldown, so nothing was attempted. Halting here
                # would leave the group with silence, indistinguishable from a broken bot;
                # the operator's only signal would be someone complaining in the group.
                logger.warning(
                    "model unavailable (breaker open) trace=%s retry_in=%.0fs",
                    ctx.event.trace_id,
                    exc.retry_after,
                )
                ctx.extras["model_error"] = str(exc)
                ctx.extras["breaker_open"] = True
                ctx.model_reply = settings.model_error_notice
                ctx.extras["skip_model"] = True
                return StageResult()
            except Exception as exc:
                logger.error("model stage failed trace=%s: %s", ctx.event.trace_id, exc)
                ctx.extras["model_error"] = str(exc)
                return StageResult(halt=True, reason="model_failed")

            # Charged per round, not once per turn: a tool loop is several model calls
            # and the budget is about spend, not about messages.
            completion = result.completion_tokens or estimate_tokens(result.text)
            spent = result.prompt_tokens + completion
            if self.token_budget is not None:
                # Streaming replies usually report no usage, so the completion side is
                # estimated from the delivered text. Without this the ceiling counted
                # prompt tokens only, while the docstring promised a length estimate —
                # a streaming conversation could then spend nearly nothing on paper.
                self.token_budget.charge(session_key, spent)
            if self.daily_budget is not None:
                self.daily_budget.charge(spent)

            calls = result.tool_calls or []
            if not calls or rounds >= self.max_tool_rounds or self.tools is None:
                break

            rounds += 1
            round_notes, ran_any = await self._run_tools(
                ctx, calls, principal=principal, tainted=tainted
            )
            notes.append(round_notes)
            # Once the model has seen a tool's output, the next round's arguments are
            # derived from text an attacker may have written. Tag them as such: the
            # action boundary then refuses egress tools (send / post / http / control)
            # for the rest of this turn. Read-only tools stay usable.
            if ran_any:
                tainted = True
            # Preserve a partial answer: some providers return prose *and* a tool
            # call, and dropping the prose would lose context the model already
            # established. Used only if the later rounds produce nothing.
            if result.text:
                ctx.extras["model_partial_text"] = result.text

        if result is None:  # pragma: no cover - loop always assigns
            return StageResult(halt=True, reason="model_failed")

        text = result.text
        if not text.strip() and ctx.extras.get("model_partial_text"):
            text = str(ctx.extras["model_partial_text"])

        ctx.model_reply = text
        ctx.extras["tool_rounds"] = rounds
        ctx.extras["ai_result"] = {
            "persona_id": result.persona_id,
            "provider": result.provider,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "compression": result.compression,
            "image_descriptions": result.image_descriptions,
        }
        ctx.usage = {
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
        }
        return StageResult()

    async def _stream_reply(self, ctx: PipelineContext, req: AIRequest) -> AIResult:
        """Answer progressively: send each sentence as the model finishes it.

        Two failure policies are encoded here and both matter. If the provider dies
        *before* anything was delivered, the exception propagates so the ordinary
        failover path runs. If it dies *after* a sentence is in the group, the partial
        answer is kept and the interruption is recorded — a second complete answer
        on top of a fragment reads as two replies, one of them truncated.
        """
        call = await self.engine.prepare_stream(req)
        aggregator = SentenceAggregator(
            max_chars=self.chunk_chars,
            first_packet_deadline=self.first_packet_deadline,
        )
        sender = ProgressiveSender(
            ctx.adapter,
            lambda text, first: _build_outgoing(
                ctx, [MessageSegment.text(text)], reply=first
            ),
            min_interval=self.send_interval,
        )

        started = time.perf_counter()
        first_token_ms: float | None = None
        stream_error = ""

        blocked = ""
        stream = self.engine.stream(call)
        try:
            async for piece in stream:
                if first_token_ms is None:
                    first_token_ms = round((time.perf_counter() - started) * 1000, 2)
                for sentence in aggregator.feed(piece, time.perf_counter()):
                    # Guard each sentence *before* it leaves the process. This is the
                    # only place these guards can run on the streaming path: the text
                    # is already in the group by the time SafetyStage would see it.
                    clean, reason = scrub_sentence(sentence)
                    if reason:
                        blocked = reason
                        break
                    if clean and not await sender.send(clean):
                        break
                if blocked or not sender.ok or sender.truncated:
                    break
        except Exception as exc:  # provider died mid-answer
            stream_error = str(exc)
            logger.warning(
                "stream interrupted trace=%s after=%d sentences: %s",
                ctx.event.trace_id,
                len(sender.sent),
                exc,
            )
            if not sender.sent:
                # Nothing was delivered, so there is nothing to reconcile: fall back
                # to the ordinary call instead of failing a turn the user could have
                # had for the price of a second request.
                return await self.engine.respond(req)
        finally:
            await stream.aclose()

        if blocked:
            # The reply stopped being safe, so nothing further from it is delivered —
            # not the aggregator's tail, and not the rest of the stream. For a canary
            # echo that means the model copied untrusted framing out of its data, which
            # is either a leak or a successful injection; the whole answer is replaced
            # rather than guessed at, exactly as SafetyStage does off the stream path.
            ctx.extras["leak_blocked" if blocked == "leak" else "canary_blocked"] = True
            logger.warning(
                "streamed reply blocked trace=%s reason=%s after=%d sentences",
                ctx.event.trace_id,
                blocked,
                len(sender.sent),
            )
            if blocked == "canary":
                get_audit_log().record(
                    kind="injection",
                    action="output_canary",
                    outcome="block",
                    principal=ctx.extras.get("principal"),
                    trace_id=ctx.event.trace_id,
                )
                apology = t("llm.apology_retry", ctx.locale)
                # Only sent when nothing preceded it: an apology appended to a partial
                # answer reads as a second, contradictory reply.
                if not sender.sent:
                    await sender.send(apology)
        elif sender.ok and not stream_error:
            for sentence in aggregator.flush():
                clean, reason = scrub_sentence(sentence)
                if reason:
                    blocked = reason
                    ctx.extras["leak_blocked" if reason == "leak" else "canary_blocked"] = True
                    logger.warning(
                        "buffered sentence blocked trace=%s reason=%s",
                        ctx.event.trace_id,
                        reason,
                    )
                    break
                if not clean:
                    continue
                if not await sender.send(clean):
                    break

        delivered = "".join(sender.sent)
        stats = sender.stats()
        if blocked:
            stats["blocked"] = blocked
        if stream_error:
            # Surface the provider fault through the same field the reply stage
            # reports, so an operator reading one trace sees why the answer stopped.
            stats["error"] = stream_error
        ctx.extras["stream"] = {
            **stats,
            "first_token_ms": first_token_ms,
            "total_ms": round((time.perf_counter() - started) * 1000, 2),
            "interrupted": bool(stream_error),
        }
        ctx.extras["progressive_sent"] = bool(sender.sent)

        if not delivered:
            if blocked:
                # A second full call would be a second chance for the same model to
                # produce the same leak, and it would be paid for. The refusal is the
                # answer instead.
                logger.warning(
                    "streamed reply blocked with nothing delivered trace=%s reason=%s",
                    ctx.event.trace_id,
                    blocked,
                )
                return AIResult(
                    text=t("llm.apology_retry", ctx.locale),
                    persona_id=call.persona_id,
                    provider=call.provider,
                    prompt_tokens=call.prompt_tokens,
                    compression=call.compression,
                    image_descriptions=call.image_descriptions,
                )
            # Nothing reached the group, so nothing has to be reconciled: take the
            # ordinary path and let the user get a single normal reply.
            logger.info("stream produced nothing trace=%s, falling back", ctx.event.trace_id)
            return await self.engine.respond(req)

        return AIResult(
            text=delivered,
            persona_id=call.persona_id,
            provider=call.provider,
            prompt_tokens=call.prompt_tokens,
            compression=call.compression,
            image_descriptions=call.image_descriptions,
        )

    async def _run_tools(
        self, ctx: PipelineContext, calls: list[dict], *, principal, tainted: bool = False
    ) -> tuple[str, bool]:
        """Execute the model's tool calls and render their results as a note.

        Every call is authorised *again* here, inside the registry, against the
        principal resolved for this message. The model decided what to call; the
        host decides whether it may. Passing the model's choice straight to a
        handler would make prompt text equivalent to a permission grant.

        ``tainted`` marks a round that follows one whose output the model has already
        seen: the arguments are then tagged as derived from tool content, and the
        registry refuses egress tools for them. Returns ``(note, ran_any)`` — the flag
        becomes the next round's ``tainted``.
        """
        lines: list[str] = []
        executed: list[str] = []
        budget = MAX_TOOL_CALLS_PER_TURN
        refused_count = 0
        refused_time = 0
        timed_out = 0
        turn_deadline = asyncio.get_running_loop().time() + TOOL_TURN_BUDGET_S
        for call in calls:
            if budget <= 0:
                refused_count += 1
                continue
            remaining = turn_deadline - asyncio.get_running_loop().time()
            if remaining <= 0.1:
                # The turn budget is spent. Report it instead of silently pretending
                # the rest ran; the model may still answer with what it has.
                refused_time += 1
                continue
            budget -= 1
            fn = call.get("function") if isinstance(call, dict) else None
            name = str((fn or {}).get("name") or "").strip()
            raw_args = (fn or {}).get("arguments")
            if not name:
                continue

            arguments: dict = {}
            if isinstance(raw_args, str) and raw_args.strip():
                try:
                    parsed = json.loads(raw_args)
                    arguments = parsed if isinstance(parsed, dict) else {}
                except json.JSONDecodeError:
                    # A model that emits invalid JSON gets a correction, not an
                    # exception: failing the whole turn over a malformed argument
                    # is a denial of service the user can trigger by phrasing.
                    lines.append(f"工具 {name}：参数不是合法 JSON，未执行。")
                    continue
            elif isinstance(raw_args, dict):
                arguments = raw_args

            # Per-turn cross-class gate: a turn that already executed a tool of one
            # class (read / egress) needs owner approval before executing a tool of
            # the other class. Registered *before* arguments cross into the registry
            # so a refusal never reaches a handler. Only the first call of the new
            # class asks; once approved, the rest of the turn may use either class.
            classifier = getattr(self.tools, "tool_class", None)
            tool_class = ""
            if callable(classifier):
                try:
                    tool_class = str(classifier(name))
                except Exception:
                    # A classifier failure must not open the gate.
                    tool_class = "egress"
            if tool_class:
                seen_classes = ctx.extras.setdefault("_tool_classes_seen", set())
                refused_classes = ctx.extras.setdefault("_tool_classes_refused", set())
                if tool_class in refused_classes:
                    lines.append(f"工具 {name}：跨类工具组合未获批准，未执行。")
                    continue
                if seen_classes and tool_class not in seen_classes:
                    prior_class = sorted(seen_classes)[0]
                    remaining_after_wait = max(0.0, remaining - 0.5)
                    approved = await self.approvals.request(
                        session_key=ctx.event.session_key,
                        tool=name,
                        tool_class=tool_class,
                        prior_class=prior_class,
                        requester_id=str(getattr(principal, "user_id", "") or ""),
                        requester_name=str(getattr(principal, "display_name", "") or ""),
                        timeout_s=remaining_after_wait,
                    )
                    if not approved:
                        # Sticky for the rest of this turn: one refusal must not
                        # produce a prompt per call.
                        refused_classes.add(tool_class)
                        lines.append(f"工具 {name}：跨类工具组合未获批准，未执行。")
                        continue
                    remaining = turn_deadline - asyncio.get_running_loop().time()
                    if remaining <= 0.1:
                        refused_time += 1
                        continue
                    seen_classes.add(tool_class)
                    ctx.extras["tool_classes"] = ",".join(sorted(seen_classes))
                else:
                    seen_classes.add(tool_class)
                    ctx.extras["tool_classes"] = ",".join(sorted(seen_classes))

            # Model output crosses the trust boundary at this exact line. Tag it before
            # it reaches the registry; the registry re-validates the tag and checks
            # resource-selecting parameters at its own action boundary. Parsing above
            # established structure only — it made no authorisation decision.
            #
            # A tainted round (earlier tool output is already in the prompt) is tagged
            # separately: the registry then refuses egress tools, which closes the
            # "poisoned tool result drives a send" path without a check-then-act gap.
            arguments = ToolArguments(
                arguments,
                provenance=Provenance(origin=MODEL_TAINTED if tainted else MODEL),
            )

            call_timeout = min(TOOL_CALL_TIMEOUT_S, remaining)
            try:
                output = await asyncio.wait_for(
                    self.tools.invoke(
                        name,
                        arguments,
                        principal=principal,
                        session_key=ctx.event.session_key,
                    ),
                    timeout=call_timeout,
                )
            except TimeoutError:
                timed_out += 1
                logger.warning(
                    "tool timed out trace=%s tool=%s budget=%.1fs",
                    ctx.event.trace_id,
                    name,
                    call_timeout,
                )
                # "Not completed" is the only honest wording: a handler may have run
                # with side effects before the deadline, and the model must not claim
                # a result it never saw.
                lines.append(f"工具 {name}：超过 {call_timeout:.0f}s 未完成，结果未知。")
                continue
            except Exception as exc:
                logger.warning(
                    "tool invocation failed trace=%s tool=%s err=%s",
                    ctx.event.trace_id,
                    name,
                    type(exc).__name__,
                )
                output = "工具执行失败。"
            executed.append(name)
            lines.append(f"工具 {name} 返回：{str(output)[:1200]}")

        ctx.extras["tools_used"] = executed
        if refused_count:
            # Say it in the note: a model told nothing assumes the rest ran, and may
            # report results it never received.
            lines.append(
                f"单轮工具调用超过 {MAX_TOOL_CALLS_PER_TURN} 次上限，其余 {refused_count} 个未执行。"
            )
        if refused_time:
            lines.append(
                f"本轮工具预算 {TOOL_TURN_BUDGET_S:.0f}s 已用尽，其余 {refused_time} 个未执行。"
            )
        if timed_out:
            lines.append(f"其中 {timed_out} 个工具调用超时，结果未知。")
        return "\n".join(lines), bool(executed)


#: Strings that only ever appear in the system prompt. A reply containing one means the
#: model copied its instructions out of the prompt.
#:
#: Defined in ``security.injection`` (as ``PROMPT_MARKERS``) because the provider layer
#: needs the same list to strip echoed prompts out of diagnostic text; imported here so
#: the two consumers cannot drift. Two copies of this list would drift, and the copy that
#: drifted would be the one that stops protecting anything.
_LEAK_MARKERS = PROMPT_MARKERS

#: The one shared table; see :mod:`soapbot.core.text`.
_INVISIBLE = INVISIBLE


def scrub_sentence(text: str) -> tuple[str, str]:
    """Clean one unit of model output. Returns ``(text, block_reason)``.

    ``block_reason`` is ``""`` when the text is safe to deliver, ``"leak"`` when a
    system-prompt marker was found (the text is truncated at the marker, which is what
    ``SafetyStage`` always did), or ``"canary"`` when the model echoed the
    untrusted-content canary (the text is empty and the whole reply must be dropped).

    Extracted so the two delivery paths cannot disagree. The streaming path sends
    sentences while the model is still talking, which means ``SafetyStage`` — a stage
    that runs afterwards — never sees them. Before this function existed, a streamed
    reply bypassed the leak check, the canary drop and credential redaction entirely:
    the guards were real, tested, and simply not on the path that runs by default.
    """
    text = text.translate(_INVISIBLE)
    # Canary first, and deliberately: the canary lives inside the same framing that
    # carries the boundary marker, so a canary echo would otherwise be classified as a
    # "leak" and merely truncated — keeping the text the model lifted out of its
    # untrusted block. The stricter verdict has to win.
    if leaked_canary(text):
        return "", "canary"
    for marker in _LEAK_MARKERS:
        if marker in text:
            return text.split(marker)[0].strip(), "leak"
    return redact(text), ""


class SafetyStage(Stage):
    """Output cleaning before delivery.

    Deterministic, because trusting the model to police itself is not a strategy:
    - strip control chars and zero-width characters
    - collapse runaway whitespace
    - enforce the persona's char budget (hard cut with ellipsis)
    - refuse to echo the system prompt verbatim

    Note on ordering: this stage runs *after* the model stage, so it only guards the
    non-streaming path. ``scrub_sentence`` is the shared rule both paths apply; this
    stage's own invocation of it is the second line of defence, not the only one.
    """

    name = "safety"

    def __init__(self, max_chars: int = 1500) -> None:
        self.max_chars = max_chars

    async def run(self, ctx: PipelineContext) -> StageResult:
        text = ctx.model_reply or ""
        text = text.translate(_INVISIBLE)
        text = re.sub(r"\n{4,}", "\n\n\n", text)
        text = re.sub(r"[ \t]{3,}", " ", text).strip()

        for marker in _LEAK_MARKERS:
            if marker in text:
                logger.warning("possible system prompt leak blocked trace=%s", ctx.event.trace_id)
                text = text.split(marker)[0].strip()
                ctx.extras["leak_blocked"] = True

        # If the model echoed the untrusted-content canary it means it copied
        # retrieved/user text out of its data framing. That is either a leak or a
        # successful injection, so drop the whole reply rather than guess.
        if leaked_canary(text):
            logger.error(
                "model echoed the untrusted-content canary; dropping reply trace=%s",
                ctx.event.trace_id,
            )
            audit = get_audit_log()
            audit.record(
                kind="injection",
                action="output_canary",
                outcome="block",
                principal=ctx.extras.get("principal"),
                trace_id=ctx.event.trace_id,
            )
            ctx.extras["canary_blocked"] = True
            ctx.model_reply = t("llm.apology_retry", ctx.locale)
            ctx.outbound = _build_outgoing(
                ctx, [MessageSegment.text(ctx.model_reply)]
            )
            return StageResult()

        # Mask anything that looks like a credential before it leaves the process.
        text = redact(text)

        persona = ctx.extras.get("persona")
        limit = self.max_chars
        if persona is not None and getattr(persona, "max_reply_chars", 0):
            limit = min(limit, int(persona.max_reply_chars))
        if len(text) > limit:
            text = text[: max(0, limit - 1)] + "…"
            ctx.extras["reply_truncated"] = True

        if not text:
            # A reply that was only whitespace/invisible characters is no reply. Clear
            # it too: callers test `ctx.model_reply` for truthiness, and the original
            # "   " is truthy — the chat endpoint answered 200 with blank text instead
            # of treating this as a halted turn.
            ctx.model_reply = ""
            return StageResult(halt=True, reason="empty_after_safety")

        ctx.model_reply = text
        ctx.outbound = _build_outgoing(ctx, [MessageSegment.text(text)])
        return StageResult()
