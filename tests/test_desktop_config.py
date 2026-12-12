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
    """A tray action whose events nobody displays looks exactly like a broken button."""
    script = shell / "ui" / "main.js"
    script.write_text(
        script.read_text(encoding="utf-8").replace("soapbot://update", "soapbot://removed"),
        encoding="utf-8",
    )

    findings = check_desktop.check_updater()

    assert any(not f.ok and f.code == "updater.surface" for f in findings)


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
    broken = text.replace("            probe_panel\n", "            probe_panel,\n            download_file\n")
    assert broken != text, "could not add a command to the registration list"
    main.write_text(broken, encoding="utf-8")

    finding = check_desktop.check_ipc_surface()

    assert not finding.ok
    assert finding.code == "ipc.surface"
    assert "download_file" in finding.detail
