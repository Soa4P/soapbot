//! Desktop shell for the soapbot control panel.
//!
//! Two ways to run, one rule: never two backends on one port.
//!
//! * **Supervised** — installs made by `scripts/install.ps1` or `scripts/install.sh`
//!   hand the process to Task Scheduler / systemd. The shell probes the port and only
//!   connects; starting a second copy would either fail to bind or win the race and
//!   leave the supervised copy dead, unreachable by any restart command.
//! * **Self-hosted** — a bare machine running the desktop bundle. Nothing is listening
//!   and a `soapbot-backend` executable sits beside the shell, so the shell spawns it
//!   and kills it on exit.
//!
//! The decision is `spawn_decision`, a pure function with unit tests, because the rest
//! of the lifecycle needs a GUI and a real backend to exercise. Order matters and is
//! encoded there: **probe first, spawn second**.
//!
//! Killing needs the whole tree, not the direct child: PyInstaller's onefile bootloader
//! forks the interpreter, so `Child::kill` leaves the real server alive holding the
//! port. Measured on Windows while packaging the sidecar: the spawned pid was gone and
//! `soapbot-backend` was still in the process list.
//!
//! # Updating
//!
//! The window is one webview, and in normal use it is not on the shell's own page: it is
//! on the panel. That is a remote document with no IPC — Tauri refuses app commands from
//! any origin that has no `remote` capability, and this shell has none — so once the
//! panel is loaded, nothing the shell emits can reach a listener. The update UI is
//! therefore a second, local window (`updater.html`), which the tray item, the menu bar
//! and the shell page's button all open. It used to be a status line on the shell page,
//! which was unreachable in the state the app is in all day: the tray item looked broken
//! because nothing on screen ever changed.
//!
//! The flow is a small state machine under one lock ([`Updater`]). Two of its properties
//! are load-bearing:
//!
//! * A release is installed only after the person at the keyboard asked twice — the entry
//!   that opens the window, then its "download and install" button. No timer, and no
//!   click on a menu item, starts an executable download on its own.
//! * On Windows the installer overwrites files in place, including the backend executable
//!   this shell may be running. A running executable cannot be opened for writing, so the
//!   installer would stop on an error dialog halfway, with the new shell already in place.
//!   `on_before_exit` — the hook the updater plugin runs right before launching the
//!   installer — is the last code that runs in that process, so that is where the owned
//!   backend is stopped.
//! * The update window is created off the main thread. Every entry point is on it (a
//!   synchronous command, a menu event), and on Windows a webview created there
//!   deadlocks: the window appears, its page never does, and the call never returns.

use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use tauri::menu::{Menu, MenuItem, PredefinedMenuItem, Submenu};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder};

/// Where the panel listens. Matches `Settings.port` in the Python config; the CSP in
/// `tauri.conf.json` names the same origin, so the two cannot drift silently.
const PANEL_URL: &str = "http://127.0.0.1:6185";
const PANEL_ADDR: &str = "127.0.0.1:6185";

/// Label of the window `tauri.conf.json` declares.
const MAIN_WINDOW: &str = "main";
/// Label of the window that shows the update flow, created on demand.
const UPDATER_WINDOW: &str = "updater";

/// Event the shell page listens for, so the tray can hand it a command to copy.
///
/// An event rather than `webview.eval("navigator.clipboard.writeText(...)")`: the
/// command embeds a service name that comes from the environment, and interpolating it
/// into evaluated JavaScript is a string-injection path for no benefit.
const COPY_EVENT: &str = "soapbot://copy-restart";

/// Carries the whole [`UpdateStatus`] every time it changes. The update window listens
/// and also fetches the current value on load, so an event sent before the page was
/// ready is never the only copy of it.
const UPDATE_EVENT: &str = "soapbot://update";

/// The frozen backend produced by `desktop/sidecar/build.py`.
const SIDECAR: &str = if cfg!(windows) {
    "soapbot-backend.exe"
} else {
    "soapbot-backend"
};

/// How long the probe waits for a TCP handshake. Local loopback answers in microseconds
/// or not at all; a longer budget only delays the window on a machine where nothing runs.
const PROBE_TIMEOUT: Duration = Duration::from_millis(300);

/// Deadlines for the two network steps. The updater plugin sets none ("the requests do
/// not time out"), so a connection that is accepted and then goes quiet left the status
/// on "正在检查…" for good. The check is one small document, so it gets a total deadline;
/// a download is only bounded per read, or a slow link would be cut off mid-file.
const CHECK_TIMEOUT: Duration = Duration::from_secs(20);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
const READ_TIMEOUT: Duration = Duration::from_secs(30);

/// How often the download reports its progress. Every chunk would be thousands of
/// events per second on loopback, none of which a person could read.
const PROGRESS_INTERVAL: Duration = Duration::from_millis(200);

/// Owns the child this shell started, if any.
struct Backend(Mutex<Option<Child>>);

#[derive(Debug, PartialEq, Eq)]
enum SpawnDecision {
    /// Something already answers on the port; do not start a second one.
    AlreadyRunning,
    /// No listener and no binary: show the operator how to install the service.
    NoSidecar,
    /// No listener, binary present: this shell owns the lifecycle.
    Spawn,
}

fn spawn_decision(port_open: bool, sidecar_present: bool) -> SpawnDecision {
    if port_open {
        SpawnDecision::AlreadyRunning
    } else if sidecar_present {
        SpawnDecision::Spawn
    } else {
        SpawnDecision::NoSidecar
    }
}

fn port_open(addr: &str, timeout: Duration) -> bool {
    match addr.parse() {
        Ok(socket) => std::net::TcpStream::connect_timeout(&socket, timeout).is_ok(),
        // An unparsable address is a closed port from this shell's point of view: the
        // fallback is the "no backend" page, which is the safe side of the decision.
        Err(_) => false,
    }
}

