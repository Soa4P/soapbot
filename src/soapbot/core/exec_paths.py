"""Absolute paths for the programs the host launches itself.

Why this module exists
----------------------
A bare program name is resolved by the loader, not by us. On Windows that search
includes the **current directory** before ``System32`` and ``PATH``, so a file dropped
into whatever directory the process happened to start in wins — the same class as
Dart's current-directory ``PATH`` bug, and the reason "the binary is on PATH" is not a
statement about which bytes run. On POSIX the current directory is not searched unless
``PATH`` contains an empty entry, but the process still inherits whatever ``PATH`` the
service manager (or an operator shell) gave it.

Two helpers, used at the call sites that launch something:

* :func:`system_tool` pins a Windows system utility (``taskkill``) to
  ``%SystemRoot%\\System32``;
* :func:`resolved` returns the ``shutil.which`` result, so the string that was checked
  is the string that is executed.

This is not a sandbox. It removes one "which file is this name" ambiguity from the
paths where a wrong answer executes attacker code.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def system_tool(name: str) -> str:
    """Absolute path to a Windows system utility, or the bare name elsewhere.

    Used for ``taskkill``: it is launched synchronously from inside the event loop
    while killing a stuck worker, so it must not depend on the caller's working
    directory. Falls back to the bare name only when the file is genuinely missing
    (a broken Windows install), where the old behaviour is the best remaining option.
    """
    if os.name != "nt":
        return name
    # Windows env names are case-insensitive; the canonical spelling is uppercase.
    root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
    candidate = Path(root) / "System32" / f"{name}.exe"
    return str(candidate) if candidate.is_file() else name


def resolved(name: str) -> str:
    """``shutil.which(name)``, or ``name`` when it is not on PATH.

    Callers that must fail closed still check ``shutil.which`` themselves; this
    exists so the executed argument is the path that was resolved, not a name the
    loader resolves a second time.
    """
    return shutil.which(name) or name
