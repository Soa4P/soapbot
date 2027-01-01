"""Plugin discovery, loading, unloading and hot reload.

Security posture of this module
-------------------------------
Loading a plugin is **executing third-party code**. The loader is therefore the
highest-risk component in the plugin system, and every decision here is made to
keep that execution predictable and reversible:

1. **Nothing loads implicitly.** A plugin present on disk is *discovered*, not
   loaded. Enabling is an explicit operator action. A plugin dropped into
   ``data/plugins/`` by an attacker who has write access to the data directory must
   not run on the next restart.

2. **Untrusted trust level requires opt-in.** ``trust: untrusted`` (the default)
   combined with any sensitive capability is refused unless the operator set
   ``allow_untrusted`` explicitly. This makes "install a plugin that can make HTTP
   requests and read memory" a deliberate, recorded choice.

3. **Manifest validated before import.** The name, entry point and dependency
   declarations are checked *before* the module is imported, so a hostile manifest
   never reaches the import machinery.

4. **Import is scoped and reversible.** Each plugin gets its own package namespace
   under ``soapbot_plugins.<name>``; unload removes exactly those modules. A
   plugin cannot shadow a stdlib or soapbot module by choosing a clever name,
   because its modules are always imported under that prefix.

5. **Failure is contained and rolled back.** If ``setup()`` raises, the plugin is
   unloaded, its registrations are discarded and the previous state is restored —
   a broken plugin update must not take the bot down or leave half-registered
   commands behind.

6. **Reload is ordered.** Old instance is torn down (``teardown()``, cron jobs
   cancelled, modules purged) *before* the new one is constructed. The reverse
   order leaves two instances holding the same command names and double-firing
   cron jobs.

7. **Every step is audited.** Load, unload, refusal and failure all produce an
   audit record naming the plugin and the reason.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import re
import shutil
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from soapbot import __version__
from soapbot.config import settings
from soapbot.plugins.attestation import (
    AttestationVerdict,
    RuntimeAttestation,
    build_attestation,
)
from soapbot.plugins.audit import audit_plugin_tree
from soapbot.plugins.context import PluginContext
from soapbot.plugins.integrity import compare_async as compare_integrity_async
from soapbot.plugins.integrity import digest_tree, purge_bytecode
from soapbot.plugins.integrity import forget as forget_integrity
from soapbot.plugins.isolation import DEFAULT_PLUGIN_MEMORY_BYTES
from soapbot.plugins.manifest import (
    MANIFEST_ALT_FILENAME,
    MANIFEST_FILENAME,
    TRUST_GATED_CAPABILITIES,
    ManifestError,
    PluginManifest,
    check_host_compatibility,
    digest_bytes,
    parse_manifest,
)
from soapbot.plugins.sandbox import (
    CapabilityGrant,
    CapabilityGuard,
    PluginInvocation,
)
from soapbot.security.audit import AuditLog, get_audit_log

logger = logging.getLogger(__name__)

#: Per-plugin caps on what one ready frame may announce (S-PLUG-03). Generous for any
#: real plugin (a large one registers tens of commands), small enough that a hostile
#: frame cannot make every message walk thousands of hooks.
MAX_PLUGIN_COMMANDS = 128
MAX_PLUGIN_CRONS = 32
MAX_PLUGIN_HOOKS = 32

#: Root package under which every plugin module is imported. Fixed, so a plugin's
#: modules can never collide with ``soapbot.*`` or the standard library.
PLUGIN_NAMESPACE = "soapbot_plugins"

#: Plugin ids are directory names. Mirrors ``manifest._NAME_RE`` but is kept
#: local because ``load()`` must reject a hostile name even when no manifest is
#: ever read (e.g. a name that escapes the root but has no plugin.yaml).
_PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,40}$")

MAX_MANIFEST_BYTES = 64 * 1024
"""A manifest is metadata, not content. A large one is either a mistake or an
attempt to make validation read attacker-sized input."""


class PluginLoadError(RuntimeError):
    """Raised when a plugin cannot be loaded. Never swallowed silently."""


class PluginBlockedError(PluginLoadError):
    """The exact release on disk is on a blocklist.

    A subclass so the API can say *why* a load was refused without echoing the
    refusal text: the generic load handler deliberately strips exception messages
    because plugin-authored text is attacker-controlled, but "this version is
    blocked" is a host decision and the operator needs to be told it.
    """


@dataclass(slots=True)
class LoadedPlugin:
    """A plugin instance plus everything needed to tear it down cleanly."""

    manifest: PluginManifest
    path: Path
    instance: Any
    context: PluginContext
    module_names: list[str] = field(default_factory=list)
    integrity: str = "unknown"
    """Result of the content check at load time: ``ok`` / ``changed`` / ``unknown``.

    Exposed on the loaded record so ``/api/plugins`` can show "running, but the code no
    longer matches what was approved" — a state that only exists because ``warn`` mode
    allowed the load. Without it, that is invisible from the panel.
    """
    """Fully-qualified module names created by this load, for exact unloading."""

    loaded_at: float = field(default_factory=time.time)
    last_error: str = ""
    invocations: int = 0

    worker: Any = None
    """Non-``None`` when this plugin runs in an isolated worker process.

    When set, ``instance`` is ``None`` — the plugin's code is *not* in this
    interpreter, so dispatch must go through ``worker.invoke``. Keeping both fields
    on one record (rather than a subclass) means every call site that asks "is this
    plugin loaded?" keeps working, and the isolation decision is visible where the
    plugin is represented instead of being spread across the dispatcher.
    """

    @property
    def isolated(self) -> bool:
        return self.worker is not None

    @property
    def name(self) -> str:
        return self.manifest.name

    def to_dict(self) -> dict[str, Any]:
        data = self.manifest.to_dict()
        data.update(
            {
                "path": str(self.path),
                "loaded_at": self.loaded_at,
                "last_error": self.last_error,
                "invocations": self.invocations,
                "api": self.context.exported_api(),
            }
        )
        return data


@dataclass(slots=True)
class DiscoveryReport:
    """Outcome of scanning the plugin directory.

    Separated from loading because "what is installed" and "what is running" are
    different questions, and conflating them is how an unvetted plugin ends up
    running.
    """

    found: list[PluginManifest] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)
    """(path, reason) for manifests that failed validation."""


@dataclass(slots=True)
class LoadReport:
    """Outcome of loading the approved set at startup."""

    loaded: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    """(plugin name, reason). Reported at ``/api/plugins`` rather than raised."""


class PluginLoader:
    def __init__(
        self,
        *,
        plugins_dir: Path,
        audit: AuditLog | None = None,
        host_version: str = __version__,
        allow_untrusted: bool = False,
        crypto=None,
        storage_backend: dict[str, dict[str, Any]] | None = None,
        memory=None,
        kb=None,
        supervisor=None,
        worker_timeout: float = 8.0,
        worker_memory_bytes: int = DEFAULT_PLUGIN_MEMORY_BYTES,
        approvals=None,
        blocked_provider: Callable[[], Awaitable[Mapping[str, str]]] | None = None,
        blocklist_path: Path | None = None,
    ) -> None:
        self.plugins_dir = Path(plugins_dir)
        # A version blocked *after* it was installed must not run on the next restart.
        # ``blocked_provider`` is an async source for the full map (shipped blocks plus
        # whatever the community index learned); it is installed by PluginManager, which
        # owns the IndexClient. Embedded loaders without a manager still get the shipped
        # list, so this check never becomes "no blocks because nobody wired the network".
        self.blocked_provider = blocked_provider
        self._blocklist_path = blocklist_path
        self._local_blocked: dict[str, str] | None = None
        # When present, plugins load into their own process instead of this one.
        # ``None`` keeps the legacy in-process behaviour so existing tests and
        # embedded deployments (and platforms where subprocess isolation is
        # unavailable) still work — but the deployment default should be isolated.
        self.supervisor = supervisor
        self.worker_timeout = worker_timeout
        self.worker_memory_bytes = worker_memory_bytes
        # Set by ``PluginManager.install_isolation``. The loader needs it to install
        # a per-plugin surface router before a worker can issue its first callback.
        # ``None`` keeps in-process loading working unchanged.
        self.manager_ref = None
        # The stores backing ``ctx.memory`` / ``ctx.kb``. Held by the loader and
        # handed to each plugin context, so a plugin never receives the database or
        # the store itself — only the narrow APIs in ``plugins.memory_api``.
        self.memory = memory
        self.kb = kb
        self.audit = audit or get_audit_log()
        self.host_version = host_version
        self.allow_untrusted = allow_untrusted
        self.crypto = crypto
        self.storage_backend = storage_backend if storage_backend is not None else {}
        # One ledger for the whole loader: it is the host's record of which
        # sessions each plugin may send to. Created here (host side) and never
        # handed to a plugin as a writable object.
        from soapbot.plugins.isolation import SessionLedger

        self.session_ledger = SessionLedger()
        self._loaded: dict[str, LoadedPlugin] = {}
        # Per-plugin lifecycle locks: load/unload/reload all await slow work (blocklist
        # refresh, integrity hashing, worker handshake) between checking `_loaded` and
        # mutating it. Without serialisation two concurrent /load requests both passed
        # the pre-check and ran setup twice; per-plugin means one slow plugin does not
        # block another plugin's lifecycle calls.
        self._lifecycle_locks: dict[str, asyncio.Lock] = {}
        #: Plugins whose unload was scheduled by :meth:`revoke` (kept so tests and the
        #: audit detail can tell "revoked and stopped" from "revoked, still loaded").
        self._pending_unloads: set[str] = set()
        #: Portable proof of the exact artifact + policy + execution combination that
        #: was loaded. Rebuilt on every load (and therefore every reload), never copied
        #: from the install-time scan.
        self._attestations: dict[str, RuntimeAttestation] = {}
        # Approval decisions survive restarts through ``ApprovalStore``. ``None``
        # keeps the in-memory behaviour for tests and embedded use, but the
        # deployment path always supplies a store: an approval that vanishes on
        # restart is not an approval, and a headless deployment has no WebUI to
        # re-grant it.
        self.approvals = approvals
        self._approved: dict[str, frozenset[str]] = {}
        #: In-memory trust decisions; see :meth:`operator_trusts`.
        self._trusted: set[str] = set()
        """plugin name -> approved capability values, set by the operator.

        Mirrors ``self.approvals`` for in-process lookups. Populated from the store
        on first read (see :meth:`_sync_approvals`) so a caller cannot observe an
        empty map while the file on disk says otherwise.
        """
        self._approvals_synced = approvals is None

    # ------------------------------------------------------------- discovery
    def discover(self) -> DiscoveryReport:
        """Scan for manifests. Reads metadata only; imports nothing."""
        report = DiscoveryReport()
        if not self.plugins_dir.exists():
            return report

        for entry in sorted(self.plugins_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith((".", "_")):
                continue
            # Refuse symlinks pointing outside the plugins directory: a link is
            # otherwise a way to make the loader import code from anywhere.
            if entry.is_symlink():
                report.rejected.append((str(entry), "symlinked plugin directory"))
                continue
            try:
                manifest = self._read_manifest(entry)
            except ManifestError as exc:
                report.rejected.append((str(entry), str(exc)))
                self.audit.record(
                    kind="plugin",
                    action="discover",
                    outcome="deny",
                    detail=f"dir={entry.name} {exc}",
                    plugin=entry.name,
                )
                continue
            except OSError as exc:
                report.rejected.append((str(entry), f"unreadable: {exc}"))
                continue
            report.found.append(manifest)
        return report

    def _read_manifest(self, directory: Path) -> PluginManifest:
        """Read the manifest and require its name to match the directory.

        The name/directory agreement is what makes "which plugin is this" have one
        answer, but it is checked *here* rather than in :meth:`read_manifest` because
        the installer parses the manifest before the directory has its final name.
        """
        manifest = self.read_manifest(directory)
        if manifest.name != directory.name:
            raise ManifestError(
                f"manifest name {manifest.name!r} does not match directory "
                f"{directory.name!r}"
            )
        return manifest

    def read_manifest(self, directory: Path) -> PluginManifest:
        """Parse and validate ``plugin.yaml`` in ``directory``, ignoring its name."""
        candidate = None
        for filename in (MANIFEST_FILENAME, MANIFEST_ALT_FILENAME):
            path = directory / filename
            if path.is_file():
                candidate = path
                break
        if candidate is None:
            raise ManifestError(f"no {MANIFEST_FILENAME} in {directory.name}")

        size = candidate.stat().st_size
        if size > MAX_MANIFEST_BYTES:
            raise ManifestError(f"manifest is {size} bytes (max {MAX_MANIFEST_BYTES})")

        raw_bytes = candidate.read_bytes()
        digest = digest_bytes(raw_bytes)
        try:
            # yaml.safe_load, never yaml.load: full_load can construct arbitrary
            # Python objects from tags like !!python/object/apply, which is remote
            # code execution during *parsing*, before any of our checks run.
            decoded = yaml.safe_load(raw_bytes.decode("utf-8"))
        except yaml.YAMLError as exc:
            raise ManifestError(f"malformed YAML: {exc}") from exc
        except UnicodeDecodeError as exc:
            raise ManifestError("manifest is not valid UTF-8") from exc

        manifest = parse_manifest(decoded, digest=digest)
        check_host_compatibility(manifest, self.host_version)
        return manifest

    # ---------------------------------------------------------------- loading
    def _sync_approvals(self) -> None:
        """One-shot read of the persistent store into ``_approved``.

        Lazy rather than eager so constructing a loader never touches disk: tests
        build loaders for directories that intentionally do not exist, and a
        constructor that reads a file would make ``PluginLoader(...)`` raise for
        reasons unrelated to the test's subject.
        """
        if self._approvals_synced or self.approvals is None:
            return
        self._approvals_synced = True
        for name, record in self.approvals.all().items():
            self._approved[name] = record.capabilities

    async def hash_plugin(self, name: str) -> str:
        """Digest a plugin's code without blocking the event loop.

        ``approve`` hashes synchronously because its callers include the CLI, but the
        WebUI approval path runs inside a request handler: hashing a large plugin tree
        there stalls every other task, chat included. The two halves must stay
        consistent — this clears the cache exactly as ``approve`` would, then hashes in
        a worker thread.
        """
        directory = self.plugins_dir / name
        if not directory.is_dir():
            return ""

        def _compute() -> str:
            forget_integrity(directory)
            try:
                return digest_tree(directory)
            except OSError as exc:  # pragma: no cover - unreadable tree
                logger.warning("could not hash plugin %s: %s", name, exc)
                return ""

        return await asyncio.to_thread(_compute)

    def approve(
        self,
        name: str,
        capabilities: set[str] | frozenset[str] | None = None,
        *,
        actor: str = "",
        manifest_digest: str = "",
        content_digest: str | None = None,
        trusted: bool | None = None,
    ) -> None:
        """Operator action: approve capabilities for a plugin.

        ``trusted`` is the operator's separate answer to "have you read this code?" and
        is what the sensitive-capability gate reads. ``None`` keeps the previous value,
        so granting one more capability cannot silently drop (or grant) trust.

        Approval is stored **separately from the manifest** on purpose. A plugin
        that updates its manifest to add ``HTTP`` must come back for approval; it
        cannot self-approve by editing a file it controls.

        The decision is written through to :class:`ApprovalStore`, so it holds
        across a restart. ``manifest_digest`` is recorded for drift reporting; pass
        the manifest's digest when it is known so that a later silent edit is
        visible to ``soapbot doctor``.
        """
        self._sync_approvals()
        caps = frozenset(capabilities or ())
        self._approved[name] = caps
        # In-memory mirror of the trust decision, so a loader without an approval store
        # (hand-assembled runtimes, tests, embedders) can still record one. The store,
        # when present, remains the durable answer and is written below.
        if trusted is True:
            self._trusted.add(name)
        elif trusted is False:
            self._trusted.discard(name)
        # Hash the code as it is *now*, at the moment of the decision. Doing this here
        # rather than at load time is what makes the digest an approval of reviewed
        # bytes: a load-time hash would record whatever is on disk when the plugin is
        # started, which is exactly the value an attacker controls.
        # ``content_digest`` may be supplied by an async caller that already paid the
        # hashing cost off the event loop (see ``hash_plugin``); otherwise it is done
        # here, synchronously, which is correct for CLI and test callers.
        #
        # An *empty* string falls back too. ``hash_plugin`` returns "" when the tree is
        # unreadable, and recording that as the approved digest would silently downgrade
        # the plugin to ``unknown`` — the one state the integrity check deliberately does
        # not block. Falling back re-hashes, so an unreadable tree is still recorded as
        # unverified but never because a caller passed a blank.
        if not content_digest:
            content_digest = ""
            directory = self.plugins_dir / name
            if directory.is_dir():
                try:
                    forget_integrity(directory)
                    content_digest = digest_tree(directory)
                except OSError as exc:  # pragma: no cover - unreadable tree
                    logger.warning(
                        "could not hash plugin %s at approval time: %s", name, exc
                    )
        if self.approvals is not None:
            self.approvals.approve(
                name,
                caps,
                digest=manifest_digest,
                content_digest=content_digest,
                actor=actor or "loader",
                trusted=trusted,
            )

    def revoke(self, name: str, *, actor: str = "") -> None:
        """Withdraw approval and make it effective immediately.

        A loaded plugin's ``CapabilityGuard`` holds a *frozen* grant taken at load
        time, so dropping the approval record alone left the running plugin with its
        old powers until someone reloaded it (S-PLUG-05). Revocation is the
        stop-the-bleeding gesture — an operator who revokes ``send`` after abuse
        expects the very next call to fail, not the next restart. We therefore unload
        the plugin synchronously: the audit trail still distinguishes "revoked" from
        "unloaded" by action, and the plugin stays unapproved so it will not come back
        on restart either.
        """
        self._sync_approvals()
        self._approved.pop(name, None)
        if self.approvals is not None:
            self.approvals.revoke(name)
        unloaded = False
        if name in self._loaded:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is None:
                # Called from sync context (CLI/script): there is no running plugin
                # activity to interrupt, and the next load will refuse. Log only.
                logger.warning(
                    "plugin %s revoked outside an event loop; it stays loaded until "
                    "the process restarts, but its grant is already withdrawn",
                    name,
                )
            else:
                # ``unload`` is async; schedule it and remember that we did so the
                # audit line can say the process was actually stopped.
                self._pending_unloads.add(name)
                loop.create_task(self._unload_after_revoke(name))
                unloaded = True
        self.audit.record(
            kind="plugin",
            action="revoke",
            outcome="allow",
            detail=(
                f"approval withdrawn by {actor or 'operator'}"
                + ("; plugin unloaded" if unloaded else "")
            ),
            plugin=name,
        )

    async def _unload_after_revoke(self, name: str) -> None:
        try:
            await self.unload(name)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("unload after revoke failed plugin=%s err=%s", name, exc)
        finally:
            self._pending_unloads.discard(name)

    def approve_from_manifest(
        self, manifest: PluginManifest, *, actor: str = "", trusted: bool = True
    ) -> None:
        """Convenience for 'approve exactly what this manifest declares'.

        ``trusted`` defaults to ``True`` here and only here: a caller holding the parsed
        manifest and granting its full capability set is the operator's own scripts and
        tests, which have the code in hand. The panel does **not** use this method — it
        asks the trust question explicitly, and defaults it to no.
        """
        self.approve(
            manifest.name,
            {c.value for c in manifest.capabilities},
            actor=actor,
            manifest_digest=manifest.manifest_digest,
            trusted=trusted,
        )

    def is_approved(self, name: str) -> bool:
        self._sync_approvals()
        return name in self._approved

    def operator_trusts(self, name: str) -> bool:
        """Whether the operator marked this plugin's code trustworthy.

        Read from the approval decision, never from the manifest: the manifest is a file
        the plugin author controls *after* installation, so a trust gate that read it
        would gate nothing (audit S-SUP-07). ``False`` when nothing recorded it — the
        closed direction.
        """
        if name in self._trusted:
            return True
        if self.approvals is None:
            return False
        record = self.approvals.get(name)
        return bool(record is not None and record.trusted)

    def approved_capabilities(self, name: str) -> frozenset[str]:
        self._sync_approvals()
        return self._approved.get(name, frozenset())

    def grant_for(self, manifest: PluginManifest) -> CapabilityGrant:
        from soapbot.plugins.manifest import Capability

        self._sync_approvals()
        approved = self._approved.get(manifest.name, frozenset())
        return CapabilityGrant(
            plugin=manifest.name,
            declared=manifest.capabilities,
            approved=frozenset(
                c for c in (Capability(a) for a in approved if a in {x.value for x in Capability})
            ),
        )

    async def _enforce_integrity(self, name: str, directory: Path) -> str:
        """Refuse (or warn about) code that changed after it was approved.

        Returns the verdict state so the loaded record can report it. Three outcomes:

        ``ok``       — the tree matches the digest recorded at approval.
        ``unknown``  — no digest was recorded (approved before this existed, or through
                       a loader with no persistent store). Reported, never blocked: "we
                       never recorded this" is a different claim from "this changed", and
                       conflating them would refuse every plugin on upgrade, which is how
                       an operator learns to set the mode to ``off``.
        ``changed``  — the tree differs. ``block`` raises; ``warn`` loads anyway with an
                       audit entry that says so.
        """
        mode = settings.plugin_integrity_mode
        if mode == "off":
            return "unknown"

        recorded = ""
        if self.approvals is not None:
            record = self.approvals.get(name)
            recorded = record.content_digest if record is not None else ""

        # Drop the cache entry first: reload() re-hashes the same path, and a stale
        # fingerprint would report the tree as unchanged after an edit that preserved
        # both size and mtime (a deliberate attacker move, and also what `git checkout`
        # of the same-size file can do).
        forget_integrity(directory)
        # Awaited off the loop: this hashes the tree, and a load is reachable from the
        # panel, so an inline read would stall chat and the UI for its duration.
        verdict = await compare_integrity_async(directory, recorded)

        if verdict.state != "changed":
            if verdict.state == "unknown" and recorded == "" and self.approvals is not None:
                # Fill the hole instead of only reporting it. Leaving it empty made the
                # check vacuous for every pre-existing approval: replacing main.py later
                # still compared against "" and still said ``unknown``, so the plugin was
                # never actually guarded (audit S-SUP-04). The limitation that remains is
                # honest and worth stating: this blesses whatever is on disk at the first
                # post-upgrade load, so a tree tampered with *before* that load is trusted
                # once. Every change after it is caught.
                try:
                    current = await asyncio.to_thread(digest_tree, directory)
                except OSError:  # pragma: no cover - unreadable tree
                    current = ""
                if current and self.approvals.backfill_content_digest(name, current):
                    self.audit.record(
                        kind="plugin",
                        action="load",
                        outcome="allow",
                        detail=f"recorded missing content digest {current[:19]}",
                        plugin=name,
                    )
                    logger.info(
                        "plugin %s had no recorded content digest; recorded %s so future "
                        "changes are detected",
                        name,
                        current[:19],
                    )
                else:
                    logger.info(
                        "plugin %s has no recorded content digest; integrity is unverified",
                        name,
                    )
            return verdict.state

        detail = (
            f"content changed since approval "
            f"approved={verdict.recorded[:19]} current={verdict.current[:19]}"
        )
        blocked = mode == "block"
        self.audit.record(
            kind="plugin",
            action="load",
            outcome="deny" if blocked else "allow",
            detail=detail if blocked else f"{detail} (allowed: mode=warn)",
            plugin=name,
        )
        if blocked:
            raise PluginLoadError(
                f"plugin {name} has changed since it was approved; re-approve it to load "
                f"this code (approved {verdict.recorded[:19]}, now {verdict.current[:19]})"
            )

        logger.error(
            "plugin %s loaded despite changed content (plugin_integrity_mode=warn): %s",
            name,
            detail,
        )
        return "changed"

    async def _enforce_source_audit(self, name: str, directory: Path) -> None:
        """Refuse source that names an escape primitive, before anything is imported.

        Ordering is the point: ``digest_tree`` has just confirmed these are the
        approved bytes, and neither the in-process import nor the worker spawn has
        happened yet. A refusal costs no code execution, so a plugin cannot win by
        being fast.

        Deliberately unconditional — no ``force``, no trust flag, no integrity-mode
        escape hatch. The approval says "these bytes may run"; it does not say "these
        bytes may reach ``os.system``", and the two are different decisions.
        """
        # Off the loop: this reads and parses every ``.py`` in the plugin, and a load
        # is reachable from the panel — an inline parse would stall chat and the UI for
        # as long as the tree takes (the integrity check already runs in a thread).
        violations = await asyncio.to_thread(audit_plugin_tree, directory)
        if not violations:
            return
        first = violations[0]
        self.audit.record(
            kind="plugin",
            action="load",
            outcome="deny",
            detail=(
                f"source audit: {first.rule} {first.detail} at {first.path}:{first.line}"
                + (f" (+{len(violations) - 1} more)" if len(violations) > 1 else "")
            ),
            plugin=name,
        )
        raise PluginLoadError(
            f"plugin {name} failed the source audit: {first.render()}"
            + (f" and {len(violations) - 1} more" if len(violations) > 1 else "")
        )

    async def _verify_unchanged_after_import(self, name: str, directory: Path) -> None:
        """Re-hash *after* the code ran, and refuse if the tree moved meanwhile.

        The check before import compares the bytes on disk with the approved digest; the
        import then reads those files. A writer with access to the directory can swap one
        in between — the checked bytes are not necessarily the executed bytes (audit
        S-PLUG-06). Re-hashing afterwards closes the window: if the tree no longer
        matches, what ran is not what was approved, and the caller unloads.

        The hash is deliberately recomputed rather than read from the cache: the cache is
        keyed on ``(name, size, mtime)`` and a swap can preserve both.
        """
        if settings.plugin_integrity_mode == "off" or self.approvals is None:
            return
        record = self.approvals.get(name)
        recorded = record.content_digest if record is not None else ""
        if not recorded:
            # ``unknown`` is not ``changed``: a pre-digest approval has nothing to compare
            # against, and refusing it here would be the upgrade break the pre-import
            # check already refuses to be.
            return
        forget_integrity(directory)
        verdict = await compare_integrity_async(directory, recorded)
        if verdict.state != "changed":
            return
        if settings.plugin_integrity_mode != "block":
            # ``warn`` is the operator's explicit choice to keep running changed code;
            # refusing here would make the mode mean something else than it says. The
            # event is still recorded, because "it changed while loading" is a stronger
            # signal than "it changed at some point".
            self.audit.record(
                kind="plugin",
                action="load",
                outcome="allow",
                detail="code changed between verification and import (mode=warn) "
                f"(approved={verdict.recorded[:19]} now={verdict.current[:19]})",
                plugin=name,
            )
            return
        self.audit.record(
            kind="plugin",
            action="load",
            outcome="deny",
            detail="code changed between verification and import "
            f"(approved={verdict.recorded[:19]} now={verdict.current[:19]})",
            plugin=name,
        )
        raise PluginLoadError(
            f"plugin {name} changed on disk while it was being loaded; it has been "
            "stopped. Re-approve the plugin to run this code"
        )

    # ------------------------------------------------------------- attestation
    def _attest(
        self,
        name: str,
        directory: Path,
        manifest: PluginManifest,
        integrity: str,
        *,
        isolated: bool,
    ) -> None:
        """Bind the artifact, policy and execution into one portable record.

        Called only after import and setup actually succeeded. An installation-time
        digest says what was reviewed; this says what ran, under which policy, and gives
        a later caller a way to re-check all three without trusting this process.
        """
        try:
            grant = self.grant_for(manifest)
            record = build_attestation(
                plugin=name,
                version=str(manifest.version),
                directory=directory,
                integrity_state=integrity,
                capabilities=tuple(c.value for c in manifest.capabilities),
                approved=tuple(c.value for c in grant.approved),
                isolated=isolated,
            )
        except Exception as exc:
            # Loading is not blocked, but there must be no silent "verified" state: a
            # plugin with no record has no portable proof, and the audit says so.
            self._attestations.pop(name, None)
            self.audit.record(
                kind="plugin",
                action="attestation",
                outcome="deny",
                detail=f"build failed: {type(exc).__name__}",
                plugin=name,
            )
            logger.error("attestation failed name=%s err=%s", name, type(exc).__name__)
            return

        self._attestations[name] = record
        self.audit.record(
            kind="plugin",
            action="attestation",
            outcome="allow",
            detail=(
                f"artifact={record.artifact_digest[:19]} "
                f"policy={record.policy_version} record={record.record_digest[:19]} "
                f"isolated={isolated} integrity={integrity}"
            ),
            plugin=name,
        )

    def attestation(self, name: str) -> RuntimeAttestation | None:
        """The record for a load that completed, or ``None`` if there is none."""
        return self._attestations.get(name)

    def verify_attestation(self, name: str) -> AttestationVerdict | None:
        """Re-verify the bound combination at runtime composition time.

        ``None`` means the plugin is not currently loaded, so there is nothing whose
        runtime combination could be verified. The caller decides whether that is
        acceptable; the method never reports it as a pass.
        """
        record = self._attestations.get(name)
        loaded = self._loaded.get(name)
        if record is None or loaded is None:
            return None
        return record.verify(loaded.path)

    def attestation_verdicts(self) -> dict[str, dict[str, Any]]:
        """Re-verify every loaded plugin, for the operator's integrity view.

        ``verify_attestation`` had no production caller: drift detection ran only in
        tests, which is a report nobody reads. Results are re-derived on each call
        rather than cached from load time — an artifact edited *after* loading has to
        show up as ``artifact_changed`` here. A plugin with no record is omitted, never
        reported as a pass.
        """
        out: dict[str, dict[str, Any]] = {}
        for name in sorted(self._attestations):
            verdict = self.verify_attestation(name)
            if verdict is None:
                continue
            out[name] = {"ok": verdict.ok, "reason": verdict.reason}
        return out

    async def _blocked_reason(self, name: str, version: str) -> str:
        """Return why this exact release must not run, or ``""``.

        ``install_from_zip`` refuses a blocked version at upload time, but that says
        nothing about a version installed *before* it was blocked — which is the common
        case: a vulnerability is found, the index adds a block, and every deployment
        that already has the package on disk keeps executing it at every restart. The
        shipped blocklist is checked first and unconditionally, so a network outage or
        a hostile index cannot talk the loader out of a decision this release made.

        Failure of the *remote* provider is fail-open for remote blocks only: a plugin
        that was fine yesterday is not broken by GitHub being down, while the local
        blocks still apply.
        """
        from soapbot.plugins.index_client import load_local_blocklist
        from soapbot.plugins.manifest import block_key

        if self._local_blocked is None:
            self._local_blocked = load_local_blocklist(self._blocklist_path)
        key = block_key(name, version)
        reason = self._local_blocked.get(key, "")
        if reason or self.blocked_provider is None:
            return reason
        try:
            blocked = await self.blocked_provider()
        except Exception:
            logger.exception(
                "plugin blocklist refresh failed while loading %s; using the shipped list",
                name,
            )
            return ""
        return blocked.get(key, "")

    def _lifecycle_lock_for(self, name: str) -> asyncio.Lock:
        lock = self._lifecycle_locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._lifecycle_locks[name] = lock
        return lock

    async def load(self, name: str, *, force: bool = False) -> LoadedPlugin:
        """Load one plugin; serialised per plugin with unload/reload."""
        async with self._lifecycle_lock_for(name):
            return await self._load(name, force=force)

    async def _load(self, name: str, *, force: bool = False) -> LoadedPlugin:
        """Load one plugin by name. Explicit; never triggered by discovery."""
        from soapbot.plugins.supervisor import _running_as_windows_system

        if _running_as_windows_system():
            raise PluginLoadError(
                "refusing to run plugins from a Windows SYSTEM service; "
                "use a dedicated least-privilege service account"
            )
        if name in self._loaded:
            raise PluginLoadError(f"plugin {name} is already loaded")

        # ``name`` arrives from an HTTP path parameter, so it must be validated
        # *before* being joined onto the plugins root. Joining first and relying on
        # a later check is fragile: the traversal fix in a prior review only worked
        # because the manifest's own name happened to disagree with ``../outside``.
        # A plugin directory whose manifest also says ``../outside`` — or any future
        # refactor that drops the name/directory comparison — would have executed
        # code from outside the plugins tree.
        if not isinstance(name, str) or not _PLUGIN_NAME_RE.match(name):
            self.audit.record(
                kind="plugin",
                action="load",
                outcome="deny",
                detail=f"invalid plugin name {str(name)[:64]!r}",
                plugin=str(name)[:64],
            )
            raise PluginLoadError(f"invalid plugin name {name!r}")

        directory = self.plugins_dir / name
        if not directory.is_dir():
            raise PluginLoadError(f"plugin directory not found: {directory}")

        # Symlink check repeated here (discover() also does it): load() is reachable
        # directly through the API without a discovery pass in between.
        if directory.is_symlink():
            raise PluginLoadError(f"plugin directory {name} is a symlink; refusing")
        root = self.plugins_dir.resolve()
        if root not in directory.resolve().parents:
            raise PluginLoadError(f"plugin directory {name} escapes the plugins root")

        manifest = self._read_manifest(directory)

        # Refuse a blocked release before *any* import. This check is deliberately not
        # gated on ``force``: reload passes ``force=True`` to skip re-asking for an
        # approval the operator already gave, but a block is a statement about these
        # bytes, not about permission. Letting ``reload`` skip it would turn a hot
        # reload into a one-click bypass of the installed-version protection.
        blocked_reason = await self._blocked_reason(manifest.name, manifest.version)
        if blocked_reason:
            self.audit.record(
                kind="plugin",
                action="load",
                outcome="deny",
                detail=f"blocked version {manifest.version}: {blocked_reason}",
                plugin=name,
            )
            raise PluginBlockedError(
                f"plugin {name} version {manifest.version} is blocked: {blocked_reason}"
            )

        if not self.is_approved(name) and not force:
            self.audit.record(
                kind="plugin",
                action="load",
                outcome="deny",
                detail="not approved by operator",
                plugin=name,
            )
            raise PluginLoadError(
                f"plugin {name} is not approved; an operator must enable it explicitly"
            )

        # Sensitive code nobody vouched for is refused unless the deployment allows it.
        #
        # The question is "did the *operator* vouch for this code", not "what does the
        # manifest say about itself". ``manifest.trust`` is written by the plugin's
        # author, so reading it here made the whole gate decorative: one word
        # (``trust: trusted``) in an author-controlled file bypassed it (audit S-SUP-07).
        # The operator's answer lives in the approval record, is set by an explicit
        # action, and defaults to untrusted.
        gated = manifest.capabilities & TRUST_GATED_CAPABILITIES
        if gated and not self.operator_trusts(name) and not self.allow_untrusted:
            self.audit.record(
                kind="plugin",
                action="load",
                outcome="deny",
                detail=f"trust-gated capabilities {sorted(c.value for c in gated)} "
                f"without operator trust (manifest says trust={manifest.trust})",
                plugin=name,
            )
            raise PluginLoadError(
                f"plugin {name} requests capabilities that need operator trust "
                f"({', '.join(sorted(c.value for c in gated))}) but the approval record "
                "does not say the code was read; re-approve it with trust, or review the "
                "code and set allow_untrusted"
            )

        # ---- content integrity ---------------------------------------------------
        # Placed after the approval/trust checks and *before* anything is imported. The
        # order is the fix: a check that runs after ``_import_plugin`` has already
        # executed the code it was supposed to vet, which is the failure mode this
        # project has hit three times (a constructor argument nobody read, a guard the
        # streaming path skipped, a sanitiser whose output was thrown away).
        # Bytecode first: ``digest_tree`` deliberately excludes ``__pycache__`` (the
        # interpreter rewrites it), which means a planted ``.pyc`` would otherwise be
        # imported without being part of the approved bytes. The child processes stop
        # writing new ones; this removes what previous runs left (audit S-SUP-10).
        removed = purge_bytecode(directory)
        if removed:
            self.audit.record(
                kind="plugin",
                action="load",
                outcome="allow",
                detail=f"removed {removed} compiled artefact(s) before import",
                plugin=name,
            )

        integrity = await self._enforce_integrity(name, directory)

        # ---- source audit --------------------------------------------------------
        # After the digest (so the bytes being parsed are the approved ones) and before
        # either load path (so nothing has been imported yet). Refusing here costs no
        # code execution; refusing after the import would mean the escape primitive had
        # already run.
        await self._enforce_source_audit(name, directory)

        grant = self.grant_for(manifest)
        guard = CapabilityGuard(grant, audit=self.audit)
        context = PluginContext(
            plugin=name,
            guard=guard,
            crypto=self.crypto,
            storage_backend=self.storage_backend,
            audit=self.audit,
            session_ledger=self.session_ledger,
            memory=self.memory,
            kb=self.kb,
        )

        # ---- isolated mode -------------------------------------------------------
        # When a supervisor is installed, the plugin's code is never imported into
        # this interpreter. That is the whole point: every in-process guarantee in
        # ``sandbox.py`` is a speed bump against ``object.__setattr__`` / ``ctypes``,
        # while a process boundary is not. The measured defect this closes: the
        # ``IsolatedRunner`` shipped earlier had **zero call sites in src/**, so
        # plugins still ran inside the host and the review's "layer 2" was a library
        # nobody used.
        if self.supervisor is not None:
            loaded = await self._load_isolated(
                name, directory, manifest, context, integrity
            )
            try:
                await self._verify_unchanged_after_import(name, directory)
            except PluginLoadError:
                # The worker already imported the code; stopping it is the only
                # correct response to "what ran is not what was approved".
                await self._unload(name)
                raise
            self._attest(name, directory, manifest, integrity, isolated=True)
            return loaded

        try:
            module_names = self._import_plugin(manifest, directory)
        except Exception as exc:
            # An import-time failure (syntax error, bad import, deliberate raise)
            # must surface as a PluginLoadError, not as whatever the plugin's code
            # happened to throw. Otherwise a caller cannot distinguish "plugin is
            # broken" from "the host is broken", and reload handlers would leak a
            # plugin-controlled exception type into their own error paths.
            self.audit.record(
                kind="plugin",
                action="load",
                outcome="block",
                detail=f"import failed: {type(exc).__name__}",
                plugin=name,
            )
            raise PluginLoadError(
                f"plugin {name} failed to import: {type(exc).__name__}: {exc}"
            ) from exc

        instance = None
        try:
            module_name, _, attr = manifest.entry.partition(":")
            module = importlib.import_module(f"{PLUGIN_NAMESPACE}.{name}.{module_name}")
            factory = getattr(module, attr, None)
            if factory is None:
                raise PluginLoadError(
                    f"entry point {manifest.entry!r} not found in module"
                )
            instance = factory() if callable(factory) else factory

            setup = getattr(instance, "setup", None)
            if setup is not None:
                result = setup(context)
                if asyncio.iscoroutine(result):
                    await result
        except Exception as exc:
            # Roll back completely: purge modules so a retry starts clean, and do
            # not leave a half-initialised instance registered anywhere.
            self._purge_modules(module_names)
            self.audit.record(
                kind="plugin",
                action="load",
                outcome="block",
                detail=f"setup failed: {type(exc).__name__}",
                plugin=name,
            )
            raise PluginLoadError(f"plugin {name} failed to initialise: {exc}") from exc

        try:
            await self._verify_unchanged_after_import(name, directory)
        except PluginLoadError:
            self._purge_modules(module_names)
            raise

        loaded = LoadedPlugin(
            manifest=manifest,
            path=directory,
            instance=instance,
            context=context,
            module_names=module_names,
            integrity=integrity,
        )
        self._loaded[name] = loaded
        self._attest(name, directory, manifest, integrity, isolated=False)
        self.audit.record(
            kind="plugin",
            action="load",
            outcome="allow",
            detail=f"v{manifest.version} trust={manifest.trust} "
            f"caps={sorted(c.value for c in manifest.capabilities)}",
            plugin=name,
        )
        logger.info("plugin loaded name=%s version=%s", name, manifest.version)
        return loaded

    async def load_approved(self) -> LoadReport:
        """Load every discovered plugin that the operator has approved.

        This is the step that makes an approval mean something. Discovery alone
        left the service in a state where a plugin was "enabled" on disk, reported
        as approved in the WebUI, and still not running — the operator had to
        re-click Load after every restart, and a headless deployment could never
        get a plugin running at all.

        The distinction from "auto-load everything you find" is the whole security
        argument, and it is worth stating precisely: this loads plugins whose
        selection came from a *durable operator decision*, not from the presence of
        a directory. A plugin dropped into ``data/plugins`` by an attacker has no
        approval record and is therefore still refused by :meth:`load`, exactly as
        before. What changed is only that a decision made once is not forgotten.

        Failures are collected, not raised: one broken plugin must not prevent the
        rest from starting, and the operator needs the list more than a traceback.
        """
        report = LoadReport()
        for manifest in self.discover().found:
            if not self.is_approved(manifest.name):
                continue
            if manifest.name in self._loaded:
                continue
            try:
                await self.load(manifest.name)
                report.loaded.append(manifest.name)
            except PluginLoadError as exc:
                report.failed.append((manifest.name, str(exc)))
                logger.error(
                    "approved plugin failed to load: %s -> %s", manifest.name, exc
                )
            except Exception as exc:  # pragma: no cover - defensive
                report.failed.append((manifest.name, type(exc).__name__))
                logger.exception("unexpected error loading plugin %s", manifest.name)
        return report

    async def _load_isolated(
        self,
        name: str,
        directory: Path,
        manifest: PluginManifest,
        context: PluginContext,
        integrity: str = "unknown",
    ) -> LoadedPlugin:
        """Load a plugin into its own process instead of this one.

        The command table still lives in the host (``context.commands``), because the
        host must resolve ``/name`` before it can know which plugin to talk to. What
        does *not* live here is the handler code: the worker registers the names it
        implements, the host records those names, and dispatch forwards the call.

        This split is deliberate. If the host let the worker define the command table
        outright, a worker could register ``/forget`` and shadow a core command. By
        keeping registration host-side and only *accepting* a list of names, the
        existing reserved-name and duplicate checks still apply unchanged.
        """
        from soapbot.plugins.supervisor import RestartingWorker, WorkerConfig

        config = WorkerConfig(
            plugin=name,
            plugin_dir=directory,
            attr=(manifest.entry.split(":", 1)[1] if ":" in manifest.entry else "Plugin"),
            timeout=self.worker_timeout,
            memory_bytes=self.worker_memory_bytes,
        )
        self.supervisor.register(config)
        # Every load is an explicit (re)load, which is the documented recovery action
        # for an open circuit ("reload it explicitly to retry"). Without this the
        # breaker could only be cleared by editing supervisor state in-process.
        self.supervisor.reset_circuit(name)

        # Install the router *before* the worker starts, so the first callback it
        # makes (setup() may recall memory) already has an authorization path. Doing
        # this after start() would produce a window where a request arrives with no
        # router and is refused — which is safe, but makes a legitimate plugin fail
        # mysteriously on first load.
        attach = getattr(self.manager_ref, "attach_surface_router", None)
        if attach is not None:
            # No raise on a missing key here: a plugin that never touches storage must
            # still load. The refusal belongs on the first write, where surfaces.py
            # reports it with a message the plugin author can act on.
            attach(
                name,
                guard=context._guard,
                ledger=self.session_ledger,
                storage=context.storage_if_available(),
            )

        # Wrap worker failures in the loader's own exception type. Callers (the API
        # layer, the CLI, existing tests) catch ``PluginLoadError`` and treat it as
        # "this plugin did not load"; leaking ``WorkerCrashedError`` would make every
        # one of them handle a second exception type that exists only because of an
        # implementation detail. The original type is preserved as the cause so the
        # distinction is still visible in the log.
        try:
            worker = await self.supervisor.start(name)
        except Exception as exc:
            # Surface the *plugin's own* exception type in the audit trail. The worker
            # deliberately reports types only (never messages — they are plugin-authored
            # and may carry credentials), so the parent re-embeds that type here. Losing
            # it would leave operators with "isolated start failed: WorkerCrashedError"
            # for every fault, which is unactionable: a syntax error and a deliberate
            # ``os._exit`` would look identical.
            reason = str(exc)
            inner = ""
            if "setup failed:" in reason:
                inner = reason.split("setup failed:", 1)[1].strip()
            detail = f"isolated start failed: {inner or type(exc).__name__}"
            # The child reports the exception *type* only; its stderr carries the
            # stack. The supervisor keeps the redacted tail of the last failed start
            # precisely so this row can say where — without it, "ValueError" names a
            # file nobody can find.
            tail = self.supervisor.last_crash_tail(name)
            if tail:
                detail += "; stderr: " + " | ".join(tail)
            elif not inner:
                # No tail and no child-reported setup error: the exception came from
                # the *host's own* start path, and its repr is host-authored text —
                # the type-only rule exists for plugin-authored strings, not for
                # ours. A bare "ValueError" with neither a tail nor a repr names a
                # defect nobody can reproduce.
                detail += f"; host error: {repr(exc)[:300]}"
            self.audit.record(
                kind="plugin",
                action="load",
                outcome="block",
                detail=detail,
                plugin=name,
            )
            # The registration above is otherwise permanent: a plugin whose start
            # failed kept its name in the supervisor's registry and its max_workers
            # slot, and it is not in ``_loaded`` so unload cannot free it.
            self.supervisor.unregister(name)
            raise PluginLoadError(
                f"plugin {name} failed to start: {inner or type(exc).__name__}"
            ) from exc

        # All forwarders below hold this proxy, not the concrete worker: a crash then
        # costs the call that observed it, and the next call runs on a fresh process
        # (audit S-PLUG-13). Holding the worker directly meant a dead pipe was used
        # until the bot restarted.
        forwarder = RestartingWorker(name, worker, self.supervisor)

        # S-PLUG-03: the ready frame is plugin-authored and unbounded. Without a cap a
        # single plugin can register tens of thousands of hooks — every inbound message
        # then walks them all with a 2 s budget each (the per-hook timeout bounds one
        # call, not the sum), which stalls the pipeline for every session. Same shape
        # for crons (scheduler tick) and tool metadata (model context). Caps are
        # per-plugin and generous: real plugins register a handful.
        for label, entries, cap in (
            ("commands", worker.commands, MAX_PLUGIN_COMMANDS),
            ("crons", worker.crons, MAX_PLUGIN_CRONS),
            ("hooks", worker.hooks, MAX_PLUGIN_HOOKS),
        ):
            if len(entries) > cap:
                await self.supervisor.stop(name)
                self.supervisor.unregister(name)
                self.audit.record(
                    kind="plugin",
                    action="load",
                    outcome="block",
                    detail=f"{label} exceed the per-plugin cap ({len(entries)} > {cap})",
                    plugin=name,
                )
                raise PluginLoadError(
                    f"plugin {name} declared {len(entries)} {label}; "
                    f"the per-plugin cap is {cap}"
                )

        for entry in worker.commands:
            # Registered through the same paths as an in-process plugin, so the
            # reserved-name guard still fires (``validate_command_name``).
            spec = worker.api.get(entry) or {}
            is_tool = str(spec.get("kind") or "") == "tool"
            try:
                if is_tool:
                    context.register_proxied_tool(
                        entry, worker=forwarder, plugin=name, spec=spec
                    )
                else:
                    context.register_proxied_command(
                        entry, worker=forwarder, plugin=name, spec=spec
                    )
            except Exception as exc:
                await self.supervisor.stop(name)
                # A failed load never enters _loaded, so unload() cannot clean up its
                # capacity booking. Release it here too.
                self.supervisor.unregister(name)
                self.audit.record(
                    kind="plugin",
                    action="load",
                    outcome="block",
                    detail=f"{'tool' if is_tool else 'command'} registration failed: "
                    f"{type(exc).__name__}",
                    plugin=name,
                )
                raise PluginLoadError(
                    f"plugin {name} declared an unusable "
                    f"{'tool' if is_tool else 'command'} name: {exc}"
                ) from exc

        for entry in worker.crons:
            # Isolated plugins register crons in their ready frame; the host owns
            # the scheduler and re-validates the expression (croniter) exactly like
            # the in-process ctx.cron does. An invalid expression fails the load —
            # parity with the in-process path, where ctx.cron raises during setup.
            # The tick handler calls back into the worker through the same invoke
            # pipe commands use, so the callback surfaces keep their capability
            # checks; the anonymous caller binds no session, matching _run_job.
            expr = str(entry.get("expr") or "")
            job_name = str(entry.get("name") or "")
            handler = str(entry.get("handler") or "")
            try:
                from croniter import croniter

                if not expr or not croniter.is_valid(expr):
                    raise ValueError(f"invalid cron expression {expr!r}")
                # ``is_valid`` only checks syntax: "0 0 30 2 *" passes it and
                # ``get_next`` raises. Compute one occurrence now so the load fails
                # here instead of the job becoming a permanent tick-time error.
                croniter(expr).get_next()
                if not handler:
                    raise ValueError("cron entry without a handler name")
            except (ValueError, ImportError) as exc:
                await self.supervisor.stop(name)
                self.supervisor.unregister(name)
                self.audit.record(
                    kind="plugin",
                    action="load",
                    outcome="block",
                    detail=f"cron registration failed: {type(exc).__name__}",
                    plugin=name,
                )
                raise PluginLoadError(
                    f"plugin {name} declared an unusable cron entry: {exc}"
                ) from exc
            async def _cron_tick(caller, *, _worker=forwarder, _handler=handler):
                return await _worker.invoke(_handler, caller=caller)

            _cron_tick.__name__ = job_name or f"{name}_cron"
            context._cron_jobs.append(
                {
                    "expr": expr,
                    "handler": _cron_tick,
                    "name": job_name or f"{name}_cron",
                    "plugin": name,
                }
            )

        for entry in worker.hooks:
            # Isolated message hooks follow the same shape as cron: the host-side
            # context gets an invoke-wrapping hook, so PluginMessageHookStage fires
            # it exactly like an in-process hook — with the caller bound and the
            # MESSAGE capability checked here (fail closed: a plugin that did not
            # declare `message` gets no hook, matching ctx.on_message's own guard).
            hook_name = str(entry.get("name") or "")
            if not hook_name:
                continue
            declared = {c.value for c in manifest.capabilities}
            if "message" not in declared:
                self.audit.record(
                    kind="plugin",
                    action="load",
                    outcome="block",
                    detail=f"message hook registered without the message capability: "
                    f"{hook_name}",
                    plugin=name,
                )
                continue
            async def _message_hook(caller, text, *, _worker=forwarder, _hook=hook_name):
                # The dispatch stage fires hooks as ``hook(caller, text)`` — the same
                # contract in-process plugins see. The wrapper used to read
                # ``ctx_event.extras`` from the *caller* argument, which crashed every
                # isolated hook with TypeError on every message (caught and warned, so
                # the bug was invisible beyond log lines).
                return await _worker.invoke(
                    _hook, caller=caller,
                    args=[{"text": str(text), "session_key": getattr(caller, "session_key", "")}],
                )

            _message_hook.__name__ = hook_name
            context._message_hooks.append(_message_hook)

        loaded = LoadedPlugin(
            manifest=manifest,
            path=directory,
            instance=None,
            context=context,
            module_names=[],
            worker=worker,
            integrity=integrity,
        )
        self._loaded[name] = loaded
        self.audit.record(
            kind="plugin",
            action="load",
            outcome="allow",
            detail=f"v{manifest.version} trust={manifest.trust} isolated=true "
            f"caps={sorted(c.value for c in manifest.capabilities)}",
            plugin=name,
        )
        logger.info(
            "plugin loaded name=%s version=%s isolated=true", name, manifest.version
        )
        return loaded

    def _import_plugin(self, manifest: PluginManifest, directory: Path) -> list[str]:
        """Import the plugin package under a fixed namespace.

        The package is registered under ``soapbot_plugins.<name>`` with its
        ``__path__`` pointing at the plugin directory. This means:

        * two plugins may both ship ``main.py`` without colliding,
        * a plugin named ``json`` cannot shadow the stdlib,
        * unloading removes only ``soapbot_plugins.<name>*`` entries.
        """
        # The namespace root is synthesised, not imported: it deliberately has no
        # filesystem presence, so ``soapbot_plugins`` can never be shadowed by a
        # directory that happens to be on sys.path.
        import types

        namespace_pkg = sys.modules.get(PLUGIN_NAMESPACE)
        if namespace_pkg is None:
            namespace_pkg = types.ModuleType(PLUGIN_NAMESPACE)
            namespace_pkg.__path__ = []  # type: ignore[attr-defined]
            namespace_pkg.__package__ = PLUGIN_NAMESPACE
            sys.modules[PLUGIN_NAMESPACE] = namespace_pkg

        pkg_name = f"{PLUGIN_NAMESPACE}.{manifest.name}"
        if pkg_name in sys.modules:
            self._purge_modules([pkg_name])

        package = types.ModuleType(pkg_name)
        package.__path__ = [str(directory)]  # type: ignore[attr-defined]
        package.__package__ = pkg_name
        sys.modules[pkg_name] = package
        setattr(namespace_pkg, manifest.name, package)

        created = [pkg_name]
        try:
            # Import the entry module explicitly so syntax errors and missing
            # imports surface here, with a clear message, rather than later inside
            # a handler.
            module_name = manifest.entry.split(":", 1)[0]
            full = f"{pkg_name}.{module_name}"
            importlib.import_module(full)
            created.extend(
                n for n in sys.modules if n == full or n.startswith(full + ".")
            )
        except Exception:
            self._purge_modules(created)
            raise
        return sorted(set(created))

    def _purge_modules(self, module_names: list[str]) -> None:
        """Remove the named modules plus any submodules of them.

        Correctness matters more than tidiness here: an over-eager purge would
        yank another *loaded* plugin's modules out of ``sys.modules`` while its
        handlers are still registered, producing an ``ImportError`` mid-conversation.
        So the sweep is restricted to roots that are not owned by any plugin still
        in ``self._loaded``.
        """
        prefixes = tuple(module_names)
        for name in sorted(module_names, key=len, reverse=True):
            sys.modules.pop(name, None)

        live_roots = {f"{PLUGIN_NAMESPACE}.{name}" for name in self._loaded}
        for name in [
            n
            for n in list(sys.modules)
            if n.startswith(f"{PLUGIN_NAMESPACE}.")
            and (n in prefixes or n.startswith(prefixes))
            and not any(n == r or n.startswith(r + ".") for r in live_roots)
        ]:
            sys.modules.pop(name, None)

    # ------------------------------------------------------------- unloading
    async def unload(self, name: str) -> None:
        """Unload one plugin; serialised per plugin with load/reload."""
        async with self._lifecycle_lock_for(name):
            await self._unload(name)

    async def _unload(self, name: str) -> None:
        """Tear a plugin down and remove every trace of it."""
        loaded = self._loaded.pop(name, None)
        if loaded is None:
            return

        # Session grants die with the plugin. A reload must start with an empty
        # allow-list: otherwise a plugin could earn a grant to a sensitive group,
        # be reloaded with different (possibly malicious) code, and keep the right
        # to send there. Revoking on unload makes the grant follow the code that
        # earned it rather than the name that happened to reuse it.
        from soapbot.plugins.isolation import HOST_AUTHORITY

        try:
            self.session_ledger.forget_plugin(name, authority=HOST_AUTHORITY)
        except PermissionError:  # pragma: no cover - ledger is host-owned
            logger.warning("could not revoke session grants for plugin=%s", name)

        # Isolated plugin: stop the worker process before anything else, so a
        # half-shut-down plugin cannot keep serving calls with a revoked ledger.
        if loaded.isolated and self.supervisor is not None:
            try:
                await self.supervisor.stop(name)
                # Release the process-capacity booking. stop() keeps the config so a
                # restart can reuse it; a real unload must drop it or load/unload
                # cycles would eventually exhaust the worker cap with no workers alive.
                self.supervisor.unregister(name)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("plugin %s worker stop failed: %s", name, exc)

        teardown = getattr(loaded.instance, "teardown", None)
        if teardown is not None:
            try:
                result = teardown()
                if asyncio.iscoroutine(result):
                    await result
            except Exception as exc:
                # Teardown failure must not prevent removal: leaving the plugin
                # registered would be worse than a leaked resource.
                logger.warning("plugin %s teardown failed: %s", name, exc)
                self.audit.record(
                    kind="plugin",
                    action="teardown",
                    outcome="block",
                    detail=type(exc).__name__,
                    plugin=name,
                )

        self._purge_modules(loaded.module_names)
        namespace_pkg = sys.modules.get(PLUGIN_NAMESPACE)
        if namespace_pkg is not None and hasattr(namespace_pkg, name):
            delattr(namespace_pkg, name)

        self.audit.record(
            kind="plugin", action="unload", outcome="allow", detail="", plugin=name
        )
        logger.info("plugin unloaded name=%s", name)

    # ---------------------------------------------------------------- reload
    async def reload(self, name: str) -> LoadedPlugin:
        """Hot reload; serialised per plugin with load/unload."""
        async with self._lifecycle_lock_for(name):
            return await self._reload(name)

    async def _reload(self, name: str) -> LoadedPlugin:
        """Hot reload: tear down the old instance, then load the new code.

        Order is deliberate. Loading first would leave two instances registering
        the same commands and both cron jobs firing until the old one was removed —
        visible as duplicated replies, and potentially as duplicated side effects
        (a plugin that posts to an external service would post twice).

        On failure the plugin stays *unloaded* rather than silently reverting to
        the previous code: a failed update is a state the operator must see, and
        silently running stale code hides that the update did not apply.
        """
        previous_manifest = None
        if name in self._loaded:
            previous_manifest = self._loaded[name].manifest
            await self._unload(name)

        try:
            loaded = await self._load(name, force=True)
        except PluginLoadError as exc:
            self.audit.record(
                kind="plugin",
                action="reload",
                outcome="block",
                detail=f"{type(exc).__name__}: {exc}"[:300],
                plugin=name,
            )
            logger.error("plugin reload failed name=%s err=%s", name, exc)
            raise

        if previous_manifest and previous_manifest.version != loaded.manifest.version:
            self.audit.record(
                kind="plugin",
                action="reload",
                outcome="allow",
                detail=f"{previous_manifest.version} -> {loaded.manifest.version}",
                plugin=name,
            )
        return loaded

    # ----------------------------------------------------------- introspection
    @property
    def loaded(self) -> dict[str, LoadedPlugin]:
        return dict(self._loaded)

    def get(self, name: str) -> LoadedPlugin | None:
        return self._loaded.get(name)

    def all_commands(self) -> dict[str, dict[str, Any]]:
        """Merged command table. First registration wins; conflicts are refused at
        registration time, so a collision here means a plugin bypassed ``ctx``."""
        table: dict[str, dict[str, Any]] = {}
        for loaded in self._loaded.values():
            for cmd, meta in loaded.context.commands.items():
                if cmd in table:
                    logger.error(
                        "duplicate command %s from plugin %s (already owned by %s)",
                        cmd,
                        loaded.name,
                        table[cmd]["plugin"],
                    )
                    continue
                table[cmd] = meta
        return table

    def all_tools(self) -> dict[str, dict[str, Any]]:
        table: dict[str, dict[str, Any]] = {}
        for loaded in self._loaded.values():
            for tool, meta in loaded.context.tools.items():
                if tool in table:
                    continue
                table[tool] = meta
        return table

    async def unload_all(self) -> None:
        for name in list(self._loaded):
            await self.unload(name)
        # Uniform reap: a worker can be registered without a corresponding loaded
        # plugin (registration happens before a load can fail), and an unload can
        # raise midway. stop_all() is idempotent, so this is the one place that
        # guarantees no resident child survives shutdown.
        if self.supervisor is not None:
            try:
                await self.supervisor.stop_all()
            except Exception as exc:  # pragma: no cover - shutdown must not raise
                logger.warning("plugin worker shutdown failed: %s", exc)

    def snapshot(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in self._loaded.values()]

    @staticmethod
    def remove_from_disk(plugins_dir: Path, name: str) -> None:
        """Delete a plugin directory, refusing to escape the plugins root.

        ``name`` is attacker-influenced in the sense that it arrives from an HTTP
        path parameter. Without the containment check, ``name="../.."`` plus
        ``rmtree`` is an arbitrary directory deletion primitive.
        """
        root = Path(plugins_dir).resolve()
        target = (root / name).resolve()
        if root not in target.parents and target != root:
            raise ValueError(f"refusing to delete outside plugins dir: {target}")
        if not target.exists():
            return
        if target == root:
            raise ValueError("refusing to delete the plugins root")
        shutil.rmtree(target)


def record_invocation(
    audit: AuditLog, loaded: LoadedPlugin, invocation: PluginInvocation
) -> None:
    """Audit one plugin call. Errors are recorded without their message body.

    An exception message from a plugin can contain anything the plugin chose —
    including a credential or a fragment of another user's data. Only the type is
    recorded, so the audit trail itself cannot become a leak channel.
    """
    audit.record(
        kind="plugin",
        action=f"invoke:{invocation.entry}",
        outcome="allow" if invocation.ok else "block",
        detail=f"plugin={loaded.name} {invocation.duration_ms:.0f}ms "
        f"{invocation.error}".strip()[:300],
        plugin=loaded.name,
    )
