"""The plugin-facing API object (``ctx``).

Design rule
-----------
**A plugin receives a narrow, mediated object; it never receives the runtime, the
pipeline, the database session or an adapter.** Every path out of the plugin goes
through a method here, so this file is the complete list of things a plugin can do
through the sanctioned API. That is what makes the capability model auditable: if
it is not a method on ``PluginContext``, a plugin cannot do it *with permissions
granted by the host*.

The same object is handed to every hook, so ordering matters: capabilities are
checked at call time, not at registration time, because a plugin might register a
command while holding ``COMMAND`` but then attempt ``HTTP`` from inside the
handler — that second call is the one that must be refused.

Input hygiene
-------------
Everything a plugin passes *in* is validated here (argument shapes, lengths,
ids), and everything it hands *out* (messages, tool results) is validated on the
way out by :func:`soapbot.plugins.sandbox.scrub_plugin_output`. Validating in both
directions is not redundancy: inbound validation stops malformed data reaching
the host, outbound validation stops host data reaching a chat.
"""

from __future__ import annotations

import contextvars
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from soapbot.plugins.manifest import Capability
from soapbot.plugins.sandbox import (
    MAX_PLUGIN_MEDIA_BYTES,
    MAX_REPLY_CHARS,
    BilibiliClient,
    CapabilityGuard,
    EncryptedPluginStorage,
    PluginStorage,
    SafeHttpClient,
    StorageUnavailable,
    scrub_plugin_output,
    validate_command_name,
)
from soapbot.security.principal import Principal, Role

logger = logging.getLogger(__name__)

#: The caller of the plugin handler currently executing on this task.
#:
#: Set by :func:`bind_caller` in the host's dispatch paths, never by plugin code.
#: It is a ``ContextVar`` rather than an attribute so that two conversations being
#: handled concurrently on different tasks cannot see each other's identity — the
#: per-plugin context object is shared, but the caller is not.
#:
#: A plugin *can* call ``bind_caller`` itself (it is an ordinary import), which is
#: why this is a convenience/scoping mechanism and not the authorisation boundary:
#: ``CapabilityGuard.check`` is what actually decides. Pinning the scope here removes
#: the ability to *express* a cross-session read; the capability check removes the
#: ability to perform one without a grant. Both are needed, for different attacks.
_CURRENT_CALLER: contextvars.ContextVar[CallerContext | None] = contextvars.ContextVar(
    "soapbot_plugin_caller", default=None
)


@contextmanager
def bind_caller(caller: CallerContext):
    """Host-side: make ``caller`` the identity for ``ctx.memory`` / ``ctx.session``.

    Used as ``with bind_caller(caller): await handler(...)`` in every dispatch path.
    The token is always reset, including on exception, so a failed handler cannot
    leave its caller bound for the next invocation on the same task.
    """
    token = _CURRENT_CALLER.set(caller)
    try:
        yield
    finally:
        _CURRENT_CALLER.reset(token)

#: ``MAX_REPLY_CHARS`` is imported from ``sandbox`` (see the import block): the reply
#: ceiling is enforced on both the in-process and the isolated send path, so it is
#: defined once, next to :func:`scrub_plugin_output`, and re-exported here because
#: this module has long been its documented home.


MAX_ARGS = 16
MAX_ARG_CHARS = 200


@dataclass(slots=True)
class CallerContext:
    """The narrow view of the caller a plugin is allowed to see.

    Deliberately *not* the raw event: an event carries the adapter, the raw
    protocol payload and other groups' routing data. A plugin gets identity, role
    and scope — enough to be useful, not enough to pivot into another session.
    """

    user_id: str
    display_name: str
    role: str
    session_key: str
    scene: str
    group_id: str = ""
    is_privileged: bool = False

    @classmethod
    def from_principal(cls, principal: Principal | None, session_key: str = "") -> CallerContext:
        if principal is None:
            return CallerContext(
                user_id="", display_name="", role="anonymous", session_key=session_key, scene=""
            )
        return CallerContext(
            user_id=principal.user_id,
            display_name=principal.display_name,
            role=str(principal.role),
            session_key=session_key or principal.session_key,
            scene=principal.scene,
            group_id=principal.group_id,
            is_privileged=principal.is_privileged,
        )

    def at_least(self, role: Role) -> bool:
        """Role comparison a plugin may use, based on the *host's* resolution.

        The plugin never decides a role; it asks the host to compare the role the
        host already resolved. A plugin therefore cannot promote anyone.
        """
        try:
            return Role(self.role).rank >= role.rank
        except ValueError:
            return False


@dataclass(slots=True)
class PluginResult:
    """What a hook returns. Kept explicit so the host controls delivery."""

    reply: str = ""
    """Text to send back to the caller's session. Scrubbed by the host."""

    halt: bool = False
    """Stop the pipeline (the host still applies delivery rules)."""

    extras: dict[str, Any] = field(default_factory=dict)


