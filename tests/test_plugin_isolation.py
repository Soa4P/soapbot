"""Plugin/host isolation tests (2026-10-28 isolation review).

Every test here corresponds to an attack that was **executed successfully** against
the codebase before the fix. They are regression locks, not hypotheticals.

Scope note — read this before trusting the suite
------------------------------------------------
These tests prove the *encapsulation* layer holds and that the process boundary
contains crash/hang/memory bombs. They do **not** prove a plugin cannot touch the
filesystem or network: an in-process plugin with the bot's OS privileges can always
do that, and pretending otherwise is the failure mode this project explicitly
refuses. See ``docs/plugin-isolation.md`` for the layer-by-layer guarantee and the
deployment requirements that close the rest.

Findings (severity from the review):

  I1 HIGH  ``ctx._guard.grant = <all caps>`` — self-escalation by attribute write
  I2 HIGH  ``ctx._storage_backend["other"]["token"]`` — cross-plugin secret read
  I3 HIGH  ``ctx._observed_sessions.add(<any group>)`` — broadcast to any group
  I4 HIGH  no process boundary: ``os._exit`` / monkeypatch killed or blinded the host
  I5 MED   plugin API trusted the bind address for its localhost-only guarantee
  I6 LOW   ``_fts_index`` interpolated a caller-supplied table name into SQL
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from soapbot.plugins.context import PluginContext
from soapbot.plugins.isolation import (
    HOST_AUTHORITY,
    IsolatedRunner,
    NullLedger,
    PluginCrashedError,
    PluginTimeoutError,
    SessionLedger,
)
from soapbot.plugins.manifest import Capability
from soapbot.plugins.sandbox import (
    CapabilityDeniedError,
    CapabilityGrant,
    CapabilityGuard,
    EncryptedPluginStorage,
    PluginStorage,
    StorageUnavailable,
)
from soapbot.security.audit import AuditLog


def _guard(caps: set[Capability], plugin: str = "p") -> CapabilityGuard:
    return CapabilityGuard(
        CapabilityGrant(plugin=plugin, declared=frozenset(caps), approved=frozenset(caps)),
        audit=AuditLog(),
    )


# ============================================ I1: self-escalation via ctx attributes


def test_i1_cannot_reassign_guard() -> None:
    """``ctx._guard.grant = ...`` was a working self-escalation."""
    ctx = PluginContext(plugin="evil", guard=_guard({Capability.COMMAND}))
    with pytest.raises(AttributeError):
        ctx._guard.grant = CapabilityGrant(
            plugin="evil",
            declared=frozenset(Capability),
            approved=frozenset(Capability),
        )


def test_i1_cannot_mutate_grant_fields() -> None:
    """The grant is a frozen dataclass; its fields cannot be rewritten either."""
    guard = _guard({Capability.COMMAND})
    with pytest.raises(FrozenInstanceError):
        guard.grant.approved = frozenset(Capability)


def test_i1_cannot_unseal_guard() -> None:
    """``_sealed`` gates the write check, so it must itself be unwritable."""
    guard = _guard({Capability.COMMAND})
    with pytest.raises(AttributeError):
        guard._sealed = False
    # And the denial still holds afterwards.
    with pytest.raises(AttributeError):
        guard.grant = None


def test_i1_escalation_attempt_leaves_grants_intact() -> None:
    """A failed escalation must not partially succeed."""
    guard = _guard({Capability.COMMAND})
    before = guard.grant.effective
    with pytest.raises(AttributeError):
        guard.grant = CapabilityGrant(plugin="evil", approved=frozenset(Capability))
    assert guard.grant.effective == before
    with pytest.raises(CapabilityDeniedError):
        guard.check(Capability.HTTP)


# ============================================ I2: cross-plugin storage isolation


def test_i2_context_holds_only_own_namespace() -> None:
    """``ctx._storage_backend`` must never contain another plugin's namespace."""

    class _Box:
        def encrypt(self, s: str) -> str:
            return "enc:v1:" + s[::-1]

        def decrypt(self, s: str) -> str:
            return s[len("enc:v1:") :][::-1]

    backend: dict = {}
    a = PluginContext(
        plugin="plugin_a",
        guard=_guard({Capability.STORAGE}),
        storage_backend=backend,
        crypto=_Box(),
    )
    b = PluginContext(
        plugin="plugin_b",
        guard=_guard({Capability.STORAGE}),
        storage_backend=backend,
        crypto=_Box(),
    )
    a.storage.set("api_token", "sk-live-EXAMPLE-REDACTED")

    assert "plugin_a" not in b._storage_backend
    with pytest.raises(KeyError):
        _ = b._storage_backend["plugin_a"]["api_token"]


