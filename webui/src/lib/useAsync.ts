import { onMounted, onUnmounted, ref, watch } from 'vue'

import { ApiError } from '@/api/client'
import { identityEpoch, onIdentityChange } from '@/lib/identity'
import { refreshTick } from '@/lib/refresh'

/**
 * Load-once-plus-on-refresh, with an error string a panel can render.
 *
 * Deliberately not a polling hook: every view here is a snapshot, and a 2-second poll
 * on six panels is six times the load for information nobody watches change. The
 * global refresh button is the update mechanism.
 *
 * A short-lived module-level cache makes switching pages instant. Every view used to
 * re-fetch on mount with nothing shown in between, so 01→09 and back always cost two
 * round trips and two blank frames. Cached data is painted immediately and refreshed
 * in the background, so the page is never both stale *and* empty.
 *
 * An entry belongs to the identity that asked for it. The cache is shared by every
 * page in the tab, so without that it was also shared between two accounts signing in
 * on the same browser profile: the next account's overview painted the previous one's
 * providers for as long as the entry lived. Entries are stamped with the identity
 * epoch their request set out under, dropped on a change of identity, and never
 * served to a later one. An answer that lands *after* the change describes the
 * previous session, so it is neither applied nor cached.
 */
const CACHE_TTL_MS = 15_000
const cache = new Map<string, { at: number; epoch: number; data: unknown }>()

onIdentityChange(() => cache.clear())

/** Drop everything; used by the global refresh button, which means "really reload". */
export function clearAsyncCache(): void {
  cache.clear()
}

export function useAsync<T>(loader: () => Promise<T>, cacheKey?: string) {
  const data = ref<T | null>(null) as { value: T | null }
  const error = ref('')
  /** HTTP status of the last failure, 0 when there was none. A page that can explain
   *  "this needs a credential" must be able to tell 401/403 from a real error; the
   *  message alone is server-authored English and is not a translated surface. */
  const errorStatus = ref(0)
  const loading = ref(false)

  /**
   * Which request this hook is currently waiting for.
   *
   * Without it, two overlapping reloads settle in whatever order the network returns
   * them, and the slower one wins — so pressing the global refresh while a slow page load
   * is in flight can leave the panel showing the *older* snapshot with no error to
   * explain it. The same race makes a failed request overwrite a successful one, which
   * is how a page ends up displaying data and an error banner at the same time.
   *
   * A counter rather than ``AbortController``: the request has already been sent and the
   * server has already done the work, so cancelling saves nothing here. What has to be
   * prevented is the late result being *applied*, and comparing an integer does that in
   * one line with no cleanup to forget.
   */
  let seq = 0
  let disposed = false

  onUnmounted(() => {
    // Invalidates any request still in flight. Without this, navigating away while a
    // slow read is pending writes into refs of a destroyed component and into the
    // module cache, where a later view can pick up data from a page it never opened.
    disposed = true
    seq += 1
  })

  async function reload(): Promise<void> {
    if (disposed) return
    const mine = ++seq
    // The identity this request set out under. An answer that lands after the session
    // changed belongs to the page that asked, not to the next account's copy of it.
    const epoch = identityEpoch.value
    // Gone with its identity, too. The kept-alive pages are unmounted on a change
    // (`AppShell` keys them by the epoch), so this is for a consumer that outlives
    // one: it keeps what it had rather than take an answer about the previous session.
    const stale = () => disposed || mine !== seq || epoch !== identityEpoch.value
    loading.value = true
    // A previous failure must not stay on screen while its replacement is loading;
    // the result of the new request is the only thing that can clear it otherwise.
    error.value = ''
    errorStatus.value = 0
    try {
      const result = await loader()
      if (stale()) return
      data.value = result
      if (cacheKey) cache.set(cacheKey, { at: Date.now(), epoch, data: result })
    } catch (err) {
      // The failure path needs the same guard as the success path. A stale rejection
      // overwriting a fresh success is the worse of the two bugs: the page shows correct
      // data with a red banner, and the operator reports the data as wrong.
      if (stale()) return
      error.value = err instanceof ApiError ? err.message : String(err)
      errorStatus.value = err instanceof ApiError ? err.status : 0
    } finally {
      // Only the newest request may clear the spinner; an older one finishing first
      // would hide the fact that a request is still outstanding.
      if (!disposed && mine === seq) loading.value = false
    }
  }

  onMounted(() => {
    const hit = cacheKey ? cache.get(cacheKey) : undefined
    if (hit && hit.epoch === identityEpoch.value && Date.now() - hit.at < CACHE_TTL_MS) {
      // Show what we have, then confirm it. Marking ``loading`` while content is
      // already visible would reintroduce the skeleton on every page switch.
      data.value = hit.data as T
      void reload()
      return
    }
    void reload()
  })

  watch(refreshTick, () => {
    cache.clear()
    void reload()
  })

  return { data, error, errorStatus, loading, reload }
}

/**
 * Treat a 503 from an optional subsystem as a state, not a failure.
 *
 * Matches the raw detail the backend sends, which is deliberately English: internal
 * error text is not a translated surface (see the backend catalogue's note). The old
 * Chinese alternative here was a leftover from before that rule, and matched nothing.
 */
export function isUnavailable(err: string): boolean {
  return err.includes('not initialised')
}
