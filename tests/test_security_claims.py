"""The security claims in SECURITY.md must match the code, including its gaps.

Why this exists
---------------
A security document is most dangerous where it is *slightly* true. "Traces are kept"
reads the same whether the ring holds 500 entries for a process or a database holds six
months of them. The claims added here have one real gap (no token budget); the point of
this file is that turning a gap into a pass — or turning "summary metadata" into "full
traces" — fails the suite.

Nothing here starts a service or touches the database: text assertions, one
source-order assertion, one budget-scope assertion, and in-memory trace checks.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECURITY = ROOT / "SECURITY.md"

#: Statements that must survive future edits. Each is a fact about this repository,
#: not a wish: most are implemented, the rest are the gaps (and their boundaries) we
#: refuse to paper over.
REQUIRED_CLAIMS = (
    "提示最终会被提取",
    "不依赖提示保密",
    "输出侧过滤",
    "重启即丢",
    "不可回放",
    "默认保留 180 天",
    "它存的是摘要，不是轨迹",
    "没有会话累积上限",
    "换一个会话就重新开始一份",
    "committed",
    "reserved",
    "request_id",
    "trace_id",
)

CITED_PATH = re.compile(
    r"`((?:src|docs|scripts)/[A-Za-z0-9_./-]+\.(?:py|md|json|sh|ps1))`"
)


def claims_problems(text: str) -> list[str]:
    """Every missing claim, so a rewrite is reported instead of silently accepted."""
    return [claim for claim in REQUIRED_CLAIMS if claim not in text]


def test_document_states_prompts_can_be_extracted() -> None:
    text = SECURITY.read_text(encoding="utf-8")
    assert "## 提示可被提取的假设" in text
    assert claims_problems(text) == []


def test_document_separates_trace_audit_and_budget() -> None:
    text = SECURITY.read_text(encoding="utf-8")
    assert "## 轨迹、审批记录与成本预算的边界" in text
    # The three locations must be named individually; a merged "audit" section is how
    # "we have traces" quietly becomes "we have six months of evidence".
    assert "src/soapbot/core/trace.py" in text
    assert "src/soapbot/security/audit.py" in text
    assert "src/soapbot/budget/store.py" in text


def test_document_records_the_gaps_that_remain() -> None:
    """The document must keep saying which gaps are open, in the present tense.

    The token ceiling exists now, so its old sentence is history — but the boundary it
    leaves (one budget per session, not per deployment) is still a gap. Deleting that
    sentence is how "per session" turns into "per deployment" in a reader's head.
    The trace gap is closed for *metadata* only; the document must keep saying the
    ring is lossy, the durable index is summaries, and nothing is replayable.
    """
    text = SECURITY.read_text(encoding="utf-8")
    # Closed for summaries, open for full traces: both halves must be stated.
    assert "默认保留 180 天" in text
    assert "它存的是摘要，不是轨迹" in text
    assert "重启即丢" in text
    assert "不可回放" in text
    # Closed for one session, open for the deployment: both halves must be stated.
    assert "没有会话累积上限" in text
    assert "换一个会话就重新开始一份" in text


def test_every_cited_path_exists() -> None:
    text = SECURITY.read_text(encoding="utf-8")
    cited = set(CITED_PATH.findall(text))
    assert cited, "the document cites no repository paths"
    missing = [path for path in sorted(cited) if not (ROOT / path).exists()]
    assert not missing, f"SECURITY.md cites paths that do not exist: {missing}"


def test_integrity_check_precedes_the_origin_branch() -> None:
    """Structural validation must run before the origin decides anything."""
    source = (ROOT / "src" / "soapbot" / "security" / "provenance.py").read_text(
        encoding="utf-8"
    )
    well_formed = source.index("well_formed()")
    data_only = source.index("data_only_origin")
    assert well_formed < data_only, "origin branching now runs before validation"


def test_budget_totals_are_scoped_by_session_and_period() -> None:
    source = (ROOT / "src" / "soapbot" / "budget" / "store.py").read_text(
        encoding="utf-8"
    )
    start = source.index("async def _totals")
    body = source[start : start + 3000]
    assert "session_key" in body
    assert "period" in body
    assert "committed" in body and "reserved" in body


def test_trace_summary_denies_recoverability() -> None:
    from types import SimpleNamespace

    from soapbot.core.trace import TraceStore

    # No durable sink: no history at all.
    summary = TraceStore().summary()
    assert summary["historical"] is False
    assert summary["recoverable"] is False
    assert summary["persistence"] == {"enabled": False}

    # With a sink: history exists, but a stored row is a summary, not a replay.
    store = TraceStore()
    store.persistence = SimpleNamespace(stats=lambda: {"enabled": True})
    summary = store.summary()
    assert summary["historical"] is True
    assert summary["recoverable"] is False


def test_rewriting_a_gap_as_covered_is_detected() -> None:
    """The reverse case: if the gap sentence changes, the suite must notice."""
    text = SECURITY.read_text(encoding="utf-8")
    tampered = text.replace("它存的是摘要，不是轨迹", "它存的是完整轨迹")
    assert tampered != text
    assert "它存的是摘要，不是轨迹" in claims_problems(tampered)

    tampered = text.replace(
        "换一个会话就重新开始一份", "所有会话共享同一份预算"
    )
    assert tampered != text
    assert "换一个会话就重新开始一份" in claims_problems(tampered)
