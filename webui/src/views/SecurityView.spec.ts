/**
 * "Revoke all tokens" is the button an operator presses when a device is lost.
 *
 * Two things have to be true afterwards, and both were false (S-FE-03):
 *
 * 1. The panel says what actually happened. It used to claim a replacement session token
 *    had been issued — that stopped being true when the closure redesign made revocation
 *    terminal, so the operator believed they were still signed in while every request
 *    was being refused.
 * 2. The way back in is visible. The server mints a single-use bootstrap credential in
 *    the same response, and the old code threw it away: recovering meant opening a shell
 *    on the server, which is the round trip the panel exists to avoid.
 *
 * A third property is a non-action: the view must not call `auth.refresh()` on success.
 * Refreshing flips the shell to the login dialog, unmounts this page, and takes the
 * credential with it.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { forgetRevokedBootstrap } from '@/lib/bootstrapNotice'

const client = vi.hoisted(() => {
  /**
   * The real class, not a bare object: `useAsync` does `err instanceof ApiError` and
   * keys its `errorStatus` off `.status`. A mock module without this export made every
   * error path throw `TypeError: Right-hand side of 'instanceof' is not callable`,
   * which is why no test here ever exercised a failing request.
   */
  class ApiError extends Error {
    status: number
    constructor(status: number, message: string) {
      super(message)
      this.status = status
    }
  }
  return {
    ApiError,
    api: {
      audit: vi.fn(async () => ({ events: [], counts: {}, truncated: false })),
      access: vi.fn(async () => ({ owner_ids: [], admin_ids: [], member_ids: [] })),
      integrity: vi.fn(async () => ({ ok: true, checks: [] })),
      screenOps: vi.fn(async () => ({ ops: [] })),
      screenStatus: vi.fn(async () => ({ killed: false, hold_until: 0 })),
      revocations: vi.fn(async () => ({ revoked_before: 0, count: 0, tokens: [] })),
      revokeAllTokens: vi.fn(async () => ({
        ok: true,
        revoked_before: 1700000000,
        bootstrap_token: 'BOOTSTRAP-AFTER-REVOKE',
        requires_login: true,
      })),
    },
  }
})

const { api, ApiError } = client

const auth = vi.hoisted(() => ({ refresh: vi.fn(async () => undefined) }))

vi.mock('@/api/client', () => ({ api: client.api, ApiError: client.ApiError }))
vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({
    refresh: auth.refresh,
    canEditAuthority: false,
    role: 'owner',
  }),
}))

import SecurityView from './SecurityView.vue'

function mountView() {
  return mount(SecurityView, {
    attachTo: document.body,
    // The view links to other pages; a router is not what this test is about.
    global: { stubs: { RouterLink: { template: '<a><slot /></a>' } } },
  })
}

function revokeButton(wrapper: ReturnType<typeof mountView>) {
  // The suite renders in English; a CJK literal here would also fail the
  // "no hardcoded strings in scripts" gate that keeps the UI translatable.
  const found = wrapper.findAll('button').find((b) => b.text().includes('Revoke all'))
  if (!found) throw new Error('revoke-all button not rendered')
  return found
}

describe('SecurityView token revocation', () => {
  beforeEach(() => {
    for (const fn of Object.values(api)) fn.mockClear()
    auth.refresh.mockClear()
    forgetRevokedBootstrap()
  })

  it('shows the bootstrap credential the server minted', async () => {
    const wrapper = mountView()
    await flushPromises()

    await revokeButton(wrapper).trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('BOOTSTRAP-AFTER-REVOKE')
    // …and says it will not be shown again, so nobody closes the page expecting to
    // find it later.
    expect(wrapper.text()).toContain('Shown once')
  })

  it('does not refresh the session and hide the credential', async () => {
    const wrapper = mountView()
    await flushPromises()

    await revokeButton(wrapper).trigger('click')
    await flushPromises()

    expect(auth.refresh).not.toHaveBeenCalled()
  })

  it('keeps the recovery credential when the identity change unmounts this view', async () => {
    const first = mountView()
    await flushPromises()
    await revokeButton(first).trigger('click')
    await flushPromises()
    expect(first.text()).toContain('BOOTSTRAP-AFTER-REVOKE')
    first.unmount()

    // Revoke-all clears the session cookie, so the shell rebuilds every page for the
    // empty identity. The rebuilt view must still be able to show the way back in.
    const second = mountView()
    await flushPromises()
    expect(second.text()).toContain('BOOTSTRAP-AFTER-REVOKE')
    second.unmount()
  })

  it('clears the previous credential when the action is run again', async () => {
    api.revokeAllTokens.mockResolvedValueOnce({
      ok: true,
      revoked_before: 1,
      bootstrap_token: 'FIRST',
      requires_login: true,
    })
    const wrapper = mountView()
    await flushPromises()
    await revokeButton(wrapper).trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('FIRST')

    await revokeButton(wrapper).trigger('click')
    await flushPromises()
    // Second run returns the default token; the stale one must be gone, or the operator
    // copies a credential that has already been replaced.
    expect(wrapper.text()).not.toContain('FIRST')
    expect(wrapper.text()).toContain('BOOTSTRAP-AFTER-REVOKE')
  })
})

describe('SecurityView credential boundary', () => {
  beforeEach(() => {
    for (const fn of Object.values(api)) fn.mockClear()
    forgetRevokedBootstrap()
  })

  it('explains a loopback session instead of printing the raw 401 body', async () => {
    // What a loopback (member) session actually gets from /api/security/audit.
    api.audit.mockRejectedValueOnce(new ApiError(401, 'a credential is required'))
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('This page needs a credential')
    expect(wrapper.text()).toContain('soapbot token')
    // The server's English sentence is not a translated surface; it must not be shown.
    expect(wrapper.text()).not.toContain('a credential is required')
  })

  it('still shows a real failure as an error banner', async () => {
    api.audit.mockRejectedValueOnce(new ApiError(500, 'internal error'))
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('internal error')
    expect(wrapper.text()).not.toContain('This page needs a credential')
  })
})
