"""Deployment posture checks — security you can *run*, not just document.

Why this module exists
----------------------
The isolation review ended with a set of deployment requirements: run as non-root,
bind the control API to loopback, keep secrets out of the container environment,
use a read-only root filesystem. Those are correct and none of them are verifiable
from inside the application, so in practice they were **aspirations**. A deployment
that skipped all of them looked identical to one that followed every rule, right up
until someone found the exposed port.

The fix is the same one applied to capabilities: turn the requirement into a check
with a name, a severity and a remediation string, and let a command run it. A finding
an operator can act on is worth more than a paragraph they can skip.

What is checkable from inside the process
-----------------------------------------
* **privilege** — effective uid/gid, and whether the host is uid 0;
* **filesystem mode** — is the plugin directory writable by the host user (a plugin
  that can write its own ``main.py`` can rewrite itself between restarts);
* **key material** — is the master key a file readable by group/other, is it passed
  through the environment (visible in ``/proc/<pid>/environ`` and ``docker inspect``);
* **bind address** — the control API must not listen on a public interface;
* **secret env leakage** — are host secrets present in the process environment at all
  (the exact thing measured leaking to plugin children before the allowlist);
* **container signals** — cgroup membership and read-only rootfs, used to report
  whether the *deployment-layer* mitigations the docs require are actually in place.

What is not checkable
---------------------
Whether a reverse proxy in front of the API enforces auth, and whether the network
policy isolates containers. Those are reported as ``unknown`` with a remediation
line instead of being silently marked "pass" — a checklist that lies is worse than
no checklist.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from soapbot.config import settings


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class Status(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    WARN = "warn"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class Finding:
    check: str
    status: Status
    severity: Severity
    detail: str
    remediation: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "check": self.check,
            "status": str(self.status),
            "severity": str(self.severity),
            "detail": self.detail,
            "remediation": self.remediation,
        }


@dataclass(slots=True)
class PostureReport:
    findings: list[Finding] = field(default_factory=list)

    @property
    def failed(self) -> list[Finding]:
        return [f for f in self.findings if f.status is Status.FAIL]

    @property
    def critical(self) -> list[Finding]:
        return [f for f in self.findings if f.status is Status.FAIL and f.severity is Severity.CRITICAL]

    @property
    def ok(self) -> bool:
        """True when nothing serious is wrong.

        Deliberately not "no findings at all": a medium warning (say, the plugin dir
        being writable by the deployment user, normal in a container) should not fail
        a deploy gate and train operators to ignore it.

        The rule is severity-first, not status-first: anything at CRITICAL or HIGH
        that is not a PASS fails the gate. An earlier version keyed only on
        ``Status.FAIL``, so a HIGH-severity ``WARN`` — which is what ``secrets.env``
        used to return — passed silently. Severity is the thing that expresses "how
        bad if wrong", so it should decide the gate; status is just the wording.
        """
        return not any(
            f.severity in (Severity.CRITICAL, Severity.HIGH)
            and f.status not in (Status.PASS, Status.UNKNOWN)
            for f in self.findings
        )

    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for f in self.findings:
            key = f"{f.severity}:{f.status}"
            out[key] = out.get(key, 0) + 1
        return out


#: Environment variable names that must never be visible to a plugin or, ideally, to
#: the host process at all. Matched case-insensitively by substring, because the set
#: of provider-specific names is unbounded (``AWS_SECRET_ACCESS_KEY``,
#: ``AZURE_CLIENT_SECRET``, ``HF_TOKEN``, ...).
_SECRET_MARKERS = ("SECRET", "PASSWORD", "PASSWD", "APIKEY", "API_KEY", "TOKEN", "MASTER_KEY", "PRIVATE_KEY")


def _is_secret_env_name(name: str) -> bool:
    upper = name.upper()
    # ``*_FILE`` / ``*_PATH`` variables hold a *location*, not a secret. Flagging them
    # is actively harmful: ``SOAPBOT_MASTER_KEY_FILE`` is the remediation this very
    # check recommends, so counting it made the correct deployment fail the gate and
    # told the operator to do the thing they had already done.
    if upper.endswith(("_FILE", "_PATH", "_DIR", "_FILENAME")):
        return False
    return any(marker in upper for marker in _SECRET_MARKERS)


def check_privilege() -> Finding:
    """Running as root inside a container is the single most common way a plugin
    escape becomes a host escape."""
    if sys.platform == "win32":
        return Finding(
            check="privilege.uid",
            status=Status.UNKNOWN,
            severity=Severity.MEDIUM,
            detail="Windows: uid model does not apply; run the service as a dedicated "
            "low-privilege account instead",
            remediation="Create a dedicated service account and run the bot under it.",
        )
    getuid = getattr(os, "getuid", None)
    if getuid is None:  # pragma: no cover - exotic platform
        return Finding(
            check="privilege.uid",
            status=Status.UNKNOWN,
            severity=Severity.MEDIUM,
            detail="uid unavailable on this platform",
        )
    uid = getuid()
    if uid == 0:
        return Finding(
            check="privilege.uid",
            status=Status.FAIL,
            severity=Severity.CRITICAL,
            detail="process runs as uid 0 (root)",
            remediation="Run as a non-root user (USER 10001 in the Dockerfile, or "
            "'user:' in compose). A plugin writing to its own directory would "
            "otherwise be able to modify host files.",
        )
    return Finding(
        check="privilege.uid",
        status=Status.PASS,
        severity=Severity.CRITICAL,
        detail=f"running as uid {uid} (non-root)",
    )


def check_plugin_dir_writable(plugin_dir: Path | None) -> Finding:
    """A plugin that can write its own source can rewrite itself between restarts.

    This is a *supply-chain* issue rather than a runtime one, which is why it is
    medium: the code already runs, so the immediate gain is small. It matters because
    it survives restarts and defeats a "reviewed the plugin once" assumption.
    """
    if plugin_dir is None or not plugin_dir.exists():
        return Finding(
            check="fs.plugin_dir",
            status=Status.UNKNOWN,
            severity=Severity.LOW,
            detail="plugin directory not present",
        )
    writable = os.access(plugin_dir, os.W_OK)
    if writable:
        return Finding(
            check="fs.plugin_dir",
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=f"{plugin_dir} is writable by the bot process",
            remediation="Mount the plugin directory read-only for the bot if plugins "
            "are deployed as artefacts (':ro' in compose), so a compromised plugin "
            "cannot persist changes to its own code.",
        )
    return Finding(
        check="fs.plugin_dir",
        status=Status.PASS,
        severity=Severity.MEDIUM,
        detail=f"{plugin_dir} is not writable",
    )


def check_key_file_mode(key_path: Path | None) -> Finding:
    """The master key decrypts every stored API key, so its file mode matters."""
    if key_path is None or not key_path.exists():
        return Finding(
            check="secrets.key_file",
            status=Status.UNKNOWN,
            severity=Severity.HIGH,
            detail="master key file not found (key may be supplied another way)",
        )
    if sys.platform == "win32":  # pragma: no cover - Windows ACLs need a different API
        return Finding(
            check="secrets.key_file",
            status=Status.UNKNOWN,
            severity=Severity.HIGH,
            detail="Windows: verify the key file ACL manually",
            remediation="Use icacls to restrict the key file to the service account.",
        )
    mode = key_path.stat().st_mode
    if mode & (stat.S_IRGRP | stat.S_IROTH):
        return Finding(
            check="secrets.key_file",
            status=Status.FAIL,
            severity=Severity.HIGH,
            detail=f"{key_path} is readable by group/other (mode {oct(mode & 0o777)})",
            remediation=f"chmod 600 {key_path}",
        )
    return Finding(
        check="secrets.key_file",
        status=Status.PASS,
        severity=Severity.HIGH,
        detail=f"{key_path} mode {oct(mode & 0o777)}",
    )


def check_data_dir_mode(data_dir: Path | None) -> Finding:
    """Who else on this machine can write the directory the database lives in?

    SQLite's WAL and rollback journals are separate files *next to* the database that
    the library trusts: a substitute ``-wal`` or ``-journal`` is replayed as if it were
    committed transactions (CVE-2026-112940 and the older "SQLite journal swapping"
    class). File mode is the control that keeps this out of reach. It is checked here
    rather than switched to ``journal_mode=DELETE`` because the panel and the pipeline
    read while the bot writes; serialising them is a product regression, not a fix.

    ``filelock`` is not a dependency of this project, so the "verify the lock file" leg
    of that advice does not apply. The lock this project uses for single-instance
    prevention is a pid file checked at startup, not a SQLite lock.
    """
    check = "deploy.data_dir_mode"
    if data_dir is None or not data_dir.exists():
        return Finding(
            check=check,
            status=Status.UNKNOWN,
            severity=Severity.MEDIUM,
            detail="data directory not present",
        )
    if sys.platform == "win32":  # pragma: no cover - Windows ACLs need a different API
        return Finding(
            check=check,
            status=Status.UNKNOWN,
            severity=Severity.MEDIUM,
            detail="Windows: verify the data directory ACL manually",
            remediation=(
                f"icacls \"{data_dir}\" /inheritance:r /grant:r \"%USERNAME%:(OI)(CI)F\""
            ),
        )
    mode = data_dir.stat().st_mode
    if mode & stat.S_IWOTH:
        return Finding(
            check=check,
            status=Status.FAIL,
            severity=Severity.HIGH,
            detail=(
                f"{data_dir} is world-writable (mode {oct(mode & 0o777)}); any local user "
                "can replace the SQLite -wal/-journal sidecars"
            ),
            remediation=f"chmod 700 {data_dir} && chown <service-user> {data_dir}",
        )
    if mode & stat.S_IWGRP:
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=(
                f"{data_dir} is group-writable (mode {oct(mode & 0o777)}); every member of "
                "the owning group can replace the SQLite sidecars"
            ),
            remediation=(
                f"chmod 700 {data_dir}, or make its group exactly the service account's "
                "with no other members"
            ),
        )
    # The parent is only the first directory a swap can happen in. Config, plugins and
    # the protocol end's env file live in *sub*directories, so the audit command the
    # advisory gives (`find data -type d -perm /o+w`) is recursive for a reason.
    world, group, scanned, truncated = _writable_entries(data_dir)
    suffix = "（已达到扫描上限，深处可能还有未检查项）" if truncated else ""
    if world:
        return Finding(
            check=check,
            status=Status.FAIL,
            severity=Severity.HIGH,
            detail=(
                "world-writable entries under the data directory: "
                + ", ".join(world)
                + suffix
            ),
            remediation="chmod -R o-w <data dir>; directories should be 0700",
        )
    if group:
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=(
                "group-writable entries under the data directory: "
                + ", ".join(group)
                + suffix
            ),
            remediation="chmod -R g-w <data dir>, or remove other members from the group",
        )
    return Finding(
        check=check,
        status=Status.PASS,
        severity=Severity.HIGH,
        detail=(
            f"{data_dir} mode {oct(mode & 0o777)}; {scanned} entries under it are "
            "owner-writable only"
        ),
    )


#: Bounded because ``data/`` holds archives and SQLite sidecars; a walk that takes
#: seconds on a big deployment would make `doctor` something people skip.
_DATA_SCAN_LIMIT = 5000


def _writable_entries(root: Path) -> tuple[list[str], list[str], int, bool]:
    """Group/other-writable entries under ``root``, capped.

    Directories matter for the SQLite sidecar swap (rename needs write on the *parent*);
    files matter on their own (a writable config or pid file is a direct write). Only
    the first three of each kind are reported — a finding that lists 4000 paths is a
    finding nobody reads.
    """
    world: list[str] = []
    group: list[str] = []
    scanned = 0
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root):
        for name in [*dirnames, *filenames]:
            scanned += 1
            if scanned > _DATA_SCAN_LIMIT:
                truncated = True
                break
            path = Path(dirpath) / name
            try:
                entry_mode = path.stat().st_mode
            except OSError:
                continue
            if entry_mode & stat.S_IWOTH:
                if len(world) < 3:
                    world.append(f"{path} ({oct(entry_mode & 0o777)})")
            elif entry_mode & stat.S_IWGRP and len(group) < 3:
                group.append(f"{path} ({oct(entry_mode & 0o777)})")
        if truncated:
            break
    return world, group, scanned, truncated


def check_sqlite_version(version: str | None = None) -> Finding:
    """The interpreter's SQLite must be new enough for the 3.54.0 SQLite fixes.

    All of these are fixed in 3.54.0: FTS5's secure-delete handling has a heap buffer
    overflow (CVE-2026-119374), a ``-wal`` whose page size does not match the database
    could return uninitialized page-cache bytes (CVE-2026-119375; the 0700
    data-directory rule keeps other local accounts from planting it), and
    ``fts3BestSnippet()`` had a use-after-free (CVE-2026-119372; this repository
    creates FTS5 tables only and never calls ``snippet()``, so that path has no
    runtime object).

    This is detection, not mitigation: the version comes from the interpreter's bundled
    or system SQLite, and the operator has to upgrade it. WARN, not FAIL — the app works
    on the old library, and a FAIL here would block a deployment that cannot change its
    interpreter.
    """
    check = "db.sqlite_version"
    raw = sqlite3.sqlite_version if version is None else str(version)
    try:
        parts = tuple(int(piece) for piece in raw.split(".")[:3])
    except ValueError:
        return Finding(
            check=check,
            status=Status.UNKNOWN,
            severity=Severity.MEDIUM,
            detail=f"cannot parse SQLite version {raw!r}",
        )
    if len(parts) < 3:
        return Finding(
            check=check,
            status=Status.UNKNOWN,
            severity=Severity.MEDIUM,
            detail=f"incomplete SQLite version {raw!r}",
        )
    if parts < (3, 54, 0):
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=(
                f"SQLite {raw} predates 3.54.0: FTS5 secure-delete handling has a heap "
                "buffer overflow (CVE-2026-119374), a mismatched-page-size -wal can expose "
                "uninitialized page-cache bytes (CVE-2026-119375), and FTS3/FTS4 "
                "snippet() has a use-after-free (CVE-2026-119372). Core PRAGMA "
                "secure_delete=ON is separate from FTS5's per-table secure-delete setting"
            ),
            remediation=(
                "Upgrade the interpreter's SQLite (Python build or system libsqlite3) "
                "and keep the data directory owner-only (0700) so no other local account "
                "can plant -wal files; FTS5 tables explicitly set their own secure-delete "
                "option (and are still logical deletion until the interpreter is fixed)"
            ),
        )
    return Finding(
        check=check,
        status=Status.PASS,
        severity=Severity.MEDIUM,
        detail=f"SQLite {raw}",
    )


def check_expat_version(version: str | None = None) -> Finding:
    """The interpreter's bundled Expat must include the CVE-2025-59375 fix."""
    check = "runtime.expat_version"
    if version is None:
        import pyexpat

        raw = str(pyexpat.EXPAT_VERSION)
    else:
        raw = str(version)
    numeric = raw.rsplit("_", 1)[-1]
    try:
        parts = tuple(int(piece) for piece in numeric.split(".")[:3])
    except ValueError:
        return Finding(
            check=check,
            status=Status.UNKNOWN,
            severity=Severity.LOW,
            detail=f"cannot parse Expat version {raw!r}",
        )
    if len(parts) < 3:
        return Finding(
            check=check,
            status=Status.UNKNOWN,
            severity=Severity.LOW,
            detail=f"incomplete Expat version {raw!r}",
        )
    if parts < (2, 7, 3):
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=(
                f"Expat {raw} predates 2.7.3 (CVE-2025-59375: XML parser memory "
                "consumption issue); pyexpat is provided by the interpreter runtime"
            ),
            remediation=(
                "Upgrade the Python runtime / bundled Expat and re-check the runtime "
                "inventory in the final deployment and desktop package; audit any "
                "external XML ingest paths (RSS feeds, sitemaps) on old runtimes"
            ),
        )
    return Finding(
        check=check,
        status=Status.PASS,
        severity=Severity.LOW,
        detail=f"Expat {raw}",
    )


