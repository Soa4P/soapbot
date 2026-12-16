"""Static gate for the Tauri desktop shell.

Why a static gate and not a build
---------------------------------
`cargo check` needs the Rust toolchain and a WebView2 SDK; CI runs it in its own job, but
`make check` has to work on a machine that has neither. What is left is the class of
defect that a successful build would not catch anyway, because it is a *policy* mistake
rather than a compile error:

1. **CSP with a wildcard.** `connect-src *` type-checks, builds, and quietly turns the
   shell into a browser that can talk to any origin. The whole reason the shell exists is
   that the panel is local.
2. **A remote resource.** A `<script src="https://…">` or a `frontendDist` pointing at a
   URL means the shell renders code nobody in this repository reviewed.
3. **No single-instance plugin.** Without it, launching twice gives two windows on one
   backend, and the second one's tray icon silently replaces the first.
4. **No health probe.** The shell then shows the webview's connection error, which reads
   as "the app is broken" instead of "the service is not running".
5. **A missing icon.** Tauri fails at bundle time with an error that does not name the
   file, so this reports it in one line instead.
6. **An unguarded spawn.** The shell may own the backend's lifecycle for a bare desktop
   install, but only through `spawn_decision` (probe first) and `taskkill /T` (the
   onefile bootloader forks, so killing the direct child leaves the server holding the
   port). A `Command::new` anywhere else is a second supervisor waiting to race.

Every finding prints the file and the line it relied on. Exit code is non-zero when any
check fails; there is no warning tier, because each of these is a one-line fix.
"""

from __future__ import annotations

import fnmatch
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DESKTOP = ROOT / "desktop"
CONF = DESKTOP / "src-tauri" / "tauri.conf.json"
CARGO = DESKTOP / "src-tauri" / "Cargo.toml"
MAIN_RS = DESKTOP / "src-tauri" / "src" / "main.rs"
UI = DESKTOP / "ui"
ICONS = DESKTOP / "src-tauri" / "icons"

#: The only origin the shell may reach. Kept next to the CSP check so a port change is a
#: one-line edit in two places rather than a silent mismatch.
PANEL_ORIGIN = "http://127.0.0.1:6185"

#: Directives that must never carry a wildcard. `img-src data:` is allowed because the
#: offline page has no images; a `*` anywhere here means the CSP is decorative.
WILDCARD_FORBIDDEN = ("default-src", "connect-src", "script-src", "style-src", "img-src")

REMOTE = re.compile(r"https?://(?!127\.0\.0\.1[:/]|localhost[:/])[a-z0-9.-]+", re.I)

#: The updater's manifest endpoint is the one remote URL the shell is designed to fetch:
#: it is read by Rust (not the webview, which the CSP still pins to the panel), it carries
#: no code, and every artifact it names is verified against the pinned minisign key before
#: install. It is still pinned to this repository's releases rather than left open, so a
#: config edit that points the channel somewhere else is a finding, not a preference.
UPDATER_HOST = "github.com"
UPDATER_PATH = "/Soa4P/soapbot/releases/"

#: Capability files, if any. Tauri grants *nothing* without one — there is no fallback
#: to `core:default` — so a file is required, and it must list every window the shell can
#: open: a capability is matched to a window by its label, and a window nobody remembered
#: to list is a window whose `event.listen` is denied. The file-system and shell plugins
#: are what turn "the webview is sandboxed" into "the webview can read files and run
#: commands", and this shell needs neither — so both the permission and the dependency
#: are checked. Adding the plugin is how a permission first becomes reachable, which is
#: why the dependency matters even before a capability file mentions it.
CAPABILITIES = DESKTOP / "src-tauri" / "capabilities"
FORBIDDEN_PLUGINS = ("tauri-plugin-fs", "tauri-plugin-shell", "tauri-plugin-http")
FORBIDDEN_PERMISSION_PREFIXES = ("shell:", "fs:", "http:")

#: The window the update flow lives in, and the pages that reach it. The main window
#: spends its day on the panel — a remote document with no IPC — so a status line on the
#: shell page is a status line nobody sees: that is how "检查更新" shipped looking broken.
#: The update UI has to be a window of its own, and the shell page needs a visible button.
UPDATER_WINDOW = "updater"
# File names, not paths: `UI` is re-pointed at a temporary copy by the reverse tests, and
# a path bound at import time would keep reading the real tree while a test breaks the
# copy — every reverse case would pass or fail for the wrong reason.
UPDATER_PAGE = "updater.js"
SHELL_PAGE = "index.html"
SHELL_SCRIPT = "main.js"
UPDATE_EVENT = "soapbot://update"