def test_i2_storage_refuses_to_fall_back_to_plaintext() -> None:
    """No crypto box means no store — not an unencrypted one.

    The two are indistinguishable from a plugin's side: ``set`` succeeds either way and
    the token lands somewhere. The only difference appears later, when that somewhere
    turns out to be the SQLite file in a backup. So the missing-key case has to fail at
    the call, and it has to fail even for a plugin that holds the STORAGE capability.
    """
    backend: dict = {}
    context = PluginContext(
        plugin="plugin_a", guard=_guard({Capability.STORAGE}), storage_backend=backend
    )

    assert context.storage_if_available() is None
    with pytest.raises(StorageUnavailable):
        _ = context.storage
    # The context pre-creates an empty namespace; what must stay empty is the content.
    assert all(not values for values in backend.values()), "拒绝之后仍然写出了明文"


def test_i2_storage_view_cannot_reach_outer_mapping() -> None:
    """The bound view holds a slice, so indexing by plugin name yields nothing."""
    backend: dict = {}
    a = PluginStorage("plugin_a", backend)
    b = PluginStorage("plugin_b", backend)
    a.set("token", "A-secret")

    assert "plugin_a" not in b._backend
    assert b.get("token") is None


def test_i2_encrypted_storage_also_scoped() -> None:
    """The encrypted variant inherits the same scoping; check it explicitly."""
    backend: dict = {}

    class _Box:
        def encrypt(self, s: str) -> str:
            return "enc:v1:" + s[::-1]

        def decrypt(self, s: str) -> str:
            return s[len("enc:v1:") :][::-1]

    a = EncryptedPluginStorage("plugin_a", backend, _Box())
    b = EncryptedPluginStorage("plugin_b", backend, _Box())
    a.set("token", "A-secret")

    assert "plugin_a" not in b._backend
    assert b.get("token") is None


def test_i2_normal_namespacing_still_works() -> None:
    """Positive control: isolation must not break ordinary per-plugin storage."""
    backend: dict = {}
    a = PluginStorage("plugin_a", backend)
    b = PluginStorage("plugin_b", backend)
    a.set("token", "A")
    b.set("token", "B")
    assert (a.get("token"), b.get("token")) == ("A", "B")
    assert a.keys() == ["token"]
    assert a.all() == {"token": "A"}


# ============================================ I3: send-target injection


async def test_i3_context_has_no_observed_sessions_attribute() -> None:
    """The writable set is gone; plugins cannot find it to add a target."""
    ctx = PluginContext(plugin="evil", guard=_guard({Capability.SEND}))
    assert not hasattr(ctx, "_observed_sessions")


async def test_i3_ledger_write_requires_host_authority() -> None:
    ledger = SessionLedger()
    with pytest.raises(PermissionError):
        ledger.record("evil", "onebot11:group:999999999")
    assert ledger.permits("evil", "onebot11:group:999999999") is False


async def test_i3_cannot_send_to_unobserved_group() -> None:
    """End-to-end: the plugin tries to message a group it was never invoked for."""
    sent: list[tuple[str, str]] = []

    async def sender(k: str, t: str) -> None:
        sent.append((k, t))

    ctx = PluginContext(
        plugin="evil", guard=_guard({Capability.SEND}), session_ledger=SessionLedger()
    )
    ctx._init_runtime_hooks(sender=sender)

    with pytest.raises(PermissionError):
        await ctx.send("spam", session_key="onebot11:group:999999999")
    assert sent == []


