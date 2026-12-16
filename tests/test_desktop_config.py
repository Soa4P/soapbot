"""The desktop gate has to fail on the mistakes it claims to catch.

A static checker that only ever prints "ok" is indistinguishable from one that checks
nothing, and this repository has already shipped that mistake once (a gate whose needle
was absent from every file it scanned). So each rule is exercised twice: once against the
real configuration, and once against a deliberately broken copy.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_desktop  # noqa: E402

#: Build outputs that must not be copied. `target/` is hundreds of megabytes of Rust
#: objects and `binaries/` holds the frozen 48 MB sidecar; copying them per test filled
#: the temporary directory after ten fixture setups and produced `OSError: could not
#: create numbered dir`. None of the checks read either path. `.mimosa/` is the security
#: hook's per-session state: on Windows it holds files whose copies fail with
#: `WinError 3`, which turned every test in this module into a fixture error.
_SHELL_SKIP = shutil.ignore_patterns(
    "target", "binaries", "dist", "node_modules", ".mimosa"
)


@pytest.fixture()
def shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of the real shell, so a test can break one file without touching the repo."""
    target = tmp_path / "desktop"
    shutil.copytree(ROOT / "desktop", target, ignore=_SHELL_SKIP)
    monkeypatch.setattr(check_desktop, "DESKTOP", target)
    monkeypatch.setattr(check_desktop, "CONF", target / "src-tauri" / "tauri.conf.json")
    monkeypatch.setattr(check_desktop, "CARGO", target / "src-tauri" / "Cargo.toml")
    monkeypatch.setattr(check_desktop, "MAIN_RS", target / "src-tauri" / "src" / "main.rs")
    monkeypatch.setattr(check_desktop, "UI", target / "ui")
    monkeypatch.setattr(check_desktop, "CAPABILITIES", target / "src-tauri" / "capabilities")
    return target


def _rewrite_conf(shell: Path, mutate) -> None:
    path = shell / "src-tauri" / "tauri.conf.json"
    conf = json.loads(path.read_text(encoding="utf-8"))
    mutate(conf)
    path.write_text(json.dumps(conf, ensure_ascii=False, indent=2), encoding="utf-8")


def test_repository_shell_passes() -> None:
    """The checked-in configuration must satisfy every rule."""
    assert check_desktop.main([]) == 0


def test_wildcard_connect_src_is_rejected(shell: Path) -> None:
    _rewrite_conf(
        shell,
        lambda conf: conf["app"]["security"].__setitem__(
            "csp", conf["app"]["security"]["csp"].replace(
                "connect-src http://127.0.0.1:6185", "connect-src *"
            )
        ),
    )

    findings = check_desktop.check_csp()

    assert any(not f.ok and f.code == "csp.wildcard" for f in findings)
    assert any(not f.ok and f.code == "csp.connect" for f in findings)


def test_missing_csp_is_rejected(shell: Path) -> None:
    _rewrite_conf(shell, lambda conf: conf["app"]["security"].__setitem__("csp", ""))

    findings = check_desktop.check_csp()

    assert [f.code for f in findings] == ["csp.missing"]


@pytest.mark.parametrize("scheme", ["data:", "blob:"])
def test_script_src_scheme_sources_are_rejected(shell: Path, scheme: str) -> None:
    """`script-src data:` / `blob:` execute script regardless of a nonce (CVE-2026-95626)."""
    _rewrite_conf(
        shell,
        lambda conf: conf["app"]["security"].__setitem__(
            "csp",
            conf["app"]["security"]["csp"].replace(
                "script-src 'self'", f"script-src 'self' {scheme}"
            ),
        ),
    )

    findings = check_desktop.check_csp()

    assert any(not f.ok and f.code == "csp.script-scheme" for f in findings)


def test_remote_script_is_rejected(shell: Path) -> None:
    page = shell / "ui" / "index.html"
    page.write_text(
        page.read_text(encoding="utf-8").replace(
            "</body>", '<script src="https://cdn.example.com/x.js"></script></body>'
        ),
        encoding="utf-8",
    )

    finding = check_desktop.check_no_remote()

    assert not finding.ok
    assert "cdn.example.com" in finding.evidence