#: A window label as the shell spells it in code: a `const`, or a literal.
_CONST_LABEL = re.compile(r'const\s+([A-Z_]+):\s*&str\s*=\s*"([a-z0-9-]+)"\s*;')
_BUILT_WINDOW = re.compile(
    r'WebviewWindowBuilder::new\(\s*\w+,\s*([A-Za-z_][A-Za-z0-9_]*|"[a-z0-9-]+")\s*,'
)
#: The update page's one subscription: what `listen` resolved to, bound to a name. The
#: event name reaches the call as the page's own constant, not as a literal. The optional
#: `event?.` prefix accepts the pre-shim spelling; today the call goes through
#: `tauri-api.js`, which throws instead of resolving to `undefined` — the guard below is
#: what still matters, because a future shim could regress to a no-op.
_SUBSCRIPTION = re.compile(
    r"const\s+(\w+)\s*=\s*await\s+tauri\.(?:event\?\.)?listen\?\.\(\s*"
    r"(?:UPDATE_EVENT|" + re.escape(UPDATE_EVENT) + r")"
)
#: The backend executable as the shell names it: the Windows arm of `SIDECAR`.
_SIDECAR = re.compile(r'const\s+SIDECAR:\s*&str\s*=\s*if\s+cfg!\(windows\)\s*\{\s*"([^"]+)"')
#: The installer hooks that have to exist.
_HOOK_MACROS = ("NSIS_HOOK_PREINSTALL", "NSIS_HOOK_PREUNINSTALL")


def _macros(hooks: str) -> dict[str, str]:
    """Every `!macro NAME` in the hooks file, by name: the body up to `!macroend`."""
    return dict(re.findall(r"!macro\s+(\w+)\s*(.*?)!macroend", hooks, re.S))


def _updater_conf() -> dict:
    try:
        conf = json.loads(_text(CONF))
    except json.JSONDecodeError:
        return {}
    value = conf.get("plugins", {}).get("updater", {})
    return value if isinstance(value, dict) else {}


def _updater_endpoints() -> list[str]:
    endpoints = _updater_conf().get("endpoints", [])
    return [str(e) for e in endpoints] if isinstance(endpoints, list) else []


def window_labels(conf_text: str, main_text: str) -> set[str]:
    """Every window the shell can have: declared in the config, or built in code.

    Pure, so a reverse test can feed it text. In code the label is a ``const``, so the
    constants are resolved instead of searched for as a literal.
    """
    labels: set[str] = set()
    try:
        conf = json.loads(conf_text)
    except json.JSONDecodeError:
        conf = {}
    declared = conf.get("app", {}).get("windows", []) if isinstance(conf, dict) else []
    for window in declared if isinstance(declared, list) else []:
        if isinstance(window, dict) and isinstance(window.get("label"), str):
            labels.add(window["label"])
    constants = dict(_CONST_LABEL.findall(main_text))
    for name in _BUILT_WINDOW.findall(main_text):
        label = constants.get(name, name.strip('"'))
        if re.fullmatch(r"[a-z0-9-]+", label):
            labels.add(label)
    return labels


def uncovered_windows(labels: set[str], capabilities: list[dict]) -> list[str]:
    """Windows no capability lists. Tauri matches a capability to a window by its label."""
    patterns = [
        str(pattern)
        for payload in capabilities
        for pattern in (payload.get("windows", []) if isinstance(payload, dict) else [])
    ]
    return sorted(
        label
        for label in labels
        if not any(fnmatch.fnmatchcase(label, pattern) for pattern in patterns)
    )


def window_builder_calls_on_caller_thread(source: str) -> list[str]:
    """Calls to the window-creating function that run on the caller's own thread.

    On Windows a webview created on the main thread deadlocks (wry #583, documented on
    ``WebviewWindowBuilder::new``), and every entry point is on that thread — a
    synchronous command, a menu event. Measured 2026-12-13: the window appeared, its page
    never did, and the command never returned. So the function that holds
    ``WebviewWindowBuilder::new`` may only be called from inside a ``spawn_blocking``
    closure; a bare call is what the deadlocked build looked like.
    """
    builder = ""
    current = "<top>"
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("fn "):
            current = stripped[3:].split("(", 1)[0].strip()
        if "WebviewWindowBuilder::new(" in line:
            builder = current
    if not builder:
        return ["<no function creates a window>"]

    offenders: list[str] = []
    # > 0 while the lines being read are inside a `spawn_blocking(` closure. Counted from
    # the call's own opening parenthesis; a string holding an unbalanced parenthesis in
    # this file would make the rule stricter for a few lines, never looser than intended.
    depth = 0
    for number, line in enumerate(source.splitlines(), 1):
        inside_blocking = depth > 0
        if "spawn_blocking(" in line:
            inside_blocking = True
            _, _, tail = line.partition("spawn_blocking(")
            depth = max(0, tail.count("(") - tail.count(")"))
        elif inside_blocking:
            depth = max(0, depth + line.count("(") - line.count(")"))
        called = re.search(rf"(?<![\w>]){re.escape(builder)}\(", line) is not None
        if called and f"fn {builder}(" not in line and not inside_blocking:
            offenders.append(f"line {number}: {line.strip()[:90]}")
    return offenders


def listener_result_is_checked(page: str) -> bool:
    """Whether the update page only trusts a listener it was really handed.

    ``tauri.event?.listen?.(...)`` resolves to ``undefined`` when the event API is absent
    instead of throwing, so a page that marks itself live right after the call neither
    listens nor polls, and sits on its first frame for good. ``listen`` resolves to an
    unlisten function; that, plus a polling branch kept for everything else, is what
    counts. Pure, so a reverse test can feed it text.
    """
    subscription = _SUBSCRIPTION.search(page)
    if subscription is None:
        return False
    guarded = f"live = typeof {subscription.group(1)} === 'function'" in page
    _, sep, fallback = page.partition("if (!live) {")
    polls = bool(sep) and "setInterval(" in fallback and "update_status" in fallback
    return guarded and polls


