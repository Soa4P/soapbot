"""Process-level isolation for plugins.

Why this module exists
----------------------
The plugin façade (``context.py`` / ``sandbox.py``) makes *sanctioned* operations
authorised and auditable, but it cannot make an in-process plugin harmless: the
plugin shares this interpreter, so it can ``import httpx`` itself, call
``os._exit()``, rewrite ``AuditLog.record``, or walk ``gc.get_objects()`` to find
the runtime. Every one of those was reproduced during the isolation review.

The user-facing requirement was "a plugin must not be able to affect the host under
any circumstances". That is **not achievable while the plugin runs in this
process**, so this module provides the only mechanism that *can* deliver it: run
the plugin in a separate process and talk to it over a pipe.

What the boundary actually guarantees
-------------------------------------
With ``IsolatedRunner``:

* a plugin that hangs, crashes, segfaults or calls ``os._exit`` takes down only its
  own process — the host observes EOF/timeout and reports a failure;
* a plugin that eats memory dies at ``RLIMIT_AS`` instead of OOM-killing the bot;
* the child never holds the host's DB connection, adapters, audit log or the admin
  event loop, so "monkeypatch the audit log" is no longer expressible;
* a plugin that loops forever is killed on the deadline.

What it does **not** guarantee (stated plainly, not hidden)
-----------------------------------------------------------
* Filesystem and network access are **not** virtally confined: the child is a
  normal process owned by the same user. It can still read files the user can read
  and make outbound connections with ``import requests``. Closing that needs OS
  sandboxing (container, ``seccomp``/``Job Objects``, or a separate uid) — see
  ``docs/plugin-isolation.md`` §"残余风险" for the deployment guidance.
* ``RLIMIT_*`` is POSIX-only. On Windows the limits are skipped, so a memory-bomb
  plugin can still exhaust the machine; the timeout and process boundary do hold.

Honesty about "absolute"
------------------------
Nothing in userspace gives "cannot affect the host under any circumstances". A
plugin is code with the same OS privileges as the bot. What this module delivers is
that the *host's* integrity — its state, its audit trail, its uptime for other
sessions — survives anything a plugin does, and that the residual risk is a
documented, deployable decision rather than an unbounded one.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from soapbot.config import settings
from soapbot.core.exec_paths import system_tool
from soapbot.core.jsonguard import JsonTooDeepError, check_depth
from soapbot.core.proc_env import SAFE_ENV_KEYS, SAFE_ENV_PREFIX, sanitize_env

logger = logging.getLogger(__name__)

#: Address-space ceiling for a plugin process, in bytes.
#:
#: 256 MiB was too small and killed healthy plugins. ``RLIMIT_AS`` counts **virtual**
#: address space, and a bare CPython reserves a few hundred MiB of it (arenas, mmap'd
#: libraries, guard pages) before any plugin code runs — so the first thread creation
#: could fail with "can't start new thread" and the worker would exit 1 having said
#: nothing. The limit still contains a runaway allocation; it just stops hugging the
#: interpreter. Defined once here so the three call sites cannot drift apart again.
DEFAULT_PLUGIN_MEMORY_BYTES = 512 * 1024 * 1024

#: Windows process-creation flag for a new process group. Read defensively because
#: the constant only exists on Windows.
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

#: Worker scripts materialised on disk, keyed by content digest (see
#: :func:`worker_script_path`).
_WORKER_SCRIPTS: dict[str, Path] = {}


def worker_script_path(source: str) -> Path:
    """Write *source* to a private temp file and return its path.

    Why not ``python -c <source>``
    ------------------------------
    Windows caps a process command line at 32,767 characters, and the resident
    worker source had grown to 32,229 of them. That is not a theoretical limit: one
    more helper class pushed it over and **every** plugin on the host failed to
    start with ``WinError 206`` ("filename or extension too long"), because the
    failure happens inside ``CreateProcess`` before any plugin code runs. Trimming
    the source would only buy a few releases.

    A file also survives control characters and quoting rules that ``list2cmdline``
    mangles. ``-I`` still applies, and since Python 3.11 it implies ``-P``, so the
    script's own directory is *not* prepended to ``sys.path`` — importing from the
    temp directory is not possible just by landing a file next to the worker.

    Same-uid caveat, stated rather than hidden: a plugin process runs as the same
    user as the host, so it could read (or pre-create) this file. That grants it
    nothing it does not already have — it can execute arbitrary code as that user
    anyway — and the file contains only the worker bootstrap, no secrets.
    """
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
    cached = _WORKER_SCRIPTS.get(digest)
    if cached is not None and cached.exists():
        return cached
    directory = Path(tempfile.gettempdir()) / "soapbot-plugin-workers"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / f"worker-{digest}.py"
    if not path.exists():
        # Written to a pid-suffixed name then renamed, so two hosts sharing a temp
        # directory cannot observe a half-written script.
        staging = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        staging.write_text(source, encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(staging, 0o600)
        os.replace(staging, path)
    _WORKER_SCRIPTS[digest] = path
    return path


@atexit.register
def _remove_worker_scripts() -> None:
    """Drop the materialised scripts at interpreter exit.

    Best effort: on Windows the file may still be mapped by a child that has not been
    reaped, and the leftover is harmless (it is content-addressed and re-used).
    """
    for path in _WORKER_SCRIPTS.values():
        with contextlib.suppress(OSError):
            path.unlink()
    _WORKER_SCRIPTS.clear()


def plugin_scratch_dir(plugin: str) -> Path:
    """An empty working directory for a plugin process, outside the data tree.

    ``cwd=plugin_dir`` looked confining, but plugin directories live at
    ``data/plugins/<name>``: ``../..`` *is* the data directory holding ``secret.key``,
    ``jwt.key``, ``.env``, the database and the approval file, so ``open("../../secret.key")``
    resolved to a real secret (audit S-PLUG-14). A scratch directory under the system
    temp root removes that free reach.

    What this does **not** do: stop an absolute path, or enough ``..`` to climb to a
    shared ancestor when temp and data happen to live under one. The real boundary is
    a separate uid (``PLUGIN_RUN_UID``) or a container; this only closes the
    accidental relative path. The directory is reused per plugin so a plugin's own
    scratch files survive its restarts.
    """
    digest = hashlib.sha256(plugin.encode("utf-8")).hexdigest()[:12]
    path = Path(tempfile.gettempdir()) / f"soapbot-plugin-cwd-{digest}"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def plugin_identity() -> tuple[int | None, int | None]:
    """``(uid, gid)`` the plugin worker should run as, or ``(None, None)``.

    Why this is the honest answer to "same-uid self-approval" (S-PLUG-04)
    ---------------------------------------------------------------------
    Every pipe-level guarantee in this module assumes the child is *only* able to ask.
    It can still act directly: a worker running as the host's own user can rewrite
    ``plugin-approvals.json``, read ``jwt.key``, or edit the memory database. An HMAC
    over the approval file would be signed with a key the same uid can read — a
    boundary that only looks like one. Dropping the worker to a different uid is the
    only userspace mechanism that actually separates the two.

    Windows has no equivalent in this API (job objects do not change identity), so the
    setting is reported once and ignored rather than silently pretended.

    Returned as a typed pair rather than a ``dict`` for the ``**`` splat: mypy reads a
    splatted ``dict[str, int]`` as potentially overriding *every* keyword of
    ``create_subprocess_exec`` and reports a dozen bogus errors.
    """
    uid = settings.plugin_run_uid
    gid = settings.plugin_run_gid
    if uid is None and gid is None:
        return (None, None)
    if sys.platform == "win32":
        logger.warning(
            "PLUGIN_RUN_UID/PLUGIN_RUN_GID are POSIX-only; ignoring on Windows — "
            "plugin workers keep the host's identity"
        )
        return (None, None)
    return (uid, gid)


def privilege_spawn_kwargs() -> dict[str, int]:
    """Spawn kwargs for privilege separation, or ``{}`` when unconfigured.

    Two reasons this is not just ``**plugin_identity()`` splatted at both call sites:

    * **uvloop rejects the kwargs outright** — even ``user=None, group=None`` raises
      ``ValueError('unexpected kwargs: user, group')`` (measured in the production
      image, where uvicorn's ``loop="auto"`` picks uvloop because the wheel is
      installed). The unconfigured case therefore passes *nothing*, which is also the
      historically correct behaviour: absent kwargs mean "keep the parent's identity".
    * **Configured under uvloop fails closed.** uvloop's subprocess transport cannot
      drop privileges, so "run as another uid" would silently degrade to "run as the
      host's uid" — the fake boundary S-PLUG-04 exists to refuse. The error names the
      fix (run under the standard asyncio loop) instead of a kwargs traceback.
    """
    uid, gid = plugin_identity()
    if uid is None and gid is None:
        return {}
    try:
        import asyncio

        loop_type = type(asyncio.get_running_loop())
    except RuntimeError:
        # No running loop (a unit test, or a caller that has not started one): the
        # kwargs decision does not depend on the loop yet. The spawn site runs inside
        # one, which is where the uvloop guard actually matters.
        loop_type = None
    if loop_type is not None and loop_type.__module__.startswith("uvloop"):
        raise IsolationError(
            "PLUGIN_RUN_UID is configured but this process runs on a uvloop event "
            "loop, whose subprocess transport cannot drop privileges — the worker "
            "would silently keep the host's uid. Set the loop to asyncio "
            "(uvicorn loop=\"asyncio\" / run without uvloop) or unset PLUGIN_RUN_UID."
        )
    kwargs: dict[str, int] = {}
    if uid is not None:
        kwargs["user"] = uid
    if gid is not None:
        kwargs["group"] = gid
    return kwargs


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the child *and* anything it spawned.

    ``proc.kill()`` signals one pid. A plugin that forks helpers (measured: 20
    children, all surviving) keeps burning CPU after the direct child dies, so the
    timeout would contain the hang but not the resource use. Killing the group is
    what makes "the plugin occupies resources" bounded rather than merely reported.
    """
    if proc.returncode is not None:
        return
    if sys.platform == "win32":
        # taskkill /T is the only portable way to take a tree down on Windows.
        #
        # ``stdout``/``stderr`` go to DEVNULL rather than ``capture_output=True``, and
        # that is a correctness fix, not tidiness. With pipes, ``subprocess.run`` has
        # to wait for the pipe to reach EOF — and a grandchild that inherited the
        # write end keeps it open after taskkill has already exited. On timeout,
        # ``run`` kills taskkill and then calls ``communicate()`` *again* with no
        # timeout at all, so the wait becomes unbounded. This function is called
        # synchronously from inside the event loop (the stdout reader must not await
        # here — see ``_drain_stdout``), so an unbounded wait there freezes every
        # task in the process, including the ``asyncio.wait_for`` deadlines that were
        # supposed to bound it. A killed worker then hangs the whole host instead of
        # failing one call. With no pipes there is nothing to wait for but the direct
        # child, which taskkill reaps immediately.
        with contextlib.suppress(Exception):
            subprocess.run(
                [system_tool("taskkill"), "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    with SuppressProcessLookup():
        proc.kill()


def close_process_transport(proc: asyncio.subprocess.Process) -> None:
    """Close a retired child's pipes while the event loop is still running.

    Reaping a child does not close its transport. A child that died without its
    stdin pipe seeing EOF leaves the transport for ``__del__`` to close later,
    often after the loop has closed ("Event loop is closed"): one leaked pipe per
    crash, abort, restart or one-shot call. ``asyncio.subprocess.Process`` has no
    public close, so this uses ``_transport``; ``close()`` is idempotent and only
    kills a child that is somehow still running.
    """
    transport = getattr(proc, "_transport", None)
    if transport is None:
        return
    with contextlib.suppress(Exception):
        transport.close()


def kill_group_after_exit(pid: int) -> None:
    """SIGKILL the process group led by ``pid``, even after the leader was reaped.

    ``_kill_tree`` returns early once ``proc.returncode`` is not ``None``, which is
    right for a single pid and wrong for a group. Helpers a plugin forked keep the
    group alive, and after a *graceful* shutdown — the normal path, where the child
    handles the shutdown frame and exits on its own — nothing else ever signals them.
    Measured consequence (audit S-PLUG-02): unloading a plugin left the helper it
    started running, so ``unload`` did not unload.

    The window this depends on is one scheduling tick: the leader has just been
    reaped, and the group id is only reusable after every member is gone, which is
    exactly the case this call is meant to prevent. Signalling a group that is already
    empty is a ``ProcessLookupError`` and is suppressed.
    """
    if sys.platform == "win32":
        # Windows keeps no process group after the leader exits. Survivors there are
        # killed by closing the worker's job object — see ``job_object.detach``.
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pid, signal.SIGKILL)

#: A plugin invocation must finish inside this window. Enforced by the parent, so
#: it holds even if the child ignores SIGTERM or is stuck in C code.
DEFAULT_TIMEOUT = 8.0

#: Hard cap on a single IPC frame, so a plugin cannot make the parent allocate an
#: arbitrary buffer by writing a huge length header.
MAX_FRAME_BYTES = 4 * 1024 * 1024

#: Environment variables a plugin subprocess is allowed to inherit.
#:
#: This is an **allowlist, not a denylist**, and that choice is the whole point.
#:
#: The inherited environ was measured leaking all four of these to a plugin
#: child (``_probe_deploy.py``, PROBE 1, 90 variables inherited):
#:
#:   SOAPBOT_MASTER_KEY   -> decrypts every API key in the database (``SecretBox``)
#:   SOAPBOT_JWT_SECRET   -> mints admin tokens
#:   SOAPBOT_DB_URL       -> contains the Postgres password when not SQLite
#:   OPENAI_API_KEY       -> direct billing fraud
#:
#: A denylist ("strip anything containing KEY/SECRET/TOKEN") cannot work here.
#: Operators legitimately use ``AWS_*``, ``*_CREDENTIALS``, ``DATABASE_URL``,
#: ``PGPASSWORD``, cloud SDK provider chains — an unbounded set, and every miss is
#: silent. The allowlist inverts the failure mode: a variable the platform needs
#: but nobody listed makes the child fail *loudly at startup*, which is fixable,
#: instead of quietly handing out a credential.
#:
#: ``SOAPBOT_PLUGIN_*`` is the one prefix forwarded, so an operator can pass
#: deliberate plugin configuration without exposing the host's own secrets.
#: The allowlist and the sanitizer live in :mod:`soapbot.core.proc_env` so that MCP
#: servers — which are untrusted by the same argument — get the same treatment instead
#: of inheriting the whole host environment. The private aliases keep the names this
#: module has always exported.
_SAFE_ENV_KEYS = SAFE_ENV_KEYS
_SAFE_ENV_PREFIX = SAFE_ENV_PREFIX
sanitize_env = sanitize_env


class IsolationError(RuntimeError):
    """The plugin process misbehaved at the transport level."""


class PluginCrashedError(IsolationError):
    """The plugin process died (exit, signal, segfault, ``os._exit``)."""


class PluginTimeoutError(IsolationError):
    """The plugin process did not answer within the deadline."""


class _HostAuthority:
    """Marker proving a call comes from host code that holds this instance.

    Not a cryptographic control — a plugin running in this interpreter could import
    this module and reach the singleton. It exists to stop the *naive* escalation
    (``ctx._session_ledger.record("me", "any-group")``) and to make the intent of
    the API obvious. The unbypassable boundary is the process split; see the module
    docstring for why that distinction matters and is stated rather than blurred.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<host authority>"


HOST_AUTHORITY = _HostAuthority()


@dataclass(slots=True)
class SessionLedger:
    """Host-owned record of which sessions each plugin may send to.

    The previous design kept a plain ``set`` on ``PluginContext``, so a plugin could
    call ``ctx._observed_sessions.add("onebot11:group:<any>")`` and then message any
    group it liked. The set moved here, writes require :data:`HOST_AUTHORITY`, and
    the context only ever calls :meth:`permits`.
    """

    _by_plugin: dict[str, set[str]] = field(default_factory=dict)

    def record(self, plugin: str, session_key: str, *, authority: Any = None) -> None:
        if authority is not HOST_AUTHORITY:
            raise PermissionError("session grants may only be written by the host")
        self._by_plugin.setdefault(plugin, set()).add(session_key)

    def permits(self, plugin: str, session_key: str) -> bool:
        return session_key in self._by_plugin.get(plugin, ())

    def sessions_for(self, plugin: str) -> frozenset[str]:
        return frozenset(self._by_plugin.get(plugin, ()))

    def forget_plugin(self, plugin: str, *, authority: Any = None) -> None:
        """Drop a plugin's grant on unload, so a reload starts from nothing."""
        if authority is not HOST_AUTHORITY:
            raise PermissionError("session grants may only be cleared by the host")
        self._by_plugin.pop(plugin, None)


class NullLedger:
    """A ledger that permits nothing and records nothing.

    The default on a bare ``PluginContext``: an object that has not been bound to a
    host must not be able to send anywhere, so the safe default is "no sessions"
    rather than "a writable set".
    """

    __slots__ = ()

    def record(self, plugin: str, session_key: str, *, authority: Any = None) -> None:
        return None

    def permits(self, plugin: str, session_key: str) -> bool:
        return False

    def sessions_for(self, plugin: str) -> frozenset[str]:
        return frozenset()

    def forget_plugin(self, plugin: str, *, authority: Any = None) -> None:
        return None


# --------------------------------------------------------------------------- ipc

#: Runs inside the child. Kept as a module-level constant (not a nested function)
#: so it is importable by path from a fresh interpreter.
_CHILD_BOOTSTRAP = r'''
import asyncio, importlib.util, inspect, json, os, sys, traceback

# Never write .pyc: a compiled artefact is not covered by the approved content digest
# (``integrity.py`` excludes it because the interpreter rewrites it), so one planted in
# the plugin directory would execute without being part of the reviewed bytes
# (audit S-SUP-10). The host also purges any that exist before import; this keeps their
# absence the normal state instead of something to re-clean on every load.
sys.dont_write_bytecode = True

# Injected from the host's MAX_FRAME_BYTES at module load. This script is executed
# by a fresh -I interpreter, so a host module name here would raise NameError.
_MAX_FRAME_BYTES = __MAX_FRAME_BYTES__
_MAX_DEPTH = __MAX_JSON_DEPTH__


def _depth(raw):
    # Inlined, not imported: this script runs under a fresh -I interpreter that must not
    # be able to import the host package. Same algorithm as
    # soapbot.core.jsonguard.depth_of.
    depth = deepest = 0
    for byte in raw:
        if byte in (0x7B, 0x5B):      # { [
            depth += 1
            if depth > deepest:
                deepest = depth
        elif byte in (0x7D, 0x5D):    # } ]
            if depth:
                depth -= 1
    return deepest

class _HostPackageBlocker:
    """Refuse to import the host package inside a plugin process.

    ``-I`` drops PYTHON* variables and the *user* site directory, but it keeps the
    interpreter's own site-packages on sys.path. The host package is installed there
    in every real deployment (the Dockerfile does ``pip install``), so ``import
    soapbot`` succeeded in the child and the guarantee in docs/plugin-isolation.md
    only held on a machine where the package was *not* installed. Measured on Linux
    CI, where ``pip install -e .`` made that test fail; it passed locally for the
    wrong reason.

    A meta path finder is the narrow fix: third-party libraries stay importable
    (plugins legitimately use httpx), only the host namespace is refused.
    """

    def find_spec(self, name, path=None, target=None):
        if name == "soapbot" or name.startswith("soapbot."):
            raise ImportError("plugin processes may not import " + name)
        return None


sys.meta_path.insert(0, _HostPackageBlocker())

def _send(msg):
    data = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    if len(data) > _MAX_FRAME_BYTES:
        error = "outbound frame too large: %d bytes > %d limit" % (len(data), _MAX_FRAME_BYTES)
        msg = {"ok": False, "error": error}
        data = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(len(data).to_bytes(4, "big"))
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()

def _apply_limits():
    """Lower the child's own ceilings. Best effort; POSIX only."""
    try:
        import resource
        # The default MUST stay a literal. This function is part of
        # _CHILD_BOOTSTRAP, a standalone script run by a fresh -I interpreter which
        # cannot import the host package. Referencing DEFAULT_PLUGIN_MEMORY_BYTES
        # here raised NameError that a bare "except: pass" swallowed, so *every*
        # limit silently stopped being applied. The resident worker already had this
        # fixed; the one-shot runner had the same defect.
        cap = int(os.environ.get("SOAPBOT_PLUGIN_MEM_BYTES") or 512 * 1024 * 1024)
        # Address space: a memory-bomb plugin dies alone instead of taking the bot
        # down with it (the OOM killer picks the largest process, not the guilty one).
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        # No core dumps: a dump of this process can contain host memory inherited
        # before exec, which would turn a crash into a disclosure.
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except ImportError:
        pass  # Windows: no rlimits at all. The only expected way to get here.
    except Exception:
        # Visible rather than silent: a containment failure must show up in the
        # stderr drain, not disappear into a bare pass.
        traceback.print_exc(file=sys.stderr)

async def _invoke(fn, payload):
    caller = payload.get("caller") or {}
    args = payload.get("args") or []
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        params = []
    if len(params) >= 2:
        out = fn(caller, args)
    elif len(params) == 1:
        out = fn(caller)
    else:
        out = fn()
    if inspect.isawaitable(out):
        out = await out
    return out

def _boot_path(req):
    """Re-check the plugin directory inside the child. Defence in depth.

    The host validated the path before passing it, but the request crosses a pipe.
    A tampered request must not be able to point the child's import machinery at an
    arbitrary file, so resolve it here too and require a real main.py inside the root.
    """
    raw = req.get("plugin_dir")
    if not isinstance(raw, str) or not raw:
        raise ValueError("missing plugin_dir")
    root = os.path.realpath(raw)
    if not os.path.isdir(root):
        raise ValueError("plugin_dir is not a directory")
    entry = os.path.realpath(os.path.join(root, "main.py"))
    if os.path.commonpath([root, entry]) != root:
        raise ValueError("main.py escapes plugin_dir")
    if not os.path.isfile(entry) or os.path.islink(os.path.join(root, "main.py")):
        raise ValueError("main.py is not a regular file")
    return root, entry


def main():
    _apply_limits()
    raw = sys.stdin.buffer.read(_MAX_FRAME_BYTES + 1)
    if len(raw) > _MAX_FRAME_BYTES:
        _send({"ok": False, "error": "inbound request too large: %d bytes > %d limit"
               % (len(raw), _MAX_FRAME_BYTES)})
        return
    try:
        # Before the decode: a nested request raises RecursionError, which is not a
        # ValueError and would escape this handler.
        deepest = _depth(raw)
        if deepest > _MAX_DEPTH:
            raise ValueError("request nested %d deep > %d limit" % (deepest, _MAX_DEPTH))
        req = json.loads(raw.decode("utf-8"))
        if not isinstance(req, dict):
            raise ValueError("request is not an object")
        attr = req.get("attr") or "Plugin"
        if not isinstance(attr, str) or not attr.isidentifier():
            raise ValueError("invalid attr")
        root, entry = _boot_path(req)
    except (ValueError, UnicodeDecodeError, OSError) as exc:
        _send({"ok": False, "error": type(exc).__name__})
        return
    sys.path.insert(0, root)
    try:
        spec = importlib.util.spec_from_file_location("plugin_main", entry)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        target = getattr(mod, attr)

        handler = req.get("handler")
        if handler:
            # Entry point is a class: instantiate, then resolve the named handler.
            inst = target()
            fn = getattr(inst, handler, None)
            if fn is None:
                _send({"ok": False, "error": "no such handler"})
                return
        else:
            fn = target

        result = asyncio.run(_invoke(fn, req.get("payload") or {}))
        # Only JSON-able results cross the boundary. Refusing anything else stops
        # the child from handing the parent a pickled object graph to revive.
        if not isinstance(result, (str, int, float, bool, type(None), dict, list)):
            _send({"ok": False, "error": "non-serialisable result"})
            return
        _send({"ok": True, "result": result})
    except BaseException as exc:
        # ``BaseException`` is deliberate here, not a slip: this is the plugin
        # *subprocess* boundary, and anything the child does not report is a child that
        # dies with the parent still waiting on a reply. ``except Exception`` would let
        # ``SystemExit`` and ``KeyboardInterrupt`` (and a cancel delivered into the
        # child) escape the reporting path. Do not "fix" this to ``Exception``.
        #
        # Report the type only: the message is plugin-controlled and routinely
        # contains paths, tokens or another user's data.
        _send({"ok": False, "error": type(exc).__name__})

if __name__ == "__main__":
    main()
'''

# Both child scripts are standalone -I programs. Inject the one shared protocol
# constant as a literal so the parent, the resident worker and the one-shot runner
# can never disagree about the frame budget.
_CHILD_BOOTSTRAP = _CHILD_BOOTSTRAP.replace("__MAX_FRAME_BYTES__", str(MAX_FRAME_BYTES))
_CHILD_BOOTSTRAP = _CHILD_BOOTSTRAP.replace(
    "__MAX_JSON_DEPTH__", str(settings.max_json_depth)
)


async def _read_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    header = await reader.readexactly(4)
    length = int.from_bytes(header, "big")
    if length <= 0 or length > MAX_FRAME_BYTES:
        raise IsolationError(
            f"refusing frame of {length} bytes (limit {MAX_FRAME_BYTES})"
        )
    body = await reader.readexactly(length)
    # Depth before decode. A plugin is untrusted code by definition, and ``json.loads``
    # on a deeply nested frame raises ``RecursionError`` — not a ``ValueError``, so it
    # would escape the handler below and kill the awaiting task instead of failing the
    # call. The size limit above does not help: 64 KB of ``[`` is 65536 levels.
    try:
        check_depth(body)
    except JsonTooDeepError as exc:
        raise IsolationError(str(exc)) from exc
    return json.loads(body.decode("utf-8"))


class IsolatedRunner:
    """Runs a plugin entry point in a child process and returns its reply.

    Usage is intentionally narrow: this is a *measurement/execution primitive*, not
    a second plugin system. It exists so the host has a way to run untrusted code
    whose failure cannot reach host state.
    """

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        memory_bytes: int = DEFAULT_PLUGIN_MEMORY_BYTES,
    ) -> None:
        self.timeout = timeout
        self.memory_bytes = memory_bytes

    def _limits_supported(self) -> bool:
        return sys.platform != "win32"

    async def run_entry(
        self,
        *,
        plugin_dir: Path,
        attr: str = "Plugin",
        handler: str = "",
        payload: Any = None,
    ) -> Any:
        """Execute ``plugin_dir/main.py:attr`` in a child process.

        Returns the decoded reply, or raises :class:`PluginTimeoutError` /
        :class:`PluginCrashedError`. The caller never sees an exception type from the
        plugin: only these three, all host-defined.
        """
        # Allowlist, not the inherited environ: see ``sanitize_env``. This is the
        # difference between "a plugin process" and "a plugin process holding the
        # master key".
        from soapbot.plugins.supervisor import _running_as_windows_system

        if _running_as_windows_system():
            raise IsolationError("refusing plugin execution under Windows SYSTEM")
        env = sanitize_env(extra={"SOAPBOT_PLUGIN_MEM_BYTES": str(self.memory_bytes)})

        if not isinstance(attr, str) or not attr.isidentifier():
            raise IsolationError("invalid plugin entry attribute")
        request = json.dumps(
            {
                "plugin_dir": str(plugin_dir),
                "attr": attr,
                "handler": handler,
                "payload": payload,
            }
        ).encode("utf-8")
        if len(request) > MAX_FRAME_BYTES:
            raise IsolationError(
                f"refusing to send request of {len(request)} bytes "
                f"(limit {MAX_FRAME_BYTES})"
            )

        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",  # isolated mode: ignore PYTHON* env and user site-packages
                # A file, not "-c": the command line has a hard 32 KiB ceiling on
                # Windows. See worker_script_path().
                str(worker_script_path(_CHILD_BOOTSTRAP)),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                # A scratch directory, not the plugin directory: plugin dirs sit
                # under ``data/plugins/<name>``, where ``../..`` is the data tree
                # (secret.key, jwt.key, .env, the DB). See plugin_scratch_dir().
                cwd=str(plugin_scratch_dir(plugin_dir.name)),
                # Own process group/session, so a kill reaches grandchildren too.
                # Without this a plugin that spawns 20 helpers (measured working)
                # leaves them running after the parent is reaped: the timeout kills
                # the direct child and the orphans keep holding CPU and memory.
                start_new_session=(sys.platform != "win32"),
                creationflags=(_CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0),
                # Privilege separation only when configured, and only as kwargs the
                # current loop accepts (uvloop rejects them even as None). Empty when
                # unconfigured — absent kwargs mean "keep the parent's identity".
                # The splat of a plain dict trips mypy's "overrides every keyword"
                # rule here and in PluginWorker.start (see plugin_identity's
                # docstring); the helper is constrained to user/group by inspection
                # in tests, so the ignore is scoped to exactly that risk.
                **privilege_spawn_kwargs(),  # type: ignore[arg-type]
            )
        except OSError as exc:  # pragma: no cover - depends on environment
            raise IsolationError(f"could not start plugin process: {exc}") from exc

        # ``communicate()`` reads stdout until EOF with no byte ceiling: a plugin
        # writing junk directly to fd 1 could make the *host* buffer arbitrarily
        # much data. Read exactly one bounded length-prefixed frame instead.
        assert proc.stdin and proc.stdout and proc.stderr
        try:
            proc.stdin.write(request)
            # Bounded: a child that never reads its stdin fills the 64 KiB pipe and
            # ``drain()`` then waits forever, which looks exactly like a hung host
            # (audit S-PLUG-09). The read side is already bounded below.
            await asyncio.wait_for(proc.stdin.drain(), timeout=self.timeout)
            proc.stdin.close()
            # Keep stderr draining so a chatty child cannot block on its own stderr
            # pipe while the parent waits for the reply.
            stderr_task = asyncio.create_task(proc.stderr.read(64 * 1024))
            try:
                header = await asyncio.wait_for(
                    proc.stdout.readexactly(4), timeout=self.timeout
                )
                length = int.from_bytes(header, "big")
                if length <= 0 or length > MAX_FRAME_BYTES:
                    raise IsolationError(
                        f"refusing frame of {length} bytes (limit {MAX_FRAME_BYTES})"
                    )
                body = await asyncio.wait_for(
                    proc.stdout.readexactly(length), timeout=self.timeout
                )
                stdout = header + body
                # Reap with a bound: a child that keeps writing after its reply must
                # not hold the parent on proc.wait() forever.
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except TimeoutError:
                    _kill_tree(proc)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.IncompleteReadError as exc:
                raise PluginCrashedError("plugin process produced no output") from exc
            except TimeoutError as exc:
                # The parent kills the child *tree*: its own SIGTERM handling is
                # irrelevant, and helpers die with it.
                _kill_tree(proc)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                raise PluginTimeoutError(
                    f"plugin did not answer within {self.timeout:.1f}s"
                ) from exc
            finally:
                stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await stderr_task
        except TimeoutError as exc:
            # Its own handler, not the OSError one: TimeoutError is not an OSError, and a
            # bare escape would reach the caller looking like an unrelated bug.
            _kill_tree(proc)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            kill_group_after_exit(proc.pid)
            raise PluginTimeoutError(
                f"plugin did not read its request within {self.timeout:.1f}s"
            ) from exc
        except OSError as exc:  # pragma: no cover - platform dependent
            raise IsolationError(f"plugin I/O failed: {type(exc).__name__}") from exc
        finally:
            # Every exit — reply, crash, timeout — must reap the child before dropping
            # it. An unreaped child surfaces later as "subprocess N is still running"
            # when the Popen is collected (attributed to whatever test runs then), and
            # as an orphan in production. Then its pipes must not wait for garbage
            # collection either.
            if proc.returncode is None:
                _kill_tree(proc)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
            close_process_transport(proc)

        # The success path used to contain nothing that signalled the group: the child
        # answered, exited 0, and any helper it forked kept running — once per call, for
        # a plugin that starts one each time. ``proc.kill()`` only runs when something
        # went wrong, which is exactly backwards (S-PLUG-02).
        kill_group_after_exit(proc.pid)

        if proc.returncode != 0:
            # Never include stderr text in the exception: it is plugin-controlled and
            # routinely contains paths, tokens or another user's data.
            raise PluginCrashedError(
                f"plugin process exited with code {proc.returncode}"
            )

        if not stdout:
            raise PluginCrashedError("plugin process produced no output")

        try:
            if len(stdout) < 4:
                raise ValueError("truncated length header")
            length = int.from_bytes(stdout[:4], "big")
            if length <= 0 or length > MAX_FRAME_BYTES:
                raise IsolationError(
                    f"refusing frame of {length} bytes (limit {MAX_FRAME_BYTES})"
                )
            body = stdout[4 : 4 + length]
            if len(body) != length:
                raise ValueError("truncated frame body")
            # A reply is plugin-controlled too. ``check_depth`` raises ``JsonTooDeep``,
            # a ``ValueError``, so it lands in the handler below rather than escaping.
            check_depth(body)
            reply = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise IsolationError("plugin sent a malformed frame") from exc

        if not reply.get("ok"):
            raise PluginCrashedError(f"plugin reported {reply.get('error', 'error')}")
        return reply.get("result")


class SuppressProcessLookup:
    """Swallow the race where the child already exited before ``kill()``."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None and issubclass(exc_type, ProcessLookupError)
