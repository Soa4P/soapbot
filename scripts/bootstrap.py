"""One command from nothing to a running panel — on Windows and on Linux.

Why a Python installer instead of two shell scripts: the earlier ``install.sh`` only spoke
systemd and bash, which quietly left Windows as a second-class target — the one people
actually first try this on — and made every future fix a coin toss between two copies of
the same logic with different bugs. Both platforms now run *this file*, so a fix made for
one is made for both, and the part that genuinely differs (how something survives logout)
is one branch at the end instead of a whole separate script.

It is deliberately boring: create the environment, install, ensure the built UI exists,
write absolute paths into ``.env``, hand the panel to whatever supervises processes on
this platform, then poll ``/api/health`` until it answers. Idempotent by construction —
running it twice upgrades rather than duplicating, because the second run of an installer
is where setups usually get destroyed.

    python scripts/bootstrap.py                 # install here (or into --dir)
    python scripts/bootstrap.py --autostart     # also survive logoff / reboot
    python scripts/bootstrap.py --check         # audit an existing install instead

It cannot do the two things that need credentials it does not have: fetch a model API key,
and log a QQ account in on the protocol side. Stopping there is the honest answer.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import NoReturn

MIN_PYTHON = (3, 12)
DEFAULT_PORT = 6185
DEFAULT_HOST = "127.0.0.1"
UNIT_MARKER = "# Managed by soapbot bootstrap.py — this installer rewrites it, nothing else does"
WINDOWS_TASK = "soapbot-panel"

# Written into .env so nothing downstream re-derives them. Relative paths are the trap:
# a service started by systemd or by Task Scheduler does not run from the checkout, so a
# relative data directory silently creates a second database beside the unit file and the
# panel then looks mysteriously empty after every restart.
ENV_KEYS = (
    "SOAPBOT_HOST",
    "SOAPBOT_PORT",
    "SOAPBOT_DATA_DIR",
    "SOAPBOT_CONFIG_DIR",
    "SOAPBOT_ENV_FILE",
)


#: Child output is decoded as UTF-8 explicitly. `text=True` alone means "the locale
#: encoding", which on a Chinese Windows is GBK: one Chinese character in `doctor`'s output
#: and the reader thread dies with UnicodeDecodeError — a crash caused entirely by the
#: installer reading its own child's log.
TEXT_KW: dict[str, object] = {
    "capture_output": True,
    "text": True,
    "encoding": "utf-8",
    "errors": "replace",
}


def say(step: str, message: str) -> None:
    print(f"\n[{step}] {message}")


def die(message: str) -> NoReturn:
    print(f"\n  FAILED: {message}", file=sys.stderr)
    raise SystemExit(1)


#: What a systemd unit / Windows task name may contain. Deliberately narrow: the name
#: is interpolated into ``/etc/systemd/system/<name>.service`` and passed to
#: ``schtasks``, so ``../`` or a path separator would let a typo (or a wrapper script
#: forwarding an untrusted argument) write outside the unit directory.
_UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}$")


def validate_unit_name(unit: str) -> str:
    """Reject names that cannot safely become a unit-file path (audit S-DEP-24).

    ``--unit`` used to be interpolated as-is. A name with ``/`` or ``..`` writes (or
    overwrites) a file outside ``/etc/systemd/system``; systemd's own escaping rules
    are broader than this installer needs, so the installer accepts less rather than
    forwarding something it cannot reason about.
    """
    name = str(unit or "")
    if not _UNIT_RE.match(name) or ".." in name:
        die(
            f"invalid --unit {unit!r}: use letters, digits and . _ @ - only "
            "(no path separators, no '..')"
        )
    return name


def warn_host(host: str) -> None:
    """Say out loud when the panel will listen beyond this machine (audit S-DEP-24).

    The default is loopback. A non-loopback bind is a legitimate deployment (a LAN
    panel, a container), but it turns "who can reach a login form" into a network
    question, and the install summary used to show the address with no comment at
    all. A warning is not a gate: the operator asked for it, and refusing would
    break every documented LAN setup.
    """
    if (host or "").strip() in {"127.0.0.1", "localhost", "::1", ""}:
        return
    print(
        f"  warning: --host {host} binds the panel beyond this machine. \
Put it behind TLS/a reverse proxy and keep the bootstrap token private.",
        file=sys.stderr,
    )


def run(
    *args: str | Path, cwd: Path | None = None, check: bool = True, quiet: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run and stream nothing: every command here either works or is explained.

    ``quiet`` is for internal probes (asking the app where its config directory is): those
    are questions this script asks itself, not steps the operator needs to read.
    """
    # Paths come in from every caller, and one of them is always the interpreter or a
    # directory, so stringify up front — joining them as-is is a TypeError waiting for the
    # first path argument.
    command = [str(a) for a in args]
    if not quiet:
        print(f"      {' '.join(command)[:120]}")
    result = subprocess.run(
        command,
        cwd=str(cwd) if cwd else None,
        **TEXT_KW,  # type: ignore[arg-type]
    )
    if check and result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip().splitlines()[-15:]
        die(f"{command[0]} exited {result.returncode}\n      " + "\n      ".join(tail))
    return result