def _installer_hooks_path(conf_text: str) -> str:
    """``bundle.windows.nsis.installerHooks``, as written: relative to tauri.conf.json."""
    try:
        conf = json.loads(conf_text)
    except json.JSONDecodeError:
        return ""
    nsis = conf.get("bundle", {}).get("windows", {}).get("nsis", {})
    value = nsis.get("installerHooks", "") if isinstance(nsis, dict) else ""
    return value if isinstance(value, str) else ""


def installer_hook_problems(conf_text: str, hooks: str | None, sidecar: str) -> list[str]:
    """What is wrong with the installer hooks that end the shell's backend; empty is fine.

    ``hooks`` is the text of the file ``bundle.windows.nsis.installerHooks`` names, or
    ``None`` when there is no such file. Each hook has to ask about the shell with the
    stock question and then end whatever holds the backend's executable: a Restart Manager
    session with the file registered, which reaches every process holding that one file —
    the onefile sidecar's bootloader and its interpreter both map it — and nothing else,
    where ending by image name would also reach another installation's backend. Pure, so a
    reverse test can feed it text.
    """
    problems: list[str] = []
    if not _installer_hooks_path(conf_text):
        problems.append("tauri.conf.json 没有 bundle.windows.nsis.installerHooks")
    elif hooks is None:
        problems.append("installerHooks 指向的文件不存在")
    macros = _macros(hooks or "")
    enders = [
        name
        for name, body in macros.items()
        if "RestartManager_RegisterFile" in body and "RmShutdown" in body
    ]
    asked = 'CheckIfAppIsRunning "$INSTDIR\\${MAINBINARYNAME}.exe"'
    ends = rf'!insertmacro\s+({"|".join(map(re.escape, enders))})\s+"\$INSTDIR\\binaries\\{re.escape(sidecar)}"'
    for name in _HOOK_MACROS:
        body = macros.get(name, "")
        if not body:
            problems.append(f"钩子文件没有 !macro {name}")
            continue
        question = re.search(re.escape(asked), body)
        ending = re.search(ends, body) if enders else None
        if question is None or (ending is not None and question.start() > ending.start()):
            problems.append(f"{name} 必须先用原版提示问主程序，再结束后端")
        if ending is None:
            problems.append(f"{name} 没有用 Restart Manager 结束 $INSTDIR\\binaries\\{sidecar}")
    return problems


def _capability_payloads() -> tuple[list[dict], list[Path], str]:
    """Parsed capability files: ``(payloads, files, error)``.

    ``error`` names the first file that is not JSON, so each check can report it once
    instead of every check parsing — and every check inventing its own failure text.
    """
    files = sorted(CAPABILITIES.glob("*.json")) if CAPABILITIES.is_dir() else []
    payloads: list[dict] = []
    for path in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError:
            return payloads, files, f"{_rel(path)} 不是合法 JSON"
        payloads.append(payload if isinstance(payload, dict) else {})
    return payloads, files, ""


@dataclass
class Finding:
    ok: bool
    code: str
    detail: str
    evidence: str = ""


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig") if path.is_file() else ""


def _line_of(text: str, needle: str) -> str:
    for number, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return f"line {number}: {line.strip()[:110]}"
    return f"missing {needle!r}"


def _rel(path: Path) -> str:
    """Path relative to the repo, or absolute when it is outside it.

    ``tests/test_desktop_config.py`` points these constants at a temporary copy, and a
    bare ``relative_to`` raises there — a checker that crashes on its own fixture is not
    a checker.
    """
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def check_conf_exists() -> Finding:
    if not CONF.is_file():
        return Finding(False, "conf.missing", f"{_rel(CONF)} 不存在")
    try:
        json.loads(_text(CONF))
    except json.JSONDecodeError as exc:
        return Finding(False, "conf.json", f"tauri.conf.json 不是合法 JSON：{exc}")
    return Finding(True, "conf.exists", "tauri.conf.json 存在且可解析")


def _csp() -> str:
    try:
        conf = json.loads(_text(CONF))
    except json.JSONDecodeError:
        return ""
    return str(conf.get("app", {}).get("security", {}).get("csp", ""))