/// Whether a raw HTTP response looks like the soapbot panel's health endpoint.
///
/// Pure so it can be tested without a socket or a running backend. The check is
/// deliberately about *shape* (status line, header, JSON key), not a secret: any local
/// process can read these bytes off loopback, so a nonce here would be security
/// theatre. What it fixes is the measured behaviour behind S-FE-07 — the shell treated
/// "TCP connect succeeded" as "this is my backend", then navigated a trusted window to
/// whatever had won the port. Matching the documented shape forces a squatter to
/// imitate this API deliberately instead of merely binding 6185.
fn looks_like_soapbot(response: &str) -> bool {
    let (head, body) = match response.find("\r\n\r\n") {
        Some(index) => (&response[..index], &response[index + 4..]),
        None => (response, ""),
    };
    let mut lines = head.lines();
    let status_ok = lines
        .next()
        .map(|line| line.starts_with("HTTP/1.1 200") || line.starts_with("HTTP/1.0 200"))
        .unwrap_or(false);
    let header_ok = head.lines().any(|line| {
        let lower = line.to_ascii_lowercase();
        lower.starts_with("x-soapbot-panel:") && lower.contains("soapbot")
    });
    status_ok && header_ok && body.contains("\"status\"")
}

/// Verdict returned to the shell page. `reason` is self-authored: the page shows it
/// verbatim, so it must never carry a remote string.
#[derive(serde::Serialize)]
struct PanelProbe {
    ok: bool,
    reason: String,
}

impl PanelProbe {
    fn refused(reason: &str) -> Self {
        Self {
            ok: false,
            reason: reason.to_string(),
        }
    }
}

/// Probe the panel and prove it is soapbot before the shell navigates to it.
///
/// Async on purpose: the body is blocking socket I/O with a 1.5 s connect timeout plus a
/// 1.5 s read timeout. As a synchronous command it ran on the IPC thread, so a port that
/// accepts and then never answers froze every other command (and the tray) for up to
/// three seconds. `spawn_blocking` moves it to the blocking pool where it belongs.
/// A ``generate_handler!`` command is callable from every webview in this app.
///
/// The capability files under ``src-tauri/capabilities`` gate *plugin* permissions, not
/// app commands: once a page is loaded in one of our own windows, it can invoke every
/// registered command. The ACL therefore has to be the review point, and the window that
/// asked is the only caller identity available here. Naming the expected window at the
/// command keeps "this command belongs to the updater page" a fact in the code instead
/// of a convention in a config file.
fn window_allowed(label: &str, allowed: &[&str]) -> bool {
    allowed.contains(&label)
}

fn require_window(window: &tauri::WebviewWindow, allowed: &[&str]) -> Result<(), String> {
    let label = window.label();
    if window_allowed(label, allowed) {
        Ok(())
    } else {
        Err(format!("command is not available from window {label:?}"))
    }
}

#[tauri::command]
async fn probe_panel(window: tauri::WebviewWindow) -> Result<PanelProbe, String> {
    require_window(&window, &[MAIN_WINDOW])?;
    Ok(
        match tauri::async_runtime::spawn_blocking(probe_panel_once).await {
            Ok(result) => result,
            Err(_) => PanelProbe::refused("探测任务没有完成"),
        },
    )
}

fn probe_panel_once() -> PanelProbe {
    let Ok(addr) = PANEL_ADDR.parse() else {
        return PanelProbe::refused("本机地址配置无效");
    };
    let Ok(mut stream) = std::net::TcpStream::connect_timeout(&addr, PROBE_TIMEOUT) else {
        return PanelProbe::refused("本机服务没有响应");
    };
    let _ = stream.set_read_timeout(Some(PROBE_TIMEOUT));
    let request =
        format!("GET /api/health HTTP/1.1\r\nHost: {PANEL_ADDR}\r\nConnection: close\r\n\r\n");
    if stream.write_all(request.as_bytes()).is_err() {
        return PanelProbe::refused("本机服务拒绝了探测请求");
    }
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4096];
    loop {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(read) => {
                buffer.extend_from_slice(&chunk[..read]);
                // A health response is a few hundred bytes; anything past this is not
                // the endpoint we asked for, and reading it would be the DoS.
                if buffer.len() > 16 * 1024 {
                    break;
                }
            }
            Err(_) => break,
        }
    }
    let text = String::from_utf8_lossy(&buffer);
    if looks_like_soapbot(&text) {
        PanelProbe {
            ok: true,
            reason: String::new(),
        }
    } else {
        PanelProbe::refused("6185 端口有响应，但它不是 soapbot 面板，已拒绝加载")
    }
}

/// Places the sidecar may live, most specific first.
fn sidecar_candidates(app: &tauri::AppHandle) -> Vec<PathBuf> {
    let mut out = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            // Installed bundle: both binaries in one folder.
            out.push(dir.join(SIDECAR));
        }
    }
    if let Ok(dir) = app.path().resource_dir() {
        // Tauri resource layout used by `bundle.resources`.
        out.push(dir.join("binaries").join(SIDECAR));
        out.push(dir.join(SIDECAR));
    }
    out
}

fn find_sidecar(app: &tauri::AppHandle) -> Option<PathBuf> {
    sidecar_candidates(app).into_iter().find(|path| path.is_file())
}

fn start_sidecar(path: &Path) -> std::io::Result<Child> {
    Command::new(path)
        // Detached from the shell's own pipes: the backend writes structured logs to
        // its data directory, and a GUI-launched process has nowhere to put a console.
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
}

