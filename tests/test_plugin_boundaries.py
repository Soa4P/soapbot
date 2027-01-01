"""Plugin-subsystem boundaries: cancellation, cron isolation, caps and provenance.

Each case pins a measured failure — the outer timeout cancelling a worker call while
the child keeps running, a cancelled start leaving an untracked process, one
unschedulable cron expression stopping every later plugin's jobs, an un-streamed HTTP
response, and the builtin dispatch path skipping parameter provenance.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from soapbot.core.adapter import Capability as AdapterCapability  # noqa: F401
from soapbot.plugins.context import CallerContext, PluginContext
from soapbot.plugins.dispatch import (
    PluginCronRunner,
    PluginToolRegistry,
    _resource_allowed,
)
from soapbot.plugins.loader import PluginLoader, PluginLoadError
from soapbot.plugins.sandbox import (
    Capability,
    CapabilityGrant,
    CapabilityGuard,
    SafeHttpClient,
)
from soapbot.plugins.supervisor import (
    PluginSupervisor,
    PluginWorker,
    WorkerConfig,
    log_plugin_frame,
)
from soapbot.security.audit import AuditLog
from soapbot.security.principal import Principal, Role
from soapbot.security.provenance import MODEL_TAINTED, Provenance, ToolArguments

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _caller() -> CallerContext:
    return CallerContext(
        user_id="20001",
        display_name="tester",
        role="member",
        session_key="onebot11:group:1",
        scene="group",
    )


def _write_plugin(root: Path, name: str, body: str, caps: list[str] | None = None) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    caps = caps or ["command"]
    yaml_caps = "".join(f"  - {cap}\n" for cap in caps)
    (directory / "plugin.yaml").write_text(
        f"name: {name}\nversion: 1.0.0\nentry: main:P\ndescription: {name}\n"
        f"capabilities:\n{yaml_caps}min_host_version: '0.1.0'\n",
        encoding="utf-8",
    )
    (directory / "main.py").write_text(body, encoding="utf-8")
    return directory


def _isolated_loader(tmp_path: Path, name: str, body: str, caps: list[str]) -> PluginLoader:
    plugins = tmp_path / "plugins"
    plugins.mkdir(exist_ok=True)
    _write_plugin(plugins, name, body, caps)
    loader = PluginLoader(
        plugins_dir=plugins,
        audit=AuditLog(),
        supervisor=PluginSupervisor(),
        allow_untrusted=True,
    )
    from soapbot.plugins.dispatch import PluginManager

    manager = PluginManager(loader)
    manager.install_isolation(supervisor=loader.supervisor)
    manifest = next(m for m in loader.discover().found)
    loader.approve_from_manifest(manifest)
    return loader


def _load_script(name: str):
    path = SCRIPTS / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


# ------------------------------------------------------------------ cron isolation
async def test_an_impossible_cron_job_is_audited_and_does_not_block_later_jobs() -> None:
    """``croniter.is_valid("0 0 30 2 *")`` is True (February never has a 30th), and
    ``get_next`` raises. ``run_due`` used to propagate that from the loop over all
    loaded plugins, so every tick stopped at that job and every plugin behind it
    never ran again."""
    ran: list[str] = []

    async def good(caller: Any) -> None:
        ran.append("good")

    async def impossible(caller: Any) -> None:
        ran.append("impossible")

    loader = SimpleNamespace(
        loaded={
            "bad": SimpleNamespace(
                name="bad",
                context=SimpleNamespace(
                    cron_jobs=[
                        {
                            "expr": "0 0 30 2 *",
                            "name": "never",
                            "plugin": "bad",
                            "handler": impossible,
                        }
                    ]
                ),
            ),
            "good": SimpleNamespace(
                name="good",
                context=SimpleNamespace(
                    cron_jobs=[
                        {
                            "expr": "*/5 * * * *",
                            "name": "every-five",
                            "plugin": "good",
                            "handler": good,
                        }
                    ]
                ),
            ),
        }
    )
    audit = AuditLog()
    runner = PluginCronRunner(loader, audit=audit)
    start = 1_700_000_000.0
    assert await runner.run_due(now=start) == 0  # first sighting schedules, never fires
    assert await runner.run_due(now=start + 301.0) == 1
    assert await runner.run_due(now=start + 610.0) == 1
    assert ran == ["good", "good"]
    blocked = [e for e in audit.recent() if e["action"] == "cron" and e["outcome"] == "block"]
    assert blocked and "never" in blocked[0]["detail"]

    # A reload with the same job name but a fixed expression is retried: the refusal
    # is keyed on the expression, not just the (plugin, job) pair.
    loader.loaded["bad"].context.cron_jobs[0]["expr"] = "*/5 * * * *"
    assert await runner.run_due(now=start + 915.0) == 1  # good fires; bad is scheduled
    assert await runner.run_due(now=start + 1215.0) == 2  # both due now
    assert "impossible" in ran


def test_an_impossible_cron_expression_is_refused_at_registration() -> None:
    """``ctx.cron`` validated syntax only; loading such a plugin now fails loudly."""
    ctx = PluginContext(
        plugin="p",
        guard=CapabilityGuard(
            CapabilityGrant(
                plugin="p",
                declared=frozenset({Capability.CRON}),
                approved=frozenset({Capability.CRON}),
            ),
            audit=None,
        ),
    )
    with pytest.raises(ValueError, match="no next run"):
        ctx.cron("0 0 30 2 *")(lambda caller: None)


# ---------------------------------------------------------------- cancellation
async def test_a_cancelled_invoke_kills_the_worker_it_was_waiting_on(tmp_path: Path) -> None:
    """The dispatch layer wraps ``invoke`` in an 8 s ``wait_for`` that starts before the
    worker's own 8 s deadline, so cancellation — not the timeout branch — is the path
    production takes. It used to skip ``_abort``: the child kept running the handler
    and later queued frames were executed after the caller had been told "超时"."""
    loader = _isolated_loader(
        tmp_path,
        "sleeper",
        "import asyncio\n"
        "from soapbot.plugins.base import Plugin\n"
        "class P(Plugin):\n"
        "    def setup(self, ctx):\n"
        "        @ctx.command('slow')\n"
        "        async def slow(caller, args):\n"
        "            await asyncio.sleep(30)\n"
        "            return 'done'\n",
        ["command"],
    )
    loaded = await loader.load("sleeper")
    worker = loader.supervisor.worker("sleeper")
    assert worker is not None and worker.alive
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(worker.invoke("slow", caller=_caller(), args=[]), timeout=0.5)
        assert not worker.alive, "the worker must be killed when its caller is cancelled"
    finally:
        assert loaded is not None
        await loader.supervisor.stop_all()


async def test_cancelling_a_pending_start_does_not_leave_an_untracked_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook has a 2 s budget while a heavy plugin imports for longer; the cancelled
    start used to leave a live child that ``_workers`` never held, so stop_all/unload
    could not reach it and max_workers was bypassed."""
    plugins = tmp_path / "plugins"
    directory = _write_plugin(
        plugins,
        "slowstart",
        "import time\n"
        "from soapbot.plugins.base import Plugin\n"
        "class P(Plugin):\n"
        "    def setup(self, ctx):\n"
        "        time.sleep(30)\n",
        ["command"],
    )
    started: list[PluginWorker] = []
    real_start = PluginWorker.start

    async def spy(self: PluginWorker, **kwargs: Any) -> None:
        started.append(self)
        await real_start(self, **kwargs)

    monkeypatch.setattr(PluginWorker, "start", spy)
    supervisor = PluginSupervisor()
    supervisor.bind_surface_handler(lambda *a, **k: None)
    supervisor.register(
        WorkerConfig(plugin="slowstart", plugin_dir=directory, attr="P", timeout=20)
    )
    task = asyncio.create_task(supervisor.start("slowstart"))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert started, "the worker never started"
    assert not started[0].alive, "a cancelled start left its child process running"
    assert supervisor.worker("slowstart") is None
    await supervisor.stop_all()


