"""Command line entry point: ``soapbot start`` / ``setup`` / ``token`` / ``doctor`` /
``migrate``.

``setup`` lives in :mod:`soapbot.cli_setup` and ``migrate`` in :mod:`soapbot.cli_migrate`:
this module stays a parser plus delegation, so both can be tested without going through
argv.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from soapbot import __version__


def build_parser() -> argparse.ArgumentParser:
    """The parser, exposed so tests can ask which subcommands exist.

    ``tests/test_cli_documented_commands.py`` needs the set of accepted subcommands to
    compare against the ones the documentation tells operators to run. Building the
    parser twice — once here and once in the test — would let the two drift, which is
    the defect that test exists to catch.
    """
    parser = argparse.ArgumentParser(prog="soapbot", description="QQ group chat AI bot")
    sub = parser.add_subparsers(dest="cmd")

    p_start = sub.add_parser("start", help="start the bot service")
    p_start.add_argument("--host", default=None)
    p_start.add_argument("--port", type=int, default=None)
    p_start.add_argument("--reload", action="store_true")

    sub.add_parser("version", help="print version")

    p_token = sub.add_parser("token", help="print the one-time bootstrap login token")
    p_token.add_argument(
        "--reset",
        action="store_true",
        help="mint a new bootstrap token (the only way in after the old one was used)",
    )

    p_doctor = sub.add_parser(
        "doctor", help="check deployment security posture"
    )
    p_doctor.add_argument(
        "--json", action="store_true", help="machine-readable output"
    )
    p_doctor.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero on any high/critical failure (for CI/deploy gates)",
    )
    p_doctor.add_argument(
        "--host", default=None, help="bind address to check (defaults to settings)"
    )
    p_doctor.add_argument(
        "--probe",
        action="store_true",
        help="also send one request to each provider base_url (network I/O)",
    )

    p_setup = sub.add_parser(
        "setup",
        help="configure a provider and a QQ adapter from the terminal (no browser needed)",
    )
    p_setup.add_argument("--provider-id", default="")
    p_setup.add_argument("--base-url", default="", help="e.g. https://api.deepseek.com/v1")
    p_setup.add_argument("--model", default="")
    p_setup.add_argument(
        "--api-key-env",
        default="",
        help="name of the environment variable holding the key (preferred: nothing secret on disk)",
    )
    p_setup.add_argument(
        "--api-key",
        default="",
        help="literal key; written to the file, so prefer --api-key-env",
    )
    p_setup.add_argument(
        "--kind",
        default="",
        help="qq_official (official platform) or onebot11 (self-hosted protocol end)",
    )
    p_setup.add_argument("--app-id", default="", help="qq_official: open-platform AppID")
    p_setup.add_argument("--app-secret-env", default="", help="qq_official: env var holding AppSecret")
    p_setup.add_argument("--app-secret", default="", help="qq_official: literal AppSecret (avoid)")
    p_setup.add_argument("--mode", default="", help="forward or reverse")
    p_setup.add_argument("--ws-url", default="", help="forward mode: ws://host:port")
    p_setup.add_argument("--host", default="", help="reverse mode: listen address")
    p_setup.add_argument("--port", type=int, default=None, help="reverse mode: listen port")
    p_setup.add_argument("--account-id", default="")
    p_setup.add_argument("--access-token-env", default="")
    p_setup.add_argument("--access-token", default="")
    p_setup.add_argument("--skip-provider", action="store_true")
    p_setup.add_argument("--skip-adapter", action="store_true")
    p_setup.add_argument(
        "--non-interactive",
        action="store_true",
        help="never prompt; fail if a required value is missing (for Ansible/CI)",
    )

    p_migrate = sub.add_parser(
        "migrate",
        help="apply pending database schema migrations (UPDATING.md step 5)",
    )
    p_migrate.add_argument(
        "--status",
        action="store_true",
        help="print the current and target schema version, then exit (read-only)",
    )
    p_migrate.add_argument(
        "--dry-run",
        action="store_true",
        help="list the steps that would run, without touching the database",
    )
    p_migrate.add_argument(
        "--target",
        type=int,
        default=None,
        help="stop at this schema version (default: what this build supports)",
    )

    p_backup = sub.add_parser(
        "backup",
        help="create / list / restore data-directory backups (stop the service for restore)",
    )
    backup_sub = p_backup.add_subparsers(dest="backup_cmd", required=True)
    b_create = backup_sub.add_parser("create", help="archive data/ and config/ now")
    b_create.add_argument("--out", default=None, help="output directory (default <data>/backups)")
    b_create.add_argument("--keep", type=int, default=7, help="how many archives to keep")
    backup_sub.add_parser("list", help="list existing archives with digests")
    b_harden = backup_sub.add_parser(
        "harden", help="tighten permissions on archives written before 0600/0700"
    )
    b_harden.add_argument("--out", default=None, help="archive directory (default <data>/backups)")
    b_restore = backup_sub.add_parser("restore", help="restore an archive (pre-restore snapshot is taken)")
    b_restore.add_argument("archive", help="path to a soapbot-backup-*.zip")
    b_restore.add_argument("--dry-run", action="store_true", help="verify and plan, touch nothing")
    b_restore.add_argument("--keep", type=int, default=7, help="how many pre-restore snapshots to keep")
    b_restore.add_argument(
        "--allow-unverified",
        action="store_true",
        help="accept a backup whose HMAC does not match (rotated master key, or a hand-copied archive)",
    )

    p_uia = sub.add_parser(
        "uia",
        help="read-only UI Automation tree of an allowlisted window (dedicated machine only)",
    )
    uia_sub = p_uia.add_subparsers(dest="uia_cmd", required=True)
    uia_sub.add_parser("list", help="list allowlisted windows")
    u_tree = uia_sub.add_parser("tree", help="print the bounded control tree of one window")
    u_tree.add_argument("index", type=int, help="window index from `soapbot uia list`")
    u_tree.add_argument("--depth", type=int, default=4, help="max depth (1-4)")
    u_tree.add_argument("--max-nodes", type=int, default=200, help="max nodes (1-200)")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "version" or args.cmd is None:
        print(f"soapbot {__version__}")
        return 0

    if args.cmd == "token":
        return _run_token(reset=args.reset)

    if args.cmd == "doctor":
        return _run_doctor(args)

    if args.cmd == "setup":
        from soapbot.cli_setup import run as run_setup

        return run_setup(args)

    if args.cmd == "migrate":
        from soapbot.cli_migrate import run as run_migrate

        return run_migrate(args)

    if args.cmd == "backup":
        return _run_backup(args)

    if args.cmd == "uia":
        return _run_uia(args)

    if args.cmd == "start":
        import uvicorn

        from soapbot.config import settings

        uvicorn.run(
            "soapbot.app:app",
            host=args.host or settings.host,
            port=args.port or settings.port,
            reload=args.reload,
            # Without this uvicorn installs its own logging config, which replaces the
            # root handlers ``setup_logging`` just built: the panel's log ring goes
            # quiet and requests keep reaching stdout unfiltered.
            log_config=None,
            # A read loop stuck in a dead socket otherwise holds the process open until
            # the supervisor escalates; every restart looks like a hang.
            timeout_graceful_shutdown=settings.shutdown_grace_seconds,
        )
        return 0

    parser.print_help()
    return 1


def _run_uia(args: argparse.Namespace) -> int:
    """`soapbot uia list|tree`: read-only observation, gated like the screen face."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

    from soapbot.config import settings
    from soapbot.uia.tree import (
        ComtypesBackend,
        UiaPolicy,
        UiaRefusedError,
        UiaUnavailableError,
        list_windows,
        read_tree,
    )

    policy = UiaPolicy.from_settings(settings)
    try:
        backend = ComtypesBackend()
    except UiaUnavailableError as exc:
        print(f"UI Automation 不可用：{exc}")
        return 1

    try:
        if args.uia_cmd == "list":
            windows = list_windows(policy, backend)
            if not windows:
                print("没有允许列出的窗口（检查 SOAPBOT_UIA_WINDOW_ALLOWLIST）。")
                return 0
            for window in windows:
                marker = "(无标题)" if window["title_hidden"] else window["title"]
                suffix = f"  [{window['process_name']}]" if window["process_name"] else ""
                print(f"{window['index']}  {marker}{suffix}")
            return 0

        result = read_tree(
            policy,
            backend,
            index=args.index,
            depth=args.depth,
            max_nodes=args.max_nodes,
        )
        print(f"窗口：{result['window']['title']}")
        for node in result["nodes"]:
            indent = "  " * node["depth"]
            name = node["name"] or "(无名称)"
            ident = f" #{node['automation_id']}" if node["automation_id"] else ""
            print(
                f"{indent}{node['role']}  {name}{ident}"
                f"  [{node['x']},{node['y']} {node['w']}x{node['h']}]"
            )
        if result["truncated"]:
            print(f"（已截断：depth≤{result['depth']}，nodes≤{result['max_nodes']}）")
        return 0
    except UiaRefusedError as exc:
        print(
            f"拒绝读取（{exc.code}）：需要 SOAPBOT_UIA_ENABLED=true、"
            "SOAPBOT_SCREEN_DEDICATED_MACHINE=本机名、以及非空的 "
            "SOAPBOT_UIA_WINDOW_ALLOWLIST；只读，不做注入。"
        )
        return 1
    except UiaUnavailableError as exc:
        print(f"UI Automation 不可用：{exc}")
        return 1