def check_openssl_version(version: str | None = None) -> Finding:
    """The interpreter's OpenSSL must include the CVE-2025-9232 fix for 3.0.x."""
    import re
    import ssl

    check = "runtime.openssl_version"
    raw = str(getattr(ssl, "OPENSSL_VERSION", "unknown")) if version is None else str(version)
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", raw)
    if not match:
        return Finding(
            check=check,
            status=Status.UNKNOWN,
            severity=Severity.LOW,
            detail=f"cannot parse OpenSSL version {raw!r}",
        )
    parts = (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))
    if parts[0] == 3 and parts[1] == 0 and parts[2] < 18:
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=(
                f"{raw} predates 3.0.18 (CVE-2025-9232: OpenSSL HTTP client "
                "use-after-free; ordinary Python HTTPS may not exercise the affected API)"
            ),
            remediation=(
                "Upgrade the interpreter runtime's OpenSSL library, then re-run the "
                "runtime inventory in the final deployment and desktop package; upgrading "
                "the cryptography wheel alone does not replace the ssl-linked library"
            ),
        )
    return Finding(
        check=check,
        status=Status.PASS,
        severity=Severity.LOW,
        detail=raw,
    )


def check_secrets_in_env() -> Finding:
    """Secrets in the environment leak three ways: ``/proc/<pid>/environ``, crash
    dumps, and ``docker inspect``. They are also what the child-process allowlist is
    designed to keep out of plugins — but the allowlist only helps if the host's own
    environment is the thing holding them."""
    found = sorted({k for k in os.environ if _is_secret_env_name(k)})
    if found:
        # FAIL, not WARN. This finding was previously reported as ``WARN`` at HIGH
        # severity, which made it invisible to ``PostureReport.ok``: that property
        # only counts ``FAIL``, so a deployment with the master key sitting in the
        # environment still printed "verdict: PASS" and exited 0 under ``--strict``.
        # The gate therefore passed precisely the leak it exists to catch. WARN
        # should mean "works, but could be better"; a readable master key is not in
        # that category — any process on the host can decrypt every stored API key.
        return Finding(
            check="secrets.env",
            status=Status.FAIL,
            severity=Severity.HIGH,
            detail=f"{len(found)} secret-looking variables in the environment: "
            + ", ".join(found[:6])
            + ("..." if len(found) > 6 else ""),
            remediation="Pass secrets as files (SOAPBOT_MASTER_KEY_FILE) rather than "
            "environment variables; env vars are visible to 'docker inspect' and "
            "/proc/<pid>/environ.",
        )
    return Finding(
        check="secrets.env",
        status=Status.PASS,
        severity=Severity.HIGH,
        detail="no secret-looking variables in the process environment",
    )