def check_csp() -> list[Finding]:
    csp = _csp()
    if not csp:
        return [Finding(False, "csp.missing", "app.security.csp 为空，等于没有策略")]

    findings: list[Finding] = []
    for directive in WILDCARD_FORBIDDEN:
        match = re.search(rf"{directive}\s+([^;]+)", csp)
        if not match:
            findings.append(
                Finding(
                    False, "csp.directive", f"CSP 缺少 {directive}", _line_of(_text(CONF), "csp")
                )
            )
            continue
        values = match.group(1).split()
        # `'self'` is fine. A bare `*` or a scheme wildcard (`https:`) is not: both make the
        # directive allow every origin. `data:` stays out of this wildcard check because it
        # is legitimate in img-src; script-src is checked for it separately below.
        bad = [v for v in values if v == "*" or (v.endswith(":") and not v.startswith("data:"))]
        findings.append(
            Finding(
                not bad,
                "csp.wildcard",
                f"{directive} 不得通配" if bad else f"{directive} 无通配",
                f"{directive} {' '.join(values)}",
            )
        )

    script = re.search(r"script-src\s+([^;]+)", csp)
    script_values = script.group(1).split() if script else []
    # `data:` and `blob:` stay honoured in script-src even when a nonce is present
    # (CSP Level 3), so a nonce gives zero protection there (CVE-2026-95626 class).
    # `data:` is only acceptable in img-src, never for executable script.
    script_schemes = [v for v in script_values if v.lower() in ("data:", "blob:")]
    findings.append(
        Finding(
            not script_schemes,
            "csp.script-scheme",
            "script-src 不得包含 data:/blob:" if script_schemes else "script-src 不含 data:/blob:",
            f"script-src {' '.join(script_values) or '(absent)'}",
        )
    )

    connect = re.search(r"connect-src\s+([^;]+)", csp)
    allowed = connect.group(1).split() if connect else []
    findings.append(
        Finding(
            PANEL_ORIGIN in allowed,
            "csp.connect",
            f"connect-src 必须精确包含 {PANEL_ORIGIN}",
            f"connect-src {' '.join(allowed) or '(absent)'}",
        )
    )
    findings.append(
        Finding(
            "frame-ancestors 'none'" in csp,
            "csp.frame",
            "CSP 必须禁止被嵌入（frame-ancestors 'none'）",
            _line_of(_text(CONF), "frame-ancestors"),
        )
    )
    return findings


def check_no_remote() -> Finding:
    """No remote origin anywhere in the shell's own assets or config.

    ``$schema`` is exempt: it is an editor hint that no runtime ever fetches, and
    flagging it would make the only finding on a correct config a false positive — which
    is how a gate gets ignored.
    """
    hits: list[str] = []
    # The updater endpoints are the documented exception (see UPDATER_HOST) and carry
    # their own pinning check in `check_updater`. Exempting the exact configured strings
    # rather than the `plugins` key keeps the rest of that object scanned.
    exempt = set(_updater_endpoints())
    for path in [CONF, *(sorted(UI.glob("*")) if UI.is_dir() else [])]:
        if not path.is_file():
            continue
        for number, line in enumerate(_text(path).splitlines(), 1):
            if '"$schema"' in line:
                continue
            if any(url in line for url in exempt):
                continue
            if REMOTE.search(line):
                hits.append(f"{_rel(path)}:{number} {line.strip()[:90]}")
    return Finding(
        not hits,
        "remote.assets",
        "桌面壳不得加载远程资源" if hits else "桌面壳只引用本机资源",
        "; ".join(hits) if hits else f"{CONF.name} 与 {UI.name}/ 无远程域名",
    )


