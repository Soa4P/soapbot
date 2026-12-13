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