def _run_backup(args: argparse.Namespace) -> int:
    """The `soapbot backup` subcommands. Operator-facing output, exit 1 on refusal."""
    # 同 _run_doctor/_run_migrate：Windows 控制台默认 cp936，中文输出会炸。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

    from soapbot.backup import (
        BackupError,
        create_backup,
        harden_archives,
        list_backups,
        restore_backup,
        verify_backup,
    )
    from soapbot.config import settings

    if args.backup_cmd == "create":
        try:
            passphrase = settings.backup_passphrase.get_secret_value()
            report = create_backup(
                settings.data_dir,
                args.out,
                keep=args.keep,
                # Config lives outside data/ precisely so a compromised plugin cannot
                # rewrite it; a backup without it restores a bot pointing at whatever
                # config it happens to find.
                config_dir=settings.config_dir,
                passphrase=passphrase,
            )
            manifest = verify_backup(report.path, passphrase=passphrase)
        except BackupError as exc:
            print(f"备份失败：{exc}")
            return 1
        checksums = manifest.get("checksums") or {}
        print(f"已创建 {report.path}")
        print(
            f"文件数 {report.files}  schema_version={report.schema_version}  "
            f"db sha256:{str(checksums.get('data/soapbot.db', ''))[:16]}…"
        )
        return 0

    if args.backup_cmd == "list":
        out = Path(args.out) if getattr(args, "out", None) else settings.data_dir / "backups"
        entries = list_backups(out)
        if not entries:
            print(f"{out} 下没有备份。")
            return 0
        for entry in entries:
            name = str(entry["name"])
            size = int(entry["size"])
            digest = str(entry["sha256"])
            print(f"{name}  {size} bytes  sha256:{digest[:16]}…")
        return 0

    if args.backup_cmd == "harden":
        # Upgrading does not fix history: an old archive is world-readable and holds
        # secret.key/.env/the database. One command, so the fix is not a find/xargs the
        # operator has to get right (audit S-DEP-06 residual).
        out = Path(args.out) if getattr(args, "out", None) else settings.data_dir / "backups"
        hardened = harden_archives(out)
        if not hardened.get("supported", True):
            print(f"未处理：{hardened.get('reason', '不支持当前平台')}")
            return 0
        print(
            f"已收紧 {hardened['directory']}：目录 0700，"
            f"{hardened['archives']} 个归档 + {hardened['sidecars']} 个 .sha256 置 0600"
        )
        return 0

    if args.backup_cmd == "restore":
        try:
            restored = restore_backup(
                Path(args.archive),
                settings.data_dir,
                config_dir=settings.config_dir,
                dry_run=args.dry_run,
                keep=args.keep,
                allow_unverified=args.allow_unverified,
                passphrase=settings.backup_passphrase.get_secret_value(),
            )
        except BackupError as exc:
            print(f"恢复被拒绝：{exc}")
            return 1
        if restored.get("dry_run"):
            print(f"[dry-run] 校验通过：{len(restored['members'])} 个成员将恢复到 {settings.data_dir}")
            print(f"[dry-run] 恢复前会先快照当前状态：{restored['pre_restore_snapshot']}")
            would_remove = restored.get("would_remove") or []
            if would_remove:
                print(f"[dry-run] 成功后轮转将删除：{', '.join(would_remove)}")
            else:
                print("[dry-run] 成功后轮转不会删除已有归档")
            return 0
        print(f"已恢复 {restored['files']} 个文件 <- {Path(args.archive).name}")
        print(f"恢复前的状态已快照：{restored['pre_restore_snapshot']}")
        print("提醒：如果刚才服务在运行，重启服务以加载恢复出的数据库。")
        return 0

    print("未知 backup 子命令")
    return 1