def check_updater() -> list[Finding]:
    """The update channel must be pinned, signed, and reachable by a person.

    Ways this can be quietly wrong, all of which compile:

    - **No pubkey.** Tauri treats an empty/missing key as "no updater", so the entry
      point would silently do nothing — a channel that looks configured and never updates.
    - **An endpoint that is not this repository's releases.** A typo in the owner or a
      copy-pasted template URL means the shell either 404s forever or trusts a manifest
      from somewhere else. The signature still protects the bytes, but pointing at the
      wrong source should be a red gate, not something noticed on release day.
    - **Plain http.** The manifest carries the download URL and the signature; fetching it
      over http lets anyone rewrite both. Tauri refuses it at runtime; this catches it
      before a user does.
    - **Plugin not registered / no signing dependency.** Config-only wiring means the
      menu item exists and `cargo check` passes, while `check()` is never called.
    - **No surface, and no button.** Found the hard way (2026-12-13). The status was a
      line on the shell page and the only entry was a tray item. This gate used to check
      that the event name appeared on both sides — and passed — while in real use the
      main window sat on the panel, a remote page with no listener, so the item did
      something invisible or nothing at all. Both checks are structural now: the update
      UI is a window of its own, listed in a capability, with a page that listens; and
      the shell page carries a visible button.
    - **No signed version.** Only the package is signed, not the manifest. Without
      ``requireSignedVersion`` a rewritten manifest can pair a newer version number with
      an older, validly signed package — a downgrade that verifies.
    - **No timeouts.** The plugin sets none, so a connection that is accepted and then
      goes quiet leaves the window on "正在检查更新…" for good.
    - **A running backend under the installer.** In a self-hosted install the shell owns
      the backend, and the installer overwrites its executable in place. It has to be
      stopped in ``on_before_exit``, or the install stops on an error dialog halfway.
    - **A page that trusts a listener it was never handed.** Found in self-review of the
      fix above. ``tauri.event?.listen?.()`` yields ``undefined`` when the event API is
      absent instead of throwing, so ``live = true`` right after it means the page neither
      listens nor polls, and shows its first frame for good.
    - **An installer that does not end the backend.** The same defect as above by the two
      ways in that have no ``on_before_exit``: a reinstall by hand, and an update started
      by a shell older than that fix. The stock installer asks only the main executable to
      close, so it stops on the running backend.
    """
    conf = _updater_conf()
    imports = _text(CARGO)
    main = _text(MAIN_RS)
    conf_text = _text(CONF)
    page = _text(UI / UPDATER_PAGE)
    shell_page = _text(UI / SHELL_PAGE)
    shell_script = _text(UI / SHELL_SCRIPT)

    pubkey = str(conf.get("pubkey", "")).strip()
    key_ok = len(pubkey) >= 100 and "<" not in pubkey
    endpoints = _updater_endpoints()
    pins_ok = bool(endpoints) and all(
        url.startswith("https://")
        and UPDATER_HOST in url
        and UPDATER_PATH in url
        and url.endswith("latest.json")
        for url in endpoints
    )

    capabilities, _, _ = _capability_payloads()
    window_listed = UPDATER_WINDOW not in uncovered_windows(
        window_labels(conf_text, main), capabilities
    )
    surface_ok = (
        f'const UPDATER_WINDOW: &str = "{UPDATER_WINDOW}"' in main
        and "WebviewWindowBuilder::new(" in main
        and window_listed
        and UPDATE_EVENT in main
        and UPDATE_EVENT in page
        and "update_status" in page
    )
    entry_ok = 'id="check-update"' in shell_page and "open_updater" in shell_script
    timeouts_ok = ".timeout(" in main and ".connect_timeout(" in main and ".read_timeout(" in main
    released_ok = "on_before_exit(move || stop_owned_backend(" in main
    fallback_ok = listener_result_is_checked(page)
    on_caller_thread = window_builder_calls_on_caller_thread(main)
    named = _installer_hooks_path(conf_text)
    hook_file = CONF.parent / named if named else None
    sidecar = _SIDECAR.search(main)
    hook_problems = installer_hook_problems(
        conf_text,
        hook_file.read_text(encoding="utf-8") if hook_file and hook_file.is_file() else None,
        sidecar.group(1) if sidecar else "<SIDECAR not found>",
    )

    return [
        Finding(
            key_ok,
            "updater.pubkey",
            "updater 必须配置真实公钥（缺省/占位符等于更新通道关闭）",
            _line_of(conf_text, '"pubkey"') if not key_ok else f"pubkey {len(pubkey)} 字符",
        ),
        Finding(
            pins_ok,
            "updater.endpoint",
            f"updater 端点必须是 https://{UPDATER_HOST}{UPDATER_PATH}…/latest.json",
            ", ".join(endpoints) or "endpoints 为空",
        ),
        Finding(
            "tauri-plugin-updater" in imports,
            "updater.dependency",
            "Cargo.toml 必须声明 tauri-plugin-updater",
            _line_of(imports, "tauri-plugin-updater"),
        ),
        Finding(
            "tauri_plugin_updater::Builder" in main,
            "updater.register",
            "main.rs 必须注册 updater 插件（否则更新入口调用不到任何东西）",
            _line_of(main, "tauri_plugin_updater"),
        ),
        Finding(
            surface_ok,
            "updater.surface",
            "更新界面必须是独立窗口：主窗口停在面板上时没有壳页面的监听者，"
            "状态行画在那里等于没画；窗口还必须列入 capability、有页面监听状态事件",
            _line_of(page, UPDATE_EVENT)
            if not surface_ok
            else f"窗口 {UPDATER_WINDOW}，页面 {UPDATER_PAGE}",
        ),
        Finding(
            entry_ok,
            "updater.entry",
            "壳页面必须有可见的「检查更新」按钮并接到 open_updater——托盘图标不是一个按钮",
            _line_of(shell_page, "check-update")
            if 'id="check-update"' not in shell_page
            else _line_of(shell_script, "open_updater"),
        ),
        Finding(
            conf.get("requireSignedVersion") is True,
            "updater.signed_version",
            "updater 必须开启 requireSignedVersion：清单本身不签名，"
            "否则「新版本号 + 旧包的合法签名」能通过校验",
            _line_of(conf_text, "requireSignedVersion"),
        ),
        Finding(
            timeouts_ok,
            "updater.timeouts",
            "检查与下载必须设超时（插件默认永不超时），否则网络一卡就永远停在「正在检查更新…」",
            _line_of(main, ".read_timeout(READ_TIMEOUT)"),
        ),
        Finding(
            released_ok,
            "updater.backend_release",
            "安装器启动前必须在 on_before_exit 里停掉壳自己拉起的后端："
            "运行中的 exe 无法被覆盖，安装会停在报错框",
            _line_of(main, ".on_before_exit(move ||"),
        ),
        Finding(
            not on_caller_thread,
            "updater.window_thread",
            "创建更新窗口的函数只能在 spawn_blocking 闭包里调用：Windows 上在主线程"
            "（同步命令、菜单事件）创建 webview 会死锁——窗口出现、页面永远空白",
            on_caller_thread[0] if on_caller_thread else _line_of(main, "spawn_blocking(move ||"),
        ),
        Finding(
            fallback_ok,
            "updater.fallback",
            "更新页面只有在 listen 真的交回订阅时才算「在听」，否则必须轮询："
            "事件 API 缺失时可选链不报错，页面会既不监听也不轮询",
            _line_of(page, "live = ") if not fallback_ok else "监听不可用时轮询 update_status",
        ),
        Finding(
            not hook_problems,
            "updater.installer_hooks",
            "安装器的 PREINSTALL / PREUNINSTALL 钩子必须结束壳的后端（按文件登记的 Restart Manager "
            "会话，覆盖引导进程和解释器，不波及别的安装）：安装器只请主程序退出，而运行中的后端 exe "
            "无法被覆盖；手动重装和旧壳发起的更新没有 on_before_exit 这一步",
            "; ".join(hook_problems) if hook_problems else f"钩子 {named}",
        ),
    ]


