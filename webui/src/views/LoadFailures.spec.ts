/**
 * A request that failed is not an empty configuration.
 *
 * Six places on the first-run surface rendered "nothing is configured" from a loader
 * that had not answered yet, or had failed: the overview's provider and adapter tables,
 * the runtime page's MCP card, the plugin page's listing, the community catalogue, the
 * quick-start strip ("AI: to do") and the five-row setup checklist ("1/5", "not
 * writable"). Each is a confident statement about the server, made without an answer.
 *
 * They now show the failure where it happened, and wait before describing anything.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { h, type VNode } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  runtime: vi.fn(),
  providers: vi.fn(),
  personas: vi.fn(),
  bilibili: vi.fn(),
  mcp: vi.fn(),
  settings: vi.fn(),
  plugins: vi.fn(),
  discoverPlugins: vi.fn(),
  installPlugin: vi.fn(),
}))

vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  api,
}))
vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
  useRoute: () => ({ query: {} }),
  // One page imports the link component directly, so a stub alone is not enough.
  RouterLink: {
    setup: (_props: unknown, context: { slots: { default?: () => unknown } }) => () =>
      h('a', (context.slots.default?.() ?? []) as VNode[]),
  },
}))

import { t } from '@/i18n'
import { clearAsyncCache } from '@/lib/useAsync'

import CommunityPlugins from '@/components/CommunityPlugins.vue'
import QuickStartCards from '@/components/QuickStartCards.vue'
import SetupGuide from '@/components/SetupGuide.vue'
import MarketView from './MarketView.vue'
import OverviewView from './OverviewView.vue'
import RuntimeView from './RuntimeView.vue'

/** Every page is mounted with its links stubbed: none of them is under test. */
function view(component: Parameters<typeof mount>[0]) {
  const wrapper = mount(component, { global: { stubs: { RouterLink: true } } })
  mounted.push(wrapper)
  return wrapper
}

const DOWN = 'connect ECONNREFUSED 127.0.0.1:6700'

const healthy = {
  runtime: {
    running: true,
    enabled: true,
    adapters: {},
    startup_errors: [],
    adapter_count: 0,
  },
  providers: { providers: [], stats: {}, count: 0, breaker: { open: false } },
  settings: {
    values: {},
    voice: { tts_available: false },
    mcp: { servers: [], tools: 0 },
    config_dir: '/etc/soapbot',
    config_dir_writable: true,
  },
}

const mounted: Array<{ unmount: () => void }> = []

afterEach(() => {
  for (const wrapper of mounted.splice(0)) wrapper.unmount()
})

/** Answers everything except `failed`, which rejects. */
function everythingExcept(failed: keyof typeof api) {
  for (const [name, mock] of Object.entries(api) as Array<[keyof typeof api, typeof api.runtime]>) {
    if (name === failed) mock.mockRejectedValue(new Error(DOWN))
    else if (name === 'runtime') mock.mockResolvedValue(healthy.runtime)
    else if (name === 'providers') mock.mockResolvedValue(healthy.providers)
    else if (name === 'settings') mock.mockResolvedValue(healthy.settings)
    else mock.mockResolvedValue({})
  }
}

describe('a failed request is not shown as an empty configuration', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    // `useAsync` keeps a short-lived cache under the shared keys; a hit from an earlier
    // test would put data on screen before the rejected request was ever made.
    clearAsyncCache()
  })

  it('overview: the provider table says the request failed, not that none exist', async () => {
    everythingExcept('providers')
    const wrapper = view(OverviewView)
    await flushPromises()

    expect(wrapper.text()).toContain(DOWN)
    expect(wrapper.text()).not.toContain(t('overview.noProviders'))
  })

  it('overview: the adapter table does not claim none are configured while runtime is unreachable', async () => {
    everythingExcept('runtime')
    const wrapper = view(OverviewView)
    await flushPromises()

    expect(wrapper.text()).not.toContain(t('overview.noAdapters'))
  })

  it('runtime: the MCP card reports the failure instead of "not configured"', async () => {
    everythingExcept('mcp')
    const wrapper = view(RuntimeView)
    await flushPromises()

    expect(wrapper.text()).toContain(DOWN)
    expect(wrapper.text()).not.toContain(t('runtime.noMcpServers'))
    expect(wrapper.text()).not.toContain(t('runtime.mcpUnconfigured'))
  })

  it('plugins: a failed listing is not "no plugin yet"', async () => {
    everythingExcept('plugins')
    const wrapper = view(MarketView)
    await flushPromises()

    expect(wrapper.text()).toContain(DOWN)
    expect(wrapper.text()).not.toContain(t('market.empty'))
  })

  it('community: an unreachable index is not "no index configured"', async () => {
    everythingExcept('discoverPlugins')
    const wrapper = view(CommunityPlugins)
    await flushPromises()

    expect(wrapper.text()).toContain(DOWN)
    expect(wrapper.text()).not.toContain(t('plugins.discoverNoIndex'))
  })

  it('quick start: nothing is "to do" while the answer is missing', async () => {
    everythingExcept('providers')
    const wrapper = view(QuickStartCards)
    await flushPromises()

    // Before the fix the strip read "AI: to do" — from a list it could not read.
    expect(wrapper.find('.quickstart').exists()).toBe(false)
  })

  it('setup checklist: no "1/5" until all three answers are in', async () => {
    everythingExcept('settings')
    const wrapper = view(SetupGuide)
    await flushPromises()

    // It used to show 1/5 with "config directory is not writable" for a directory
    // it had not heard about.
    expect(wrapper.find('.setup').exists()).toBe(false)
  })

  it('setup checklist: still appears, with real counts, once everything answered', async () => {
    everythingExcept('plugins')
    const wrapper = view(SetupGuide)
    await flushPromises()

    expect(wrapper.find('.setup').exists()).toBe(true)
  })
})