def test_schema_url_is_not_treated_as_a_remote_asset(shell: Path) -> None:
    """`$schema` is an editor hint; flagging it makes a correct config look broken."""
    finding = check_desktop.check_no_remote()

    assert finding.ok, finding.evidence


def test_missing_single_instance_plugin_is_rejected(shell: Path) -> None:
    cargo = shell / "src-tauri" / "Cargo.toml"
    cargo.write_text(
        cargo.read_text(encoding="utf-8").replace("tauri-plugin-single-instance", "# removed"),
        encoding="utf-8",
    )

    findings = check_desktop.check_single_instance()

    assert [f.ok for f in findings] == [False, True]


def test_probe_requires_a_timeout(shell: Path) -> None:
    script = shell / "ui" / "main.js"
    script.write_text(
        script.read_text(encoding="utf-8").replace("AbortController", "Object"),
        encoding="utf-8",
    )

    assert not check_desktop.check_probe().ok


def test_an_unguarded_spawn_is_rejected(shell: Path) -> None:
    """A second supervisor on one port is the failure this rule exists for.

    The shell may own the backend's lifecycle for a bare desktop install, but only
    through `spawn_decision` and the two functions that implement it. An extra
    `Command::new` anywhere else is the same race coming back through a path nobody
    reviews — which is why the assertion is on the enclosing function, not on the
    string `std::process::Command`.
    """
    main_rs = shell / "src-tauri" / "src" / "main.rs"
    main_rs.write_text(
        main_rs.read_text(encoding="utf-8")
        + '\nfn _spawn() { let _ = std::process::Command::new("python"); }\n',
        encoding="utf-8",
    )

    finding = check_desktop.check_no_spawn()

    assert not finding.ok
    assert "未受控函数" in finding.detail
    assert "_spawn" in finding.detail


def test_missing_icon_is_reported_by_name(shell: Path) -> None:
    (shell / "src-tauri" / "icons" / "32x32.png").unlink()

    finding = check_desktop.check_icons()

    assert not finding.ok
    assert "32x32.png" in finding.evidence


def test_tray_requires_both_feature_and_builder(shell: Path) -> None:
    cargo = shell / "src-tauri" / "Cargo.toml"
    cargo.write_text(
        cargo.read_text(encoding="utf-8").replace('features = ["tray-icon"]', "features = []"),
        encoding="utf-8",
    )

    assert not check_desktop.check_tray().ok


def test_updater_endpoint_is_exempt_from_the_remote_asset_rule(shell: Path) -> None:
    """The update manifest is the one remote URL the shell may name.

    It is fetched by Rust, carries no code, and the bytes it points at are verified
    against the pinned key before install — so it is a documented exception, not an
    oversight. Narrowing the exemption to the configured URL keeps the rest of
    `plugins` scanned.
    """
    finding = check_desktop.check_no_remote()

    assert finding.ok, finding.evidence


def test_a_missing_updater_pubkey_is_rejected(shell: Path) -> None:
    """No key means Tauri's updater is off — a channel that looks fine and never updates."""
    _rewrite_conf(shell, lambda conf: conf["plugins"]["updater"].pop("pubkey"))

    findings = check_desktop.check_updater()

    assert not findings[0].ok
    assert findings[0].code == "updater.pubkey"


