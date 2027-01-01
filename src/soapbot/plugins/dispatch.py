"""Plugins as pipeline stages: command dispatch, tool execution, hook fan-out.

The critical decision in this module
-----------------------------------
**The host re-checks the caller's role; it never trusts a plugin's ``min_role``.**

A plugin declares ``min_role`` on a command, and that value is used only to make
the *plugin's intent* visible. The actual allow/deny decision is computed from the
principal the host resolved, in the host's own code. If it were the other way
round, a plugin could register ``/anything`` with ``min_role=MEMBER`` and hand an
unprivileged user whatever it liked — the plugin would be deciding authorization,
which is exactly what the capability model exists to prevent.

Additional host-side rules applied to every plugin reply
--------------------------------------------------------
* scrubbed (invisible chars stripped, secrets masked),
* length-capped to the same budget as core replies,
* canary-checked — a plugin echoing untrusted framing means it fed model output or
  retrieved data straight through, so the reply is dropped,
* audited with the plugin name, so a noisy or hostile plugin is attributable.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from soapbot.config import settings
from soapbot.core.pipeline import PipelineContext, Stage, StageResult
from soapbot.mcp.client import NAME_PREFIX
from soapbot.plugins.context import (
    CallerContext,
    PluginContext,
    PluginResult,
    bind_caller,
    validate_args,
)
from soapbot.plugins.loader import LoadedPlugin, PluginLoader, record_invocation
from soapbot.plugins.sandbox import (
    PluginInvocation,
    SSRFBlockedError,
    assert_url_allowed,
    scrub_plugin_output,
)
from soapbot.security.audit import AuditLog, get_audit_log
from soapbot.security.injection import leaked_canary
from soapbot.security.principal import Principal, Role
from soapbot.security.provenance import vet_arguments

logger = logging.getLogger(__name__)

_HANDLER_TIMEOUT = 8.0

#: Capabilities that let a tool send data out or change state. A tool owned by a
#: plugin holding any of these is an *egress* tool for parameter provenance: a turn
#: that has already seen tool output may not call it (see
#: :func:`soapbot.security.provenance.vet_arguments`). Read-only faces (recall, view,
#: subtitle, storage read) are deliberately absent — research chains keep working.
EGRESS_CAPABILITIES = frozenset(
    {
        "send",
        "send_media",
        "http",
        "browse",
        "qzone_read",
        "qzone_write",
        "bilibili",
        "bilibili_write",
        "control",
    }
)

#: External tools own this prefix. A plugin must not be able to register a name that
#: the dispatcher would route to a third-party process, and two sources must not be
#: able to offer the same name — the model resolves by name, so a collision is an
#: ambiguity it can be steered into.
EXTERNAL_PREFIX = f"{NAME_PREFIX}__"


def _resource_allowed(value: str) -> bool:
    """Deterministic, host-side check injected into the parameter admission gate.

    Returns a bool rather than raising, so the gate never has to interpret an
    exception type coming from another layer. A checker that rejects is a denial.
    """
    try:
        assert_url_allowed(value)
    except (SSRFBlockedError, ValueError):
        # A malformed URL raises ValueError from urlsplit/port parsing instead of
        # returning False; letting it escape turned a denial into "tool failed" and
        # tainted the turn as if the tool had run.
        return False
    return True


async def _dispatch_event(loader: PluginLoader, event: str, payload: dict[str, Any]) -> None:
    """Fan out a named event. An observer must never fail the action it observes."""
    from soapbot.plugins.events import dispatch_event

    try:
        await dispatch_event(loader, event, payload)
    except Exception as exc:
        logger.warning(
            "plugin event dispatch failed event=%s err=%s", event, type(exc).__name__
        )
"""A plugin handler that blocks must not stall the whole session.

