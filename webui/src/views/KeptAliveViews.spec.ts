/**
 * Pages 08 and 09 under the shell's KeepAlive.
 *
 * Both load in `mounted` and refresh in `activated`, and Vue fires `activated` right
 * after `mounted` as well: every first visit asked for the same data twice. The trace
 * page's "follow" timer had the harder half. It was stopped on deactivation, but
 * restarted on return through a second interval that had none of the rules — it polled
 * a hidden tab, which is the thing the timer's own comment says it must not do.
 */
import { flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { mountKept, unmountKept } from '@/test/keepAliveShell'

const api = vi.hoisted(() => ({
  pipelineTopology: vi.fn(),
  pipelineTraces: vi.fn(),
  pipelineTraceHistory: vi.fn(),
  logs: vi.fn(),
}))

const auth = vi.hoisted(() => ({ hasToken: false, canReadAuthority: false }))

vi.mock('@/api/client', () => ({ api }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))

import { t } from '@/i18n'

import LogsView from './LogsView.vue'
import PipelineView from './PipelineView.vue'

/** One "follow" interval, with a little slack. */
const FOLLOW = 15_100

describe('pages that load on mount and refresh on return', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    api.pipelineTopology.mockResolvedValue({ stages: [], constraints: [], reorderable: false, note: '' })
    api.pipelineTraces.mockResolvedValue({
      traces: [],
      summary: {
        traces_kept: 0,
        counters: { handled: 0, halted: 0, failed: 0 },
        p50_ms: 0,
        p95_ms: 0,
        max_ms: 0,
        historical: true,
        recoverable: false,
        persistence: { enabled: false, retention_days: 0 },
        note: '',
      },
    })
    api.logs.mockResolvedValue({ entries: [], total: 0, details_restricted: false, issues: 0 })
  })

  afterEach(() => {
    unmountKept()
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('the trace page asks for its list once on a first visit', async () => {
    mountKept(PipelineView)
    await flushPromises()

    expect(api.pipelineTraces).toHaveBeenCalledTimes(1)
  })

  it('the trace page refreshes once on return, not on leaving', async () => {
    const shell = mountKept(PipelineView)
    await flushPromises()

    await shell.leave()
    await flushPromises()
    expect(api.pipelineTraces).toHaveBeenCalledTimes(1)

    await shell.enter()
    await flushPromises()
    expect(api.pipelineTraces).toHaveBeenCalledTimes(2)
  })

  it('the log page asks for its tail once on a first visit, and again on return', async () => {
    const shell = mountKept(LogsView)
    await flushPromises()
    expect(api.logs).toHaveBeenCalledTimes(1)

    await shell.leave()
    await shell.enter()
    await flushPromises()
    expect(api.logs).toHaveBeenCalledTimes(2)
  })
})

describe('the trace page follow timer', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    api.pipelineTopology.mockResolvedValue({ stages: [], constraints: [], reorderable: false, note: '' })
    api.pipelineTraces.mockResolvedValue({
      traces: [],
      summary: {
        traces_kept: 0,
        counters: { handled: 0, halted: 0, failed: 0 },
        p50_ms: 0,
        p95_ms: 0,
        max_ms: 0,
        historical: true,
        recoverable: false,
        persistence: { enabled: false, retention_days: 0 },
        note: '',
      },
    })
  })

  afterEach(() => {
    unmountKept()
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('stops while the page is away, and keeps the hidden-tab rule after return', async () => {
    vi.useFakeTimers()
    const shell = mountKept(PipelineView)
    await vi.advanceTimersByTimeAsync(0)
    const follow = shell.wrapper.findAll('button').find((b) => b.text() === t('pipeline.follow'))
    if (!follow) throw new Error('follow button not rendered')
    await follow.trigger('click')
    const reads = () => api.pipelineTraces.mock.calls.length
    const whenStarted = reads()

    await vi.advanceTimersByTimeAsync(FOLLOW)
    expect(reads()).toBe(whenStarted + 1)

    await shell.leave()
    await vi.advanceTimersByTimeAsync(FOLLOW * 3)
    // Kept alive, not unmounted: a timer cleared only on unmount kept firing here.
    expect(reads()).toBe(whenStarted + 1)

    await shell.enter()
    expect(reads()).toBe(whenStarted + 2)

    // Back on the page with the tab hidden. The interval that used to be restarted on
    // return had no visibility rule, so this was a request per interval regardless.
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    await vi.advanceTimersByTimeAsync(FOLLOW * 2)
    expect(reads()).toBe(whenStarted + 2)

    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    await vi.advanceTimersByTimeAsync(FOLLOW)
    expect(reads()).toBe(whenStarted + 3)
  })
})
