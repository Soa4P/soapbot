"""The version is declared in six files; this gate is the only thing comparing them.

Each test pins a different failure mode: the six declarations drifting apart, a runtime
module restating the number instead of importing it, and the command itself stopping
being usable as a gate (non-zero exit, or an exception on a missing file).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_version_consistency.py"


def _module():
    spec = importlib.util.spec_from_file_location("check_version_consistency", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_declaration_agrees() -> None:
    found = _module().sources()

    assert found["src/soapbot/__init__.py"] != "<missing>", "没有解析到 __version__"
    assert len(set(found.values())) == 1, found


def test_every_declaration_is_actually_read() -> None:
    """A source list that silently skips a file would pass while that file drifts."""
    found = _module().sources()

    assert set(found) == {
        "pyproject.toml",
        "src/soapbot/__init__.py",
        "webui/package.json",
        "desktop/package.json",
        "desktop/src-tauri/tauri.conf.json",
        "desktop/src-tauri/Cargo.toml",
    }


def test_runtime_code_does_not_restate_the_version() -> None:
    module = _module()
    version = module.sources()["pyproject.toml"]

    assert module.hardcoded(version) == [], (
        "运行时代码应 import __version__，不要写版本字面量"
    )


def test_cli_exits_zero_on_a_consistent_tree() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        cwd=ROOT,
    )

    assert result.returncode == 0, result.stderr


def test_a_released_version_needs_its_changelog_section() -> None:
    """The `[0.1.1]` section was removed from CHANGELOG.md by a later pull request.

    The branch had been assembled from an older base, so its diff "deleted" lines the
    release commit had added, and the squash merge applied that. Nothing compared the
    document with the declared version, so master shipped saying 0.1.1 with no record
    of what 0.1.1 was.
    """
    problems = _module().documentation_problems(
        "0.1.1",
        "## [Unreleased]\n\n## [0.1.0] - 2026-10-28\n",
        "VERSION=0.1.1\n",
    )

    assert len(problems) == 1
    assert "[0.1.1]" in problems[0]


def test_release_commands_must_name_the_declared_version() -> None:
    """The same merge put the release commands back to `0.1.0`.

    Following them verbatim would have produced a `latest.json` whose version does not
    match the artifact — the one document a release is executed from, one release stale.
    """
    module = _module()
    changelog = "## [0.1.1] - 2026-12-12\n"

    stale = module.documentation_problems("0.1.1", changelog, "VERSION=0.1.0\n")
    missing = module.documentation_problems("0.1.1", changelog, "gh release create v0.1.1\n")

    assert len(stale) == 1 and "VERSION=0.1.0" in stale[0]
    assert len(missing) == 1 and "VERSION=" in missing[0]


def test_matching_documents_raise_nothing() -> None:
    problems = _module().documentation_problems(
        "0.1.1",
        "## [Unreleased]\n\n## [0.1.1] - 2026-12-12\n\n## [0.1.0] - 2026-10-28\n",
        "VERSION=0.1.1   # 与 pyproject.toml 一致\n",
    )

    assert problems == []
