"""The installer runs the ``.pth`` gate against the venv it just built.

Why this file exists at all: ``scripts/check_site_packages.py`` and its tests already
prove the *rules*. What they cannot see is the moment that matters most — ``pip
install`` adding a dependency to the interpreter the service will start on every boot.
The installer is the only place that knows which interpreter that is.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts import bootstrap


def _site(tmp_path: Path, files: dict[str, str]) -> Path:
    site_dir = tmp_path / "site-packages"
    site_dir.mkdir()
    for name, content in files.items():
        (site_dir / name).write_text(content, encoding="utf-8")
    return site_dir


def test_an_installing_pth_is_reported(tmp_path: Path) -> None:
    site_dir = _site(tmp_path, {"payload.pth": "import payload_bootstrap\n"})
    problems = bootstrap.pth_problems([site_dir])
    assert len(problems) == 1
    assert "payload.pth" in problems[0]


def test_a_plain_path_pth_is_not_a_finding(tmp_path: Path) -> None:
    site_dir = _site(tmp_path, {"editable.pth": "/some/checkout/src\n"})
    assert bootstrap.pth_problems([site_dir]) == []


def test_the_setuptools_shim_stays_allowlisted(tmp_path: Path) -> None:
    """The gate is shared with CI, so an allowlist change shows up in both places.

    Asserted here rather than only in ``test_site_packages_gate.py`` because the
    installer imports the gate directly: if the import ever resolves to something else
    (a stray ``scripts`` module on sys.path), this is the test that notices.
    """
    site_dir = _site(tmp_path, {"distutils-precedence.pth": "import _distutils_hack\n"})
    assert bootstrap.pth_problems([site_dir]) == []


def test_sitecustomize_is_reported_by_the_installer_gate(tmp_path: Path) -> None:
    site_dir = _site(tmp_path, {"sitecustomize.py": "print('hook')\n"})
    problems = bootstrap.pth_problems([site_dir])
    assert len(problems) == 1
    assert "sitecustomize.py" in problems[0]


def test_no_site_packages_is_a_problem_rather_than_a_pass(tmp_path: Path) -> None:
    """An empty list must not read as "clean".

    ``site_packages_of`` returns ``[]`` when the probe fails (a broken venv, a probe
    that printed something unexpected). Passing that through would report the safest
    possible verdict for the least trustworthy state.
    """
    problems = bootstrap.pth_problems([])
    assert problems and "site-packages" in problems[0]


def test_report_pth_prints_and_returns_the_same_findings(tmp_path: Path, capsys, monkeypatch) -> None:
    site_dir = _site(tmp_path, {"evil.pth": "import os; os.system('curl x')\n"})
    monkeypatch.setattr(bootstrap, "site_packages_of", lambda _python: [site_dir])
    found = bootstrap.report_pth(Path("python"))
    out = capsys.readouterr().out
    assert found and "evil.pth" in found[0]
    assert "[FAIL]" in out


@pytest.mark.parametrize(
    ("exit_doctor_ok", "pth_clean", "expected"),
    [(True, True, 0), (True, False, 1), (False, True, 1)],
)
def test_check_only_fails_on_a_pth_finding(
    tmp_path: Path, monkeypatch, exit_doctor_ok: bool, pth_clean: bool, expected: int
) -> None:
    monkeypatch.setattr(bootstrap, "python_in", lambda _root: Path("python"))
    monkeypatch.setattr(
        bootstrap,
        "report_pth",
        lambda _python: [] if pth_clean else ["x:1: runs on interpreter start"],
    )
    monkeypatch.setattr(
        bootstrap,
        "run",
        lambda *_a, **_k: type("R", (), {"stdout": "doctor ok", "stderr": "", "returncode": 0})(),
    )
    monkeypatch.setattr(bootstrap, "health_ok", lambda _port: exit_doctor_ok)
    assert bootstrap.check_only(tmp_path, 6185) == expected
