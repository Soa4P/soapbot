/**
 * The 401 handler used to be a loop waiting to happen.
 *
 * Its job is to call `refresh()`, and `refresh()` calls `/api/auth/status` — which
 * answers 401 when the session is genuinely gone, dispatching the same event that
 * started the handler. An expired cookie therefore turned one page load into a request
 * storm. These tests pin "one attempt, never a retry", and the role gate that decides
 * whether the authority form is editable at all.
 */
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: { ...actual.api, authStatus: vi.fn(), login: vi.fn(), logout: vi.fn() },
  }
})

import { ApiError, api } from '@/api/client'
import type { AuthStatus } from '@/api/client'

import { useAuthStore } from './auth'

const mocked = api as unknown as {
  authStatus: ReturnType<typeof vi.fn>
  login: ReturnType<typeof vi.fn>
  logout: ReturnType<typeof vi.fn>
}

function status(overrides: Partial<AuthStatus> = {}): AuthStatus {
  return {
    mode: 'token',
    subject: 'admin',
    role: 'admin',
    expires_at: 0,
    loopback: false,
    login_available: true,
    init_token_generated: false,
    bootstrap_state: 'redeemed',
    bootstrap_path: '',
    ttl_seconds: 3600,
    ...overrides,
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe('auth store 401 handling', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    mocked.authStatus.mockReset()
    mocked.login.mockReset()
    mocked.logout.mockReset()
  })

  it('keeps a failed login reason visible while the 401 handler opens the dialog', async () => {
    const store = useAuthStore()
    mocked.login.mockRejectedValue(new ApiError(401, 'invalid bootstrap token'))
    mocked.authStatus.mockRejectedValue(new ApiError(401, 'unauthorized'))

    expect(await store.login('wrong-token')).toBe(false)
    await store.handleUnauthorized()

    expect(store.dialogOpen).toBe(true)
    expect(store.error).toBe('invalid bootstrap token')
  })

  it('refreshes once even when the refresh itself answers 401', async () => {
    const store = useAuthStore()
    mocked.authStatus.mockImplementation(async () => {
      // Exactly what the request layer does on a 401: dispatch the event, which the
      // shell turns into another handleUnauthorized() call, while this one is awaiting.
      void store.handleUnauthorized()
      throw new ApiError(401, 'unauthorized')
    })

    await store.handleUnauthorized()

    expect(mocked.authStatus).toHaveBeenCalledTimes(1)
    expect(store.dialogOpen).toBe(true)
    expect(store.authenticated).toBe(false)
  })

  it('does not open the dialog when the session survived the refresh', async () => {
    const store = useAuthStore()
    mocked.authStatus.mockResolvedValue(status())

    await store.handleUnauthorized()

    expect(store.dialogOpen).toBe(false)
    expect(store.authenticated).toBe(true)
    expect(store.error).toBe('')
  })

  it('clears the session and reports the reason when refresh fails', async () => {
    const store = useAuthStore()
    mocked.authStatus.mockRejectedValue(new ApiError(500, 'boom'))

    await store.refresh()

    expect(store.status).toBeNull()
    expect(store.error).toBe('boom')
  })

  it('opens the dialog on a failed refresh, replacing the stale error', async () => {
    const store = useAuthStore()
    mocked.authStatus.mockRejectedValue(new ApiError(500, 'boom'))

    await store.handleUnauthorized()

    // `openDialog()` clears `error` on purpose: it is the login form's error slot, and
    // a previous attempt's message must not appear above a fresh form.
    expect(store.dialogOpen).toBe(true)
    expect(store.error).toBe('')
  })

  it('allows a second attempt after the first finished', async () => {
    const store = useAuthStore()
    mocked.authStatus.mockRejectedValue(new ApiError(401, 'unauthorized'))

    await store.handleUnauthorized()
    await store.handleUnauthorized()

    // The guard is re-entrancy, not a permanent lock: a later 401 must still recover.
    expect(mocked.authStatus).toHaveBeenCalledTimes(2)
  })

  // Signing out rebuilds every page for the identity that is gone (`lib/identity.ts`),
  // and each rebuilt page asks for its data and is answered 401. The handler must not
  // read that as a session that expired under the user and pop the login dialog over
  // the page they just chose to leave.
  const anonymous = (): AuthStatus => status({ mode: 'none', subject: '', role: 'anonymous' })

  it('after a sign-out on purpose, the 401s of the rebuilt pages do not open the dialog', async () => {
    const store = useAuthStore()
    mocked.authStatus.mockResolvedValue(anonymous())

    // What the shell relays when the API answers the logout.
    await store.sessionAnswered(true)
    await store.handleUnauthorized()

    expect(store.dialogOpen).toBe(false)
    expect(store.authenticated).toBe(false)
    // Nothing is left to recover, so the status was not read a second time.
    expect(mocked.authStatus).toHaveBeenCalledTimes(1)
  })

  it('a sign-out that could not reach the server leaves stored drafts alone', async () => {
    const store = useAuthStore()
    localStorage.setItem('soapbot.draft.3.qq:group:1', 'half typed')
    mocked.logout.mockRejectedValue(new ApiError(0, 'offline'))
    mocked.authStatus.mockResolvedValue(status())

    await store.logout()

    // The session may still be alive; wiping plaintext for a sign-out that did not
    // happen is data loss.
    expect(localStorage.getItem('soapbot.draft.3.qq:group:1')).toBe('half typed')
    localStorage.clear()
  })

  it('signing out through the store itself quiets the rebuilt pages without any relay', async () => {
    const store = useAuthStore()
    mocked.logout.mockResolvedValue({ ok: true, revoked: true })
    mocked.authStatus.mockResolvedValue(anonymous())

    // The panel's own sign-out button calls this, not sessionAnswered(): the flag has
    // to be set here too, or a 401 from the rebuilt pages still opens the dialog.
    await store.logout()
    await Promise.resolve()
    await store.handleUnauthorized()

    expect(mocked.authStatus).toHaveBeenCalledTimes(1)
    expect(store.dialogOpen).toBe(false)
  })

  it('a sign-out that could not reach the server leaves the session and its 401 handling alone', async () => {
    const store = useAuthStore()
    mocked.logout.mockRejectedValue(new ApiError(0, 'offline'))
    mocked.authStatus.mockResolvedValue(status())

    await store.logout()
    await Promise.resolve()
    // The session is still alive; the next expiry must reach the handler as usual.
    mocked.authStatus.mockResolvedValue(anonymous())
    await store.handleUnauthorized()

    expect(store.dialogOpen).toBe(true)
  })

  it('a sign-in through the dialog restores the 401 handler', async () => {
    const store = useAuthStore()
    mocked.authStatus.mockResolvedValue(anonymous())
    await store.sessionAnswered(true)

    mocked.login.mockResolvedValue({})
    mocked.authStatus.mockResolvedValue(status())
    expect(await store.login('token')).toBe(true)

    // Much later the new session expires: that one is not on purpose.
    mocked.authStatus.mockResolvedValue(anonymous())
    await store.handleUnauthorized()
    expect(store.dialogOpen).toBe(true)
  })

  it('a sign-in elsewhere — the chat page never calls login() here — restores it the same', async () => {
    const store = useAuthStore()
    mocked.authStatus.mockResolvedValue(anonymous())
    await store.sessionAnswered(true)
    await store.handleUnauthorized()
    expect(store.dialogOpen).toBe(false)

    mocked.authStatus.mockResolvedValue(status())
    await store.sessionAnswered(false)

    mocked.authStatus.mockResolvedValue(anonymous())
    await store.handleUnauthorized()
    expect(store.dialogOpen).toBe(true)
  })

  it('a sign-in the server accepted restores the handler even when the read that follows fails', async () => {
    const store = useAuthStore()
    mocked.authStatus.mockResolvedValue(anonymous())
    await store.sessionAnswered(true)

    // The login POST was answered; the status read right after it did not get through.
    mocked.authStatus.mockRejectedValue(new ApiError(500, 'boom'))
    await store.sessionAnswered(false)

    mocked.authStatus.mockResolvedValue(anonymous())
    await store.handleUnauthorized()
    expect(store.dialogOpen).toBe(true)
  })

  it('after a sign-out on loopback, the 401s of the rebuilt pages open no dialog either', async () => {
    const store = useAuthStore()
    // Loopback reads as signed in, so the flag is released as soon as the status is
    // read. What keeps the dialog shut is the handler's own rule: a session that
    // survived the refresh is no reason to open it.
    mocked.authStatus.mockResolvedValue({ ...status(), mode: 'loopback', loopback: true })

    await store.sessionAnswered(true)
    await store.handleUnauthorized()

    expect(store.dialogOpen).toBe(false)
    expect(store.authenticated).toBe(true)
    // The handler did run this time: one read by sessionAnswered, one by the handler.
    expect(mocked.authStatus).toHaveBeenCalledTimes(2)
  })

  it('a sign-out confirmed while a 401 refresh is in flight opens no dialog after it lands', async () => {
    const store = useAuthStore()
    const firstRead = deferred<AuthStatus>()
    mocked.authStatus.mockImplementationOnce(() => firstRead.promise)
    mocked.authStatus.mockResolvedValue(anonymous())

    const handled = store.handleUnauthorized()
    // The logout's own answer arrives while the handler's status read is still out.
    await store.sessionAnswered(true)
    firstRead.resolve(anonymous())
    await handled

    expect(store.dialogOpen).toBe(false)
  })

  it('a sign-out clears every stored draft, from whichever surface it started', async () => {
    const store = useAuthStore()
    localStorage.setItem('soapbot.draft.3.qq:group:1', 'half typed')
    localStorage.setItem('soapbot.draft.3.web:private:account-3', 'unsent')
    localStorage.setItem('soapbot.something-else', 'keep')

    mocked.logout.mockResolvedValue({ ok: true, revoked: true })
    mocked.authStatus.mockResolvedValue(anonymous())
    await store.logout()

    expect(localStorage.getItem('soapbot.draft.3.qq:group:1')).toBeNull()
    expect(localStorage.getItem('soapbot.draft.3.web:private:account-3')).toBeNull()
    expect(localStorage.getItem('soapbot.something-else')).toBe('keep')
    localStorage.clear()
  })

  it('a 401 while a sign-in is in flight leaves the sign-in alone', async () => {
    const store = useAuthStore()
    const signIn = deferred()
    mocked.login.mockImplementation(() => signIn.promise)
    mocked.authStatus.mockResolvedValue(status())
    store.openDialog()

    // A sign-in is in flight when some other request answers 401. The handler used to
    // start a status request against the session from before the sign-in and open the
    // dialog over it.
    const loggingIn = store.login('token')
    await store.handleUnauthorized()
    expect(mocked.authStatus).not.toHaveBeenCalled()
    expect(store.dialogOpen).toBe(true)

    signIn.resolve({})
    expect(await loggingIn).toBe(true)
    expect(store.authenticated).toBe(true)
    expect(store.dialogOpen).toBe(false)
  })

  it('a status answer from before a newer refresh does not overwrite it', async () => {
    const store = useAuthStore()
    const older = deferred()
    const newer = deferred()
    mocked.authStatus
      .mockImplementationOnce(() => older.promise)
      .mockImplementationOnce(() => newer.promise)

    // Two status requests overlap; the older one answers last with the signed-out view.
    const first = store.refresh()
    const second = store.refresh()
    newer.resolve(status({ role: 'member' }))
    await second
    expect(store.role).toBe('member')

    older.resolve(status({ mode: 'none', subject: '', role: 'anonymous' }))
    await first

    expect(store.role).toBe('member')
    expect(store.authenticated).toBe(true)
  })

  it('a sign-in cancelled while in flight does not leave its error for the next dialog', async () => {
    const store = useAuthStore()
    const answer = deferred()
    mocked.login.mockImplementation(() => answer.promise)
    store.openDialog()

    const attempt = store.login('wrong-token')
    store.closeDialog()
    answer.reject(new ApiError(401, 'invalid bootstrap token'))
    expect(await attempt).toBe(false)

    store.openDialog()

    // Nothing is on screen that asked for the reason; the next dialog used to open
    // showing an "invalid token" error for an attempt that had been abandoned.
    expect(store.error).toBe('')
  })
})

describe('auth store role gate', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    mocked.authStatus.mockReset()
  })

  it.each([
    // canEditAuthority is OWNER (S-AUTH-11); reading the lists and managing memory
    // stay ADMIN+. The two were one flag until an admin could grant itself owner.
    ['owner', true, true, true],
    ['admin', true, false, true],
    ['member', false, false, false],
    ['anonymous', false, false, false],
  ])(
    'treats %s as read=%s edit=%s memory=%s',
    async (role, canRead, canEdit, canMemory) => {
      const store = useAuthStore()
      mocked.authStatus.mockResolvedValue(status({ role }))

      await store.refresh()

      expect(store.canReadAuthority).toBe(canRead)
      expect(store.canEditAuthority).toBe(canEdit)
      expect(store.canManageMemory).toBe(canMemory)
    },
  )

  it('defaults to anonymous before the first status call', () => {
    const store = useAuthStore()

    expect(store.role).toBe('anonymous')
    expect(store.canEditAuthority).toBe(false)
  })
})