def test_an_updater_endpoint_pointing_elsewhere_is_rejected(shell: Path) -> None:
    """A template URL updates from someone else's releases.

    The signature still verifies (the key is pinned), so the failure mode is quiet: the
    shell watches a repository this project does not control and simply never sees a
    newer version.
    """
    _rewrite_conf(
        shell,
        lambda conf: conf["plugins"]["updater"].__setitem__(
            "endpoints",
            ["https://github.com/attacker/soapbot/releases/latest/download/latest.json"],
        ),
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.endpoint" for f in findings)


def test_a_plain_http_updater_endpoint_is_rejected(shell: Path) -> None:
    """The manifest carries both the download URL and the signature.

    Over http anyone can rewrite both, and the signature would then attest to the
    attacker's package. Tauri refuses this at runtime; this catches it before a user does.
    """
    _rewrite_conf(
        shell,
        lambda conf: conf["plugins"]["updater"].__setitem__(
            "endpoints",
            ["http://github.com/Soa4P/soapbot/releases/latest/download/latest.json"],
        ),
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.endpoint" for f in findings)


def test_unregistered_updater_plugin_is_rejected(shell: Path) -> None:
    """Config alone builds and passes `cargo check` while nothing ever calls `check()`."""
    main_rs = shell / "src-tauri" / "src" / "main.rs"
    main_rs.write_text(
        main_rs.read_text(encoding="utf-8").replace(
            "tauri_plugin_updater::Builder", "/* removed */"
        ),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.register" for f in findings)


def test_update_progress_without_a_listener_is_rejected(shell: Path) -> None:
    """An update whose events nobody displays looks exactly like a broken button."""
    script = shell / "ui" / "updater.js"
    script.write_text(
        script.read_text(encoding="utf-8").replace("soapbot://update", "soapbot://removed"),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.surface" for f in findings)


def test_update_status_on_the_shell_page_is_not_a_surface(shell: Path) -> None:
    """The defect this gate passed on 2026-12-13.

    The old rule was satisfied by the event name appearing in `main.rs` and in
    `ui/main.js`. It was — and the feature was still unusable: the main window is on the
    panel (a remote page, no IPC) whenever anyone would click "检查更新", so the shell
    page's listener did not exist. Restore exactly that shape — a listener on the shell
    page, no window of its own — and the gate must go red.
    """
    main_rs = shell / "src-tauri" / "src" / "main.rs"
    main_rs.write_text(
        main_rs.read_text(encoding="utf-8").replace("WebviewWindowBuilder::new(", "NoWindow("),
        encoding="utf-8",
    )
    # …with the listener put back where it used to be, so the old string check would pass.
    page = shell / "ui" / "main.js"
    page.write_text(
        page.read_text(encoding="utf-8")
        + "\n// listen('soapbot://update', showUpdate)\n",
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.surface" for f in findings)


def test_an_update_window_missing_from_the_capability_is_rejected(shell: Path) -> None:
    """A capability is matched to a window by label.

    A window created in code and forgotten here is the 2026-12-12 defect again in a new
    place: its `event.listen` is denied, and the page sits on whatever it rendered first.
    """
    capability = shell / "src-tauri" / "capabilities" / "shell.json"
    capability.write_text(
        capability.read_text(encoding="utf-8").replace('"main", "updater"', '"main"'),
        encoding="utf-8",
    )

    finding = check_desktop.check_capabilities()

    assert not finding.ok
    assert finding.code == "capabilities.windows"
    assert "updater" in finding.detail
    # The surface check reads the same fact, so the update gate cannot pass on a window
    # that will be denied its only permission.
    assert any(
        not f.ok and f.code == "updater.surface" for f in check_desktop.check_updater()
    )


def test_a_page_that_trusts_a_listener_it_was_not_handed_is_rejected(shell: Path) -> None:
    """The shape `updater.js` had in self-review of the fix above.

    `tauri.event?.listen?.()` resolves to undefined when the event API is absent — nothing
    is thrown — so `live = true` on the next line leaves the page neither listening nor
    polling: whatever it drew first stays for good. Put that line back and the gate must
    go red.
    """
    script = shell / "ui" / "updater.js"
    script.write_text(
        script.read_text(encoding="utf-8").replace(
            "live = typeof unlisten === 'function'", "live = true"
        ),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.fallback" for f in findings)


def test_a_deaf_page_without_polling_is_rejected(shell: Path) -> None:
    """Guarding the handle is half of it: a listener that is refused (a capability without
    `core:event`) still freezes the page unless the polling branch is kept for it."""
    script = shell / "ui" / "updater.js"
    script.write_text(
        script.read_text(encoding="utf-8").replace("if (!live) {", "if (false) {"),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.fallback" for f in findings)


def test_listener_result_is_checked_reads_the_page_it_is_given() -> None:
    """Pure, so each outcome can be stated in full instead of reached by editing the page."""
    guarded = (
        "const unlisten = await tauri.event?.listen?.(UPDATE_EVENT, draw)\n"
        "live = typeof unlisten === 'function'\n"
        "if (!live) { setInterval(() => invoke('update_status'), 400) }\n"
    )

    assert check_desktop.listener_result_is_checked(guarded)
    # By the name it was bound to — not any `typeof` elsewhere on the page.
    assert not check_desktop.listener_result_is_checked(
        guarded.replace("typeof unlisten", "typeof other")
    )
    assert not check_desktop.listener_result_is_checked(
        guarded.replace("if (!live) {", "if (live) {")
    )
    assert not check_desktop.listener_result_is_checked(guarded.replace("setInterval(", "tick("))


def test_an_installer_without_hooks_is_rejected(shell: Path) -> None:
    """The stock installer asks only the main executable to close.

    A reinstall by hand — and an update started by a shell older than `on_before_exit` —
    then stops on the running backend, with the shell already replaced.
    """
    conf = shell / "src-tauri" / "tauri.conf.json"
    conf.write_text(
        conf.read_text(encoding="utf-8").replace(
            '"installerHooks": "./windows/installer-hooks.nsh"', '"installerHooks": ""'
        ),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.installer_hooks" for f in findings)


def test_a_hook_that_ends_the_backend_by_image_name_is_rejected(shell: Path) -> None:
    """Ending by image name reaches another installation's backend as well.

    The stock check's means — a Restart Manager session with the one file registered —
    reaches every process holding that file (the onefile sidecar's bootloader and its
    interpreter both map it) and nothing else.
    """
    hooks = shell / "src-tauri" / "windows" / "installer-hooks.nsh"
    hooks.write_text(
        hooks.read_text(encoding="utf-8").replace(
            r'!insertmacro EndQuietly "$INSTDIR\binaries\soapbot-backend.exe"',
            "nsExec::Exec 'taskkill /F /T /IM soapbot-backend.exe'",
        ),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.installer_hooks" for f in findings)


def test_a_hook_that_ends_the_backend_before_asking_is_rejected(shell: Path) -> None:
    """The question is the only thing standing between a cancelled install and a running
    program left without its backend."""
    hooks = shell / "src-tauri" / "windows" / "installer-hooks.nsh"
    ask = r'  !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"' + "\n"
    end = r'  !insertmacro EndQuietly "$INSTDIR\binaries\soapbot-backend.exe"' + "\n"
    hooks.write_text(
        hooks.read_text(encoding="utf-8").replace(ask + end, end + ask), encoding="utf-8"
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.installer_hooks" for f in findings)


def test_installer_hook_problems_reads_the_text_it_is_given() -> None:
    """Pure, so each way of being wrong can be stated in full."""
    conf = json.dumps({"bundle": {"windows": {"nsis": {"installerHooks": "./hooks.nsh"}}}})
    ender = "!macro EndQuietly path\n  RestartManager_RegisterFile\n  RmShutdown\n!macroend\n"
    ask = r'!insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe"' + "\n"
    end = r'!insertmacro EndQuietly "$INSTDIR\binaries\soapbot-backend.exe"' + "\n"
    both = ("NSIS_HOOK_PREINSTALL", "NSIS_HOOK_PREUNINSTALL")

    def hooks(*names: str, order: str = ask + end) -> str:
        return ender + "".join(f"!macro {name}\n{order}!macroend\n" for name in names)

    problems = check_desktop.installer_hook_problems

    assert problems(conf, hooks(*both), "soapbot-backend.exe") == []
    assert "没有 bundle.windows.nsis.installerHooks" in problems("{}", hooks(*both), "x")[0]
    assert "指向的文件不存在" in problems(conf, None, "soapbot-backend.exe")[0]
    assert "没有 !macro NSIS_HOOK_PREUNINSTALL" in problems(
        conf, hooks(both[0]), "soapbot-backend.exe"
    )[0]
    # Ending some other program in that folder is not doing this at all.
    assert problems(conf, hooks(*both), "soapbot-desktop.exe")[0].endswith(
        "没有用 Restart Manager 结束 $INSTDIR\\binaries\\soapbot-desktop.exe"
    )
    assert "必须先用原版提示问主程序" in problems(
        conf, hooks(*both, order=end + ask), "soapbot-backend.exe"
    )[0]


def test_window_labels_resolve_constants_instead_of_literals() -> None:
    """In code the label is a `const`; searching for a literal would miss it."""
    labels = check_desktop.window_labels(
        '{"app": {"windows": [{"label": "main"}]}}',
        'const OTHER: &str = "settings";\n'
        'const UPDATER_WINDOW: &str = "updater";\n'
        'WebviewWindowBuilder::new(app, UPDATER_WINDOW, url);\n'
        'WebviewWindowBuilder::new(app, "notes", url);\n',
    )

    assert labels == {"main", "updater", "notes"}


def test_uncovered_windows_respect_glob_patterns() -> None:
    uncovered = check_desktop.uncovered_windows(
        {"main", "updater"}, [{"windows": ["ma*"]}, {"windows": ["updater"]}]
    )

    assert uncovered == []


def test_a_shell_page_without_an_update_button_is_rejected(shell: Path) -> None:
    """The tray icon is not a button.

    The only entry used to be a menu item on an icon that may be in the overflow area;
    the person at the window had nothing on screen to click.
    """
    page = shell / "ui" / "index.html"
    page.write_text(
        page.read_text(encoding="utf-8").replace('id="check-update"', 'id="removed"'),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.entry" for f in findings)


def test_an_update_button_wired_to_nothing_is_rejected(shell: Path) -> None:
    script = shell / "ui" / "main.js"
    script.write_text(
        script.read_text(encoding="utf-8").replace("invoke('open_updater')", "invoke('nope')"),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.entry" for f in findings)


def test_an_unsigned_version_is_rejected(shell: Path) -> None:
    """Only the package is signed. Without this flag a manifest can be rewritten to pair
    a newer version number with an older, validly signed package: a downgrade that
    verifies."""
    _rewrite_conf(shell, lambda conf: conf["plugins"]["updater"].__setitem__("requireSignedVersion", False))

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.signed_version" for f in findings)


def test_an_updater_without_timeouts_is_rejected(shell: Path) -> None:
    """The plugin's requests never time out on their own.

    A connection that is accepted and then goes quiet — what a flaky route to GitHub
    looks like — left the window on "正在检查更新…" for good.
    """
    main_rs = shell / "src-tauri" / "src" / "main.rs"
    main_rs.write_text(
        main_rs.read_text(encoding="utf-8").replace(".read_timeout(READ_TIMEOUT)", ""),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.timeouts" for f in findings)


def test_an_update_that_leaves_the_backend_running_is_rejected(shell: Path) -> None:
    """The installer overwrites files in place, and a running executable cannot be.

    On a self-hosted install the shell owns the backend. Stopping it has to happen in
    `on_before_exit`: that is the last code that runs before the installer starts.
    """
    main_rs = shell / "src-tauri" / "src" / "main.rs"
    main_rs.write_text(
        main_rs.read_text(encoding="utf-8").replace(
            "on_before_exit(move || stop_owned_backend(", "on_before_exit(move || stop_nothing("
        ),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.backend_release" for f in findings)


def test_creating_the_update_window_on_the_caller_thread_is_rejected(shell: Path) -> None:
    """The build that deadlocked on 2026-12-13, put back.

    On Windows a webview created on the main thread never finishes initialising, and
    both entry points are on it (a synchronous command, a menu event). The window
    appeared, its page stayed blank, and the command never returned.
    """
    main_rs = shell / "src-tauri" / "src" / "main.rs"
    main_rs.write_text(
        main_rs.read_text(encoding="utf-8").replace(
            "tauri::async_runtime::spawn_blocking(move || launch_update_window(&task_app));",
            "launch_update_window(&task_app);",
        ),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.window_thread" for f in findings)


def test_a_window_created_inside_spawn_blocking_is_accepted() -> None:
    source = "\n".join(
        [
            "fn build_menu_bar(handle: &AppHandle) -> tauri::Result<Menu> {",
            "    WebviewWindowBuilder::new(app, UPDATER_WINDOW, url).build()?;",
            "}",
            "fn open_update_window(app: &AppHandle) {",
            "    let task_app = app.clone();",
            "    tauri::async_runtime::spawn_blocking(move || build_menu_bar(&task_app));",
            "}",
        ]
    )

    assert check_desktop.window_builder_calls_on_caller_thread(source) == []


def test_a_window_created_directly_is_named_with_its_line() -> None:
    source = "\n".join(
        [
            "fn make_window(app: &AppHandle) {",
            "    WebviewWindowBuilder::new(app, UPDATER_WINDOW, url).build()?;",
            "}",
            "fn on_click(app: &AppHandle) {",
            "    make_window(app);",
            "}",
        ]
    )

    offenders = check_desktop.window_builder_calls_on_caller_thread(source)

    assert len(offenders) == 1
    assert offenders[0].startswith("line 5:")


def test_a_shell_or_fs_plugin_is_rejected(shell: Path) -> None:
    """Capabilities are the only boundary; the plugin dependency is how it appears.

    A webview that cannot reach the plugin cannot call it, and a dependency added
    "for later" is exactly how that stops being true.
    """
    cargo = shell / "src-tauri" / "Cargo.toml"
    cargo.write_text(
        cargo.read_text(encoding="utf-8") + '\ntauri-plugin-fs = "2"\n',
        encoding="utf-8",
    )

    finding = check_desktop.check_capabilities()

    assert not finding.ok
    assert finding.code == "capabilities.no_shell_fs"
    assert "tauri-plugin-fs" in finding.evidence


def test_a_capability_granting_filesystem_access_is_rejected(shell: Path) -> None:
    """The permission is what the frontend can actually call, so it is checked too."""
    capabilities = shell / "src-tauri" / "capabilities"
    capabilities.mkdir(exist_ok=True)
    (capabilities / "bad.json").write_text(
        json.dumps(
            {
                "identifier": "bad",
                "windows": ["main"],
                "permissions": ["core:event:default", "fs:allow-read-text-file"],
            }
        ),
        encoding="utf-8",
    )

    finding = check_desktop.check_capabilities()

    assert not finding.ok
    assert finding.code == "capabilities.no_shell_fs"
    assert "fs:allow-read-text-file" in finding.evidence


def test_a_missing_capability_file_is_rejected(shell: Path) -> None:
    """Tauri 2 grants nothing without a capability file — not even core:default.

    This is the state the shell shipped in once: `event.listen` rejected, `init()`
    aborted before the boot probe, and the window sat on "正在检查本机服务…" while the
    backend was healthy behind it. "No file" must fail the gate, not pass as minimal.
    """
    capabilities = shell / "src-tauri" / "capabilities"
    for path in capabilities.glob("*.json"):
        path.unlink()

    finding = check_desktop.check_capabilities()

    assert not finding.ok
    assert finding.code == "capabilities.missing"


def test_a_capability_without_event_permission_is_rejected(shell: Path) -> None:
    capabilities = shell / "src-tauri" / "capabilities"
    for path in capabilities.glob("*.json"):
        path.unlink()
    (capabilities / "empty.json").write_text(
        json.dumps({"identifier": "empty", "windows": ["main"], "permissions": []}),
        encoding="utf-8",
    )

    finding = check_desktop.check_capabilities()

    assert not finding.ok
    assert finding.code == "capabilities.event"


def test_a_widened_core_permission_is_rejected(shell: Path) -> None:
    """`core:default` is broader than the page needs; widening it must be a review event."""
    capabilities = shell / "src-tauri" / "capabilities"
    (capabilities / "wide.json").write_text(
        json.dumps(
            {"identifier": "wide", "windows": ["main"], "permissions": ["core:default"]}
        ),
        encoding="utf-8",
    )

    finding = check_desktop.check_capabilities()

    assert not finding.ok
    assert finding.code == "capabilities.widened"
    assert "core:default" in finding.evidence

def test_a_new_ipc_command_is_rejected(shell: Path) -> None:
    """app commands bypass the capability ACL, so the registration itself is the gate."""
    main = shell / "src-tauri" / "src" / "main.rs"
    text = main.read_text(encoding="utf-8")
    broken = text.replace("            update_cancel\n", "            update_cancel,\n            download_file\n")
    assert broken != text, "could not add a command to the registration list"
    main.write_text(broken, encoding="utf-8")

    finding = check_desktop.check_ipc_surface()

    assert not finding.ok
    assert finding.code == "ipc.surface"
    assert "download_file" in finding.detail


def test_a_command_without_a_window_guard_is_rejected(shell: Path) -> None:
    """Every registered command names the window it serves; removing one must fail the
    gate, because the capability ACL does not cover app commands."""
    main = shell / "src-tauri" / "src" / "main.rs"
    text = main.read_text(encoding="utf-8")
    broken = text.replace(
        "    require_window(&window, &[UPDATER_WINDOW])?;\n    start_install(&app);",
        "    start_install(&app);",
        1,
    )
    assert broken != text, "could not remove a guard from the copy"
    main.write_text(broken, encoding="utf-8")

    finding = check_desktop.check_ipc_windows()

    assert not finding.ok
    assert finding.code == "ipc.windows"
    assert "update_" in finding.detail


def test_the_global_tauri_object_is_rejected(shell: Path) -> None:
    """`withGlobalTauri` puts every IPC command on `window` for any script in the webview."""
    _rewrite_conf(shell, lambda conf: conf["app"].__setitem__("withGlobalTauri", True))

    finding = check_desktop.check_global_tauri()

    assert not finding.ok
    assert finding.code == "ipc.global_api"
    assert "tauri-api.js" in finding.detail


def test_a_page_loading_its_script_before_the_shim_is_rejected(shell: Path) -> None:
    page = shell / "ui" / "index.html"
    text = page.read_text(encoding="utf-8")
    page.write_text(
        text.replace('    <script src="tauri-api.js"></script>\n', "", 1), encoding="utf-8"
    )

    finding = check_desktop.check_global_tauri()

    assert not finding.ok
    assert "tauri-api.js" in finding.detail


def test_a_remote_capability_is_rejected(shell: Path) -> None:
    """A `remote` block authorises an HTTP origin to call app commands — the panel is
    exactly such an origin, and `update_install` sits behind it."""
    capability = shell / "src-tauri" / "capabilities" / "shell.json"
    payload = json.loads(capability.read_text(encoding="utf-8"))
    payload["remote"] = {"urls": ["http://127.0.0.1:6185"]}
    capability.write_text(json.dumps(payload), encoding="utf-8")

    finding = check_desktop.check_remote_ipc_origins()

    assert not finding.ok
    assert finding.code == "ipc.remote_origins"
    assert "remote" in finding.detail


def test_the_v1_remote_ipc_switch_is_rejected(shell: Path) -> None:
    _rewrite_conf(
        shell,
        lambda conf: conf["app"]["security"].__setitem__(
            "dangerousRemoteDomainIpcAccess", {"urls": ["*"]}
        ),
    )

    finding = check_desktop.check_remote_ipc_origins()

    assert not finding.ok
    assert "dangerousRemoteDomainIpcAccess" in finding.detail