fn stop_backend(child: &mut Child) {
    let pid = child.id().to_string();
    #[cfg(windows)]
    {
        // `/T` is the whole point: the onefile bootloader's interpreter is a child.
        //
        // Absolute path on purpose: a bare "taskkill" is resolved by the loader, and
        // the Windows search order includes the current directory — a file dropped in
        // whatever folder the shell was started from would run instead. (`SystemRoot`
        // is one of the variables the service manager always sets.)
        let system_root = std::env::var("SystemRoot").unwrap_or_else(|_| "C:\\Windows".into());
        let taskkill = PathBuf::from(system_root).join("System32").join("taskkill.exe");
        let program = if taskkill.is_file() {
            taskkill.as_os_str().to_os_string()
        } else {
            std::ffi::OsString::from("taskkill")
        };
        let _ = Command::new(program)
            .args(["/PID", &pid, "/T", "/F"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(not(windows))]
    {
        let _ = child.kill();
    }
    let _ = child.wait();
}

fn stop_owned_backend(app: &tauri::AppHandle) {
    let Some(state) = app.try_state::<Backend>() else {
        return;
    };
    let Ok(mut guard) = state.0.lock() else {
        return;
    };
    // `take()` makes this idempotent: `ExitRequested` and `Exit` both arrive, and
    // killing an already-reaped pid would fail loudly for no reason.
    if let Some(mut child) = guard.take() {
        stop_backend(&mut child);
    }
}

/// Start the sidecar again when an update attempt stopped it and then did not launch
/// the installer. Only acts where the shell owned a backend and nothing else has taken
/// the port since; in a supervised install there is no owned backend to bring back.
fn bring_back_backend(app: &AppHandle) {
    let Some(state) = app.try_state::<Backend>() else {
        return;
    };
    let Ok(mut guard) = state.0.lock() else {
        return;
    };
    if guard.is_some() || port_open(PANEL_ADDR, PROBE_TIMEOUT) {
        return;
    }
    if let Some(path) = find_sidecar(app) {
        if let Ok(child) = start_sidecar(&path) {
            *guard = Some(child);
        }
    }
}

fn focus_main(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

/// The same three-way split as `src/soapbot/api/service_hint.py`.
fn restart_command() -> String {
    if std::path::Path::new("/.dockerenv").exists() {
        return "docker compose restart soapbot".into();
    }
    let fallback = if cfg!(windows) { "SoapbotBot" } else { "soapbot" };
    let name = std::env::var("SOAPBOT_SERVICE_NAME")
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| fallback.into());
    if cfg!(windows) {
        format!("schtasks /End /TN {name} && schtasks /Run /TN {name}")
    } else {
        format!("systemctl restart {name}")
    }
}

/// Menu-item ids. One namespace for the tray and the menu bar: both deliver to the same
/// handler, and "检查更新" in both places is one id, so it is one code path.
const MENU_UPDATE: &str = "update";

/// What a click on a menu item asks for. A pure mapping so the wiring can be tested
/// without a GUI — every surface that should open the update window resolves to the
/// same action, and so to the same function.
#[derive(Debug, PartialEq, Eq)]
enum MenuAction {
    Open,
    CopyRestart,
    CheckUpdate,
    Quit,
}

fn menu_action(id: &str) -> Option<MenuAction> {
    match id {
        "open" => Some(MenuAction::Open),
        "copy" => Some(MenuAction::CopyRestart),
        MENU_UPDATE => Some(MenuAction::CheckUpdate),
        "quit" => Some(MenuAction::Quit),
        _ => None,
    }
}

fn run_menu_action(app: &AppHandle, action: MenuAction) {
    match action {
        MenuAction::Open => focus_main(app),
        MenuAction::CopyRestart => {
            focus_main(app);
            let _ = app.emit(COPY_EVENT, restart_command());
        }
        MenuAction::CheckUpdate => open_update_window(app),
        MenuAction::Quit => app.exit(0),
    }
}

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "打开控制台", true, None::<&str>)?;
    let copy = MenuItem::with_id(app, "copy", "复制重启命令", true, None::<&str>)?;
    let update = MenuItem::with_id(app, MENU_UPDATE, "检查更新…", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
    let separator = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(app, &[&open, &copy, &update, &separator, &quit])?;

    let Some(icon) = app.default_window_icon().cloned() else {
        // No icon means no tray on Windows. Losing the tray is survivable; panicking at
        // startup over a missing asset is not, because the window would never appear.
        eprintln!("soapbot: default window icon missing, tray disabled");
        return Ok(());
    };

    TrayIconBuilder::with_id("soapbot")
        .tooltip("soapbot 控制台")
        .icon(icon)
        .menu(&menu)
        // Menu clicks are deliberately not handled here: `Builder::on_menu_event` is
        // the one handler for the tray and the menu bar alike.
        // Left click opens the panel; the menu stays on right click. Making the left
        // click open a menu instead is the behaviour nobody expects from a tray icon.
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                focus_main(tray.app_handle());
            }
        })
        .build(app)?;
    Ok(())
}

/// The window's own menu bar: the one update entry that is on screen whenever the window
/// is, whatever page the webview shows. The shell page has a button, but that page is
/// gone as soon as the panel loads, and the tray icon is easy not to know about.
fn build_menu_bar(handle: &AppHandle) -> tauri::Result<Menu<tauri::Wry>> {
    let check_update = MenuItem::with_id(handle, MENU_UPDATE, "检查更新…", true, None::<&str>)?;
    let help = Submenu::with_items(handle, "帮助(H)", true, &[&check_update])?;
    Menu::with_items(handle, &[&help])
}