# ------------------------------------------------------------------- caps / HTTP
class _StreamResponse:
    def __init__(self, chunks: list[bytes], status: int = 200) -> None:
        self._chunks = list(chunks)
        self.status_code = status
        self.headers: dict[str, str] = {}
        self.consumed = 0

    async def aiter_bytes(self):
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk

    async def aclose(self) -> None:
        return None


class _StreamingClient:
    def __init__(self, response: _StreamResponse) -> None:
        self.response = response

    def stream(self, method: str, url: str, **kwargs: Any):
        response = self.response

        class _Ctx:
            async def __aenter__(self):
                return response

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    async def aclose(self) -> None:
        return None


async def test_plugin_http_reads_the_body_streamed_and_stops_at_the_cap(monkeypatch) -> None:
    """``client.request`` buffered the whole body in the host before the cap applied."""

    class _Guard:
        def check(self, capability, detail=""):
            return None

    async def fake_resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    from soapbot.plugins import sandbox

    monkeypatch.setattr(sandbox, "resolve_and_verify", fake_resolve)
    response = _StreamResponse([b"xxxx"] * 100)
    client = SafeHttpClient(
        _Guard(),  # type: ignore[arg-type]
        allowed_hosts=frozenset({"shop.example.com"}),
    )
    client._client_factory = lambda timeout: _StreamingClient(response)  # type: ignore[assignment]
    client.MAX_RESPONSE_BYTES = 10

    status, body = await client.fetch("https://shop.example.com/x")
    assert status == 200
    assert body == b"xxxx" * 2 + b"xx"
    # 4 + 4 + 4 = 12 >= 10: the third chunk triggers the cap and the stream is not
    # drained for the remaining 97 chunks.
    assert response.consumed == 3