def _run_token(*, reset: bool = False) -> int:
    """Print the bootstrap token from ``<data>/init_token.txt``, or mint a new one.

    The file is now the authority, not the running process: an unredeemed token is
    reused across restarts, and redeeming it deletes the file and leaves a
    ``init_token.redeemed`` marker. That makes "file missing" an unambiguous state —
    either first start or already spent — which the old in-memory-only design could
    never answer. The old hint ("delete the file and restart") was also wrong: every
    restart silently regenerated the token whether or not the file was deleted.
    """
    from soapbot.config import settings
    from soapbot.security.tokens import BOOTSTRAP_REDEEMED, reset_bootstrap

    # Match ``doctor``: the console encoding on Windows is cp936 by default, and a
    # Chinese hint written to stderr with ``errors="strict"`` either raises or renders
    # as mojibake — which looks like the command is broken rather than the terminal.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    data_dir = settings.data_dir
    path = data_dir / "init_token.txt"
    marker = data_dir / BOOTSTRAP_REDEEMED

    if reset:
        token = reset_bootstrap(data_dir)
        print(token)
        print(
            "\n已生成新的引导令牌。"
            "正在运行的服务仍持有旧的内存对象，必须重启服务后新令牌才生效。\n"
            "  POST /api/auth/login  用它换取访问令牌；兑换后文件会被删除。",
            file=sys.stderr,
        )
        return 0

    if not path.is_file():
        if marker.exists():
            print(
                "引导令牌已经用过，文件已删除。重启服务不会再自动生成新的令牌。\n"
                "重新获得入口（需要在服务器本机执行）：\n"
                "  soapbot token --reset\n"
                "然后重启服务。",
                file=sys.stderr,
            )
        else:
            print(
                f"没有找到引导令牌文件：{path}\n"
                "\n"
                "可能的原因：\n"
                "  · 服务还没启动过（该文件在首次启动时生成）\n"
                "  · 已通过 SOAPBOT_INIT_TOKEN 自行指定了令牌，此时不会写文件\n"
                "  · 使用了不同的 SOAPBOT_DATA_DIR\n",
                file=sys.stderr,
            )
        return 1

    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        print(f"无法读取 {path}：{exc}", file=sys.stderr)
        return 1

    if not token:
        print(
            f"{path} 是空文件；执行 soapbot token --reset 可重新生成。",
            file=sys.stderr,
        )
        return 1

    print(token)
    print(
        "\n"
        "这是一次性引导令牌，用于换取访问令牌：\n"
        "  curl -X POST http://<host>:<port>/api/auth/login \\\n"
        '    -H "Content-Type: application/json" \\\n'
        f'    -d \'{{"init_token": "{token[:4]}…"}}\'\n'
        "\n"
        "未使用前，重启服务不会改变这个值；兑换后文件会被删除，磁盘上不留凭据。\n"
        "如果登录返回 401，说明它已被用过：执行 soapbot token --reset 并重启服务。",
        file=sys.stderr,
    )
    return 0