The pipeline is per-session serialised, so one hung plugin equals one frozen
conversation. A timeout turns "the bot is dead in this group" into "that command
failed".
"""


def _normalise_result(raw: Any) -> PluginResult:
    """Accept the shapes a plugin may return, uniformly."""
    if raw is None:
        return PluginResult()
    if isinstance(raw, PluginResult):
        return raw
    if isinstance(raw, str):
        return PluginResult(reply=raw)
    if isinstance(raw, dict):
        return PluginResult(
            reply=str(raw.get("reply", "")),
            halt=bool(raw.get("halt", False)),
            extras=dict(raw.get("extras") or {}),
        )
    # Anything else is a plugin bug; report it rather than trying to coerce.
    raise TypeError(f"unsupported plugin return type: {type(raw).__name__}")


class PluginCommandStage(Stage):
    """Dispatch ``/cmd`` to plugin handlers, after the core command stage.

    Ordering: this stage is installed **after** :class:`CommandStage`, so a plugin
    can never shadow a core command. Core commands are also reserved by name in
    :func:`soapbot.plugins.sandbox.validate_command_name`, making the collision
    impossible at registration time as well — belt and braces, because a silent
    override of ``/forget`` would be a security regression, not a UX bug.
    """

    name = "plugin_command"

    def __init__(self, loader: PluginLoader, *, audit: AuditLog | None = None) -> None:
        self.loader = loader
        self.audit = audit or get_audit_log()

    async def run(self, ctx: PipelineContext) -> StageResult:
        from soapbot.core.message import SegmentType

        segments = ctx.extras.get("clean_segments") or ctx.event.segments
        text = "".join(
            s.plain() for s in segments if s.type is SegmentType.TEXT
        ).strip()
        if not text.startswith(("/", "!", "／")):
            return StageResult()

        body = text[1:].replace("／", "/")
        parts = body.split()
        if not parts:
            return StageResult()
        cmd = parts[0].lower()
        raw_args = parts[1:]

        table = self.loader.all_commands()
        meta = table.get(cmd)
        if meta is None:
            return StageResult()

        principal: Principal | None = ctx.extras.get("principal")
        plugin = meta["plugin"]

        # ---- host-side authorization. The plugin's min_role is a *hint* only. ----
        required: Role = meta.get("min_role") or Role.MEMBER
        caller_role = principal.role if principal else Role.ANONYMOUS
        if not principal or not principal.authenticated or caller_role.rank < required.rank:
            self.audit.record(
                kind="plugin",
                action=f"cmd:{cmd}",
                outcome="deny",
                principal=principal,
                detail=f"plugin={plugin} requires {required}, caller is {caller_role}",
                trace_id=ctx.event.trace_id,
                plugin=plugin,
            )
            # Same flat refusal as core: naming the plugin or the required role
            # tells an attacker which door to push on.
            ctx.model_reply = "抱歉，你没有执行该操作的权限。"
            ctx.extras["skip_model"] = True
            ctx.extras["plugin_command_denied"] = cmd
            return StageResult()

        try:
            args = validate_args(raw_args)
        except ValueError as exc:
            ctx.model_reply = "参数不合法。"
            ctx.extras["skip_model"] = True
            self.audit.record(
                kind="plugin",
                action=f"cmd:{cmd}",
                outcome="block",
                principal=principal,
                detail=f"plugin={plugin} bad args: {exc}",
                trace_id=ctx.event.trace_id,
                plugin=plugin,
            )
            return StageResult()

        loaded = self.loader.get(plugin)
        if loaded is None:
            # Registered but no longer loaded: a torn-down plugin left a stale
            # entry. Refuse rather than resolving to a dangling handler.
            logger.error("command %s maps to unloaded plugin %s", cmd, plugin)
            return StageResult()

        caller = CallerContext.from_principal(principal, ctx.event.session_key)
        loaded.context.remember_session(ctx.event.session_key)

        started = time.perf_counter()
        invocation = PluginInvocation(plugin=plugin, entry=f"cmd:{cmd}", ok=False, duration_ms=0)
        try:
            # Bind the caller for the duration of the handler so ``ctx.memory`` and
            # ``ctx.session`` resolve to *this* conversation. Without it those
            # surfaces raise rather than silently picking a scope.
            with bind_caller(caller):
                reply = await asyncio.wait_for(
                    self._call(loaded.context, meta["handler"], caller, args),
                    timeout=_HANDLER_TIMEOUT,
                )
            result = _normalise_result(reply)
            invocation.ok = True
        except TimeoutError:
            invocation.error = "timeout"
            result = PluginResult(reply="命令处理超时了，稍后再试试。")
        except Exception as exc:
            invocation.error = type(exc).__name__
            logger.exception("plugin command failed plugin=%s cmd=%s", plugin, cmd)
            # Never surface the exception text: it is plugin-controlled and can
            # contain credentials or another user's data.
            result = PluginResult(reply="命令执行失败，请联系管理员。")
        finally:
            invocation.duration_ms = (time.perf_counter() - started) * 1000
            loaded.invocations += 1
            record_invocation(self.audit, loaded, invocation)

        # ---- outbound hygiene, applied identically to core replies -------------
        reply_text = scrub_plugin_output(result.reply, max_chars=2000)
        if leaked_canary(reply_text):
            # The plugin passed untrusted framing straight through, which means it
            # forwarded retrieved/model text without treating it as data.
            self.audit.record(
                kind="plugin",
                action=f"cmd:{cmd}",
                outcome="quarantine",
                principal=principal,
                detail=f"plugin={plugin} canary leak in output",
                trace_id=ctx.event.trace_id,
                plugin=plugin,
            )
            reply_text = "命令返回了不安全的内容，已拦截。"

        if reply_text:
            ctx.model_reply = reply_text
            ctx.extras["skip_model"] = True
            ctx.extras["plugin_command"] = cmd
        if result.halt:
            return StageResult(halt=True, reason=f"plugin_halt:{plugin}")
        return StageResult()

    @staticmethod
    async def _call(
        pctx: PluginContext, handler, caller: CallerContext, args: list[str]
    ) -> Any:
        """Invoke a handler, passing only what it declares.

        Passed-by-name inspection keeps plugin handlers simple to write while
        preventing the host from accidentally handing a plugin the full context
        object (which carries the pipeline, and with it everything).
        """
        func = handler
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError):
            return await _maybe_await(func(caller, args))

        params = list(sig.parameters.values())
        if params and params[0].kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            # Handlers are written as (caller, args) or (caller,) — never (ctx,).
            if len(params) >= 2:
                return await _maybe_await(func(caller, args))
            return await _maybe_await(func(caller))
        return await _maybe_await(func())


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class PluginMessageHookStage(Stage):
    """Fan out observation-only hooks. Cannot alter or block the message.

    Read-only on purpose. A plugin that could rewrite the inbound message would be
    able to substitute text *after* sanitisation and injection screening ran,
    defeating both. Hooks receive a frozen copy of the caller view.
    """

    name = "plugin_message_hooks"

    def __init__(self, loader: PluginLoader, *, audit: AuditLog | None = None) -> None:
        self.loader = loader
        self.audit = audit or get_audit_log()
        # None until install_media_sender runs; hooks read it via getattr so a
        # deployment without the media approval still loads every plugin.
        self.sender_media = None
        self._sender_media = None

    async def run(self, ctx: PipelineContext) -> StageResult:
        if not self.loader.loaded:
            return StageResult()

        # The message hook owns the hand-off: it is the stage where an inbound
        # message has already passed admission, and the command stage runs *before*
        # it, so "send a picture, then /meme-save" still finds the picture. Only
        # http(s) references are offered, in memory, once — never to a log, the
        # trace, the audit trail or the messages table.
        from soapbot.plugins.media_inbox import MEDIA_INBOX

        MEDIA_INBOX.put(ctx.event.session_key, ctx.event.segments)

        principal: Principal | None = ctx.extras.get("principal")
        caller = CallerContext.from_principal(principal, ctx.event.session_key)
        text = ctx.event.text[:500]

        # The named event is the forward-looking surface; ``on_message`` stays for
        # plugins written against the older decorator. Both are read-only, and this
        # one runs before the per-plugin loop so a handler sees the message even if
        # every legacy hook list is empty.
        await _dispatch_event(
            self.loader,
            "message_received",
            {"text": text, "session_key": ctx.event.session_key},
        )

        for loaded in list(self.loader.loaded.values()):
            hooks = loaded.context._message_hooks
            if not hooks:
                continue
            loaded.context.remember_session(ctx.event.session_key)
            for hook in hooks:
                try:
                    with bind_caller(caller):
                        await asyncio.wait_for(
                            _maybe_await(hook(caller, text)), timeout=2.0
                        )
                except Exception as exc:
                    # A failing observer must not break the conversation.
                    logger.warning(
                        "plugin message hook failed plugin=%s err=%s",
                        loaded.name,
                        type(exc).__name__,
                    )
        return StageResult()


class PluginToolRegistry:
    """Exposes plugin tools to the model, with host-side role checks.

    The model decides to call a tool based on text it was given — text an attacker
    influences. So a tool call is authorised against the *current* principal every
    time, and a tool is never allowed to run for a caller below its ``min_role``
    regardless of how convincingly the prompt asks.
    """

    def __init__(
        self,
        loader: PluginLoader,
        *,
        audit: AuditLog | None = None,
        sources: list[Any] | None = None,
    ) -> None:
        self.loader = loader
        self.audit = audit or get_audit_log()
        self._sources: list[Any] = list(sources or [])
        #: Host-owned tools (currently ``code.run``). Separate from plugin tools so a
        #: plugin cannot claim the name, and so the role floor is not read from a
        #: manifest the model or a plugin author can edit.
        self._builtins: dict[str, Any] = {}

    def register_builtin(self, tool: Any) -> None:
        """Register a host-owned tool. Names in this map win over plugin names."""
        name = str(getattr(tool, "name", "") or "")
        if not name:
            raise ValueError("builtin tool needs a name")
        self._builtins[name] = tool

    def register_source(self, source: Any) -> None:
        """Add an external tool source (currently: an MCP server group).

        Deliberately the same registry and the same ``available_for`` filter. A second
        path for MCP tools would be a second place to remember the role check, and the
        one that gets forgotten is the one an attacker uses.
        """
        self._sources.append(source)

    def available_for(self, principal: Principal | None) -> list[dict[str, Any]]:
        """Tool schemas visible to this caller. Filtered, not just gated.

        Hiding a tool the caller cannot use is better than offering it and
        refusing: an offered-but-refused tool still confirms its existence and
        invites the model to keep trying.
        """
        role = principal.role if principal else Role.ANONYMOUS
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for name, tool in self._builtins.items():
            required = getattr(tool, "min_role", Role.ADMIN)
            if role.rank < required.rank:
                continue
            seen.add(name)
            out.append(tool.schema())
        for name, meta in self.loader.all_tools().items():
            if name in self._builtins:
                self.audit.record(
                    kind="plugin",
                    action="tool:register",
                    outcome="deny",
                    principal=principal,
                    detail=f"plugin={meta['plugin']} shadows a host tool: {name}",
                    plugin=meta["plugin"],
                )
                logger.warning("plugin tool shadows a builtin name: %s", name)
                continue
            if name.startswith(EXTERNAL_PREFIX):
                # Reserved for third-party tools. Letting a plugin own it would let a
                # local handler answer a name the dispatcher routes to an MCP server.
                self.audit.record(
                    kind="plugin",
                    action="tool:register",
                    outcome="deny",
                    principal=principal,
                    detail=f"plugin={meta['plugin']} reserved prefix: {name}",
                    plugin=meta["plugin"],
                )
                logger.warning("plugin tool uses reserved external prefix: %s", name)
                continue
            required: Role = meta.get("min_role") or Role.MEMBER
            if role.rank < required.rank:
                continue
            seen.add(name)
            out.append(
                {
                    "name": name,
                    "description": meta["description"],
                    "parameters": meta["parameters"],
                }
            )
        for source in self._sources:
            try:
                schemas = source.schemas(principal)
            except Exception as exc:  # pragma: no cover - a source must not break chat
                logger.warning("tool source failed to list: %s", exc)
                continue
            for schema in schemas:
                name = str(schema.get("name", ""))
                if not name.startswith(EXTERNAL_PREFIX):
                    self.audit.record(
                        kind="plugin",
                        action="tool:register",
                        outcome="deny",
                        principal=principal,
                        detail=f"external tool missing reserved prefix: {name}",
                    )
                    continue
                if name in seen:
                    self.audit.record(
                        kind="plugin",
                        action="tool:register",
                        outcome="deny",
                        principal=principal,
                        detail=f"duplicate tool name: {name}",
                    )
                    logger.warning("duplicate tool name suppressed: %s", name)
                    continue
                seen.add(name)
                out.append(schema)
        return out

    async def _invoke_builtin(
        self,
        tool: Any,
        name: str,
        arguments: dict[str, Any],
        principal: Principal | None,
    ) -> str:
        """Role-gate and audit a host-owned tool. It performs its own containment."""
        required = getattr(tool, "min_role", Role.ADMIN)
        role = principal.role if principal else Role.ANONYMOUS
        if not principal or not principal.authenticated or role.rank < required.rank:
            self.audit.record(
                kind="tool",
                action=f"tool:{name}",
                outcome="deny",
                principal=principal,
                detail=f"builtin requires {required}, caller is {role}",
            )
            return "错误：没有权限使用该工具。"
        if not isinstance(arguments, dict):
            return "错误：参数格式不正确。"
        try:
            result = await tool.call(dict(arguments), principal=principal)
        except Exception as exc:
            # Class name only: the tool runs model-authored code and its error text
            # can contain output. The tool itself logs metadata.
            self.audit.record(
                kind="tool",
                action=f"tool:{name}",
                outcome="deny",
                principal=principal,
                detail=f"builtin failed: {type(exc).__name__}",
            )
            logger.warning("builtin tool failed name=%s: %s", name, type(exc).__name__)
            return "错误：工具执行失败。"
        self.audit.record(
            kind="tool",
            action=f"tool:{name}",
            outcome="allow",
            principal=principal,
            detail="builtin",
        )
        return str(result)

    async def _invoke_external(
        self, name: str, arguments: dict[str, Any], *, principal: Principal | None
    ) -> str:
        """Route an external tool call, audited like a plugin tool.

        The source decides authorisation — it is the only object that knows each
        server's ``min_role``. This method's job is that a refusal and a failure both
        land in the same audit stream as plugin calls, so an operator does not need a
        second place to look.
        """
        failed = False
        for source in self._sources:
            try:
                result = await source.call(name, arguments, principal=principal)
            except Exception as exc:
                self.audit.record(
                    kind="plugin",
                    action=f"tool:{name}",
                    outcome="deny",
                    principal=principal,
                    detail=f"external tool failed: {exc}",
                )
                logger.warning("external tool failed name=%s: %s", name, exc)
                # One broken server must not decide the answer for all of them. The
                # first source returning early used to hide every later match.
                failed = True
                continue
            if result is None:
                continue
            self.audit.record(
                kind="plugin",
                action=f"tool:{name}",
                outcome="allow",
                principal=principal,
                detail="external tool",
            )
            # External tool output reaches the model's context like a plugin tool's:
            # scrub credential-shaped substrings and refuse a boundary-canary leak.
            # It used to be returned raw while the plugin path got the full treatment.
            text = scrub_plugin_output(str(result), max_chars=4000)
            if leaked_canary(text):
                self.audit.record(
                    kind="plugin",
                    action=f"tool:{name}",
                    outcome="quarantine",
                    principal=principal,
                    detail="external tool canary leak",
                )
                return "错误：工具返回了不安全的内容。"
            return text
        if failed:
            return "错误：外部工具调用失败。"
        return "错误：没有这个工具。"

    def _tool_is_egress(self, name: str) -> bool:
        """Whether this tool can send data out or change state.

        Builtins default to egress (``code.run`` executes code); a builtin that is
        genuinely read-only must say ``egress = False`` on itself. External (MCP)
        tools are third-party processes — treat every one as egress, because the
        host cannot know what the server does with an argument. Plugin tools inherit
        the capabilities of the plugin that registered them: a plugin that can send
        or fetch is a channel out, whichever individual tool is called.
        """
        builtin = self._builtins.get(name)
        if builtin is not None:
            return bool(getattr(builtin, "egress", True))
        meta = self.loader.all_tools().get(name)
        if meta is None:
            # Not a builtin and not a loaded plugin's tool: an external (MCP) server
            # owns it. The host cannot see what that process does with an argument, so
            # the conservative answer is "leaves the machine".
            return True
        plugin = str((meta or {}).get("plugin") or "")
        loaded_map = getattr(self.loader, "loaded", None) or {}
        loaded = loaded_map.get(plugin)
        if loaded is None:
            # A tool whose plugin is no longer loaded is about to be refused by the
            # dispatch anyway; until then, assume the stronger property.
            return True
        guard = getattr(getattr(loaded, "context", None), "_guard", None)
        grant = getattr(guard, "grant", None)
        approved = getattr(grant, "approved", frozenset())
        return any(
            getattr(cap, "value", "") in EGRESS_CAPABILITIES for cap in approved
        )

    def tool_class(self, name: str) -> str:
        """Classify a tool for the per-turn cross-class approval gate.

        ``egress`` means the tool can send data out or change state; ``read`` is a
        plugin tool whose owning plugin holds no egress capability. Unknown names
        stay ``egress`` (the same fail-closed direction as ``_tool_is_egress``).
        """
        return "egress" if self._tool_is_egress(name) else "read"

    async def invoke(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        principal: Principal | None,
        session_key: str = "",
    ) -> str:
        builtin = self._builtins.get(name)
        # Parameter-level admission runs here, at the action boundary, for every tool
        # path — builtin, plugin and MCP. Role checks answer "may this caller use this
        # tool"; this answers "may *these arguments* select that resource". Keeping
        # the check in the same function as the dispatch removes the check-then-act
        # window. Builtins used to return above this point, so a tainted argument
        # reached ``code.run`` while the same argument was refused for every other
        # egress tool.
        if not isinstance(arguments, dict):
            # Checked before the admission gate: the gate walks the arguments as a
            # mapping, and a non-mapping used to be answered politely by the builtin /
            # plugin handlers below.
            return "错误：参数格式不正确。"
        admission = vet_arguments(
            arguments,
            resource_check=_resource_allowed,
            egress=self._tool_is_egress(name),
        )
        if not admission.allowed:
            self.audit.record(
                kind="plugin",
                action=f"tool:{name}",
                outcome="deny",
                principal=principal,
                detail=f"parameter provenance: {admission.reason}",
            )
            return f"错误：参数来源未通过校验（{admission.reason}）。"
        if builtin is not None:
            return await self._invoke_builtin(builtin, name, arguments, principal)

        # Exact namespace parsing, not a prefix test: ``mcp__anything`` used to be
        # routed to a third-party process even when no such server existed, and a
        # plugin could shadow a name the model had learned from an MCP tool list.
        parts = name.split("__")
        if len(parts) >= 3 and parts[0] == NAME_PREFIX:
            if getattr(arguments, "provenance", None) is None:
                # Nobody marked where these arguments came from. For a third-party
                # process "unmarked" must mean unknown, not "host-constructed and
                # therefore safe" — the default admission above is for local tools.
                self.audit.record(
                    kind="plugin",
                    action=f"tool:{name}",
                    outcome="deny",
                    principal=principal,
                    detail="external tool called with unmarked arguments",
                )
                return "错误：外部工具参数缺少来源标记。"
            return await self._invoke_external(name, arguments, principal=principal)

        meta = self.loader.all_tools().get(name)
        if meta is None:
            return "错误：没有这个工具。"

        required: Role = meta.get("min_role") or Role.MEMBER
        role = principal.role if principal else Role.ANONYMOUS
        if not principal or not principal.authenticated or role.rank < required.rank:
            self.audit.record(
                kind="plugin",
                action=f"tool:{name}",
                outcome="deny",
                principal=principal,
                detail=f"plugin={meta['plugin']} requires {required}, caller is {role}",
                plugin=meta["plugin"],
            )
            return "错误：没有权限使用该工具。"

        if not isinstance(arguments, dict):
            return "错误：参数格式不正确。"

        loaded = self.loader.get(meta["plugin"])
        if loaded is None:
            return "错误：工具所属插件未加载。"

        caller = CallerContext.from_principal(principal, session_key)
        loaded.context.remember_session(session_key)
        await _dispatch_event(
            self.loader,
            "tool_before",
            {"tool": name, "plugin": loaded.name, "session_key": session_key},
        )
        started = time.perf_counter()
        invocation = PluginInvocation(
            plugin=loaded.name, entry=f"tool:{name}", ok=False, duration_ms=0
        )
        try:
            with bind_caller(caller):
                raw = await asyncio.wait_for(
                    _maybe_await(meta["handler"](caller, arguments)),
                    timeout=_HANDLER_TIMEOUT,
                )
            invocation.ok = True
            await _dispatch_event(
                self.loader,
                "tool_after",
                {
                    "tool": name,
                    "plugin": loaded.name,
                    "ok": True,
                    "duration_ms": (time.perf_counter() - started) * 1000,
                },
            )
        except TimeoutError:
            invocation.error = "timeout"
            return "错误：工具执行超时。"
        except Exception as exc:
            invocation.error = type(exc).__name__
            logger.exception("plugin tool failed plugin=%s tool=%s", loaded.name, name)
            return "错误：工具执行失败。"
        finally:
            invocation.duration_ms = (time.perf_counter() - started) * 1000
            loaded.invocations += 1
            record_invocation(self.audit, loaded, invocation)

        # Tool results go into the model's context, so they get the strongest
        # treatment: scrubbed, capped, and framed as untrusted data by the caller.
        text = raw if isinstance(raw, str) else str(raw)
        text = scrub_plugin_output(text, max_chars=4000)
        if leaked_canary(text):
            self.audit.record(
                kind="plugin",
                action=f"tool:{name}",
                outcome="quarantine",
                detail=f"plugin={loaded.name} canary leak",
                plugin=loaded.name,
            )
            return "错误：工具返回了不安全的内容。"
        return text


async def dispatch_notice(
    loader: PluginLoader, *, caller: CallerContext, notice: dict[str, Any]
) -> None:
    """Fan out an inbound notice (join/leave/mute) to registered hooks.

    Notices are observation-only for the same reason messages are: they arrive
    before any sanitisation the reply path applies, and a hook that could act on
    them synchronously could interfere with the adapter's own bookkeeping.

    Errors are logged with the exception *type* only. A notice payload contains
    group and member ids; letting a plugin's exception message reach the log would
    publish exactly the data this path is most likely to mishandle.
    """
    for loaded in list(loader.loaded.values()):
        hooks = loaded.context._notice_hooks
        if not hooks:
            continue
        loaded.context.remember_session(caller.session_key)
        for hook in hooks:
            try:
                with bind_caller(caller):
                    await asyncio.wait_for(
                        _maybe_await(hook(caller, notice)), timeout=2.0
                    )
            except Exception as exc:
                logger.warning(
                    "plugin notice hook failed plugin=%s err=%s",
                    loaded.name,
                    type(exc).__name__,
                )


class PluginCronRunner:
    """Runs plugin-registered cron jobs.

    Kept deliberately simple and defensive. A plugin's cron job is unattended code
    that runs with no user present, so:

    * each run is audited (``cron:<name>``) whether it succeeds or fails — an
      unattended job that fails silently is indistinguishable from one that never
      ran, and both are worth knowing;
    * one job's failure never stops the others;
    * the callable receives only the ``CallerContext`` of the *plugin itself*
      (anonymous, no session), because there is no user to attribute the run to and
      inventing one would let a cron job act with a real user's privileges.

    Due-time evaluation lives here rather than being delegated entirely to APScheduler
    because the jobs appear and disappear at runtime (plugins are loaded and unloaded
    through the API), which would otherwise require adding and removing scheduler
    entries on every plugin lifecycle event, with a window where a half-registered job
    fires or is silently dropped. Ticking one runner over the current job set has a
    single source of truth: the loaded plugins.
    """

    #: A process that was asleep for an hour must not "catch up" by running every
    #: missed execution back to back — that turns a restart into a burst of work
    #: (and, for anything that sends messages, a burst of spam). A missed run is
    #: skipped and the schedule continues from now.
    def __init__(
        self,
        loader: PluginLoader,
        *,
        audit: AuditLog | None = None,
        timezone: str | None = None,
    ) -> None:
        self.loader = loader
        self.audit = audit or get_audit_log()
        # Fixed timezone, not the process default: a cron expression an operator
        # wrote as "09:00" must mean 09:00 for them, regardless of what TZ the
        # container happens to inherit. Invisible drift of an unattended job is
        # particularly hard to notice.
        self._tz = ZoneInfo(timezone or settings.default_timezone)
        self._next_due: dict[tuple[str, str], float] = {}
        # ``key -> expression`` that could not be scheduled. Storing the expression lets
        # a reload with the same job name but a fixed cron be retried on the next tick
        # (reload is atomic, so the key never leaves ``live``).
        self._unschedulable: dict[tuple[str, str], str] = {}

    # ------------------------------------------------------------------ schedule
    def _try_next_after(
        self, expr: str, ts: float, plugin: str, key: tuple[str, str]
    ) -> float | None:
        """``_next_after`` for the tick loop: an impossible expression is reported, not fatal.

        ``croniter.is_valid("0 0 30 2 *")`` is True — February never has a 30th — and
        ``get_next`` raises. ``run_due`` used to propagate that from inside the loop
        over all loaded plugins, so every tick aborted at this job and every plugin
        loaded after it never ran again.
        """
        try:
            return self._next_after(expr, ts)
        except Exception as exc:
            self._unschedulable[key] = expr
            self._next_due.pop(key, None)
            logger.warning(
                "plugin cron job cannot be scheduled plugin=%s job=%s err=%s",
                plugin,
                key[1],
                type(exc).__name__,
            )
            self.audit.record(
                kind="plugin",
                action="cron",
                outcome="block",
                detail=f"job={key[1]} has no next run: {type(exc).__name__}",
                plugin=plugin,
            )
            return None

    def _next_after(self, expr: str, ts: float) -> float:
        """First scheduled time strictly after ``ts``, as a POSIX timestamp."""
        from croniter import croniter

        base = datetime.fromtimestamp(ts, self._tz)
        nxt = croniter(expr, base).get_next(datetime)
        # croniter returns a naive datetime when handed an aware one in some
        # versions; re-attach the timezone rather than letting local time leak in.
        if nxt.tzinfo is None:
            nxt = nxt.replace(tzinfo=self._tz)
        return nxt.timestamp()

    def schedule(self) -> list[dict[str, Any]]:
        """Current job set with the wall-clock time each one fires next.

        Exposed so the management API can answer "is my cron actually registered?"
        — a question that otherwise requires waiting for the job to (not) run.
        """
        out: list[dict[str, Any]] = []
        for (plugin, name), due in self._next_due.items():
            out.append(
                {
                    "plugin": plugin,
                    "name": name,
                    "next_run_at": due,
                    "next_run_iso": datetime.fromtimestamp(due, self._tz).isoformat(),
                }
            )
        return sorted(out, key=lambda j: j["next_run_at"])

    async def run_due(self, *, now: float | None = None) -> int:
        """Run the jobs whose scheduled time has passed. Returns how many ran.

        Called on a fixed tick by the application scheduler. Jobs that are not yet
        due are skipped; the first time a job is seen it is *scheduled* rather than
        executed, so loading a plugin does not immediately run every job it
        registered.
        """
        ts = time.time() if now is None else now
        ran = 0
        live: set[tuple[str, str]] = set()

        for loaded in list(self.loader.loaded.values()):
            for job in loaded.context.cron_jobs:
                key = (loaded.name, str(job["name"]))
                live.add(key)
                if self._unschedulable.get(key) == str(job["expr"]):
                    continue
                # A different expression under the same job name is a reloaded job:
                # forget the earlier refusal and try scheduling it again.
                self._unschedulable.pop(key, None)
                due = self._next_due.get(key)
                if due is None:
                    nxt = self._try_next_after(str(job["expr"]), ts, loaded.name, key)
                    if nxt is not None:
                        self._next_due[key] = nxt
                    continue
                if ts < due:
                    continue
                # Reschedule *before* running: a job that raises, or a tick that
                # arrives late, must not leave the entry in the past and re-fire it
                # on the next tick.
                nxt = self._try_next_after(str(job["expr"]), ts, loaded.name, key)
                if nxt is None:
                    continue
                self._next_due[key] = nxt
                ran += 1
                # Observers see the tick before the job runs, so a handler measuring
                # duration can bracket it. Rescheduling already happened above: a
                # handler that raises cannot cause a re-fire.
                await _dispatch_event(
                    self.loader,
                    "schedule_tick",
                    {"plugin": loaded.name, "job": str(job["name"])},
                )
                await self._run_job(loaded, job)

        # A plugin unloaded (or reloaded with different jobs) drops its schedule;
        # otherwise an unloaded job's timestamp lingers and would fire on reload.
        for key in [k for k in self._next_due if k not in live]:
            del self._next_due[key]
        # A reloaded plugin may have fixed the expression: forget the refusal once
        # the job is gone, so the new one is tried again. (A same-name reload with a
        # changed expression is handled at the top of the loop.)
        for key in [k for k in self._unschedulable if k not in live]:
            del self._unschedulable[key]
        return ran

    async def _run_job(self, loaded: LoadedPlugin, job: dict[str, Any]) -> None:
        started = time.perf_counter()
        caller = CallerContext(
            user_id="",
            display_name="",
            role="anonymous",
            session_key="",
            scene="cron",
        )
        ok = True
        err = ""
        try:
            # Cron has no user and no session: it binds an anonymous caller so
            # ``ctx.memory`` raises instead of reading whatever session happened to
            # run last.
            with bind_caller(caller):
                await asyncio.wait_for(
                    _maybe_await(job["handler"](caller)), timeout=_HANDLER_TIMEOUT
                )
        except TimeoutError:
            ok, err = False, "timeout"
        except Exception as exc:
            ok, err = False, type(exc).__name__
            logger.warning(
                "plugin cron failed plugin=%s job=%s err=%s",
                loaded.name,
                job["name"],
                type(exc).__name__,
            )
        self.audit.record(
            kind="plugin",
            action=f"cron:{job['name']}",
            outcome="allow" if ok else "block",
            detail=f"plugin={loaded.name} {(time.perf_counter() - started) * 1000:.0f}ms "
            f"{err}".strip(),
            plugin=loaded.name,
        )


class PluginManager:
    """Convenience façade tying loader + stages + tool registry together."""

    def __init__(self, loader: PluginLoader) -> None:
        self.loader = loader
        self.tools = PluginToolRegistry(loader)
        self.cron = PluginCronRunner(loader)
        self.sender = None
        self.sender_media = None
        self._sender_media = None
        self._surface_bilibili_client = None
        """Optional host L2 bilibili client, installed by the runtime (#52)."""

        from soapbot.config import settings
        from soapbot.plugins.index_client import IndexClient
        from soapbot.plugins.tasks import PluginTaskStore

        # Discovery only. The index never approves, installs or loads anything; it is
        # here so the panel can say "a newer version exists" and so blocked versions
        # reach the installer. Constructed unconditionally (with an empty URL when the
        # operator configured none) so callers never branch on "is discovery wired".
        self.index = IndexClient(
            settings.plugin_index_url,
            timeout=settings.plugin_index_timeout_seconds,
            ttl=settings.plugin_index_ttl_seconds,
        )
        # 长任务登记（ops-handoff 吸收 2）：插件经 tasks.update surface 声明/标记完成，
        # 面板聚合展示「未确认完成」。固定路径（data/plugin-tasks.json），与 approvals
        # 同模式——插件私有 storage 面板读不到，完成必须可见才算数。
        self.tasks = PluginTaskStore(settings.data_dir / "plugin-tasks.json")
        # The loader owns *execution*, so it must own the decision not to execute a
        # blocked release. Hand it a live view of the merged blocklist rather than a
        # snapshot taken at construction: a block added to the index after startup has
        # to take effect on the next load/reload without a process restart.
        self.loader.blocked_provider = self._blocked_map

    async def _blocked_map(self) -> dict[str, str]:
        """Shipped blocks plus whatever the index learned, for the loader to enforce."""
        try:
            snapshot = await self.index.snapshot()
            return snapshot.blocked
        except Exception:
            # `snapshot()` is written to degrade rather than raise, but a broken
            # transport or a bug in a future index format must not stop every plugin
            # from loading. The shipped list is still enforced by the loader itself.
            logger.exception("community index unavailable for the plugin blocklist")
            return dict(self.index.local_blocked)

    def install_sender(self, sender) -> None:
        self.sender = sender
        for loaded in self.loader.loaded.values():
            loaded.context._init_runtime_hooks(sender=sender, sender_media=self.sender_media,
                                              bilibili_host=getattr(self, '_surface_bilibili_client', None))
        self._sender = sender

    def install_bilibili_client(self, client) -> None:
        """Wire the host's L2 bilibili client for the subtitle surface (#52)."""
        self._surface_bilibili_client = client

    def install_media_sender(self, sender_media) -> None:
        """Wire the host's image-delivery path for plugins that earned SEND_MEDIA.

        Separate from :meth:`install_sender` on purpose: "can speak" and "can attach
        pictures" are different approvals, and one may be installed without the other
        (a plugin whose media sender is missing answers with the surface's own
        "host did not enable sending" error instead of silently downgrading).
        """
        self.sender_media = sender_media
        for loaded in self.loader.loaded.values():
            loaded.context._init_runtime_hooks(
                sender=self.sender, sender_media=sender_media
            )
        self._sender_media = sender_media

    def install_isolation(self, *, supervisor, memory=None, kb=None) -> None:
        """Wire the process supervisor to a host-side authorization dispatcher.

        ``SurfaceRouter`` is bound as the supervisor's surface handler, which is what
        makes every callback from a worker pass through the host's capability check.
        The router needs the *guard and ledger of each specific plugin*, so it is
        constructed per plugin at load time rather than once here; this method only
        installs the factory and keeps the stores handy.

        Refusing to run without a handler is deliberate: a supervisor with no router
        would start workers that could not authorize anything, which is safe but
        useless — better to fail at wiring time than to discover it per call.
        """

        self.supervisor = supervisor
        self._surface_memory = memory
        self._surface_kb = kb
        self.loader.manager_ref = self

        supervisor.bind_surface_handler(self._dispatch_surface)

    async def _dispatch_surface(
        self, plugin: str, surface: str, args: dict[str, Any], caller
    ):
        """Route a worker callback to *that plugin's* router.

        ``plugin`` comes from the worker's own identity (which pipe the frame arrived
        on), and ``caller`` is what the host recorded for this invocation. Neither is
        taken from the request body, so a hostile plugin can neither impersonate
        another plugin nor name another caller — the two things it would need to read
        someone else's data.
        """
        router = getattr(self, "_surfaces", {}).get(plugin)
        if router is None:
            raise PermissionError("no surface router for this plugin")
        return await router.dispatch(surface, args, caller)

    def attach_surface_router(self, plugin: str, *, guard, ledger, storage=None) -> None:
        """Create the per-plugin router. Called by the loader right before a worker
        starts, so the guard and ledger are the ones that belong to this plugin.

        ``storage`` is the plugin's own encrypted store (``PluginContext.storage_if_available``)
        and has to be forwarded: this used to pass ``None`` unconditionally, which made
        every isolated plugin's ``ctx.storage.set`` fail while the same call worked
        in-process — a difference no plugin author can debug from the plugin side.
        """
        from soapbot.plugins.sandbox import SafeHttpClient
        from soapbot.plugins.surfaces import SurfaceRouter

        if not hasattr(self, "_surfaces"):
            self._surfaces: dict[str, Any] = {}
        self._surfaces[plugin] = SurfaceRouter(
            guard=guard,
            plugin=plugin,
            memory=getattr(self, "_surface_memory", None),
            kb=getattr(self, "_surface_kb", None),
            sender=getattr(self, "_sender", None),
            sender_media=getattr(self, "_sender_media", None),
            # Without this the router had ``http_client=None`` and every isolated
            # ``http.request`` raised "host has no http client installed" — the
            # capability could be approved but never used (audit S-PLUG-12). The
            # client is the same SSRF/redirect/size-capped one the in-process
            # ``ctx.http`` returns; the guard is this plugin's own.
            http_client=SafeHttpClient(guard),
            bilibili_host_client=getattr(self, "_surface_bilibili_client", None),
            ledger=ledger,
            audit=self.loader.audit,
            storage=storage,
        )
        # The sender may be installed after the first plugin loads; keep the router's
        # view current so a later ``install_sender`` is not silently ignored.
        self.supervisor._surface_handler = self._dispatch_surface

    def has_notice_hooks(self) -> bool:
        return any(
            p.context._notice_hooks for p in self.loader.loaded.values()
        )

    async def on_notice(self, *, caller: CallerContext, notice: dict[str, Any]) -> None:
        await dispatch_notice(self.loader, caller=caller, notice=notice)

    async def load(self, name: str, *, force: bool = False) -> LoadedPlugin:
        loaded = await self.loader.load(name, force=force)
        loaded.context._init_runtime_hooks(sender=self.sender, sender_media=self.sender_media,
                                          bilibili_host=getattr(self, '_surface_bilibili_client', None))
        await self._emit("plugin_loaded", {"plugin": name})
        return loaded

    async def reload(self, name: str) -> LoadedPlugin:
        loaded = await self.loader.reload(name)
        loaded.context._init_runtime_hooks(sender=self.sender, sender_media=self.sender_media,
                                          bilibili_host=getattr(self, '_surface_bilibili_client', None))
        await self._emit("plugin_loaded", {"plugin": name, "reloaded": True})
        return loaded

    async def unload(self, name: str) -> None:
        await self.loader.unload(name)
        # Emitted after the loader has dropped it, so a handler cannot look the
        # plugin up and use a half-torn-down context.
        await self._emit("plugin_unloaded", {"plugin": name})

    async def _emit(self, event: str, payload: dict[str, Any]) -> None:
        await _dispatch_event(self.loader, event, payload)