fn main() {
    let builder = tauri::Builder::default()
        // Registered first on purpose: the plugin runs its callback during `setup`, and
        // a second launch must focus the existing window instead of opening a duplicate.
        .plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
            focus_main(app);
        }))
        // The updater is fail-closed by construction: its pubkey and endpoint live in
        // `tauri.conf.json`, the signing key lives only on the operator's machine, and
        // an endpoint that 404s (no release published yet) reads as "no update".
        .plugin(tauri_plugin_updater::Builder::new().build())
        .on_menu_event(|app, event| {
            if let Some(action) = menu_action(event.id().as_ref()) {
                run_menu_action(app, action);
            }
        })
        .setup(|app| {
            build_tray(app.handle())?;

            // Said once: did the update the previous run launched actually land?
            let note = startup_note(app.handle());
            app.manage(Mutex::new(Updater {
                // The same number the updater plugin compares releases against.
                current: app.package_info().version.to_string(),
                note,
                ..Default::default()
            }));

            let listening = port_open(PANEL_ADDR, PROBE_TIMEOUT);
            let sidecar = find_sidecar(app.handle());
            match spawn_decision(listening, sidecar.is_some()) {
                SpawnDecision::AlreadyRunning => {
                    println!("soapbot: backend already listening on {PANEL_ADDR}");
                }
                SpawnDecision::NoSidecar => {
                    println!(
                        "soapbot: nothing on {PANEL_ADDR} and no {SIDECAR} beside the shell"
                    );
                }
                SpawnDecision::Spawn => {
                    let path = sidecar.expect("SpawnDecision::Spawn implies a path");
                    match start_sidecar(&path) {
                        Ok(child) => {
                            app.manage(Backend(Mutex::new(Some(child))));
                        }
                        Err(err) => {
                            eprintln!("soapbot: could not start {}: {err}", path.display());
                        }
                    }
                }
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            panel_url,
            restart_hint,
            probe_panel,
            open_updater,
            update_status,
            update_check,
            update_install,
            update_cancel
        ]);
    // On macOS `menu` replaces the whole application menu, and a bare "帮助" would take
    // the standard Edit menu — and with it the copy/paste shortcuts — along with it. The
    // shell there keeps the tray and the page's button; no macOS bundle is published.
    #[cfg(not(target_os = "macos"))]
    let builder = builder.menu(build_menu_bar);

    let app = builder
        .build(tauri::generate_context!())
        .expect("failed to start the soapbot desktop shell");

    app.run(|handle, event| {
        if matches!(event, RunEvent::ExitRequested { .. } | RunEvent::Exit) {
            stop_owned_backend(handle);
        }
    });
}

/// The panel origin, so the local page never hardcodes a port.
#[tauri::command]
fn panel_url(window: tauri::WebviewWindow) -> Result<&'static str, String> {
    require_window(&window, &[MAIN_WINDOW])?;
    Ok(PANEL_URL)
}

/// The command to show when the probe fails.
#[tauri::command]
fn restart_hint(window: tauri::WebviewWindow) -> Result<String, String> {
    require_window(&window, &[MAIN_WINDOW])?;
    Ok(restart_command())
}

/// Where the shell is in the update flow. The names are what the pages switch on.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum Phase {
    #[default]
    Idle,
    Checking,
    UpToDate,
    /// A newer release was found and is waiting for "下载并安装".
    Available,
    Downloading,
    /// The bytes are in; the plugin is verifying the signature.
    Verifying,
    /// The signature held; the installer is starting (and on Windows ends the process).
    Installing,
    Failed,
}

impl Phase {
    fn name(self) -> &'static str {
        match self {
            Phase::Idle => "idle",
            Phase::Checking => "checking",
            Phase::UpToDate => "upToDate",
            Phase::Available => "available",
            Phase::Downloading => "downloading",
            Phase::Verifying => "verifying",
            Phase::Installing => "installing",
            Phase::Failed => "failed",
        }
    }

    /// Phases in which something is already running, so a second request is a no-op.
    /// Two concurrent checks would race, and two concurrent installs would fight over
    /// the same files.
    fn busy(self) -> bool {
        matches!(
            self,
            Phase::Checking | Phase::Downloading | Phase::Verifying | Phase::Installing
        )
    }
}

/// What became of the update attempt the previous run launched. Shown once.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "camelCase")]
enum StartupNote {
    /// The installer relaunched the new version.
    Updated { from: String },
    /// The installer was started from this very version, and this is still it.
    Incomplete { target: String },
}

/// What the pages are told. Built under the lock and sent as one value, so a page never
/// sees half of a change.
#[derive(Clone, serde::Serialize)]
#[serde(rename_all = "camelCase")]
struct UpdateStatus {
    /// Older than the last one drawn → ignore, whatever order the events arrived in.
    seq: u64,
    phase: &'static str,
    current: String,
    /// The release on offer, once a check has found one.
    version: Option<String>,
    downloaded: u64,
    total: Option<u64>,
    /// A self-authored sentence: why something failed, or that a download was cancelled.
    /// Never the updater's own message, which can carry a URL or a local path.
    detail: Option<String>,
    note: Option<StartupNote>,
}

/// One update flow, from "check" to "install", under a single lock: a status change can
/// then never interleave with a cancellation.
#[derive(Default)]
struct Updater {
    seq: u64,
    phase: Phase,
    /// The version this binary reports, from the source the updater plugin compares
    /// against.
    current: String,
    version: Option<String>,
    downloaded: u64,
    total: Option<u64>,
    detail: Option<String>,
    /// The release the last check found, kept until the person decides.
    pending: Option<tauri_plugin_updater::Update>,
    /// The running download. Aborting it is what "取消" does.
    task: Option<tauri::async_runtime::JoinHandle<()>>,
    /// Set before the task is aborted, so a progress report that is already in flight
    /// cannot put the page back on "downloading" after it was told the download is over.
    cancelled: bool,
    note: Option<StartupNote>,
}

