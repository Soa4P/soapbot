import { onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from 'vue'

/**
 * Interval refresh that gets out of the way.
 *
 * The panel used to `setInterval(load, 4000)` and replace the whole array on every
 * tick. Three things went wrong at once: the list was rebuilt under the cursor while
 * someone was reading it, the page kept polling in a background tab (and in every tab
 * at once), and each tick re-rendered even when nothing had changed.
 *
 * This keeps the timer but skips a tick when refreshing would be disruptive:
 *  - the tab is hidden (nobody is looking; a background tab polling is pure load),
 *  - the person is scrolling (the list would jump under their finger),
 *  - focus is in a field (a re-render can drop the caret).
 *
/**
 * ``paused`` is exposed so the page can say *why* the numbers are standing still
 * instead of looking frozen.
 *
 * Every panel page lives inside ``<KeepAlive>`` (``AppShell``), so leaving a page
 * only *deactivates* it. Both hooks here therefore stop on ``onDeactivated`` and
 * resume on ``onActivated``: a poll that only stopped on unmount kept running —
 * in every open tab, for a page nobody was looking at — for as long as the panel
 * stayed open. A view that needs its own timer owes the same pairing, which
 * ``polling.spec.ts`` enforces.
 */
/** Set while a scroll is in progress, cleared shortly after it stops. */
let scrolling = false
let scrollIdleTimer: number | undefined
/**
 * How many mounted polling hooks share the one document-level scroll listener.
 *
 * Adding and removing the same function per hook looked symmetric but was not: the
 * browser dedupes identical listeners, so the first page to unmount removed the listener
 * while other pages were still polling. Those pages then never saw a scroll again and
 * refreshed under the reader's cursor. The listener now lives while at least one hook
 * does.
 */
let scrollSubscribers = 0

function onAnyScroll(): void {
  scrolling = true
  if (scrollIdleTimer) window.clearTimeout(scrollIdleTimer)
  // A short grace period, not the whole scroll: the list should resume soon after the
  // person stops looking at a fixed spot, not only when they leave the page.
  scrollIdleTimer = window.setTimeout(() => {
    scrolling = false
  }, 1200)
}

function subscribeScroll(): void {
  scrollSubscribers += 1
  if (scrollSubscribers === 1) {
    window.addEventListener('scroll', onAnyScroll, { passive: true, capture: true })
  }
}

function unsubscribeScroll(): void {
  scrollSubscribers = Math.max(0, scrollSubscribers - 1)
  if (scrollSubscribers > 0) return
  window.removeEventListener('scroll', onAnyScroll, { capture: true })
  if (scrollIdleTimer !== undefined) {
    window.clearTimeout(scrollIdleTimer)
    scrollIdleTimer = undefined
  }
  scrolling = false
}

/**
 * Whether refreshing right now would be disruptive.
 *
 * Exported because two pages keep their own timer (a manual "follow" toggle on the trace
 * list, and the QR-code poll that has to stay at 3s). They need the same rule, and a
 * second copy of it would drift.
 */
export function refreshWouldDisrupt(): boolean {
  if (typeof document === 'undefined') return false
  if (document.visibilityState === 'hidden') return true
  if (scrolling) return true
  const active = document.activeElement
  if (!active) return false
  return ['INPUT', 'TEXTAREA', 'SELECT'].includes(active.tagName)
}

export function usePolling(run: () => void | Promise<void>, intervalMs: number) {
  const paused = ref(false)
  /** When the last successful tick actually ran; 0 until the first one. */
  const lastRunAt = ref(0)
  let timer: number | undefined

  function busy(): boolean {
    return refreshWouldDisrupt()
  }

  function tick(): void {
    if (busy()) {
      paused.value = true
      return
    }
    paused.value = false
    lastRunAt.value = Date.now()
    void run()
  }

  function start(): void {
    // Idempotent: under KeepAlive `onActivated` also runs right after `onMounted`.
    if (timer !== undefined) return
    timer = window.setInterval(tick, intervalMs)
  }

  function stop(): void {
    if (timer !== undefined) window.clearInterval(timer)
    timer = undefined
  }

  onMounted(() => {
    start()
    subscribeScroll()
  })

  onDeactivated(stop)

  onActivated(() => {
    // First mount: `onMounted` has already started the timer.
    if (timer !== undefined) return
    start()
    // Coming back to the page: the numbers have stood still since it was left,
    // so refresh now instead of at the next whole interval.
    tick()
  })

  onBeforeUnmount(() => {
    stop()
    unsubscribeScroll()
  })

  return { paused, lastRunAt }
}

/**
 * A clock that ticks, so "updated 12s ago" actually counts up.
 *
 * `Date.now()` inside a computed is not reactive: the value is computed once and then
 * frozen, which produces a timestamp that says "3s ago" forever. One shared timer per
 * page is cheaper than one per label, and it stops with the component — and, like
 * `usePolling`, with the page being deactivated.
 */
export function useNow(intervalMs = 1000) {
  const now = ref(Date.now())
  let timer: number | undefined

  function start(): void {
    if (timer !== undefined) return
    timer = window.setInterval(() => {
      now.value = Date.now()
    }, intervalMs)
  }

  function stop(): void {
    if (timer !== undefined) window.clearInterval(timer)
    timer = undefined
  }

  onMounted(start)
  onDeactivated(stop)
  onActivated(() => {
    if (timer !== undefined) return
    now.value = Date.now()
    start()
  })
  onBeforeUnmount(stop)

  return now
}
