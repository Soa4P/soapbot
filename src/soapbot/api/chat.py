"""Chat archive API for the web and mobile clients, plus the conversation endpoint.

Semantics that must not drift:

* ``qq:*`` sessions have QQ as their source of truth: nothing here calls a QQ
  adapter, and those rows are only ever written by the pipeline behind them.
* ``web:private:account-<id>`` sessions are different by design: when talk is
  enabled, ``POST /api/chat/messages`` is their source. It still has no adapter
  reference of its own — it builds one :class:`IncomingMessage` and hands it to
  ``runtime.dispatch``, so the *pipeline* (guard, injection screen, whitelist,
  quota, persona, memory, reply) is the only writer, exactly as for QQ. A note
  stays a note: ``role="note"`` rows never enter the pipeline and are never
  delivered.
* Isolation is server-side: a member sees a session only if a membership row exists.
  Filtering in the browser would be a suggestion, not a boundary.
* ``/stream`` is SSE backed by a 1.5 s cursor poll. It is not a message bus, and
  the documentation says so rather than implying push.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from soapbot.accounts import Account, has_access, list_memberships
from soapbot.accounts.service import active_account_from_claims
from soapbot.api.auth import authenticate, enforce_trusted_origin, require_api_auth
from soapbot.config import settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/chat", tags=["chat"])

STREAM_INTERVAL_SECONDS = 1.5
#: Revalidate every Nth tick rather than every tick: each recheck costs three DB
#: queries (auth token, account status, membership), which multiplied by open tabs is
#: what made an idle stream expensive. 4 ticks = 6 s worst-case detection delay.
REVALIDATE_EVERY_TICKS = 4
#: Live stream limits. Each stream polls the archive every 1.5 s; unbounded per-account
#: or total streams are a cheap load amplifier for an ordinary MEMBER login.
MAX_STREAMS_PER_ACCOUNT = 4
MAX_STREAMS_TOTAL = 200
MAX_NOTE_LENGTH = 4000


class _StreamSlots:
    """In-process count of open SSE streams (one event loop, no awaits between ops)."""

    def __init__(self, *, max_total: int, max_per_account: int) -> None:
        self.max_total = max_total
        self.max_per_account = max_per_account
        self._total = 0
        self._by_account: dict[str, int] = {}

    def can_acquire(self, key: str) -> bool:
        return (
            self._total < self.max_total
            and self._by_account.get(key, 0) < self.max_per_account
        )

    def acquire(self, key: str) -> bool:
        if not self.can_acquire(key):
            return False
        self._total += 1
        self._by_account[key] = self._by_account.get(key, 0) + 1
        return True

    def release(self, key: str) -> None:
        self._total = max(0, self._total - 1)
        count = self._by_account.get(key, 0) - 1
        if count > 0:
            self._by_account[key] = count
        else:
            self._by_account.pop(key, None)


def _stream_slots(request: Request) -> _StreamSlots:
    slots = getattr(request.app.state, "chat_stream_slots", None)
    if slots is None:
        slots = _StreamSlots(
            max_total=MAX_STREAMS_TOTAL, max_per_account=MAX_STREAMS_PER_ACCOUNT
        )
        request.app.state.chat_stream_slots = slots
    return slots


def surfaces() -> dict[str, bool]:
    """Which chat clients are switched on.

    Read from ``Settings`` rather than ``os.environ``: ``.env`` is consumed by
    pydantic-settings and never exported into the process environment, so an
    ``os.getenv`` check would silently ignore the file the operator actually edits.
    Read per call, so a test (or a future reload endpoint) can flip a flag without
    re-importing the module.
    """
    return {
        "web": bool(getattr(settings, "chat_web_enabled", True)),
        "app": bool(getattr(settings, "chat_app_enabled", False)),
        "desktop": bool(getattr(settings, "chat_desktop_enabled", False)),
        "talk": bool(getattr(settings, "chat_talk_enabled", False)),
    }


def _ensure_surface() -> None:
    if not any(surfaces().values()):
        # 404, not 403: with every client switched off the endpoint should look like
        # it is not part of this deployment.
        raise HTTPException(status_code=404, detail="chat surfaces are disabled")


def _memory(request: Request):
    from soapbot.app import get_runtime

    runtime = get_runtime()
    if runtime is None or getattr(runtime, "memory", None) is None:
        raise HTTPException(status_code=503, detail="bot runtime is not initialised")
    return runtime.memory


@router.get("/surfaces")
async def chat_surfaces() -> dict[str, bool]:
    """Client switches, readable without a token so a login page can hide itself."""
    return surfaces()


async def _account(request: Request, auth: dict[str, Any]) -> Account:
    _ensure_surface()
    memory = _memory(request)
    account = await active_account_from_claims(memory.db, auth)
    if account is None:
        # Same answer for "deleted" and "disabled": the caller learns only that this
        # credential is not a way in any more.
        raise HTTPException(status_code=401, detail="account no longer exists")
    if account.id == 0:
        # The bootstrap token resolves to a synthetic owner. It exists to create the
        # first account, and it must not double as a read key for the whole archive:
        # otherwise the one credential printed at setup is also the widest one.
        raise HTTPException(status_code=401, detail="sign in with an account to read the archive")
    return account


async def _require_session(request: Request, account: Account, session_key: str) -> None:
    if not await has_access(_memory(request).db, account, session_key):
        # 404 rather than 403: confirming that a session exists is itself information
        # about conversations the caller was not invited to.
        raise HTTPException(status_code=404, detail="session not found")


@router.get("/sessions")
async def sessions(
    request: Request,
    auth: dict[str, Any] = Depends(require_api_auth),
) -> dict[str, Any]:
    memory = _memory(request)
    account = await _account(request, auth)
    if account.is_owner:
        rows = await memory.list_sessions(limit=200)
    else:
        rows = await memory.list_sessions(
            limit=200, session_keys=await list_memberships(memory.db, account.id)
        )
    # A granted web conversation with no messages yet is not in the aggregate (it reads
    # the messages table), and the clients only open a session that is listed here —
    # without this row a freshly granted member could never send the first message.
    talk_key = web_session_key(account.id)
    if (
        getattr(settings, "chat_talk_enabled", False)
        and await has_access(memory.db, account, talk_key)
        and not any(row["session_key"] == talk_key for row in rows)
    ):
        rows.append({"session_key": talk_key, "message_count": 0, "last_at": 0})
    return {"sessions": rows, "scope": "all" if account.is_owner else "member"}


@router.get("/messages")
async def messages(
    request: Request,
    session_key: str = Query(..., min_length=1, max_length=128),
    after_id: int = Query(0, ge=0),
    before_id: int | None = Query(None, ge=1),
    latest: bool = Query(False),
    limit: int = Query(100, ge=1, le=200),
    auth: dict[str, Any] = Depends(require_api_auth),
) -> dict[str, Any]:
    memory = _memory(request)
    account = await _account(request, auth)
    await _require_session(request, account, session_key)
    # Three paging modes, one per question the clients actually ask: "what is new
    # since N" (after_id, the original contract), "the newest page, however old the
    # session is" (latest), "the page before N" (before_id, what "load earlier"
    # sends). More than one mode in one request is a client bug; answering it by
    # silently picking one would hide that bug behind plausible-looking data.
    # ``after_id == 0`` counts as "not given" because 0 has always been the default.
    given = sum(1 for flag in (latest, before_id is not None, after_id > 0) if flag)
    if given > 1:
        raise HTTPException(status_code=400, detail="one paging mode at a time")
    if latest or before_id is not None:
        rows, has_older = await memory.messages_page(
            session_key, before_id=before_id, limit=limit
        )
        return {"session_key": session_key, "messages": rows, "has_older": has_older}
    rows = await memory.messages_since(session_key=session_key, after_id=after_id, limit=limit)
    return {
        "session_key": session_key,
        "messages": rows,
        "next_after_id": rows[-1]["id"] if rows else after_id,
    }


class NoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_key: str = Field(..., min_length=1, max_length=128)
    content: str = Field(..., min_length=1, max_length=MAX_NOTE_LENGTH)


@router.post("/notes")
async def add_note(
    payload: NoteRequest,
    request: Request,
    auth: dict[str, Any] = Depends(require_api_auth),
) -> dict[str, Any]:
    memory = _memory(request)
    account = await _account(request, auth)
    await _require_session(request, account, payload.session_key)
    try:
        note = await memory.add_note(
            session_key=payload.session_key,
            content=payload.content,
            user_id=f"web:{account.id}",
            user_name=account.username,
        )
    except ValueError:
        # The store's message names internal bounds; a client only needs to know the
        # note was refused. The detail stays in the server log.
        logger.warning(
            "note rejected session=%s account=%s", payload.session_key, account.id, exc_info=True
        )
        raise HTTPException(status_code=400, detail="note content is empty or too long") from None
    logger.info(
        "note archived account=%s session=%s chars=%d",
        account.username,
        payload.session_key,
        len(payload.content),
    )
    return {"note": note, "delivered": False}


class TalkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(..., min_length=1, max_length=MAX_NOTE_LENGTH)
    #: Client-generated id echoed on the archived row; lets a client whose POST answer
    #: was lost find that row without matching on text. Optional for older clients.
    client_id: str = Field("", max_length=64, pattern=r"^[A-Za-z0-9_-]*$")


def web_session_key(account_id: int) -> str:
    """The one conversation session an account may talk in.

    Derived, never accepted from the client: a body that could name another
    account's session — or a ``qq:*`` session — would turn the talk endpoint into
    a forgery primitive. The ``account-`` prefix keeps the sender id out of the
    QQ-number namespace, so it can never match an owner/admin/member list entry.
    """
    return f"web:private:account-{account_id}"


@router.post("/messages")
async def send_message(
    payload: TalkRequest,
    request: Request,
    auth: dict[str, Any] = Depends(require_api_auth),
) -> dict[str, Any]:
    # 404 rather than 403, for the same reason as ``_ensure_surface``: with talk off,
    # this deployment should not look like it has a send route at all.
    if not getattr(settings, "chat_talk_enabled", False):
        raise HTTPException(status_code=404, detail="chat talk is disabled")
    from soapbot.app import get_runtime

    runtime = get_runtime()
    if runtime is None or "web" not in runtime.adapters:
        # Either the bot runtime is down, or talk was enabled without a restart, so
        # the adapter was never attached. Both are server-side conditions.
        raise HTTPException(status_code=503, detail="chat talk is not available")
    account = await _account(request, auth)
    session_key = web_session_key(account.id)
    await _require_session(request, account, session_key)
    # The adapter path drops blank events in ``_on_event`` before dispatch; this
    # endpoint hands the event straight to ``dispatch``, so the same rule lives here.
    # Without it, whitespace reached the model as a message and the archive grew a
    # row nobody sent.
    if not payload.content.strip():
        raise HTTPException(status_code=400, detail="content is empty")

    from soapbot.core.message import IncomingMessage, MessageScene, MessageSegment, Sender

    event = IncomingMessage(
        adapter="web",
        message_id=f"web-{uuid.uuid4().hex[:16]}",
        scene=MessageScene.PRIVATE,
        sender=Sender(user_id=f"account-{account.id}", nickname=account.username),
        segments=[MessageSegment.text(payload.content)],
        self_id="soapbot",
        client_id=payload.client_id,
        # In-process by construction, and the identity was proven by the password
        # check in ``_account`` — the same guarantee a platform socket gives its
        # platform ids. This is the trust decision the talk flag exists to make.
        transport_authenticated=True,
    )
    ctx = await runtime.dispatch(event)
    if ctx is None:
        raise HTTPException(status_code=503, detail="chat talk is not available")
    if ctx.halted and not ctx.model_reply:
        # The pipeline refused and said nothing (guard, dedup, ...). The reason is a
        # short stable token, not prose: the client maps it, the log keeps the detail.
        reason = (ctx.halt_reason or "refused")[:64]
        if reason == "model_failed" or reason.startswith("stage_error:"):
            # An internal failure is not a policy refusal: the user's message was not
            # refused, the bot failed. Answer 5xx (the clients treat it as "outcome
            # unknown" and reconcile against the archive) and do not fabricate a
            # rejected row — that row would be a lie in the archive and would replay to
            # the model as a refused turn.
            logger.error("web talk internal failure trace=%s reason=%s", event.trace_id, reason)
            raise HTTPException(status_code=502, detail="chat turn failed")
        # 被拒也要可见：PersistStage 之前的 halt（guard/dedup/whitelist）不会落用户行，
        # 发送方在时间线里只能看到「凭空消失」。这里补一条 rejected 行——仅限本
        # 已认证的 talk 路径（身份是登录账号，不是平台来的未验证文本），QQ 侧的
        # 拒绝仍不留痕。若 PersistStage 已经落过行（halt 发生在其后），不重复写。
        memory = _memory(request)
        if memory is not None and await memory.find_message(session_key, event.message_id) is None:
            try:
                await memory.archive_message(
                    session_key=session_key,
                    role="user",
                    content=payload.content[:MAX_NOTE_LENGTH],
                    adapter="web",
                    scene="private",
                    user_id=f"account-{account.id}",
                    user_name=account.username,
                    message_id=event.message_id,
                    client_id=payload.client_id,
                    trace_id=event.trace_id,
                    state="rejected",
                    reason=reason,
                )
            except Exception as exc:
                logger.warning("failed to archive rejected talk message: %s", exc)
        raise HTTPException(status_code=429, detail=reason)
    # The receipt for the client's optimistic bubble: the row the pipeline archived
    # for this turn, shaped like a forward-read row. A client swaps its bubble for
    # this row by server id at once instead of guessing which rows a later sync
    # brought for it. ``None`` when the turn was not archived (collection off, or
    # the write failed): the client then keeps its bubble until a sync delivers
    # the row.
    return {
        "session_key": session_key,
        "reply": ctx.model_reply,
        "trace_id": event.trace_id,
        "message": await _memory(request).find_message(session_key, event.message_id),
    }


async def _recheck_stream_access(request: Request, session_key: str) -> bool:
    """Re-validate HTTP auth, account status and membership for a live SSE stream.

    A stream is long-lived: passing ``require_api_auth`` once at connection time does
    not notice a later logout, token revocation, expiry, account disable, or revoked
    membership. Each poll tick re-runs the same checks and ends the stream on failure.
    """
    try:
        enforce_trusted_origin(request)
        fresh = authenticate(request)
        account = await _account(request, fresh)
        await _require_session(request, account, session_key)
        return True
    except HTTPException:
        return False
    except Exception as exc:  # pragma: no cover - only on a broken auth/DB state
        logger.warning("SSE revalidation failed; closing stream err=%s", type(exc).__name__)
        return False


async def event_stream(
    memory,
    request: Request,
    session_key: str,
    after_id: int,
    *,
    revalidate: Callable[[], Awaitable[bool]] | None = None,
    revalidate_every: int = 1,
):
    """Yield SSE frames from a cursor. A plain async generator, so it is testable."""
    cursor = after_id
    every = max(1, int(revalidate_every))
    tick = 0
    while True:
        if revalidate is not None and tick % every == 0:
            try:
                if not await revalidate():
                    break
            except Exception:
                break
        tick += 1
        if await request.is_disconnected():
            break
        rows = await memory.messages_since(session_key, after_id=cursor, limit=100)
        for row in rows:
            cursor = row["id"]
            yield f"data: {json.dumps(row, ensure_ascii=False)}\n\n"
        if not rows:
            # Keep-alive comment: proxies drop idle connections, and a dropped
            # stream looks like "no new messages" to the client.
            yield ": keep-alive\n\n"
        await asyncio.sleep(STREAM_INTERVAL_SECONDS)


@router.get("/stream")
async def stream(
    request: Request,
    session_key: str = Query(..., min_length=1, max_length=128),
    after_id: int = Query(0, ge=0),
    auth: dict[str, Any] = Depends(require_api_auth),
) -> StreamingResponse:
    enforce_trusted_origin(request)
    memory = _memory(request)
    account = await _account(request, auth)
    await _require_session(request, account, session_key)
    slots = _stream_slots(request)
    slot_key = f"account-{account.id}"
    if not slots.can_acquire(slot_key):
        raise HTTPException(
            status_code=429, detail="too many open streams; close another tab and retry"
        )

    async def _guarded():
        # Reserve once iteration actually starts: an async generator closed before its
        # first __anext__ never runs its finally, so acquiring in the handler would
        # leak the slot when the response is aborted before the body begins.
        if not slots.acquire(slot_key):
            return
        try:
            async for frame in event_stream(
                memory,
                request,
                session_key,
                after_id,
                revalidate=lambda: _recheck_stream_access(request, session_key),
                revalidate_every=REVALIDATE_EVERY_TICKS,
            ):
                yield frame
        finally:
            slots.release(slot_key)

    return StreamingResponse(
        _guarded(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
