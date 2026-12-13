/**
 * The two Tauri calls these pages need, without `withGlobalTauri`.
 *
 * `withGlobalTauri` puts the whole IPC API on `window.__TAURI__` for every script in the
 * webview. That is convenient for a shell with no bundler, which is why it was on, and it
 * is also the thing the 2026 Tauri ACL advisories point at: an injected script does not
 * need to find a command it can abuse — the API that reaches every command is already
 * there. This file exposes only `invoke` and `listen`, and only the two event messages
 * the pages actually use.
 *
 * `window.__TAURI_INTERNALS__` is what Tauri's own `@tauri-apps/api` sits on. It is not a
 * public contract, so the version that ships it is pinned in Cargo.toml and the desktop
 * gate checks that both pages load this shim before their own script.
 */
;(function () {
  const internals = window.__TAURI_INTERNALS__

  function invoke(command, args) {
    if (!internals || typeof internals.invoke !== 'function') {
      return Promise.reject(new Error('Tauri IPC is unavailable in this page'))
    }
    return internals.invoke(command, args)
  }

  async function listen(event, handler) {
    if (!internals || typeof internals.transformCallback !== 'function') {
      throw new Error('Tauri event IPC is unavailable in this page')
    }
    const handlerId = internals.transformCallback(handler)
    await invoke('plugin:event|listen', {
      event,
      target: { kind: 'Any' },
      handler: handlerId,
    })
    return async function unlisten() {
      await invoke('plugin:event|unlisten', { event, eventId: handlerId })
    }
  }

  window.soapbotTauri = { invoke, listen }
})()
