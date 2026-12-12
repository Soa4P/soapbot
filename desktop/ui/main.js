/**
 * Probe the local panel and either hand over to it or explain why it is not there.
 *
 * No framework and no build step: this document is three elements and one fetch. A
 * bundler here would add a second toolchain to a shell whose whole job is "open a URL".
 *
 * The probe is deliberately short (1.5 s). A localhost connection either answers in
 * milliseconds or is not listening at all; waiting longer only delays the explanation.
 */

const DEFAULT_PANEL = 'http://127.0.0.1:6185'
const PROBE_TIMEOUT_MS = 1500

const shell = document.getElementById('shell')
const statusLine = document.getElementById('status-line')
const offline = document.getElementById('card-offline')
const online = document.getElementById('card-online')
const commandEl = document.getElementById('command')
const hintLine = document.getElementById('hint-line')
const updateLine = document.getElementById('update-line')

/** `window.__TAURI__` exists because `withGlobalTauri` is on in tauri.conf.json. */
const tauri = window.__TAURI__

let panel = DEFAULT_PANEL

function setState(state, message) {
  shell.dataset.state = state
  statusLine.textContent = message
  offline.hidden = state !== 'offline'
  online.hidden = state !== 'online'
}

/**
 * 后端由壳拉起后需要几秒到几十秒启动（Python 冻结体 + SQLite 迁移）。离线时
 * 自动每 2 秒重探一次、最多 90 秒并显示已等待时长——操作者不必盯着「重新检测」
 * 手动点。超时后停回手动模式，避免无限轮询掩盖「服务真的没起来」这个事实。
 */
let autoPollTimer = null
const AUTO_POLL_INTERVAL_MS = 2000
const AUTO_POLL_MAX_MS = 90_000

function startAutoPoll() {
  if (autoPollTimer !== null) return
  const startedAt = Date.now()
  autoPollTimer = setInterval(() => {
    const waited = Math.round((Date.now() - startedAt) / 1000)
    if (waited > AUTO_POLL_MAX_MS / 1000) {
      clearInterval(autoPollTimer)
      autoPollTimer = null
      setState('offline', '等待超时——请确认服务已安装，或点「重新检测」')
      return
    }
    void probe(`后端启动中…（已等待 ${waited} 秒，自动重试）`)
  }, AUTO_POLL_INTERVAL_MS)
}

function stopAutoPoll() {
  if (autoPollTimer !== null) {
    clearInterval(autoPollTimer)
    autoPollTimer = null
  }
}

/**
 * Ask the shell to prove the listener on 6185 is soapbot (S-FE-07).
 *
 * The old probe used `fetch(..., {mode:'no-cors'})`, which answers only "something
 * accepted the request": any local process that won the port looked identical to the
 * real backend, and the window then navigated to it. The shell now sends a real
 * health request and requires soapbot's status line, header and body shape. Returns
 * null when there is no shell (page opened directly in a browser), so the fallback
 * stays available for development.
 */
async function probeIdentity() {
  if (!tauri?.core?.invoke) return null
  try {
    return await tauri.core.invoke('probe_panel')
  } catch (error) {
    console.error('panel identity probe failed', error)
    return null
  }
}

async function probe(statusMessage = '正在检查本机服务…') {
  setState('probing', statusMessage)
  const verdict = await probeIdentity()
  if (verdict) {
    if (verdict.ok) {
      stopAutoPoll()
      setState('online', '服务已就绪')
    } else {
      // The reason is self-authored by the shell; never echo a remote string here.
      console.error('panel identity mismatch', verdict.reason)
      setState('offline', String(verdict.reason || '本机服务不是 soapbot 面板'))
      startAutoPoll()
    }
    return
  }
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS)
  try {
    // Browser-only fallback: without the shell's invoke bridge there is no way to
    // read the response (the panel sends no CORS headers for this origin), so this
    // only proves "something answered". The packaged shell never takes this path.
    await fetch(`${panel}/api/health`, {
      signal: controller.signal,
      mode: 'no-cors',
      cache: 'no-store',
    })
    stopAutoPoll()
    setState('online', '服务已就绪')
  } catch (error) {
    console.error('health probe failed', error)
    setState('offline', '本机服务没有响应')
    startAutoPoll()
  } finally {
    clearTimeout(timer)
  }
}

async function copyCommand() {
  const text = commandEl.textContent ?? ''
  try {
    await navigator.clipboard.writeText(text)
    hintLine.textContent = '已复制。粘贴到终端执行，然后点「重新检测」。'
  } catch (error) {
    console.error('clipboard write failed', error)
    hintLine.textContent = '复制失败，请手动选中上面的命令。'
  }
}

document.getElementById('retry').addEventListener('click', () => {
  void probe()
})

document.getElementById('open').addEventListener('click', async () => {
  // Re-probe at the moment of navigation, not just at page load. The boot probe can be
  // minutes old; if the backend died and another process took the port in between,
  // navigating now would hand a trusted window to whatever is listening — the exact
  // S-FE-07 shape. `null` means there is no shell bridge (page opened in a browser),
  // where the probe cannot run at all and navigation is the development fallback.
  const verdict = await probeIdentity()
  if (verdict === null || verdict.ok) {
    window.location.replace(panel)
    return
  }
  void probe()
})

document.getElementById('copy').addEventListener('click', () => {
  void copyCommand()
})

/**
 * 显示壳推来的更新通道进度。
 *
 * 壳已经决定过一次更新的成败（含签名校验），所以这里不做任何判断：文案原样显示，
 * 只确保状态行在第一次事件时出现。检查是显式的（托盘菜单），因此这一行不会自己
 * 冒出来，也不会在检查结束后自动消失——「已是最新版本」本身就是终态信息。
 */
function showUpdate(line) {
  updateLine.textContent = String(line ?? '')
  updateLine.hidden = false
}

async function init() {
  if (tauri?.core?.invoke) {
    try {
      panel = await tauri.core.invoke('panel_url')
      commandEl.textContent = await tauri.core.invoke('restart_hint')
    } catch (error) {
      console.error('tauri invoke failed, using defaults', error)
    }
    // Both listeners are wrapped: `core:event` is a capability, and a capability can go
    // missing. It did once — no capability file shipped, `listen` rejected, and because
    // these calls used to sit outside a try the whole init aborted before the probe ran:
    // the window sat on "正在检查本机服务…" forever, even with a healthy backend. A
    // missing permission must degrade to "no update status line", not to a dead shell.
    try {
      // The tray's "复制重启命令" cannot reach the clipboard itself without a plugin, so
      // it asks this page to do it — the page is already allowed to.
      await tauri.event?.listen?.('soapbot://copy-restart', (event) => {
        commandEl.textContent = event.payload
        void copyCommand()
      })
    } catch (error) {
      console.error('copy-restart listener unavailable', error)
    }
    try {
      // 壳的「检查更新」是显式动作，事件可能在 init 之前就发出（用户点了托盘）。
      // Tauri 的 event 系统对已发出的事件不等订阅者，所以首帧先留空、之后的每条都显示。
      await tauri.event?.listen?.('soapbot://update', (event) => {
        showUpdate(event.payload)
      })
    } catch (error) {
      console.error('update listener unavailable', error)
    }
  }
  document.getElementById('port').textContent = new URL(panel).port || '6185'
  void probe()
}

void init()
