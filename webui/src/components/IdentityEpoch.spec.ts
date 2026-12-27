/**
 * Kept-alive pages belong to the identity that loaded them.
 *
 * Every page lives inside one `<KeepAlive>` and keeps its state for the life of the
 * tab, and nothing tied that state to the signed-in account. After one account signed
 * out and another signed in on the same browser profile, the chat page came back from
 * the cache with the first account's conversation and draft still in memory, and a
 * panel page showed data the new role might not be allowed to read — no request was
 * made on return, and a failed refresh left the old rows on screen beside the error.
 *
 * The shell now keys the page tree by an identity epoch: a change of identity discards
 * every cached page and the shared `useAsync` cache with it. `AppShell` is mounted for
 * real here, on a memory router, against a mocked auth store whose `status` the spec
 * sets by hand.
 */
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { AuthStatus } from '@/api/client'

const chatApi = vi.hoisted(() => ({
  surfaces: vi.fn(async () => ({ web: true, app: false, desktop: false, talk: true })),
  me: vi.fn(),
  sessions: vi.fn(),
  messages: vi.fn(),
  talk: vi.fn(),
  note: vi.fn(),
  streamUrl: vi.fn(() => '/api/chat/stream'),
}))

const api = vi.hoisted(() => ({ probe: vi.fn<() => Promise<{ who: string }>>() }))

/**
 * The auth store as the shell sees it, with `status` set by hand. Reactive like the
 * Pinia original, so `auth.status` reads the value and not the ref.
 */
vi.mock('@/stores/auth', async () => {
  const { computed, reactive, ref } = await import('vue')
  const status = ref<AuthStatus | null>(null)
  const store = reactive({
    status,
    error: ref(''),
    busy: ref(false),
    dialogOpen: ref(false),
    mode: computed(() => status.value?.mode ?? 'none'),
    hasToken: computed(() => status.value?.mode === 'token'),
    authenticated: computed(
      () => status.value?.mode === 'token' || status.value?.mode === 'loopback',
    ),
    canLogin: computed(() => true),
    role: computed(() => status.value?.role ?? 'anonymous'),
    canReadAuthority: computed(() => true),
    canEditAuthority: computed(() => true),
    canManageMemory: computed(() => true),
    refresh: vi.fn(async () => undefined),
    handleUnauthorized: vi.fn(async () => undefined),
    sessionAnswered: vi.fn(async () => undefined),
    logout: vi.fn(async () => undefined),
    login: vi.fn(async () => false),
    openDialog: vi.fn(),
    closeDialog: vi.fn(),
  })
  return { useAuthStore: () => store }
})

vi.mock('@/api/client', () => ({
  ApiError: class ApiError extends Error {
    constructor(public status: number) {
      super('api')
    }
  },
  UNAUTHORIZED_EVENT: 'soapbot:unauthorized',
  SESSION_CHANGED_EVENT: 'soapbot:session-changed',
  api,
  chatApi,
}))

// The dialog reads a dozen store fields that have nothing to do with this spec.
vi.mock('@/components/LoginDialog.vue', () => ({
  default: { name: 'LoginDialog', render: () => null },
}))

import { ApiError } from '@/api/client'
import { useAsync } from '@/lib/useAsync'
import { useAuthStore } from '@/stores/auth'
import ChatView from '@/views/ChatView.vue'

import AppShell from './AppShell.vue'

const auth = useAuthStore()
const sessionAnswered = vi.mocked(auth.sessionAnswered)

/** How many times the probe page was built: one per instance, so it counts rebuilds. */
let setups = 0

const ProbePage = defineComponent({
  name: 'ProbePage',
  setup() {
    setups += 1
    const { data } = useAsync(() => api.probe(), 'spec.probe')
    return () => h('p', { class: 'probe' }, data.value?.who ?? '…')
  },
})

const Blank = { name: 'Blank', render: () => null }
const OtherPage = { name: 'OtherPage', render: () => h('p', { class: 'other' }, 'other') }

function signedIn(subject: string, role = 'owner'): AuthStatus {
  return {
    mode: 'token',
    subject,
    role,
    expires_at: 0,
    loopback: false,
    login_available: false,
    init_token_generated: false,
    bootstrap_state: 'redeemed',
    bootstrap_path: '',
    ttl_seconds: 0,
  }
}

const signedOut = (): AuthStatus => ({
  ...signedIn(''),
  mode: 'none',
  role: 'anonymous',
})

/** What the chat API answers for one account: its own session, holding one row. */
function serve(who: { id: number; name: string; note: string }): void {
  const key = `web:private:account-${who.id}`
  chatApi.me.mockResolvedValue({ id: who.id, username: who.name, role: 'member', sessions: [] })
  chatApi.sessions.mockResolvedValue({
    sessions: [{ session_key: key, message_count: 1, last_at: 0 }],
    scope: 'member',
  })
  chatApi.messages.mockImplementation(async (asked: string) => ({
    session_key: asked,
    messages: [{ id: who.id * 10, session_key: asked, role: 'user', content: who.note, created_at: 0 }],
    has_older: false,
  }))
}

let shell: VueWrapper | null = null
let router: Router

const text = (): string => document.body.textContent ?? ''