class PluginRecordSanitiser(logging.Filter):
    """Rewrite one ``ctx.log`` record in place: secrets masked, controls escaped.

    Runs on the plugin's logger only. ``record.getMessage()`` is the *formatted* text,
    which is where an ``args``-passed token would otherwise hide from a format-string
    rewrite; storing the formatted text and clearing ``args`` is the documented way to
    change a record's message from a filter.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        from soapbot.security.audit import _redact_detail

        record.msg = _redact_detail(record.getMessage())
        record.args = None
        return True


def _validated_tool_parameters(parameters: Any) -> dict[str, Any]:
    """A tool's JSON schema, bounded so one plugin cannot bloat every model request.

    Applied on both the in-process and the isolated path: the schema is sent to the
    model verbatim, and an unbounded (or non-JSON) one is a cost/DoS surface either
    way. Raises ``ValueError``; the caller decides whether to fail the registration
    (in-process author error) or skip one tool from a worker frame.
    """
    if parameters is None:
        return {"type": "object", "properties": {}}
    if not isinstance(parameters, dict):
        raise ValueError("tool parameters must be a JSON object")
    resolved = parameters or {"type": "object", "properties": {}}
    try:
        # ``allow_nan=False``: NaN/Infinity are Python-only literals, not JSON; one
        # passed to a model API makes the whole request fail.
        encoded = json.dumps(
            resolved, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("tool parameters must be JSON-serialisable") from exc
    if len(encoded.encode("utf-8")) > 8192:
        raise ValueError("tool parameters exceed 8 KiB")
    return resolved


class PluginContext:
    """The host API handed to a plugin instance.

    One instance per (plugin, invocation) pair would be safest, but plugins
    legitimately need to register commands at load time. So the object is per
    plugin and immutable in its identity fields; all mutable per-invocation state
    arrives as arguments to the call that needs it.
    """

    def __init__(
        self,
        *,
        plugin: str,
        guard: CapabilityGuard,
        logger_: logging.Logger | None = None,
        http_client_factory: Callable[[CapabilityGuard], SafeHttpClient] | None = None,
        bilibili_cookie_provider: Callable[[], str] | None = None,
        storage_backend: dict[str, dict[str, Any]] | None = None,
        crypto=None,
        audit=None,
        session_ledger=None,
        memory=None,
        kb=None,
    ) -> None:
        self.plugin = plugin
        self._guard = guard
        self.log = logger_ or logging.getLogger(f"soapbot.plugin.{plugin}")
        # ctx.log is a plain stdlib logger the plugin calls with whatever it likes
        # (S-PLUG-11). A filter rewrites the *formatted* record — masking credential
        # shapes and turning control characters into escapes — before any handler
        # renders it, so a newline in a message cannot forge a second log line and a
        # token cannot reach the file. Applied here rather than on a handler so the
        # host's own loggers are untouched.
        self.log.addFilter(PluginRecordSanitiser())
        self._commands: dict[str, dict[str, Any]] = {}
        self._tools: dict[str, dict[str, Any]] = {}
        self._message_hooks: list[Callable[..., Awaitable[Any]]] = []
        self._notice_hooks: list[Callable[..., Awaitable[Any]]] = []
        #: Named events, keyed by event name. Declared in ``plugins/events.py`` so the
        #: writable/read-only distinction is data, not a convention.
        self._event_handlers: dict[str, list[Callable[..., Awaitable[Any]]]] = {}
        self._cron_jobs: list[dict[str, Any]] = []
        # Only this plugin's slice of the shared store — never the outer mapping.
        # Passing the whole mapping (as before) made every other plugin's secrets
        # readable via one attribute access; see sandbox.PluginStorage.__init__.
        backend = storage_backend if storage_backend is not None else {}
        self._storage_backend = backend.setdefault(plugin, {})
        self._crypto = crypto
        self._audit = audit
        self._http_factory = http_client_factory or SafeHttpClient
        #: Host-injected cookie source for the ``bilibili`` surface. ``None`` falls
        #: back to the lazy settings read below; tests inject a callable so no test
        #: ever needs a real credential in the environment.
        self._bilibili_cookie_provider = bilibili_cookie_provider
        # The set of sessions this plugin may send to is owned by the HOST, not by
        # this object. Keeping it here as a plain set let a plugin call
        # ``ctx._observed_sessions.add("onebot11:group:<any>")`` and then broadcast
        # anywhere — reproduced during the isolation review. The ledger is a host
        # object the plugin has no handle on.
        from soapbot.plugins.isolation import NullLedger

        # Deliberately a *null* ledger by default, not a real one. The host installs
        # a real ledger through ``_bind_sessions`` from dispatch, which the plugin
        # cannot call meaningfully. If a real ledger were exposed here as an
        # attribute, a plugin could call ``ctx._session_ledger.record(...)`` itself —
        # the same escalation as mutating the old plain set, merely one indirection
        # further away (that variant was reproduced during review).
        self._session_ledger = session_ledger or NullLedger()
        self._sender = None
        self._sender_media = None
        # Backing stores for the Wave 3 surfaces. ``None`` means "this host has no
        # memory configured", which the APIs report through ``.available`` rather
        # than by raising — but authorisation is still enforced per call, so an
        # absent store never becomes a way to bypass the capability check.
        self._memory_store = memory
        self._kb_store = kb

    # ------------------------------------------------------------- registration
    def command(
        self,
        name: str,
        *,
        description: str = "",
        min_role: Role = Role.MEMBER,
        usage: str = "",
    ) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
        """Register a slash command.

        ``min_role`` is *additional* to the ``COMMAND`` capability: a plugin may
        declare a command that only admins can trigger. The stricter of the two
        wins at dispatch time (host-side check), so a plugin cannot lower a core
        requirement by declaring ``min_role=MEMBER`` on something sensitive — the
        host re-checks the caller's role itself.
        """
        self._guard.check(Capability.COMMAND, detail=f"register {name}")
        safe = validate_command_name(name)
        if safe in self._commands:
            raise ValueError(f"command {safe!r} already registered by this plugin")

        def decorator(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            if not callable(fn):
                raise TypeError("command handler must be callable")
            self._commands[safe] = {
                "handler": fn,
                "description": str(description)[:200],
                "min_role": min_role,
                "usage": str(usage)[:100],
                "plugin": self.plugin,
            }
            return fn

        return decorator

    def register_proxied_command(
        self, name: str, *, worker, plugin: str, spec: dict | None = None
    ) -> None:
        """Record a command implemented inside an isolated worker process.

        Called by the **loader**, not by the plugin: the worker announced the name
        over the pipe, and the host decides whether that name is acceptable. Going
        through the same ``validate_command_name`` and capability check as
        :meth:`command` is what keeps the reserved-name guard effective — if worker
        commands bypassed it, a plugin could ship ``/forget`` and shadow a core
        command the moment it was loaded in isolated mode.

        The handler stored here is a *forwarder*. Nothing in this closure is plugin
        code; it is host code that sends the name and args to the worker.
        """
        self._guard.check(Capability.COMMAND, detail=f"register proxied {name}")
        safe = validate_command_name(name)
        if safe in self._commands:
            raise ValueError(f"command {safe!r} already registered by this plugin")

        async def _forward(caller, args):
            return await worker.invoke(safe, caller=caller, args=list(args or []))

        # ``min_role`` must come from the plugin's declaration, not a default. The
        # measured bug: hardcoding ``Role.MEMBER`` here made an admin-only command
        # available to every member as soon as the plugin ran isolated — a silent
        # privilege *downgrade* of the command's protection, introduced purely by the
        # deployment mode. Unknown role strings fall back to ADMIN rather than MEMBER:
        # if a plugin names a role this host does not know, the safe reading is "at
        # least as strict as an admin command", not "everyone".
        meta = spec or {}
        declared = str(meta.get("min_role") or "").strip().lower()
        if not declared:
            min_role = Role.MEMBER
        else:
            try:
                min_role = Role(declared)
            except ValueError:
                logger.warning(
                    "plugin %s command %s declared unknown role %r; requiring admin",
                    plugin,
                    safe,
                    declared,
                )
                min_role = Role.ADMIN

        self._commands[safe] = {
            "handler": _forward,
            # Same caps as the in-process ``command()`` decorator: the spec arrives in
            # a worker's ready frame (up to 4 MiB), and an untruncated description
            # lands in every command listing the panel renders.
            "description": str(meta.get("description") or "")[:200],
            "min_role": min_role,
            "usage": str(meta.get("usage") or "")[:100],
            "plugin": plugin,
            "proxied": True,
        }

    def register_proxied_tool(
        self, name: str, *, worker, plugin: str, spec: dict | None = None
    ) -> None:
        """Record a tool implemented inside an isolated worker process.

        The worker announces tools through the same ``commands`` frame as ordinary
        commands, tagged ``kind: "tool"``. Before this method existed the host
        registered *every* announced name as a command, so an isolated plugin's
        tools became slash commands — reachable by typing ``/<tool-name>`` and
        invisible to the model, which is the exact opposite of their purpose.

        The forwarder is host code: it sends the name and a dict of arguments to
        the worker, and the worker's ``_invoke`` path calls the handler. No plugin
        code runs in this process even when a tool is called.
        """
        self._guard.check(Capability.TOOL, detail=f"register proxied tool {name}")
        safe = validate_command_name(name)
        if safe in self._tools:
            raise ValueError(f"tool {safe!r} already registered by this plugin")
        # A name that is both a command and a tool would resolve to one of them by
        # accident of iteration order. Refusing is the only unambiguous reading.
        if safe in self._commands:
            raise ValueError(
                f"{safe!r} is registered as a command and a tool by this plugin"
            )

        async def _forward(caller, arguments):
            return await worker.invoke(safe, caller=caller, args=[arguments or {}])

        meta = spec or {}
        declared = str(meta.get("min_role") or "").strip().lower()
        if not declared:
            min_role = Role.MEMBER
        else:
            try:
                min_role = Role(declared)
            except ValueError:
                logger.warning(
                    "plugin %s tool %s declared unknown role %r; requiring admin",
                    plugin,
                    safe,
                    declared,
                )
                min_role = Role.ADMIN

        parameters = meta.get("parameters") or {"type": "object", "properties": {}}
        # The ready frame may be up to 4 MiB; parameters go into every model request
        # verbatim. Refuse this one tool with a warning instead of raising: the same
        # frame carries the worker's other commands/tools, and one over-cap schema must
        # not wipe the whole registration.
        try:
            parameters = _validated_tool_parameters(parameters)
        except ValueError as exc:
            logger.warning("plugin %s tool %s parameters refused: %s", plugin, safe, exc)
            return
        self._tools[safe] = {
            "handler": _forward,
            # Same cap as the in-process ``tool()`` decorator: an isolated worker's
            # description would otherwise reach every model request in full.
            "description": str(meta.get("description") or "")[:300],
            "parameters": parameters,
            "min_role": min_role,
            "plugin": plugin,
            "proxied": True,
        }

    def on_message(
        self, fn: Callable[..., Awaitable[Any]]
    ) -> Callable[..., Awaitable[Any]]:
        """Observe messages. Observation only — cannot alter or block them."""
        self._guard.check(Capability.MESSAGE, detail="register on_message")
        if not callable(fn):
            raise TypeError("handler must be callable")
        self._message_hooks.append(fn)
        return fn

    def on_notice(
        self, fn: Callable[..., Awaitable[Any]]
    ) -> Callable[..., Awaitable[Any]]:
        self._guard.check(Capability.NOTICE, detail="register on_notice")
        if not callable(fn):
            raise TypeError("handler must be callable")
        self._notice_hooks.append(fn)
        return fn

    def on(self, event: str, fn: Callable[..., Awaitable[Any]] | None = None) -> Any:
        """Register a handler for a named event.

        Usable as ``@ctx.on("tool_after")`` or ``ctx.on("tool_after", handler)``.
        Writable events require ``SEND``: being able to rewrite a reply is being able
        to put words in the bot's mouth, so it must not be reachable through the
        weaker observation capability.
        """
        from soapbot.plugins.events import EVENTS

        spec = EVENTS.get(event)
        if spec is None:
            raise ValueError(f"unknown plugin event {event!r}")
        capability = Capability.SEND if spec.writable else Capability.MESSAGE
        self._guard.check(capability, detail=f"on {event}")

        def decorator(
            handler: Callable[..., Awaitable[Any]],
        ) -> Callable[..., Awaitable[Any]]:
            if not callable(handler):
                raise TypeError("handler must be callable")
            self._event_handlers.setdefault(event, []).append(handler)
            return handler

        return decorator(fn) if fn is not None else decorator

    def tool(
        self,
        name: str,
        *,
        description: str = "",
        parameters: dict[str, Any] | None = None,
        min_role: Role = Role.MEMBER,
    ) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
        """Expose a function-calling tool to the model.

        Tools are the most dangerous plugin surface: the *model* chooses when to
        call them, driven by text an attacker controls. Consequently:

        * the tool name is validated like a command name,
        * ``min_role`` defaults to MEMBER and is re-checked host-side,
        * every invocation is audited with the calling plugin,
        * a tool must return a string (or JSON-able value) that the host scrubs.
        """
        self._guard.check(Capability.TOOL, detail=f"register tool {name}")
        safe = validate_command_name(name)
        if safe in self._tools:
            raise ValueError(f"tool {safe!r} already registered by this plugin")
        resolved_parameters = _validated_tool_parameters(parameters)

        def decorator(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            if not callable(fn):
                raise TypeError("tool handler must be callable")
            self._tools[safe] = {
                "handler": fn,
                "description": str(description)[:300],
                "parameters": resolved_parameters,
                "min_role": min_role,
                "plugin": self.plugin,
            }
            return fn

        return decorator

    def cron(self, expr: str, *, name: str = "") -> Callable[[Callable[..., Awaitable[Any]]], Any]:
        """Register a periodic job. ``expr`` is a cron string, validated host-side."""
        self._guard.check(Capability.CRON, detail=f"cron {expr!r}")
        from croniter import croniter

        if not croniter.is_valid(expr):
            raise ValueError(f"invalid cron expression {expr!r}")
        try:
            # Syntax is not enough: "0 0 30 2 *" is valid and has no occurrence.
            croniter(expr).get_next()
        except ValueError as exc:
            raise ValueError(f"cron expression {expr!r} has no next run") from exc

        def decorator(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            self._cron_jobs.append(
                {"expr": expr, "handler": fn, "name": name or fn.__name__, "plugin": self.plugin}
            )
            return fn

        return decorator

    # ------------------------------------------------------------------ services
    @property
    def storage(self) -> PluginStorage:
        """Key-value storage, namespaced to this plugin, encrypted at rest.

        Raises when there is no crypto box. The previous version fell back to the
        plaintext ``PluginStorage`` here, which is the one fallback that must not
        exist: from the plugin's side the two are indistinguishable, so a deployment
        with a missing master key kept accepting API tokens into a database that any
        dump, backup or ``git add data/`` would hand over in the clear. Refusing is
        visible immediately; writing plaintext is visible only after the incident.
        """
        self._guard.check(Capability.STORAGE, detail="storage access")
        storage = self.storage_if_available()
        if storage is None:
            raise StorageUnavailable(
                "plugin storage is disabled: no master key is loaded. Set "
                "SOAPBOT_MASTER_KEY or let the bot create data/secret.key, then restart."
            )
        return storage

    def storage_if_available(self) -> PluginStorage | None:
        """The encrypted store, or ``None`` when no key material is loaded.

        Separate from ``storage`` because the isolated dispatch path has to pass
        *something* to the worker's router without raising during load: the raise
        belongs on the first actual write, where the plugin and the operator can both
        see which call failed.
        """
        if self._crypto is None:
            return None
        return EncryptedPluginStorage(self.plugin, self._storage_backend, self._crypto)

    @property
    def http(self) -> SafeHttpClient:
        """Outbound HTTP with SSRF defence, redirect refusal and size caps."""
        return self._http_factory(self._guard)

    @property
    def bilibili(self) -> BilibiliClient:
        """Logged-in Bilibili surface: the plugin picks a path, the host holds the cookie.

        See :class:`soapbot.plugins.sandbox.BilibiliClient` for why login state is a
        vetted surface rather than a header the plugin composes: the sandbox refuses
        credential headers from plugins, so the alternative was never "plugins hold
        the cookie safely" — it was "no login state at all".
        """
        provider = self._bilibili_cookie_provider or _default_bilibili_cookie
        return BilibiliClient(
            self._guard,
            cookie_provider=provider,
            host_client=getattr(self, "_bilibili_host_client", None),
        )

    async def bili_view(self, target: str) -> dict:
        """视频信息卡（batch14）：只发目标（BV/av/链接），只拿白名单字段。

        走宿主的 surface 路径而非 ``ctx.bili`` 的裸 ``get_json``：目标解析
        （b23.tv 只读 Location 头）、限流与字段白名单都在宿主侧完成，插件拿到的
        没有封面 URL 也没有播放地址。进程内与隔离 worker 走同一个 surface 分发。
        """
        result: dict = await self._surface_router().dispatch(
            "bilibili.view",
            {"kind": "view", "target": str(target)},
            self._require_caller("bili_view"),
        )
        return result

    async def bili_write(
        self,
        action: str,
        *,
        target: str = "",
        text: str = "",
        count: int = 1,
        on: bool = True,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict:
        """B 站写面：评论 / 动态 / 点赞 / 投币，以操作者自己的登录态执行。

        与 ``bili_view`` 同理走宿主 surface：能力门、宿主开关、``confirm``、每动词
        限流与每日硬上限都在宿主侧，插件同一份代码在进程内与隔离 worker 里都能用。
        ``dry_run=True`` 只回一份预览（动作、目标、字数、今日余量），不发请求也不
        计预算——插件应先预览、由操作者确认后再真正写。
        """
        result: dict = await self._surface_router().dispatch(
            "bilibili.write",
            {
                "action": str(action),
                "target": str(target or ""),
                "text": str(text or ""),
                "count": count,
                "on": bool(on),
                "confirm": bool(confirm),
                "dry_run": bool(dry_run),
            },
            self._require_caller("bili_write"),
        )
        return result

    async def send(self, text: str, *, session_key: str) -> None:
        """Send an unsolicited message to a session.

        ``session_key`` must be a session this plugin actually observed during the
        current process run. That allow-list is what stops a plugin from
        broadcasting to arbitrary groups: the host records the sessions a plugin
        has legitimately seen, and refuses the rest.

        Delivery itself is performed by the host through a registered callback, so
        the plugin never touches an adapter.
        """
        self._guard.check(Capability.SEND, detail=f"len={len(text or '')}")
        from soapbot.plugins.sandbox import _SESSION_KEY_RE

        # Shape check plus observed-session allow-list. The shape check is the
        # cheap first gate (it rejects injection attempts and control characters);
        # the allow-list is what actually bounds *reach*. Both are needed: the
        # shape alone still permits any well-formed group id, and the allow-list
        # alone would happily accept a malformed key the host happened to observe.
        if not isinstance(session_key, str) or not _SESSION_KEY_RE.match(session_key):
            raise ValueError(
                "invalid session_key; expected 'adapter:scene:target' "
                "(e.g. onebot11:group:123456)"
            )
        # Ask the host's ledger. The plugin has no handle on it, so it cannot add
        # a target to the allow-list the way it could when the set lived here.
        if not self._session_ledger.permits(self.plugin, session_key):
            raise PermissionError(
                "plugin may only send to sessions the host recorded for it"
            )
        clean = scrub_plugin_output(text, max_chars=MAX_REPLY_CHARS)
        if not clean.strip():
            return
        if self._sender is None:
            raise RuntimeError("no sender registered; host did not enable sending")
        await self._sender(session_key, clean)

    async def send_media(
        self, *, session_key: str, image_b64: str, caption: str = ""
    ) -> None:
        """Send one image (sticker, photo) to an observed session.

        Same ledger discipline as :meth:`send` — the host refuses any session the
        plugin was not invoked from — plus a decoded-size cap. ``caption`` is plain
        text (sanitised like any plugin text); the image travels as base64 and is
        decoded host-side, so the plugin never touches an upload API.
        """
        import base64
        import binascii

        self._guard.check(Capability.SEND_MEDIA, detail=f"len={len(image_b64 or '')}")
        from soapbot.plugins.sandbox import _SESSION_KEY_RE

        if not isinstance(session_key, str) or not _SESSION_KEY_RE.match(session_key):
            raise ValueError(
                "invalid session_key; expected 'adapter:scene:target' "
                "(e.g. onebot11:group:123456)"
            )
        if not self._session_ledger.permits(self.plugin, session_key):
            raise PermissionError(
                "plugin may only send to sessions the host recorded for it"
            )
        try:
            decoded = base64.b64decode(image_b64 or "", validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("image_b64 is not valid base64") from exc
        if len(decoded) > MAX_PLUGIN_MEDIA_BYTES:
            raise ValueError(
                f"image exceeds the {MAX_PLUGIN_MEDIA_BYTES // (1024 * 1024)} MiB cap "
                f"({len(decoded)} bytes)"
            )
        if self._sender_media is None:
            raise RuntimeError("no media sender registered; host did not enable sending")
        caption_clean = scrub_plugin_output(caption, max_chars=MAX_REPLY_CHARS)
        await self._sender_media(session_key, image_b64, caption_clean)

    def _surface_router(self):
        """One router for every host-owned surface this context exposes.

        Returning an unannotated object here would push `Any` into four public
        methods; keeping the dispatch result in a locally typed variable instead
        makes the `dict` return type honest without a `type: ignore`.
        """
        from soapbot.plugins.surfaces import SurfaceRouter

        return SurfaceRouter(
            guard=self._guard,
            plugin=self.plugin,
            audit=self._audit,
            # Same factory ``ctx.http`` uses; surfaces that need HTTP (qzone/bili
            # view do not, but a router built here should be usable for any approved
            # surface) get a client with this plugin's guard instead of None.
            http_client=self._http_factory(self._guard),
            # The bilibili faces need the *host's* login state and L2 client; without
            # them a plugin holding the capability could never use it in-process.
            bilibili_cookie_provider=getattr(self, "_bilibili_cookie_provider", None),
            bilibili_host_client=getattr(self, "_bilibili_host_client", None),
            bilibili_writer=self._bilibili_write_face(),
        )

    def _bilibili_write_face(self):
        """One writer per plugin context, so its interval and hourly windows stick.

        The router is rebuilt per call (it is cheap and stateless); the writer is
        not, because its in-memory rate state is the guardrail itself. The daily
        ledger is on disk, so a restart does not refill it either.
        """
        writer = getattr(self, "_bilibili_writer_instance", None)
        if writer is None:
            from soapbot.bilibili.write import BilibiliWriter, WriteLedger
            from soapbot.config import settings

            data_dir = getattr(settings, "data_dir", None)
            writer = BilibiliWriter(
                cookie_provider=(
                    getattr(self, "_bilibili_cookie_provider", None)
                    or _default_bilibili_cookie
                ),
                ledger=WriteLedger(
                    (data_dir / "bilibili-write.json") if data_dir else None
                ),
            )
            self._bilibili_writer_instance = writer
        return writer

    async def qzone_read(self, action: str, params: dict | None = None) -> dict:
        """Read 空间/说说 through the host's vetted protocol gateway."""
        result: dict = await self._surface_router().dispatch(
            "qzone.read",
            {"action": action, "params": params or {}},
            self._require_caller("qzone_read"),
        )
        return result

    async def qzone_write(self, text: str, *, confirm: bool = False) -> dict:
        """Post a 说说. ``confirm`` must be passed again at the call site."""
        result: dict = await self._surface_router().dispatch(
            "qzone.write",
            {"action": "send_qzone_post", "params": {"text": text, "confirm": confirm}},
            self._require_caller("qzone_write"),
        )
        return result

    async def browse_read(self, url: str) -> dict:
        """Read one public page under the host's browsing policy.

        Routed through ``SurfaceRouter`` rather than a second implementation: the
        allow-list, robots check, capability guard and audit are then identical for
        in-process and isolated plugins. The caller comes from the host's
        contextvar, not from an argument.
        """
        result: dict = await self._surface_router().dispatch(
            "browse.read", {"url": url}, self._require_caller("browse_read")
        )
        return result

    async def browse_propose(self, url: str, *, amount_minor: int | None = None) -> dict:
        """Propose a purchase from a public page, after the quota pre-check."""
        args: dict = {"url": url}
        if amount_minor is not None:
            args["amount_minor"] = amount_minor
        result: dict = await self._surface_router().dispatch(
            "browse.propose", args, self._require_caller("browse_propose")
        )
        return result

    async def observe_images(self) -> list[dict[str, str]]:
        """Take the image references of the message that just arrived, once.

        No session argument on purpose: ``_CURRENT_CALLER`` is the host's record of
        who is invoking this plugin, and an argument named ``session_key`` would let
        a plugin write down "read group B's picture" — the same scope escape the
        memory API refuses. Requires ``media_observe``, not merely ``message``.

        The returned URLs are short-lived and often signed. Store them in the
        plugin's own encrypted namespace immediately; do not pass them to
        ``ctx.log``, and do not expect a second call to return them.
        """
        self._guard.check(Capability.MEDIA_OBSERVE, detail="media observe")
        session_key = self._require_caller("observe_images").session_key
        from soapbot.plugins.media_inbox import MEDIA_INBOX

        return MEDIA_INBOX.take(session_key)

    async def screen_capture(self, frames: int = 1) -> dict[str, Any]:
        """Request a look at the dedicated machine's display (view only).

        Requires the ``screen`` capability; the host additionally re-checks the
        flag and the dedicated-machine declaration on every call. The tile never
        reaches plugin code — it is staged in the host inbox and enters the model
        context via ``ScreenFrameStage`` in the same pipeline run. The return value
        is a ref plus metadata (frame counts, byte size), enough for the plugin to
        know the capture happened and nothing about what was on screen.
        """
        result = await self._surface_router().dispatch(
            "screen.capture", {"frames": int(frames)}, self._require_caller("screen_capture")
        )
        return result

    async def control_act(
        self,
        action: str,
        *,
        x: int = 0,
        y: int = 0,
        text: str = "",
        key: str = "",
        delta: int = 0,
    ) -> dict[str, Any]:
        """Run one input action on the dedicated machine (phase 2).

        Requires the ``control`` capability, but the capability alone grants
        nothing: the host re-runs the full gate chain on every call (kill switch
        fresh-read → flag + hostname → the operator's time-boxed hold, which the
        plugin can neither see nor extend). The reply is metadata only — typed
        text comes back as its length, never its content, and never enters any
        log or audit record.
        """
        return await self._surface_router().dispatch(
            "control.act",
            {"action": str(action), "x": int(x), "y": int(y),
             "text": str(text), "key": str(key), "delta": int(delta)},
            self._require_caller("control_act"),
        )

    async def task_update(
        self,
        task_id: str,
        description: str = "",
        expected_within_hours: float = 0.0,
        done: bool = False,
        note: str = "",
    ) -> dict[str, Any]:
        """Declare or mark-done one long-running task (ops-handoff 吸收 2).

        Rows live in host-side state (``data/plugin-tasks.json``), keyed by
        ``(plugin, task_id)`` — the plugin name comes from the host-bound caller, so
        a plugin can only touch its own rows. The panel aggregates them and flags
        tasks past ``expected_within_hours`` without ``done_at`` as
        「未确认完成」——审批记录了「批了什么」，这里补上「真的做完了吗」的可见性。
        """
        return await self._surface_router().dispatch(
            "tasks.update",
            {
                "task_id": str(task_id),
                "description": str(description),
                "expected_within_hours": float(expected_within_hours or 0),
                "done": bool(done),
                "note": str(note),
            },
            self._require_caller("task_update"),
        )

    def _init_runtime_hooks(
        self, *, sender=None, sender_media=None, memory=None, kb=None, bilibili_host=None
    ) -> None:
        """Host-only wiring, called by the loader/manager after construction."""
        self._sender = sender
        self._sender_media = sender_media
        self._bilibili_host_client = bilibili_host
        if memory is not None:
            self._memory_store = memory
        if kb is not None:
            self._kb_store = kb

    # --------------------------------------------------- wave 3: memory surfaces
    #
    # These are *properties*, not methods, so a plugin writes the obvious thing:
    #
    #     hits = await ctx.memory.recall("cat")
    #     ctx.session.is_group
    #
    # The scope each call uses comes from ``_CURRENT_CALLER`` — a contextvar the
    # host sets for the duration of one handler invocation. Why a contextvar and
    # not a parameter or a field on this object:
    #
    # * A parameter is dangerously easy to fake: ``recall(q, scope=...)`` would let
    #   a plugin name any session key and read another group's memories. No such
    #   argument exists anywhere in this API, so the attack cannot be written down.
    # * A field would leak across conversations: one context object serves every
    #   call of one plugin, so storing "the current caller" on it hands group A's
    #   scope to group B as soon as two messages overlap. A contextvar is per-task.
    # * Capturing at ``setup`` time is wrong too — setup runs before any user
    #   exists, so whatever it captured would be stale forever.
    #
    # Outside an invocation (from setup, or a cron job with no session) these raise
    # a clear error instead of guessing. Failing loudly is the only correct answer
    # here: the alternative is a default scope, and a default scope is a leak.

    @property
    def memory(self):
        """``ctx.memory`` — read-only recall, scoped to the current caller."""
        from soapbot.plugins.memory_api import PluginMemoryAPI

        return PluginMemoryAPI(
            guard=self._guard,
            plugin=self.plugin,
            store=self._memory_store,
            session_key=self._require_caller("memory").session_key,
        )

    @property
    def kb(self):
        """``ctx.kb`` — knowledge-base search (global, operator-owned)."""
        from soapbot.plugins.memory_api import PluginKnowledgeAPI

        return PluginKnowledgeAPI(
            guard=self._guard, plugin=self.plugin, kb=self._kb_store
        )

    @property
    def session(self):
        """``ctx.session`` — immutable snapshot of the current conversation.

        Requires the ``session`` capability. Returns scalars only: identity, scene
        and group. Notably it does **not** return the principal's permission set, so
        a plugin cannot enumerate what the current caller is allowed to do.
        """
        from soapbot.plugins.memory_api import build_session_view

        self._guard.check(Capability.SESSION, detail="session view")
        return build_session_view(self._require_caller("session"))

    @staticmethod
    def _require_caller(surface: str) -> CallerContext:
        caller = _CURRENT_CALLER.get()
        if caller is None:
            raise RuntimeError(
                f"ctx.{surface} was used outside a plugin invocation; it is only "
                "valid inside a command/hook handler, where the host has already "
                "established who is asking"
            )
        return caller

    def remember_session(self, session_key: str) -> None:
        """Host hook: record that this plugin was invoked for ``session_key``.

        Requires the host authority token, so a plugin cannot call this to widen its
        own reach — it is exactly the call that extends the allow-list, which makes
        it exactly the call that must not be plugin-callable.
        """
        from soapbot.plugins.isolation import HOST_AUTHORITY

        if session_key and self.plugin:
            try:
                self._session_ledger.record(
                    self.plugin, session_key, authority=HOST_AUTHORITY
                )
            except PermissionError:
                # A NullLedger never raises; a real one only raises without the
                # token, which cannot happen here. Swallow defensively so a ledger
                # swap cannot break dispatch.
                logger.warning("session ledger refused host write plugin=%s", self.plugin)

    # -------------------------------------------------------------- introspection
    @property
    def commands(self) -> dict[str, dict[str, Any]]:
        return dict(self._commands)

    @property
    def tools(self) -> dict[str, dict[str, Any]]:
        return dict(self._tools)

    @property
    def cron_jobs(self) -> list[dict[str, Any]]:
        return list(self._cron_jobs)

    def exported_api(self) -> dict[str, Any]:
        """Everything this plugin registered, for the WebUI and for teardown."""
        return {
            "plugin": self.plugin,
            "commands": sorted(self._commands),
            "tools": sorted(self._tools),
            "cron_jobs": [j["name"] for j in self._cron_jobs],
            "has_message_hook": bool(self._message_hooks),
            "has_notice_hook": bool(self._notice_hooks),
            "events": sorted(self._event_handlers),
        }