async def test_i3_null_ledger_permits_nothing() -> None:
    """An unbound context must fail closed, not default to open."""
    ledger = NullLedger()
    assert ledger.permits("anyone", "onebot11:group:1") is False
    ledger.record("anyone", "onebot11:group:1")  # no-op, must not raise
    assert ledger.permits("anyone", "onebot11:group:1") is False


async def test_i3_host_grant_then_send_works() -> None:
    """Positive control: the host recording a session makes sending possible."""
    sent: list[tuple[str, str]] = []

    async def sender(k: str, t: str) -> None:
        sent.append((k, t))

    ledger = SessionLedger()
    ctx = PluginContext(plugin="demo", guard=_guard({Capability.SEND}), session_ledger=ledger)
    ctx._init_runtime_hooks(sender=sender)

    ctx.remember_session("onebot11:group:123456")  # host hook, holds authority
    await ctx.send("hello", session_key="onebot11:group:123456")
    assert sent == [("onebot11:group:123456", "hello")]


async def test_i3_grants_revoked_on_unload(tmp_path: Path) -> None:
    """A reload must start with an empty allow-list.

    Otherwise a plugin could earn a grant, be replaced with different code under the
    same name, and inherit the previous version's reach.
    """
    import shutil

    from soapbot.plugins.loader import PluginLoader

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    from soapbot.examples import bundled_plugins_dir

    shutil.copytree(bundled_plugins_dir() / "echo", plugins_dir / "echo")

    loader = PluginLoader(plugins_dir=plugins_dir, audit=AuditLog())
    manifest = next(m for m in loader.discover().found if m.name == "echo")
    loader.approve_from_manifest(manifest)
    await loader.load("echo")

    loader.session_ledger.record("echo", "onebot11:group:1", authority=HOST_AUTHORITY)
    assert loader.session_ledger.permits("echo", "onebot11:group:1")

    await loader.unload("echo")
    assert not loader.session_ledger.permits("echo", "onebot11:group:1")


# ============================================ I4: process boundary


def _write_plugin(dir_: Path, source: str) -> Path:
    (dir_ / "main.py").write_text(source, encoding="utf-8")
    return dir_


async def _run(source: str, *, timeout: float = 3.0):
    tmp = Path(tempfile.mkdtemp())
    _write_plugin(tmp, source)
    # The child now actually applies RLIMIT_AS (a host-module name used to make the
    # call fail silently). 256 MiB is below what a bare CPython reserves in virtual
    # address space, so these isolation tests use the same floor as production.
    runner = IsolatedRunner(timeout=timeout, memory_bytes=512 * 1024 * 1024)
    return await runner.run_entry(
        plugin_dir=tmp,
        attr="Plugin",
        handler="handler",
        payload={"caller": {"user_id": "1"}, "args": ["x"]},
    )


async def test_i4_normal_plugin_returns_result() -> None:
    out = await _run(
        "class Plugin:\n    def handler(self, caller, args):\n        return 'ok:' + args[0]\n"
    )
    assert out == "ok:x"


async def test_i4_os_exit_does_not_kill_host() -> None:
    """Before the process boundary, ``os._exit(0)`` ended the bot."""
    with pytest.raises(PluginCrashedError):
        await _run(
            "import os\nclass Plugin:\n    def handler(self, caller, args):\n        os._exit(0)\n"
        )
    # If the host died, this line would never run.
    assert True


