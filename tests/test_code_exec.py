"""``code.run``: container argv, role floor, and the disabled-by-default wiring.

No container is started here: the command builder and the response shape are the
parts that must not drift, and a unit test that needs Docker would skip on exactly the
machines where the surface is most likely misconfigured.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from soapbot.ai.code_exec import CodeRunError, CodeRunTool
from soapbot.plugins.dispatch import PluginToolRegistry
from soapbot.security.audit import AuditLog
from soapbot.security.principal import Principal, Role


def _principal(role: Role) -> Principal:
    return Principal(user_id="1", role=role, authenticated=True)


def _tool(**kwargs) -> CodeRunTool:
    base = {"runtime": "docker", "image": "python:3.12-slim", "timeout_s": 15}
    base.update(kwargs)
    return CodeRunTool(**base)


def test_the_image_is_mandatory_and_the_runtime_is_known() -> None:
    with pytest.raises(CodeRunError, match="image"):
        CodeRunTool(runtime="docker", image="")
    with pytest.raises(CodeRunError, match="runtime"):
        CodeRunTool(runtime="nerdctl", image="python:3.12-slim")


def test_the_container_is_networkless_readonly_and_unprivileged() -> None:
    argv = _tool()._command("python", "soapbot-code-test", "print(1)")
    joined = " ".join(argv)
    for required in (
        "--network none",
        "--read-only",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--user 65534:65534",
        "--pids-limit 64",
        "--memory 256m",
    ):
        assert required in joined, required
    assert argv[-3:] == ["python3", "-c", "print(1)"]
    assert "python:3.12-slim" in argv


def test_bash_uses_the_same_isolation() -> None:
    argv = _tool()._command("bash", "n", "echo hi")
    assert argv[-3:] == ["bash", "-c", "echo hi"]
    assert "--network" in argv


def test_members_cannot_use_the_tool() -> None:
    async def scenario() -> str:
        return await _tool().call(
            {"language": "python", "code": "print(1)"},
            principal=_principal(Role.MEMBER),
        )

    assert "没有权限" in asyncio.run(scenario())


def test_a_missing_runtime_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr("soapbot.ai.code_exec.shutil.which", lambda _name: None)

    async def scenario() -> str:
        return await _tool().call(
            {"language": "python", "code": "print(1)"},
            principal=_principal(Role.ADMIN),
        )

    assert "运行时不可用" in asyncio.run(scenario())


def test_a_completed_run_returns_metadata_not_the_code(monkeypatch) -> None:
    closed: list[bool] = []

    class _Transport:
        def close(self) -> None:
            closed.append(True)

    class _Proc:
        returncode = 0
        _transport = _Transport()

        async def communicate(self, payload: bytes):
            assert payload == b"input"
            return b"hello\n", b""

        def kill(self) -> None:  # pragma: no cover - not reached
            raise AssertionError("completed process must not be killed")

    async def fake_exec(*argv, **kwargs):
        assert "--network" in argv
        return _Proc()

    monkeypatch.setattr("soapbot.ai.code_exec.shutil.which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    out = asyncio.run(
        _tool().call(
            {"language": "python", "code": "print('hi')", "stdin": "input"},
            principal=_principal(Role.ADMIN),
        )
    )
    body = json.loads(out)
    assert body["exit_code"] == 0
    assert body["stdout"] == "hello\n"
    assert body["truncated"] is False
    assert closed == [True], "the finished container process must have its transport closed"


def test_the_registry_filters_and_dispatches_builtins() -> None:
    class _Builtin:
        name = "code.run"
        min_role = Role.ADMIN

        def __init__(self) -> None:
            self.calls = 0

        def schema(self) -> dict:
            return {"name": self.name, "description": "d", "parameters": {}}

        async def call(self, arguments, *, principal=None):
            self.calls += 1
            return "ran"

    loader = SimpleNamespace(all_tools=lambda: {})
    registry = PluginToolRegistry(loader, audit=AuditLog())
    tool = _Builtin()
    registry.register_builtin(tool)

    assert registry.available_for(_principal(Role.MEMBER)) == []
    assert [s["name"] for s in registry.available_for(_principal(Role.ADMIN))] == ["code.run"]

    result = asyncio.run(
        registry.invoke("code.run", {}, principal=_principal(Role.ADMIN))
    )
    assert result == "ran" and tool.calls == 1
    denied = asyncio.run(
        registry.invoke("code.run", {}, principal=_principal(Role.MEMBER))
    )
    assert "没有权限" in denied and tool.calls == 1
