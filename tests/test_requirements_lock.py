"""The hash lock gate: it must catch drift, and it must not pass a lock without hashes.

Each test exercises one failure the gate exists for. The reverse cases matter more than
the happy path: a gate that only prints [ok] on the real file is indistinguishable from
a gate that never runs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.check_requirements_lock import findings, main, parse_lock

REPO = Path(__file__).resolve().parents[1]

LOCK = """\
# header
anyio==4.16.0 \\
    --hash=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \\
    --hash=sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
    # via fastapi
fastapi==0.162.5 \\
    --hash=sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc
    # via -r requirements.in
"""

REQS = """\
# direct pins
fastapi==0.162.5
anyio==4.16.0
"""


def test_a_matching_lock_passes() -> None:
    assert findings(LOCK, REQS) == []
    assert set(parse_lock(LOCK)) == {"anyio", "fastapi"}


def test_a_missing_requirement_is_reported() -> None:
    problems = findings(LOCK, REQS + "httpx==0.28.1\n")
    assert any("httpx" in p and "missing" in p for p in problems)


def test_a_version_drift_is_reported() -> None:
    problems = findings(LOCK, REQS.replace("fastapi==0.162.5", "fastapi==0.163.0"))
    assert any("fastapi" in p and "0.163.0" in p for p in problems)


def test_an_entry_without_a_hash_is_reported() -> None:
    lock = LOCK.replace(
        "fastapi==0.162.5 \\\n"
        "    --hash=sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc\n",
        "fastapi==0.162.5\n",
    )
    assert any("no sha256 hash" in p for p in findings(lock, REQS))


def test_a_range_instead_of_a_pin_is_reported() -> None:
    lock = LOCK.replace("anyio==4.16.0", "anyio>=4.0")
    problems = findings(lock, REQS.replace("anyio==4.16.0", "anyio==4.16.0"))
    assert any("not exactly pinned" in p for p in problems)


def test_a_duplicate_entry_is_reported() -> None:
    lock = LOCK + "anyio==4.16.0 \\\n"
    lock += "    --hash=sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd\n"
    assert any("appears 2 times" in p for p in findings(lock, REQS))


def test_the_real_lock_covers_every_requirement() -> None:
    """The committed pair must be clean; this is the case CI runs."""
    assert main([]) == 0


def test_extras_in_a_requirement_do_not_change_its_name() -> None:
    lock = LOCK.replace("fastapi==0.162.5", "uvicorn[standard]==0.54.0")
    problems = findings(lock, REQS.replace("fastapi==0.162.5", "uvicorn[standard]==0.54.0"))
    assert not any("uvicorn" in p for p in problems)


def test_the_gate_reads_the_files_it_claims_to() -> None:
    """A gate pointed at the wrong directory would pass forever; the paths are real."""
    assert (REPO / "requirements.lock").is_file()
    assert (REPO / "requirements.in").is_file()


# --------------------------------------------------------------- installer wiring


def _fake_venv(root: Path) -> Path:
    import os

    python = (
        root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    )
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    return python


def _record(monkeypatch) -> list[list[str]]:
    from scripts import bootstrap

    calls: list[list[str]] = []

    def fake_run(*args, **_kwargs):
        calls.append([str(a) for a in args])
        return type("R", (), {"stdout": "", "stderr": "", "returncode": 0})()

    monkeypatch.setattr(bootstrap, "run", fake_run)
    monkeypatch.setattr(bootstrap, "say", lambda *_a, **_k: None)
    return calls


def test_require_hashes_installs_from_the_lock_then_the_project_without_deps(
    tmp_path: Path, monkeypatch
) -> None:
    from scripts import bootstrap

    _fake_venv(tmp_path)
    (tmp_path / "requirements.lock").write_text("anyio==4.16.0 \\\n", encoding="utf-8")
    calls = _record(monkeypatch)

    bootstrap.ensure_venv(tmp_path, [], require_hashes=True)

    joined = [" ".join(call) for call in calls]
    assert any("--require-hashes" in line and "requirements.lock" in line for line in joined)
    project = [line for line in joined if " -e ." in line]
    assert project and "--no-deps" in project[0], (
        "letting pip resolve the project's deps again would undo the lock"
    )


def test_require_hashes_refuses_extras_it_cannot_cover(tmp_path: Path, monkeypatch) -> None:
    """A flag that silently does nothing is worse than a flag that explains itself."""
    from scripts import bootstrap

    _fake_venv(tmp_path)
    (tmp_path / "requirements.lock").write_text("anyio==4.16.0 \\\n", encoding="utf-8")
    _record(monkeypatch)

    with pytest.raises(SystemExit):
        bootstrap.ensure_venv(tmp_path, ["voice"], require_hashes=True)


def test_require_hashes_needs_the_lock_to_exist(tmp_path: Path, monkeypatch) -> None:
    from scripts import bootstrap

    _fake_venv(tmp_path)
    _record(monkeypatch)

    with pytest.raises(SystemExit):
        bootstrap.ensure_venv(tmp_path, [], require_hashes=True)


# ------------------------------------------------------- index confusion (dependency)


def test_no_extra_index_url_is_configured_anywhere() -> None:
    """A second index turns "highest version wins" into an attacker-chosen install.

    ``--extra-index-url`` makes pip consider the public PyPI *alongside* a private
    index and take the highest version from either. An attacker who registers the
    internal package name publicly with a higher version wins the install — the
    MAL-2026-17198 / Langflow shape. This repository installs only the default index
    plus the local editable project, so the flag must not appear in code, workflows or
    deploy scripts (a copy-paste into one is the realistic regression).
    """
    import re

    needle = re.compile(r"--extra-index-url|--index-url\s+http(?!s?://pypi\.org)")
    roots = [REPO / "scripts", REPO / "deploy", REPO / ".github" / "workflows"]
    files = [REPO / "requirements.txt", REPO / "requirements.lock", REPO / "pyproject.toml"]
    files += [
        path for root in roots if root.is_dir() for path in root.rglob("*") if path.is_file()
    ]

    offenders: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if needle.search(line):
                offenders.append(f"{path.relative_to(REPO)}:{number}")
    assert offenders == [], offenders


# ------------------------------------------------- audit exceptions (dependency)


def _ignored_vulns(workflow: Path) -> tuple[set[str], bool]:
    """The advisory ids a workflow ignores, and whether any ignore carries none.

    Every spelling ``pip-audit`` accepts is read: the flag with a space or an ``=``,
    and any advisory-id shape (CVE, GHSA, PYSEC). Matching one spelling only would
    make "exactly the reviewed set" a statement about this regex, not about the
    workflows. An ignore with no readable id — the environment variable that carries
    the same list, or a flag with nothing after it — is reported through the second
    element: it silences something and the test cannot know what, so it may not exist.
    """
    import re

    ignore = re.compile(r"--ignore-vuln[=\s]+([A-Za-z0-9:._-]+)|(PIP_AUDIT_IGNORE_VULNS)")
    ids: set[str] = set()
    opaque = False
    for line in workflow.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#"):
            continue
        for match in ignore.finditer(line):
            if match.group(1) is None:
                opaque = True
            else:
                ids.add(match.group(1))
    return ids, opaque


def _pinned(package: str) -> str:
    import re

    text = (REPO / "requirements.txt").read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(package)}==(\S+)$", text, flags=re.MULTILINE)
    assert match is not None, f"{package} 不在 requirements.txt 里"
    return match.group(1)


#: The reviewed audit exceptions: advisory -> (package, last version it affects).
#:
#: CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9, 2026-12-22): Pillow's ImageMath integer divide
#: and modulo trap on INT32_MIN with a -1 divisor. Every release through 13.0.0 is
#: affected and none was fixed when it was published, so an upgrade was not an option.
#: ``PIL.ImageMath`` is the only module that reaches that C code, and nothing in this
#: repository uses it — that is the whole reason the exception is acceptable, which is
#: why the next two tests exist rather than just a comment.
AUDIT_EXCEPTIONS = {"CVE-2026-137940": ("pillow", "13.0.0")}

#: The only entry point into the code each exception lives in.
EXCEPTION_ENTRY_POINTS = {"CVE-2026-137940": "ImageMath"}


def test_the_workflows_ignore_exactly_the_reviewed_advisories() -> None:
    """An audit exception is a decision, not a flag added to get a pipeline green.

    Every workflow file is read, in every spelling, so the claim is about the
    workflows and not about the pattern looking for it. The blocking step and the
    weekly job must carry the same set: they audit different things (the installed
    environment and the pinned list), but an exception is about one advisory, so it
    is the same in both or one of them is not saying what it seems to say.
    """
    workflows = REPO / ".github" / "workflows"
    seen = {path.name: _ignored_vulns(path) for path in sorted(workflows.glob("*.yml"))}
    opaque = sorted(name for name, (_, unreadable) in seen.items() if unreadable)
    assert opaque == [], f"这些工作流里有读不出编号的豁免：{opaque}"
    ignored = {vuln for ids, _ in seen.values() for vuln in ids}
    assert ignored == set(AUDIT_EXCEPTIONS)
    assert seen["ci.yml"][0] == seen["audit.yml"][0]


def test_an_ignored_advisory_cannot_be_reached() -> None:
    """The reason each exception stands is that nothing here runs the affected code.

    A module that starts using the entry point makes that untrue, so the exception has
    to be looked at again — before that module merges, not after an incident. The scan
    is a plain substring over every Python file outside ``tests``, comments included
    (the same convention as the ``request.url`` gate): a mention is cheap to reword,
    and a scan that parses imports misses the aliases. It is a guard against an
    ordinary import slipping in, not against code written to hide one — someone who
    can write that here has no need of this advisory.
    """
    entry_points = tuple(EXCEPTION_ENTRY_POINTS.values())
    offenders: list[str] = []
    for root in (REPO / "src", REPO / "scripts", REPO / "examples"):
        for path in sorted(root.rglob("*.py")):
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for number, line in enumerate(lines, 1):
                if any(entry in line for entry in entry_points):
                    offenders.append(f"{path.relative_to(REPO)}:{number}")
    assert offenders == [], offenders


def test_an_exception_is_dropped_once_the_pin_moves() -> None:
    """Each exception exists because there was no fixed release to move to.

    The table records the last version the advisory affects. A pin that leaves it means
    the dependency was upgraded, so the ignore is now only hiding the audit.
    """
    for vuln, (package, last_affected) in AUDIT_EXCEPTIONS.items():
        pin = _pinned(package)
        assert pin == last_affected, (
            f"{package} 的钉住版本从 {last_affected} 变成了 {pin}：高于它则已含 {vuln} 的修复，"
            "请从 ci.yml 与 audit.yml 删掉 --ignore-vuln 并删掉本表这一项；"
            "否则依赖仍受影响，例外继续成立，只需更新本表里的版本"
        )
