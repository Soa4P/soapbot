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
    api: { ...actual.api, authStatus: vi.fn(), login: vi.fn() },
  }
})

import { ApiError, api } from '@/api/client'
import type { AuthStatus } from '@/api/client'

import { useAuthStore } from './auth'

const mocked = api as unknown as {
  authStatus: ReturnType<typeof vi.fn>
  login: ReturnType<typeof vi.fn>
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
