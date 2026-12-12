"""Workflows must pin actions by commit SHA and ask for the least privilege they need.

Two failure modes this closes (audit S-DEP-09), both invisible in review because the
file looks unchanged afterwards:

* **A tag is mutable.** ``uses: actions/checkout@v7`` resolves at run time; whoever can
  move that tag — the action's author, or anyone who compromises the repository — chooses
  what runs with this repository's token. A commit SHA cannot move.
* **No top-level ``permissions:`` inherits the repository default**, which on older
  settings is read/write. A compromised step could then push to the branch it is testing.

The interesting asymmetry: the *release* job legitimately needs ``contents: write``, and
that is fine — scoped to the job, so a test step in another job cannot publish.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

#: `uses: owner/repo@<ref>` plus an optional `# comment`. Local actions (`./…`) and
#: docker references are not tag-pinned and are out of scope.
_USES = re.compile(r"^\s*-?\s*uses:\s*(\S+)(?:\s*#\s*(.*))?$", re.MULTILINE)
_SHA = re.compile(r"^[0-9a-f]{40}$")


def test_there_is_something_to_check() -> None:
    assert WORKFLOWS, "没有找到任何 workflow"


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_every_action_is_pinned_to_a_commit(workflow: Path) -> None:
    text = workflow.read_text(encoding="utf-8")
    offenders: list[str] = []
    for target, comment in _USES.findall(text):
        if target.startswith("./") or target.startswith("docker://"):
            continue
        _, _, ref = target.partition("@")
        if not _SHA.match(ref):
            offenders.append(target)
        elif not (comment or "").strip():
            # A bare SHA is unmaintainable: the reader cannot tell v7 from v5, and the
            # next person "fixes" it back to a tag.
            offenders.append(f"{target} (缺版本注释)")
    assert not offenders, f"{workflow.name} 有未钉住/未注释的 action：{offenders}"


def test_ci_defaults_to_read_only_and_cannot_publish() -> None:
    """CI must not be able to cut a release, and must not hold a token that could.

    There used to be a `release` job with `contents: write`. It was unreachable — the
    workflow's `push` filter lists *branches*, so a tag never started it — and it was
    wrong even if it had run: the updater key never enters CI, so a CI-published release
    could only be the unsigned half, and it would take `releases/latest` away from the
    signed one (clients would then 404 on `latest.json` and report "no update" forever).
    Releases are cut on the maintainer's machine; this test pins that CI has no write
    scope left to publish with.
    """
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    top = re.search(r"^permissions:\s*\n((?:\s{2,}.*\n)+)", text, re.MULTILINE)
    assert top, "ci.yml 没有顶层 permissions，继承仓库默认值（可能是读写）"
    assert "contents: read" in top.group(1)
    assert "contents: write" not in text, (
        "发布不在 CI（更新签名私钥不入库/不入 CI）：ci.yml 不应再有 contents: write"
    )
    assert "gh release create" not in text, "CI 不应创建 release"


def test_ai_review_keeps_its_own_scoped_permissions() -> None:
    """It holds a model key: the one workflow that *must* be reviewed by eye."""
    text = (ROOT / ".github" / "workflows" / "ai-review.yml").read_text(encoding="utf-8")
    assert re.search(r"^permissions:\s*\n\s+contents:\s*read", text, re.MULTILINE)
    # Writing to the PR is the deliverable; anything beyond that is not.
    granted = re.findall(r"^\s{2}(\w[\w-]*):\s*(read|write)", text, re.MULTILINE)
    writes = {name for name, level in granted if level == "write"}
    assert writes <= {"pull-requests", "issues"}, f"ai-review 申请了额外写权限：{writes}"


def test_ai_review_runs_on_pull_request_not_pull_request_target() -> None:
    """GitHub blocks `pull_request_target` by default in public repos since 2026-12-02.

    The only symptom is `startup_failure` with zero jobs — no logs, no annotation — and
    it silently removed the `review` check the master ruleset requires, which blocked
    every merge. A four-way probe on this repository isolated the event: the same file
    on `pull_request` starts, while copies without `permissions`, without `concurrency`
    and without the draft `if` all still failed. Pin the trigger so the next
    "modernise the YAML" edit cannot bring the outage back.
    """
    text = (ROOT / ".github" / "workflows" / "ai-review.yml").read_text(encoding="utf-8")
    assert re.search(r"^on:\s*\n\s+pull_request:", text, re.MULTILINE)
    assert "pull_request_target:" not in text, (
        "pull_request_target 在公开仓库默认被 GitHub 阻止（2026-12-02 起），"
        "只会得到 startup_failure 和零 job"
    )


def test_fork_prs_do_not_spend_the_review_key() -> None:
    """A model key must never be reachable from a fork's push.

    `pull_request` already withholds repository secrets from fork PRs; the model steps
    are gated in the file as well, so a future event change that re-arms secrets cannot
    silently start paid reviews for strangers (audit S-DEP-10). The fork path still
    says why — as an annotation, because a fork token is read-only and cannot comment —
    so the operator knows a human is needed rather than seeing a silent green check.
    """
    text = (ROOT / ".github" / "workflows" / "ai-review.yml").read_text(encoding="utf-8")
    fenced = "github.event.pull_request.head.repo.full_name == github.repository"
    for step in ("Read the diff as text", "Materialise the PR tree as text", "Ask the model"):
        start = text.index(f"- name: {step}")
        header = text[start : start + 400]
        assert fenced in header, f"{step} 没有被 fork 条件拦住"
    # ... and the fork path says why, instead of passing silently.
    assert "Fork PRs are not auto-reviewed" in text
    fork_step = text[text.index("Fork PRs are not auto-reviewed") :][:700]
    assert "::notice" in fork_step


def test_the_review_script_has_a_deterministic_injection_guard() -> None:
    """Prompt injection must not be the only thing between a PR and `ai:safe`."""
    script = (ROOT / "scripts" / "ai_review.py").read_text(encoding="utf-8")
    assert "scan_reviewer_injection" in script
    assert "_forced_unsafe_reasons" in script
    # The v2 path and the diff-only fallback both consult it.
    assert script.count("scan_reviewer_injection(") >= 2
