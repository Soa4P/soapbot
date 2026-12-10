"""Check that ``requirements.lock`` is a complete, hash-pinned, current lock.

``requirements.txt`` pins the direct dependencies; it names neither the transitive
closure nor any hashes, so ``pip install -r requirements.txt`` accepts whatever PyPI
serves for ``anyio``, ``httpcore``, ``certifi`` and the rest. The lock closes that:
every artefact the base install touches has a sha256, and installing with
``--require-hashes`` refuses anything else.

What this gate checks, all offline:

* every pin in ``requirements.txt`` appears in the lock at the **same** version — a
  dependency bump that updates one file and not the other is exactly the drift this
  exists to catch (``check_deps.py`` already ties requirements.txt to pyproject.toml,
  so the pair closes the loop);
* every locked requirement is pinned with ``==`` and carries at least one sha256 hash;
* no requirement appears twice.

What it deliberately does *not* do: re-resolve the lock. That needs the network and
would turn a deterministic gate into a PyPI-availability check. Regenerating is a
maintainer action, and the command is in the file's header.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: ``name==version`` as it appears in both files, with an optional ``[extra]`` suffix.
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*==\s*([^;\s]+)")
#: Any other version specifier (``>=``, ``~=``, a range). Captured so the gate can say
#: "not exactly pinned" instead of silently skipping the line — a lock with a range in
#: it is not a lock.
_LOOSE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([<>=!~].*)$")
_HASH = re.compile(r"--hash=sha256:[0-9a-f]{64}")


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(text: str) -> dict[str, dict[str, object]]:
    """``{name: {"version", "hashes", "line"}}`` from a pip/uv compile-style lock.

    Continuation lines (``--hash=... \\``) belong to the requirement above them, which
    is the format both ``pip-compile`` and ``uv pip compile`` emit.
    """
    entries: dict[str, dict[str, object]] = {}
    current: str | None = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        match = _PIN.match(line.strip())
        if match and not line.startswith((" ", "\t")):
            name = _canonical(match.group(1))
            entries[name] = {
                "version": match.group(2), "hashes": [], "line": number, "unpinned": False
            }
            current = name
            continue
        loose = _LOOSE.match(line)
        if loose and not line.startswith((" ", "\t")):
            name = _canonical(loose.group(1))
            entries[name] = {
                "version": loose.group(2).strip(), "hashes": [], "line": number,
                "unpinned": True,
            }
            current = name
            continue
        if current is not None and line.strip().startswith("--hash=sha256:"):
            entries[current]["hashes"].append(line.strip())  # type: ignore[union-attr]
    return entries


def parse_requirements(text: str) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _PIN.match(line)
        if match:
            pins[_canonical(match.group(1))] = match.group(2)
    return pins


def findings(lock_text: str, requirements_text: str) -> list[str]:
    out: list[str] = []
    lock = parse_lock(lock_text)
    pins = parse_requirements(requirements_text)

    for name, version in sorted(pins.items()):
        entry = lock.get(name)
        if entry is None:
            out.append(f"{name} is pinned in requirements.txt but missing from the lock")
            continue
        if entry["version"] != version:
            out.append(
                f"{name}: requirements.txt pins {version}, lock has {entry['version']} "
                f"(regenerate the lock)"
            )

    for name, entry in sorted(lock.items()):
        if entry.get("unpinned"):
            out.append(f"{name} is not exactly pinned: {entry['version']!r}")
            continue
        if not entry["hashes"]:
            out.append(f"{name} ({entry['version']}) has no sha256 hash on line {entry['line']}")
        stripped = str(entry["version"])
        if not stripped or any(ch in stripped for ch in "<>~,^"):
            out.append(f"{name} is not exactly pinned: {stripped!r}")

    seen: dict[str, int] = {}
    for raw in lock_text.splitlines():
        if raw.startswith(" "):
            continue
        match = _PIN.match(raw.strip())
        if match:
            key = _canonical(match.group(1))
            seen[key] = seen.get(key, 0) + 1
    for name, count in sorted(seen.items()):
        if count > 1:
            out.append(f"{name} appears {count} times in the lock")
    return out


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    lock_path = ROOT / "requirements.lock"
    req_path = ROOT / "requirements.txt"
    for path in (lock_path, req_path):
        if not path.is_file():
            print(f"[FAIL] missing {path.name}")
            return 1
    problems = findings(
        lock_path.read_text(encoding="utf-8"), req_path.read_text(encoding="utf-8")
    )
    if not problems:
        count = len(parse_lock(lock_path.read_text(encoding="utf-8")))
        print(f"[ok  ] requirements.lock: {count} pinned requirements, all hashed")
        return 0
    for problem in problems:
        print(f"[FAIL] {problem}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
