"""Sliding-window rate limiting for abuse detection.

Rate limiting is an authorization control here, not just a politeness measure:
`/forget 1..N` enumeration, `/recall` probing for another group's data, and
repeated injection attempts are all detectable as *bursts of denied actions*.
Limiting the attempt rate is what stops a brute-force walk from succeeding in
the window between two operator config updates.

Sliding window (not fixed window) because a fixed window lets an attacker send
the full budget at 00:59 and again at 00:01 — 2x the intended rate at the seam.
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from dataclasses import dataclass

#: Keys kept per limiter before the least-recently-used bucket is dropped.
#:
#: The login paths key buckets by values an unauthenticated caller chooses (the
#: username string), so without a cap ``_hits`` grows with every invented name: a
#: trivial memory-exhaustion path on the one endpoint that must stay up. Eviction is
#: the deliberate trade: under that pressure the oldest key loses its history and
#: gets a fresh budget, which is worse than counting and far better than growing
#: without bound.
DEFAULT_MAX_KEYS = 5000


@dataclass(slots=True)
class LimitResult:
    allowed: bool
    remaining: int
    retry_after: float = 0.0

    @property
    def limited(self) -> bool:
        return not self.allowed


class SlidingWindowLimiter:
    """Per-key sliding window counter."""

    def __init__(
        self, *, limit: int, window_seconds: float, max_keys: int = DEFAULT_MAX_KEYS
    ) -> None:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if max_keys <= 0:
            raise ValueError("max_keys must be positive")
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def check(self, key: str, *, now: float | None = None) -> LimitResult:
        ts = time.time() if now is None else now
        bucket = self._hits.get(key)
        if bucket is None:
            # Evict *before* inserting. ``prune`` treats an empty bucket as stale, so
            # evicting after the insert would delete the brand-new key and every hit
            # after that would land in a deque nobody owns (measured: the limit stopped
            # applying entirely, which reads as "unbounded" rather than "broken").
            self._evict(ts)
            bucket = deque()
            self._hits[key] = bucket
        else:
            # Recency order is what eviction reads; a dict does not track access.
            self._hits.move_to_end(key)
        cutoff = ts - self.window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

        if len(bucket) >= self.limit:
            retry_after = max(0.0, self.window - (ts - bucket[0]))
            return LimitResult(allowed=False, remaining=0, retry_after=retry_after)

        bucket.append(ts)
        return LimitResult(allowed=True, remaining=self.limit - len(bucket))

    def peek(self, key: str, *, now: float | None = None) -> LimitResult:
        """Whether `key` is already over its limit, **without recording a hit**.

        For callers that ask "is this actor in a denial burst right now" on every
        message and record a hit only when a denial actually happens (``GuardStage``).
        Calling :meth:`check` there counted every ordinary message against the denial
        budget: nine messages inside one window tripped an enumeration lockout on a
        perfectly normal conversation.
        """
        ts = time.time() if now is None else now
        bucket = self._hits.get(key)
        if bucket is None:
            return LimitResult(allowed=True, remaining=self.limit)
        # Recency order is what eviction reads; peeking counts as use too, or a hot key
        # that only gets peeked would age out and hand itself a fresh budget.
        self._hits.move_to_end(key)
        cutoff = ts - self.window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.limit:
            retry_after = max(0.0, self.window - (ts - bucket[0]))
            return LimitResult(allowed=False, remaining=0, retry_after=retry_after)
        return LimitResult(allowed=True, remaining=self.limit - len(bucket))

    def _evict(self, now: float) -> None:
        """Make room for one new key: prune stale ones, then drop the least recent.

        Called before the insert, so ``max_keys`` is the post-insert ceiling.
        """
        if len(self._hits) < self.max_keys:
            return
        self.prune(now=now)
        while self._hits and len(self._hits) >= self.max_keys:
            self._hits.popitem(last=False)

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)

    def prune(self, *, now: float | None = None) -> int:
        """Drop empty buckets so a long-running process cannot leak memory."""
        ts = time.time() if now is None else now
        cutoff = ts - self.window
        stale = [
            k
            for k, bucket in self._hits.items()
            if not bucket or bucket[-1] < cutoff
        ]
        for k in stale:
            self._hits.pop(k, None)
        return len(stale)