impl Updater {
    fn snapshot(&self) -> UpdateStatus {
        UpdateStatus {
            seq: self.seq,
            phase: self.phase.name(),
            current: self.current.clone(),
            version: self.version.clone(),
            downloaded: self.downloaded,
            total: self.total,
            detail: self.detail.clone(),
            note: self.note.clone(),
        }
    }
}

/// Change the state without telling the pages. For steps that are not a status of their
/// own (bookkeeping, or the first half of one that ends in `announce`).
fn edit<R>(app: &AppHandle, change: impl FnOnce(&mut Updater) -> R) -> R {
    // Managed in `setup`, before any command or menu can run. The lock being poisoned
    // means a previous update step panicked mid-change; no status can repair that.
    let state = app.state::<Mutex<Updater>>();
    let mut guard = state.lock().expect("update state lock poisoned");
    change(&mut guard)
}

/// Change the state, then tell every page.
fn announce<R>(app: &AppHandle, change: impl FnOnce(&mut Updater) -> R) -> R {
    let state = app.state::<Mutex<Updater>>();
    let mut guard = state.lock().expect("update state lock poisoned");
    let result = change(&mut guard);
    guard.seq = guard.seq.wrapping_add(1);
    let snapshot = guard.snapshot();
    drop(guard);
    drop(state);
    let _ = app.emit(UPDATE_EVENT, snapshot);
    result
}

/// The shell page's button. The menu bar and the tray item cannot come through here —
/// they are not commands — so they call the same function this calls.
#[tauri::command]
fn open_updater(window: tauri::WebviewWindow, app: AppHandle) -> Result<(), String> {
    require_window(&window, &[MAIN_WINDOW])?;
    open_update_window(&app);
    Ok(())
}

/// Never creates the window itself. Both callers are on the main thread — a synchronous
/// command, and a menu event — and on Windows creating a webview there deadlocks (wry
/// #583; Tauri documents it on `WebviewWindowBuilder::new`). Measured 2026-12-13: the
/// window appeared, its page never did, and the command never returned.
fn open_update_window(app: &AppHandle) {
    let task_app = app.clone();
    tauri::async_runtime::spawn_blocking(move || launch_update_window(&task_app));
}

/// Create the window unless it is already open, then check for a release. Off the main
/// thread only — see [`open_update_window`].
fn launch_update_window(app: &AppHandle) {
    let opened = (|| -> tauri::Result<()> {
        if let Some(window) = app.get_webview_window(UPDATER_WINDOW) {
            let _ = window.unminimize();
            let _ = window.show();
            let _ = window.set_focus();
        } else {
            let mut builder = WebviewWindowBuilder::new(
                app,
                UPDATER_WINDOW,
                WebviewUrl::App("updater.html".into()),
            )
            .title("soapbot 更新")
            .inner_size(520.0, 360.0)
            .center();
            // Owned by the main window: stays above it, and goes away with it —
            // otherwise closing the panel would strand a small "更新" window with no
            // way back.
            if let Some(main) = app.get_webview_window(MAIN_WINDOW) {
                builder = builder.parent(&main)?;
            }
            builder.build()?;
        }
        Ok(())
    })();
    if let Err(err) = opened {
        // Nothing can be told: the window that would show it is the thing that failed.
        eprintln!("soapbot: could not open the update window: {err}");
        return;
    }
    // Started before the page has loaded on purpose: the page fetches the current
    // status when it is ready, so it shows the result even if the check is already over.
    start_check(app);
}

#[tauri::command]
fn update_status(window: tauri::WebviewWindow, app: AppHandle) -> Result<UpdateStatus, String> {
    require_window(&window, &[MAIN_WINDOW, UPDATER_WINDOW])?;
    Ok(edit(&app, |u| u.snapshot()))
}

/// Check again. A no-op while a check, a download or an install is already running.
#[tauri::command]
fn update_check(window: tauri::WebviewWindow, app: AppHandle) -> Result<(), String> {
    require_window(&window, &[UPDATER_WINDOW])?;
    start_check(&app);
    Ok(())
}

/// Download the release the last check found and install it. Only valid in `Available`.
#[tauri::command]
fn update_install(window: tauri::WebviewWindow, app: AppHandle) -> Result<(), String> {
    require_window(&window, &[UPDATER_WINDOW])?;
    start_install(&app);
    Ok(())
}

/// Stop the download. A no-op once the bytes are in: the signature check and the
/// installer are not interruptible, and by then the page no longer offers this.
#[tauri::command]
fn update_cancel(window: tauri::WebviewWindow, app: AppHandle) -> Result<(), String> {
    require_window(&window, &[UPDATER_WINDOW])?;
    let task = edit(&app, |u| {
        if u.phase != Phase::Downloading {
            return None;
        }
        u.cancelled = true;
        u.task.take()
    });
    let Some(task) = task else {
        return Ok(());
    };
    task.abort();
    announce(&app, |u| {
        // The release is still the one on offer, so the buttons make sense again.
        u.phase = Phase::Available;
        u.detail = Some("已取消下载".into());
    });
    Ok(())
}

fn start_check(app: &AppHandle) {
    let started = edit(app, |u| {
        if u.phase.busy() {
            return false;
        }
        u.phase = Phase::Checking;
        u.version = None;
        u.detail = None;
        true
    });
    if !started {
        return;
    }
    announce(app, |_| ());
    tauri::async_runtime::spawn(run_check(app.clone()));
}

/// Ask the endpoint once. The hook is registered here because the release object the
/// check returns carries the configuration it was built with: setting it later would
/// not reach the object that is eventually installed.
async fn check_once(
    app: &AppHandle,
) -> tauri_plugin_updater::Result<Option<tauri_plugin_updater::Update>> {
    use tauri_plugin_updater::UpdaterExt;

    let hook_app = app.clone();
    app.updater_builder()
        .on_before_exit(move || stop_owned_backend(&hook_app))
        .timeout(CHECK_TIMEOUT)
        .configure_client(|client| {
            client
                .connect_timeout(CONNECT_TIMEOUT)
                .read_timeout(READ_TIMEOUT)
        })
        .build()?
        .check()
        .await
}

