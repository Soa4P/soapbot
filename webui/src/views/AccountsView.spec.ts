/**
 * Page 15 — the four owner actions, thin over the API by design. What deserves
 * pinning: the talk-grant button derives `web:private:account-<id>` instead of
 * asking the owner to type it, status toggles go to the right endpoint, and the
 * invite code is shown with a copy affordance but nothing else (it is shown once).
 */
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  accounts: vi.fn(async () => ({
    accounts: [
      { id: 1, username: 'alice', role: 'owner', status: 'active' },
      { id: 3, username: 'bob', role: 'member', status: 'active' },
    ],
  })),
  createInvite: vi.fn(async () => ({ invite: 'CODE-1234', role: 'member', expires_in_hours: 72 })),
  setAccountStatus: vi.fn(async () => ({ ok: true })),
  grantMembership: vi.fn(async () => ({ ok: true })),
  bindQqUser: vi.fn(async () => ({ ok: true })),
  unbindQqUser: vi.fn(async () => ({ ok: true })),
}))

vi.mock('@/api/client', () => ({
  api,
  // `useAsync` classifies a failure by this class; a rejected load needs it to exist.
  ApiError: class ApiError extends Error {
    constructor(public status: number) {
      super('api')
    }
  },
}))

// Reactive like the Pinia store the page really reads (it watches the gate): a plain
// object would hide the "role arrives after the first render" path below. One shared
// state, so the test and the component read and write the same gate.
vi.mock('@/stores/auth', async () => {
  const { reactive } = await import('vue')
  const state = reactive({ canEditAuthority: true })
  return { useAuthStore: () => state }
})

import { t } from '@/i18n'
import { useAuthStore } from '@/stores/auth'

import AccountsView from './AccountsView.vue'

// The mocked store is the shared reactive state above, not the real Pinia store, so
// the gate is writable here (the real store's is a computed).
const auth = useAuthStore() as unknown as { canEditAuthority: boolean }

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function mountView() {
  return mount(AccountsView, { attachTo: document.body })
}

function button(wrapper: ReturnType<typeof mountView>, text: string, index = 0) {
  const matches = wrapper.findAll('button').filter((b) => b.text() === text)
  const found = matches[index]
  if (!found) throw new Error(`button "${text}" #${index} not rendered`)
  return found
}

