"""A ceiling on how many model tokens one conversation may spend.

The wallet attack needs no vulnerability: a long conversation with a large context is
just expensive, and nothing in this repository stopped it. `max_tokens` bounds one
reply and the compressor bounds one prompt; neither bounds the sum over a session, so
"talk to it for an hour" scales cost linearly with the attacker's patience.

Design choices worth stating:

* **Off by default.** A budget changes behaviour (the bot stops answering), so it is a
  deployment decision, like every other limit in this project: `0` means unlimited and
  is what an unconfigured install gets.
* **Counted, not predicted.** The prompt side uses the compressor's estimate (known
  before the call); the completion side uses the provider's reported usage when it
  sends one. Streaming replies frequently report no usage, so the streamed text is
  estimated from its length. This makes the ceiling approximate — it is a spend guard,
  not a billing reconciliation, and the docstring says so rather than implying exactness.
* **Keyed by session.** A caller who can start a new session gets a new budget. That is
  a real limit of this control: it bounds one conversation, not one deployment. The
  daily ceiling that would close it needs persisted accounting, which is a different
  change.
* **Bounded memory.** Sessions are evicted least-recently-used once the map exceeds a
  cap, so an attacker inventing session keys cannot grow process memory.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

#: Rough characters-per-token for estimating a streamed reply's usage. Deliberately
#: the same order of magnitude the compressor uses; the guard must not be so tight
#: that a small inaccuracy flips a session into refusal early.
CHARS_PER_TOKEN = 4

_WHITESPACE = re.compile(r"\s+")

#: Characters that are roughly one token each. Counting Chinese text at 4 characters
#: per token — the rule of thumb for English — undercounts a Chinese-first deployment
#: by about 4x, which would let a budget of N allow ~4N characters of reply. Tokenisers
#: differ, but this is the right order of magnitude for both scripts.
_CJK = re.compile(
    "[㐀-䶿一-鿿豈-﫿"
    "぀-ヿ가-힯]"
)


def estimate_tokens(text: str) -> int:
    """Cheap token estimate for text whose provider-reported usage is unavailable."""
    if not text:
        return 0
    compact = _WHITESPACE.sub(" ", text)
    cjk = len(_CJK.findall(compact))
    return max(1, cjk + (len(compact) - cjk) // CHARS_PER_TOKEN)


class DailyTokenBudget:
    """A deployment-wide daily ceiling, persisted so a restart does not reset it.

    The per-session budget above bounds one conversation; a caller who starts a new
    session gets a new budget, so "open a new chat" walks around it. This one counts
    the main completions *and* the engine's direct vision/light-slot calls the process
    makes against one calendar day, persisted so a crash, a restart or a new session
    does not refill it. If a write fails (sharing violation, full disk) the in-memory
    count still enforces the cap, ``snapshot()["persisted"]`` turns false, and the next
    ``used()`` check retries the write; a restart during that degraded window starts
    today's count fresh, which is the documented residual of a ledger that cannot be
    written.

    Same approximation as the session budget (prompt estimate + reported/estimated
    completion). The unit is tokens, not currency: providers price tokens, but a
    price table would need maintenance and would be wrong in a different way for each
    provider — the operator turns tokens into money with their own invoice.

    The file is operator-visible state (the panel reads it), so it is plain JSON at a
    fixed path, written with the same atomic replace as the other host ledgers.
    """

    _SCHEMA = 1

    def __init__(
        self,
        limit: int,
        *,
        path: Path | None = None,
        today: Callable[[], str] | None = None,
    ) -> None:
        if limit < 0:
            raise ValueError("daily token budget must not be negative")
        self.limit = int(limit)
        self._path = path
        self._today = today or (lambda: time.strftime("%Y-%m-%d"))
        self._lock = threading.Lock()
        self._date = ""
        self._used = 0
        self._persist_failed = False

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def _load(self) -> None:
        date = self._today()
        if date == self._date:
            return
        self._date = date
        self._used = 0
        if self._path is None or not self._path.is_file():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Unreadable ledger: start today's count fresh. The alternative — refusing
            # every model call because a stale file cannot be parsed — turns a disk
            # hiccup into an outage; the daily cap is still enforced from here on, and
            # the per-session ceiling is unaffected. A warning makes it visible.
            logger.warning("daily token ledger unreadable; starting today's count fresh")
            return
        if isinstance(payload, dict) and payload.get("date") == date:
            tokens = payload.get("tokens")
            if isinstance(tokens, int) and tokens >= 0:
                self._used = tokens

    def _save(self) -> None:
        if self._path is None:
            return
        payload = {"schema": self._SCHEMA, "date": self._date, "tokens": self._used}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=self._path.parent, delete=False, suffix=".tmp"
        ) as handle:
            temp_name = handle.name
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.replace(temp_name, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_name)
            raise

    def used(self) -> int:
        with self._lock:
            self._load()
            if self._persist_failed and self._path is not None:
                # Retry the write on the next check: the first failure may have been a
                # transient sharing violation. Success clears the degraded flag.
                try:
                    self._save()
                    self._persist_failed = False
                except OSError:
                    # Still degraded; the next check tries again.
                    self._persist_failed = True
            return self._used

    def remaining(self) -> int:
        if not self.enabled:
            return 0
        return max(0, self.limit - self.used())

    def exceeded(self) -> bool:
        """Checked *before* the model call: after the call it is a report, not a stop."""
        return self.enabled and self.used() >= self.limit

    def charge(self, tokens: int) -> int:
        if not self.enabled or tokens <= 0:
            return self.used()
        with self._lock:
            self._load()
            self._used += int(tokens)
            try:
                self._save()
                self._persist_failed = False
            except OSError as exc:
                # The provider has already been paid for this call. A ledger write
                # failure (Windows sharing violation, full disk) must not turn the
                # spent turn into a stage error that discards the reply; the
                # in-memory count still enforces the cap until the next save works.
                # The degraded state is surfaced in snapshot() so the panel can tell
                # "enforced in memory only" from "persisted".
                self._persist_failed = True
                logger.warning(
                    "daily token ledger could not be saved: %s", type(exc).__name__
                )
            return self._used

    def snapshot(self) -> dict:
        """What the panel shows. Reads the file fresh, so a CLI can call it too."""
        used = self.used()
        return {
            "enabled": self.enabled,
            "limit": self.limit,
            "used": used,
            "remaining": max(0, self.limit - used) if self.enabled else 0,
            "date": self._date,
            # False after a failed write: the cap is still enforced in memory for this
            # process, but a restart would lose today's count.
            "persisted": not self._persist_failed,
        }


class SessionTokenBudget:
    """Per-session token accounting with a hard ceiling."""

    def __init__(self, limit: int, *, max_sessions: int = 2000) -> None:
        if limit < 0:
            raise ValueError("token budget must not be negative")
        if max_sessions <= 0:
            raise ValueError("max_sessions must be positive")
        self.limit = limit
        self.max_sessions = max_sessions
        self._used: OrderedDict[str, int] = OrderedDict()

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def used(self, session_key: str) -> int:
        return self._used.get(session_key, 0)

    def remaining(self, session_key: str) -> int:
        if not self.enabled:
            return 0
        return max(0, self.limit - self.used(session_key))

    def exceeded(self, session_key: str) -> bool:
        """True when this session has already spent its budget.

        Checked *before* the model call: a ceiling that acts after the expensive call
        is a report, not a stop.
        """
        return self.enabled and self.used(session_key) >= self.limit

    def charge(self, session_key: str, tokens: int) -> int:
        """Add usage and return the session's new total."""
        if not self.enabled or tokens <= 0:
            return self.used(session_key)
        total = self._used.get(session_key, 0) + int(tokens)
        self._used[session_key] = total
        self._used.move_to_end(session_key)
        while len(self._used) > self.max_sessions:
            self._used.popitem(last=False)
        return total

    def reset(self, session_key: str) -> None:
        self._used.pop(session_key, None)
