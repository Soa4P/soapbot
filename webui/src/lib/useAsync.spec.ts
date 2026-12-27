/**
 * Two overlapping reloads used to settle in whatever order the network returned them.
 *
 * The visible symptom was a panel showing the *older* snapshot after pressing refresh,
 * or — worse — correct data with a red error banner on top, because a stale rejection
 * landed after a fresh success. These tests pin the ordering rules, not the markup:
 * only the newest request may write data, write an error, or clear the spinner.
 *
 * And the shared cache is per identity: an entry asked for under one account must
 * never be painted for another that signs in on the same browser profile.
 */
import { mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import { sessionChanged } from '@/lib/identity'
import { clearAsyncCache, useAsync } from './useAsync'

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
  reject: (reason: unknown) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

/** `useAsync` registers `onMounted`, so it has to run inside a real component. */
function mountHook(loader: () => Promise<string>, cacheKey?: string) {
  let hook!: ReturnType<typeof useAsync<string>>
  const wrapper = mount(
    defineComponent({
      setup() {
        hook = useAsync(loader, cacheKey)
        return () => null
      },
    }),
  )
  return { hook, wrapper }
}

/** Build a loader that hands out one deferred per call, in order. */
function queuedLoader(queue: Deferred<string>[]) {
  return vi.fn(() => {
    const next = queue.shift()
    if (!next) throw new Error('loader called more times than the test queued')
    return next.promise
  })
}

describe('useAsync request sequencing', () => {
  it('keeps the newest result when an older request settles later', async () => {
    const first = deferred<string>()
    const second = deferred<string>()
    const loader = queuedLoader([first, second])
    const { hook } = mountHook(loader)

    // Mount already fired one request; this is the second, i.e. the newest.
    const newest = hook.reload()
    expect(loader).toHaveBeenCalledTimes(2)

    second.resolve('new')
    await newest
    first.resolve('old')
    await Promise.resolve()

    expect(hook.data.value).toBe('new')
  })

  it('does not let a stale failure overwrite a fresh success', async () => {
    const first = deferred<string>()
    const second = deferred<string>()
    const loader = queuedLoader([first, second])
    const { hook } = mountHook(loader)

    const newest = hook.reload()
    second.resolve('fresh')
    await newest

    first.reject(new ApiError(500, 'boom'))
    await Promise.resolve()

    expect(hook.data.value).toBe('fresh')
    expect(hook.error.value).toBe('')
  })

  it('keeps the spinner on until the newest request settles', async () => {
    const first = deferred<string>()
    const second = deferred<string>()
    const loader = queuedLoader([first, second])
    const { hook } = mountHook(loader)

    const newest = hook.reload()
    expect(hook.loading.value).toBe(true)

    // The older request finishing first must not hide that one is still outstanding.
    first.resolve('old')
    await Promise.resolve()
    expect(hook.loading.value).toBe(true)

    second.resolve('new')
    await newest
    expect(hook.loading.value).toBe(false)
  })

  it('reports the failure of the newest request', async () => {
    const only = deferred<string>()
    const loader = queuedLoader([only])
    const { hook } = mountHook(loader)

    only.reject(new ApiError(503, 'not initialised'))
    await Promise.resolve()

    expect(hook.error.value).toBe('not initialised')
    expect(hook.loading.value).toBe(false)
  })

  it('clears a previous error as soon as a new request starts', async () => {
    const first = deferred<string>()
    const second = deferred<string>()
    const loader = queuedLoader([first, second])
    const { hook } = mountHook(loader)

    first.reject(new ApiError(500, 'old failure'))
    await Promise.resolve()
    expect(hook.error.value).toBe('old failure')

    const retry = hook.reload()
    expect(hook.error.value).toBe('')
    second.resolve('ok')
    await retry
    expect(hook.data.value).toBe('ok')
  })

  it('does not apply a result that arrives after the component is gone', async () => {
    const only = deferred<string>()
    const loader = queuedLoader([only])
    const { hook, wrapper } = mountHook(loader)

    wrapper.unmount()
    only.resolve('late')
    await Promise.resolve()
    await Promise.resolve()

    expect(hook.data.value).toBeNull()
    expect(hook.error.value).toBe('')
  })
})

describe('useAsync cache is per identity', () => {
  const KEY = 'spec.identity'
  const settle = async () => {
    await Promise.resolve()
    await Promise.resolve()
  }

  // The cache is module-level and the TTL is longer than this file.
  beforeEach(clearAsyncCache)

  it('an entry asked for under one identity is not served to the next', async () => {
    const first = vi.fn(async () => 'alice')
    const a = mountHook(first, KEY)
    await settle()
    expect(a.hook.data.value).toBe('alice')
    a.wrapper.unmount()

    // Another account signed in on this browser profile.
    sessionChanged()

    const second = vi.fn(async () => 'bob')
    const b = mountHook(second, KEY)
    await settle()
    expect(second).toHaveBeenCalledTimes(1)
    expect(b.hook.data.value).toBe('bob')
    b.wrapper.unmount()
  })

  it('an answer that lands after the change belongs to nobody: not applied, not kept', async () => {
    // A component that outlives the change (it sits outside the kept-alive pages).
    const slow = deferred<string>()
    const loader = vi.fn(() => slow.promise)
    const a = mountHook(loader, KEY)
    expect(loader).toHaveBeenCalledTimes(1)

    sessionChanged()
    slow.resolve('alice')
    await settle()
    // Not applied to the page that asked: it describes the previous session.
    expect(a.hook.data.value).toBeNull()
    a.wrapper.unmount()

    const next = vi.fn(async () => 'bob')
    const b = mountHook(next, KEY)
    await settle()
    // And not kept for the next identity.
    expect(next).toHaveBeenCalledTimes(1)
    expect(b.hook.data.value).toBe('bob')
    b.wrapper.unmount()
  })

  it('within one identity the cache still paints at once and confirms in the background', async () => {
    const first = vi.fn(async () => 'alice')
    const a = mountHook(first, KEY)
    await settle()
    a.wrapper.unmount()

    const second = vi.fn(async () => 'alice')
    const b = mountHook(second, KEY)
    expect(b.hook.data.value).toBe('alice')
    await settle()
    expect(second).toHaveBeenCalledTimes(1)
    b.wrapper.unmount()
  })
})