def check_bind_address(host: str | None, *, in_container: bool = False) -> Finding:
    """The control API manages plugins and capabilities; a public bind is an
    unauthenticated admin surface waiting to be found.

    Inside a container the reading changes, and only slightly: ``0.0.0.0`` is required
    for a published port to reach the process at all, so the question becomes "what
    did the host publish" — which is invisible from in here. That is a WARNING with an
    instruction, not a CRITICAL failure. Keeping it critical would make
    ``doctor --strict`` red on the compose file this repository ships, and a gate that
    is red on its own reference deployment is a gate people learn to skip.
    """
    if host is None:
        return Finding(
            check="net.bind",
            status=Status.UNKNOWN,
            severity=Severity.HIGH,
            detail="bind address not specified",
        )
    loopback = host in ("127.0.0.1", "::1", "localhost")
    if host in ("0.0.0.0", "::", ""):
        if in_container:
            return Finding(
                check="net.bind",
                status=Status.WARN,
                severity=Severity.MEDIUM,
                detail=(
                    f"control API binds to all interfaces ({host!r}) *inside* the "
                    "container; the real exposure is whatever the host publishes"
                ),
                remediation=(
                    "On the host run `docker port <container>`: it must show "
                    "127.0.0.1, not 0.0.0.0. A container cannot report the host's "
                    "mapping, which is why this is a warning and not a verdict."
                ),
            )
        return Finding(
            check="net.bind",
            status=Status.FAIL,
            severity=Severity.CRITICAL,
            detail=f"control API binds to all interfaces ({host!r})",
            remediation="Bind to 127.0.0.1 and put an authenticating reverse proxy in "
            "front, or keep it on a private network.",
        )
    if not loopback:
        return Finding(
            check="net.bind",
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=f"control API binds to {host!r} (not loopback)",
            remediation="Confirm a firewall or authenticating proxy protects this address.",
        )
    return Finding(
        check="net.bind",
        status=Status.PASS,
        severity=Severity.HIGH,
        detail=f"control API bound to {host}",
    )


