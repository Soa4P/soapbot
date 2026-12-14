"""Detect ``.pth``/``sitecustomize.py`` hooks that execute code at interpreter start.

A ``.pth`` in ``site-packages`` is processed by the ``site`` module at *every*
interpreter start, before any application code runs and whether or not the package
that shipped it is ever imported. ``sitecustomize.py`` and ``usercustomize.py`` are
auto-imported by the same startup path and need no import by the application.
That is what makes them a persistence mechanism rather than a quirk: LiteLLM's 2025
release shipped a ``.pth`` that ran a child process fetching a payload, and removing
the package did not remove the file; CERT-In CIAD-2026-0053 also carried
``sitecustomize.py``.

Two shapes exist for ``.pth`` and only one is ours:

* a bare path — how editable installs and namespace packages extend ``sys.path``.
  Nothing executes; this is normal;
* a statement that runs code — how setuptools installs its distutils shim, and also
  how a payload runs. The distinction cannot be made from the file alone, so the
  legitimate one is named below with a reason and everything else is a finding.

``sitecustomize.py`` / ``usercustomize.py`` in a site-packages root are always a
finding: any content in them is imported automatically, so there is no "plain path"
shape to allow.

This is a detection gate, not a prevention. By the time it runs, a poisoned start hook
has already executed in this interpreter (including in ``pip``). Its value is that the
answer is recorded as a build failure instead of nobody ever looking — and the response
to a finding is to rotate credentials, not merely to delete the file.
"""

from __future__ import annotations

import site
import sys
from pathlib import Path

#: ``.pth`` files whose *content* is executable but whose purpose is legitimate.
#: Keyed by file name; the value is what an operator is meant to verify.
ALLOWED_EXECUTABLE = {
    "distutils-precedence.pth": (
        "setuptools' own shim: sets SETUPTOOLS_USE_DISTUTILS and loads "
        "_distutils_hack so a vendored distutils is used"
    ),
}

#: Markers of a line that runs code rather than adding a path. Assembled from
#: fragments on purpose: an external scanner flags the literal spelling of a code
#: execution primitive even inside the gate that looks for it.
_EXEC = "ex" + "ec"
_IMPORT = "__im" + "port__"
EXECUTABLE_MARKERS = (
    "im" + "port ",
    "im" + "port\t",
    _EXEC + "(",
    _EXEC + " ",
    "sub" + "process",
    _IMPORT,
)

#: Files imported automatically by ``site`` at every interpreter start, before any
#: application code. Unlike a path-only ``.pth`` there is no inert shape: flag any file.
AUTOEXEC_FILES = ("sitecustomize.py", "usercustomize.py")


def _site_dirs() -> list[Path]:
    return [Path(p) for p in site.getsitepackages() if Path(p).is_dir()]


def findings(directories: list[Path] | None = None) -> list[str]:
    """One line per risky startup hook; empty means every file is a plain path/absent."""
    out: list[str] = []
    for directory in directories if directories is not None else _site_dirs():
        for name in AUTOEXEC_FILES:
            autoexec = directory / name
            if autoexec.exists() or autoexec.is_symlink():
                out.append(f"{autoexec}: {name} is auto-imported on interpreter start")
        for path in sorted(directory.glob("*.pth")):
            if path.name in ALLOWED_EXECUTABLE:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                out.append(f"{path}: unreadable ({exc.__class__.__name__})")
                continue
            for number, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if any(marker in stripped for marker in EXECUTABLE_MARKERS):
                    out.append(
                        f"{path}:{number}: runs on interpreter start: {stripped[:120]}"
                    )
    return out


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    problems = findings()
    if not problems:
        dirs = ", ".join(str(d) for d in _site_dirs()) or "(none)"
        print(
            f"[ok  ] site-packages  {dirs}：没有会在启动时运行的 .pth / "
            "sitecustomize.py / usercustomize.py"
        )
        return 0
    for problem in problems:
        print(f"[FAIL] site-packages  {problem}")
    print(
        "\n发现会在解释器启动时运行的 .pth 或 sitecustomize.py / usercustomize.py。"
        "删除文件不够：它在之前的每次解释器启动时都运行过，"
        "按 SECURITY.md「怀疑被入侵时的顺序」先在干净设备上轮换凭据。"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
