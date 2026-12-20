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

vi.mock('@/api/client', () => ({ api }))

import { t } from '@/i18n'

import AccountsView from './AccountsView.vue'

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
    api.accounts.mockClear()
    api.createInvite.mockClear()
    api.setAccountStatus.mockClear()
    api.grantMembership.mockClear()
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