def which(name: str) -> str | None:
    from shutil import which as _which

    return _which(name)


#: Third-party files that may appear in a freshly built venv and legitimately execute.
#: The list lives in the CI gate (``scripts/check_site_packages.py``); the installer
#: imports it rather than keeping a second copy that could drift into a wider allowlist.
def site_packages_of(python: Path) -> list[Path]:
    """The site-packages directories of the interpreter the service will actually run.

    Asked of *that* interpreter, not of ``sys.executable``: the installer may run on a
    system Python while the venv is what executes soapbot, and a ``.pth`` only matters
    in the interpreter that starts on every boot.
    """
    probe = run(
        str(python),
        "-c",
        "import json, site; print(json.dumps(site.getsitepackages()))",
        check=False,
        quiet=True,
    )
    try:
        items = json.loads(probe.stdout or "[]")
    except ValueError:
        return []
    return [Path(str(item)) for item in items if Path(str(item)).is_dir()]


def pth_problems(directories: list[Path]) -> list[str]:
    """Startup hooks (``.pth`` / ``sitecustomize.py`` / ``usercustomize.py``) that run code.

    Scanned with the same rules as the CI gate. Why the installer runs it too: CI
    audits the venv it built on a runner, which says nothing about what ``pip install``
    just added to *this* machine. A hook executes on every interpreter start, before
    soapbot's own code — so an install is the last moment at which the file can still
    be removed before the service relies on the interpreter, and the first moment the
    operator can see it at all.
    """
    if not directories:
        return [f"could not resolve site-packages of {sys.executable}"]
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from check_site_packages import findings
    finally:
        sys.path.pop(0)
    return findings(directories)


def report_pth(python: Path) -> list[str]:
    problems = pth_problems(site_packages_of(python))
    if not problems:
        print(
            "      site-packages: no .pth / sitecustomize.py / usercustomize.py "
            "runs on interpreter start"
        )
        return []
    for problem in problems:
        print(f"      [FAIL] {problem}")
    return problems


def ensure_source(args: argparse.Namespace) -> Path:
    target = Path(args.dir).expanduser().resolve() if args.dir else Path.cwd().resolve()

    if args.repo and not (target / ".git").exists():
        if not which("git"):
            die("git is required to clone; install it or drop --repo to install this checkout")
        target.mkdir(parents=True, exist_ok=True)
        run("git", "clone", "--quiet", "--branch", args.branch, args.repo, str(target))
    elif (target / ".git").exists():
        # A second run is an upgrade. `git pull` can fail offline or on local commits, and
        # neither is a reason to abandon an install that already has a working tree.
        pull = run("git", "-C", str(target), "pull", "--ff-only", check=False)
        if pull.returncode != 0:
            print("      (git pull skipped: using the checkout already on disk)")
    elif not (target / "pyproject.toml").exists():
        die(f"{target} is not a soapbot checkout and --repo was not given")

    return target