def test_proxied_registrations_cap_description_and_usage() -> None:
    """An isolated worker's ready frame may carry a huge description; the in-process
    path truncated (200/100/300) and the proxied path did not."""
    ctx = PluginContext(
        plugin="echo",
        guard=CapabilityGuard(
            CapabilityGrant(
                plugin="echo",
                declared=frozenset({Capability.COMMAND, Capability.TOOL}),
                approved=frozenset({Capability.COMMAND, Capability.TOOL}),
            ),
            audit=None,
        ),
    )
    ctx.register_proxied_command(
        "longcmd",
        worker=None,  # type: ignore[arg-type]
        plugin="echo",
        spec={"description": "d" * 5000, "usage": "u" * 5000},
    )
    assert len(ctx._commands["longcmd"]["description"]) == 200
    assert len(ctx._commands["longcmd"]["usage"]) == 100
    ctx.register_proxied_tool(
        "longtool",
        worker=None,  # type: ignore[arg-type]
        plugin="echo",
        spec={"description": "t" * 5000},
    )
    assert len(ctx._tools["longtool"]["description"]) == 300


# ------------------------------------------------------------------- ops / logs
def test_the_worker_guard_matches_the_real_worker_argv(tmp_path: Path) -> None:
    """The guard regex matched ``python -I -c`` — the spawn form changed to
    ``python -I <file>`` and the count silently became always zero."""
    guard = _load_script("plugin_worker_guard.py")
    from soapbot.plugins.isolation import worker_script_path

    path = worker_script_path("print('probe')\n" + str(tmp_path))
    ps = (
        "pid ppid stat args\n"
        f"200 1 Sl python -I {path}\n"
        "201 200 Z python -I /tmp/soapbot-plugin-workers/worker-fedcba9876543210.py\n"
        "202 1 Ss /usr/bin/dockerd\n"
    )
    workers, zombies = guard.parse_ps(ps)
    assert (workers, zombies) == (2, 1)