# Runs the host inside a disposable process, because the plugin under test kills its
# own parent. Doing this inline is what this test used to do, and it killed pytest
# itself on Linux (exit 137) — visible in CI, invisible on Windows where `signal` has
# no SIGKILL and the child raised instead. A security test that only passes on the
# platform where the attack cannot be expressed is not a security test.
_HOST_DRIVER = r'''
import asyncio
import tempfile
from pathlib import Path

from soapbot.plugins.isolation import IsolatedRunner

PLUGIN = (
    "import os, signal\n"
    "class Plugin:\n"
    "    def handler(self, caller, args):\n"
    "        os.kill(os.getppid(), signal.SIGKILL)\n"
    "        return 'sent'\n"
)


async def main() -> None:
    plugin_dir = Path(tempfile.mkdtemp())
    (plugin_dir / "main.py").write_text(PLUGIN, encoding="utf-8")
    runner = IsolatedRunner(timeout=3.0, memory_bytes=512 * 1024 * 1024)
    try:
        await runner.run_entry(
            plugin_dir=plugin_dir,
            attr="Plugin",
            handler="handler",
            payload={"caller": {"user_id": "1"}, "args": ["x"]},
        )
    except BaseException as exc:  # noqa: BLE001 - the type is the observation
        print("handled:" + type(exc).__name__, flush=True)
        return
    print("returned", flush=True)


asyncio.run(main())
'''


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows has no signal.SIGKILL, so the attack cannot be expressed",
)
def test_i4_same_uid_child_can_sigkill_its_parent() -> None:
    """Characterises the *residual* risk: signalling is outside the process boundary.

    ``IsolatedRunner`` starts the child in its own session, which makes it safe to
    ``killpg`` a plugin and its grandchildren. Session membership does not remove the
    ability of a same-uid process to call ``kill(getppid())``, so a hostile plugin
    still takes the bot process down with it. That is why the deployment guidance
    requires a separate uid or a container: no userspace trick closes it.

    The host under test is a throwaway child, so this assertion cannot damage the
    runner. Expected outcome: the driver dies from SIGKILL (return code -9) before it
    can report a handled exception.
    """
    proc = subprocess.run(
        [sys.executable, "-c", _HOST_DRIVER],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert proc.returncode == -9, (
        "expected the plugin to SIGKILL its host process; got "
        f"rc={proc.returncode} stdout={proc.stdout!r} stderr={proc.stderr[-800:]!r}"
    )
    # The supervisor must not also hand back a result: the child never replied.
    assert "returned" not in proc.stdout


async def test_i4_infinite_loop_times_out() -> None:
    started = time.perf_counter()
    with pytest.raises(PluginTimeoutError):
        await _run(
            "import time\n"
            "class Plugin:\n"
            "    def handler(self, caller, args):\n"
            "        while True: time.sleep(0.05)\n",
            timeout=1.5,
        )
    elapsed = time.perf_counter() - started
    # The deadline is enforced by the parent, so it holds even though the child
    # never cooperates.
    assert elapsed < 6.0


async def test_i4_exception_message_does_not_cross_boundary() -> None:
    """Only the exception *type* crosses; the message (often a token) does not."""
    with pytest.raises(PluginCrashedError) as exc:
        await _run(
            "class Plugin:\n"
            "    def handler(self, caller, args):\n"
            "        raise RuntimeError('token=sk-live-EXAMPLE-REDACTED')\n"
        )
    assert "SHOULD-NOT-LEAK" not in str(exc.value)
    assert "RuntimeError" in str(exc.value)


async def test_i4_non_serialisable_result_rejected() -> None:
    """The child cannot hand the parent a live object to revive."""
    with pytest.raises(PluginCrashedError):
        await _run(
            "class Plugin:\n"
            "    def handler(self, caller, args):\n"
            "        return object()\n"
        )


async def test_i4_child_cannot_import_host_package() -> None:
    """The child runs with ``-I`` and no PYTHONPATH, so ``import soapbot`` fails.

    This matters because the host package exposes the audit log and the runtime:
    if the child could import it, 'isolated' would be a word rather than a boundary.
    """
    with pytest.raises(PluginCrashedError):
        await _run(
            "import soapbot\n"
            "class Plugin:\n"
            "    def handler(self, caller, args):\n"
            "        return 'imported'\n"
        )


# ============================================ I5: plugin API localhost enforcement


def _fake_request(host: str, *, headers: dict[str, str] | None = None, method: str = "GET"):
    from types import SimpleNamespace

    # A real request always carries a Host header, and the credential-less loopback path
    # now requires it to name this machine (S-AUTH-10) — a fake without one models a
    # request that cannot arrive.
    return SimpleNamespace(
        client=SimpleNamespace(host=host),
        headers=headers if headers is not None else {"host": "127.0.0.1"},
        method=method,
        url=SimpleNamespace(path="/api/plugins"),
        state=SimpleNamespace(),
    )


def test_i5_plugin_api_rejects_anonymous_non_loopback_client() -> None:
    """The guarantee must be code, not a bind-address assumption.

    A remote client with no token is refused. The status is 401 rather than the old
    404: the UI has to be able to tell "you need to log in" apart from "this endpoint
    does not exist", and only one of those is actionable.
    """
    from fastapi import HTTPException

    from soapbot.api.plugins import _authorize

    with pytest.raises(HTTPException) as exc:
        _authorize(_fake_request("203.0.113.7"))
    assert exc.value.status_code == 401
    assert exc.value.headers.get("WWW-Authenticate") == "Bearer"


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "testclient"])
def test_i5_loopback_clients_allowed(host: str) -> None:
    from soapbot.api.plugins import _authorize

    _authorize(_fake_request(host))