async fn run_check(app: AppHandle) {
    let found = match check_once(&app).await {
        Ok(found) => found,
        Err(err) => {
            eprintln!("soapbot: update check failed: {err}");
            announce(&app, |u| {
                u.phase = Phase::Failed;
                u.detail = Some(failure_text("检查失败", &err));
            });
            return;
        }
    };
    announce(&app, |u| match found {
        None => {
            u.pending = None;
            u.version = None;
            u.phase = Phase::UpToDate;
        }
        Some(update) => {
            u.version = Some(update.version.clone());
            u.pending = Some(update);
            u.phase = Phase::Available;
        }
    });
}

fn start_install(app: &AppHandle) {
    let update = edit(app, |u| {
        if u.phase != Phase::Available {
            return None;
        }
        let update = u.pending.clone();
        if update.is_some() {
            u.phase = Phase::Downloading;
            u.downloaded = 0;
            u.total = None;
            u.detail = None;
            u.cancelled = false;
        }
        update
    });
    let Some(update) = update else {
        return;
    };
    announce(app, |_| ());
    let handle = tauri::async_runtime::spawn(run_install(app.clone(), update));
    edit(app, |u| u.task = Some(handle));
}

async fn run_install(app: AppHandle, update: tauri_plugin_updater::Update) {
    let version = update.version.clone();
    let finish_app = app.clone();
    let mut last_report = Instant::now();
    let mut downloaded: u64 = 0;
    let mut total: Option<u64> = None;
    let bytes = {
        let result = update
            .download(
                &mut |chunk, content_length| {
                    // The callback gets the chunk's length and, when the server sent it,
                    // the whole file's. Accumulating is what makes "so far".
                    downloaded += chunk as u64;
                    total = content_length;
                    if last_report.elapsed() < PROGRESS_INTERVAL {
                        return;
                    }
                    last_report = Instant::now();
                    let snapshot = edit(&app, |u| {
                        if u.cancelled {
                            return None;
                        }
                        u.downloaded = downloaded;
                        u.total = total;
                        u.seq = u.seq.wrapping_add(1);
                        Some(u.snapshot())
                    });
                    if let Some(snapshot) = snapshot {
                        let _ = app.emit(UPDATE_EVENT, snapshot);
                    }
                },
                move || {
                    let _ = announce(&finish_app, |u| {
                        if !u.cancelled {
                            u.phase = Phase::Verifying;
                        }
                    });
                },
            )
            .await;
        match result {
            Ok(bytes) => bytes,
            Err(err) => {
                eprintln!("soapbot: update download failed: {err}");
                announce(&app, |u| {
                    u.phase = Phase::Failed;
                    u.detail = Some(failure_text("下载失败", &err));
                });
                return;
            }
        }
    };

    // Decided under the lock, against `cancelled`: either the download was cancelled a
    // moment ago and this stops here, or the phase moves on and a cancellation that
    // arrives next is refused. Without the pairing, "取消" could lose a race by a few
    // microseconds and the installer would start anyway.
    let proceeding = edit(&app, |u| {
        if u.cancelled {
            return false;
        }
        u.phase = Phase::Installing;
        true
    });
    if !proceeding {
        return;
    }
    announce(&app, |_| ());
    if let Err(err) = remember_update_attempt(&app, &version) {
        eprintln!("soapbot: could not record the update attempt: {err}");
    }
    if let Err(err) = update.install(&bytes) {
        eprintln!("soapbot: update install failed: {err}");
        // `on_before_exit` has already stopped the owned backend by now, and no
        // installer is coming to replace it.
        bring_back_backend(&app);
        announce(&app, |u| {
            u.phase = Phase::Failed;
            u.detail = Some(failure_text("安装失败", &err));
        });
        return;
    }
    // Windows: `install()` launches the NSIS updater with `/P /UPDATE /R` and then calls
    // `std::process::exit(0)` — this process is already gone before the next statement,
    // and the installer relaunches us with `/R`. Nothing after that call can run, so the
    // last line the page is told is the one above. Other platforms return from install
    // and must restart themselves.
    #[cfg(not(windows))]
    {
        announce(&app, |u| {
            u.detail = Some(format!("已安装 {version}，正在重启…"));
        });
        app.restart();
    }
}

/// The one line a failure is reduced to. The plugin's own message can carry the download
/// URL and the machine's temporary paths: it goes to stderr, the page gets a label.
fn failure_text(step: &str, error: &tauri_plugin_updater::Error) -> String {
    use tauri_plugin_updater::Error;
    match error {
        Error::Minisign(_)
        | Error::Base64(_)
        | Error::SignatureUtf8(_) => "安装包签名校验未通过，已放弃安装".into(),
        Error::SignedVersionMismatch { .. } | Error::MissingSignedVersion => {
            "安装包签的版本号与更新清单不一致，已放弃安装".into()
        }
        _ => format!("{step}：{}", error_label(error)),
    }
}

