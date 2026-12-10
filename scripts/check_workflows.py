"""CI supply chain gate: every third-party action pinned to a commit SHA.

A tag is a mutable reference. The measured failure mode is not hypothetical: in March
2026 an attacker force-pushed 76 of 77 tags on a popular scanner action to code that
exfiltrated credentials, leaving only the commit SHA pointing at the real head. A
workflow pinned to ``@v0.35.0`` pulled the malicious commit; one pinned to the SHA did
not. Tags are also what a maintainer moves when they release, so "it worked last week"
proves nothing about today.

Two rules, both readable from the YAML alone:

1. Every ``uses:`` is either a local path (``./...``), a digest-pinned image
   (``docker://...@sha256:...``), or ``owner/repo@<40 hex>``. A branch, a tag, or a
   short SHA fails.
2. The workflow declares top-level ``permissions:``. GitHub's default token is
   read/write on several scopes; a workflow that never says what it needs silently
   takes all of it, and every action in it inherits that.
3. No ``pull_request_target`` trigger, and no checkout of
   ``github.event.pull_request.head.*``. Both are the same defect in different
   spellings: running the pull request's code next to the base repository's secrets.
   The review workflow reads PRs as text (``gh pr diff`` + ``git archive``) precisely
   so it never needs either.

``permissions:`` is not checked for specific values — a job that must comment on a PR
needs ``pull-requests: write``. The rule is that the surface is *declared* where a
reader can see it, not inferred from the default.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"

_USE = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_DOCKER_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
_PERMISSIONS = re.compile(r"^permissions:\s*$")
#: `pull_request_target` runs with the base repository's secrets. Any workflow that
#: checks out or installs the PR head under it executes attacker code next to them.
_TARGET = re.compile(r"^\s*(?:-\s+)?pull_request_target:\s*")
#: Checking out the PR head is what turns a `pull_request` job into "run the fork's
#: code". ``head.repo.full_name`` is the opposite — it is the comparison a workflow
#: uses to *refuse* forks — so only the ref-selecting fields are matched.
_HEAD_REF = re.compile(r"github\.event\.pull_request\.head\.(sha|ref)\b")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    code: str
    detail: str

    def render(self) -> str:
        return f"[FAIL] {self.code} {self.path}:{self.line}  {self.detail}"


def scan_workflow(text: str, path: str) -> list[Finding]:
    findings: list[Finding] = []
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if _TARGET.match(line):
            findings.append(
                Finding(
                    path,
                    number,
                    "workflow.pull_request_target",
                    "该事件带基础仓库 secrets 运行；PR 代码一旦被 checkout/安装即是泄露路径",
                )
            )
        if _HEAD_REF.search(line):
            findings.append(
                Finding(
                    path,
                    number,
                    "workflow.pr_head_ref",
                    "检出 PR 头会让后续安装步骤执行 PR 代码；需要读 PR 时用 git archive 当文本处理",
                )
            )
        match = _USE.match(line)
        if match is None:
            continue
        target = match.group(1).strip("'\"")
        if target.startswith("./"):
            continue  # a workflow in this repository: the same commit is the pin
        if target.startswith("docker://"):
            if not _DOCKER_DIGEST.search(target):
                findings.append(
                    Finding(path, number, "workflow.docker_digest", f"{target} 需要用 @sha256:<digest>")
                )
            continue
        ref = target.rpartition("@")[2] if "@" in target else ""
        if not _SHA.match(ref):
            findings.append(
                Finding(
                    path,
                    number,
                    "workflow.sha_pin",
                    f"{target} 不是 40 位 commit SHA（tag/分支可被强推覆盖）",
                )
            )

    if not any(_PERMISSIONS.match(line) for line in text.splitlines()):
        findings.append(
            Finding(
                path,
                1,
                "workflow.permissions",
                "缺少顶层 permissions:，工作流会拿到默认的读写令牌",
            )
        )
    return findings


def workflows() -> list[Path]:
    return sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))


def check(directory: Path = WORKFLOWS) -> list[Finding]:
    findings: list[Finding] = []
    for path in sorted(directory.glob("*.yml")) + sorted(directory.glob("*.yaml")):
        findings.extend(
            scan_workflow(path.read_text(encoding="utf-8", errors="replace"), path.name)
        )
    return findings


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    findings = check()
    if not findings:
        print(f"[ok  ] workflows  {len(workflows())} 个文件：动作全部钉 SHA，permissions 已声明")
        return 0
    for finding in findings:
        print(finding.render())
    print(f"\nworkflow 门禁：{len(findings)} 项失败")
    return 1


if __name__ == "__main__":
    sys.exit(main())