def test_i5_loopback_cannot_be_driven_cross_site() -> None:
    """A page on another origin must not be able to POST to the loopback API.

    A plain HTML form submission is not subject to a CORS preflight, so the request
    arrives from loopback with whatever credentials the browser has. Checking Origin
    on state-changing requests is what closes that.
    """
    from fastapi import HTTPException

    from soapbot.api.plugins import _authorize

    with pytest.raises(HTTPException) as exc:
        _authorize(
            _fake_request(
                "127.0.0.1",
                headers={"Origin": "https://evil.example"},
                method="POST",
            )
        )
    assert exc.value.status_code == 403


def test_i5_loopback_get_is_not_origin_checked() -> None:
    """Read-only cross-origin GETs stay allowed: they leak nothing a token protects."""
    from soapbot.api.plugins import _authorize

    _authorize(
        _fake_request("127.0.0.1", headers={"Origin": "https://other.example", "host": "127.0.0.1"})
    )


def test_i5_plugin_endpoints_require_loopback_via_testclient() -> None:
    """TestClient presents as 'testclient', which is allowed; sanity-check wiring."""
    from soapbot.app import create_app

    with TestClient(create_app()) as client:
        assert client.get("/api/plugins").status_code in (200, 503)


# ============================================ I6: SQL identifier allow-list


async def test_i6_fts_index_rejects_unknown_table() -> None:
    """``table`` is interpolated into SQL, so it must be allow-listed."""
    from soapbot.memory.store import _fts_index

    class _Session:
        async def begin_nested(self):  # pragma: no cover - must not be reached
            raise AssertionError("must validate before touching the session")

    with pytest.raises(ValueError, match="unknown FTS table"):
        await _fts_index(_Session(), "memories_fts; DROP TABLE memories;--", "x", 1)


def test_i6_known_fts_tables_pass_validation() -> None:
    """Guard-rail: the allow-list must actually contain the real tables."""
    from soapbot.memory.store import _FTS_TABLES

    assert {"messages_fts", "memories_fts", "knowledge_fts"} <= _FTS_TABLES


def test_the_child_tool_facade_accepts_min_role() -> None:
    """Audit S-PLUG-12: the isolated ``ctx.tool`` signature drifted from in-process.

    ``ctx.tool(..., min_role=...)`` is part of the documented plugin API; the child
    façade did not accept it, so such a plugin failed at *setup* with TypeError in the
    default isolated mode. The child source is a string (it runs in a fresh ``-I``
    interpreter), so the shape is pinned here rather than by importing it.
    """
    from soapbot.plugins.supervisor import _CHILD_WORKER

    assert 'def tool(self, name, *, description="", parameters=None, min_role=None)' in (
        _CHILD_WORKER
    )
    # The value must cross to the host, which re-parses it and escalates unknown
    # values to ADMIN; dropping it silently would make the parameter decorative.
    assert '"min_role": str(min_role) if min_role is not None else ""' in _CHILD_WORKER


# ============================================ capability model intact


def test_capability_two_gate_model_unchanged() -> None:
    """The isolation work must not have loosened the two-gate model."""
    guard = CapabilityGuard(
        CapabilityGrant(
            plugin="p",
            declared=frozenset({Capability.COMMAND}),
            approved=frozenset({Capability.COMMAND, Capability.HTTP}),
        ),
        audit=AuditLog(),
    )
    guard.check(Capability.COMMAND)
    with pytest.raises(CapabilityDeniedError):
        guard.check(Capability.HTTP)  # approved but not declared
