import { onScopeDispose, ref, toValue, watch, type MaybeRefOrGetter, type Ref } from 'vue'

import type { AuthStatus } from '@/api/client'

/**
 * Which signed-in identity the kept-alive pages were built under.
 *
 * Every page lives inside one `<KeepAlive>` (``AppShell``) and so keeps its state for
 * as long as the tab lives: the conversation the chat page has open, a half-written
 * config, whatever ``useAsync`` last loaded. That state belongs to the identity that
 * loaded it. Nothing tied the two together, so after one account signed out and
 * another signed in on the same browser profile, the chat page came back from the
 * cache with the first account's conversation and draft, and a panel page showed data
 * the new role might not be allowed to read.
 *
 * The shell keys its page tree by this epoch. Each change of identity starts a new
 * one, which unmounts every cached page; the next render builds them again under the
 * new session. One mechanism for every page, including the ones not written yet.
 */
export const identityEpoch = ref(0)

/**
 * What makes "the same identity": the account, and the role its token carries. A
 * subject whose role changed since the cached pages were loaded may no longer be
 * allowed to read them.
 */
export function identityKey(status: AuthStatus | null): string {
  if (!status) return ''
  if (status.mode === 'token') return `token:${status.subject}:${status.role}`
  if (status.mode === 'loopback') return `loopback:${status.role}`
  return ''
}

type Hook = () => void

/** Module-level state that outlives components, dropped with the pages. */
const hooks = new Set<Hook>()

/**
 * Run `hook` on every change of identity. For state that is not a component's to lose
 * (the ``useAsync`` cache). Returns the function that undoes the registration.
 */
export function onIdentityChange(hook: Hook): () => void {
  hooks.add(hook)
  return () => {
    hooks.delete(hook)
  }
}

/**
 * The live shells' "which identity is current" bookmarks. A shell registers one for
 * as long as it is mounted; ``sessionChanged`` clears them so the status read that
 * follows a login or logout only re-binds, and does not start a second epoch.
 */
const rebinds = new Set<Hook>()

function nextEpoch(): void {
  identityEpoch.value += 1
  for (const hook of hooks) {
    try {
      hook()
    } catch (err) {
      // One hook's failure must not stop the others, nor turn the answered login that
      // got here into a rejected request for the page that sent it.
      console.error('[identity] a change-of-identity hook failed', err)
    }
  }
}

/**
 * A login, a registration or a logout has just been answered: the cookie is now
 * another session's.
 *
 * Called by the API client the moment the answer arrives, before any view acts on
 * it — the chat sign-in page navigates straight to the chat page on success, and the
 * page it lands on must not be the previous account's, even for the moment before
 * the store has read the new session.
 *
 * The shells then start a new epoch and mark their next status read as a re-bind: the
 * read that follows the answer describes the cookie the rebuilt pages already went out
 * with, so it must not start a second epoch. What it cannot cover is the session
 * changing once more *before* that read lands — another tab signing in, a session
 * expiring inside one round trip — which is why the request layer, not the store, is
 * what starts epochs.
 */
export function sessionChanged(): void {
  for (const rebind of rebinds) rebind()
  nextEpoch()
}

/**
 * Start a new epoch whenever `status` names a different identity than before.
 *
 * The first answer only binds. The pages mounted before it already carry that
 * session's data — the cookie went out with their requests whether or not the store
 * knew about it — so rebuilding them then would ask for the same page twice on every
 * load. Every later change of identity is a real one: a sign-in, a sign-out, another
 * account, the same account after a sign-out, a new role.
 */
export function useIdentityEpoch(status: MaybeRefOrGetter<AuthStatus | null>): Ref<number> {
  let bound = toValue(status) === null ? undefined : identityKey(toValue(status))
  /**
   * Set by `sessionChanged`: an epoch has already started, and the status read that
   * follows describes the session the rebuilt pages went out with. So that read must
   * only bind, even when it names the same identity as before (a re-login as the same
   * account) — the old code cleared `bound` instead, and a same-identity read then
   * never re-bound it (the watcher saw no change), so the next real change to
   * signed-out was swallowed as "still unbound".
   */
  let rebindPending = false
  let rebindTimer: ReturnType<typeof setTimeout> | null = null
  /**
   * How long a re-bind mark waits for the status read that follows an answered
   * request. The read normally lands in milliseconds; if it never lands (the store
   * read failed, or a newer read superseded it), the mark must not stay set — a later
   * real change would otherwise be consumed as "just re-binding" and skip its epoch.
   * A read slower than this only costs a second rebuild at worst, which is a rebuild.
   */
  const REBIND_PENDING_MS = 1_000
  const rebind = () => {
    rebindPending = true
    if (rebindTimer !== null) clearTimeout(rebindTimer)
    rebindTimer = setTimeout(() => {
      rebindTimer = null
      rebindPending = false
    }, REBIND_PENDING_MS)
  }
  rebinds.add(rebind)
  onScopeDispose(() => {
    rebinds.delete(rebind)
    if (rebindTimer !== null) clearTimeout(rebindTimer)
  })
  watch(
    // The whole object, not only its key: every status read stores a fresh object, so
    // this fires even when the identity did not change and can consume `rebindPending`.
    () => toValue(status),
    (next) => {
      const key = identityKey(next)
      if (rebindPending || bound === undefined) {
        rebindPending = false
        bound = key
        return
      }
      if (key === bound) return
      bound = key
      nextEpoch()
    },
    // Before the next render, not after: the key has to change in the same tick the
    // store does, or the stale page gets one more frame.
    { flush: 'sync' },
  )
  return identityEpoch
}
