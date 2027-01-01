"""Assemble a complete bot runtime.

One place that knows how the pieces fit together, so both the FastAPI app and
the tests build the bot the same way. Adding a stage here is the only edit needed
to change pipeline behaviour globally.

Pipeline order (final, Wave 3):
    dedup -> whitelist -> wake -> strip_wake -> sanitize -> command
    -> persist -> persona -> recall -> knowledge -> model -> safety
    -> reply -> persist_reply -> memory_write
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from soapbot.accounts.mapper import SessionMapper
from soapbot.ai.compressor import CompressionConfig, ContextCompressor
from soapbot.ai.engine import AIEngine
from soapbot.ai.persona import PersonaStore
from soapbot.ai.stages import ModelStage, PersonaStage, SafetyStage
from soapbot.ai.token_budget import DailyTokenBudget, SessionTokenBudget
from soapbot.ai.vision import DescriptionCache
from soapbot.config import settings
from soapbot.core.bus import EventBus
from soapbot.core.observer import install_passive_observer
from soapbot.core.pipeline import Pipeline
from soapbot.core.runtime import BotRuntime
from soapbot.core.stages import (
    AccessPolicy,
    DedupStage,
    ReplyStage,
    SanitizeStage,
    ScreenFrameStage,
    SkipReplyStage,
    StripWakeWordStage,
    WakePolicy,
    WakeStage,
    WhitelistStage,
)
from soapbot.core.trace import TraceStore
from soapbot.memory.db import Database
from soapbot.memory.extractor import MemoryExtractor
from soapbot.memory.idle_fold import IdleFoldRunner
from soapbot.memory.layers import MemoryLayers
from soapbot.memory.scene import SceneMemory
from soapbot.memory.skills import SkillForge
from soapbot.memory.stages import (
    CommandStage,
    KnowledgeStage,
    MemoryWriteStage,
    PersistReplyStage,
    PersistStage,
    RecallStage,
)
from soapbot.memory.store import KnowledgeBase, MemoryStore
from soapbot.providers.router import ProviderRouter
from soapbot.security.audit import AuditLog, get_audit_log
from soapbot.security.principal import (
    AuthorityConfig,
    PrincipalResolver,
    normalize_id,
)
from soapbot.security.stages import (
    AuthorizationStage,
    GuardStage,
    InjectionScreenStage,
    ModelQuotaStage,
)

logger = logging.getLogger(__name__)


def build_persona_store(directory: Path | None = None) -> PersonaStore:
    """Load the cards, creating the directory if it is missing.

    Creating it rather than warning about it is what makes the panel's editor work on a
    fresh install. ``load_directory`` is also what records the directory on the store,
    and a store without one cannot save — so the old ``if target.exists()`` branch did
    not merely skip the load, it produced a store that refused every write with
    "persona store has no directory to write to". A first-run box has no cards and no
    directory, which is exactly when an operator wants to write the first one.
    """
    from soapbot.ai.persona_growth import PersonaGrowth
    from soapbot.ai.persona_history import PersonaHistory

    store = PersonaStore()
    target = directory or (settings.config_dir / "personas")
    # Attach before load: a card damaged by a growth write is repaired from its last
    # version during the load, and a store without history could only log the failure.
    history = PersonaHistory(settings.data_dir / "persona_history.db")
    store.attach_history(history)
    store.load_directory(target)
    store.growth = PersonaGrowth(
        history,
        max_chars=settings.persona_growth_max_chars,
        per_hour=settings.persona_growth_per_hour,
        enabled=settings.persona_growth_enabled,
    )
    # The card on disk is version 1; without a row for it the first growth write
    # would be the earliest restorable state, not the operator's own text.
    store.growth.seed_baseline(store)
    if not store.all():
        logger.info("no persona cards yet in %s; the panel can create the first one", target)
    _apply_group_personas(store)
    return store


def _apply_group_personas(store: PersonaStore) -> None:
    """Wire ``SOAPBOT_GROUP_PERSONAS`` into the store.

    ``群号:人格ID`` pairs. A pair naming a persona that does not exist is dropped with a
    warning instead of being kept: a typo would otherwise look like "the binding does
    not work", and the fallback order (user → group → default) would hide which pair
    was wrong.
    """
    raw = (settings.group_personas or "").strip()
    if not raw:
        return
    known = {persona.id for persona in store.all()}
    for pair in raw.replace("；", ";").replace(",", ";").split(";"):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        group_id, _, persona_id = pair.partition(":")
        group_id = normalize_id(group_id)
        persona_id = persona_id.strip()
        if not group_id or not persona_id:
            continue
        if persona_id not in known:
            logger.warning(
                "SOAPBOT_GROUP_PERSONAS names unknown persona %r for group %s; ignored",
                persona_id,
                group_id,
            )
            continue
        store.bind_group(group_id, persona_id)


class EmbeddingBridge:
    """Adapts a ProviderRouter to the ``embed(list[str])`` shape memory needs."""

    def __init__(self, router: ProviderRouter) -> None:
        self.router = router

    async def embed(self, texts: list[str]) -> list[list[float]]:
        from soapbot.providers.base import CapabilitySlot

        if not self.router.has_capability(CapabilitySlot.EMBED):
            raise RuntimeError("no embedding provider configured")
        vectors = await self.router.embed(texts)
        if vectors and isinstance(vectors[0], float):
            return [vectors]  # type: ignore[list-item]
        return vectors  # type: ignore[return-value]


def build_pipeline(
    *,
    personas: PersonaStore,
    engine: AIEngine | None = None,
    access: AccessPolicy | None = None,
    wake: WakePolicy | None = None,
    memory: MemoryStore | None = None,
    kb: KnowledgeBase | None = None,
    extractor: MemoryExtractor | None = None,
    resolver: PrincipalResolver | None = None,
    audit: AuditLog | None = None,
    plugin_manager=None,
    budget=None,
    bilibili=None,
    tools=None,
    tool_approvals=None,
    router=None,
    scene=None,
    layers=None,
    daily_budget=None,
) -> Pipeline:
    """Build the pipeline. Stage order is load-bearing.

    The security ordering is the part that matters most:

        guard -> dedup -> whitelist -> wake -> strip -> sanitize
              -> injection_screen -> authorization -> command -> persist ...

    ``guard`` runs before the whitelist because it establishes *who* is speaking;
    the whitelist can only judge *where* they are speaking once identity is known.
    ``command`` and ``persist`` run after both, so an unauthorised user never
    reaches a handler that reads the database.

    ``dedup`` sits *after* ``guard`` on purpose. Before, a refused or unknown peer still
    consumed a dedup slot, so the same id arriving later from a legitimate path was
    discarded as a duplicate even though the first copy was never processed.
    """
    policy = access or AccessPolicy()
    # Wake words are read per message from the live persona store: adding or removing
    # one through the panel must take effect without a restart (the stage instance
    # outlives the save, so a list snapshot froze the policy at build time).
    default_wake = wake or WakePolicy(
        wake_words=_collect_wake_words(personas),
        wake_words_provider=lambda: _collect_wake_words(personas),
    )
    audit_log = audit or get_audit_log()
    principal_resolver = resolver or PrincipalResolver()
    pipeline = Pipeline()

    # --- identity first: nothing downstream may run for an unknown peer ---
    # Dedup is after guard so a rejected event cannot occupy the slot that a later,
    # legitimate copy of the same id would need.
    pipeline.add(GuardStage(principal_resolver, audit=audit_log))
    pipeline.add(DedupStage())

    # --- reachability gates ---
    pipeline.add(WhitelistStage(policy))
    # ``wake`` records the decision instead of halting: ``persist`` sits below it and
    # an un-mentioned message in a collected group still has to be archived. The turn
    # is stopped by ``SkipReplyStage`` immediately after that archive step.
    pipeline.add(WakeStage(default_wake))
    pipeline.add(
        StripWakeWordStage(
            wake_words=default_wake.wake_words,
            provider=default_wake.wake_words_provider,
        )
    )
    pipeline.add(SanitizeStage())

    # --- content screening, before anything is stored or sent to a model ---
    pipeline.add(InjectionScreenStage(audit_log))

    # --- archive the inbound turn ---
    # After sanitising (so control characters are already gone) and after injection
    # screening (so poisoned content never becomes "memory"), but before the reply
    # decision. ``PersistStage`` itself consults the collect list.
    if memory is not None:
        pipeline.add(PersistStage(memory, layers=layers))
    # Always present, including when there is no store: an un-mentioned message must be
    # stopped here whether or not it was archived. Leaving this inside the ``memory is
    # not None`` branch let every group message continue to the model on a runtime
    # without memory — the exact opposite of the wake rule.
    pipeline.add(SkipReplyStage())

    pipeline.add(AuthorizationStage(audit_log))

    # --- commands run before anything expensive ---
    if memory is not None:
        pipeline.add(
            CommandStage(
                memory,
                kb,
                audit=audit_log,
                budget=budget,
                bilibili=bilibili,
                # The moderation commands compare the target's rank against the
                # caller's. That comparison has to use the same authority lists the
                # principal was resolved from, or "who outranks whom" would have
                # two different answers inside one request.
                authority=principal_resolver.authority,
                # ``/forget`` deletes evidence, so it has to rebuild the derived views
                # the same way a write does. Sharing one SceneMemory instance keeps the
                # two paths from drifting apart.
                scene=scene,
            )
        )

    # --- plugin commands, strictly after core commands ---
    # Ordering matters: core commands are authoritative and must never be
    # shadowed by a plugin, so plugin dispatch runs second. Plugin command names
    # are also rejected at registration if they collide with a core command.
    if plugin_manager is not None:
        from soapbot.plugins.dispatch import (
            PluginCommandStage,
            PluginMessageHookStage,
        )

        pipeline.add(PluginCommandStage(plugin_manager.loader, audit=audit_log))
        pipeline.add(PluginMessageHookStage(plugin_manager.loader, audit=audit_log))

    # --- cost gate: after the free commands, before anything that calls the model ---
    # Placed here rather than beside Guard because the quota is a cost control, not an
    # authorization decision: `/help` must not consume it, and the refusal must happen
    # before the provider call, which is the only place it saves money.
    pipeline.add(ModelQuotaStage(audit=audit_log))

    # --- context assembly ---
    pipeline.add(PersonaStage(personas))
    if memory is not None:
        # The scene layer rides with recall: it needs the same store, and a caller that
        # has memories but no scene view is the case this exists to fix.
        #
        # One instance, passed in from ``build_runtime`` and shared with the management
        # API. Constructing it here instead meant the panel read a *different*
        # ``SceneMemory`` than the pipeline wrote through — same database, so it mostly
        # worked, but "mostly" is the wrong property for the object that decides what the
        # model is told about a group.
        pipeline.add(RecallStage(memory, scene=scene, layers=layers))
    if kb is not None:
        pipeline.add(KnowledgeStage(kb))

    # --- voice: both directions are opt-in and both degrade to text -------------
    voice_router = router or getattr(engine, "router", None)
    transcriber = None
    if settings.voice_enabled and voice_router is not None:
        from soapbot.voice.stt import ProviderTranscriber

        transcriber = ProviderTranscriber(
            voice_router,
            max_bytes=settings.voice_max_bytes,
            language=settings.voice_language,
            allow_hosts=[
                h.strip()
                for h in (settings.voice_allow_hosts or "").split(",")
                if h.strip()
            ],
        )

    tts = None
    if settings.voice_tts_enabled:
        from soapbot.voice.tts import EdgeTts

        # Constructed eagerly, and deliberately not probed here: whether edge-tts is
        # importable is discovered on the first synthesis, where the fallback to text
        # already lives. Importing it at start-up would turn a missing optional
        # dependency into a failed boot.
        tts = EdgeTts(settings.voice_tts_voice)

    # --- generation ---
    if daily_budget is None and settings.model_daily_token_budget > 0:
        daily_budget = DailyTokenBudget(
            settings.model_daily_token_budget,
            path=settings.data_dir / "llm-usage.json",
        )
    if engine is not None:
        # 看屏幕（screen 能力面第一阶段）的注入点：抓帧发生在更早的命令/插件阶段，
        # tile 落在宿主 SCREEN_INBOX 里，这里在模型运行前一步消费它——插件命令的
        # 回复会短路模型，所以注入必须是独立阶段、必须紧贴 ModelStage。
        pipeline.add(ScreenFrameStage())
        pipeline.add(
            ModelStage(
                engine,
                tools=tools,
                approvals=tool_approvals,
                streaming=settings.stream_reply,
                chunk_chars=settings.stream_chunk_chars,
                first_packet_deadline=settings.stream_first_packet_deadline,
                send_interval=settings.stream_send_interval,
                transcriber=transcriber,
                token_budget=(
                    SessionTokenBudget(settings.model_session_token_budget)
                    if settings.model_session_token_budget > 0
                    else None
                ),
                daily_budget=daily_budget,
            )
        )
        pipeline.add(SafetyStage())

    # --- delivery and post-processing ---
    # Autonomous voice selection (persona `voice_self_select`): the picker needs a
    # chat transport; the adapter converts plain message dicts into a ChatRequest on
    # the same router the pipeline uses, at a small token budget. When TTS or the
    # router is absent the picker stays None and the operator's voice is used.
    picker = None
    if tts is not None and router is not None:
        from soapbot.providers.base import ChatMessage, ChatRequest
        from soapbot.voice.picker import VoicePicker

        async def _voice_chat(messages: list[dict[str, str]]) -> str:
            request = ChatRequest(
                messages=[
                    ChatMessage(role=str(m["role"]), content=str(m["content"]))
                    for m in messages
                ],
                temperature=0.2,
                max_tokens=200,
            )
            response = await router.chat(request)
            return response.content

        picker = VoicePicker(chat=_voice_chat)

    pipeline.add(
        ReplyStage(
            tts=tts,
            loader=plugin_manager.loader if plugin_manager is not None else None,
            picker=picker,
        )
    )
    if memory is not None:
        pipeline.add(PersistReplyStage(memory))
        if extractor is not None:
            # The shared instance, not a fresh one. This is the stage that *produces* the
            # card and portrait after every turn, so constructing its own ``SceneMemory``
            # here meant the write path and the read path were different objects — the
            # exact drift the shared instance exists to prevent. Harmless while
            # ``SceneMemory`` holds only ``db``; a cache-coherency bug the moment it holds
            # anything else, which is the natural next optimisation.
            pipeline.add(
                MemoryWriteStage(memory, extractor, audit=audit_log, scene=scene)
            )
    return pipeline


def _collect_wake_words(personas: PersonaStore) -> list[str]:
    words = {"soapbot"}
    for p in personas.all():
        words.update(w for w in p.wake_words if w)
    return sorted(words)


def build_authority(settings_obj=None) -> AuthorityConfig:
    """Build authority lists from configuration only.

    Kept as a function (not inlined) so tests can construct authority directly and
    so it is obvious that **no chat input can reach this code path**. An authority
    list that can be appended to from a message is a privilege-escalation bug by
    construction.
    """
    cfg = settings_obj or settings
    owners = {normalize_id(x) for x in (cfg.owner_ids or []) if x}
    admins = {normalize_id(x) for x in (cfg.admin_ids or []) if x}
    members = {normalize_id(x) for x in (cfg.member_ids or []) if x}
    if not owners and cfg.first_run_owner:
        owners = {normalize_id(cfg.first_run_owner)}
    return AuthorityConfig(
        owners=owners,
        admins=admins,
        members=members,
        trust_protocol_roles=bool(getattr(cfg, "trust_protocol_roles", False)),
    )


def build_access_policy(settings_obj=None) -> AccessPolicy:
    """Build the admission policy from configuration.

    Kept separate from :func:`build_runtime` and from the ``AccessPolicy`` default
    on purpose. The dataclass default is "closed" for private chat and "open" for
    groups; this function is where the operator's lists get applied. Without it,
    ``SOAPBOT_PRIVATE_ALLOWLIST`` and friends were inert: the settings existed,
    documentation referenced them, and ``AccessPolicy()`` was constructed with no
    arguments, so private messages were refused under *every* configuration.

    ``allow_unknown_private`` maps onto ``allow_all_private`` rather than being
    folded into the allow-list. The two express different intents — "this person
    may DM me" versus "anyone may DM me" — and collapsing them would mean an
    operator who later emptied the allow-list silently reopened private chat.
    """
    cfg = settings_obj or settings
    # ``group_allowlist`` predates the split and meant "reply here". Honouring it as a
    # fallback keeps an untouched ``.env`` behaving exactly as before; when the new key
    # is set it wins, and the old one is ignored rather than silently intersected.
    # ``getattr`` rather than attribute access: tests and embedders pass small stand-ins
    # that predate this split, and a missing field must mean "not configured" rather
    # than an AttributeError at startup.
    reply = list(getattr(cfg, "reply_groups", None) or [])
    if not reply and getattr(cfg, "group_allowlist", None):
        logger.warning(
            "SOAPBOT_GROUP_ALLOWLIST is deprecated, use SOAPBOT_REPLY_GROUPS; "
            "treating the old list as the reply set for now"
        )
        reply = list(cfg.group_allowlist)
    collect = list(getattr(cfg, "memory_collect_groups", None) or [])
    return AccessPolicy(
        group_allowlist={normalize_id(g) for g in reply if g},
        memory_collect_groups={normalize_id(g) for g in collect if g},
        group_blacklist={normalize_id(g) for g in (cfg.group_blacklist or []) if g},
        user_blacklist={normalize_id(u) for u in (cfg.user_blacklist or []) if u},
        private_allowlist={normalize_id(u) for u in (cfg.private_allowlist or []) if u},
        allow_all_private=bool(cfg.allow_unknown_private),
    )


def build_runtime(
    *,
    router: ProviderRouter | None = None,
    personas: PersonaStore | None = None,
    access: AccessPolicy | None = None,
    wake: WakePolicy | None = None,
    compressor: ContextCompressor | None = None,
    memory: MemoryStore | None = None,
    kb: KnowledgeBase | None = None,
    extractor: MemoryExtractor | None = None,
    enable_memory_extraction: bool = True,
    authority: AuthorityConfig | None = None,
    audit: AuditLog | None = None,
    allow_unknown_private: bool = False,
    plugins_dir: Path | None = None,
    allow_untrusted_plugins: bool = False,
    budget=None,
    enable_budget: bool = False,
    enable_bilibili: bool = False,
    bilibili_tier: str = "",
) -> BotRuntime:
    persona_store = personas or build_persona_store()
    provider_router = router or ProviderRouter()
    audit_log = audit or get_audit_log()
    resolver = PrincipalResolver(authority or build_authority())
    from soapbot.security.tool_approval import ToolApprovalGate

    tool_approvals = ToolApprovalGate(audit=audit_log)

    # ``allow_unknown_private`` is folded into the policy *here* rather than kept as
    # a separate parameter threaded down to the stage. One object owns the whole
    # admission decision, so there is no way for "the flag says open" and "the
    # policy says closed" to both be true.
    if access is None:
        access = build_access_policy()
    elif allow_unknown_private and not access.allow_all_private:
        access = replace(access, allow_all_private=True)

    # One ledger shared by ModelStage (main completion) and the engine's direct
    # vision / LIGHT calls, so both count against the same daily ceiling.
    daily_budget = (
        DailyTokenBudget(
            settings.model_daily_token_budget,
            path=settings.data_dir / "llm-usage.json",
        )
        if settings.model_daily_token_budget > 0
        else None
    )
    engine: AIEngine | None = None
    if provider_router.list_providers():
        history_provider = None
        if memory is not None:

            async def history_provider(session_key: str):  # type: ignore[misc]
                # 40 turns was the point where every group that talks at all paid for a
                # summariser call on *every* reply: the transcript crossed the token
                # budget, so the compressor folded history before the model was even
                # asked. A shorter window plus the rolling summary keeps the referents
                # that matter and removes the second network round trip from the hot
                # path. Passive mode made this worse, not better: every un-addressed
                # group message is now in the transcript too.
                return await memory.history(session_key, limit=settings.history_turns)

        engine = AIEngine(
            router=provider_router,
            personas=persona_store,
            compressor=compressor
            or ContextCompressor(
                CompressionConfig(
                    max_prompt_tokens=settings.max_prompt_tokens,
                    reserve_for_reply=settings.compression_reserve_for_reply,
                    enable_extraction=settings.compression_extraction,
                    enable_image_shrink=settings.compression_image_shrink,
                    # Folding is a *second* model call. It is worth paying once in a
                    # long conversation, not on every message of an ordinary one, so
                    # the recent window is kept wide enough that most replies never
                    # reach it.
                    keep_recent_turns=max(4, settings.history_turns // 2),
                )
            ),
            descriptions=DescriptionCache(),
            history_provider=history_provider,
            # Same store as RecallStage: the summary it writes here is the one
            # MemoryStage injects as 【会话摘要】 on the next turn. Without these two,
            # L1 has a reader and an injector but no writer, so it is always empty.
            # latest_summary_meta also returns the incremental watermark, so a fold
            # only pays for the turns that aged out since the last one.
            summary_loader=memory.latest_summary_meta if memory is not None else None,
            summary_saver=memory.save_summary if memory is not None else None,
            daily_budget=daily_budget,
        )
    else:
        logger.warning("no providers configured; model stage disabled")

    if extractor is None and enable_memory_extraction:
        # Heuristic-only by default. Model-based extraction is opt-in because it
        # costs a call per qualifying message; group chats are chatty.
        extractor = MemoryExtractor(enable_model=False, summarizer=None)

    # Dream 提炼（闲置边界「先写记忆、再压缩」）：独立于上面的运行时 extractor——
    # 运行时 heuristic 提炼走管线 MemoryWriteStage；Dream 是调度器在闲置边界对
    # 将被折叠的轮次跑模型提炼（LIGHT 槽），默认关、带当日预算。双门：总开关 +
    # enable_memory_extraction（关掉记忆写入的部署不该有 Dream 写 L2）。
    dream_extractor = None
    if (
        memory is not None
        and engine is not None
        and enable_memory_extraction
        and settings.dream_enabled
    ):
        dream_extractor = MemoryExtractor(
            enable_model=True, summarizer=engine._summarize
        )

    plugin_manager = None
    if plugins_dir is not None:
        # Pass the stores through so ``ctx.memory`` / ``ctx.kb`` work out of the box.
        # Wiring them here (rather than asking the operator to) is what makes the
        # capabilities usable: a plugin that declares ``memory_read`` and is approved
        # for it must actually be able to recall, otherwise the approval is theatre.
        # Capability is still enforced per call, so passing the store grants nothing
        # on its own.
        plugin_manager = build_plugin_manager(
            plugins_dir,
            allow_untrusted=allow_untrusted_plugins,
            audit=audit_log,
            memory=memory,
            kb=kb,
        )

    # The ledger is on by default with conservative caps; ``enable_budget`` remains
    # the escape hatch for deployments that want no /budget command at all. A caller
    # that passes a store explicitly gets it even when the flag is off (tests and
    # bespoke runtimes), so the two sides never disagree about which store is live.
    budget_commands = None
    if budget is not None or enable_budget:
        from soapbot.budget.policy import BudgetPolicy
        from soapbot.budget.store import BudgetStore

        if budget is None:
            from soapbot.config import settings as cfg

            if memory is None:
                # A budget without the shared database would be a ledger nobody
                # can query twice; refuse rather than silently building an
                # in-memory store that loses every approval on restart.
                raise RuntimeError(
                    "启用额度管理需要 memory 存储；请在 build_runtime 中传入 memory"
                )
            budget = BudgetStore(
                memory.db,
                BudgetPolicy(
                    currency=cfg.budget_currency,
                    period=cfg.budget_period,
                    period_cap_minor=cfg.budget_period_cap_minor,
                    per_request_cap_minor=cfg.budget_per_request_cap_minor,
                    request_ttl_seconds=cfg.budget_request_ttl_seconds,
                    require_distinct_approver=cfg.budget_require_distinct_approver,
                ),
                audit=audit_log,
            )
        from soapbot.budget.commands import BudgetCommands

        budget_commands = BudgetCommands(budget, audit=audit_log)

    bilibili_client = None
    bilibili_commands = None
    if enable_bilibili:
        from soapbot.bilibili.client import BilibiliClient
        from soapbot.bilibili.commands import BilibiliCommands
        from soapbot.bilibili.watcher import VideoWatcher
        from soapbot.config import settings as cfg

        bilibili_client = BilibiliClient(
            tier=bilibili_tier or cfg.bilibili_tier,
            timeout=cfg.bilibili_timeout_seconds,
            min_interval=cfg.bilibili_min_interval_seconds,
            per_minute=cfg.bilibili_rate_per_minute,
            router=provider_router,
        )
        bilibili_commands = BilibiliCommands(
            VideoWatcher(
                bilibili_client,
                router=provider_router,
                max_comments=cfg.bilibili_max_comments,
            ),
            audit=audit_log,
        )

    # One registry, shared by the model stage. Built here (not inside the stage) so
    # the management API can report the same tool table the model is offered —
    # two registries over one loader would drift only in what they hide.
    tool_registry = None
    if plugin_manager is not None:
        from soapbot.plugins.dispatch import PluginToolRegistry

        tool_registry = PluginToolRegistry(plugin_manager.loader)
        if settings.code_exec_enabled:
            from soapbot.ai.code_exec import CodeRunError, CodeRunTool

            try:
                tool_registry.register_builtin(
                    CodeRunTool(
                        runtime=settings.code_exec_runtime,
                        image=settings.code_exec_image,
                        timeout_s=settings.code_exec_timeout_s,
                        memory_mb=settings.code_exec_memory_mb,
                        cpus=settings.code_exec_cpus,
                    )
                )
            except CodeRunError as exc:
                # Fail closed: misconfiguration must not expose a half-built surface.
                logger.error("code execution not registered: %s", exc)

    # MCP servers are configured, not discovered: nothing is started unless
    # config/mcp.yaml names it, and a rejected configuration degrades to "no external
    # tools" with an error in the log rather than stopping the bot.
    mcp_servers = []
    try:
        from soapbot.mcp.config import load_config as load_mcp_config

        mcp_servers = load_mcp_config(settings.mcp_file)
    except Exception as exc:
        logger.error("mcp configuration rejected, continuing without it: %s", exc)

    # Created even when the list is empty, because the panel writes into *this object*.
    # Gating on a non-empty list meant the first server anyone added was the one case
    # that could not hot-load: the manager did not exist, so the endpoint had nothing to
    # reload and told the operator to restart — which is the chore the editor exists to
    # remove.
    from soapbot.mcp.client import McpManager

    mcp_manager = McpManager(mcp_servers, role_rank=_mcp_role_rank)
    if tool_registry is not None:
        tool_registry.register_source(mcp_manager)

    # The scene layer and the skill forge are built here, once, and handed to both the
    # pipeline and the runtime. Two things follow from that, and both were broken before:
    #
    # * the panel and the pipeline operate on the same object, so what the card says is
    #   what the model was told;
    # * ``SkillForge`` is actually constructed. It was fully implemented — detection,
    #   rendering, path safety, front matter — and never instantiated anywhere in the
    #   service, so no running bot could ever produce a skill. A module no one calls is
    #   indistinguishable from one that does not exist, except that it passes its tests.
    scene_layer = SceneMemory(memory.db) if memory is not None else None
    layers = (
        MemoryLayers(
            memory.db,
            artifacts_dir=settings.data_dir / "artifacts",
            self_note_limit=settings.self_notes_limit,
        )
        if memory is not None
        else None
    )
    skill_forge = SkillForge(settings.data_dir / "skills") if memory is not None else None

    pipeline = build_pipeline(
        personas=persona_store,
        engine=engine,
        access=access,
        wake=wake,
        memory=memory,
        kb=kb,
        extractor=extractor,
        resolver=resolver,
        audit=audit_log,
        layers=layers,
        plugin_manager=plugin_manager,
        budget=budget_commands,
        router=router,
        bilibili=bilibili_commands,
        tools=tool_registry,
        tool_approvals=tool_approvals,
        scene=scene_layer,
        daily_budget=daily_budget,
    )
    # The trace collector is wired here, in the one place that assembles the runtime,
    # rather than in `app.py`. `Pipeline.observe` is the only hook that sees per-stage
    # timings, and it must be attached before the first message is processed — doing it
    # from the app would leave the collector silent for any runtime built by a test or
    # by a script, which is exactly the runtime nobody watches.
    bus = EventBus()
    traces = TraceStore()
    # Durable trace index. Attached only when there is a database to write to and the
    # deployment has not turned it off; the ring alone is the no-DB/test shape, and
    # the panel's ``summary()`` reports which one it got rather than pretending.
    if memory is not None and settings.trace_persistence:
        from soapbot.core.trace_persistence import TracePersistence
        from soapbot.memory.trace_log import TraceLogStore

        traces.persistence = TracePersistence(
            TraceLogStore(memory.db),
            retention_days=settings.trace_retention_days,
        )
    pipeline.observe(_observe_stage(traces))
    bus.subscribe("message.processed", lambda ctx: _record_trace(traces, ctx))

    # Passive mode: read what the bot was not asked to answer. Subscribed here, next to
    # the trace collector, because both are "what happened" observers and both must be
    # attached before the first message. Without it the wake gate halts before anything
    # is archived, so an un-addressed group message never becomes context — the bot
    # would not be quiet, it would be blind.
    passive = install_passive_observer(bus, memory)

    return BotRuntime(
        pipeline=pipeline,
        bus=bus,
        plugins=plugin_manager,
        budget=budget,
        memory=memory,
        kb=kb,
        personas=persona_store,
        providers=provider_router,
        bilibili=bilibili_client,
        tool_approvals=tool_approvals,
        traces=traces,
        mcp=mcp_manager,
        passive=passive,
        scene=scene_layer,
        layers=layers,
        skills=skill_forge,
        # 统一会话映射：内存库不存在时（如不落库的测试装配）跳过——映射器依赖
        # 账号数据库，没有库就没有绑定，映射也永远不命中。
        session_mapper=SessionMapper(memory.db) if memory is not None else None,
        # 闲置边界预折叠（qq-dsh-bridge 设计输入）：调度器 tick 在会话安静且上下文
        # 达阈时提前跑引擎自己的折叠——活跃会话不打断前缀缓存。engine/compressor
        # 不上 runtime，闭包这两个引用就够了。engine 不存在时没有折叠可跑。
        idle_folds=(
            IdleFoldRunner(
                store=memory,
                compressor=engine.compressor,
                summarize=engine._summarize,
                history_limit=settings.history_turns,
                idle_minutes=settings.compaction_idle_minutes,
                token_threshold=settings.compaction_token_threshold,
                extractor=dream_extractor,
                dream_enabled=dream_extractor is not None,
                dream_max_calls_per_day=settings.dream_max_calls_per_day,
            )
            if engine is not None and memory is not None
            else None
        ),
    )


def _mcp_role_rank(value: str) -> int:
    """Rank a configured role name; an unknown name ranks lowest.

    Failing closed is the point: a typo in ``min_role`` must grant *less* access than
    intended, and an exception raised here would instead surface as a confusing tool
    error on every call.
    """
    from soapbot.security.principal import Role

    try:
        return Role(value).rank
    except ValueError:
        return Role.ANONYMOUS.rank


async def _record_trace(traces: TraceStore, ctx: object) -> None:
    """Bus handler. Async because the bus contract is async, not because it awaits.

    Kept as a module function so the subscription is one line and the failure mode is
    obvious: if this raises, the trace is lost but the message has already been
    delivered — the bus logs and continues.
    """
    traces.on_processed(ctx)


def _observe_stage(traces: TraceStore):
    """Adapt the synchronous collector to the async observer contract.

    ``Pipeline.observe`` takes ``Callable[[ctx, stage, float], Awaitable[None]]`` and
    awaits the result. Passing a plain function returns ``None``, and awaiting ``None``
    raises — which the pipeline swallows as an observer error, so **every** timing is
    silently dropped while the endpoint keeps answering 200 with an empty list. That
    failure is invisible from the UI, which is why the adapter is a named function with
    a test rather than an inline lambda.
    """

    async def observe(ctx: object, stage: object, elapsed_ms: float) -> None:
        traces.observe_stage(ctx, stage, elapsed_ms)

    return observe


def build_plugin_manager(
    plugins_dir: Path,
    *,
    allow_untrusted: bool = False,
    audit: AuditLog | None = None,
    host_version: str = "",
    memory=None,
    kb=None,
    isolate: bool = True,
    approvals_path: Path | None = None,
):
    """Construct a plugin manager rooted at ``plugins_dir``.

    Loads nothing by itself. Discovery and approval are separate, explicit steps
    (see :class:`soapbot.plugins.loader.PluginLoader`): a bot that auto-loaded
    whatever it found would execute any code an attacker could write to
    ``data/plugins``.

    ``isolate`` defaults to **True**: plugins run in their own process. The default
    matters more than the capability here. The isolation review shipped a subprocess
    runner that turned out to have zero call sites, so the "process layer" was a
    library nobody used and the guarantee existed only in a document. A default of
    ``False`` would recreate that situation by accident — every deployment would
    have to opt in, and the ones that forgot would look identical to the ones that
    didn't.

    Set ``isolate=False`` only for embedded use or a platform where spawning a
    subprocess is impossible; ``soapbot doctor`` reports which mode is active.
    """
    from soapbot import __version__ as _version
    from soapbot.plugins.dispatch import PluginManager
    from soapbot.plugins.loader import PluginLoader
    from soapbot.plugins.supervisor import PluginSupervisor
    from soapbot.security.crypto import get_secret_box

    try:
        crypto = get_secret_box()
    except Exception as exc:  # key file unreadable: plugin secrets stay unencrypted
        logger.warning("secret box unavailable (%s); plugin storage is plaintext", exc)
        crypto = None

    from soapbot.plugins.approvals import ApprovalStore, default_path

    # Process ceiling comes from settings but is validated again inside the
    # supervisor, so a direct builder call cannot raise it past the hard limit.
    supervisor = (
        PluginSupervisor(max_workers=settings.max_plugin_workers) if isolate else None
    )
    loader = PluginLoader(
        plugins_dir=plugins_dir,
        audit=audit or get_audit_log(),
        host_version=host_version or _version,
        allow_untrusted=allow_untrusted,
        crypto=crypto,
        memory=memory,
        kb=kb,
        supervisor=supervisor,
        # Persist approvals so a restart does not silently revoke every plugin.
        # Placed beside the database under ``data_dir`` rather than inside
        # ``plugins_dir`` — that directory is replaced on upgrade, and an
        # approval record that travels with the plugin is not an approval.
        approvals=ApprovalStore(approvals_path or default_path(settings.data_dir)),
    )
    manager = PluginManager(loader)
    if supervisor is not None:
        manager.install_isolation(
            supervisor=supervisor, memory=memory, kb=kb
        )
    return manager


def build_memory_stack(
    db: Database, router: ProviderRouter | None = None
) -> tuple[MemoryStore, KnowledgeBase]:
    bridge = EmbeddingBridge(router) if router is not None else None
    store = MemoryStore(db, embedder=bridge)
    kb = KnowledgeBase(db, embedder=bridge)
    return store, kb


def load_dotenv_if_present() -> None:
    """Load the ``.env`` this process was told to read into ``os.environ``.

    ``SOAPBOT_ENV_FILE`` is the variable the settings page writes through and the one
    ``config.py`` hands to Pydantic. Deriving the path from the source file instead meant
    the container read ``/app/.env`` — which does not exist there, the root filesystem is
    read-only — while the settings page wrote ``/data/.env``.

    That stayed invisible for as long as every key in the file was a ``SOAPBOT_*``
    setting, because Pydantic reads that file itself. It stops being invisible the moment
    a *secret* lives there: ``api_key: env:NAME`` resolves from ``os.environ``, so the
    documented place to put a key was the one place it could not be read from, and
    startup failed with "references unset environment variable".
    """
    import os

    configured = os.environ.get("SOAPBOT_ENV_FILE", "").strip()
    env = (
        Path(configured).expanduser()
        if configured
        else Path(__file__).resolve().parents[3] / ".env"
    )
    if not env.is_file():
        return

    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())
    logger.info("loaded .env from %s", env)


__all__ = [
    "EmbeddingBridge",
    "build_memory_stack",
    "build_persona_store",
    "build_pipeline",
    "build_runtime",
    "load_dotenv_if_present",
    "settings",
]