/// Short, self-authored name of an updater failure. Every variant that exists on this
/// platform is listed, so a variant added to the plugin is a missing arm here; the
/// wildcard stays because the enum is `#[non_exhaustive]`, and it must never fall back
/// to the plugin's message (an earlier version did, truncated to 40 characters).
fn error_label(error: &tauri_plugin_updater::Error) -> &'static str {
    use tauri_plugin_updater::Error;
    match error {
        Error::EmptyEndpoints => "更新通道未配置",
        Error::InsecureTransportProtocol => "更新通道未使用加密传输",
        Error::ReleaseNotFound => "更新通道上没有可用的发布",
        Error::Reqwest(_) | Error::Network(_) => "网络请求失败或超时",
        Error::Io(_) => "本机文件读写失败",
        Error::FailedToDetermineExtractPath
        | Error::TempDirNotOnSameMountPoint
        | Error::TempDirNotFound => "无法准备安装所需的临时目录",
        Error::InvalidUpdaterFormat | Error::BinaryNotFoundInArchive => {
            "下载到的不是可安装的安装包"
        }
        Error::TargetNotFound(_) | Error::TargetsNotFound(_) => "这个平台没有对应的安装包",
        Error::UnsupportedArch | Error::UnsupportedOs => "这个系统或架构不支持自更新",
        Error::Serialization(_) | Error::Semver(_) | Error::UrlParse(_) | Error::FormatDate => {
            "更新清单格式不对"
        }
        Error::Http(_)
        | Error::InvalidHeaderValue(_)
        | Error::InvalidHeaderName(_) => "更新请求构造失败",
        Error::AuthenticationFailed => "提权被取消",
        Error::DebInstallFailed | Error::PackageInstallFailed => "软件包安装失败",
        Error::PreviousAppNotRestored(_) => "安装失败，且旧版本没有放回原处",
        Error::Tauri(_) => "壳内部错误",
        Error::Minisign(_)
        | Error::Base64(_)
        | Error::SignatureUtf8(_)
        | Error::SignedVersionMismatch { .. }
        | Error::MissingSignedVersion => "签名校验未通过",
        _ => "未知错误",
    }
}

/// The file is two version numbers and nothing else: written right before the installer
/// is launched, read and deleted at the next start. Without it the relaunched shell has
/// no way to tell "the update landed" from "the installer never ran" — both look like an
/// ordinary launch of whatever version happens to be on disk.
fn update_marker_path(app: &AppHandle) -> Option<PathBuf> {
    app.path()
        .app_cache_dir()
        .ok()
        .map(|dir| dir.join("update-attempt"))
}

fn remember_update_attempt(app: &AppHandle, target: &str) -> std::io::Result<()> {
    let Some(path) = update_marker_path(app) else {
        return Ok(());
    };
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let from = edit(app, |u| u.current.clone());
    std::fs::write(path, format!("{from}\n{target}\n"))
}

/// Read once, at startup: did the update the previous run launched land?
fn startup_note(app: &AppHandle) -> Option<StartupNote> {
    let path = update_marker_path(app)?;
    let marker = std::fs::read_to_string(&path).ok()?;
    let _ = std::fs::remove_file(&path);
    let current = app.package_info().version.to_string();
    match classify_attempt(&marker, &current)? {
        Attempt::Completed { from } => Some(StartupNote::Updated { from }),
        Attempt::Incomplete { target } => Some(StartupNote::Incomplete { target }),
    }
}

#[derive(Debug, PartialEq, Eq)]
enum Attempt {
    /// The installer relaunched the new version.
    Completed { from: String },
    /// The installer was started from this very version, and this is still it.
    Incomplete { target: String },
}

/// Turn a marker's contents into what to say about it, given the version now running.
/// `None` for anything that is not a marker this shell could have written, or that
/// describes a pair of versions this run is not part of.
fn classify_attempt(marker: &str, running: &str) -> Option<Attempt> {
    let mut lines = marker.lines();
    let (from, target) = (lines.next()?, lines.next()?);
    if ![from, target, running].into_iter().all(is_version_like) {
        return None;
    }
    if target == running {
        Some(Attempt::Completed {
            from: from.to_string(),
        })
    } else if from == running {
        Some(Attempt::Incomplete {
            target: target.to_string(),
        })
    } else {
        None
    }
}