def _check_interpreter_can_venv() -> None:
    """Debian ships ``python3`` without ``ensurepip``, so ``-m venv`` fails with a message
    telling you to install a package — after the installer has already printed three
    reassuring steps. Saying it first is the difference between a fix and a mystery."""
    probe = subprocess.run([sys.executable, "-c", "import ensurepip"], **TEXT_KW)
    if probe.returncode != 0:
        die(
            f"{sys.executable} cannot create virtual environments (ensurepip missing).\n"
            "      Fix: apt install python3-venv   (Fedora/RHEL: python3-pip python3-devel),\n"
            "      then run this installer again."
        )


def ensure_venv(root: Path, extras: list[str], *, require_hashes: bool = False) -> Path:
    venv = root / ".venv"
    # Windows puts the interpreter at Scripts/python.exe, POSIX at bin/python. Reusing the
    # caller's interpreter is tempting but wrong: an installer run from a system Python or
    # from inside another venv would install the project somewhere it is never used from.
    python = (
        venv
        / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    )
    if not python.exists():
        _check_interpreter_can_venv()
        say("2/6", f"creating the virtual environment in {venv}")
        run(sys.executable, "-m", "venv", str(venv))

    say("3/6", "installing the project (editable, so updates are a git pull away)")
    run(str(python), "-m", "pip", "install", "--quiet", "--upgrade", "pip")
    # `-e` rather than a wheel: the panel reads git-tracked configuration, so "upgrade"
    # must stay a `git pull` with no reinstall step to forget.
    if require_hashes:
        # Hash-checking mode only applies to `-r` installs, and the lock covers the base
        # dependencies only — extras are not in it. Refusing the combination is the
        # honest behaviour: silently dropping --require-hashes would be a security flag
        # that does nothing, which is worse than not offering it.
        if extras:
            die(
                "--require-hashes installs the hashed base lock, which does not cover "
                f"extras ({', '.join(extras)}). Install without --extra, then add extras "
                "with the normal editable install."
            )
        lock = root / "requirements.lock"
        if not lock.is_file():
            die(f"--require-hashes needs {lock}, and it is missing from this checkout")
        run(
            str(python), "-m", "pip", "install", "--quiet",
            "--require-hashes", "-r", str(lock),
        )
        # `--no-deps`: the lock already installed the closure, and letting pip resolve
        # the project's dependencies again would defeat the point (it would pick
        # whatever satisfies the ranges, not the hashed artefacts).
        run(str(python), "-m", "pip", "install", "--quiet", "--no-deps", "-e", ".", cwd=root)
        return python
    requirement = f".[{','.join(extras)}]" if extras else "."
    run(str(python), "-m", "pip", "install", "--quiet", "-e", requirement, cwd=root)
    return python


def ensure_ui(root: Path) -> None:
    say("4/6", "checking the web panel assets")
    dist = root / "src" / "soapbot" / "webui" / "dist" / "index.html"
    if dist.exists():
        print("      built assets are present")
        return

    # The built assets are committed, so this only fires for someone building from a clean
    # tree. Node is optional precisely because they are committed; when neither exists the
    # message names the missing thing instead of letting the panel open blank.
    if not (which("npm") and (root / "webui" / "package.json").exists()):
        die(
            "no built panel and no npm: install Node.js 20+ and re-run, "
            "or install from a release that ships src/soapbot/webui/dist"
        )
    run("npm", "install", "--no-audit", "--no-fund", cwd=root / "webui")
    run("npm", "run", "build", cwd=root / "webui")