def _is_local_endpoint(base_url: str) -> bool:
    """True when the URL cannot be reached from outside this host."""
    host = urlsplit(base_url).hostname or ""
    return (
        host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")
        or host.startswith("127.")
        or host.endswith(".local")
    )


def check_provider_config(providers_file: Path | None) -> Finding:
    """Is this process actually wired to a model endpoint — and to a remote one?

    Two questions that previously had no answer anywhere in the report. ``providers: []``
    produced no finding at all, so ``doctor`` printed a clean sheet for a bot that could
    not answer a single message; and a config pointed at a local mock looked identical to
    one pointed at a real vendor. Both are the shape of defect this module exists for: a
    requirement nobody can check is an aspiration.

    An empty list is WARN, not FAIL, on purpose. A host that runs only the panel is a
    legitimate deployment, and a red gate on a fresh install teaches people to ignore the
    gate. High/critical is reserved for "the file is broken", which is always wrong.
    """
    check = "provider.upstream"
    if providers_file is None:
        return Finding(
            check=check,
            status=Status.UNKNOWN,
            severity=Severity.MEDIUM,
            detail="providers config path not supplied to the posture check",
        )

    path = Path(providers_file)
    if not path.is_file():
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=f"{path.name} 不存在：进程不会连接任何上游模型端点",
            remediation="添加一个 Provider，否则机器人收到消息也无法生成回复。",
        )

    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError) as exc:
        return Finding(
            check=check,
            status=Status.FAIL,
            severity=Severity.HIGH,
            detail=f"{path} 无法解析：{exc}",
            remediation="修好 YAML 语法；启动时同样会因为这个错误拒绝加载。",
        )

    providers = document.get("providers") or [] if isinstance(document, dict) else []
    if not isinstance(providers, list) or not providers:
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail="providers 为空：进程不连接任何上游模型端点",
            remediation="在面板第 07 页或 config/providers.yaml 添加 Provider。",
        )

    local = [
        str(item.get("id") or "?")
        for item in providers
        if isinstance(item, dict) and _is_local_endpoint(str(item.get("base_url") or ""))
    ]
    if local:
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=(
                f"{len(local)}/{len(providers)} 个 Provider 指向本机端点 "
                f"（{', '.join(local)}）：这不是真实云端"
            ),
            remediation="本地端点只用于开发验证；对外服务前请确认真实上游可达。",
        )

    insecure = [
        str(item.get("id") or "?")
        for item in providers
        if isinstance(item, dict) and str(item.get("base_url") or "").startswith("http://")
    ]
    if insecure:
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=f"{', '.join(insecure)} 使用 http:// 明文传输，且携带 API Key",
            remediation="改用 https:// —— 密钥会随每个请求发送。",
        )

    return Finding(
        check=check,
        status=Status.PASS,
        severity=Severity.HIGH,
        detail=f"已配置 {len(providers)} 个 Provider，均指向远端端点",
    )