/// A version number and nothing else. The marker is a file this shell wrote, but what
/// the shell page then shows is derived from its contents — so the contents are
/// constrained to the shape a version has before they reach a page.
fn is_version_like(text: &str) -> bool {
    !text.is_empty()
        && text.len() <= 32
        && text
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"+-.".contains(&byte))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_command_is_only_available_from_the_windows_it_names() {
        assert!(window_allowed("main", &[MAIN_WINDOW]));
        assert!(window_allowed("updater", &[MAIN_WINDOW, UPDATER_WINDOW]));
        assert!(!window_allowed("updater", &[MAIN_WINDOW]));
        assert!(!window_allowed("main", &[UPDATER_WINDOW]));
        assert!(!window_allowed("panel", &[MAIN_WINDOW, UPDATER_WINDOW]));
    }

    #[test]
    fn a_listening_port_is_never_started_again() {
        assert_eq!(spawn_decision(true, true), SpawnDecision::AlreadyRunning);
        assert_eq!(spawn_decision(true, false), SpawnDecision::AlreadyRunning);
    }

    #[test]
    fn a_missing_binary_does_not_fake_a_backend() {
        assert_eq!(spawn_decision(false, false), SpawnDecision::NoSidecar);
    }

    #[test]
    fn an_idle_port_with_a_sidecar_becomes_ours() {
        assert_eq!(spawn_decision(false, true), SpawnDecision::Spawn);
    }

    #[test]
    fn an_unparsable_address_reads_as_closed() {
        assert!(!port_open("not-a-socket", Duration::from_millis(10)));
    }

    #[test]
    fn a_closed_port_reads_as_closed() {
        // Port 1 on loopback is never a soapbot backend.
        assert!(!port_open("127.0.0.1:1", Duration::from_millis(50)));
    }

    #[test]
    fn the_health_shape_is_accepted() {
        let response = "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n\
                        x-soapbot-panel: soapbot\r\n\r\n\
                        {\"status\":\"ok\",\"version\":\"0.1.0\",\"uptime_seconds\":1.0}";
        assert!(looks_like_soapbot(response));
    }

    #[test]
    fn any_other_listener_on_the_port_is_rejected() {
        // The measured S-FE-07 shape: something answers, but it is not this API.
        assert!(!looks_like_soapbot(
            "HTTP/1.1 200 OK\r\ncontent-type: text/html\r\n\r\n<html>not soapbot</html>"
        ));
        assert!(!looks_like_soapbot("HTTP/1.1 404 Not Found\r\n\r\n{}"));
        assert!(!looks_like_soapbot(""));
    }

    #[test]
    fn every_update_entry_is_the_same_action() {
        // The tray and the menu bar share one id for "检查更新", so they cannot drift
        // into two handlers — which is how the tray item ended up as the only entry.
        assert_eq!(menu_action(MENU_UPDATE), Some(MenuAction::CheckUpdate));
        assert_eq!(menu_action("open"), Some(MenuAction::Open));
        assert_eq!(menu_action("copy"), Some(MenuAction::CopyRestart));
        assert_eq!(menu_action("quit"), Some(MenuAction::Quit));
    }

    #[test]
    fn an_unknown_menu_item_does_nothing() {
        assert_eq!(menu_action("update-all"), None);
        assert_eq!(menu_action(""), None);
    }

    #[test]
    fn only_a_resting_phase_accepts_new_work() {
        for phase in [
            Phase::Checking,
            Phase::Downloading,
            Phase::Verifying,
            Phase::Installing,
        ] {
            assert!(phase.busy(), "{phase:?} is running");
        }
        for phase in [Phase::Idle, Phase::UpToDate, Phase::Available, Phase::Failed] {
            assert!(!phase.busy(), "{phase:?} is resting");
        }
    }

    #[test]
    fn a_relaunched_new_version_completed_the_update() {
        assert_eq!(
            classify_attempt("0.1.2\n0.1.3\n", "0.1.3"),
            Some(Attempt::Completed {
                from: "0.1.2".into()
            })
        );
    }

    #[test]
    fn the_same_version_after_an_attempt_means_it_did_not_land() {
        assert_eq!(
            classify_attempt("0.1.2\n0.1.3\n", "0.1.2"),
            Some(Attempt::Incomplete {
                target: "0.1.3".into()
            })
        );
    }

    #[test]
    fn a_marker_about_other_versions_says_nothing() {
        // The installer was launched, but the machine then got a different version by
        // some other route: the marker is stale, not evidence about this run.
        assert_eq!(classify_attempt("0.1.2\n0.1.3\n", "0.2.0"), None);
    }

    #[test]
    fn a_marker_that_is_not_two_versions_is_ignored() {
        assert_eq!(classify_attempt("", "0.1.2"), None);
        assert_eq!(classify_attempt("0.1.2\n", "0.1.2"), None);
        assert_eq!(classify_attempt("\n0.1.3\n", "0.1.3"), None);
        // Anything that is not shaped like a version must not reach a page, however it
        // got into the file.
        assert_eq!(classify_attempt("0.1.2\n0.1.3 or later\n", "0.1.3"), None);
        assert_eq!(
            classify_attempt(&format!("0.1.2\n{}\n", "9".repeat(40)), "0.1.3"),
            None
        );
    }

    #[test]
    fn a_version_is_letters_digits_and_three_punctuation_marks() {
        assert!(is_version_like("0.1.2"));
        assert!(is_version_like("1.0.0-beta.1+build.2"));
        assert!(!is_version_like(""));
        assert!(!is_version_like("0.1.2 "));
        assert!(!is_version_like("0.1.2\n0.1.3"));
        assert!(!is_version_like("版本"));
    }

    #[test]
    fn a_failure_is_told_as_a_label_with_its_step() {
        use tauri_plugin_updater::Error;
        assert_eq!(
            failure_text("下载失败", &Error::Network("declined".into())),
            "下载失败：网络请求失败或超时"
        );
        assert_eq!(
            failure_text("检查失败", &Error::ReleaseNotFound),
            "检查失败：更新通道上没有可用的发布"
        );
        assert_eq!(
            failure_text(
                "检查失败",
                &Error::TargetNotFound("windows-x86_64".into())
            ),
            "检查失败：这个平台没有对应的安装包"
        );
        assert_eq!(
            failure_text("检查失败", &Error::InsecureTransportProtocol),
            "检查失败：更新通道未使用加密传输"
        );
        assert_eq!(
            failure_text("安装失败", &Error::TempDirNotFound),
            "安装失败：无法准备安装所需的临时目录"
        );
    }

    #[test]
    fn a_failed_signature_is_named_as_such_not_as_a_download_problem() {
        use tauri_plugin_updater::Error;
        // The download itself succeeded; "下载失败" sent people looking at their network
        // when the thing that refused the package was the pinned key.
        for error in [
            Error::SignatureUtf8("not base64".into()),
            Error::MissingSignedVersion,
            Error::SignedVersionMismatch {
                signed: "0.1.2".into(),
                announced: "0.1.3".into(),
            },
        ] {
            let text = failure_text("下载失败", &error);
            assert!(!text.contains("下载失败"), "{text}");
            assert!(!text.contains("0.1.3"), "{text}");
        }
    }

    #[test]
    fn a_failure_never_shows_the_plugin_message() {
        use tauri_plugin_updater::Error;
        // A network error's payload is the URL that was being fetched, and a URL can
        // carry a query string nobody wants on a screenshot.
        let error = Error::Network("GET http://127.0.0.1:8765/setup.exe?session=abc123".into());
        let text = failure_text("下载失败", &error);
        assert!(!text.contains("abc123"), "{text}");
        assert!(!text.contains("http"), "{text}");
    }
}
