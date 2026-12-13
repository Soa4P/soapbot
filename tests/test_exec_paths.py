"""Programs the host launches are addressed by absolute path, not by bare name.

The class this pins: a bare ``taskkill``/``docker`` is resolved by the loader at exec
time, and on Windows that search includes the **current directory** before
``System32`` — the same mechanism as Dart's "current directory before PATH" bug. The
string that was checked with ``shutil.which`` must be the string that runs.

These tests also assert the three call sites that used to pass a bare name do not come
back: a regression here is silent (the wrong executable runs, nothing raises).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from soapbot.core.exec_paths import resolved, system_tool

ROOT = Path(__file__).resolve().parents[1] / "src" / "soapbot"


def test_a_windows_system_tool_is_pinned_to_system32() -> None:
    path = system_tool("taskkill")
    if os.name == "nt":
        assert Path(path).is_absolute()
        assert Path(path).name.lower() == "taskkill.exe"
        assert Path(path).is_file()
    else:
        # POSIX has no %SystemRoot%\System32; the name is the platform's own answer.
        assert path == "taskkill"


def test_resolved_returns_an_absolute_path_or_the_name() -> None:
    assert resolved("definitely-not-a-real-binary-soapbot") == (
        "definitely-not-a-real-binary-soapbot"
    )
    found = resolved("python")
    if found != "python":
        assert Path(found).is_absolute()


@pytest.mark.parametrize(
    ("relative", "needle"),
    [
        ("plugins/isolation.py", '["taskkill"'),
        ("ai/code_exec.py", "create_subprocess_exec(self.runtime"),
        ("protocol/napcat.py", '["docker",'),
    ],
)
def test_no_call_site_executes_a_bare_system_name(relative: str, needle: str) -> None:
    text = (ROOT / relative).read_text(encoding="utf-8")
    assert needle not in text, f"{relative} still resolves a bare name via the loader"


def test_code_run_executes_the_checked_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """``shutil.which`` returns an absolute path; ``argv[0]`` must be that path."""
    from soapbot.ai import code_exec
    from soapbot.security.principal import Principal, Role

    recorded: list[tuple[str, ...]] = []

    class _Proc:
        returncode = 0

        async def communicate(self, _stdin):
            return b"ok", b""

    async def fake_exec(*argv, **_kwargs):
        recorded.append(tuple(argv))
        return _Proc()

    monkeypatch.setattr(code_exec.shutil, "which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(code_exec.asyncio, "create_subprocess_exec", fake_exec)

    tool = code_exec.CodeRunTool(runtime="docker", image="python:3.12-slim")
    principal = Principal(user_id="1", role=Role.ADMIN, authenticated=True)

    import asyncio

    result = asyncio.run(
        tool.call({"language": "python", "code": "print(1)"}, principal=principal)
    )

    assert recorded, "no subprocess was started"
    assert recorded[0][0] == "/usr/bin/docker"
    assert "ok" in result or "exit_code" in result
