"""Bilibili write surface: comment, dynamic, like, coin — with the guardrails built in.

Why this is a separate module from :mod:`soapbot.bilibili.client`
-----------------------------------------------------------------
The read client is deliberately cookie-less up to ``l2``; ``l3`` is rejected there.
The write surface is the one place the host acts with the operator's own login state,
so it gets its own object, its own capability (``bilibili_write``, approved separately
from read) and its own switch (``SOAPBOT_BILI_WRITE_ENABLED``, off by default).

The guardrails are the checklist from the bili-cli review
(``docs/reference-batch9-evaluation.md`` §3), made structural instead of advisory:

* **Per-operation limits** — a minimum interval and an hourly cap per verb
  (comment 10 s / 30 per hour; dynamic 60 s / 5 per hour; like 2 s / 30 per hour).
* **Hard daily caps** — persisted in ``data/bilibili-write.json`` so a restart does
  not refill the budget: comments 30, dynamics 5, likes 40, coins 5 (coins counted
  by *amount*, and one call may not exceed 2 — the same limit the platform UI shows).
* **Explicit confirmation** — every real call needs ``confirm=True``; ``dry_run``
  returns what would be sent without touching the network, so a plugin can show the
  operator a preview first.
* **Risk control stops the flow** — ``-412`` / ``-352`` / HTTP 403/412 raise a
  dedicated error; there is no retry loop, because retrying through a risk control
  is how an account gets flagged harder.
* **Only two hosts, no redirects, fixed UA** — same egress rules as the read client.

What the audit sees
-------------------
The surface records ``bilibili.write`` with the verb, the target id and the text
length. The text itself never enters the audit log, a log line or an error message:
the operator approved a channel, not a transcript of everything the bot ever said.

Login state
-----------
``SOAPBOT_BILI_COOKIE`` (already used by the read surface) must contain both
``SESSDATA`` and ``bili_jct``; the latter is the CSRF token the write endpoints
require. A cookie without it fails with a sentence that says so, instead of a
platform ``-111`` the operator would have to look up.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from soapbot.bilibili.client import (
    API_HOST,
    USER_AGENT,
    BilibiliError,
    BilibiliNotFoundError,
    BilibiliRateLimitedError,
    BilibiliRiskControlError,
    parse_target,
)
from soapbot.config import settings
from soapbot.security.ratelimit import SlidingWindowLimiter

logger = logging.getLogger(__name__)

#: The dynamic (说说) endpoint lives on the vc host. Explicit, and checked again in
#: ``_post``: a destination that comes from anywhere but these constants is refused.
DYNAMIC_HOST = "https://api.vc.bilibili.com"
ALLOWED_WRITE_HOSTS = frozenset({API_HOST, DYNAMIC_HOST})

COMMENT_PATH = "/x/v2/reply/add"
LIKE_PATH = "/x/web-interface/archive/like"
COIN_PATH = "/x/web-interface/coin/add"
VIEW_PATH = "/x/web-interface/view"
DYNAMIC_PATH = "/dynamic_svr/v1/dynamic_svr/create"

MAX_COMMENT_CHARS = 1000
MAX_DYNAMIC_CHARS = 2000
MAX_COIN_PER_CALL = 2


class BilibiliWriteDisabledError(BilibiliError):
    """The write surface is off (switch, capability or missing login state)."""


class BilibiliWriteConfirmError(BilibiliError):
    """A real write was attempted without ``confirm=True``."""


class BilibiliWriteLimitError(BilibiliRateLimitedError):
    """Too soon after the previous call of this verb."""


class BilibiliWriteCapError(BilibiliRateLimitedError):
    """The daily budget for this verb is spent."""


class BilibiliWriteLoginError(BilibiliError):
    """The cookie is missing or lacks the CSRF token the write endpoints need."""


@dataclass(frozen=True, slots=True)
class OpLimits:
    """One write verb's local budget.

    ``per_hour`` is a sliding window; ``per_day`` is a calendar-day cap persisted to
    disk. Both are upper bounds — configuration cannot raise them, only lower them.
    """

    min_interval: float
    per_hour: int
    per_day: int


#: The bili-cli numbers, made structural. Comment: 10 s apart, 30/hour. Dynamic is
#: rarer by nature (a post is visible to followers), so 60 s and 5/hour. Likes and
#: coins are cheap actions that a person can do in bulk, but the daily caps keep a
#: runaway loop from becoming a platform-side pattern.
OP_LIMITS: dict[str, OpLimits] = {
    "comment": OpLimits(min_interval=10.0, per_hour=30, per_day=30),
    "dynamic": OpLimits(min_interval=60.0, per_hour=5, per_day=5),
    "like": OpLimits(min_interval=2.0, per_hour=30, per_day=40),
    "coin": OpLimits(min_interval=5.0, per_hour=10, per_day=5),
}


class WriteLedger:
    """Per-day write counters, persisted so a restart does not refill the budget.

    A JSON file rather than the database because it is small, single-writer state
    that must survive a crash between the platform accepting a write and the process
    exiting — an accepted write that is forgotten by the ledger would be re-spent.

    Writes go through the same atomic replace as the approvals file (temp file in the
    same directory, ``fsync``, ``os.replace``), so a torn file is not a state the
    next start has to interpret.
    """

    _SCHEMA = 1

    def __init__(self, path: Path | None, *, today: Callable[[], str] | None = None) -> None:
        self._path = path
        self._today = today or (lambda: time.strftime("%Y-%m-%d"))
        self._lock = threading.Lock()
        self._date = ""
        self._counts: dict[str, int] = {}

    def _load(self) -> None:
        date = self._today()
        if date == self._date:
            return
        self._date = date
        self._counts = {}
        if self._path is None or not self._path.is_file():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # A corrupt ledger fails closed towards "budget fresh", which is the one
            # direction that risks a second day's worth of writes. Deleting it is
            # worse (the operator loses the record); the caps are also bounded per
            # hour, so the exposure is one burst, not an unbounded loop.
            logger.warning("bilibili write ledger unreadable; starting today's budget fresh")
            return
        if not isinstance(payload, dict) or payload.get("date") != date:
            return
        counts = payload.get("counts")
        if isinstance(counts, dict):
            self._counts = {
                str(k): int(v)
                for k, v in counts.items()
                if isinstance(v, int) and v >= 0
            }

    def _save(self) -> None:
        if self._path is None:
            return
        payload = {"schema": self._SCHEMA, "date": self._date, "counts": self._counts}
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

    def remaining(self, op: str) -> int:
        with self._lock:
            self._load()
            return max(0, OP_LIMITS[op].per_day - self._counts.get(op, 0))

    def spend(self, op: str, amount: int = 1) -> None:
        """Reserve ``amount`` from today's budget or raise :class:`BilibiliWriteCapError`."""
        with self._lock:
            self._load()
            used = self._counts.get(op, 0)
            cap = OP_LIMITS[op].per_day
            if used + amount > cap:
                raise BilibiliWriteCapError(
                    f"{_OP_LABELS[op]}的每日上限（{cap}）已用完，明天再试"
                )
            self._counts[op] = used + amount
            self._save()


