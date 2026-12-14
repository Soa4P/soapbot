"""Per-turn cross-class tool approval: read-class + egress-class in one turn.

The taint rule refuses an egress tool once a round has seen tool output
(``MODEL_TAINTED``), but it does not cover a single model response that asks for
both a read-class tool and an egress-class tool, nor the first egress call of a
turn that already executed a read-class tool. That pair is the exfiltration shape
("look this up, then send it out"), so the host asks the operator before the
second class runs.

Mechanics
---------
* One :class:`ToolApprovalGate` per runtime, reachable from the panel API.
* ``request()`` registers a pending entry, publishes ``REQUESTED`` on
  :data:`soapbot.budget.events.APPROVAL_BUS` (category ``tool_combination``) and
  awaits a decision up to a bounded timeout. Deny, timeout and cancellation all
  fail closed and publish the matching terminal event.
* Authorisation lives at the API boundary (owner + credential), not here: the
  gate is a state machine, not an authority source.
* Argument *values* never enter the pending record or the event payload. A
  webhook body or QQ message leaves the process, and tool arguments routinely
  carry message content or credentials; only the tool name and the two classes
  travel to notification channels.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from soapbot.budget.events import (
    APPROVAL_BUS,
    APPROVED,
    CANCELLED,
    CATEGORY_TOOL_COMBINATION,
    DENIED,
    EXPIRED,
    REQUESTED,
    ApprovalEvent,
)
from soapbot.security.audit import AuditLog, get_audit_log

logger = logging.getLogger(__name__)

#: How long one cross-class call waits for an operator decision. The turn/tool
#: deadline still caps the wait; this is the default ceiling.
DEFAULT_TIMEOUT_S = 30.0

#: A burst of simultaneous turns must not grow the pending table without bound.
MAX_PENDING = 64

#: Tool names come from plugins and external servers. Strip controls before the
#: label can reach an audit line, a feed entry, or a QQ message.
_MAX_LABEL = 120


def _label(value: Any) -> str:
    text = str(value or "")
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in text)
    return cleaned.strip()[:_MAX_LABEL]


@dataclass(slots=True)
class PendingToolApproval:
    """One waiting request. Deliberately has no argument values."""

    id: int
    session_key: str
    tool: str
    tool_class: str
    prior_class: str
    created_at: float
    expires_at: float
    requester_id: str = ""
    requester_name: str = ""
    status: str = REQUESTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_key": self.session_key,
            "tool": self.tool,
            "tool_class": self.tool_class,
            "prior_class": self.prior_class,
            "requester_id": self.requester_id,
            "requester_name": self.requester_name,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "status": self.status,
        }


class ToolApprovalNotFoundError(LookupError):
    """The request never existed, expired, or was already decided."""


@dataclass(slots=True)
class _Waiter:
    entry: PendingToolApproval
    future: asyncio.Future[bool] = field(repr=False)


class ToolApprovalGate:
    """Pending cross-class approvals for one runtime."""

    def __init__(
        self,
        *,
        timeout_s: float | None = None,
        audit: AuditLog | None = None,
        bus: Any = None,
    ) -> None:
        if timeout_s is None:
            timeout_s = DEFAULT_TIMEOUT_S
            try:
                from soapbot.config import settings

                timeout_s = float(
                    getattr(settings, "tool_combination_approval_timeout_s", timeout_s)
                )
            except Exception:
                # Import-time config errors must not take down the gate; the safe
                # default is the module ceiling, not "no timeout".
                logger.warning("tool approval timeout config unavailable; using default")
        self.timeout_s = max(0.0, float(timeout_s))
        self.audit = audit or get_audit_log()
        self._bus = bus if bus is not None else APPROVAL_BUS
        self._next_id = 1
        self._pending: dict[int, _Waiter] = {}

    # ------------------------------------------------------------------ events

    def _event(
        self,
        kind: str,
        entry: PendingToolApproval,
        *,
        actor_id: str = "",
        actor_name: str = "",
        note: str = "",
    ) -> ApprovalEvent:
        return ApprovalEvent(
            kind=kind,
            request_id=entry.id,
            session_key=entry.session_key,
            amount_minor=0,
            currency="",
            purpose=f"{entry.tool}: {entry.prior_class} -> {entry.tool_class}",
            requester_id=entry.requester_id,
            requester_name=entry.requester_name,
            actor_id=actor_id,
            actor_name=actor_name,
            note=note,
            created_at=time.time(),
            category=CATEGORY_TOOL_COMBINATION,
            tool=entry.tool,
            tool_class=entry.tool_class,
            prior_class=entry.prior_class,
        )

    async def _publish(self, event: ApprovalEvent) -> None:
        try:
            await self._bus.publish(event)
        except Exception as exc:
            # Only the exception type: a channel's error text can echo the payload.
            logger.warning("tool approval publish failed err=%s", type(exc).__name__)

    # ------------------------------------------------------------------ queries

    def pending(self) -> list[dict[str, Any]]:
        """Current waiting requests, oldest first. Values never include arguments."""
        return [
            waiter.entry.to_dict()
            for waiter in self._pending.values()
            if waiter.entry.status == REQUESTED
        ]

    # ------------------------------------------------------------------ waits

    async def request(
        self,
        *,
        session_key: str,
        tool: str,
        tool_class: str,
        prior_class: str,
        requester_id: str = "",
        requester_name: str = "",
        timeout_s: float | None = None,
    ) -> bool:
        """Ask the operator to approve one cross-class call.

        Returns ``True`` only on an explicit approval. Timeout, cancellation and a
        full pending table are all refusals — the safe direction.
        """
        if len(self._pending) >= MAX_PENDING:
            self.audit.record(
                kind="tool",
                action="tool_combination",
                outcome="deny",
                detail=f"too many pending approvals tool={_label(tool)}",
            )
            return False

        effective_timeout = self.timeout_s
        if timeout_s is not None:
            effective_timeout = max(0.0, min(effective_timeout, float(timeout_s)))
        now = time.time()
        request_id = self._next_id
        self._next_id += 1
        entry = PendingToolApproval(
            id=request_id,
            session_key=_label(session_key),
            tool=_label(tool),
            tool_class=_label(tool_class),
            prior_class=_label(prior_class),
            created_at=now,
            expires_at=now + effective_timeout,
            requester_id=_label(requester_id),
            requester_name=_label(requester_name),
        )
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        try:
            # Publish before exposing the request in pending(). A decision taken
            # while REQUESTED is still being delivered would otherwise publish
            # APPROVED first and then a late REQUESTED, flipping the UI back to
            # pending after it was already decided.
            await self._publish(self._event(REQUESTED, entry))
            if len(self._pending) >= MAX_PENDING:
                # Concurrent requests all passed the check before their publish
                # awaited; re-check at registration so the bound still holds.
                entry.status = CANCELLED
                self.audit.record(
                    kind="tool",
                    action="tool_combination",
                    outcome="deny",
                    detail=f"too many pending approvals tool={entry.tool}",
                )
                await self._publish(self._event(CANCELLED, entry))
                return False
            waiter = _Waiter(entry, future)
            self._pending[request_id] = waiter
            remaining = max(0.0, entry.expires_at - time.time())
            approved = await asyncio.wait_for(future, timeout=remaining)
        except TimeoutError:
            self._pending.pop(request_id, None)
            if entry.status == REQUESTED:
                entry.status = EXPIRED
                self.audit.record(
                    kind="tool",
                    action="tool_combination",
                    outcome="deny",
                    detail=f"expired id={entry.id} tool={entry.tool}",
                )
                await self._publish(self._event(EXPIRED, entry))
            return False
        except asyncio.CancelledError:
            self._pending.pop(request_id, None)
            if entry.status == REQUESTED:
                entry.status = CANCELLED
                self.audit.record(
                    kind="tool",
                    action="tool_combination",
                    outcome="deny",
                    detail=f"cancelled id={entry.id} tool={entry.tool}",
                )
                await self._publish(self._event(CANCELLED, entry))
            raise
        finally:
            self._pending.pop(request_id, None)
        return bool(approved)

    async def decide(
        self,
        request_id: int,
        *,
        approve: bool,
        actor_id: str,
        actor_name: str = "",
        note: str = "",
    ) -> PendingToolApproval:
        """Resolve a pending request. Raises :class:`ToolApprovalNotFoundError`."""
        waiter = self._pending.pop(request_id, None)
        if waiter is None or waiter.entry.status != REQUESTED or waiter.future.done():
            raise ToolApprovalNotFoundError(str(request_id))
        entry = waiter.entry
        entry.status = APPROVED if approve else DENIED
        waiter.future.set_result(bool(approve))
        actor = _label(actor_id)
        actor_display = _label(actor_name)
        note_text = _label(note)[:500]
        self.audit.record(
            kind="tool",
            action="tool_combination",
            outcome="allow" if approve else "deny",
            detail=(
                f"{entry.status} id={entry.id} tool={entry.tool} "
                f"actor={actor[:40]} note={note_text}"
            ),
        )
        await self._publish(
            self._event(
                APPROVED if approve else DENIED,
                entry,
                actor_id=actor,
                actor_name=actor_display,
                note=note_text,
            )
        )
        return entry
