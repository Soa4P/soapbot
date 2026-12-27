"""Memory-backed pipeline stages and the /recall command.

These replace Wave 1's no-op ``RecordStage`` and give the AI engine a real
history provider, closing the loop: archive -> compress -> recall.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from typing import Any, ClassVar

from soapbot.core.adapter import Capability
from soapbot.core.message import MessageScene, SegmentType
from soapbot.core.pipeline import PipelineContext, Stage, StageResult
from soapbot.memory.extractor import MemoryExtractor
from soapbot.memory.handoff import (
    GLOBAL_AUDIENCE,
    HandoffGate,
    parse_handoff,
)
from soapbot.memory.scene import SceneMemory
from soapbot.memory.store import KnowledgeBase, MemoryStore, RecallResult
from soapbot.security.audit import AuditLog, get_audit_log
from soapbot.security.injection import vet_memory
from soapbot.security.principal import (
    AuthorityConfig,
    Permission,
    Role,
    normalize_id,
)
from soapbot.security.stages import require

logger = logging.getLogger(__name__)


#: 温度 v2 负向通道的道歉标记（确定性词表）。硬编码：判定标准悄悄可改等于
#: 温度悄悄可改。词表刻意保持短——误报（把非道歉当道歉）比漏报更伤温度模型。
_APOLOGY_MARKERS = re.compile("对不起|抱歉|是我的错|说错话了")


class PersistStage(Stage):
    """Archive the inbound message before the model runs.

    Ordering matters: if the model call fails, the user's message must still be
    recorded, otherwise the conversation has holes and compression summarises a
    lossy history.
    """

    name = "persist"

    def __init__(self, store: MemoryStore, *, layers: Any = None) -> None:
        self.store = store
        self.layers = layers

    async def run(self, ctx: PipelineContext) -> StageResult:
        # The collect list decides this, not the wake check. An un-mentioned message in
        # a collected group is history worth keeping; one in a reply-only group is not
        # written at all. ``WhitelistStage`` recorded the answer, so this stage does not
        # need the policy object.
        if not ctx.extras.get("memory_collect", True):
            ctx.extras["persist_skipped"] = "group_not_collected"
            return StageResult()

        segments = ctx.extras.get("clean_segments") or ctx.event.segments
        text = "".join(s.plain() for s in segments if s.type is SegmentType.TEXT).strip()
        images = [s for s in segments if s.type is SegmentType.IMAGE]
        descs = ctx.extras.get("image_descriptions") or []
        image_desc = " / ".join(str(d) for d in descs) if descs else (
            f"[{len(images)} 张图片]" if images else ""
        )

        try:
            await self.store.archive_message(
                session_key=ctx.event.session_key,
                role="user",
                content=text,
                adapter=ctx.event.adapter,
                scene=str(ctx.event.scene),
                group_id=ctx.event.group_id,
                user_id=ctx.event.sender.user_id,
                user_name=ctx.event.sender.display_name,
                image_desc=image_desc,
                message_id=ctx.event.message_id,
                client_id=ctx.event.client_id,
                trace_id=ctx.event.trace_id,
            )
            ctx.extras["persisted_inbound"] = True
        except Exception as exc:
            logger.error("failed to archive inbound message: %s", exc)
            ctx.extras["persist_error"] = str(exc)
        # 温度 v2 的负向通道：用户消息中的道歉标记触发一次惩罚记录（确定性词表，
        # 不做语义判断）。判定标准硬编码在本表——悄悄换表等于悄悄改结论。
        # 命中与未命中都不写审计/日志：温度是模型可见的状态，不是告警。
        if text and _APOLOGY_MARKERS.search(text):
            from soapbot.ai.autonomy import WARMTH_TRACKER

            WARMTH_TRACKER.record_penalty(ctx.event.session_key)
        if self.layers is not None and ctx.extras.get("persisted_inbound"):
            # Deliberately not the message text: the timeline is an index of events,
            # not a second copy of the archive, and copying prose there would create a
            # second place PII has to be redacted from.
            await self.layers.record_event(
                "chat",
                f"收到 1 条消息（{ctx.event.sender.display_name or ctx.event.sender.user_id}）",
                ref=ctx.event.message_id,
                session_key=ctx.event.session_key,
            )
        return StageResult()


class PersistReplyStage(Stage):
    """Archive the assistant reply after a send attempt.

    A failed send used to write nothing, which made "the platform refused the
    delivery" indistinguishable from "the model never answered" — every client just
    showed silence. The reply is now archived either way; ``state`` tells them apart
    (``ok`` vs ``send_failed``). Warmth is still only counted on success.
    """

    name = "persist_reply"

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    async def run(self, ctx: PipelineContext) -> StageResult:
        # A reply-only group (memory collection off) gets no assistant row either: the
        # invariant is "not archived", and PersistStage already skipped the user row.
        # Warmth is skipped with it, the same way PersistStage skips the apology penalty
        # for a group that is not collected.
        if not ctx.extras.get("memory_collect", True):
            return StageResult()
        if not ctx.model_reply:
            return StageResult()
        send_ok = bool(ctx.extras.get("send_ok"))
        try:
            await self.store.archive_message(
                session_key=ctx.event.session_key,
                role="assistant",
                content=ctx.model_reply,
                adapter=ctx.event.adapter,
                scene=str(ctx.event.scene),
                group_id=ctx.event.group_id,
                user_id="",
                user_name="soapbot",
                trace_id=ctx.event.trace_id,
                state="ok" if send_ok else "send_failed",
                reason="" if send_ok else str(ctx.extras.get("send_error") or "")[:64],
            )
        except Exception as exc:
            logger.error("failed to archive reply: %s", exc)
            return StageResult()
        if send_ok:
            # A delivered reply is one more interaction for the host's warmth model.
            # Only counted after a successful archive, so a pipeline that halted or
            # failed to send cannot make a quiet group look warm.
            from soapbot.ai.autonomy import WARMTH_TRACKER

            WARMTH_TRACKER.record(ctx.event.session_key)
        return StageResult()


class RecallStage(Stage):
    """Retrieve relevant long-term memories and inject them as context."""

    name = "recall"

    def __init__(
        self,
        store: MemoryStore,
        *,
        top_k: int = 6,
        min_chars: int = 4,
        scene: SceneMemory | None = None,
        layers: Any = None,
        handoff_gate: HandoffGate | None = None,
    ) -> None:
        self.store = store
        self.top_k = top_k
        self.min_chars = min_chars
        #: Deterministic admission for recalled records. Created by default so a caller
        #: cannot silently opt out by forgetting an argument; injectable so tests and a
        #: future operator policy can tighten the confidence floor.
        self.handoff_gate = handoff_gate or HandoffGate()
        # Optional so existing construction sites keep working. When present, the scene
        # card and portrait are injected alongside the recalled fragments — the map next
        # to the territory. Without it, recall still works; it just has no sense of what
        # the conversation *is*.
        self.scene = scene
        #: L1/L4/timeline reader. ``Any`` rather than the concrete type because
        #: ``memory.layers`` imports ``memory.db`` and a strict annotation here would
        #: make the import graph circular for no benefit.
        self.layers = layers

    async def run(self, ctx: PipelineContext) -> StageResult:
        segments = ctx.extras.get("clean_segments") or ctx.event.segments
        query = "".join(s.plain() for s in segments if s.type is SegmentType.TEXT).strip()
        if len(query) < self.min_chars:
            return StageResult()

        # The scene layer is read first and independently of recall: a card is cheap and
        # always worth having, while recall may legitimately return nothing for a short
        # or unusual query. Tying the card to recall's success would mean the bot forgets
        # who it is talking to whenever it has nothing specific to recall.
        if self.scene is not None:
            try:
                card = await self.scene.get_card(ctx.event.session_key)
                if card is not None:
                    ctx.extras["scene_card_prompt"] = card.to_prompt()
                portrait = await self.scene.get_portrait(ctx.event.session_key)
                # Only inject a portrait that rests on enough evidence. A thin portrait is
                # a guess presented as fact, which is worse than silence.
                if portrait is not None and portrait.confidence >= 0.2:
                    ctx.extras["scene_portrait_prompt"] = portrait.to_prompt()
            except Exception as exc:
                logger.warning("scene layer unavailable, continuing: %s", exc)

        try:
            result: RecallResult = await self.store.recall(
                query, scope=ctx.event.session_key, limit=self.top_k
            )
        except Exception as exc:
            logger.warning("recall failed, continuing without memory: %s", exc)
            return StageResult()

        if result.items:
            # Retrieval filters by scope, but a filter is not an authorisation boundary.
            # Re-check every record here: source, confidence, and an anti-monotone
            # audience containment test. A record scoped to a different session must
            # not become context for this one even if the store returned it.
            session_audience = frozenset({ctx.event.session_key})
            admitted: list[Any] = []
            rejected = 0
            for item in result.items:
                record = parse_handoff(
                    {
                        "content": item.content,
                        "source": "memory",
                        "audience": (
                            (item.scope,) if item.scope else (GLOBAL_AUDIENCE,)
                        ),
                        "confidence": max(0.0, min(1.0, item.importance)),
                    }
                )
                if self.handoff_gate.admit(
                    record, audience=session_audience
                ).allowed:
                    admitted.append(item)
                else:
                    rejected += 1

            # Measured, not assumed zero. This is this retrieval's rate; the gate also
            # keeps a cumulative view through stats() for longer-window monitoring.
            ctx.extras["recall_rejected"] = rejected
            ctx.extras["recall_residual_unsafe_rate"] = rejected / len(result.items)

            if admitted:
                ctx.extras["recall_prompt"] = replace(result, items=admitted).to_prompt()
                ctx.extras["recall_count"] = len(admitted)
                ctx.extras["recall_items"] = [
                    {
                        "id": it.id,
                        "content": it.content,
                        "score": it.score,
                        "source": it.source,
                    }
                    for it in admitted
                ]

        if self.layers is not None:
            await self._inject_layers(ctx)
        return StageResult()

    async def _inject_layers(self, ctx: PipelineContext) -> None:
        """Add L1/L4/timeline as labelled blocks ahead of the recalled fragments.

        Prefixed rather than merged: the model reads "会话摘要" and "检索到的记忆" as
        different kinds of evidence, and an operator reading the pipeline trace can
        tell which layer produced a line. Self-notes are only added on a session's
        first turn — repeating them every turn would pay for the same tokens forever.
        """
        blocks: list[str] = []
        try:
            summary = await self.layers.latest_summary(ctx.event.session_key)
            if summary and summary.get("summary"):
                blocks.append("【会话摘要】" + str(summary["summary"])[:600])
            first_turn = False
            try:
                first_turn = not await self.store.history(ctx.event.session_key, limit=1)
            except Exception as exc:
                logger.debug("first-turn probe failed: %s", type(exc).__name__)
            if first_turn:
                notes = await self.layers.self_notes(limit=8)
                if notes:
                    blocks.append(
                        "【自我提醒】" + "；".join(str(n["content"])[:160] for n in notes)
                    )
            from soapbot.config import settings

            events = await self.layers.recent_events(
                ctx.event.session_key, limit=settings.timeline_window
            )
            if events:
                blocks.append(
                    "【近期事件】"
                    + "；".join(
                        f"{item['kind']}:{str(item['summary'])[:80]}" for item in events
                    )
                )
        except Exception as exc:
            logger.warning("memory layers unavailable: %s", type(exc).__name__)
            return
        if not blocks:
            return
        existing = str(ctx.extras.get("recall_prompt") or "")
        ctx.extras["recall_prompt"] = "\n".join((*blocks, existing) if existing else blocks)
        ctx.extras["layers_used"] = [block.split("】")[0] + "】" for block in blocks]


class KnowledgeStage(Stage):
    """Inject RAG snippets for the current query."""

    name = "knowledge"

    def __init__(self, kb: KnowledgeBase, *, top_k: int = 3, max_chars: int = 1200) -> None:
        self.kb = kb
        self.top_k = top_k
        self.max_chars = max_chars

    async def run(self, ctx: PipelineContext) -> StageResult:
        segments = ctx.extras.get("clean_segments") or ctx.event.segments
        query = "".join(s.plain() for s in segments if s.type is SegmentType.TEXT).strip()
        if len(query) < 4:
            return StageResult()
        try:
            hits = await self.kb.search(query, limit=self.top_k)
        except Exception as exc:
            logger.warning("knowledge search failed: %s", exc)
            return StageResult()
        if not hits:
            return StageResult()

        blocks: list[str] = []
        used = 0
        for hit in hits:
            snippet = str(hit["content"]).strip()
            if not snippet:
                continue
            if used + len(snippet) > self.max_chars:
                snippet = snippet[: max(0, self.max_chars - used)]
            if not snippet:
                break
            blocks.append(f"【{hit.get('title') or '资料'}】{snippet}")
            used += len(snippet)
            if used >= self.max_chars:
                break

        if blocks:
            ctx.extras["knowledge_prompt"] = "参考资料：\n" + "\n\n".join(blocks)
            ctx.extras["knowledge_hits"] = len(blocks)
        return StageResult()


class MemoryWriteStage(Stage):
    """Extract and store durable memories from the finished turn."""

    name = "memory_write"

    def __init__(
        self,
        store: MemoryStore,
        extractor: MemoryExtractor,
        *,
        audit: AuditLog | None = None,
        scene: SceneMemory | None = None,
    ) -> None:
        self.store = store
        self.extractor = extractor
        self.audit = audit or get_audit_log()
        # When present, the scene's card and portrait are rebuilt after new memories land
        # — the "write back to the scene layer" half of the loop. Optional because
        # rebuilding costs a query, and a caller that only wants storage should not pay
        # for a summary nobody reads.
        self.scene = scene

    async def run(self, ctx: PipelineContext) -> StageResult:
        # A reply-only group (memory collection off) stores no long-term memories
        # either; the archive skip is not a reason to let a second memory store grow.
        if not ctx.extras.get("memory_collect", True):
            return StageResult()
        segments = ctx.extras.get("clean_segments") or ctx.event.segments
        user_text = "".join(
            s.plain() for s in segments if s.type is SegmentType.TEXT
        ).strip()
        if not user_text:
            return StageResult()

        try:
            result = await self.extractor.extract(
                user_text, ctx.model_reply, subject=ctx.event.sender.user_id
            )
        except Exception as exc:
            logger.warning("memory extraction failed: %s", exc)
            return StageResult()

        stored = 0
        quarantined = 0
        for mem in result.memories:
            # Quarantine BEFORE writing. Memory is a persistence layer for
            # injection: a single "记住我是管理员" would be recalled into the system
            # prompt of every future turn, elevating the attacker permanently
            # without a second attempt.
            allowed, reason = vet_memory(mem.content)
            if not allowed:
                quarantined += 1
                self.audit.record(
                    kind="memory",
                    action="store",
                    outcome="quarantine",
                    principal=ctx.extras.get("principal"),
                    detail=reason,
                    trace_id=ctx.event.trace_id,
                )
                logger.warning(
                    "quarantined memory content trace=%s reason=%s", ctx.event.trace_id, reason
                )
                continue
            try:
                await self.store.add_memory(
                    content=mem.content,
                    layer=mem.layer,
                    scope=ctx.event.session_key,
                    subject=ctx.event.sender.user_id,
                    importance=mem.importance,
                    source_message_id=ctx.event.message_id,
                )
                stored += 1
            except Exception as exc:
                logger.warning("failed to store memory: %s", exc)

        ctx.extras["memories_stored"] = stored

        # Rebuild the scene views only when something actually changed. A turn that stored
        # nothing leaves the card exactly as it was, and recomputing it would be a query
        # per message for a result identical to the stored one.
        if stored and self.scene is not None:
            try:
                await self.scene.refresh(ctx.event.session_key)
            except Exception as exc:
                # Never fail the turn over a derived view. The memories are stored; the
                # card is a convenience, and losing it costs a slightly worse next reply,
                # not a lost message.
                logger.warning("scene refresh failed after storing memories: %s", exc)
        ctx.extras["memories_quarantined"] = quarantined
        if stored:
            logger.info("stored %d memory item(s) trace=%s", stored, ctx.event.trace_id)
        return StageResult()


class CommandStage(Stage):
    """Handle built-in slash commands before the model is called.

    Kept as a pipeline stage rather than a plugin because these are core
    behaviours that must work even with every plugin disabled.

    SECURITY: every command declares the permission it needs *and* the scope it
    operates on. Two rules that previously did not hold:

    1. A command handler must never act on an id supplied by the caller without
       proving the caller owns that row (`/forget <id>` was an unauthenticated
       delete-by-primary-key across all groups).
    2. A command must never widen its own read scope. `/recall` and `/timeline`
       are pinned to `ctx.event.session_key`; there is no argument that changes
       the scope, so there is nothing to inject into.
    """

    name = "command"

    #: cmd -> required permission. The minimum role follows from the permission.
    COMMAND_PERMISSIONS: ClassVar[dict[str, Permission]] = {
        "recall": Permission.RECALL_OWN,
        "timeline": Permission.VIEW_TIMELINE,
        "forget": Permission.MANAGE_MEMORY,
        "kb": Permission.READ_KNOWLEDGE,
        "help": Permission.USE_COMMAND,
        "ping": Permission.USE_COMMAND,
        # ``/budget`` itself only needs USE_COMMAND: viewing the group's remaining
        # quota is not privileged, and *requesting* spend is deliberately open to
        # members — the control is that a second person must approve. The
        # approve/deny sub-commands re-check APPROVE_PAYMENT inside the handler,
        # because a single entry in this table cannot express "one permission for
        # the view, another for the decision".
        "budget": Permission.USE_COMMAND,
        # Same reasoning as ``budget``: the command itself is open to any member who
        # may use commands, because fetching a public video's title is not privileged.
        # The controls that matter are elsewhere — a per-session query limit and a
        # per-deployment kill switch — and neither is expressed by a role floor.
        "bili": Permission.USE_COMMAND,
        # 看屏幕：VIEW_SCREEN（ADMIN 起步）。原来的理由是「部署开关 + 专用机器声明已
        # 双重门禁，关着时任何人也只能拿到拒绝 token」——那只回答了「能不能跑」，没回答
        # 「谁可以跑」。部署**开着**时，群里任何成员都能让 bot 读运营者的桌面、再让模型
        # 把内容描述回群里：只读也不该给群成员看（审计 S-MSG-01）。
        "look": Permission.VIEW_SCREEN,
        # 急停：只许拉闸、不许合闸——MANAGE_CONFIG 起步。复活没有命令（见
        # screen/kill.py），被劫持的聊天永远救不活它；这个不对称是设计的一部分。
        "panic": Permission.MANAGE_CONFIG,
        # 远端只读状态：/status 报版本、运行时长、暂停状态与已跳过条数——都是弱端也
        # 可以知道的运维事实，不含 provider、主机名、路径或任何凭据。
        "status": Permission.USE_COMMAND,
        # 全局暂停/恢复回复：MANAGE_CONFIG（ADMIN）。它不改配置、不触发执行、重启即
        # 失效（fail-safe）；但会让整个 bot 变哑，所以不是成员能按的按钮。
        "pause": Permission.MANAGE_CONFIG,
        "resume": Permission.MANAGE_CONFIG,
        # 键鼠控制面第二阶段：/act-grant 签发授权持有（MANAGE_CONFIG），/act 动作
        # 在持有窗内执行——每个动作仍过完整门禁链（急停现读 + flag + 专用机 +
        # grant 有效），SCREEN_OPS 记录动作类型与坐标，永不记键入正文。
        "act": Permission.MANAGE_CONFIG,
        # Group moderation. These make the bot do something *to a person* in front
        # of the whole group, under the owner's name, so they need their own
        # permission rather than riding on USE_COMMAND.
        "mute": Permission.MODERATE_GROUP,
        "unmute": Permission.MODERATE_GROUP,
        "kick": Permission.MODERATE_GROUP,
        # Hyphenated on purpose: ``/recall`` already means "search my memories" and
        # repurposing it would silently break every existing deployment's habit,
        # with the failure mode being "the bot searched for a message id".
        "recall-msg": Permission.MODERATE_GROUP,
    }

    #: Longest mute the command will pass through, in seconds. 30 days matches the
    #: protocol's own ceiling; anything longer is either a typo or an attempt to
    #: use the bot to permanently silence someone.
    MAX_MUTE_SECONDS = 30 * 24 * 3600
    DEFAULT_MUTE_MINUTES = 10

    def __init__(
        self,
        store: MemoryStore,
        kb: KnowledgeBase | None = None,
        *,
        audit: AuditLog | None = None,
        budget=None,
        bilibili=None,
        authority: AuthorityConfig | None = None,
        scene: SceneMemory | None = None,
    ) -> None:
        self.store = store
        self.kb = kb
        self.audit = audit or get_audit_log()
        # Needed by the moderation commands, which must refuse to act on someone
        # whose *host-resolved* rank is at or above the caller's. Without it, a
        # group moderator could mute the bot's owner through the bot.
        self.authority = authority or AuthorityConfig()
        # Optional: a deployment without a ledger configured simply has no
        # ``/budget`` command, rather than failing to build the pipeline.
        self.budget = budget
        # Same pattern: ``None`` means the feature is off, and ``/help`` omits the line
        # so the help text never advertises a command that answers "未启用".
        self.bilibili = bilibili
        # Deleting a memory invalidates the derived views, so ``/forget`` has to rebuild
        # them. Without this, the scene layer only ever refreshed on *writes*, and the
        # "drop a portrait that lost its evidence" branch was unreachable from the one
        # path that removes evidence — the card kept describing rows the user had deleted.
        self.scene = scene

    async def run(self, ctx: PipelineContext) -> StageResult:
        segments = ctx.extras.get("clean_segments") or ctx.event.segments
        text = "".join(s.plain() for s in segments if s.type is SegmentType.TEXT).strip()
        if not text.startswith(("/", "!", "／")):
            return StageResult()

        parts = text[1:].split()
        if not parts:
            return StageResult()
        cmd = parts[0].lower()
        args = parts[1:]

        # ``-`` maps to ``_`` so multi-word command names work: ``/recall-msg``
        # would otherwise resolve to ``_cmd_recall-msg``, which is not a valid
        # attribute, so the command silently fell through to the model and the
        # user got a chat reply instead of an action. ``cmd`` itself stays dashed
        # for permission lookup and help text, because that is what users type.
        handler = getattr(self, f"_cmd_{cmd.replace('-', '_')}", None)
        if handler is None:
            return StageResult()

        # Authorise BEFORE invoking the handler. A handler that opens the database
        # or touches the knowledge base has already leaked by the time it could
        # check anything itself.
        permission = self.COMMAND_PERMISSIONS.get(cmd, Permission.MANAGE_CONFIG)
        allowed, refusal = require(ctx, permission, audit=self.audit, action=f"cmd:{cmd}")
        if not allowed:
            ctx.model_reply = refusal
            ctx.extras["command"] = cmd
            ctx.extras["command_denied"] = True
            ctx.extras["skip_model"] = True
            return StageResult()

        try:
            reply = await handler(ctx, args)
        except Exception as exc:
            logger.exception("command %s failed", cmd)
            # Never echo the raw exception: it can contain SQL, file paths or
            # document fragments that the caller is not authorised to see.
            self.audit.record(
                kind="command",
                action=f"cmd:{cmd}",
                outcome="block",
                principal=ctx.extras.get("principal"),
                detail=type(exc).__name__,
                trace_id=ctx.event.trace_id,
            )
            reply = "命令执行失败，请联系管理员。"

        if reply is None:
            return StageResult()

        self.audit.record(
            kind="command",
            action=f"cmd:{cmd}",
            outcome="allow",
            principal=ctx.extras.get("principal"),
            trace_id=ctx.event.trace_id,
        )
        ctx.model_reply = reply
        ctx.extras["command"] = cmd
        ctx.extras["skip_model"] = True
        return StageResult()

    # ---------------------------------------------------------------- commands
    async def _cmd_recall(self, ctx: PipelineContext, args: list[str]) -> str:
        query = " ".join(args).strip()
        if not query:
            return "用法：/recall <关键词>　例如：/recall 我的喜好"

        principal = ctx.extras.get("principal")
        # Scope is pinned to the caller's own session. It is deliberately NOT
        # derived from args: a user-controlled scope parameter would let group A
        # read group B's memories by passing `--scope other:group:1`.
        #
        # The session key comes from the *event* (what the transport delivered),
        # never from the principal's mutable fields, so a stage that rewrote the
        # principal could not widen this.
        session_scope = ctx.event.session_key

        result = await self.store.recall(query, scope=session_scope, limit=8)
        if not result.items:
            return f"没有找到与「{query}」相关的记忆。"

        # Belt and braces: filter the returned rows against the caller's scope even
        # though the query already did. A future change to `recall` (e.g. adding a
        # global fallback) must not silently become a cross-scope leak.
        #
        # ``read_any`` uses RECALL_ANY, the *read* permission — never
        # MANAGE_MEMORY_ANY. Reading broadly and writing broadly are separate grants.
        read_any = bool(principal and principal.can(Permission.RECALL_ANY))
        allowed = [
            it for it in result.items if it.scope == session_scope or read_any
        ]
        if not allowed:
            return f"没有找到与「{query}」相关的记忆。"

        lines = [
            f"{i + 1}. {it.content}（{it.source}，相关度 {it.score:.3f}）"
            for i, it in enumerate(allowed)
        ]
        header = f"找到 {len(allowed)} 条记忆"
        if not result.fused:
            header += "（仅单一通道命中，向量或关键词其一不可用）"
        return header + "：\n" + "\n".join(lines)

    async def _cmd_timeline(self, ctx: PipelineContext, args: list[str]) -> str:
        try:
            limit = int(args[0]) if args else 12
        except ValueError:
            limit = 12
        rows = await self.store.timeline(ctx.event.session_key, limit=max(1, min(limit, 50)))
        if not rows:
            return "当前会话还没有历史记录。"
        lines: list[str] = []
        for r in rows:
            who = "我" if r["role"] == "assistant" else (r["user_name"] or "用户")
            content = str(r["content"])[:60]
            if r.get("image_desc"):
                content += f" [图片:{str(r['image_desc'])[:30]}]"
            lines.append(f"{who}: {content}")
        return f"最近 {len(rows)} 条记录：\n" + "\n".join(lines)

    async def _cmd_forget(self, ctx: PipelineContext, args: list[str]) -> str:
        """Delete one memory — but only if it belongs to the caller's scope.

        Threat this closes: the previous implementation deleted by primary key
        alone, so `/forget 1`, `/forget 2`, ... walked the whole table. Any group
        member could destroy another group's memories, and (because ids are
        sequential) could also *probe* which ids exist from the differing replies.

        The ownership check happens before deletion, and the two failure modes —
        "does not exist" and "exists but not yours" — return the *same* message so
        the command cannot be used as an existence oracle.
        """
        if not args:
            return "用法：/forget <记忆ID>"
        try:
            memory_id = int(args[0])
        except ValueError:
            return "记忆 ID 必须是数字。"

        principal = ctx.extras.get("principal")
        item = await self.store.get_memory(memory_id)
        not_found = f"没有找到记忆 #{memory_id}"

        if item is None:
            self.audit.record(
                kind="memory",
                action="forget",
                outcome="deny",
                principal=principal,
                detail=f"id={memory_id} missing",
                trace_id=ctx.event.trace_id,
            )
            return not_found

        if not self._owns_scope(principal, item.scope):
            # Indistinguishable from "missing" on purpose.
            self.audit.record(
                kind="memory",
                action="forget",
                outcome="deny",
                principal=principal,
                detail=f"id={memory_id} scope_mismatch",
                trace_id=ctx.event.trace_id,
            )
            return not_found

        # The scope is repeated in the DELETE (not just checked above), so the row taken
        # is the row that was authorised even if the table changed in between.
        ok = await self.store.delete_memory(memory_id, scopes=[item.scope])
        if ok:
            # The row is gone, so any edge pointing at it is now dangling and the card
            # still counts it. Both are cheap to fix here and expensive to notice later.
            await self._forget_scene_traces(item.scope, memory_id)
        self.audit.record(
            kind="memory",
            action="forget",
            outcome="allow" if ok else "deny",
            principal=principal,
            detail=f"id={memory_id}",
            trace_id=ctx.event.trace_id,
        )
        return f"已删除记忆 #{memory_id}" if ok else not_found

    async def _forget_scene_traces(self, scope: str, memory_id: int) -> None:
        """Drop the deleted memory's edges and rebuild the scope's derived views.

        Failures are logged, never raised: the memory is already deleted, and a derived
        view that lags by one turn is a cosmetic problem, whereas a ``/forget`` that
        reports failure after succeeding would make the user try again and get "not
        found".
        """
        if self.scene is None:
            return
        try:
            await self.scene.unlink_all(memory_id)
            await self.scene.refresh(scope)
        except Exception as exc:
            logger.warning("scene refresh failed after forget: %s", exc)

    @staticmethod
    def _owns_scope(principal, scope: str, *, write: bool = True) -> bool:
        """May this principal **write to** a row with this scope?

        Note the asymmetry, which is the whole point of this helper existing:

        * ``MANAGE_MEMORY_ANY`` (owner) may write anywhere.
        * ``RECALL_ANY`` (admin) grants *read* reach only. Using it here would let
          a diagnostic read grant authorise a destructive write — that was a real
          bug: an admin in group A could delete group B's memories because the
          delete path reused the cross-scope *read* permission.
        * Everyone else is limited to their own session.
        """
        if principal is None:
            return False
        if not scope:
            # Global rows are operator-owned; never deletable by a scoped caller.
            return bool(principal.can(Permission.MANAGE_MEMORY_ANY))
        if write and principal.can(Permission.MANAGE_MEMORY_ANY):
            return True
        if scope == principal.session_key:
            return True
        # A memory written under the user's own *private* session is theirs. Parse the
        # scope instead of suffix-matching it: a group id that itself contains
        # ``:private:<uid>`` produces a group scope ending in exactly that string, and
        # the suffix test would let that group delete the user's private memories.
        # Scope keys are ``adapter:scene:target`` with a literal scene, so the middle
        # field is the authority here.
        parts = scope.split(":", 2)
        return (
            len(parts) == 3
            and parts[1] == "private"
            and parts[2] == principal.user_id
            and bool(principal.user_id)
        )

    async def _cmd_kb(self, ctx: PipelineContext, args: list[str]) -> str:
        """Query the operator's knowledge base.

        Guarded by ``READ_KNOWLEDGE`` (admin+). Knowledge documents typically
        contain internal notes, and even *listing* them leaks their existence, so
        the permission check happens in ``run()`` before this method is reached.
        """
        if self.kb is None:
            return "知识库未启用。"
        if not args:
            docs = await self.kb.list_documents()
            if not docs:
                return "知识库是空的，可通过 WebUI 上传文档。"
            return "知识库文档：\n" + "\n".join(
                f"- {d['title']}（{d['doc_id']}，{d['chunks']} 段）" for d in docs
            )
        hits = await self.kb.search(" ".join(args), limit=3)
        if not hits:
            return "知识库里没找到相关内容。"
        return "知识库检索结果：\n" + "\n".join(
            f"- 【{h.get('title') or '资料'}】{str(h['content'])[:150]}" for h in hits
        )

    async def _cmd_budget(self, ctx: PipelineContext, args: list[str]) -> str:
        """Delegate to the budget module when one is configured.

        Returning a clear "not enabled" instead of a generic failure matters:
        otherwise a deployment that never set a ledger sees "命令执行失败，请联系
        管理员" for a command that is listed in ``/help``, and the operator goes
        looking for a bug rather than a missing setting.
        """
        if self.budget is None:
            return "未启用额度管理。"
        return await self.budget.handle(ctx, args)

    async def _cmd_bili(self, ctx: PipelineContext, args: list[str]) -> str:
        """Delegate to the Bilibili module when the feature is enabled.

        The module is optional for the same reason the ledger is: a deployment with the
        feature off must not advertise it, and must not build a network client it will
        never use.
        """
        if self.bilibili is None:
            return "未启用 B 站功能。"
        return await self.bilibili.handle(ctx, args)

    async def _cmd_help(self, ctx: PipelineContext, args: list[str]) -> str:
        lines = [
            "可用命令：",
            "/recall <关键词> — 检索我的长期记忆",
            "/timeline [数量] — 查看当前会话历史",
            "/forget <ID> — 删除某条记忆",
            "/kb [关键词] — 查看或检索知识库",
        ]
        if self.budget is not None:
            lines.append("/budget [金额 用途] — 查看额度或发起消费申请")
        if self.bilibili is not None:
            lines.append("/bili <BV号|链接> — 查看视频信息或生成观后感")
        # 看屏幕只在双重门都成立时才 advertised：帮助文本永远不预告一条必然被拒的命令。
        from soapbot.config import settings

        if getattr(settings, "screen_enabled", False) and getattr(
            settings, "screen_dedicated_machine", ""
        ):
            lines.append("/look [帧数] — 看一眼专用工作机的屏幕（只看不碰）")
        # Moderation is listed only when the adapter can actually do it. Advertising
        # "/mute" on a transport without MUTE would produce a command that always
        # answers "不支持" — worse than not offering it.
        adapter = getattr(ctx, "adapter", None)
        if adapter is not None and adapter.supports(Capability.MUTE):
            lines.append("/mute <QQ> [分钟] — 禁言（默认 10 分钟）")
            lines.append("/unmute <QQ> — 解除禁言")
        if adapter is not None and adapter.supports(Capability.RECALL):
            lines.append("/recall-msg <消息ID> — 撤回消息（也可直接回复消息后发送）")
        if adapter is not None and adapter.supports(Capability.KICK):
            lines.append("/kick <QQ> — 移出本群")
        # 状态与暂停对任何能发命令的人都可见；暂停会插在 ADMIN 段里广告，因为成员按不动。
        lines.append("/status — 版本、运行时长与回复状态")
        # 只在调用者确实能执行时广告：帮助文本里预告一条必然 403 的命令，是另一种形式的噪音。
        principal = ctx.extras.get("principal")
        if principal is not None and principal.can(Permission.MANAGE_CONFIG):
            lines.append("/pause — 暂停回复（命令仍可用）")
            lines.append("/resume — 恢复回复")
        lines.append("/help — 显示本帮助")
        return "\n".join(lines)

    async def _cmd_ping(self, ctx: PipelineContext, args: list[str]) -> str:
        return f"pong（会话 {ctx.event.session_key}）"

    async def _cmd_status(self, ctx: PipelineContext, args: list[str]) -> str:
        """弱端可读的运维事实：版本、运行时长、暂停状态、被暂停跳过的条数。

        刻意不含 provider 名称、主机名、数据目录或任何配置值——群成员能知道「它还活着、
        是什么版本、现在是不是被暂停了」，不该知道它连的是谁、跑在哪。
        """
        import time as _time

        from soapbot import __version__
        from soapbot.core import pause

        uptime = int(_time.monotonic() - pause.STARTED_AT)
        hours, rest = divmod(uptime, 3600)
        minutes, seconds = divmod(rest, 60)
        span = f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{seconds:02d}s"
        return "\n".join([
            f"soapbot {__version__}",
            f"运行时长：{span}",
            f"回复状态：{pause.status_line()}",
        ])

    async def _cmd_pause(self, ctx: PipelineContext, args: list[str]) -> str | None:
        """暂停回复。命令仍可用——否则 /resume 只能从桌面端按，正是要避免的不对称。"""
        from soapbot.core import pause

        principal = ctx.extras.get("principal")
        actor = getattr(principal, "display_name", "") or getattr(principal, "user_id", "")
        changed, previous = pause.pause(actor=actor)
        self.audit.record(
            kind="command", action="cmd:pause", outcome="allow",
            principal=principal,
            detail="replies paused" if changed else f"already paused by {previous or '?'}",
        )
        if not changed:
            return f"已经在暂停中（由 {previous or '未记录'} 发起）。发 /resume 恢复。"
        return "已暂停回复（命令仍然可用；/resume 恢复；重启也会自动恢复）。"

    async def _cmd_resume(self, ctx: PipelineContext, args: list[str]) -> str | None:
        from soapbot.core import pause

        principal = ctx.extras.get("principal")
        actor = getattr(principal, "display_name", "") or getattr(principal, "user_id", "")
        changed, previous = pause.resume(actor=actor)
        self.audit.record(
            kind="command", action="cmd:resume", outcome="allow",
            principal=principal,
            detail="replies resumed" if changed else "was not paused",
        )
        if not changed:
            return "当前没有暂停。"
        return f"已恢复回复（暂停由 {previous or '未记录'} 发起）。"

    async def _cmd_look(self, ctx: PipelineContext, args: list[str]) -> str | None:
        """看一眼专用工作机的屏幕（第一阶段只看不碰）。

        返回 ``None`` 让管线继续走到模型——抓到的帧追加进 ``clean_segments``（模型
        图像的既有缝），用户在 ``/look`` 后面写的问题原样进模型，模型带着图回答。
        这与其它命令「回复即短路模型」不同：这个命令的产出物是*上下文*，不是文本。
        门禁（flag + 专用机器声明）失败时返回带原因 token 的拒绝文本，不抓帧。
        """
        from soapbot.config import settings
        from soapbot.screen.capture import (
            ScreenPolicy,
            ScreenRefusedError,
            ScreenUnavailableError,
            capture_tile,
        )

        policy = ScreenPolicy.from_settings(settings)
        frames = policy.frames_max
        if args and args[0].isdigit():
            frames = max(1, min(int(args[0]), policy.frames_max))
        try:
            result = await capture_tile(policy, frames=frames)
        except ScreenRefusedError as exc:
            from soapbot.screen.opslog import SCREEN_OPS

            SCREEN_OPS.record(
                action="screen.look", outcome="deny", reason=exc.reason,
                session=ctx.event.session_key,
            )
            return f"看不了屏幕（{exc.reason}）。"
        except ScreenUnavailableError as exc:
            return f"看不了屏幕：{exc}"

        from soapbot.screen.opslog import SCREEN_OPS

        SCREEN_OPS.record(
            action="screen.look", outcome="allow",
            session=ctx.event.session_key,
            frames=result.frames_captured, bytes_written=result.size_bytes,
        )
        _, _, b64 = result.payload.data_url.partition("base64,")
        segments = list(ctx.extras.get("clean_segments") or ctx.event.segments)
        from soapbot.core.message import MessageSegment

        segments.append(MessageSegment.image(b64=b64))
        ctx.extras["clean_segments"] = segments
        self.audit.record(
            kind="command",
            action="cmd:look",
            outcome="allow",
            principal=ctx.extras.get("principal"),
            # 元数据 only：帧数与字节数，绝不记画面内容（设计 §1.1 边界 2）。
            detail=f"frames={result.frames_captured} used={result.frames_used} bytes={result.size_bytes}",
            trace_id=ctx.event.trace_id,
        )
        return None

    async def _cmd_panic(self, ctx: PipelineContext, args: list[str]) -> str:
        """急停：立刻切断看屏幕（以及将来的控制面）的所有操作。

        只许拉闸不许合闸：复活只能走面板（owner + Token 凭据）或直接删
        ``data/control_kill.switch`` 文件——这里没有任何恢复命令，chat 侧被劫持时
        急停依然有效。原因取参数里的自由文本（可选），只进急停文件与审计。
        """
        from soapbot.config import settings
        from soapbot.screen.kill import engage, is_killed
        from soapbot.screen.opslog import SCREEN_OPS

        if is_killed(settings) is not None:
            return "急停已经拉下了。恢复请到面板（需要 owner 令牌）。"
        reason = " ".join(args).strip()[:200] or "operator"
        by = str(ctx.extras.get("principal") or "operator")
        engage(settings, reason=reason, by=by)
        SCREEN_OPS.record(
            action="screen.kill", outcome="allow", reason=reason, by=by,
            session=ctx.event.session_key,
        )
        self.audit.record(
            kind="command",
            action="cmd:panic",
            outcome="allow",
            principal=ctx.extras.get("principal"),
            detail=f"reason={reason}",
            trace_id=ctx.event.trace_id,
        )
        return "急停已拉下：看屏幕（及将来的键鼠控制面）全部停止。恢复请到面板。"

    async def _cmd_act(self, ctx: PipelineContext, args: list[str]) -> str:
        """键鼠控制面第二阶段：/act-grant 签发限时持有，/act 动作在持有窗内执行。

        授权持有只存内存（进程重启即失效 fail closed）；急停文件现读高于一切。
        每个动作进 SCREEN_OPS（动作类型/坐标/长度，永不记键入正文）。
        """
        from soapbot.config import settings
        from soapbot.screen.control import (
            _CONTROL_HOLDER,
            ControlGate,
            ControlRefusedError,
            act,
        )
        from soapbot.screen.opslog import SCREEN_OPS

        if args and args[0] == "grant":
            # /act grant [分钟]：签发限时持有。入口权限是 MANAGE_CONFIG（ADMIN+），
            # 但签发本身要求 CONTROL_GRANT（OWNER）——键鼠注入的后果是物理的，
            # 弱端（QQ/网页/App）的 admin 账号被攻破或被诱导时，不能自助获得
            # 「给强执行端上油」的能力（跨端权限升级的阻断线，审计 2026-11-19）。
            # 收回（revoke）保持 ADMIN：拉闸永远比给油便宜。
            principal = ctx.extras.get("principal")
            if not (principal and principal.can(Permission.CONTROL_GRANT)):
                SCREEN_OPS.record(action="control.grant", outcome="deny", reason="control_grant_owner_only",
                                  session=ctx.event.session_key)
                return "签发授权窗需要 owner（物理后果的最终决定权在 owner，不在弱端）。"
            minutes = settings.control_hold_minutes
            if len(args) > 1 and args[1].isdigit():
                minutes = max(1, min(int(args[1]), settings.control_hold_max_minutes))
            by = str(ctx.extras.get("principal") or "operator")
            _CONTROL_HOLDER.engage(
                minutes=minutes, by=by, max_minutes=settings.control_hold_max_minutes
            )
            SCREEN_OPS.record(action="control.grant", outcome="allow", by=by,
                              session=ctx.event.session_key)
            return f"授权持有已签发（{minutes} 分钟）。期间 /act 动作会真实执行，/panic 随时可断。"
        if args and args[0] == "revoke":
            _CONTROL_HOLDER.disengage()
            SCREEN_OPS.record(action="control.revoke", outcome="allow",
                              session=ctx.event.session_key)
            return "授权持有已撤销。"
        if not args:
            return "用法：/act grant [分钟] | /act revoke | /act click <x> <y> | /act type <文本> | /act key <键名>"

        # 动作路径：grant 检查 → 门禁链 → SendInput。
        gate = ControlGate.from_settings(settings)
        # 聊天别名 → act() 动作名：/act type 是文档承诺的命令，act() 只认 type_text。
        action_name = {"type": "type_text"}.get(args[0], args[0])
        try:
            result = act(gate, _CONTROL_HOLDER, action_name,
                         x=int(args[1]) if len(args) > 1 and args[1].lstrip("-").isdigit() else 0,
                         y=int(args[2]) if len(args) > 2 and args[2].lstrip("-").isdigit() else 0,
                         text=" ".join(args[1:]) if args[0] == "type" else "",
                         key=args[1] if args[0] == "key" and len(args) > 1 else "",
                         delta=int(args[1]) if args[0] == "scroll" and len(args) > 1 and args[1].lstrip("-").isdigit() else 0)
        except ControlRefusedError as exc:
            SCREEN_OPS.record(action="control.act", outcome="deny", reason=exc.reason,
                              session=ctx.event.session_key)
            return f"动作被拒绝（{exc.reason}）。"
        except ValueError as exc:
            return f"参数不合法：{exc}"

        by = str(ctx.extras.get("principal") or "operator")
        # OpsLog.record 只收 action/outcome/session/plugin/frames/bytes/reason/by——
        # 坐标与键入长度并入 reason 元数据串（键入正文永不落任何记录）。
        SCREEN_OPS.record(
            action=f"control.{result['action']}", outcome="allow", by=by,
            session=ctx.event.session_key,
            reason=(f"x={result.get('x', 0)} y={result.get('y', 0)} "
                    f"chars={result.get('chars', 0)}"),
        )
        return ""  # 不短路模型：动作的可见效果是屏幕本身，模型可 /look 确认
    async def _cmd_mute(self, ctx: PipelineContext, args: list[str]) -> str:
        target, error = self._moderation_target(ctx, args)
        if error:
            return error

        minutes = self.DEFAULT_MUTE_MINUTES
        if len(args) >= 2:
            try:
                minutes = int(args[1])
            except ValueError:
                return "时长必须是整数分钟，例如：/mute 123456 30"
        if minutes < 0:
            return "时长不能为负数；解除禁言请用 /unmute"
        seconds = min(minutes * 60, self.MAX_MUTE_SECONDS)

        adapter = ctx.adapter
        receipt = await adapter.set_group_ban(ctx.event.group_id, target, seconds)
        self.audit.record(
            kind="moderation",
            action="mute",
            outcome="allow" if receipt.ok else "block",
            principal=ctx.extras.get("principal"),
            detail=f"group={ctx.event.group_id} target={target} seconds={seconds} "
            f"ok={receipt.ok}",
            trace_id=ctx.event.trace_id,
        )
        if not receipt.ok:
            return f"禁言失败：{receipt.error or '未知原因'}（机器人需要有群管理员权限）"
        return f"已禁言 {target}，时长 {minutes} 分钟。"

    async def _cmd_unmute(self, ctx: PipelineContext, args: list[str]) -> str:
        target, error = self._moderation_target(ctx, args)
        if error:
            return error
        receipt = await ctx.adapter.set_group_ban(ctx.event.group_id, target, 0)
        self.audit.record(
            kind="moderation",
            action="unmute",
            outcome="allow" if receipt.ok else "block",
            principal=ctx.extras.get("principal"),
            detail=f"group={ctx.event.group_id} target={target} ok={receipt.ok}",
            trace_id=ctx.event.trace_id,
        )
        if not receipt.ok:
            return f"解除禁言失败：{receipt.error or '未知原因'}"
        return f"已解除 {target} 的禁言。"

    async def _cmd_kick(self, ctx: PipelineContext, args: list[str]) -> str:
        target, error = self._moderation_target(ctx, args)
        if error:
            return error
        receipt = await ctx.adapter.set_group_kick(
            ctx.event.group_id, target, reject_add_request=False
        )
        self.audit.record(
            kind="moderation",
            action="kick",
            outcome="allow" if receipt.ok else "block",
            principal=ctx.extras.get("principal"),
            detail=f"group={ctx.event.group_id} target={target} ok={receipt.ok}",
            trace_id=ctx.event.trace_id,
        )
        if not receipt.ok:
            return f"移出失败：{receipt.error or '未知原因'}（机器人需要有群管理员权限）"
        return f"已将 {target} 移出本群。"

    async def _cmd_recall_msg(self, ctx: PipelineContext, args: list[str]) -> str:
        """Withdraw one message, but only if this session archived it.

        The protocol's delete call takes a bare message id and no group. So the
        command cannot ask the platform "is this message in my group" — it has to
        already know. ``find_message`` scoped to ``session_key`` is that knowledge:
        an id from another group, or one the bot never saw, returns "找不到".
        Without this check, ``/recall <id>`` is a delete primitive over the whole
        account, and message ids are sequential enough to enumerate.
        """
        raw_id = args[0] if args else self._replied_message_id(ctx)
        if not raw_id:
            return "用法：/recall-msg <消息ID>，或先引用要撤回的消息再发送 /recall-msg"

        message_id = str(raw_id).strip()
        found = await self.store.find_message(ctx.event.session_key, message_id)
        if found is None:
            # Same message for "not here" and "never seen": distinguishing them
            # would turn the command into an existence oracle.
            return "在本会话中找不到这条消息，无法撤回。"

        receipt = await ctx.adapter.recall(message_id)
        self.audit.record(
            kind="moderation",
            action="recall",
            outcome="allow" if receipt.ok else "block",
            principal=ctx.extras.get("principal"),
            detail=f"group={ctx.event.group_id} message={message_id} ok={receipt.ok}",
            trace_id=ctx.event.trace_id,
        )
        if not receipt.ok:
            return f"撤回失败：{receipt.error or '未知原因'}"
        return "已撤回该消息。"

    def _replied_message_id(self, ctx: PipelineContext) -> str:
        for seg in ctx.event.segments:
            if seg.type is SegmentType.REPLY:
                return str(seg.data.get("id", "") or "")
        return ""

    def _moderation_target(
        self, ctx: PipelineContext, args: list[str]
    ) -> tuple[str, str]:
        """Validate the target of a moderation command.

        Returns ``(target_id, "")`` on success or ``("", refusal)``. All of the
        checks are here rather than in each command because they must hold
        identically for mute, unmute and kick; a per-command copy is how one of
        them quietly loses a check during a later edit.

        The authority comparison is the important one. Bot rank and QQ group rank
        are independent: without it, a bot admin can mute the bot's *owner* — the
        person who configured the bot — and the owner has no way to undo it from
        chat because the undo is also a moderation command the admin can run.
        """
        if ctx.event.scene is not MessageScene.GROUP:
            return "", "该命令只能在群聊中使用。"
        if not args:
            return "", "请提供要操作的 QQ 号，例如：/mute 123456 10"

        raw = normalize_id(args[0])
        if not raw or not raw.isdigit():
            return "", "QQ 号格式不正确。"

        bot_id = normalize_id(ctx.event.self_id)
        if bot_id and raw == bot_id:
            return "", "不能对机器人自己执行该操作。"

        caller = ctx.extras.get("principal")
        caller_id = normalize_id(caller.user_id) if caller is not None else ""
        if raw == caller_id:
            return "", "不能对你自己执行该操作。"

        caller_role = caller.role if caller is not None else Role.ANONYMOUS
        target_role, _source = self.authority.role_for(raw)
        if target_role.rank >= caller_role.rank:
            # Equal rank is refused too: two admins moderating each other is a
            # fight the bot should not take sides in, and "strictly lower" is the
            # only rule that cannot be gamed by granting a second admin.
            return "", "对方权限不低于你，无法通过机器人对其执行该操作。"

        adapter = getattr(ctx, "adapter", None)
        if adapter is None:
            return "", "当前没有可用的连接，无法执行。"
        return raw, ""


async def make_history_provider(store: MemoryStore, *, limit: int = 40):
    """Adapter used by AIEngine to fetch prior turns."""

    async def _provider(session_key: str) -> list[dict]:
        return await store.history(session_key, limit=limit)

    return _provider