def ensure_env(root: Path, python: Path, host: str, port: int) -> Path:
    say("5/6", "writing configuration")
    env_path = root / ".env"
    if not env_path.exists() and (root / ".env.example").exists():
        env_path.write_text((root / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
    data_dir = root / "data"
    config_dir = root / "config"
    data_dir.mkdir(exist_ok=True)
    config_dir.mkdir(exist_ok=True)
    if os.name != "nt":
        # SQLite trusts the -wal/-journal files next to the database: a local user who
        # can write this directory can substitute one and have it replayed as committed
        # transactions. The default umask (022) leaves the directory group/other
        # readable but not writable, so this is narrow hardening — and it is the leg
        # that survives a permissive umask or a shared parent group.
        for directory in (data_dir, config_dir):
            try:
                directory.chmod(0o700)
            except OSError as exc:  # pragma: no cover - filesystem-specific
                print(f"      could not restrict {directory} to 0700: {exc}")

    wanted = {
        "SOAPBOT_HOST": host,
        "SOAPBOT_PORT": str(port),
        "SOAPBOT_DATA_DIR": str(data_dir),
        # SOAPBOT_CONFIG_DIR is deliberately absent: pointing it at the checkout's config/
        # makes the *template* the thing being edited, so a `git pull` can overwrite what
        # someone configured. Left unset, the app seeds that template once into its own
        # writable directory and edits live there afterwards.
        "SOAPBOT_ENV_FILE": str(env_path),
    }
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    out: list[str] = []
    seen: set[str] = set()
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in wanted:
            out.append(f"{key}={wanted[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in wanted.items():
        if key not in seen:
            out.append(f"{key}={value}")
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"      {env_path}")
    return env_path


def effective_config_dir(root: Path, python: Path) -> str:
    """Where the app will actually keep providers/adapters — asked, not assumed.

    This line used to print ``<root>/config``, which is the *template*. The panel writes to
    the data volume, so the summary was pointing at a directory the operator should never
    edit — the same class of mistake the config-directory fix was about.
    """
    probe = run(
        python,
        "-c",
        "from soapbot.config import settings; print(settings.config_dir)",
        cwd=root,
        check=False,
        quiet=True,
    )
    resolved = (probe.stdout or "").strip().splitlines()
    return resolved[-1] if resolved else str(root / "data" / "config")


def python_in(root: Path) -> Path:
    return (
        root
        / ".venv"
        / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    )


def health_ok(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://{host}:{port}/api/health", timeout=timeout
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return False
    return payload.get("status") == "ok"


def start_background(root: Path, python: Path, log: Path) -> None:
    """Detach the panel so this installer can exit, on both platforms."""
    log.parent.mkdir(parents=True, exist_ok=True)
    handle = log.open("a", encoding="utf-8")
    popen_kwargs: dict[str, object] = {"stdout": handle, "stderr": handle, "cwd": str(root)}
    if os.name == "nt":
        # DETACHED_PROCESS keeps it alive when the installer's console closes; a plain
        # Popen here produces a panel that dies with the window that launched it.
        popen_kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        )
    else:
        popen_kwargs["start_new_session"] = True
    subprocess.Popen([str(python), "-m", "soapbot.cli", "start"], **popen_kwargs)  # type: ignore[arg-type]


def service_user(root: Path) -> tuple[str, str] | None:
    """A service account, so an install does not create the failure `doctor` warns about.

    The unit used to omit ``User=``, which on a systemd box means root — the exact
    "process runs as uid 0" critical finding this project's own posture check fails on.
    Creating an unprivileged account is the installer's job, not documentation the
    operator has to read.
    """
    if os.name == "nt" or not which("useradd"):
        return None

    name = "soapbot"
    exists = subprocess.run(["id", name], **TEXT_KW)
    if exists.returncode != 0:
        created = subprocess.run(
            [
                "useradd",
                "--system",
                "--no-create-home",
                "--shell",
                "/usr/sbin/nologin",
                name,
            ],
            **TEXT_KW,
        )
        if created.returncode != 0:
            # Not root, most likely — say so and let the unit be a user unit instead.
            print(f"      could not create {name}: {(created.stderr or '').strip()[:120]}")
            return None

    # The service writes here (SQLite, config, the .env the panel saves into), so handing
    # the account a directory it cannot write is a service that fails on first save.
    for target in (root / "data", root / "config"):
        subprocess.run(["chown", "-R", f"{name}:{name}", str(target)], **TEXT_KW)
    env_file = root / ".env"
    if env_file.exists():
        subprocess.run(["chown", f"{name}:{name}", str(env_file)], **TEXT_KW)
        subprocess.run(["chmod", "0640", str(env_file)], **TEXT_KW)
    return name, name


def install_service(root: Path, python: Path, env_path: Path, autostart: bool, unit: str) -> str:
    """Hand supervision to the platform's own mechanism. Returns a human sentence.

    Refusing to overwrite an existing unit is not politeness: a real host can already have
    one under the same obvious name from an earlier deployment, and replacing it silently
    would point somebody's service at a new directory while their data stayed behind. A
    unit that does not carry our marker is somebody else's file.
    """
    say("6/6", "handing the panel to the platform supervisor")

    if os.name == "nt":
        if not autostart:
            return (
                "Windows: start it by double-clicking start-panel.bat "
                "(or re-run this script with --autostart to add a logon task)."
            )
        task = f'"{python}" -m soapbot.cli start'
        created = subprocess.run(
            [
                "schtasks",
                "/Create",
                "/F",
                "/TN",
                unit,
                "/SC",
                "ONLOGON",
                "/TR",
                task,
            ],
            cwd=str(root),
            **TEXT_KW,
        )
        if created.returncode == 0:
            subprocess.run(["schtasks", "/Run", "/TN", unit], **TEXT_KW)
            return f"Windows: scheduled task '{unit}' runs at logon; started now."
        detail = (created.stderr or created.stdout or "").strip().splitlines()[-3:]
        return "Windows: could not register the logon task:\n      " + "\n      ".join(detail)

    if which("systemctl"):
        existing = Path(f"/etc/systemd/system/{unit}.service")
        if existing.exists() and UNIT_MARKER not in existing.read_text(
            encoding="utf-8", errors="replace"
        ):
            return (
                f"Linux: {existing} already exists and was not written by this installer, "
                "so it was left alone. Use --unit <name> for a second instance, or move that "
                "file aside if it belongs to an old deployment you are replacing."
            )
        unit_path = existing
        account = service_user(root)
        run_as = (
            f"User={account[0]}\nGroup={account[1]}"
            if account
            else "# running as the invoking user"
        )
        if account:
            print(f"      service account: {account[0]}")
        contents = f"""{UNIT_MARKER}
[Unit]
Description=soapbot panel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={root}
Environment=PYTHONUNBUFFERED=1
EnvironmentFile={env_path}
ExecStart={python} -m soapbot.cli start
Restart=always
RestartSec=5
{run_as}

# Sandboxing (audit S-DEP-05 residual). `User=` alone keeps the process off root but
# still leaves it free to rewrite /etc, read other users' homes, and create a payload in
# /tmp that survives a restart. These directives are the systemd-side equivalents of the
# container profile the docker path gets, and they are deliberately the conservative set:
# no `SystemCallFilter` and no `MemoryDenyWriteExecute`, because a Python service with
# numpy/openssl loads its own code pages and a syscall allowlist would fail in ways that
# look like a broken build rather than a blocked syscall.
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
ProtectClock=true
ProtectHostname=true
RestrictSUIDSGID=true
RestrictRealtime=true
RestrictNamespaces=true
LockPersonality=true
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
UMask=0077
# What the service legitimately writes: SQLite + uploads under data/, panel-edited config,
# and the .env page 12 saves. Everything else on the filesystem is read-only to it.
ReadWritePaths={root}/data {root}/config {env_path}

[Install]
WantedBy=multi-user.target
"""
        wrote = subprocess.run(["tee", str(unit_path)], input=contents, **TEXT_KW)
        enabled = True
        if wrote.returncode != 0:
            # Not root, most likely. A per-user unit is the honest fallback: it survives a
            # logout only with lingering enabled, which is exactly what we then say.
            user_unit = Path.home() / ".config" / "systemd" / "user"
            user_unit.mkdir(parents=True, exist_ok=True)
            (user_unit / f"{unit}.service").write_text(contents, encoding="utf-8")
            subprocess.run(["systemctl", "--user", "daemon-reload"], **TEXT_KW)
            enabled = (
                subprocess.run(
                    ["systemctl", "--user", "enable", "--now", unit],
                    capture_output=True,
                    text=True,
                ).returncode
                == 0
            )
            return (
                f"Linux: user unit written to {user_unit}/{unit}.service"
                + ("" if enabled else f" — start it with: systemctl --user start {unit}")
                + "\n      Note: a user unit stops when you log out unless lingering is on: "
                "loginctl enable-linger $USER"
            )
        subprocess.run(["systemctl", "daemon-reload"], **TEXT_KW)
        result = subprocess.run(["systemctl", "enable", "--now", unit], **TEXT_KW)
        if result.returncode != 0:
            detail = (result.stderr or "").strip().splitlines()[-3:]
            return "Linux: unit wrote but would not start:\n      " + "\n      ".join(detail)
        return f"Linux: systemd unit {unit}.service enabled and running."

    return (
        "Linux: no systemd here. Start it with "
        f"'{python} -m soapbot.cli start', or put the Installer behind supervisor/openrc."
    )


def _distro_id() -> str:
    """`ID` from os-release: the one field every distribution fills in consistently."""
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if line.startswith("ID="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


def provision_napcat(root: Path, python: Path) -> str:
    """Install Docker if needed, then start the protocol end — the root-half of the job.

    This lives in the installer, not behind a panel button, because the panel runs as an
    unprivileged account (that is the point of the service user): it cannot install
    packages, and a button that silently needs root would be the same lie as "saved" for a
    read-only directory.
    """
    from soapbot.protocol import napcat

    say("napcat", "preparing a protocol end (NapCat in Docker)")

    if os.name == "nt":
        return (
            "Windows: Docker is not the path here — NapCat installs as a QQ plugin host.\n"
            "      Install it from https://napcat.napneko.icu, log the bot's QQ in, then use\n"
            "      page 07 → Scan this machine. Automatic download is not implemented yet."
        )

    if os.geteuid() != 0:
        die("installing Docker needs root: re-run this script with sudo")

    if not napcat.docker_available():
        distro = _distro_id()
        command = napcat.install_docker_command(distro)
        if command is None:
            die(f"do not know how to install Docker on '{distro or 'unknown'}'; install it and re-run")
        say("napcat", f"installing Docker ({' '.join(command)})")
        if command[0] == "apt-get":
            run("apt-get", "update", "-qq")
        run(*command)
        run("systemctl", "enable", "--now", "docker")

    result = napcat.start_container()
    if not result.get("ok"):
        die(f"could not start the NapCat container: {result}")

    say("napcat", "waiting for NapCat (the first run downloads about 1.6 GB)")
    ready = asyncio.run(napcat.wait_until_ready(300.0))
    if not ready.get("ok"):
        return (
            "NapCat started but its WebUI did not answer in five minutes.\n"
            "      Check: docker logs soapbot-napcat"
        )
    return (
        "NapCat is running on loopback. Open page 07 in the panel: the login QR is already\n"
        "      there, scan it with mobile QQ, then press 'Connect' on the adapter row."
    )


def check_only(root: Path, port: int) -> int:
    """`--check`: audit an existing install without changing it."""
    python = python_in(root)
    interpreter = str(python) if python.exists() else sys.executable
    say("check", f"python {interpreter}")
    # The .pth audit runs against the installer's own interpreter when the venv is
    # missing — that is still the interpreter a `python -m soapbot` would use here.
    pth = report_pth(python if python.exists() else Path(interpreter))
    # Printed rather than captured: `--check` exists so a person can read the verdict, and
    # swallowing it would leave the one command that reports problems silent.
    doctor = run(interpreter, "-m", "soapbot.cli", "doctor", cwd=root, check=False, quiet=True)
    print(doctor.stdout.rstrip() or doctor.stderr.rstrip())
    say("check", f"http://127.0.0.1:{port}/api/health")
    ok = health_ok(port)
    print("      ok" if ok else "      not answering — is the panel running?")
    return 0 if ok and not pth else 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            # The .pth finding is printed in Chinese; a cp1252 console would raise
            # UnicodeEncodeError at the exact moment the installer is reporting a
            # security problem.
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="Install (or upgrade) soapbot on this machine, Windows or Linux."
    )
    parser.add_argument("--dir", default="", help="install into this directory")
    parser.add_argument("--repo", default="", help="clone this git URL first")
    parser.add_argument("--branch", default="master")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--autostart", action="store_true", help="register to start at logon/boot")
    parser.add_argument("--no-service", action="store_true", help="never touch the supervisor")
    parser.add_argument("--no-start", action="store_true", help="do not launch it now")
    parser.add_argument("--check", action="store_true", help="audit an install instead")
    parser.add_argument(
        "--with-napcat",
        action="store_true",
        help="also install Docker if needed and start NapCat (Linux; needs root)",
    )
    parser.add_argument(
        "--unit",
        default="soapbot",
        metavar="NAME",
        help="service / task name to register (default soapbot; pick another for a second instance)",
    )
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        metavar="NAME",
        help="optional extras to install, e.g. --extra voice (repeatable)",
    )
    parser.add_argument(
        "--require-hashes",
        action="store_true",
        help="install the base dependencies from the hashed lock (no extras)",
    )
    args = parser.parse_args(argv)

    args.unit = validate_unit_name(args.unit)
    warn_host(args.host)

    if sys.version_info < MIN_PYTHON:
        die(
            f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required (running {sys.version.split()[0]})"
        )

    root = ensure_source(args)
    if args.check:
        say("check", "auditing an existing install (nothing will be changed)")
        return check_only(root, args.port)

    say("1/6", f"installing from {root}")

    python = ensure_venv(root, args.extra, require_hashes=args.require_hashes)
    # Before the service starts, and before the operator is told "done": a .pth runs on
    # every start of this interpreter, and the response to one is to rotate credentials
    # (SECURITY.md "怀疑被入侵时的顺序"), not merely to delete a file.
    if report_pth(python):
        die(
            "site-packages 里有会在解释器启动时运行代码的 .pth。删除文件不够：它已经运行过，"
            "请按 SECURITY.md「怀疑被入侵时的顺序」先在干净设备上轮换凭据，再重跑安装。"
        )
    ensure_ui(root)
    env_path = ensure_env(root, python, args.host, args.port)

    napcat_note = ""
    if args.with_napcat:
        napcat_note = provision_napcat(root, python)

    supervisor = (
        "Supervisor registration skipped (--no-service)."
        if args.no_service
        else install_service(root, python, env_path, args.autostart, args.unit)
    )

    if not args.no_start:
        say("start", f"waiting for http://{args.host}:{args.port}/api/health")
        log = root / "data" / "panel.log"
        if (
            (not args.no_service and os.name == "nt" and not args.autostart)
            or (not args.no_service and os.name != "nt" and "no systemd" in supervisor)
            or args.no_service
        ):
            start_background(root, python, log)

        for _ in range(30):
            if health_ok(args.port):
                break
            time.sleep(1)
        else:
            print(f"\n      it did not answer in 30s. Last lines of {log}:")
            if log.exists():
                tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
                print("      " + "\n      ".join(tail))
            raise SystemExit(1)

    token_cmd = f"{python} -m soapbot.cli token"
    panel = f"http://{args.host}:{args.port}"
    print("\n" + "=" * 68)
    print("  done.")
    print(f"  panel : {panel}")
    print(f"  token : {token_cmd}")
    print(f"  data  : {root / 'data'}   config: {effective_config_dir(root, python)}")
    print(f"  env   : {env_path}")
    print(f"  supervisor: {supervisor}")
    if napcat_note:
        print(f"  protocol end: {napcat_note}")
    if args.host in {"127.0.0.1", "localhost"}:
        print(
            f"  remote view: ssh -L {args.port}:127.0.0.1:{args.port} <user>@<this-host> "
            f"then open {panel}"
        )
    print("  next: open Configure (page 07), add a Provider, then an adapter — both rows")
    print("        now show exactly what to paste into NapCat.")
    print("=" * 68)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