def _run_doctor(args) -> int:
    """Print the deployment posture report.

    Exit code is 0 unless ``--strict`` is given and something failed at high or
    critical severity. Defaulting to 0 keeps ``doctor`` usable as a "show me my
    posture" command (which people run while fixing things) without making the
    deploy gate the same command — those want different ergonomics, so they get
    different flags rather than one behaviour that is wrong for one of them.
    """
    import json

    from soapbot.config import settings
    from soapbot.security.posture import run_posture_checks

    # Build a *real* plugin manager so the isolation check inspects the actual
    # configuration rather than guessing. Reporting "unknown" for the single most
    # important control would make the whole report untrustworthy — and this check
    # exists precisely because the previous isolation layer was a module nobody
    # called.
    manager = None
    try:
        from soapbot.core.builder import build_plugin_manager

        manager = build_plugin_manager(
            settings.data_dir / "plugins", allow_untrusted=False
        )
    except Exception:
        manager = None

    # Inspect the key file the process actually uses. With the recommended
    # SOAPBOT_MASTER_KEY_FILE deployment, the key lives at the mounted path, not at
    # data/secret.key — checking the wrong path reported "key file not found" and,
    # worse, left the real file's permissions unexamined.
    key_path = settings.master_key_file or (settings.data_dir / "secret.key")

    report = run_posture_checks(
        plugin_manager=manager,
        plugin_dir=settings.data_dir / "plugins",
        key_path=key_path,
        data_dir=settings.data_dir,
        bind_host=args.host or settings.host,
        providers_file=settings.providers_file,
        # Named explicitly: "saved in the panel but gone after restart" is almost always
        # this directory being read-only or not the one the process reads.
        config_dir=settings.config_dir,
    )
    if manager is not None and getattr(manager, "supervisor", None) is not None:
        # Nothing was loaded by this probe, so shut the supervisor down cleanly.
        # Failure here is not worth reporting: the probe already produced its verdict
        # and a stuck supervisor during exit must not turn a passing doctor into a
        # traceback.
        import asyncio
        import contextlib

        with contextlib.suppress(Exception):
            # ``asyncio.run`` rather than ``get_event_loop().run_until_complete``:
            # the latter is deprecated when no loop exists and silently creates one,
            # which is why ``doctor`` printed a DeprecationWarning on 3.12+.
            asyncio.run(manager.supervisor.stop_all())

    # Opt-in, because this is the only part of the report that needs the network: a
    # deploy gate that fails when an upstream has a bad afternoon is a gate people
    # disable. ``--probe`` is for the moment someone actually wants the answer.
    probes: list[dict] = []
    if getattr(args, "probe", False):
        import asyncio as _asyncio

        from soapbot.security.posture import probe_providers

        probes = _asyncio.run(probe_providers(settings.providers_file))

    if args.json:
        print(
            json.dumps(
                {
                    "ok": report.ok,
                    "summary": report.summary(),
                    "findings": [f.to_dict() for f in report.findings],
                    "probe": probes,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        import sys as _sys

        _sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        symbols = {
            "pass": "[ok]  ",
            "fail": "[FAIL]",
            "warn": "[warn]",
            "unknown": "[?]   ",
        }
        print(f"soapbot {__version__} — deployment posture\n")
        for f in report.findings:
            print(f"{symbols[str(f.status)]} {f.check}  ({f.severity})")
            print(f"        {f.detail}")
            if f.remediation:
                print(f"        -> {f.remediation}")
        print()
        verdict = "PASS" if report.ok else "FAIL"
        print(f"verdict: {verdict}")
        if not report.ok:
            print("critical/high issues must be fixed before exposing this service.")

        if probes:
            print()
            print("upstream probe (no credentials sent):")
            for item in probes:
                mark = "[ok]  " if item.get("reachable") else "[FAIL]"
                where = "local" if item.get("local") else "remote"
                print(f"{mark} {item.get('id')}  ({where})  {item.get('base_url')}")
                if item.get("status_code") is not None:
                    print(f"        HTTP {item['status_code']}")
                if item.get("error"):
                    print(f"        {item['error']}")

    return 0 if (report.ok or not args.strict) else 2


if __name__ == "__main__":
    sys.exit(main())
