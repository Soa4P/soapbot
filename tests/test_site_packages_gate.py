"""The ``.pth`` gate has to fail on an executable file, and not on setuptools' shim.

Every assertion builds a throwaway site-packages directory: the real one is the
interpreter's, and a test that pointed there would report the machine it runs on
instead of the rule.
"""

from __future__ import annotations

from pathlib import Path

from scripts.check_site_packages import ALLOWED_EXECUTABLE, findings


def _site(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, body in files.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    return tmp_path


def test_a_path_only_file_is_normal(tmp_path: Path) -> None:
    """Editable installs and namespace packages extend sys.path this way."""
    site_dir = _site(tmp_path, {"_editable_impl_demo.pth": "/opt/demo/src\n"})

    assert findings([site_dir]) == []


def test_an_importing_file_is_a_finding(tmp_path: Path) -> None:
    site_dir = _site(tmp_path, {"evil.pth": "import evil_bootstrap\n"})

    problems = findings([site_dir])

    assert len(problems) == 1
    assert "evil.pth:1" in problems[0]


def test_a_child_process_is_a_finding(tmp_path: Path) -> None:
    site_dir = _site(tmp_path, {"beacon.pth": "import os; os.system('curl x')\n"})

    assert len(findings([site_dir])) == 1


def test_the_setuptools_shim_is_allowed_by_name(tmp_path: Path) -> None:
    """It really does import something; the finding would be a false positive."""
    name = next(iter(ALLOWED_EXECUTABLE))
    site_dir = _site(tmp_path, {name: "import _distutils_hack\n"})

    assert findings([site_dir]) == []


def test_a_comment_is_not_a_finding(tmp_path: Path) -> None:
    site_dir = _site(tmp_path, {"notes.pth": "# this line mentions import but is inert\n"})

    assert findings([site_dir]) == []


def test_the_scan_covers_every_file_in_the_directory(tmp_path: Path) -> None:
    site_dir = _site(
        tmp_path,
        {
            "_editable.pth": "/opt/src\n",
            "a.pth": "import a\n",
            "b.pth": "import b\n",
        },
    )

    assert len(findings([site_dir])) == 2


def test_sitecustomize_and_usercustomize_are_findings(tmp_path: Path) -> None:
    """``site`` auto-imports these at interpreter start — no inert form exists."""
    for name in ("sitecustomize.py", "usercustomize.py"):
        site_dir = tmp_path / name.replace(".py", "")
        site_dir.mkdir()
        (site_dir / name).write_text("print('hook')\n", encoding="utf-8")

        problems = findings([site_dir])

        assert len(problems) == 1, name
        assert name in problems[0]