def check_single_instance() -> list[Finding]:
    cargo = _text(CARGO)
    main = _text(MAIN_RS)
    return [
        Finding(
            "tauri-plugin-single-instance" in cargo,
            "single.dependency",
            "Cargo.toml 必须声明 tauri-plugin-single-instance",
            _line_of(cargo, "single-instance"),
        ),
        Finding(
            "tauri_plugin_single_instance::init" in main,
            "single.register",
            "main.rs 必须注册单实例插件",
            _line_of(main, "single_instance"),
        ),
    ]


def check_probe() -> Finding:
    main_js = _text(UI / "main.js")
    has_probe = "/api/health" in main_js and "AbortController" in main_js
    return Finding(
        has_probe,
        "probe.health",
        "壳页面必须探测 /api/health 并带超时" if has_probe else "缺少健康探测或超时",
        _line_of(main_js, "/api/health") if has_probe else "ui/main.js 未探测",
    )


#: `Command::new` is allowed only inside these two functions. Anywhere else is a spawn
#: path nobody reviews, which is how the original "no spawn at all" rule came to exist.
_SPAWN_FUNCTIONS = ("start_sidecar", "stop_backend")


def _spawn_calls_outside_allowed(source: str) -> list[str]:
    """`Command::new` sites, tagged with the function that encloses them.

    Line-based on purpose: a real parser would be a dependency for one file this small,
    and the approximation's failure mode is a false positive that adding the call to the
    allowed pair fixes.
    """
    offenders: list[str] = []
    current = "<top>"
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("fn "):
            current = stripped[3:].split("(", 1)[0].strip()
        if "Command::new" in line and current not in _SPAWN_FUNCTIONS:
            offenders.append(f"{current}: {stripped[:48]}")
    return offenders


def check_no_spawn() -> Finding:
    """The shell may start the backend, but only as a guarded sidecar.

    The old rule banned `Command::new` outright. That was right for a supervised install
    — the scheduled task or systemd unit already owns the process, and a second backend
    either fails to bind or wins the race and leaves the supervised copy unreachable —
    and wrong for the desktop bundle, where nothing else would ever start it.

    Removing the ban would let the race back in; keeping it would force the spawn through
    an unreviewed path. So the rule now constrains the *shape* of the lifecycle: a pure
    `spawn_decision` decides from "is the port open" and "is the binary there", spawning
    and killing live only in their two functions, the Windows kill uses `taskkill /T`
    because the onefile bootloader forks, and running the source tree stays forbidden.
    """
    main = _text(MAIN_RS)
    problems = sidecar_rule_problems(main)
    return Finding(
        not problems,
        "shell.sidecar-guarded",
        "；".join(problems) if problems else "先探测、只在受控函数内启动、退出杀进程树",
        _line_of(main, "fn spawn_decision")
        if "fn spawn_decision" in main
        else "main.rs 未找到 spawn_decision",
    )


def sidecar_rule_problems(source: str) -> list[str]:
    """Pure rule body, so a reverse test can feed it a bad shell without a temp file."""
    problems: list[str] = []

    if "fn spawn_decision" not in source:
        problems.append("缺少探测优先的 spawn_decision")
    if "SpawnDecision::AlreadyRunning" not in source:
        problems.append("没有「端口已监听则不启动」分支")
    if "python -m soapbot" in source:
        problems.append("不得直接运行源码树")
    if "taskkill" not in source:
        problems.append("Windows 需用 taskkill /T 关闭进程树")

    stray = _spawn_calls_outside_allowed(source)
    if stray:
        problems.append("Command::new 出现在未受控函数 " + "; ".join(stray))
    return problems


def check_icons() -> Finding:
    try:
        conf = json.loads(_text(CONF))
    except json.JSONDecodeError:
        return Finding(False, "icons.conf", "读不到 bundle.icon")
    listed = conf.get("bundle", {}).get("icon", [])
    missing = [name for name in listed if not (DESKTOP / "src-tauri" / name).is_file()]
    return Finding(
        bool(listed) and not missing,
        "icons.present",
        "bundle.icon 列出的图标必须存在" if missing else "图标齐备",
        f"缺少 {missing}" if missing else f"{len(listed)} 个图标",
    )