/** The probe page's own line: the shell's header may legitimately name the store's account. */
const probe = (): string => shell?.find('.probe').text() ?? ''

async function open(path: string): Promise<void> {
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/probe', component: ProbePage, meta: { titleKey: 'nav.01', index: '01' } },
      { path: '/chat', component: ChatView, meta: { titleKey: 'nav.13', index: '13' } },
      { path: '/chat/login', component: Blank, meta: { titleKey: 'nav.14', index: '14' } },
      { path: '/:pathMatch(.*)*', component: OtherPage },
    ],
  })
  await router.push(path)
  await router.isReady()
  shell = mount(AppShell, { attachTo: document.body, global: { plugins: [router] } })
  await flushPromises()
}

async function go(path: string): Promise<void> {
  await router.push(path)
  await flushPromises()
}

/** What the API client does the moment a login or logout POST is answered. */
async function answered(): Promise<void> {
  const { sessionChanged } = await import('@/lib/identity')
  sessionChanged()
  await flushPromises()
}

class FakeEventSource {
  onmessage: ((event: { data: string }) => void) | null = null
  onerror: (() => void) | null = null
  onopen: (() => void) | null = null
  close(): void {}
}

describe('the shell keeps page state inside one identity', () => {
  beforeEach(() => {
    setups = 0
    auth.status = null
    localStorage.clear()
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        status: 200,
        json: async () => ({ status: 'ok', version: '0.0.0', uptime_seconds: 1 }),
      })),
    )
    vi.stubGlobal('EventSource', FakeEventSource)
    window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList)
    Element.prototype.scrollTo = Element.prototype.scrollTo || (() => {})
  })

  afterEach(() => {
    shell?.unmount()
    shell = null
    document.body.innerHTML = ''
    vi.unstubAllGlobals()
  })

  it('a page kept alive under one account is not shown to the next', async () => {
    auth.status = signedIn('alice')
    api.probe.mockResolvedValue({ who: 'alice' })
    await open('/probe')
    expect(probe()).toBe('alice')

    await go('/other')
    api.probe.mockResolvedValue({ who: 'bob' })
    auth.status = signedIn('bob')
    await go('/probe')

    // Coming back made no request before; the cached instance still said "alice".
    expect(probe()).toBe('bob')
    expect(setups).toBe(2)
  })

  it('signing out clears the open page with it', async () => {
    auth.status = signedIn('alice')
    api.probe.mockResolvedValue({ who: 'alice' })
    await open('/probe')

    // What the same endpoint answers once there is no session.
    api.probe.mockRejectedValue(new ApiError(401, 'sign in'))
    auth.status = signedOut()
    await flushPromises()

    expect(probe()).not.toContain('alice')
    expect(setups).toBe(2)
  })

  it('the opening page is not rebuilt when the first status answer arrives', async () => {
    // The store has not answered yet at mount, as on a real page load.
    api.probe.mockResolvedValue({ who: 'alice' })
    await open('/probe')
    expect(setups).toBe(1)

    auth.status = signedIn('alice')
    await flushPromises()

    // The cookie went out with the opening requests either way; that page is already hers.
    expect(setups).toBe(1)
    expect(api.probe).toHaveBeenCalledTimes(1)
  })

  it('an answered login or logout rebuilds the open page at once', async () => {
    auth.status = signedIn('alice')
    api.probe.mockResolvedValue({ who: 'alice' })
    await open('/probe')

    api.probe.mockResolvedValue({ who: 'bob' })
    await answered()

    expect(probe()).toBe('bob')
    // Asked again: the entry cached under the previous identity was not served.
    expect(api.probe).toHaveBeenCalledTimes(2)

    // The status read that follows the answer describes the same new session, and
    // must not rebuild the page a second time.
    auth.status = signedIn('bob')
    await flushPromises()
    expect(setups).toBe(2)
    expect(api.probe).toHaveBeenCalledTimes(2)
  })

  it('the session is read again when the API reports a change, and told which way', async () => {
    await open('/probe')
    expect(sessionAnswered).not.toHaveBeenCalled()

    window.dispatchEvent(new CustomEvent('soapbot:session-changed', { detail: { signedOut: true } }))
    expect(sessionAnswered).toHaveBeenCalledWith(true)

    window.dispatchEvent(new CustomEvent('soapbot:session-changed', { detail: { signedOut: false } }))
    expect(sessionAnswered).toHaveBeenLastCalledWith(false)

    // A malformed announcement is still a change of session; only the "which way" is lost.
    window.dispatchEvent(new CustomEvent('soapbot:session-changed'))
    expect(sessionAnswered).toHaveBeenLastCalledWith(false)
  })

  it('the chat page shows the new account, not the one that just signed out', async () => {
    auth.status = signedIn('3')
    serve({ id: 3, name: 'alice', note: 'alice-private-note' })
    await open('/chat')
    expect(text()).toContain('alice-private-note')

    // She signs out on the chat page and lands on its sign-in form; the page is kept alive.
    await go('/chat/login')

    serve({ id: 9, name: 'bob', note: 'bob-first-note' })
    auth.status = signedIn('9')
    await answered()
    await go('/chat')

    expect(text()).toContain('bob-first-note')
    expect(text()).not.toContain('alice-private-note')
  })
})
