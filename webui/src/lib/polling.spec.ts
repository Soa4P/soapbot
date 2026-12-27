/**
 * Interval refresh under the shell's ``<KeepAlive>``.
 *
 * Every panel page is kept alive by ``AppShell``, so leaving a page fires ``deactivated``
 * — not ``unmounted``. A hook that only cleared its timer on unmount therefore kept
 * polling, in every open tab, for a page nobody was looking at, for as long as the panel
 * stayed open (audit W05). The chat page was fixed on its own; this is the shared fix,
 * pinned here for every page that goes through it.
 *
 * The last test is a gate rather than a behaviour: a view that keeps its own interval
 * owes the same stop/start pairing, and nothing else would notice a new one that forgot.
 */
import { mount } from '@vue/test-utils'
import { h, nextTick, type Ref } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { mountKept, unmountKept } from '@/test/keepAliveShell'

import { onReactivated } from './keepAlive'
import { refreshWouldDisrupt, useNow, usePolling } from './polling'

/**
 * The page under test: one component object whose setup is swapped per test. KeepAlive
 * caches by component object, so a fresh anonymous object per mount would be a new page
 * each time, and the helper's `leave`/`enter` would not be returning to the same one.
 */
const Page = { setup: () => pageSetup() }
let pageSetup: () => unknown = () => h('div')

/** Mounts `setup` the way the shell mounts a page: inside KeepAlive, shown or hidden. */
function page(setup: () => unknown) {
  pageSetup = setup
  return mountKept(Page)
}

describe('usePolling', () => {
  afterEach(() => {
    unmountKept()
    vi.useRealTimers()
    document.body.innerHTML = ''
  })

  it('polls on exactly one timer while its page is shown', async () => {
    // KeepAlive also fires `activated` right after the first `mounted`; a start in both
    // places would double the request rate for the life of the page.
    vi.useFakeTimers()
    const run = vi.fn()
    const view = page(() => {
      usePolling(run, 1000)
      return () => h('div')
    })

    await vi.advanceTimersByTimeAsync(2_500)

    expect(run).toHaveBeenCalledTimes(2)
    view.unmount()
  })

  it('stops while its page is deactivated and refreshes at once on return', async () => {
    vi.useFakeTimers()
    const run = vi.fn()
    const view = page(() => {
      usePolling(run, 1000)
      return () => h('div')
    })
    await vi.advanceTimersByTimeAsync(2_500)
    const whileShown = run.mock.calls.length

    await view.leave()
    await vi.advanceTimersByTimeAsync(30_000)

    // Half a minute on another page: nothing. Before the fix this was thirty requests.
    expect(run).toHaveBeenCalledTimes(whileShown)

    await view.enter()

    // The numbers stood still while the page was away, so the first refresh does not
    // wait for a whole interval.
    expect(run).toHaveBeenCalledTimes(whileShown + 1)
    await vi.advanceTimersByTimeAsync(2_000)
    expect(run).toHaveBeenCalledTimes(whileShown + 3)

    view.unmount()
    const afterUnmount = run.mock.calls.length
    await vi.advanceTimersByTimeAsync(10_000)
    expect(run).toHaveBeenCalledTimes(afterUnmount)
  })

  it('keeps the shared scroll listener while another polling page is still mounted', async () => {
    vi.useFakeTimers()
    const first = {
      setup() {
        usePolling(() => {}, 1000)
        return () => h('div')
      },
    }
    const second = {
      setup() {
        usePolling(() => {}, 1000)
        return () => h('div')
      },
    }
    const a = mount(first)
    const b = mount(second)
    try {
      window.dispatchEvent(new Event('scroll'))
      expect(refreshWouldDisrupt()).toBe(true)
      await vi.advanceTimersByTimeAsync(1_300)
      expect(refreshWouldDisrupt()).toBe(false)

      // The first page unmounting used to remove the document listener shared with b.
      a.unmount()
      window.dispatchEvent(new Event('scroll'))
      expect(refreshWouldDisrupt()).toBe(true)
    } finally {
      b.unmount()
    }
  })

  it('skips a tick while a field has focus, and says that it did', async () => {
    vi.useFakeTimers()
    const run = vi.fn()
    let paused!: Ref<boolean>
    const view = page(() => {
      paused = usePolling(run, 1000).paused
      return () => h('div')
    })
    const field = document.createElement('input')
    document.body.appendChild(field)
    field.focus()

    await vi.advanceTimersByTimeAsync(1_000)

    // A re-render can drop the caret, so the tick is skipped rather than fired.
    expect(run).not.toHaveBeenCalled()
    expect(paused.value).toBe(true)

    field.blur()
    await vi.advanceTimersByTimeAsync(1_000)
    expect(run).toHaveBeenCalledTimes(1)
    expect(paused.value).toBe(false)
    view.unmount()
  })
})

