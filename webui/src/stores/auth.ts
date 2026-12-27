import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { ApiError, api } from '@/api/client'
import type { AuthStatus } from '@/api/client'
import { clearAllDrafts } from '@/lib/drafts'

/**
 * Session state for the panel.
 *
 * Login state comes from the server's /api/auth/status, which reads an HttpOnly
 * cookie. The store keeps no credential of its own. Loopback read access and a real
 * session are displayed differently: with strict auth on, the former cannot change
 * anything, and the UI must not make it look like a signed-in operator.
 */
export const useAuthStore = defineStore('auth', () => {
  const status = ref<AuthStatus | null>(null)
  const error = ref('')
  const busy = ref(false)
  const dialogOpen = ref(false)

  const hasToken = computed(() => mode.value === 'token')
  const mode = computed(() => status.value?.mode ?? 'none')
  const authenticated = computed(() => mode.value === 'token' || mode.value === 'loopback')
  const canLogin = computed(() => Boolean(status.value?.login_available))
  const role = computed(() => status.value?.role ?? 'anonymous')
  /**
   * Whether this session may read the authority lists (who is owner/admin/member).
   *
   * ADMIN floor, matching ``/api/access`` (audit S-AIM-07). Members used to see the
   * lists; a directory of which QQ numbers hold power is an enumeration target, so
   * below admin the server sends empty lists plus ``lists_restricted`` and the page
   * says so instead of rendering "not configured".
   */
  const canReadAuthority = computed(
    () => role.value === 'admin' || role.value === 'owner',
  )
  /**
   * Whether this session may change who holds which role.
   *
   * OWNER only (audit S-AUTH-11). At an ADMIN floor an admin could add their own
   * number to ``owners`` and restart into the owner role. The server enforces it;
   * this only decides whether to show an editable form. A member or admin who sees a
   * working form that answers 403 reads the page as broken rather than as a
   * permission boundary.
   */
  const canEditAuthority = computed(() => role.value === 'owner')
  /** Admin and above may delete a single memory row; the server enforces the same floor. */
  const canManageMemory = computed(
    () => role.value === 'admin' || role.value === 'owner',
  )

  /**
   * Whether the current `error` came from a failed login attempt.
   *
   * A 401 on `/api/auth/login` also dispatches the global unauthorized event, whose
   * handler ends in `refresh()` and then `openDialog()`. Both used to overwrite the
   * reason `login()` had just written, so typing a wrong bootstrap token produced a
   * login dialog with no explanation at all.
   */
  let loginErrorPending = false

  /**
   * Which status request is current.
   *
   * `refresh` runs on mount, after a login, and from the 401 handler. The 401 handler's
   * can start while a login is in flight; its answer then describes the session from
   * *before* the login, and arriving last it replaced the fresh one — the panel showed
   * a signed-in session as signed out, or opened the login dialog over it.
   */
  let refreshSeq = 0

  /**
   * True from a sign-out the server confirmed until the next sign-in.
   *
   * Signing out rebuilds every page for the identity that is gone (``lib/identity.ts``).
   * Each rebuilt page then asks for its data and is answered 401 — correctly, and
   * visibly enough through the shell's "not authenticated" banner and the page's own
   * empty state. The 401 handler has nothing to add to that; without this flag it
   * opened the login dialog over the page the user had just chosen to leave.
   *
   * It is cleared the moment any status read shows a session, so a sign-in through the
   * chat page (which never calls `login()` here) restores the handler just the same.
   */
  let signedOutOnPurpose = false

  async function refresh(): Promise<void> {
    const mine = ++refreshSeq
    try {
      const next = await api.authStatus()
      if (mine !== refreshSeq) return
      status.value = next
      // Whoever is signed in now signed in on purpose, after the sign-out or without one.
      if (authenticated.value) signedOutOnPurpose = false
    } catch (err) {
      if (mine !== refreshSeq) return
      // 401 here means the stored token is dead; the request layer already cleared it.
      status.value = null
      if (!loginErrorPending) {
        error.value = err instanceof ApiError ? err.message : String(err)
      }
    }
  }

  /**
   * The API has answered a request that set or cleared the session cookie — from this
   * store's dialog, or from the chat sign-in page, which does not go through the store.
   * What the store held about the session is stale until it asks again.
   *
   * The flag is set from the answer itself, for both kinds: a sign-in the server
   * accepted restores the 401 handler even if the read below then fails, and a
   * sign-out quiets it even if that read never completes.
   */
  async function sessionAnswered(signedOut: boolean): Promise<void> {
    signedOutOnPurpose = signedOut
    // Drafts are plaintext and readable by the next account on this browser profile:
    // any answered sign-out (panel header, chat page, revoke-all) drops them all.
    if (signedOut) clearAllDrafts()
    await refresh()
  }

  /**
   * Re-entrancy guard for the 401 handler.
   *
   * The handler's job is to call `refresh()`, and `refresh()` calls `/api/auth/status` —
   * which, when the session is genuinely gone, answers 401 and dispatches the very event
   * that started this. Without a guard that is an unbounded loop: every iteration is a
   * request, so an expired cookie turns one page load into a request storm against a
   * server that is already telling us to stop.
   *
   * A plain flag is enough because the loop is synchronous in its trigger: the nested
   * dispatch happens while the outer call is still awaiting, so the flag is still set.
   */
  const recovering = ref(false)

  /**
   * The single place that reacts to a 401.
   *
   * One refresh attempt, then either the session is back (transient expiry, clock skew)
   * or the login dialog opens. It never retries: a second automatic attempt would be
   * indistinguishable from the loop above, and the operator can always press the button.
   */
  async function handleUnauthorized(): Promise<void> {
    // The pages were just rebuilt for an empty session; their 401s are the expected
    // answer, not a session that expired under the user.
    if (signedOutOnPurpose) return
    // A sign-in is in flight: that 401 belongs to the session before it. Opening the
    // dialog over a login that is about to succeed (or is about to report its own
    // failure) is the flash this handler used to cause.
    if (recovering.value || busy.value) return
    recovering.value = true
    try {
      await refresh()
      // Re-checked after the await: a sign-out may have been confirmed while the read
      // was in flight (logout()'s own refresh replaces this one), and the dialog must
      // not open right after the user asked to leave.
      if (!authenticated.value && !busy.value && !signedOutOnPurpose) openDialog()
    } finally {
      recovering.value = false
    }
  }

  async function login(initToken: string): Promise<boolean> {
    busy.value = true
    error.value = ''
    loginErrorPending = false
    const startedOpen = dialogOpen.value
    try {
      await api.login(initToken.trim())
      // The response still carries access_token for scripts. The panel ignores it:
      // login set the HttpOnly cookie, and /api/auth/status is the source of truth.
      signedOutOnPurpose = false
      dialogOpen.value = false
      await refresh()
      return true
    } catch (err) {
      // The dialog was closed while the request ran (Cancel, or the browser Back button):
      // open when it started, closed now. Nothing on screen is waiting for the reason,
      // and keeping it meant the next dialog opened showing an "invalid token" error for
      // an attempt the operator had left.
      if (startedOpen && !dialogOpen.value) return false
      error.value = err instanceof ApiError ? err.message : String(err)
      loginErrorPending = true
      return false
    } finally {
      busy.value = false
    }
  }

  /**
   * Sign out on the server, which revokes the token and clears both cookies.
   *
   * There is no local credential to delete any more, so a failed request leaves the
   * browser signed in — that is the honest outcome. `refresh()` still runs so the UI
   * reflects whatever the server actually decided.
   */
  async function logout(): Promise<void> {
    try {
      await api.logout()
      // Only after the server confirmed the sign-out: a failed request can mean the
      // session is still alive (network down), and wiping the user's plaintext drafts
      // for a sign-out that did not happen is data loss. On success the answered
      // request's `sessionChanged` relay clears them too; this covers a store used
      // without the shell.
      clearAllDrafts()
    } catch {
      // fallback: server unreachable or the session was already dead. There is no
      // local credential to clear, so refresh() below shows whatever the server
      // actually decided instead of pretending the logout succeeded.
    } finally {
      // Set here too, not only through the shell's relay of the answered request:
      // this is the one place every sign-out from the panel's own controls goes
      // through. If the server could not be reached and the session is still alive,
      // `refresh()` below reads it back and releases the flag.
      signedOutOnPurpose = true
      status.value = null
      void refresh()
    }
  }

  function openDialog(): void {
    if (!loginErrorPending) error.value = ''
    dialogOpen.value = true
  }

  function closeDialog(): void {
    dialogOpen.value = false
    loginErrorPending = false
  }

  return {
    status,
    error,
    busy,
    dialogOpen,
    hasToken,
    mode,
    authenticated,
    canLogin,
    role,
    canReadAuthority,
    canEditAuthority,
    canManageMemory,
    refresh,
    handleUnauthorized,
    sessionAnswered,
    login,
    logout,
    openDialog,
    closeDialog,
  }
})
