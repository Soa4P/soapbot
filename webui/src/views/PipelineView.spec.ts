/**
 * The durable-history section on page 09.
 *
 * Three properties matter, and each was a decision rather than a layout choice:
 *
 * 1. It appears only when the read can succeed — ADMIN with a token, and a runtime that
 *    attached a durable sink. A member or a loopback session seeing the table and getting
 *    403/401 reads the page as broken rather than as a permission boundary.
 * 2. It does not fetch on mount. The endpoint filters across sessions; loading it for
 *    everyone who opens the page is a query nobody asked for.
 * 3. The empty state says "nothing has been persisted yet", not an empty table that looks
 *    like a healthy-but-broken feature.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  pipelineTopology: vi.fn(async () => ({ stages: [], constraints: [], reorderable: false, note: '' })),
  pipelineTraces: vi.fn(async () => ({
    traces: [],
    summary: {
      traces_kept: 0,
      counters: { handled: 0, halted: 0, failed: 0 },
      p50_ms: 0,
      p95_ms: 0,
      max_ms: 0,
      historical: true,
      recoverable: false,
      persistence: { enabled: true, retention_days: 180 },
      note: '',
    },
  })),
  pipelineTraceHistory: vi.fn(async () => ({
    traces: [
      {
        trace_id: 't-1',
        ts: 1700000000,
        session_key: 'qq:group:1',
        total_ms: 42.5,
        halted: true,
        halt_reason: 'not_woken',
        slowest_stage: 'model',
        slowest_ms: 40,
        stage_count: 3,
        boot_id: 'b',
      },
    ],
    retention_days: 180,
    detail: 'metadata_only',
    persistence: { enabled: true },
  })),
}))

const auth = vi.hoisted(() => ({
  hasToken: true,
  canReadAuthority: true,
}))

vi.mock('@/api/client', () => ({ api }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))

import { t } from '@/i18n'
import PipelineView from './PipelineView.vue'

function mountView() {
  return mount(PipelineView, { global: { stubs: { StageGraph: true } } })
}

describe('pipeline history', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.hasToken = true
    auth.canReadAuthority = true
  })

  it('does not fetch history until asked', async () => {
    const wrapper = mountView()
    await flushPromises()
    expect(api.pipelineTraceHistory).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain(t('pipeline.historyTitle'))
  })

  it('loads summaries and renders the halt reason and slowest stage', async () => {
    const wrapper = mountView()
    await flushPromises()
    const button = wrapper
      .findAll('button')
      .find((candidate) => candidate.text().includes(t('pipeline.historyRead')))
    expect(button, 'the history section must offer a load control').toBeTruthy()
    await button!.trigger('click')
    await flushPromises()

    expect(api.pipelineTraceHistory).toHaveBeenCalledWith(100)
    const text = wrapper.text()
    expect(text).toContain('qq:group:1')
    expect(text).toContain('not_woken')
    expect(text).toContain('model')
    expect(text).toContain('180')
  })

  it('is hidden for a session that could not read it', async () => {
    auth.canReadAuthority = false
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.text()).not.toContain(t('pipeline.historyTitle'))
  })

  it('is hidden when the runtime has no durable sink', async () => {
    api.pipelineTraces.mockResolvedValueOnce({
      traces: [],
      summary: {
        traces_kept: 0,
        counters: { handled: 0, halted: 0, failed: 0 },
        p50_ms: 0,
        p95_ms: 0,
        max_ms: 0,
        historical: false,
        recoverable: false,
        persistence: { enabled: false, retention_days: 0 },
        note: '',
      },
    })
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.text()).not.toContain(t('pipeline.historyTitle'))
  })
})