describe('useNow', () => {
  afterEach(() => {
    unmountKept()
    vi.useRealTimers()
  })

  it('stops its clock while its page is deactivated and catches up on return', async () => {
    vi.useFakeTimers()
    let now!: Ref<number>
    const view = page(() => {
      now = useNow(1000)
      return () => h('div')
    })
    const atMount = now.value

    await vi.advanceTimersByTimeAsync(1_100)
    expect(now.value).toBeGreaterThan(atMount)

    await view.leave()
    const whenLeft = now.value
    await vi.advanceTimersByTimeAsync(10_000)

    expect(now.value).toBe(whenLeft)

    await view.enter()

    // "Updated 0s ago" on return, not the age the page had when it was left.
    expect(now.value).toBe(Date.now())
    const whenBack = now.value
    await vi.advanceTimersByTimeAsync(1_100)
    expect(now.value).toBeGreaterThan(whenBack)

    view.unmount()
    const afterUnmount = now.value
    await vi.advanceTimersByTimeAsync(10_000)
    expect(now.value).toBe(afterUnmount)
  })
})

describe('onReactivated', () => {
  afterEach(unmountKept)
  it('runs on return only, not on the first mount', async () => {
    const hook = vi.fn()
    const view = page(() => {
      onReactivated(hook)
      return () => h('div')
    })
    await nextTick()

    expect(hook).not.toHaveBeenCalled()

    await view.leave()
    await view.enter()
    expect(hook).toHaveBeenCalledTimes(1)

    await view.leave()
    await view.enter()
    expect(hook).toHaveBeenCalledTimes(2)
    view.unmount()
  })

  it('never runs for a view mounted outside KeepAlive', () => {
    const hook = vi.fn()
    pageSetup = () => {
      onReactivated(hook)
      return () => h('div')
    }
    const wrapper = mount(Page)
    expect(hook).not.toHaveBeenCalled()
    wrapper.unmount()
    expect(hook).not.toHaveBeenCalled()
  })
})

describe('interval pairing gate', () => {
  // Raw sources, so the check is over what is shipped: `.vue` files included, specs and
  // the generated bundle left out.
  const sources = import.meta.glob(['../**/*.vue', '../**/*.ts', '!../**/*.spec.ts'], {
    eager: true,
    query: '?raw',
    import: 'default',
  }) as Record<string, string>

  /** Comments stripped first: a mention in prose is not a call, and must not satisfy the gate. */
  function codeOnly(text: string): string {
    return text
      .replace(/<!--[\s\S]*?-->/g, ' ')
      .replace(/\/\*[\s\S]*?\*\//g, ' ')
      .replace(/(^|[^:\\])\/\/[^\n]*/g, '$1')
  }

  it('every file that keeps its own interval also stops it on deactivation and unmount', () => {
    const unpaired = Object.entries(sources)
      .filter(([, text]) => codeOnly(text).includes('setInterval('))
      .filter(([, text]) => {
        const code = codeOnly(text)
        return !code.includes('onDeactivated(') || !code.includes('onBeforeUnmount(')
      })
      .map(([path]) => path)

    expect(unpaired).toEqual([])
  })
})