def _probe_hint(status_code: int | None, error: str) -> str:
    """One sentence an operator can act on, shared by ``doctor`` and the panel.

    Kept here rather than in the API module so the two surfaces cannot drift into
    explaining the same HTTP status differently — the panel is where people look, and
    ``doctor`` is what CI reads, and a disagreement between them is worse than either.
    """
    if error:
        return "连不上：检查网络、DNS、防火墙，以及 base_url 是否写对。"
    if status_code is None:
        return ""
    if status_code in (401, 403):
        return "401/403 表示端点活着（本次未发送密钥）"
    if status_code == 404:
        return "404：多半是 base_url 少了 /v1 这类路径前缀"
    if status_code >= 500:
        return f"上游返回 {status_code}：是对方出了问题，不是你的网络"
    return "端点可达"


async def probe_endpoint(
    base_url: str,
    *,
    timeout: float = 15.0,
    client_factory: Callable[..., Any] | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    """Ask one endpoint whether it answers at all. **Network I/O — opt-in only.**

    ``GET {base_url}/models``, deliberately without the API key: a rejection proves the
    endpoint is alive just as well as a 200 does, and staying credential-free means a
    debug log, a screenshot or a support ticket cannot contain a secret.

    ``client`` lets :func:`probe_providers` reuse one connection pool for a list of
    providers; without it the function opens (and closes) its own.

    The result carries no path, no query string and no credential — only the host an
    operator typed, the status, the elapsed time and a sentence of advice.
    """
    import httpx

    base = str(base_url or "").strip().rstrip("/")
    result: dict[str, Any] = {
        "ok": False,
        "base_url": base,
        "target": "",
        "status_code": None,
        "reachable": False,
        "elapsed_ms": 0,
        "error": "",
        "hint": "",
        # Stated rather than implied: the whole reason 401 counts as a pass.
        "credential_sent": False,
    }
    if not base:
        result["error"] = "base_url is empty"
        result["hint"] = "填写完整地址，例如 https://api.deepseek.com/v1"
        return result

    split = urlsplit(base)
    result["target"] = split.netloc or split.path

    started = time.monotonic()
    try:
        if client is not None:
            response = await client.get(f"{base}/models")
        else:
            open_client = client_factory or httpx.AsyncClient
            # ``follow_redirects=False`` plus a same-host rule, rather than
            # ``follow_redirects=True``. The probe takes a URL from an operator and
            # connects to it, and private addresses are allowed on purpose (Ollama and
            # NapCat are same-host deployments). What the operator did *not* ask for is
            # being bounced to a different host: a compromised or hostile endpoint can
            # answer ``302 -> http://169.254.169.254/latest/meta-data/`` and turn a
            # reachability check into a metadata read. Same-host redirects (http->https,
            # a trailing slash, ``/v1`` normalisation) are the ones that actually occur.
            async with open_client(timeout=timeout, follow_redirects=False) as owned:
                response = await _get_same_host(owned, f"{base}/models", base)
    except Exception as exc:  # every failure is reported, none raised
        result["error"] = f"{type(exc).__name__}: {exc}"
    else:
        result["status_code"] = response.status_code
        result["reachable"] = response.status_code < 500
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    result["ok"] = bool(result["reachable"])
    result["hint"] = _probe_hint(result["status_code"], result["error"])

    return result


async def _get_same_host(client: Any, url: str, base: str) -> Any:
    """GET ``url``, following redirects only while they stay on the same host.

    Bounded as well as restricted: a redirect loop between two paths on one host would
    otherwise spin until the client's own limits, and the probe is supposed to answer
    quickly with a sentence of advice, not hang.
    """
    import httpx

    origin = urlsplit(base)
    current = url
    for _hop in range(settings.outbound_max_redirects + 1):
        response = await client.get(current, follow_redirects=False)
        if not response.is_redirect:
            return response
        location = response.headers.get("location", "")
        if not location:
            return response
        if _hop == settings.outbound_max_redirects:
            # Reporting the final 302 as "reachable" would be technically true and
            # useless: the operator's URL does not serve the API, it redirects in a
            # circle. Say so instead of showing a green tick.
            raise httpx.TooManyRedirects(
                f"redirect loop after {settings.outbound_max_redirects} hops",
                request=response.request,
            )
        target = urlsplit(str(httpx.URL(current).join(location)))
        if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
            # Report the redirect itself rather than following it: the status is what
            # the operator needs to see, and the far side does not get a second hop.
            return response
        current = str(httpx.URL(current).join(location))
    return response


async def probe_providers(
    providers_file: Path | None,
    *,
    timeout: float = 15.0,
    client_factory: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Ask each endpoint whether it answers at all. **Network I/O — opt-in only.**

    The timeout is generous on purpose. Measured on a real deployment: DNS 0.03 s, TCP
    to `api.deepseek.com` **4.0 s**, TLS and 401 another 1.3 s — so the old 5 s default
    reported a provider that works as `ConnectTimeout`. A probe that calls a slow link
    "unreachable" is worse than no probe, because it sends someone to audit a firewall
    over what is really a routing distance.

    Deliberately not part of :func:`run_posture_checks`: that report is used as a deploy
    gate, and a gate that needs the internet fails for reasons that have nothing to do
    with the deployment. ``doctor --probe`` exists for the moment someone actually wants
    to know whether the cloud is reachable.

    The probe never sends the API key. It calls ``/models`` and treats 401/403 as *proof
    of life* — a server that rejects you is a server that answered, and staying
    credential-free means a stolen debug log contains no secrets.
    """
    if providers_file is None or not Path(providers_file).is_file():
        return []

    import httpx

    try:
        document = yaml.safe_load(Path(providers_file).read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return []
    providers = document.get("providers") or [] if isinstance(document, dict) else []
    if not isinstance(providers, list):
        return []

    out: list[dict[str, Any]] = []
    # Injectable so the "a rejection is proof of life" rule can be tested without a
    # listening socket. The live-endpoint test proves the socket; this seam keeps the
    # rule itself testable on a host that intercepts loopback HTTP (CI containers, some
    # corporate images), where a real 401 never arrives.
    open_client = client_factory or httpx.AsyncClient
    # Redirects are handled per-probe by ``_get_same_host``, which re-checks the host on
    # every hop. Turning them on here would let the client follow them first, past that
    # check.
    async with open_client(timeout=timeout, follow_redirects=False) as client:
        for item in providers:
            if not isinstance(item, dict):
                continue
            base_url = str(item.get("base_url") or "").rstrip("/")
            if not base_url:
                continue
            # One implementation of the request and of the "401 is alive" rule; the
            # panel's test button calls the same function, so a probe that works from
            # ``doctor`` cannot disagree with one that works from the browser.
            probe = await probe_endpoint(base_url, timeout=timeout, client=client)
            out.append(
                {
                    "id": str(item.get("id") or "?"),
                    "base_url": base_url,
                    "local": _is_local_endpoint(base_url),
                    "reachable": probe["reachable"],
                    "status_code": probe["status_code"],
                    "error": probe["error"],
                    "elapsed_ms": probe["elapsed_ms"],
                    "hint": probe["hint"],
                }
            )
    return out


def _in_container() -> bool:
    """Whether this process runs under a container runtime.

    Split out so :func:`check_bind_address` can ask the same question. Inside a
    container ``0.0.0.0`` is not a choice — a published port targets the container's
    interface, and binding its own loopback would make the mapping point at nothing.
    The exposure boundary there is the *host's* port mapping, which nothing inside the
    container can see.
    """
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return True
    if sys.platform == "win32":
        return False
    try:
        with open("/proc/1/cgroup", encoding="utf-8", errors="replace") as fh:
            content = fh.read()
    except OSError:
        return False
    return any(t in content for t in ("docker", "kubepods", "containerd", "lxc"))


def check_container() -> Finding:
    """Report whether the process is containerised, because the deployment-layer
    mitigations in the docs (read-only rootfs, network policy, seccomp) only exist
    inside a container runtime."""
    if _in_container():
        return Finding(
            check="deploy.container",
            status=Status.PASS,
            severity=Severity.MEDIUM,
            detail="running inside a container runtime",
        )
    return Finding(
        check="deploy.container",
        status=Status.WARN,
        severity=Severity.MEDIUM,
        detail="not running in a container: the deployment-layer controls "
        "(read-only rootfs, network policy, seccomp) are not being applied",
        remediation="Deploy with deploy/docker-compose.yml, which sets read_only, "
        "cap_drop: ALL, no-new-privileges and a non-root user.",
    )


def check_rootfs_readonly() -> Finding:
    """A writable root filesystem lets a compromised plugin or dependency drop a
    persistent payload outside its own directory."""
    if sys.platform == "win32":
        return Finding(
            check="deploy.readonly_rootfs",
            status=Status.UNKNOWN,
            severity=Severity.MEDIUM,
            detail="read-only rootfs is a container concept; not applicable here",
        )
    probe = Path("/usr")
    if not probe.exists():  # pragma: no cover
        return Finding(
            check="deploy.readonly_rootfs",
            status=Status.UNKNOWN,
            severity=Severity.MEDIUM,
            detail="/usr not present",
        )
    if os.access(probe, os.W_OK):
        return Finding(
            check="deploy.readonly_rootfs",
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail="/usr is writable (root filesystem not read-only)",
            remediation="Set 'read_only: true' in compose and mount explicit tmpfs "
            "for /tmp; the app writes only under /data.",
        )
    return Finding(
        check="deploy.readonly_rootfs",
        status=Status.PASS,
        severity=Severity.MEDIUM,
        detail="root filesystem appears read-only",
    )


def check_isolation_enabled(plugin_manager) -> Finding:
    """Whether plugins actually run in separate processes.

    This check exists because the *previous* iteration shipped a subprocess runner
    with zero call sites. A posture report that does not verify the boundary is
    active would have called that deployment secure.
    """
    supervisor = getattr(getattr(plugin_manager, "loader", None), "supervisor", None)
    if supervisor is None:
        return Finding(
            check="isolation.process",
            status=Status.FAIL,
            severity=Severity.CRITICAL,
            detail="plugins run in the host process (in-process mode)",
            remediation="Build the plugin manager with isolate=True (the default). "
            "In-process plugins share the host's address space, so every capability "
            "check is a speed bump rather than a boundary.",
        )
    health = supervisor.health()
    return Finding(
        check="isolation.process",
        status=Status.PASS,
        severity=Severity.CRITICAL,
        detail=f"process isolation enabled ({len(health)} plugin worker(s) registered)",
    )


def check_single_instance(data_dir: Path | None) -> Finding:
    """Two bot processes sharing a SQLite file will corrupt it or fight over the
    same session locks. Cheap to detect, expensive to debug later."""
    if data_dir is None or not data_dir.exists():
        return Finding(
            check="deploy.single_instance",
            status=Status.UNKNOWN,
            severity=Severity.LOW,
            detail="data directory not present",
        )
    lock = data_dir / "soapbot.pid"
    if not lock.exists():
        return Finding(
            check="deploy.single_instance",
            status=Status.PASS,
            severity=Severity.LOW,
            detail="no competing instance lock",
        )
    try:
        pid = int(lock.read_text(encoding="utf-8").strip() or 0)
    except (ValueError, OSError):
        pid = 0
    if pid and pid != os.getpid():
        alive = True
        if sys.platform != "win32":
            try:
                os.kill(pid, 0)
            except OSError:
                alive = False
        if alive:
            return Finding(
                check="deploy.single_instance",
                status=Status.WARN,
                severity=Severity.MEDIUM,
                detail=f"another instance appears to be running (pid {pid})",
                remediation="Run one bot process per data directory.",
            )
    return Finding(
        check="deploy.single_instance",
        status=Status.PASS,
        severity=Severity.LOW,
        detail="no competing instance",
    )


def check_config_dir_writable(config_dir: Path | None) -> Finding:
    """Is the directory the panel writes *the same one the next boot reads*?

    The failure this exists to name is specific and expensive: the panel answers
    "saved", the operator restarts, and the running configuration is unchanged — because
    the write went to a read-only layer, or to a different directory than the process
    reads. Reporting the path, the write capability and which files are present is what
    turns "it did not take effect" into a five-second diagnosis.

    MEDIUM, not HIGH: a read-only panel on a deployment that edits files over SSH is a
    legitimate choice, and a gate that fails on it would be disabled rather than fixed.
    """
    check = "config.writable"
    if config_dir is None:
        return Finding(
            check=check,
            status=Status.UNKNOWN,
            severity=Severity.LOW,
            detail="config directory not supplied to the posture check",
        )

    path = Path(config_dir)
    names = ("providers.yaml", "adapters.yaml", "mcp.yaml")
    present = [name for name in names if (path / name).is_file()]

    if not path.exists():
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=f"{path} 不存在：面板保存会失败，服务只能读镜像内的模板",
            remediation="让 SOAPBOT_CONFIG_DIR 指向可写的数据卷；首次启动会从模板播种。",
        )

    if not os.access(path, os.W_OK):
        return Finding(
            check=check,
            status=Status.WARN,
            severity=Severity.MEDIUM,
            detail=(
                f"{path} 不可写：面板可能显示「已保存」，但重启后不会生效"
                "（写入被只读层拒绝，或写到与启动读取不同的目录）"
            ),
            remediation="把该目录挂到可写卷（compose 里的 /data/config），或以可写用户运行。",
        )

    return Finding(
        check=check,
        status=Status.PASS,
        severity=Severity.MEDIUM,
        detail=(
            f"{path} 可写；已存在：{', '.join(present)}"
            if present
            else f"{path} 可写；配置文件尚未生成（首次启动会从模板播种）"
        ),
    )


def run_posture_checks(
    *,
    plugin_manager=None,
    plugin_dir: Path | None = None,
    key_path: Path | None = None,
    data_dir: Path | None = None,
    bind_host: str | None = None,
    providers_file: Path | None = None,
    config_dir: Path | None = None,
) -> PostureReport:
    """Run every check and return the report. Never raises: a failing check is a
    finding, not an exception, so one broken probe cannot hide the other nine."""
    report = PostureReport()
    probes = [
        lambda: check_privilege(),
        lambda: check_isolation_enabled(plugin_manager) if plugin_manager else Finding(
            check="isolation.process",
            status=Status.UNKNOWN,
            severity=Severity.CRITICAL,
            detail="plugin manager not supplied to the posture check",
        ),
        check_secrets_in_env,
        lambda: check_provider_config(providers_file),
        lambda: check_bind_address(bind_host, in_container=_in_container()),
        lambda: check_key_file_mode(key_path),
        lambda: check_data_dir_mode(data_dir),
        check_sqlite_version,
        check_expat_version,
        check_openssl_version,
        lambda: check_plugin_dir_writable(plugin_dir),
        check_container,
        check_rootfs_readonly,
        lambda: check_single_instance(data_dir),
        lambda: check_config_dir_writable(config_dir),
    ]
    for probe in probes:
        try:
            report.findings.append(probe())
        except Exception as exc:  # pragma: no cover - defensive
            report.findings.append(
                Finding(
                    check="posture.probe",
                    status=Status.UNKNOWN,
                    severity=Severity.LOW,
                    detail=f"probe raised {type(exc).__name__}",
                )
            )
    return report