_OP_LABELS = {"comment": "评论", "dynamic": "动态", "like": "点赞", "coin": "投币"}


def _csrf_from_cookie(cookie: str) -> str:
    """The ``bili_jct`` value, or ``""``. Header parsing, not regex over the whole jar."""
    for part in (cookie or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name.strip() == "bili_jct":
            return value.strip().strip('"')
    return ""


def _enabled() -> bool:
    return bool(getattr(settings, "bili_write_enabled", False))


class BilibiliWriter:
    """The four write verbs, each behind confirm + local budget + host allow-list."""

    def __init__(
        self,
        *,
        cookie_provider: Callable[[], str],
        ledger: WriteLedger | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        enabled: Callable[[], bool] | None = None,
        clock: Callable[[], float] | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._cookie_provider = cookie_provider
        self._ledger = ledger if ledger is not None else WriteLedger(None)
        self._client_factory = client_factory
        self._enabled = enabled or _enabled
        self._clock = clock or time.monotonic
        self._timeout = timeout
        self._http: httpx.AsyncClient | None = None
        self._lock = threading.Lock()
        self._last_call: dict[str, float] = {}
        self._hourly = {
            op: SlidingWindowLimiter(limit=limits.per_hour, window_seconds=3600.0)
            for op, limits in OP_LIMITS.items()
        }

    # ------------------------------------------------------------------ lifecycle
    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            factory = self._client_factory
            if factory is not None:
                self._http = factory()
            else:
                self._http = httpx.AsyncClient(
                    timeout=self._timeout,
                    follow_redirects=False,
                    trust_env=False,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Referer": "https://www.bilibili.com/",
                    },
                )
        return self._http

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # ------------------------------------------------------------------ public API
    async def write(
        self,
        action: str,
        *,
        target: str = "",
        text: str = "",
        count: int = 1,
        on: bool = True,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """One write verb. ``dry_run`` describes the call; it never touches the network."""
        if action not in OP_LIMITS:
            raise ValueError(f"未知的写操作 {action!r}；可选 {', '.join(OP_LIMITS)}")
        text = str(text or "")

        if action in ("comment", "dynamic") and not text.strip():
            raise ValueError(f"{_OP_LABELS[action]}内容不能为空")
        if action == "comment" and len(text) > MAX_COMMENT_CHARS:
            raise ValueError(f"评论最多 {MAX_COMMENT_CHARS} 字")
        if action == "dynamic" and len(text) > MAX_DYNAMIC_CHARS:
            raise ValueError(f"动态最多 {MAX_DYNAMIC_CHARS} 字")
        if action in ("comment", "like", "coin") and not str(target or "").strip():
            raise ValueError(f"{_OP_LABELS[action]}需要目标（BV 号 / av 号 / 链接）")
        if action == "coin":
            count = int(count)
            if count < 1 or count > MAX_COIN_PER_CALL:
                raise ValueError(f"一次投币 1–{MAX_COIN_PER_CALL} 个")

        plan: dict[str, Any] = {
            "action": action,
            "target": str(target).strip(),
            "chars": len(text),
            "count": count if action == "coin" else 1,
        }
        if dry_run:
            return {"dry_run": True, **plan, "remaining_today": self._ledger.remaining(action)}
        plan["remaining_today"] = self._ledger.remaining(action)

        if not self._enabled():
            raise BilibiliWriteDisabledError(
                "B 站写面未启用：需要 SOAPBOT_BILI_WRITE_ENABLED=true、"
                "插件获批 bilibili_write、并配置含 SESSDATA 与 bili_jct 的 SOAPBOT_BILI_COOKIE"
            )
        cookie = self._cookie_provider()
        if not cookie:
            raise BilibiliWriteDisabledError(
                "没有 B 站登录态：设置 SOAPBOT_BILI_COOKIE（SESSDATA 与 bili_jct）"
            )
        csrf = _csrf_from_cookie(cookie)
        if not csrf:
            raise BilibiliWriteLoginError(
                "SOAPBOT_BILI_COOKIE 里没有 bili_jct，写接口的 CSRF 校验过不去"
            )
        if confirm is not True:
            raise BilibiliWriteConfirmError(
                f"{_OP_LABELS[action]}是写操作，需要 confirm=true；先用 dry_run=true 预览"
            )

        aid = 0
        if action in ("comment", "like", "coin"):
            # Resolved *before* the budget is spent: a typo'd BV number must not burn
            # one of the day's comments on a request that never reaches the platform.
            aid = await self._resolve_aid(str(target), cookie)
        plan["aid"] = aid
        self._check_budget(action, amount=plan["count"])

        if action == "comment":
            payload = await self._post(
                API_HOST,
                COMMENT_PATH,
                {"oid": str(aid), "type": "1", "message": text, "plat": "1", "csrf": csrf},
                cookie,
            )
            return {**plan, "remaining_today": self._ledger.remaining(action),
                    "rpid": payload.get("rpid")}
        if action == "like":
            # The platform spells like=1 / cancel=2, not a boolean.
            await self._post(
                API_HOST,
                LIKE_PATH,
                {"aid": str(aid), "like": "1" if on else "2", "csrf": csrf},
                cookie,
            )
            return {**plan, "remaining_today": self._ledger.remaining(action), "on": bool(on)}
        if action == "coin":
            await self._post(
                API_HOST,
                COIN_PATH,
                {
                    "aid": str(aid),
                    "multiply": str(plan["count"]),
                    "select_like": "0",
                    "csrf": csrf,
                },
                cookie,
            )
            return {**plan, "remaining_today": self._ledger.remaining(action)}
        # dynamic: the vc host, and the only verb that goes there.
        payload = await self._post(
            DYNAMIC_HOST,
            DYNAMIC_PATH,
            {"dynamic": text, "type": "4", "csrf": csrf},
            cookie,
        )
        return {
            **plan,
            "remaining_today": self._ledger.remaining(action),
            "dynamic_id": payload.get("dynamic_id_str") or payload.get("dynamic_id"),
        }

    # ------------------------------------------------------------------ internals
    def _check_budget(self, action: str, *, amount: int) -> None:
        limits = OP_LIMITS[action]
        now = self._clock()
        with self._lock:
            last = self._last_call.get(action, 0.0)
            wait = limits.min_interval - (now - last)
            if last and wait > 0:
                raise BilibiliWriteLimitError(
                    f"{_OP_LABELS[action]}太频繁，请 {int(wait) + 1} 秒后再试"
                )
            result = self._hourly[action].check(action)
            if result.limited:
                raise BilibiliWriteLimitError(
                    f"{_OP_LABELS[action]}每小时最多 {limits.per_hour} 次，"
                    f"请 {int(result.retry_after) + 1} 秒后再试"
                )
        # The ledger spends only after the cheap limits pass: a rejected call must not
        # consume the daily budget, or a plugin retrying a too-fast call would burn a
        # day's allowance without a single write reaching the platform.
        self._ledger.spend(action, amount)
        with self._lock:
            self._last_call[action] = now

    async def _resolve_aid(self, target: str, cookie: str) -> int:
        """bvid / av 号 / 链接 → the numeric ``aid`` the write endpoints take."""
        kind, value = parse_target(target)
        if kind == "av":
            return int(value)
        response = await self._client().get(
            f"{API_HOST}{VIEW_PATH}",
            params={"bvid": value},
            headers={"Cookie": cookie},
        )
        payload = self._payload(response)
        aid = payload.get("aid")
        if not isinstance(aid, int) or aid <= 0:
            raise BilibiliNotFoundError("视频不存在、已删除或不可见")
        return aid

    async def _post(
        self, host: str, path: str, data: dict[str, str], cookie: str
    ) -> dict[str, Any]:
        if host not in ALLOWED_WRITE_HOSTS:
            raise BilibiliError("拒绝向未授权的 B 站主机发请求")
        try:
            response = await self._client().post(
                f"{host}{path}",
                data=data,
                headers={"Cookie": cookie},
            )
        except httpx.HTTPError as exc:
            raise BilibiliError(
                f"B 站连接失败（{type(exc).__name__}），请稍后再试"
            ) from exc
        return self._payload(response)

    @staticmethod
    def _payload(response: httpx.Response) -> dict[str, Any]:
        if response.status_code in (403, 412):
            raise BilibiliRiskControlError("B 站风控拦截了这次写操作，已停止，请稍后再试")
        if response.status_code >= 400:
            raise BilibiliError(f"B 站返回 HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise BilibiliError("B 站返回了无法解析的内容") from exc
        code = int(body.get("code", 0))
        if code == 0:
            data = body.get("data")
            return data if isinstance(data, dict) else {}
        if code in (-412, -352):
            raise BilibiliRiskControlError("B 站风控拦截了这次写操作，已停止，请稍后再试")
        if code == -101:
            raise BilibiliWriteLoginError("B 站说没有登录：Cookie 已过期，请更新 SOAPBOT_BILI_COOKIE")
        if code == -111:
            raise BilibiliWriteLoginError("B 站拒绝了 CSRF 校验：Cookie 里的 bili_jct 不匹配")
        if code == -509:
            raise BilibiliWriteLimitError("B 站要求降低频率，请稍后再试")
        if code in (-404, 62002, 62004):
            raise BilibiliNotFoundError("视频不存在、已删除或不可见")
        raise BilibiliError(f"B 站接口错误（code={code}）")