def _default_bilibili_cookie() -> str:
    """Read the login cookie from settings at call time.

    Lazy like ``api.chat.surfaces()``: a test (or a future reload path) flips the
    setting without re-importing the module, and a process that never uses the
    surface never touches the value. Returning ``""`` lets the client raise its
    own, more specific "not configured" error instead of a bare KeyError here.
    """
    from soapbot.config import settings

    value = getattr(settings, "bili_cookie", None)
    if value is None:
        return ""
    return value.get_secret_value() if hasattr(value, "get_secret_value") else str(value)


def validate_args(args: Any) -> list[str]:
    """Validate command arguments from any source.

    A plugin command receives arguments that ultimately came from a chat message.
    Caps on count and length stop a single message from forcing a plugin into
    pathological work, and the type check stops a non-list sneaking through a
    caller that forgot to normalise.
    """
    if args is None:
        return []
    if isinstance(args, str):
        args = args.split()
    if not isinstance(args, list | tuple):
        raise ValueError("args must be a list or string")
    if len(args) > MAX_ARGS:
        raise ValueError(f"too many arguments (max {MAX_ARGS})")
    out: list[str] = []
    for item in args:
        text = str(item)
        if len(text) > MAX_ARG_CHARS:
            text = text[:MAX_ARG_CHARS]
        out.append(text)
    return out
