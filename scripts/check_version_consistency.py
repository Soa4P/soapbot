#!/usr/bin/env python3
"""Fail when the files that spell the product version disagree.

The version is written in six places that no build tool reconciles: ``pyproject.toml``,
``src/soapbot/__init__.py``, ``webui/package.json``, ``desktop/package.json``,
``desktop/src-tauri/tauri.conf.json`` and ``desktop/src-tauri/Cargo.toml``. A release
that bumps five of them ships a wheel reporting one version, a panel reporting another,
and a desktop shell reporting a third — which stays invisible until someone files a bug
against the wrong number.

Runtime code is not allowed to restate the version at all: it imports ``__version__``.
A literal in a module is precisely how two copies start to drift.

Two documents spell the version as well, and both have been silently undone by a merge
(2026-12-12): the ``[0.1.1]`` section of ``CHANGELOG.md`` and the version in the release
commands of ``docs/desktop-signing.md`` were both removed by a later pull request whose
branch had been assembled from an older base. A squash merge does what the diff says, and
nothing compared the documents with the declared version afterwards. So the same gate now
reads them: a released version must have its changelog section, and the release commands
must name the version that is actually declared.
"""

from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INIT = ROOT / "src" / "soapbot" / "__init__.py"
CHANGELOG = ROOT / "CHANGELOG.md"
SIGNING_DOC = ROOT / "docs" / "desktop-signing.md"
_VERSION_LINE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.M)
#: The release commands name the version once, in a shell variable the rest of the block
#: reuses — one line to bump per release, and one line for this gate to compare.
_DOC_VERSION = re.compile(r"^VERSION=([0-9A-Za-z.+-]+)", re.M)


def _toml(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def sources() -> dict[str, str]:
    """Every file that declares the product version, in review order."""
    match = _VERSION_LINE.search(INIT.read_text(encoding="utf-8"))
    return {
        "pyproject.toml": _toml(ROOT / "pyproject.toml")["project"]["version"],
        "src/soapbot/__init__.py": match.group(1) if match else "<missing>",
        "webui/package.json": _json(ROOT / "webui" / "package.json")["version"],
        "desktop/package.json": _json(ROOT / "desktop" / "package.json")["version"],
        "desktop/src-tauri/tauri.conf.json": _json(
            ROOT / "desktop" / "src-tauri" / "tauri.conf.json"
        )["version"],
        "desktop/src-tauri/Cargo.toml": _toml(ROOT / "desktop" / "src-tauri" / "Cargo.toml")[
            "package"
        ]["version"],
    }


def hardcoded(version: str) -> list[str]:
    """Runtime modules that restate the version instead of importing it.

    Only quoted literals count. A version mentioned in prose is documentation, and
    flagging it would make the gate noisy enough to be disabled.
    """
    offenders: list[str] = []
    literal = f'"{version}"'
    for path in sorted((ROOT / "src" / "soapbot").rglob("*.py")):
        if path == INIT:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if literal in line and "__version__" not in line:
                offenders.append(f"{path.relative_to(ROOT).as_posix()}:{number}")
    return offenders


def documentation_problems(version: str, changelog: str, signing_doc: str) -> list[str]:
    """Where the two documents that spell the version disagree with ``version``.

    Pure, so the reverse tests can feed it text instead of editing the real documents.
    """
    problems: list[str] = []
    if re.search(rf"^## \[{re.escape(version)}\]", changelog, re.M) is None:
        problems.append(f"CHANGELOG.md 没有 `## [{version}]` 段：已发布的版本必须留档")
    named = _DOC_VERSION.search(signing_doc)
    if named is None:
        problems.append("docs/desktop-signing.md 的发版命令里没有 `VERSION=` 行")
    elif named.group(1) != version:
        problems.append(
            f"docs/desktop-signing.md 的发版命令写的是 VERSION={named.group(1)}，"
            f"声明的版本是 {version}"
        )
    return problems


def main() -> int:
    # Must run before the first print: the Windows CI runner's console is cp1252, and a
    # Chinese message raised UnicodeEncodeError there — the same failure that once hit
    # `verify_restart.py --help`. `check_console_encoding.py` now blocks a new script
    # from shipping without this.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    found = sources()
    values = set(found.values())
    if len(values) != 1:
        print("版本号不一致：", file=sys.stderr)
        for name, value in found.items():
            print(f"  {name}: {value}", file=sys.stderr)
        return 1

    version = values.pop()
    if version == "<missing>":
        print("src/soapbot/__init__.py 里没有 __version__", file=sys.stderr)
        return 1

    offenders = hardcoded(version)
    if offenders:
        print(
            f"运行时代码硬编码了版本 {version}，应改为 `from soapbot import __version__`：",
            file=sys.stderr,
        )
        for item in offenders:
            print(f"  {item}", file=sys.stderr)
        return 1

    problems = documentation_problems(
        version,
        CHANGELOG.read_text(encoding="utf-8"),
        SIGNING_DOC.read_text(encoding="utf-8"),
    )
    if problems:
        print(f"文档里的版本与声明的 {version} 对不上：", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1

    print(
        f"版本一致：{version}（{len(found)} 个声明点，0 处运行时硬编码，"
        "CHANGELOG 与发版命令同步）"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