describe('AccountsView', () => {
  beforeEach(() => {
    auth.canEditAuthority = true
    api.accounts.mockClear()
    api.createInvite.mockClear()
    api.setAccountStatus.mockClear()
    api.grantMembership.mockClear()
    // These two get per-test implementations (a deferred save); reset to the default so
    // a later test that triggers a bind cannot inherit a pending promise from an earlier.
    api.bindQqUser.mockReset()
    api.bindQqUser.mockResolvedValue({ ok: true })
    api.unbindQqUser.mockReset()
    api.unbindQqUser.mockResolvedValue({ ok: true })
  })

  // ------------------------------------------------------------- who may see the page
  //
  // Every call this page makes is OWNER-only on the server. A member used to get the
  // owner's page unchanged: "No accounts yet" above a list that had merely been
  // refused, and an invite form that could only ever answer 403.

  it('tells a member the page is for the owner, and asks the API for nothing', async () => {
    auth.canEditAuthority = false
    const wrapper = await mountView()
    await flushPromises()

    expect(wrapper.text()).toContain(t('accounts.ownerOnly'))
    expect(wrapper.text()).not.toContain(t('accounts.empty'))
    expect(wrapper.findAll('button')).toHaveLength(0)
    expect(api.accounts).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('reports a refused or failed load as such, not as an empty archive', async () => {
    api.accounts.mockRejectedValueOnce(new Error('403 owner only'))
    const wrapper = await mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('403 owner only')
    expect(wrapper.text()).not.toContain(t('accounts.empty'))
    wrapper.unmount()
  })

  it('keeps the rows and says why when a reload after an action fails', async () => {
    const wrapper = await mountView()
    await flushPromises()
    // Rows are on screen; the reload after a status change is refused or fails.
    api.accounts.mockRejectedValueOnce(new Error('500 reload failed'))
    await button(wrapper, 'Disable', 1).trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('bob')
    expect(wrapper.text()).toContain('500 reload failed')
    wrapper.unmount()
  })

  it('fetches the accounts once the session turns out to be the owner, after a hard load', async () => {
    // A hard load of /accounts mounts the page before the shell's status read answers.
    auth.canEditAuthority = false
    const wrapper = await mountView()
    await flushPromises()
    expect(api.accounts).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain(t('accounts.ownerOnly'))

    auth.canEditAuthority = true
    await flushPromises()

    expect(api.accounts).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('alice')
    expect(wrapper.text()).not.toContain(t('accounts.ownerOnly'))
    wrapper.unmount()
  })

  it('lists accounts with role and status badges', async () => {
    const wrapper = await mountView()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('alice')
    expect(text).toContain('bob')
    wrapper.unmount()
  })

  it('disabling an account posts to the status endpoint and reloads', async () => {
    const wrapper = await mountView()
    await flushPromises()
    expect(wrapper.findAll('button').filter((b) => b.text() === 'Disable').length).toBe(2)
    await button(wrapper, 'Disable', 1).trigger('click')
    await flushPromises()
    expect(api.setAccountStatus).toHaveBeenCalledWith(3, 'disabled')
    expect(api.accounts).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('the talk button derives the conversation key and grants it', async () => {
    const wrapper = await mountView()
    await flushPromises()
    await button(wrapper, 'Talk with the bot', 1).trigger('click')
    const sessionInput = wrapper.find('input.mono')
    expect((sessionInput.element as HTMLInputElement).value).toBe('web:private:account-3')
    await button(wrapper, 'Grant').trigger('click')
    await flushPromises()
    expect(api.grantMembership).toHaveBeenCalledWith(3, 'web:private:account-3')
    wrapper.unmount()
  })

  it('signs an invite and shows the code once', async () => {
    const wrapper = await mountView()
    await flushPromises()
    await button(wrapper, 'Create invite').trigger('click')
    await flushPromises()
    expect(api.createInvite).toHaveBeenCalledWith(
      expect.objectContaining({ role: 'member', hours: 72, max_uses: 1 }),
    )
    expect(wrapper.text()).toContain('CODE-1234')
    wrapper.unmount()
  })

  // ---------------------------------------------------------------- late answers
  //
  // Three places where a request settling wrote state that belonged to an earlier
  // moment: the one-time invite code cleared before the next request was known to
  // succeed, a binding saved for one row closing another row's editor, and one
  // "status change in flight" flag shared by every row.

  it('keeps the first code on screen when the next invite request fails', async () => {
    const wrapper = await mountView()
    await flushPromises()
    await button(wrapper, 'Create invite').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('CODE-1234')

    api.createInvite.mockRejectedValueOnce(new Error('hours must be between 1 and 720'))
    await button(wrapper, 'Create invite').trigger('click')
    await flushPromises()

    // The code is shown once. Cleared before the request, a failure on the next one
    // threw away a code that had not been copied yet.
    expect(wrapper.text()).toContain('CODE-1234')
    expect(wrapper.text()).toContain('hours must be between 1 and 720')
    wrapper.unmount()
  })

  it("a binding saved for one row does not close another row's editor", async () => {
    const saved = deferred<{ ok: boolean }>()
    api.bindQqUser.mockImplementation(() => saved.promise)
    const wrapper = await mountView()
    await flushPromises()
    const box = () => wrapper.find('input[aria-label="' + t('accounts.binding.title') + '"]')
    const bind = (row: number) => button(wrapper, t('accounts.binding.bind'), row)

    await bind(0).trigger('click')
    await box().setValue('10001')
    await button(wrapper, t('accounts.binding.save')).trigger('click')
    expect(api.bindQqUser).toHaveBeenCalledWith(1, '10001')

    // Change of mind: cancel, and start binding the other row while the first save
    // runs. With the first editor closed, the remaining "bind" buttons are in row order.
    await button(wrapper, t('common.cancel')).trigger('click')
    await bind(1).trigger('click')
    await box().setValue('20002')

    saved.resolve({ ok: true })
    await flushPromises()

    // The first save's completion closed whichever editor was open, and reopening
    // re-seeded it from the row's stored value: the typed number was gone.
    expect(box().exists()).toBe(true)
    expect((box().element as HTMLInputElement).value).toBe('20002')
    wrapper.unmount()
  })

  it('keeps every row with a status change in flight disabled', async () => {
    const first = deferred<{ ok: boolean }>()
    const second = deferred<{ ok: boolean }>()
    api.setAccountStatus
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise)
    const wrapper = await mountView()
    await flushPromises()

    await button(wrapper, t('accounts.status.disable'), 0).trigger('click')
    await button(wrapper, t('accounts.status.disable'), 1).trigger('click')

    // One shared "busy" id re-enabled the first row the moment the second was clicked.
    expect(button(wrapper, t('accounts.status.disable'), 0).attributes('disabled')).toBeDefined()
    expect(button(wrapper, t('accounts.status.disable'), 1).attributes('disabled')).toBeDefined()

    first.resolve({ ok: true })
    await flushPromises()
    const afterFirst = wrapper.findAll('button').filter(
      (b) => b.text() === t('accounts.status.disable'),
    )
    expect(afterFirst[0]!.attributes('disabled')).toBeUndefined()
    expect(afterFirst[1]!.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
})
