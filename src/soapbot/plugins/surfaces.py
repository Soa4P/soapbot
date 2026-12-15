"""Host-side dispatcher for worker callbacks — the single authorization point.

Every privileged thing a plugin process asks for arrives here as
``(surface, args, caller)``. This module is the **only** place that decides whether
the request is allowed, and it is deliberately the only place: a second decision
point would be a second thing to keep in sync, and the isolation review already
showed what a stale second check looks like (a capability declared but never
enforced).

Why this is stronger than the in-process check
----------------------------------------------
In-process, ``CapabilityGuard`` lives in the same interpreter as the plugin. Sealing
it (review I1) stops the naive ``ctx._guard.grant = ...``, but ``object.__setattr__``
still reaches it. That is not a flaw in the seal — it is the boundary being in the
wrong place.

Here the guard is in the parent process. The plugin cannot see it, cannot import it,
cannot patch it. The worst a hostile plugin can do is *ask*, and every ask is
re-checked against a grant object that lives in an address space it has no access to.

Scope handling is the other half. ``_FORBIDDEN_ARG_KEYS`` in ``supervisor.py``
rejects any attempt by the child to supply ``scope``/``session_key``, and this module
then derives the scope from the caller the host itself resolved. So:

    child asks:   memory.recall {"query": "cat", "scope": "group:999"}   -> refused
    child asks:   memory.recall {"query": "cat"}                         -> scoped to caller

Refusing rather than ignoring is intentional. Silently dropping ``scope`` would let
the plugin believe it had crossed the boundary and act on an empty result; a refusal
is visible in the audit trail and unambiguous in the plugin's own logs.

Auditing
--------
Denials are recorded with the **plugin name and the surface**, never the arguments
(arguments contain user text and possibly credentials). An operator reading the audit
log wants to know "plugin X tried to send to an unobserved group", not the message
body.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import time
from typing import TYPE_CHECKING, Any

from soapbot.plugins.manifest import Capability
from soapbot.plugins.memory_api import (
    PluginKnowledgeAPI,
    PluginMemoryAPI,
    build_session_view,
)
from soapbot.plugins.sandbox import (
    MAX_REPLY_CHARS,
    CapabilityDeniedError,
    CapabilityGuard,
    SafeHttpClient,
    StorageUnavailable,
    scrub_plugin_output,
)
from soapbot.security.audit import _redact_detail as redact_log
from soapbot.security.ratelimit import SlidingWindowLimiter

if TYPE_CHECKING:
    from soapbot.plugins.tasks import PluginTaskStore

logger = logging.getLogger(__name__)

#: A rolling one-minute budget for ``log.write``. The surface is not privileged, but
#: an unbounded writer is a log-flooding primitive: it can bury a denial from another
#: plugin in noise, which is a way of hiding an unauthorised action.
LOG_WRITES_PER_MINUTE = 60

#: ``tasks.update`` budget. Each accepted write ends in fsync + atomic replace of the
#: whole registry, so the cost per call is disk, not memory. 30 per minute is far more
#: than the honest use (declare a task, mark it done) and far too slow to fill a disk.
_TASK_WRITES = SlidingWindowLimiter(limit=30, window_seconds=60.0)

#: Rows one plugin may hold. Old rows are read by the operator, so they are not
#: auto-deleted; the cap is what keeps "declare a new task id every second" from
#: turning into unbounded growth.
MAX_TASKS_PER_PLUGIN = 200

#: Serialises the read-modify-write of the single registry object. The write itself runs
#: in a thread (see ``_task_update``), and two threads sharing one in-memory dict would
#: otherwise be able to lose one of the two records.
_TASK_WRITE_LOCK = asyncio.Lock()


class UnknownSurfaceError(CapabilityDeniedError):
    """A callback named a surface the host does not implement."""

    def __init__(self, plugin: str, surface: str) -> None:
        self.surface = surface
        super().__init__(plugin, None, f"surface not available: {surface}")


class SurfaceRouter:
    """Translates a worker's callback into an authorised host operation.

    Constructed by the host with everything a surface might need. Workers never see
    this object; they only see the results of its decisions.
    """

    def __init__(
        self,
        *,
        guard: CapabilityGuard,
        plugin: str,
        memory=None,
        kb=None,
        sender=None,
        ledger=None,
        audit=None,
        http_client=None,
        storage=None,
        bilibili_cookie_provider=None,
        bilibili_client_factory=None,
        bilibili_host_client=None,
        bilibili_writer=None,
        sender_media=None,
        qzone=None,
    ) -> None:
        self._guard = guard
        self._plugin = plugin
        self._memory = memory
        self._kb = kb
        self._sender = sender
        self._ledger = ledger
        self._audit = audit
        self._http = http_client
        self._storage = storage
        self._bilibili_cookie_provider = bilibili_cookie_provider
        self._bilibili_client_factory = bilibili_client_factory
        self._bilibili_host_client = bilibili_host_client
        #: The write verbs (comment / dynamic / like / coin). Built lazily so a host
        #: with the write surface switched off never opens a client for it — and so a
        #: test can inject a writer whose ledger and transport it owns.
        self._bilibili_writer = bilibili_writer
        self._sender_media = sender_media
        from soapbot.qzone import QzoneGateway

        self._qzone = qzone or QzoneGateway()
        self._log_writes: list[float] = []

    def _audit_denied(self, surface: str, reason: str) -> None:
        if self._audit is None:
            logger.warning(
                "plugin surface denied plugin=%s surface=%s reason=%s",
                self._plugin,
                surface,
                reason,
            )
            return
        self._audit.record(
            kind="plugin",
            action=f"surface:{surface}",
            outcome="deny",
            detail=f"plugin={self._plugin} {reason}",
            plugin=self._plugin,
        )

    async def dispatch(self, surface: str, args: dict[str, Any], caller) -> Any:
        """Authorise and execute one callback. Raises on any denial.

        The caller is the identity the **host** recorded for this invocation. It is
        passed in by the worker's read loop, which took it from the ``invoke`` frame
        the host itself sent — so there is no path where the plugin supplies it.
        """
        handler = _SURFACE_TABLE.get(surface)
        if handler is None:
            # Supervisor already checked ALLOWED_SURFACES, so reaching here means the
            # two lists disagree — a programming error worth surfacing loudly.
            self._audit_denied(surface, "unknown surface")
            raise UnknownSurfaceError(self._plugin, surface)
        try:
            return await handler(self, args, caller)
        except CapabilityDeniedError as exc:
            self._audit_denied(surface, str(exc) or "denied")
            raise

    # ------------------------------------------------------------- surfaces
    async def _memory_recall(self, args: dict[str, Any], caller) -> Any:
        api = PluginMemoryAPI(
            guard=self._guard,
            plugin=self._plugin,
            store=self._memory,
            session_key=caller.session_key,
        )
        hits = await api.recall(
            str(args.get("query") or ""), limit=_as_int(args.get("limit"), 5)
        )
        return [h.to_dict() for h in hits]

    async def _memory_about_me(self, args: dict[str, Any], caller) -> Any:
        api = PluginMemoryAPI(
            guard=self._guard,
            plugin=self._plugin,
            store=self._memory,
            session_key=caller.session_key,
        )
        hits = await api.about_me(limit=_as_int(args.get("limit"), 5))
        return [h.to_dict() for h in hits]

    async def _kb_search(self, args: dict[str, Any], caller) -> Any:
        api = PluginKnowledgeAPI(guard=self._guard, plugin=self._plugin, kb=self._kb)
        hits = await api.search(
            str(args.get("query") or ""), limit=_as_int(args.get("limit"), 3)
        )
        return [h.to_dict() for h in hits]

    async def _kb_list(self, args: dict[str, Any], caller) -> Any:
        api = PluginKnowledgeAPI(guard=self._guard, plugin=self._plugin, kb=self._kb)
        return await api.list_documents()

    async def _session_view(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.SESSION, detail="session view")
        view = build_session_view(caller)
        # ``to_dict`` rather than ``asdict`` so the shape is explicit: adding a field
        # to SessionView must not silently start crossing the process boundary.
        # ``warmth`` is here on purpose — a host-computed scalar the auto-chat plugin
        # reads to decide whether a conversation is warm enough to open on its own.
        return {
            "session_key": view.session_key,
            "scene": view.scene,
            "group_id": view.group_id,
            "user_id": view.user_id,
            "display_name": view.display_name,
            "is_group": view.is_group,
            "warmth": view.warmth,
        }

    async def _send(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.SEND, detail="send")
        target = str(args.get("session_key") or "")
        text = str(args.get("text") or "")
        if self._ledger is None or not self._ledger.permits(self._plugin, target):
            # The plugin asked for a session it was never invoked from. This is the
            # I3 defect's exact shape: a plugin messaging a group it has no business
            # in. The check is here, in the parent, against a host-owned ledger.
            self._audit_denied("send.message", "target session not observed")
            raise PermissionError("session not authorised for this plugin")
        if self._sender is None:
            raise RuntimeError("host has no sender installed")
        # S-PLUG-01: the isolated path used to forward raw text while the in-process
        # ``PluginContext.send`` scrubbed it. Two paths, one capability — the weaker
        # one decides the guarantee. Same helper, same cap, both modes.
        clean = scrub_plugin_output(text, max_chars=MAX_REPLY_CHARS)
        if not clean.strip():
            return True
        await self._sender(target, clean)
        return True

    async def _send_media(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.SEND_MEDIA, detail="send_media")
        target = str(args.get("session_key") or "")
        image_b64 = str(args.get("image_b64") or "")
        caption = str(args.get("caption") or "")
        if self._ledger is None or not self._ledger.permits(self._plugin, target):
            self._audit_denied("send_media.request", "target session not observed")
            raise PermissionError("session not authorised for this plugin")
        # Decode-and-cap lives HERE, not only in the in-process context: for isolated
        # plugins this router is the boundary, and a cap that exists on one path only
        # is a cap the default path does not have. Payload validation runs before the
        # sender check, so the error a hostile payload sees says nothing about whether
        # the host happens to have media delivery installed.
        import base64 as _base64
        import binascii as _binascii

        from soapbot.plugins.sandbox import MAX_PLUGIN_MEDIA_BYTES

        try:
            decoded = _base64.b64decode(image_b64, validate=True)
        except (_binascii.Error, ValueError) as exc:
            raise ValueError("image_b64 is not valid base64") from exc
        if len(decoded) > MAX_PLUGIN_MEDIA_BYTES:
            raise ValueError(
                f"image exceeds the {MAX_PLUGIN_MEDIA_BYTES // (1024 * 1024)} MiB cap "
                f"({len(decoded)} bytes)"
            )
        if self._sender_media is None:
            raise RuntimeError("host has no media sender installed")
        # S-PLUG-01 also covered captions: the in-process path scrubs them, so the
        # isolated path must too.
        caption = scrub_plugin_output(caption, max_chars=2000)
        # Audit carries sizes only; image bytes never enter a log line.
        if self._audit is not None:
            self._audit.record(
                kind="plugin",
                action="surface:send_media.request",
                outcome="allow",
                detail=f"plugin={self._plugin} b64_chars={len(image_b64)}",
            plugin=self._plugin,
        )
        await self._sender_media(target, image_b64, caption)
        return True

    async def _media_observe(self, args: dict[str, Any], caller) -> Any:
        """Hand over the current message's image references, once, to an approved plugin.

        The session key comes from the caller the host bound for this invocation,
        never from ``args``: the wire rejects scope-bearing keys, and this handler
        does not read one. Audit carries a count — a short-lived signed URL must not
        end up in a log line simply because a plugin asked for a picture.
        """
        self._guard.check(Capability.MEDIA_OBSERVE, detail="media observe")
        session_key = str(getattr(caller, "session_key", "") or "")
        if not session_key:
            raise PermissionError("media observation needs a bound caller")
        from soapbot.plugins.media_inbox import MEDIA_INBOX

        images = MEDIA_INBOX.take(session_key)
        if self._audit is not None:
            self._audit.record(
                kind="plugin",
                action="surface:media.observe",
                outcome="allow",
                detail=f"plugin={self._plugin} count={len(images)}",
                plugin=self._plugin,
            )
        return {"images": images}

    async def _task_update(self, args: dict[str, Any], caller) -> Any:
        """Declare or mark-done one long-running task (ops-handoff 吸收 2).

        Rows are keyed by ``(plugin, task_id)`` — the plugin name comes from the
        router, never from args, so a plugin can only ever touch its own tasks. The
        registry is host-side state (``data/plugin-tasks.json``): the panel reads it
        and flags tasks past their expected window without ``done_at`` as
        「未确认完成」. Audit records task_id and the done flag — never the note
        body (plugin-authored text does not belong in the audit trail).

        Three bounds, each because this is host state written by plugin code
        (audit S-PLUG-08):

        * the ``tasks`` capability — every other surface is gated by one, and this was
          the only one that was not, so a plugin declaring nothing could still write
          here;
        * a per-plugin rate window — each write ends in ``fsync`` + atomic replace, and
          a loop of them is disk growth plus a stalled event loop;
        * a row cap per plugin, so even a well-paced plugin cannot grow the file
          without limit. Old rows are not deleted automatically: silently dropping the
          operator's task history is worse than refusing the 101 000th write.
        """
        self._guard.check(Capability.TASKS, detail="tasks.update")

        limit = _TASK_WRITES.check(self._plugin)
        if limit.limited:
            raise CapabilityDeniedError(
                self._plugin,
                Capability.TASKS,
                f"limited to {_TASK_WRITES.limit} writes per {_TASK_WRITES.window:.0f}s; "
                f"retry in {limit.retry_after:.0f}s",
            )

        task_id = str(args.get("task_id") or "").strip()[:64]
        if not task_id:
            raise ValueError("task_id is required")
        description = str(args.get("description") or "")[:300]
        expected = float(args.get("expected_within_hours") or 0)
        done = bool(args.get("done"))
        note = str(args.get("note") or "")[:300]
        manager = _task_store()
        existing = manager.for_plugin(self._plugin)
        if task_id not in existing and len(existing) >= MAX_TASKS_PER_PLUGIN:
            raise CapabilityDeniedError(
                self._plugin,
                Capability.TASKS,
                f"already declared {len(existing)} tasks (max {MAX_TASKS_PER_PLUGIN}); "
                "mark finished ones done instead of declaring more",
            )
        # Off the loop: ``update`` rewrites the whole file with fsync, and this handler
        # runs on the event loop that also serves chat. The lock keeps two concurrent
        # writers from interleaving read-modify-write on the same in-memory dict.
        async with _TASK_WRITE_LOCK:
            record = await asyncio.to_thread(
                manager.update,
                plugin=self._plugin,
                task_id=task_id,
                description=description,
                expected_within_hours=expected,
                done=done,
                note=note,
            )
        if self._audit is not None:
            self._audit.record(
                kind="plugin",
                action="surface:tasks.update",
                outcome="allow",
                detail=f"plugin={self._plugin} task={task_id} done={done}",
                plugin=self._plugin,
            )
        return {"task_id": task_id, "done": record.done_at is not None, "overdue": record.overdue(time.time())}


    async def _browse_page(self, url: str) -> Any:
        """Read one public page with a client that consumes the BROWSE capability.

        The same SafeHttpClient provides SSRF checks, DNS pinning, redirect refusal
        and the header allow-list; only the capability it consumes differs. Building
        it here (in the parent) is what keeps an isolated worker from ever holding a
        client that could bypass the guard.
        """
        from soapbot.browse.reader import (
            USER_AGENT,
            BrowsePolicy,
            ReadError,
            read_public_page,
        )
        from soapbot.plugins.sandbox import SafeHttpClient

        policy = BrowsePolicy.from_settings()
        client = SafeHttpClient(
            self._guard,
            allowed_hosts=policy.allowed_hosts,
            capability=Capability.BROWSE,
        )

        async def fetcher(target: str, headers: dict[str, str], timeout: float):
            return await client.fetch(
                target,
                method="GET",
                headers={"User-Agent": USER_AGENT},
                timeout=timeout,
            )

        try:
            return await read_public_page(url, policy=policy, fetcher=fetcher)
        except ReadError as exc:
            # Every ReadError carries a sentence the host wrote, not a URL echoed
            # back from the response.
            raise ValueError(str(exc)) from exc

    def _browse_audit(self, action: str, page, *, extra: str = "") -> None:
        if self._audit is None:
            return
        self._audit.record(
            kind="plugin",
            action=f"surface:{action}",
            outcome="allow",
            detail=(
                f"plugin={self._plugin} host={page.host} "
                f"bytes={page.bytes_read}{extra}"
            ),
            plugin=self._plugin,
        )

    async def _browse_read(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.BROWSE, detail="browse read")
        page = await self._browse_page(str(args.get("url") or ""))
        self._browse_audit("browse.read", page)
        return page.to_dict()

    async def _screen_capture(self, args: dict[str, Any], caller) -> Any:
        """Capture the dedicated machine's display on a plugin's behalf.

        The plugin never receives pixels: the tile goes into the host-owned
        ``SCREEN_INBOX`` for this session, and the return value is a ref plus
        metadata. The model reads the frame when ``ScreenFrameStage`` consumes the
        inbox, right before it runs — the same handoff pattern as ``media.observe``,
        but for output toward the model instead of input from the message.
        Audit carries frame counts, duration and byte size — never image content
        (design §1.1 boundary 2 and §1.3's zero-leak gate).
        """
        self._guard.check(Capability.SCREEN, detail="screen capture")
        from soapbot.config import settings
        from soapbot.screen.capture import ScreenPolicy, ScreenRefusedError, capture_tile
        from soapbot.screen.inbox import SCREEN_INBOX

        policy = ScreenPolicy.from_settings(settings)
        session_key = str(getattr(caller, "session_key", "") or "")
        if not session_key:
            raise PermissionError("a bound caller is required to request a screen capture")
        requested = args.get("frames")
        try:
            frames = max(1, int(requested)) if requested is not None else 1
        except (TypeError, ValueError) as exc:
            raise ValueError("frames must be an integer") from exc
        try:
            result = await capture_tile(policy, frames=frames)
        except ScreenRefusedError as exc:
            # Same shape as the design's "说出原因的拒绝": a short token, never prose
            # that could carry frame content (nothing leaked, but also nothing vague).
            from soapbot.screen.opslog import SCREEN_OPS

            SCREEN_OPS.record(
                action="screen.capture", outcome="deny", reason=exc.reason,
                session=session_key, plugin=self._plugin,
            )
            if self._audit is not None:
                self._audit.record(
                    kind="plugin",
                    action="surface:screen.capture",
                    outcome="deny",
                    detail=f"plugin={self._plugin} reason={exc.reason}",
                    plugin=self._plugin,
                )
            raise PermissionError(exc.reason) from exc
        from soapbot.screen.opslog import SCREEN_OPS

        SCREEN_OPS.record(
            action="screen.capture", outcome="allow",
            session=session_key, plugin=self._plugin,
            frames=result.frames_captured, bytes_written=result.size_bytes,
        )
        SCREEN_INBOX.put(session_key, result.payload)
        if self._audit is not None:
            self._audit.record(
                kind="plugin",
                action="surface:screen.capture",
                outcome="allow",
                detail=(
                    f"plugin={self._plugin} frames={result.frames_captured} "
                    f"used={result.frames_used} dropped={result.frames_dropped} "
                    f"duration_ms={result.duration_ms} bytes={result.size_bytes}"
                ),
                plugin=self._plugin,
            )
        return {
            "ref": "screen:pending",
            "frames_captured": result.frames_captured,
            "frames_used": result.frames_used,
            "frames_dropped": result.frames_dropped,
            "size_bytes": result.size_bytes,
            "note": "帧已交给宿主，将在本轮模型上下文中出现；插件拿不到位图。",
        }

    async def _control_act(self, args: dict[str, Any], caller) -> Any:
        """Run one input action on a plugin's behalf — phase 2.

        The capability never bypasses the gate chain: the same ControlGate runs
        here as in the chat-side /act (kill switch fresh-read → flag + hostname →
        the operator's time-boxed hold). Refusals land in SCREEN_OPS with the
        plugin's name, so the operator sees who asked and why it was refused.
        Typed text never enters any log — only its length.
        """
        self._guard.check(Capability.CONTROL, detail="control act")
        from soapbot.config import settings
        from soapbot.screen.control import (
            _CONTROL_HOLDER,
            ControlGate,
            ControlRefusedError,
            act,
        )

        session_key = str(getattr(caller, "session_key", "") or "")
        try:
            result = act(
                ControlGate.from_settings(settings),
                _CONTROL_HOLDER,
                str(args.get("action") or ""),
                x=int(args.get("x") or 0),
                y=int(args.get("y") or 0),
                text=str(args.get("text") or ""),
                key=str(args.get("key") or ""),
                delta=int(args.get("delta") or 0),
            )
        except ControlRefusedError as exc:
            from soapbot.screen.opslog import SCREEN_OPS

            SCREEN_OPS.record(
                action="control.plugin", outcome="deny", reason=exc.reason,
                session=session_key, plugin=self._plugin,
            )
            if self._audit is not None:
                self._audit.record(
                    kind="plugin",
                    action="surface:control.act",
                    outcome="deny",
                    detail=f"plugin={self._plugin} reason={exc.reason}",
                    plugin=self._plugin,
                )
            raise PermissionError(exc.reason) from exc
        if self._audit is not None:
            self._audit.record(
                kind="plugin",
                action="surface:control.act",
                outcome="allow",
                # Metadata only: action name + returned counts, never typed text.
                detail=f"plugin={self._plugin} action={result.get('action', '')} "
                       f"detail={ {k: v for k, v in result.items() if k != 'note'} }",
                plugin=self._plugin,
            )
        return {**result, "note": "动作已执行；返回值为元数据（键入文本只记长度）。"}

    async def _browse_propose(self, args: dict[str, Any], caller) -> Any:
        """Read a page, pre-check the caps, and create one pending spend request."""
        self._guard.check(Capability.BROWSE, detail="browse propose")
        from soapbot.app import get_runtime
        from soapbot.browse.proposal import propose_purchase

        runtime = get_runtime()
        store = getattr(runtime, "budget", None) if runtime is not None else None
        if store is None:
            raise RuntimeError("budget ledger is not enabled")
        session_key = str(getattr(caller, "session_key", "") or "")
        if not session_key:
            raise PermissionError("a bound caller is required to propose a purchase")

        page = await self._browse_page(str(args.get("url") or ""))
        override = args.get("amount_minor")
        result = await propose_purchase(
            store,
            page,
            session_key=session_key,
            requester_id=f"plugin:{self._plugin}",
            requester_name=self._plugin,
            amount_override_minor=int(override) if override is not None else None,
        )
        self._browse_audit(
            "browse.propose",
            page,
            extra=f" created={result.created} reason={result.reason}",
        )
        return result.to_dict()

    def _qzone_audit(self, action: str, verb: str, *, chars: int = 0) -> None:
        if self._audit is None:
            return
        # Never the post text, never the token, never the endpoint URL.
        self._audit.record(
            kind="plugin",
            action=f"surface:{action}",
            outcome="allow",
            detail=f"plugin={self._plugin} verb={verb} chars={chars}",
            plugin=self._plugin,
        )

    async def _qzone_read(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.QZONE_READ, detail="qzone read")
        verb = str(args.get("action") or "")
        params = args.get("params")
        result = await self._qzone.call(
            verb, dict(params) if isinstance(params, dict) else {}, write=False
        )
        self._qzone_audit("qzone.read", verb, chars=len(result.get("text", "")))
        return result

    async def _qzone_write(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.QZONE_WRITE, detail="qzone write")
        verb = str(args.get("action") or "send_qzone_post")
        params = args.get("params")
        payload = dict(params) if isinstance(params, dict) else {}
        text = str(payload.get("text") or "")
        result = await self._qzone.call(verb, payload, write=True)
        self._qzone_audit("qzone.write", verb, chars=len(text))
        # The endpoint's response is not returned: a plugin has no need to read back
        # a post it just made, and the body could echo the text into a plugin log.
        return {"status": result["status"], "posted": True}

    async def _http(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.HTTP, detail="http")
        if self._http is None:
            # Not a deployment accident any more: both construction sites pass a
            # client, so this means someone built a router by hand without one.
            raise RuntimeError("host has no http client installed")
        # Two accepted shapes: ``{"method","url"}`` (the worker façade's portable
        # form) and the older positional ``{"args":[method, url], "kwargs":{...}}``.
        method = str(args.get("method") or "").strip()
        url = str(args.get("url") or "").strip()
        if not method or not url:
            args_list = args.get("args") or []
            if not isinstance(args_list, (list, tuple)):
                raise ValueError("http.request args must be a list")
            method = method or (str(args_list[0]) if args_list else "GET")
            if not url and len(args_list) > 1:
                url = str(args_list[1])
        if not url:
            raise ValueError("http.request needs a url")
        raw = args.get("kwargs") or {}
        if not isinstance(raw, dict):
            raise ValueError("http.request kwargs must be an object")
        headers = raw.get("headers")
        if headers is not None and not isinstance(headers, dict):
            raise ValueError("http.request headers must be an object")
        body_b64 = raw.get("body_b64")
        if body_b64 is not None:
            if raw.get("body") is not None:
                raise ValueError("http.request has both body and body_b64")
            if not isinstance(body_b64, str):
                raise ValueError("http.request body_b64 must be a string")
            try:
                body: bytes | None = base64.b64decode(body_b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("http.request body_b64 is not valid base64") from exc
        else:
            # Legacy shape sent ``str(body)``; keep accepting strings as UTF-8 bytes.
            legacy_body = raw.get("body")
            if legacy_body is None:
                body = None
            elif isinstance(legacy_body, bytes):
                body = legacy_body
            elif isinstance(legacy_body, str):
                body = legacy_body.encode("utf-8")
            else:
                raise ValueError("http.request body must be bytes or a string")
        timeout_raw = raw.get("timeout")
        timeout = 10.0 if timeout_raw in (None, "") else float(timeout_raw)
        # ``SafeHttpClient.fetch`` is the in-process API; the old handler called a
        # ``request`` attribute that does not exist, so even with a client wired the
        # surface could never have worked (audit S-PLUG-12).
        status, data = await self._http.fetch(
            url, method=method, headers=headers, body=body, timeout=timeout
        )
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("http client must return response bytes")
        raw_bytes = bytes(data)
        limit = SafeHttpClient.MAX_RESPONSE_BYTES
        if len(raw_bytes) > limit:
            raw_bytes = raw_bytes[:limit]
        return {
            "status": int(status),
            "body_b64": base64.b64encode(raw_bytes).decode("ascii"),
        }

    async def _bilibili(self, args: dict[str, Any], caller) -> Any:
        # Re-checked here even though the in-process client checks again: in the
        # isolated path this router *is* the security boundary — the child has no
        # guard at all, and this is the object that decides.
        self._guard.check(Capability.BILIBILI, detail="bilibili.request")
        kind = str(args.get("kind") or "get_json")
        if kind == "subtitle":
            return await self._bilibili_subtitle(args, caller)
        if kind == "view":
            return await self._bilibili_view(args, caller)
        path = str(args.get("path") or "")
        if not path:
            raise ValueError("bilibili.request needs a path")
        raw_params = args.get("params") or {}
        if not isinstance(raw_params, dict):
            raise ValueError("params must be an object of string->string")
        from soapbot.plugins.sandbox import BilibiliClient

        client = BilibiliClient(
            self._guard,
            cookie_provider=self._bilibili_cookie_provider or _default_bilibili_cookie,
            client_factory=self._bilibili_client_factory,
        )
        # The client audits the request with the path only; the cookie value never
        # enters a detail string, a log line or an error message.
        return await client.get_json(path, params=raw_params)

    async def _bilibili_subtitle(self, args: dict[str, Any], caller) -> Any:
        """字幕正文：wbi 签名与 hdslb.com 抓取都在宿主侧完成（#52 的 L2 client）。

        插件拿到的只有文本——播放地址、账号状态等 player 包内容照旧不过边界。

        ``caller`` is unused but required: the table calls every handler as
        ``(args, caller)``, and this one was defined without it, so every isolated
        ``bilibili.subtitle`` call raised TypeError (audit S-PLUG-12).
        """
        bvid = str(args.get("bvid") or "")
        if not bvid:
            raise ValueError("bilibili.subtitle needs a bvid")
        self._guard.check(Capability.BILIBILI, detail=f"bilibili subtitle {bvid[:24]}")
        host_client = self._bilibili_host_client
        if host_client is None:
            raise RuntimeError("host has no bilibili client installed")
        return await host_client.subtitle_text(bvid)

    def _bilibili_write_audit(
        self, verb: str, *, target: str = "", chars: int = 0, outcome: str = "allow"
    ) -> None:
        if self._audit is None:
            return
        # Never the text, never the cookie: the operator approved a channel, not a
        # transcript. Length is enough to see what sort of thing was said.
        self._audit.record(
            kind="plugin",
            action="surface:bilibili.write",
            outcome=outcome,
            detail=(
                f"plugin={self._plugin} verb={verb} "
                f"target={str(target)[:24]} chars={chars}"
            ),
            plugin=self._plugin,
        )

    def _bilibili_writer_for(self):
        """The write verbs. Built once, on first use.

        Lazy on purpose: a host with ``SOAPBOT_BILI_WRITE_ENABLED`` unset never
        constructs an HTTP client for a surface no plugin can reach, and an injected
        writer (tests) is used as-is.
        """
        if self._bilibili_writer is None:
            from soapbot.bilibili.write import BilibiliWriter, WriteLedger
            from soapbot.config import settings

            data_dir = getattr(settings, "data_dir", None)
            self._bilibili_writer = BilibiliWriter(
                cookie_provider=self._bilibili_cookie_provider or _default_bilibili_cookie,
                ledger=WriteLedger(
                    (data_dir / "bilibili-write.json") if data_dir else None
                ),
            )
        return self._bilibili_writer

    async def _bilibili_write(self, args: dict[str, Any], caller) -> Any:
        """评论 / 动态 / 点赞 / 投币——本仓唯一替操作者账号说话的面。

        四道门在写手（:mod:`soapbot.bilibili.write`）里，这里只负责入口：
        ``bilibili_write`` 能力、宿主开关、``confirm=True``、以及每动词的本地
        限流与每日硬上限。``dry_run`` 不写、也不计预算，让插件先给操作者看预览。
        审计只记动作、目标与字数，正文与 Cookie 永不进入审计或日志。
        """
        self._guard.check(Capability.BILIBILI_WRITE, detail="bilibili write")
        action = str(args.get("action") or "")
        target = str(args.get("target") or "")
        text = str(args.get("text") or "")
        dry_run = args.get("dry_run") is True
        try:
            result = await self._bilibili_writer_for().write(
                action,
                target=target,
                text=text,
                count=args.get("count") or 1,
                on=bool(args.get("on", True)),
                confirm=args.get("confirm") is True,
                dry_run=dry_run,
            )
        except Exception:
            # A refused write is visible in the trail too — a plugin probing the
            # limits, or one that keeps forgetting confirm, should show up as such.
            self._bilibili_write_audit(action, target=target, chars=len(text), outcome="deny")
            raise
        if not dry_run:
            self._bilibili_write_audit(
                action, target=str(result.get("target") or target), chars=len(text)
            )
        return result

    async def _bilibili_view(self, args: dict[str, Any], caller) -> Any:
        """视频信息卡：目标解析、限流与字段白名单都在宿主侧（batch14，参照
        ``analysis_bilibili`` 机制的 soapbot 形态）。

        插件只发一个目标字符串（BV/av/链接），拿回一份**净化的子集**——没有封面
        URL、没有播放地址、没有 UP 主 mid：封面是 hdslb 热链，给出去就是引诱插件
        自己抓图；其余是「一张卡需要的全部」。目标解析走客户端既有的
        ``parse_target``（BV/av/链接/b23.tv 只读 Location 头），插件永远不碰
        重定向目标本身。
        """
        target = str(args.get("target") or "").strip()
        if not target:
            raise ValueError("bilibili.view needs a target (BV/av/url)")
        if len(target) > 200:
            raise ValueError("bilibili.view target is implausibly long")
        self._guard.check(Capability.BILIBILI, detail=f"bilibili view {target[:24]}")
        host_client = self._bilibili_host_client
        if host_client is None:
            raise RuntimeError("host has no bilibili client installed")
        video = await host_client.video(target)
        return {
            "bvid": video.bvid[:32],
            "title": video.title[:80],
            "author": video.author[:40],
            "category": video.category[:40],
            "duration_text": video.duration_text,
            "published_at": int(video.published_at),
            "url": video.url,
            "stat": {
                "view": video.stat.view,
                "danmaku": video.stat.danmaku,
                "reply": video.stat.reply,
                "like": video.stat.like,
                "favorite": video.stat.favorite,
                "share": video.stat.share,
            },
        }

    async def _storage_get(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.STORAGE, detail="storage.get")
        if self._storage is None:
            return args.get("default")
        return self._storage.get(str(args.get("key") or ""), args.get("default"))

    async def _storage_set(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.STORAGE, detail="storage.set")
        if self._storage is None:
            # Same refusal as the in-process path (``PluginContext.storage``), so a
            # plugin behaves identically whether or not it was isolated: no key
            # material means no store, never a plaintext one.
            raise StorageUnavailable(
                "plugin storage is disabled: no master key is loaded. Set "
                "SOAPBOT_MASTER_KEY or let the bot create data/secret.key, then restart."
            )
        self._storage.set(str(args.get("key") or ""), args.get("value"))
        return True

    async def _storage_delete(self, args: dict[str, Any], caller) -> Any:
        self._guard.check(Capability.STORAGE, detail="storage.delete")
        if self._storage is None:
            return False
        return bool(self._storage.delete(str(args.get("key") or "")))

    async def _log(self, args: dict[str, Any], caller) -> Any:
        # Still deliberately not capability-gated: a plugin writing to its own log
        # line is not a privileged operation, and gating it would push plugins toward
        # ``print``, which lands in the host's stdout unredacted. But "not privileged"
        # is not "unobserved": every write is audited with the plugin name, and a
        # deterministic rate limit keeps one plugin from burying another's denial.
        now = time.monotonic()
        self._log_writes = [ts for ts in self._log_writes if now - ts < 60.0]
        if len(self._log_writes) >= LOG_WRITES_PER_MINUTE:
            self._audit_denied("log.write", "rate limited")
            return False
        self._log_writes.append(now)
        # Redact *before* logging (S-PLUG-11): the message is plugin-authored and this
        # line lands in the host's log, so a newline would forge a second, plausible
        # line and an inline token would be published by the very surface that exists
        # to be observable. Same treatment the audit log applies to its own detail.
        message = redact_log(str(args.get("message") or ""))[:300]
        logger.info("plugin message plugin=%s msg=%s", self._plugin, message)
        if self._audit is not None:
            self._audit.record(
                kind="plugin",
                action="surface:log.write",
                outcome="allow",
                detail=f"plugin={self._plugin} chars={len(message)}",
                plugin=self._plugin,
            )
        return True


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _default_bilibili_cookie() -> str:
    """Lazy settings read, mirroring ``api.chat.surfaces()``.

    ``None``/empty returns ``""`` so the client raises its own specific
    "not configured" error rather than an AttributeError here.
    """
    from soapbot.config import settings

    value = getattr(settings, "bili_cookie", None)
    if value is None:
        return ""
    return value.get_secret_value() if hasattr(value, "get_secret_value") else str(value)



def _task_store() -> PluginTaskStore:
    """The host-side task registry, reached through the running manager."""
    from soapbot.app import get_plugin_manager

    manager = get_plugin_manager()
    store = getattr(manager, "tasks", None) if manager is not None else None
    if store is None:
        raise RuntimeError("plugin task registry is not available")
    return store

#: Surface name -> handler. Kept as a module-level table so ``dispatch`` has exactly
#: one lookup, and so adding a surface requires touching one obvious place.
_SURFACE_TABLE = {
    "memory.recall": SurfaceRouter._memory_recall,
    "memory.about_me": SurfaceRouter._memory_about_me,
    "kb.search": SurfaceRouter._kb_search,
    "kb.list_documents": SurfaceRouter._kb_list,
    "session.view": SurfaceRouter._session_view,
    "send.message": SurfaceRouter._send,
    "http.request": SurfaceRouter._http,
    "bilibili.request": SurfaceRouter._bilibili,
    "bilibili.subtitle": SurfaceRouter._bilibili_subtitle,
    "bilibili.view": SurfaceRouter._bilibili_view,
    "bilibili.write": SurfaceRouter._bilibili_write,
    "send_media.request": SurfaceRouter._send_media,
    "media.observe": SurfaceRouter._media_observe,
    "tasks.update": SurfaceRouter._task_update,
    "screen.capture": SurfaceRouter._screen_capture,
    "control.act": SurfaceRouter._control_act,
    "browse.read": SurfaceRouter._browse_read,
    "browse.propose": SurfaceRouter._browse_propose,
    "qzone.read": SurfaceRouter._qzone_read,
    "qzone.write": SurfaceRouter._qzone_write,
    "storage.get": SurfaceRouter._storage_get,
    "storage.set": SurfaceRouter._storage_set,
    "storage.delete": SurfaceRouter._storage_delete,
    "log.write": SurfaceRouter._log,
}
