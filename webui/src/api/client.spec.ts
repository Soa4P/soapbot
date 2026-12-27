/**
 * The API client is where a change of session becomes a change of identity.
 *
 * Every page is kept alive per signed-in account (``lib/identity.ts``), and the moment
 * that account changes is known in exactly one place: the answer to the request that
 * sets or clears the session cookie. These tests pin that the client reports it for
 * each of those requests, at once and only when the server accepted it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { forgetRevokedBootstrap, revokedBootstrap } from '@/lib/bootstrapNotice'
import { identityEpoch } from '@/lib/identity'

import { api, chatApi, SESSION_CHANGED_EVENT, UNAUTHORIZED_EVENT } from './client'

function answer(ok: boolean) {
  return vi.fn(async () => ({
    ok,
    status: ok ? 200 : 401,
    statusText: '',
    json: async () => ({ ok: true, revoked: true, account: {}, access_token: '' }),
  }))
}

let events: { type: string; signedOut: boolean | undefined }[]
const hear = (event: Event): void => {
  const { signedOut } = (event as CustomEvent<{ signedOut?: boolean }>).detail ?? {}
  events.push({ type: event.type, signedOut })
}

describe('requests that change the session', () => {
  beforeEach(() => {
    events = []
    window.addEventListener(SESSION_CHANGED_EVENT, hear)
    window.addEventListener(UNAUTHORIZED_EVENT, hear)
  })

  afterEach(() => {
    window.removeEventListener(SESSION_CHANGED_EVENT, hear)
    window.removeEventListener(UNAUTHORIZED_EVENT, hear)
    vi.unstubAllGlobals()
    forgetRevokedBootstrap()
  })

  it.each([
    ['the operator token login', () => api.login('bootstrap-token'), false],
    ['the chat sign-in', () => chatApi.login('alice', 'correct horse battery'), false],
    [
      'the chat registration',
      () => chatApi.register('invite-code', 'alice', 'correct horse battery'),
      false,
    ],
    ['the sign-out', () => api.logout(), true],
    ['revoking every token, which ends this one too', () => api.revokeAllTokens(), true],
  ])(
    '%s starts a new identity epoch as soon as it is answered',
    async (_name, send, signedOut) => {
      vi.stubGlobal('fetch', answer(true))
      const before = identityEpoch.value

      await send()

      expect(identityEpoch.value).toBe(before + 1)
      expect(events).toEqual([{ type: SESSION_CHANGED_EVENT, signedOut }])
    },
  )

  it('a successful sign-in clears the revoke-all recovery credential', async () => {
    vi.stubGlobal('fetch', answer(true))
    revokedBootstrap.value = 'SINGLE-USE-RECOVERY'

    await api.login('the recovery token')

    expect(revokedBootstrap.value).toBe('')
  })

  it('an ordinary request changes nothing', async () => {
    vi.stubGlobal('fetch', answer(true))
    const before = identityEpoch.value

    await api.authStatus()

    expect(identityEpoch.value).toBe(before)
    expect(events).toEqual([])
  })

  it('a refused login is not a change of session', async () => {
    vi.stubGlobal('fetch', answer(false))
    const before = identityEpoch.value

    await expect(api.login('wrong')).rejects.toThrow()

    expect(identityEpoch.value).toBe(before)
    expect(events).toEqual([{ type: UNAUTHORIZED_EVENT, signedOut: undefined }])
  })

  it('a refused chat sign-in is a form answer, not a session-expired signal', async () => {
    vi.stubGlobal('fetch', answer(false))
    const before = identityEpoch.value

    await expect(chatApi.login('alice', 'wrong password')).rejects.toThrow()

    // Its handler would open the panel's bootstrap-token dialog over the chat form.
    expect(events).toEqual([])
    expect(identityEpoch.value).toBe(before)
  })

  it('a refused chat registration raises no session-expired signal either', async () => {
    vi.stubGlobal('fetch', answer(false))
    await expect(chatApi.register('bad-invite', 'alice', 'correct horse battery')).rejects.toThrow()
    expect(events).toEqual([])
  })

  it('a sign-out of an already-expired session raises no session-expired signal', async () => {
    vi.stubGlobal('fetch', answer(false))

    await expect(api.logout()).rejects.toThrow()

    // The user asked to leave; opening the login dialog right after is not a reaction.
    expect(events).toEqual([])
  })
})
