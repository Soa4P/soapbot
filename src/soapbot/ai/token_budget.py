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

import re
from collections import OrderedDict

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