def check_capabilities() -> Finding:
    """Exactly one core permission, no shell/file-system/http plugin, no widening.

    Tauri's capability model is the whole boundary between the webview and the system:
    a page that cannot reach a plugin cannot call it, however the frontend is written.
    This shell loads only its own bundled assets and talks to the panel over HTTP, so
    none of the three plugins has a caller — their presence would be a permission no
    feature needs, which is the kind that gets widened later "just to fix a bug".

    **No file is not the safe default.** Tauri 2 grants *nothing* without a capability
    file; it does not fall back to ``core:default``. This gate used to treat a missing
    directory as "only the default core set", and that is exactly how the shell shipped
    with ``event.listen`` denied: ``init()`` rejected on the first ``listen`` and never
    reached the boot probe, so the window sat on "正在检查本机服务…" with a healthy
    backend behind it (found 2026-12-12). The permission is now required, and every
    permission must be ``core:event:*`` — the one capability the page actually uses.
    """
    cargo = _text(CARGO)
    banned_plugins = [name for name in FORBIDDEN_PLUGINS if name in cargo]
    if banned_plugins:
        return Finding(
            False,
            "capabilities.no_shell_fs",
            "外壳不使用 shell/fs/http 插件；权限一旦可达就会被前端代码使用",
            f"Cargo.toml 依赖 {banned_plugins}",
        )

    payloads, files, parse_error = _capability_payloads()
    if not files:
        return Finding(
            False,
            "capabilities.missing",
            "没有 capability 文件：Tauri 2 不会默认授予 core 权限，页面里的 event.listen "
            "被拒后 init() 中断，壳会永远停在「正在检查本机服务…」",
            "desktop/src-tauri/capabilities/",
        )
    if parse_error:
        return Finding(False, "capabilities.parse", parse_error, "")

    allowed_prefixes = ("core:event:",)
    grants_event = False
    for payload, path in zip(payloads, files, strict=True):
        permissions = payload.get("permissions", [])
        for permission in permissions if isinstance(permissions, list) else []:
            name = str(permission)
            hit = next(
                (prefix for prefix in FORBIDDEN_PERMISSION_PREFIXES if name.startswith(prefix)),
                None,
            )
            if hit:
                return Finding(
                    False,
                    "capabilities.no_shell_fs",
                    f"capability 授权了 {hit}（外壳无需文件/命令/网络插件）",
                    f"{_rel(path)}: {name}",
                )
            if name.startswith(allowed_prefixes):
                grants_event = True
                continue
            return Finding(
                False,
                "capabilities.widened",
                "capability 只应授予 core:event:*（页面只用事件）；新增权限需要在审核里解释用途",
                f"{_rel(path)}: {name}",
            )

    if not grants_event:
        return Finding(
            False,
            "capabilities.event",
            "capability 没有授予 core:event —— 托盘事件（复制命令/更新状态）无法到达页面",
            ", ".join(_rel(path) for path in files),
        )

    missing = uncovered_windows(window_labels(_text(CONF), _text(MAIN_RS)), payloads)
    if missing:
        return Finding(
            False,
            "capabilities.windows",
            f"capability 没有列出窗口 {missing}：Tauri 按窗口标签匹配 capability，"
            "没列出的窗口拿不到任何 core 权限",
            "已列出：" + ", ".join(sorted({w for p in payloads for w in p.get("windows", [])})),
        )

    return Finding(
        True,
        "capabilities.minimal",
        "能力面只有 core:event（页面唯一的 IPC 需求）",
        f"{len(files)} 个 capability 文件，无 shell:/fs:/http: 授权",
    )


#: Commands the webview may invoke. App commands registered through ``generate_handler!``
#: do not go through the capability system: for a *local* page (the shell's own bundled
#: assets) they are all callable, which is why the registration itself is the review
#: point. A *remote* page is different — Tauri refuses app commands from any origin that
#: has no ``remote`` capability (``tauri`` 2.13, ``webview/mod.rs``), and this shell
#: declares none — so the panel, which is served over HTTP, cannot reach any of these
#: however it is scripted. That separation is what keeps ``update_install`` acceptable:
#: only the bundled pages can ask for an executable download.
#:
#: ``update_install`` is the one command with a consequence, and it is still two clicks
#: from a resting state: an entry that opens the window, then its button.
IPC_COMMANDS = frozenset(
    {
        "panel_url",
        "restart_hint",
        "probe_panel",
        "open_updater",
        "update_status",
        "update_check",
        "update_install",
        "update_cancel",
    }
)


def check_ipc_surface() -> Finding:
    """The app-command surface is an allowlist, not "whatever main.rs registered".

    App commands never pass through the capability system, so the review has to happen
    at the only place that sees them all: the registration itself. Two other properties
    are checked next to it — see :func:`check_ipc_windows` (which window may call which
    command) and :func:`check_global_tauri` (whether the whole API is on ``window``).
    """
    main = _text(MAIN_RS)
    match = re.search(r"generate_handler!\[(.*?)\]", main, re.S)
    if match is None:
        return Finding(False, "ipc.handler", "找不到 generate_handler! 注册表")
    registered = {
        token.strip().rstrip(",") for token in match.group(1).split() if token.strip().rstrip(",")
    }
    unknown = sorted(registered - IPC_COMMANDS)
    return Finding(
        not unknown,
        "ipc.surface",
        (
            f"新增 IPC 命令需要评审：{unknown}（app command 不经 capability 系统，"
            "任何能触到 IPC 的脚本都可调用）"
            if unknown
            else "IPC 命令面与允许清单一致"
        ),
        "注册：" + ", ".join(sorted(registered)),
    )