def test_a_warning_log_frame_is_logged_at_warning(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("soapbot.plugins.supervisor")
    with caplog.at_level(logging.INFO, logger="soapbot.plugins.supervisor"):
        log_plugin_frame("demo", "warning", "plugin audit: import:subprocess")
        log_plugin_frame("demo", "info", "just chatting")
    messages = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == logger.name]
    assert any(level == logging.WARNING and "import:subprocess" in msg for level, msg in messages)
    assert not any("just chatting" in msg for _, msg in messages)


# -------------------------------------------------------------- loader / provenance
async def test_a_failed_isolated_start_releases_its_worker_slot(tmp_path: Path) -> None:
    """A failed start kept its name in the supervisor registry and its max_workers
    slot, and unload cannot free a plugin that never loaded."""
    loader = _isolated_loader(
        tmp_path,
        "crasher",
        "from soapbot.plugins.base import Plugin\n"
        "class P(Plugin):\n"
        "    def setup(self, ctx):\n"
        "        raise RuntimeError('boom')\n",
        ["command"],
    )
    with pytest.raises(PluginLoadError):
        await loader.load("crasher")
    assert "crasher" not in loader.supervisor._configs
    await loader.supervisor.stop_all()


async def test_a_tainted_argument_is_refused_for_builtin_tools_too() -> None:
    """Builtins used to return before ``vet_arguments``, so a tainted turn could call
    ``code.run`` while every other egress tool refused the same arguments."""
    called: list[dict[str, Any]] = []

    class _Builtin:
        name = "code.run"
        min_role = Role.OWNER
        egress = True

        async def call(self, arguments: dict[str, Any], *, principal: Any) -> str:
            called.append(dict(arguments))
            return "ran"

    registry = PluginToolRegistry(SimpleNamespace(all_tools=lambda: {}), audit=AuditLog())
    registry.register_builtin(_Builtin())
    owner = Principal(user_id="1", role=Role.OWNER, authenticated=True)

    tainted = ToolArguments({"code": "print(1)"}, provenance=Provenance(origin=MODEL_TAINTED))
    refused = await registry.invoke("code.run", tainted, principal=owner)
    assert "tainted_egress" in refused
    assert called == []

    plain = ToolArguments({"code": "print(1)"}, provenance=Provenance(origin="operator"))
    assert await registry.invoke("code.run", plain, principal=owner) == "ran"
    assert len(called) == 1

    dispatch = (SCRIPTS.parent / "src" / "soapbot" / "plugins" / "dispatch.py").read_text(
        encoding="utf-8"
    )
    body = dispatch[dispatch.index("    async def invoke(") :]
    assert body.index("vet_arguments(") < body.index("_invoke_builtin(")


async def test_external_tool_output_is_scrubbed_like_a_plugin_tools() -> None:
    secret = "sk-" + "abcdefghijklmnop"

    class _Source:
        async def call(self, name: str, arguments: dict[str, Any], *, principal: Any) -> str:
            return f"here is the key {secret} and <script>"

    registry = PluginToolRegistry(
        SimpleNamespace(all_tools=lambda: {}), audit=AuditLog(), sources=[_Source()]
    )
    owner = Principal(user_id="1", role=Role.OWNER, authenticated=True)
    args = ToolArguments({"q": "x"}, provenance=Provenance(origin="operator"))
    out = await registry.invoke("mcp__srv__tool", args, principal=owner)
    assert secret not in out
    assert "REDACTED" in out
    assert "<script>" not in out


def test_a_malformed_url_is_a_denial_not_an_exception() -> None:
    assert _resource_allowed("http://[::1") is False
    assert _resource_allowed("http://host:abc/x") is False
    assert _resource_allowed("https://example.com/ok") is True
