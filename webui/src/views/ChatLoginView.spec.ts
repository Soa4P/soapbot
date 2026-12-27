/**
 * The archive's sign-in page.
 *
 * It is a page like any other, so the shell keeps it alive: its fields outlive the
 * visit. The password and the one-use invite code were therefore still in memory — one
 * "show password" click away — the next time the page was shown, after a successful
 * sign-in that had no further use for them. The mode tabs were also left clickable
 * during a submit, so a late failure landed under the other form.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { mountKept, unmountKept } from '@/test/keepAliveShell'

const chatApi = vi.hoisted(() => ({
  login: vi.fn(),
  register: vi.fn(),
}))

const router = vi.hoisted(() => ({
  replace: vi.fn(async () => {}),
}))

vi.mock('vue-router', () => ({
  useRouter: () => router,
  useRoute: () => ({ query: {} }),
}))
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  chatApi,
}))

import ChatLoginView from './ChatLoginView.vue'

function deferred() {
  let reject!: (reason: unknown) => void
  const promise = new Promise<unknown>((_res, rej) => {
    reject = rej
  })
  return { promise, reject }
}

function mountView() {
  return mount(ChatLoginView, { attachTo: document.body })
}

async function fill(wrapper: ReturnType<typeof mountView>) {
  await wrapper.find('input[name="username"]').setValue('alice')
  await wrapper.find('input[name="password"]').setValue('correct horse battery')
}

describe('ChatLoginView', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    router.replace.mockResolvedValue(undefined)
  })

  it('forgets the password once it has been used', async () => {
    chatApi.login.mockResolvedValue({ account: { id: 1, username: 'alice', role: 'member' } })
    const wrapper = mountView()
    await fill(wrapper)
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(router.replace).toHaveBeenCalledWith('/chat')
    expect((wrapper.find('input[name="password"]').element as HTMLInputElement).value).toBe('')
    wrapper.unmount()
  })

  it('forgets the password, one-use invite and error when the page is deactivated', async () => {
    chatApi.register.mockRejectedValueOnce(new Error('bad invite'))
    const view = mountKept(ChatLoginView)
    try {
      await view.wrapper.findAll('[role="tab"]')[1]!.trigger('click')
      await view.wrapper.find('input[name="username"]').setValue('alice')
      await view.wrapper.find('input[name="invite"]').setValue('one-use-invite')
      await view.wrapper.find('input[name="password"]').setValue('correct horse battery')
      await view.wrapper.find('form').trigger('submit')
      await flushPromises()
      expect(view.wrapper.find('[role="alert"]').exists()).toBe(true)

      await view.leave()
      await view.enter()
      expect(
        (view.wrapper.find('input[name="password"]').element as HTMLInputElement).value,
      ).toBe('')
      expect(
        (view.wrapper.find('input[name="invite"]').element as HTMLInputElement).value,
      ).toBe('')
      expect(view.wrapper.find('[role="alert"]').exists()).toBe(false)
    } finally {
      view.unmount()
      unmountKept()
    }
  })

  it('does not let the mode change while a sign-in is in flight', async () => {
    const answer = deferred()
    chatApi.login.mockImplementation(() => answer.promise)
    const wrapper = mountView()
    await fill(wrapper)
    await wrapper.find('form').trigger('submit')

    const tabs = wrapper.findAll('[role="tab"]')
    expect(tabs).toHaveLength(2)
    for (const tab of tabs) expect(tab.attributes('disabled')).toBeDefined()

    // The failure is shown under the form that sent it.
    answer.reject(new Error('invalid credentials'))
    await flushPromises()
    expect(wrapper.find('[role="alert"]').text()).toContain('invalid credentials')
    wrapper.unmount()
  })
})