def check_ipc_windows() -> Finding:
    """Every command must name the window it serves, as its first statement.

    A capability file does not gate an app command: once a page is loaded in one of our
    windows it can invoke all of them. Naming the caller is the only identity available,
    so each command starts with ``require_window(&window, &[...])``. The check is
    deliberately narrow — the guard has to be at the top, where a future edit is forced
    to see it, not buried in a branch.
    """
    main = _text(MAIN_RS)
    match = re.search(r"generate_handler!\[(.*?)\]", main, re.S)
    if match is None:
        return Finding(False, "ipc.windows", "找不到 generate_handler! 注册表")
    registered = sorted(
        token.strip().rstrip(",") for token in match.group(1).split() if token.strip().rstrip(",")
    )
    unguarded: list[str] = []
    for name in registered:
        found = re.search(rf"fn\s+{re.escape(name)}\s*\(", main)
        opening = main[found.end() : found.end() + 320] if found else ""
        if "require_window(&window" not in opening:
            unguarded.append(name)
    helper = "fn window_allowed(" in main and "fn require_window(" in main
    ok = not unguarded and helper
    if not helper:
        unguarded.append("缺少 window_allowed/require_window 辅助函数")
    return Finding(
        ok,
        "ipc.windows",
        (f"命令没有声明调用窗口：{unguarded}" if not ok else "每个 IPC 命令都限定了调用窗口"),
        "注册：" + ", ".join(registered),
    )


def check_global_tauri() -> Finding:
    """The IPC API must not be reachable through a global object.

    ``withGlobalTauri`` puts every command on ``window.__TAURI__`` for any script in the
    webview. The pages need exactly two calls, so they load ``ui/tauri-api.js`` — a shim
    over ``__TAURI_INTERNALS__`` that exposes only ``invoke`` and ``listen``. Turning the
    global back on would silently restore the wider surface, and loading the page script
    before the shim would leave it without either.
    """
    try:
        conf = json.loads(_text(CONF))
    except json.JSONDecodeError:
        return Finding(False, "ipc.global_api", "tauri.conf.json 不是合法 JSON")
    enabled = conf.get("app", {}).get("withGlobalTauri", False)
    if enabled is not False:
        return Finding(
            False,
            "ipc.global_api",
            "app.withGlobalTauri 必须为 false；页面用 ui/tauri-api.js 的窄接口",
            _line_of(_text(CONF), "withGlobalTauri"),
        )
    problems: list[str] = []
    for page, own in (("index.html", "main.js"), ("updater.html", "updater.js")):
        text = _text(UI / page)
        shim_at = text.find('src="tauri-api.js"')
        own_at = text.find(f'src="{own}"')
        if shim_at < 0:
            problems.append(f"{page} 没有加载 tauri-api.js")
        elif own_at < 0 or shim_at > own_at:
            problems.append(f"{page} 必须在 {own} 之前加载 tauri-api.js")
    return Finding(
        not problems,
        "ipc.global_api",
        "；".join(problems) if problems else "withGlobalTauri 关闭，页面只走窄接口",
        "tauri-api.js 只暴露 invoke/listen",
    )


def check_remote_ipc_origins() -> Finding:
    """No remote origin may call app commands.

    Tauri 1 spelled this ``dangerousRemoteDomainIpcAccess``; Tauri 2 moves it into a
    capability with a ``remote`` block. Either shape would matter here: the panel is a
    document served over HTTP, so a wildcard would hand it ``update_install``.
    """
    problems: list[str] = []
    if "dangerousRemoteDomainIpcAccess" in _text(CONF):
        problems.append("tauri.conf.json 出现 dangerousRemoteDomainIpcAccess")
    payloads, files, error = _capability_payloads()
    if error:
        problems.append(error)
    for payload, path in zip(payloads, files, strict=False):
        if "remote" in payload or "urls" in payload:
            problems.append(f"{_rel(path)} 含 remote/urls（远程 origin 授权）")
    return Finding(
        not problems,
        "ipc.remote_origins",
        "；".join(problems) if problems else "没有远程 IPC 授权（只有本地窗口）",
        "capabilities：" + ", ".join(sorted({w for p in payloads for w in p.get("windows", [])})),
    )


def check_tray() -> Finding:
    main = _text(MAIN_RS)
    ok = "TrayIconBuilder" in main and "tray-icon" in _text(CARGO)
    return Finding(
        ok,
        "tray.registered",
        "托盘需要 Cargo feature 与 TrayIconBuilder 同时存在",
        _line_of(main, "TrayIconBuilder"),
    )


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    findings: list[Finding] = [check_conf_exists()]
    findings.extend(check_csp())
    findings.append(check_no_remote())
    findings.extend(check_updater())
    findings.extend(check_single_instance())
    findings.append(check_probe())
    findings.append(check_no_spawn())
    findings.append(check_icons())
    findings.append(check_tray())
    findings.append(check_capabilities())
    findings.append(check_ipc_surface())
    findings.append(check_ipc_windows())
    findings.append(check_global_tauri())
    findings.append(check_remote_ipc_origins())

    failed = [f for f in findings if not f.ok]
    for finding in findings:
        mark = "ok  " if finding.ok else "FAIL"
        print(f"[{mark}] {finding.code}: {finding.detail}")
        if finding.evidence:
            print(f"        {finding.evidence}")

    print(f"\n{len(findings) - len(failed)}/{len(findings)} 项通过")
    if failed:
        print("桌面壳门禁不合格。")
        return 1
    print("桌面壳门禁通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
