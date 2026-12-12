/**
 * Show the shell's update flow: check → offer → download → verify → install.
 *
 * The shell owns the state and sends the whole of it every time it changes; this page
 * draws the newest snapshot it has seen and asks the shell for it on load, so an event
 * that fired before the page was ready is never the only copy.
 */

const UPDATE_EVENT = 'soapbot://update'

/** `window.__TAURI__` exists because `withGlobalTauri` is on in tauri.conf.json. */
const tauri = window.__TAURI__

const currentEl = document.getElementById('current')
const statusEl = document.getElementById('status')
const detailEl = document.getElementById('detail')
const progressEl = document.getElementById('progress')
const installBtn = document.getElementById('install')
const cancelBtn = document.getElementById('cancel')
const retryBtn = document.getElementById('retry')

const MIB = 1024 * 1024

/** `seq` of the last snapshot drawn. Events and the initial fetch can arrive in any order. */
let drawn = -1

function mib(bytes) {
  return `${(bytes / MIB).toFixed(1)} MiB`
}

/**
 * One snapshot → one screen. Pure: the same status always yields the same DOM values,
 * which is what makes an out-of-order redraw harmless.
 */
function view(status) {
  const version = status.version ?? ''
  const base = {
    detail: status.detail ?? '',
    progress: null,
    install: false,
    cancel: false,
    retry: false,
  }
  switch (status.phase) {
    case 'idle':
      return { ...base, status: '还没有检查过更新。', retry: true }
    case 'checking':
      return { ...base, status: '正在检查更新…' }
    case 'upToDate':
      return { ...base, status: '已是最新版本。', retry: true }
    case 'available':
      return {
        ...base,
        status: `发现新版本 ${version}。`,
        // Not a footnote: the install restarts the app, and on a self-hosted install it
        // restarts the backend with it.
        detail: base.detail || '安装后会自动重启 soapbot。',
        install: true,
      }
    case 'downloading':
      return { ...base, status: `正在下载 ${version}…`, progress: status, cancel: true }
    case 'verifying':
      return {
        ...base,
        status: `正在校验 ${version} 的签名…`,
        progress: status,
      }
    case 'installing':
      return { ...base, status: '签名校验通过，正在启动安装程序…' }
    case 'failed':
      return { ...base, status: '更新没有完成。', retry: true }
    default:
      return { ...base, status: '状态未知。', retry: true }
  }
}

function draw(status) {
  if (!status || !(status.seq > drawn)) return
  drawn = status.seq
  currentEl.textContent = status.current ?? '—'

  const screen = view(status)
  let line = screen.status
  if (screen.progress) {
    const { downloaded, total } = screen.progress
    if (total) {
      progressEl.value = Math.min(100, Math.floor((downloaded / total) * 100))
      line += ` ${mib(downloaded)} / ${mib(total)}`
    } else {
      // No Content-Length: the bar cannot be placed, so it runs and the bytes still count.
      progressEl.removeAttribute('value')
      line += ` ${mib(downloaded)}`
    }
  }
  statusEl.textContent = line
  detailEl.textContent = screen.detail
  detailEl.hidden = !screen.detail
  progressEl.hidden = !screen.progress
  installBtn.hidden = !screen.install
  cancelBtn.hidden = !screen.cancel
  retryBtn.hidden = !screen.retry
}

/** Ask the shell to change the state. A refusal is shown, not swallowed. */
async function request(command) {
  try {
    await tauri.core.invoke(command)
  } catch (error) {
    console.error(`${command} failed`, error)
    statusEl.textContent = '这一下没有生效，请再试一次。'
  }
}

async function init() {
  if (!tauri?.core?.invoke) {
    statusEl.textContent = '这个页面只在 soapbot 桌面壳里可用。'
    return
  }

  // `core:event` is a capability, so listening can fail. It then falls back to asking:
  // slower to update, but the outcome is still shown.
  let live = false
  try {
    const unlisten = await tauri.event?.listen?.(UPDATE_EVENT, (event) => draw(event.payload))
    // A missing event API does not throw here — the optional chain yields undefined — so
    // only a subscription that was really handed back counts, and the rest keep polling.
    live = typeof unlisten === 'function'
  } catch (error) {
    console.error('update listener unavailable, falling back to polling', error)
  }

  // After the listener is registered, never before: anything that changed in between is
  // in this answer, and `seq` settles the order.
  try {
    draw(await tauri.core.invoke('update_status'))
  } catch (error) {
    console.error('update status unavailable', error)
    statusEl.textContent = '读不到更新状态。'
    return
  }
  if (!live) {
    setInterval(async () => {
      try {
        draw(await tauri.core.invoke('update_status'))
      } catch (error) {
        console.error('update status poll failed', error)
      }
    }, 400)
  }

  installBtn.addEventListener('click', () => void request('update_install'))
  cancelBtn.addEventListener('click', () => void request('update_cancel'))
  retryBtn.addEventListener('click', () => void request('update_check'))
}

void init()
