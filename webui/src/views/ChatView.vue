<script setup lang="ts">
import { computed, nextTick, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError, api, chatApi, type ChatAccount, type ChatMessage, type ChatSessionRow } from '@/api/client'
import MessageBubble from '@/components/chat/MessageBubble.vue'
import NoteComposer from '@/components/chat/NoteComposer.vue'
import { t } from '@/i18n'
import { clearAllDrafts, DRAFT_PREFIX, draftsEpochNow } from '@/lib/drafts'

const router = useRouter()

const me = ref<ChatAccount | null>(null)
const surfaces = ref<{ talk: boolean }>({ talk: false })
const sessions = ref<ChatSessionRow[]>([])
const scope = ref<'all' | 'member'>('member')
const activeKey = ref('')
const messages = ref<ChatMessage[]>([])
const cursor = ref(0)
const hasOlder = ref(false)
const loadingSessions = ref(true)
const loadingMessages = ref(false)
const loadingEarlier = ref(false)
const saving = ref(false)
/** The session whose submit is in flight: a switch must not disable the new session's composer. */
const savingKey = ref('')
const error = ref('')
/** Failure of the initial load (account, surfaces, session list), separate from a
 *  failure opening one conversation: its retry reloads bootstrap, not an empty key. */
const bootstrapError = ref('')
const noteError = ref('')
const query = ref('')
const onlyMine = ref(true)
const detailOpen = ref(false)
const unread = ref(0)

const scroller = ref<HTMLElement | null>(null)
const streamState = ref<'live' | 'reconnecting' | 'off'>('off')
const draft = ref('')
let source: EventSource | null = null
let pendingId = -1
let sessionsTimer: ReturnType<typeof setInterval> | null = null
let streamRetry: ReturnType<typeof setTimeout> | null = null

/** How long to wait before recreating a stream the browser gave up on (HTTP error → CLOSED). */
const STREAM_RETRY_MS = 3_000
/** The retry delay doubles while streams keep failing, up to this ceiling. */
const STREAM_RETRY_MAX_MS = 30_000
let streamRetryDelay = STREAM_RETRY_MS

/**
 * Identity of the open view, for every async continuation.
 *
 * Each open of a session bumps `viewSeq`. A continuation captures `(seq, key)`
 * and may touch the list only while both still match: a response that lands
 * after the user switched sessions belongs to a view that no longer exists.
 * The key alone is not enough — A → B → A reopens the same key while the first
 * A request is still in flight, and that stale page must not win.
 */
let viewSeq = 0

/** True while KeepAlive has this view deactivated, or after unmount: no SSE. */
let streamHeld = false

/** Set on unmount alone: a late result must not write a draft after sign-out. */
let unmounted = false

/**
 * Talk bubbles not yet matched to their archived row, whether the POST answered
 * without naming it or its outcome was lost entirely. The in-order read replaces
 * each with the row it archived: by `client_id` when the row carries one, by text
 * only for an answered send against a legacy row (text alone cannot tell two sends
 * of the same words apart).
 */
const settledTalk: { id: number; client_id: string; content: string; confirmed: boolean }[] = []

/**
 * How long an unconfirmed send waits for its archive row before it is shown as
 * failed, and how many further waits a failed check may take.
 *
 * "Unconfirmed" exists for the send whose answer was lost after the server
 * archived it. It must not become a state a message stays in forever: when the
 * request never arrived, no row is ever going to clear it. The server archives
 * the user row before it asks the model anything, so a tail read that succeeds
 * after the grace and still holds no row for the send means it was not delivered.
 */
const UNCONFIRMED_GRACE_MS = 60_000
const UNCONFIRMED_RECHECKS = 2

/** Grace timers of unconfirmed sends, by bubble id. A bubble that settles cancels its own. */
const unconfirmedTimers = new Map<number, ReturnType<typeof setTimeout>>()

function clearUnconfirmedTimers(): void {
  for (const timer of unconfirmedTimers.values()) clearTimeout(timer)
  unconfirmedTimers.clear()
}

/** Stable id for one talk send, echoed by the server on the archived row. */
function newClientId(): string {
  const c = globalThis.crypto as Crypto | undefined
  if (c && typeof c.randomUUID === 'function') return `c-${c.randomUUID()}`
  // degraded: a browser without randomUUID still gets a collision-resistant-enough id.
  return `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

/** Notes whose save failed while their draft slot was taken: one retry entry each. */
const unsavedNotes = ref<{ key: string; text: string }[]>([])

/**
 * Account-scoped draft key (audit S-FE-06).
 *
 * Drafts used to be keyed by session alone, so two accounts sharing a browser
 * profile read each other's unsent text, and a key outlived the account it belonged
 * to. The account id is now part of the key; sign-out still clears every
 * `soapbot.draft.*` entry because the browser profile is shared.
 */
function draftKey(session: string): string {
  return `${DRAFT_PREFIX}${me.value?.id ?? 'anon'}.${session}`
}

function loadDraft(session: string): string {
  try {
    return localStorage.getItem(draftKey(session)) ?? ''
  } catch {
    // degraded: storage 被禁/满时草稿不可用，空串继续——不影响消息读取。
    return ''
  }
}

function saveDraft(session: string, text: string): void {
  try {
    if (text) localStorage.setItem(draftKey(session), text)
    else localStorage.removeItem(draftKey(session))
  } catch {
    // degraded: storage 满或被禁时草稿不持久化，当前输入不受影响。
  }
}

/** Whether `text` is already parked in a draft as a whole segment, not a substring. */
function draftHolds(existing: string, text: string): boolean {
  const trimmed = text.trim()
  if (!trimmed) return true
  // Whole segment with newline boundaries: matches multi-line messages too, while
  // "ok" is not considered present in "okay".
  return (
    existing === trimmed ||
    existing.startsWith(`${trimmed}\n`) ||
    existing.endsWith(`\n${trimmed}`) ||
    existing.includes(`\n${trimmed}\n`)
  )
}

/**
 * Keep a talk send's text where the user will find it: in the composer when its
 * session is open and the input is empty, otherwise in the session's stored draft.
 * When a draft slot already holds other text, the new text is appended rather than
 * silently dropped — a taken slot used to lose the failed message. A message already
 * present as its own line is not repeated (a substring check dropped "ok" whenever
 * the draft held "okay").
 */
function parkDraftText(key: string, text: string): void {
  const trimmed = text.trim()
  if (!trimmed) return
  if (key === activeKey.value) {
    if (draft.value.trim() === '') {
      draft.value = text
      saveDraft(key, text)
    } else if (!draftHolds(draft.value, trimmed)) {
      draft.value = `${draft.value}\n${text}`
      saveDraft(key, draft.value)
    }
    return
  }
  const stored = loadDraft(key)
  if (stored.trim() === '') saveDraft(key, text)
  else if (!draftHolds(stored, trimmed)) saveDraft(key, `${stored}\n${text}`)
}

/** This account's conversation session; empty when talk is off. */
const talkKey = computed(() =>
  me.value && surfaces.value.talk ? `web:private:account-${me.value.id}` : '',
)
const isTalkSession = computed(() => activeKey.value !== '' && activeKey.value === talkKey.value)

const visibleSessions = computed(() => {
  const needle = query.value.trim().toLowerCase()
  const allowed = new Set(me.value?.sessions ?? [])
  return sessions.value.filter((row) => {
    if (onlyMine.value && scope.value === 'member' && allowed.size > 0) {
      if (!allowed.has(row.session_key)) return false
    }
    if (!needle) return true
    return (
      row.session_key.toLowerCase().includes(needle) ||
      sessionLabel(row.session_key).toLowerCase().includes(needle)
    )
  })
})

const activeSession = computed(
  () => sessions.value.find((row) => row.session_key === activeKey.value) ?? null,
)

/** Unsaved notes belong to the session they were written in; show only those. */
const visibleUnsavedNotes = computed(() =>
  unsavedNotes.value.filter((entry) => entry.key === activeKey.value),
)

/** `qq:group:12345` reads as `群 12345`; the talk session gets its own name. */
function sessionLabel(key: string): string {
  if (talkKey.value && key === talkKey.value) return t('chat.session.webTalk')
  const [platform, kind, ...rest] = key.split(':')
  const id = rest.join(':')
  if (!platform || !kind || !id) return key
  if (kind === 'group') return `群 ${id}`
  if (kind === 'private' || kind === 'c2c') return `私聊 ${id}`
  return key
}

function sessionTime(seconds: number): string {
  if (!seconds) return ''
  const date = new Date(seconds * 1000)
  const today = new Date()
  const sameDay =
    date.getFullYear() === today.getFullYear() &&
    date.getMonth() === today.getMonth() &&
    date.getDate() === today.getDate()
  return sameDay
    ? new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' }).format(date)
    : new Intl.DateTimeFormat(undefined, { month: '2-digit', day: '2-digit' }).format(date)
}

async function scrollToBottom(smooth = false): Promise<void> {
  await nextTick()
  const el = scroller.value
  if (!el) return
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches
  el.scrollTo({ top: el.scrollHeight, behavior: smooth && !reduced ? 'smooth' : 'auto' })
}

function closeStream(): void {
  // A scheduled reconnect belongs to the stream being closed: a session switch or a
  // deactivation must not leave a timer that reopens it later.
  if (streamRetry !== null) {
    clearTimeout(streamRetry)
    streamRetry = null
  }
  source?.close()
  source = null
}

/** Whether a continuation captured at `seq` may still write to the open view. */
function isCurrent(seq: number, key: string): boolean {
  // `!unmounted`: a response that lands after the page closed must not reopen a stream
  // or write to refs of a destroyed component (KeepAlive only defers unmount on
  // deactivation; the identity epoch / route teardown really unmounts it).
  return !unmounted && seq === viewSeq && key === activeKey.value
}

function hasRow(id: number): boolean {
  return messages.value.some((row) => row.id === id)
}

/**
 * Add one archived row, keeping the list in server-id order; pending bubbles
 * (negative ids) stay at the tail. False when the row is already shown — the
 * same note arrives as a receipt and again on the stream, and it must render once.
 *
 * The tail is the pending region: an archived row only ever goes into the archived
 * prefix. Walking back from `list.length` used to stop at the first negative id and
 * leave the new row *after* the bubble, so an older row arriving while a send was in
 * flight rendered out of order ([10, -1, 11] instead of [10, 11, -1]).
 */
function insertArchived(row: ChatMessage): boolean {
  if (hasRow(row.id)) return false
  const list = messages.value
  const firstPending = list.findIndex((item) => item.id < 0)
  const end = firstPending < 0 ? list.length : firstPending
  let at = end
  while (at > 0 && list[at - 1]!.id > row.id) at -= 1
  list.splice(at, 0, row)
  return true
}

/**
 * `row` is the archive copy of a talk bubble that is still showing locally: drop
 * that bubble so the archived row is its only copy. A row that names a client id
 * matches only that bubble (two sends of the same text are two messages); a legacy
 * row without one is paired by content, oldest first, and only with a bubble whose
 * POST had answered — an unconfirmed send must never be claimed by text.
 */
function consumeSettled(row: ChatMessage): void {
  if (row.role !== 'user') return
  let at = -1
  if (row.client_id) {
    at = settledTalk.findIndex((entry) => entry.client_id === row.client_id)
  } else {
    const content = row.content.trim()
    at = settledTalk.findIndex((entry) => entry.confirmed && entry.content === content)
  }
  if (at < 0) return
  const [entry] = settledTalk.splice(at, 1)
  messages.value = messages.value.filter((item) => item.id !== entry!.id)
  const timer = unconfirmedTimers.get(entry!.id)
  if (timer !== undefined) {
    clearTimeout(timer)
    unconfirmedTimers.delete(entry!.id)
  }
}

/**
 * The archived row for a talk bubble sent while the read stood at `readBefore`.
 *
 * The server archives a turn before it answers the POST, and the stream can
 * deliver that row first — a slow pipeline makes that the usual order, a refusal
 * archived ahead of its 429 makes it the certain one. A bubble settling after
 * its own row is already on screen must not be registered for a later swap.
 */
function archiveCopy(
  content: string,
  readBefore: number,
  clientId: string,
): ChatMessage | undefined {
  const exact = messages.value.find(
    (row) => row.id > 0 && row.role === 'user' && row.client_id === clientId,
  )
  if (exact) return exact
  // Legacy rows (or an older backend) carry no client id: content pairing only
  // among rows that have none, so two same-text sends cannot claim each other's row.
  return messages.value.find(
    (row) =>
      row.id > readBefore &&
      row.role === 'user' &&
      !row.client_id &&
      row.content.trim() === content,
  )
}

/**
 * Apply rows from an in-order read (an SSE frame or a forward page) and return
 * how many were new.
 *
 * Only this moves `cursor`. A single receipt never does: it can be newer than
 * rows the read has not delivered yet, and a cursor jumped past them would hide
 * them until the session was reopened. Ids are global across sessions, so gaps
 * between one session's rows are normal and not a reason to skip anything.
 */
function applyRead(key: string, seq: number, rows: ChatMessage[]): number {
  let added = 0
  if (!isCurrent(seq, key)) return added
  for (const row of rows) {
    if (row.session_key !== key || row.id <= 0) continue
    // Already read: EventSource reconnects replay from the cursor its URL was
    // built with, so a row can be delivered twice.
    if (row.id <= cursor.value) continue
    cursor.value = row.id
    consumeSettled(row)
    if (insertArchived(row)) added += 1
  }
  return added
}

/** Recreate a stream the browser closed on an HTTP error, backing off while it keeps failing. */
function scheduleStreamRetry(): void {
  if (streamRetry !== null || streamHeld || unmounted) return
  const delay = Math.min(streamRetryDelay, STREAM_RETRY_MAX_MS)
  streamRetryDelay = Math.min(streamRetryDelay * 2, STREAM_RETRY_MAX_MS)
  streamRetry = setTimeout(() => {
    streamRetry = null
    if (streamHeld || unmounted || !activeKey.value) return
    openStream()
  }, delay)
}

function openStream(): void {
  closeStream()
  const key = activeKey.value
  // No background stream: a deactivated or unmounted view has nobody to show rows to.
  if (!key || streamHeld) return
  const seq = viewSeq
  const stream = new EventSource(chatApi.streamUrl(key, cursor.value))
  source = stream
  stream.onmessage = (event) => {
    // A frame from a stream that was closed or replaced belongs to an earlier view.
    if (source !== stream) return
    try {
      const row = JSON.parse(event.data) as ChatMessage
      if (applyRead(key, seq, [row]) > 0) {
        if (document.hidden) unread.value += 1
        void scrollToBottom(true)
      }
    } catch {
      // ignored: a malformed frame is dropped; the next poll replays from the same cursor.
    }
  }
  stream.onerror = () => {
    if (source !== stream) return
    // EventSource retries transient drops on its own, but an HTTP error (a proxy's
    // 502 while the API restarts) closes it for good — readyState CLOSED, no retry
    // from the browser. The badge below says the stream is down; recreating it after
    // a pause is what keeps new rows coming instead of a dead stream until reload.
    streamState.value = 'reconnecting'
    if (stream.readyState === 2) {
      // EventSource.CLOSED
      closeStream()
      scheduleStreamRetry()
    }
  }
  stream.onopen = () => {
    if (source !== stream) return
    streamState.value = 'live'
    streamRetryDelay = STREAM_RETRY_MS
  }
}

/**
 * Before leaving a session, keep the text of talk bubbles that exist only in this
 * view: a definite failure (nothing was archived) is parked in that session's draft
 * right away; an unconfirmed send is checked against the archive first, so text that
 * was actually archived does not come back as an inviting duplicate.
 */
function parkUndeliveredBubbles(key: string): void {
  const readBefore = cursor.value
  for (const row of messages.value) {
    if (row.id >= 0 || row.role !== 'user') continue
    if (row.state === 'send_failed') parkDraftText(key, row.content)
    else if (row.state === 'unconfirmed' && row.client_id) {
      void keepUndeliveredTalk(key, readBefore, row.client_id, row.content, false)
    }
  }
}

async function openSession(key: string): Promise<void> {
  if (activeKey.value === key && messages.value.length > 0) {
    detailOpen.value = true
    return
  }
  if (activeKey.value) {
    // The bubbles that would go with this view (failed or still unconfirmed talk
    // sends) hand their text back to the session's draft first.
    parkUndeliveredBubbles(activeKey.value)
    saveDraft(activeKey.value, draft.value)
  }
  draft.value = loadDraft(key)
  activeKey.value = key
  detailOpen.value = true
  const seq = ++viewSeq
  messages.value = []
  settledTalk.length = 0
  clearUnconfirmedTimers()
  cursor.value = 0
  hasOlder.value = false
  loadingEarlier.value = false
  loadingMessages.value = true
  error.value = ''
  noteError.value = ''
  unread.value = 0
  closeStream()
  try {
    // `latest`, not `after_id: 0`: the first screen of an old session must show the
    // newest page. The forward cursor only answers "what arrived since N", which is
    // the wrong question for a session with months of history.
    const page = await chatApi.messages(key, { latest: true, limit: 100 })
    if (!isCurrent(seq, key)) return
    messages.value = page.messages
    const last = page.messages[page.messages.length - 1]
    cursor.value = last ? last.id : 0
    hasOlder.value = page.has_older ?? false
    await scrollToBottom()
    if (!isCurrent(seq, key)) return
    openStream()
  } catch (err) {
    if (!isCurrent(seq, key)) return
    if (err instanceof ApiError && err.status === 401) {
      // A deactivated view has no business pulling the user off the page they moved
      // to; the 401 event already asks the global handler for the login state.
      if (!streamHeld) await router.replace({ path: '/chat/login', query: { next: '/chat' } })
      return
    }
    error.value = err instanceof Error ? err.message : t('chat.messages.error')
  } finally {
    // A stale open must not clear the loading flag its successor owns.
    if (isCurrent(seq, key)) loadingMessages.value = false
  }
}

async function loadEarlier(): Promise<void> {
  if (loadingEarlier.value || !activeKey.value || messages.value.length === 0) return
  const key = activeKey.value
  const seq = viewSeq
  // The oldest archived row, not `messages[0]`: a pending bubble is negative and
  // would be sent as a cursor.
  const firstId = messages.value.find((row) => row.id > 0)?.id
  if (firstId === undefined) return
  loadingEarlier.value = true
  const el = scroller.value
  const heightBefore = el?.scrollHeight ?? 0
  try {
    const page = await chatApi.messages(key, { beforeId: firstId, limit: 100 })
    if (!isCurrent(seq, key)) return
    for (const row of page.messages) insertArchived(row)
    hasOlder.value = page.has_older ?? false
    await nextTick()
    if (!isCurrent(seq, key)) return
    if (el) el.scrollTop = el.scrollHeight - heightBefore
  } catch {
    if (isCurrent(seq, key)) noteError.value = t('chat.messages.error')
  } finally {
    if (isCurrent(seq, key)) loadingEarlier.value = false
  }
}

/** Read the tail of an open session: an in-order read, so it moves the cursor. */
async function syncTail(key: string, seq: number): Promise<void> {
  const page = await chatApi.messages(key, { afterId: cursor.value, limit: 100 })
  applyRead(key, seq, page.messages)
}

/** Record the POST's answer on a talk bubble: the archive now holds a row for it. */
function settleTalk(
  optimistic: ChatMessage,
  state: 'ok' | 'rejected' | 'unconfirmed',
  reason?: string,
  confirmed = true,
): void {
  if (!settledTalk.some((entry) => entry.id === optimistic.id)) {
    settledTalk.push({
      id: optimistic.id,
      client_id: optimistic.client_id ?? '',
      content: optimistic.content,
      confirmed,
    })
  }
  const local = messages.value.find((row) => row.id === optimistic.id)
  if (local) {
    local.state = state
    local.reason = reason
  }
}

/** Whether the bubble `id` is still on screen, waiting for its archive row. */
function isUnconfirmed(id: number): boolean {
  const local = messages.value.find((row) => row.id === id)
  return local !== undefined && local.state === 'unconfirmed'
}

/**
 * End an unconfirmed send's wait once the grace has passed: read the tail, and
 * if the archive still holds nothing for the send, show it as an ordinary
 * failure (the text stays on the bubble to copy). The settled entry stays
 * behind on purpose — should the row land even later, it still replaces the
 * bubble instead of joining it.
 */
function armUnconfirmedExpiry(key: string, seq: number, id: number, attempt = 0): void {
  const previous = unconfirmedTimers.get(id)
  if (previous !== undefined) clearTimeout(previous)
  const timer = setTimeout(() => {
    unconfirmedTimers.delete(id)
    void expireUnconfirmed(key, seq, id, attempt)
  }, UNCONFIRMED_GRACE_MS)
  unconfirmedTimers.set(id, timer)
}

async function expireUnconfirmed(
  key: string,
  seq: number,
  id: number,
  attempt: number,
): Promise<void> {
  // Gone already: its row arrived, or the session was reopened without it.
  if (!isCurrent(seq, key) || !isUnconfirmed(id)) return
  let checked = true
  try {
    await syncTail(key, seq)
  } catch {
    checked = false
  }
  if (!isCurrent(seq, key) || !isUnconfirmed(id)) return
  if (!checked && attempt < UNCONFIRMED_RECHECKS) {
    // The archive could not be read: wait another grace before settling for
    // "failed" without the check.
    armUnconfirmedExpiry(key, seq, id, attempt + 1)
    return
  }
  const local = messages.value.find((row) => row.id === id)
  if (!local) return
  local.state = 'send_failed'
  local.reason = 'unconfirmed'
}

/**
 * Grace timers do not survive a KeepAlive pause (the view clears them on the
 * way out), so a send still unconfirmed when the user returns gets a fresh one.
 */
function armUnconfirmedExpiries(): void {
  const key = activeKey.value
  if (!key) return
  for (const entry of settledTalk) {
    if (entry.confirmed || unconfirmedTimers.has(entry.id)) continue
    if (isUnconfirmed(entry.id)) armUnconfirmedExpiry(key, viewSeq, entry.id)
  }
}

/**
 * A talk send failed after the user left its session: its bubble went with that
 * view, so the text now survives only in the session's draft. The outcome may
 * still be unknown — a dropped answer can hide an archived send — so the tail is
 * read first: with the row already in the archive, a draft would only invite a
 * second copy. A definite refusal needs no read: nothing was archived.
 */
async function keepUndeliveredTalk(
  key: string,
  readBefore: number,
  clientId: string,
  text: string,
  definite: boolean,
): Promise<void> {
  // Captured before the wait: a sign-out during the tail read clears every draft and
  // bumps this epoch. Writing the text afterwards would undo that clear and leave
  // plaintext for the next user of the browser profile.
  const epoch = draftsEpochNow()
  if (!definite) {
    try {
      const tail = await chatApi.messages(key, { afterId: readBefore, limit: 100 })
      const archived = tail.messages.some(
        (row) => row.id > 0 && row.role === 'user' && row.client_id === clientId,
      )
      if (archived) return
    } catch {
      // degraded: the archive cannot be checked; keeping the text beats losing it.
    }
  }
  if (unmounted || draftsEpochNow() !== epoch) return
  // Wherever the user is by now, the text goes to the session's draft — appended when
  // that slot is taken, never silently dropped.
  parkDraftText(key, text)
}

async function sendTalk(text: string): Promise<void> {
  const key = talkKey.value
  if (!key) return
  const seq = viewSeq
  const readBefore = cursor.value
  const clientId = newClientId()
  // Captured before the request: a sign-out during the in-flight POST clears every
  // draft and bumps the epoch. A late 401 must not write the plaintext back afterwards.
  const draftEpoch = draftsEpochNow()
  saving.value = true
  savingKey.value = key
  noteError.value = ''
  const optimistic: ChatMessage = {
    id: pendingId--,
    session_key: key,
    role: 'user',
    content: text,
    adapter: 'web',
    user_name: me.value?.username ?? '',
    created_at: Date.now() / 1000,
    state: 'ok',
    client_id: clientId,
  }
  messages.value.push(optimistic)
  await scrollToBottom(true)
  try {
    let result: { reply: string; message?: ChatMessage | null }
    let refusal = ''
    try {
      result = await chatApi.talk(text, clientId)
    } catch (err) {
      if (!(err instanceof ApiError) || err.status !== 429) throw err
      refusal = err.message || t('chat.talk.refused')
      result = { reply: '' }
    }
    if (!isCurrent(seq, key)) return
    // The POST answered, so the archive holds a row for this bubble. The receipt
    // names it; failing that, it may already have arrived on the stream. Either
    // way the bubble gives way to that row now. The row does not move the cursor —
    // rows the read has not delivered yet may sit before it.
    const receipt = result.message
    const archived =
      receipt && receipt.id > 0 ? receipt : archiveCopy(optimistic.content, readBefore, clientId)
    if (archived) {
      messages.value = messages.value.filter((row) => row.id !== optimistic.id)
      insertArchived(archived)
    } else {
      // Nothing names the row yet: keep the bubble showing the outcome until the
      // read delivers it. A failed read is retried by reading again — resending
      // would archive the text twice.
      settleTalk(optimistic, refusal ? 'rejected' : 'ok', refusal || undefined)
    }
    if (refusal || !result.reply) noteError.value = refusal || t('chat.talk.refused')
    // The server took the turn (refused or answered, it archived a row): a stored
    // draft for this session is spent. Only when the composer is empty — text typed
    // while the request ran is not this send's to clear.
    if (draft.value === '') saveDraft(key, '')
    try {
      await syncTail(key, seq)
    } catch {
      // degraded: the stream replays from the same cursor.
    }
    void scrollToBottom(true)
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) {
      messages.value = messages.value.filter((row) => row.id !== optimistic.id)
      // Expired session: the typed text goes back to this session's draft so signing
      // back in to the same account does not lose it — unless a sign-out cleared every
      // draft while the request was in flight (same guard as keepUndeliveredTalk).
      if (!unmounted && draftsEpochNow() === draftEpoch) parkDraftText(key, text)
      if (!streamHeld) await router.replace({ path: '/chat/login', query: { next: '/chat' } })
      return
    }
    // 4xx (validation, talk disabled) is a definite refusal before the pipeline ran;
    // a timeout, dropped connection or 5xx may have happened after the server
    // archived the row. Those two cases must not be shown the same way. 408 is a
    // timeout reported by an intermediary: it belongs with the second.
    const definite =
      err instanceof ApiError && err.status >= 400 && err.status < 500 && err.status !== 408
    if (!isCurrent(seq, key)) {
      // The user left this session while the request was in flight: its outcome
      // belongs to that session's view, never to the one open now. The text goes
      // back into that session's draft rather than being dropped — unless the
      // archive already took it.
      if (!unmounted) await keepUndeliveredTalk(key, readBefore, clientId, text, definite)
      return
    }
    const alreadyArchived = messages.value.find(
      (row) => row.id > 0 && row.role === 'user' && row.client_id === clientId,
    )
    if (alreadyArchived) {
      // The stream or an earlier read delivered the archive row: this bubble is its
      // placeholder, so it goes instead of sitting beside it as a second copy.
      messages.value = messages.value.filter((row) => row.id !== optimistic.id)
    } else if (definite) {
      // Mutate the row *through the reactive list* — the raw `optimistic` object is
      // no longer the reference Vue tracks once it was pushed.
      const local = messages.value.find((row) => row.id === optimistic.id)
      if (local) {
        local.state = 'send_failed'
        local.reason = 'network'
      }
      noteError.value = err instanceof Error ? err.message : t('chat.talk.refused')
    } else {
      // Outcome unknown: the server may already have archived the row before the
      // answer was lost. Keep the bubble as "unconfirmed" and let the archive row
      // (matched by client_id) clear it — marking it failed invited a resend that
      // archived the text twice. Check the tail now; the stream/poll retries later,
      // and the grace timer ends the wait if no row ever comes.
      settleTalk(optimistic, 'unconfirmed', undefined, false)
      armUnconfirmedExpiry(key, seq, optimistic.id)
      try {
        await syncTail(key, seq)
      } catch {
        // degraded: the stream replays from the same cursor.
      }
    }
  } finally {
    // Only the operation that is still the newest one may clear the busy state: a
    // second session's submit can have started while this one ran.
    if (savingKey.value === key) {
      saving.value = false
      savingKey.value = ''
    }
  }
}

/** Invalidates an in-flight session-list response when the view stops polling. */
let sessionsRequest = 0

async function refreshSessions(): Promise<void> {
  if (loadingSessions.value) return
  const request = ++sessionsRequest
  try {
    const result = await chatApi.sessions()
    // A response from an earlier activation — or an older tick of this one — belongs
    // to a view that is no longer current; a newer refresh has already won.
    if (request !== sessionsRequest) return
    sessions.value = result.sessions
    scope.value = result.scope
  } catch {
    // degraded: a missed poll leaves the previous list in place; the next one retries.
  }
}

async function bootstrap(): Promise<void> {
  loadingSessions.value = true
  error.value = ''
  bootstrapError.value = ''
  try {
    me.value = await chatApi.me()
    try {
      surfaces.value = await chatApi.surfaces()
    } catch {
      // fallback: an old backend without /surfaces still serves the archive; only talk hides.
    }
    const result = await chatApi.sessions()
    sessions.value = result.sessions
    scope.value = result.scope
    const first = sessions.value[0]
    if (first) await openSession(first.session_key)
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) {
      if (!streamHeld) await router.replace({ path: '/chat/login', query: { next: '/chat' } })
      return
    }
    bootstrapError.value = err instanceof Error ? err.message : t('chat.messages.error')
  } finally {
    loadingSessions.value = false
  }
}

async function saveNote(text: string, key = activeKey.value): Promise<void> {
  if (!key) return
  const seq = viewSeq
  const readBefore = cursor.value
  saving.value = true
  savingKey.value = key
  noteError.value = ''
  // A retry of an unsaved note takes its entry back; a second failure re-adds it.
  unsavedNotes.value = unsavedNotes.value.filter(
    (entry) => entry.key !== key || entry.text !== text,
  )
  const optimistic: ChatMessage = {
    id: pendingId--,
    session_key: key,
    role: 'note',
    content: text,
    adapter: 'web',
    user_name: me.value?.username ?? '',
    created_at: Date.now() / 1000,
  }
  messages.value.push(optimistic)
  await scrollToBottom(true)
  try {
    const result = await chatApi.note(key, text)
    if (!isCurrent(seq, key)) return
    // The receipt is the archived row. It resolves the bubble, but says nothing
    // about what the read has delivered, so it must not move the cursor.
    messages.value = messages.value.filter((row) => row.id !== optimistic.id)
    insertArchived(result.note)
    // The stored draft belonged to the text just archived; a reload must not bring
    // it back as unsent input. Text typed while saving is not cleared.
    if (draft.value === '') saveDraft(key, '')
  } catch (err) {
    if (isCurrent(seq, key)) {
      messages.value = messages.value.filter((row) => row.id !== optimistic.id)
      noteError.value = err instanceof Error ? err.message : t('chat.messages.error')
    }
    // Wherever the user is by now, the text belongs to the session it was written in.
    await restoreNote(key, seq, text, readBefore)
  } finally {
    if (savingKey.value === key) {
      saving.value = false
      savingKey.value = ''
    }
  }
}

/**
 * The composer cleared its input when the note was submitted, so a failed save
 * has to put the text back — otherwise the note is simply gone.
 *
 * The outcome may be unknown (a request can fail after the server archived it),
 * so the tail is read first: when a copy of the note is already in the archive,
 * resubmitting would double it, and nothing is restored. Otherwise the text goes
 * back to the draft of the session it was written for — into the input while the
 * user is still there and has typed nothing else, into the stored draft when they
 * have already switched away, and into a retry entry when that slot is taken.
 */
async function restoreNote(
  key: string,
  seq: number,
  text: string,
  readBefore: number,
): Promise<void> {
  const epoch = draftsEpochNow()
  const mine = `web:${me.value?.id ?? ''}`
  const isCopy = (row: ChatMessage): boolean =>
    row.id > readBefore &&
    row.role === 'note' &&
    row.content.trim() === text &&
    (row.user_id === undefined || row.user_id === mine)
  let read: ChatMessage[] | null = null
  try {
    const page = await chatApi.messages(key, { afterId: readBefore, limit: 100 })
    read = page.messages
    applyRead(key, seq, page.messages)
  } catch {
    // degraded: the archive cannot be checked; the note is offered again, not dropped.
  }
  // A sign-out while the archive was being read cleared every draft: putting the
  // failed note back now would revive plaintext for the next user of the profile.
  if (unmounted || draftsEpochNow() !== epoch) return
  const archived =
    read?.some(isCopy) === true ||
    (isCurrent(seq, key) && messages.value.some(isCopy))
  if (archived) {
    // The note is on screen (or about to be, on the stream): the failure line is moot.
    if (isCurrent(seq, key)) noteError.value = ''
    return
  }
  offerNote(key, text)
}

function offerNote(key: string, text: string): void {
  if (key === activeKey.value) {
    if (draft.value === '') {
      draft.value = text
      return
    }
  } else if (loadDraft(key) === '') {
    saveDraft(key, text)
    return
  }
  if (!unsavedNotes.value.some((entry) => entry.key === key && entry.text === text)) {
    unsavedNotes.value = [...unsavedNotes.value, { key, text }]
  }
}

async function logout(): Promise<void> {
  closeStream()
  // S-FE-01: this used to be a bare fetch without X-CSRF-Token — the server 403'd
  // it, the cookie survived, and the session stayed live while the UI showed the
  // login page. Route through the API client (CSRF header included) and check the
  // result before navigating away.
  try {
    await api.logout()
  } catch {
    // fallback: local sign-out is best effort; the cookie may already be gone.
  }
  // Clear per-session drafts: they are plaintext and were keyed by session, not
  // account, so the next user of this browser profile would see them pre-filled.
  clearAllDrafts()
  await router.replace('/chat/login')
}

function startPolling(): void {
  // Idempotent. Under KeepAlive `onActivated` also runs right after `onMounted`
  // for the first mount: two intervals here used to orphan the first — its handle
  // overwritten, it kept firing after the view was deactivated or unmounted.
  if (sessionsTimer !== null) return
  sessionsTimer = setInterval(() => {
    void refreshSessions()
  }, 30_000)
}

function stopPolling(): void {
  if (sessionsTimer !== null) clearInterval(sessionsTimer)
  sessionsTimer = null
  // A list request still in flight belongs to the activation that is ending.
  sessionsRequest += 1
  // Grace timers too: a deactivated view has no stream to check the tail against.
  clearUnconfirmedTimers()
}

onMounted(() => {
  void bootstrap()
  // The list is derived from the archive, so a new session appears only when it has
  // messages — poll at the same pace the SSE poll implies, keeping the selection.
  startPolling()
})

onBeforeUnmount(() => {
  streamHeld = true
  unmounted = true
  stopPolling()
  closeStream()
})

// KeepAlive 下导航离开只触发 deactivated：SSE 与轮询必须同步暂停，
// 回来时重建——否则连接在后台常驻，一组标签页就是 N 条死流。
onDeactivated(() => {
  streamHeld = true
  stopPolling()
  closeStream()
})

onActivated(() => {
  streamHeld = false
  startPolling()
  if (activeKey.value) {
    void refreshSessions()
    openStream()
    armUnconfirmedExpiries()
  }
})
</script>

<template>
  <div class="chat" :class="{ 'chat--detail': detailOpen }">
    <aside class="chat__list" :aria-label="t('chat.sessions')">
      <header class="chat__listhead">
        <div>
          <p class="chat__mark">ARCHIVE</p>
          <h1>{{ t('chat.title') }}</h1>
        </div>
        <button type="button" class="chat__logout" @click="logout">{{ t('chat.logout') }}</button>
      </header>
      <p class="chat__lede">{{ t('chat.subtitle') }}</p>

      <div class="chat__filters">
        <label class="chat__search">
          <span class="chat__sronly">{{ t('chat.search') }}</span>
          <input v-model="query" type="search" :placeholder="t('chat.search')" />
        </label>
        <label class="chat__check">
          <input v-model="onlyMine" type="checkbox" />
          <span>{{ t('chat.onlyMine') }}</span>
        </label>
      </div>

      <p v-if="loadingSessions" class="chat__muted">{{ t('chat.messages.loading') }}</p>

      <div v-else-if="bootstrapError" class="chat__empty">
        <p>{{ t('chat.messages.error') }}</p>
        <p class="chat__muted">{{ bootstrapError }}</p>
        <button type="button" class="chat__retry" @click="bootstrap">{{ t('chat.retry') }}</button>
      </div>

      <div v-else-if="visibleSessions.length === 0" class="chat__empty">
        <p>{{ t('chat.sessions.empty') }}</p>
        <p class="chat__muted">{{ t('chat.sessions.emptyHint') }}</p>
      </div>

      <ul v-else class="sessions">
        <li v-for="row in visibleSessions" :key="row.session_key">
          <button
            type="button"
            class="sessions__row"
            :class="{ 'is-active': row.session_key === activeKey }"
            :aria-current="row.session_key === activeKey ? 'true' : undefined"
            @click="openSession(row.session_key)"
          >
            <span class="sessions__name">{{ sessionLabel(row.session_key) }}</span>
            <span class="sessions__meta">
              <span>{{ row.message_count }}</span>
              <time>{{ sessionTime(row.last_at) }}</time>
            </span>
            <span class="sessions__key">{{ row.session_key }}</span>
          </button>
        </li>
      </ul>
    </aside>

    <section class="chat__main">
      <header class="chat__mainhead">
        <button
          v-if="activeKey"
          type="button"
          class="chat__back"
          @click="detailOpen = false"
        >
          ← {{ t('chat.back') }}
        </button>
        <div class="chat__who">
          <h2>{{ activeKey ? sessionLabel(activeKey) : t('chat.sessions') }}</h2>
          <p v-if="activeKey" class="chat__keyline">{{ activeKey }}</p>
        </div>
        <span
          v-if="streamState !== 'live'"
          class="chat__stream"
          :class="{ 'chat__stream--down': streamState === 'reconnecting' }"
          role="status"
        >
          {{ streamState === 'reconnecting' ? t('chat.stream.reconnecting') : '' }}
        </span>
        <span class="chat__scope">
          {{ scope === 'all' ? t('chat.info.scopeAll') : t('chat.info.scopeMember') }}
        </span>
      </header>

      <div ref="scroller" class="chat__log" role="log" aria-live="polite">
        <p v-if="loadingMessages" class="chat__placeholder">{{ t('chat.messages.loading') }}</p>

        <div v-else-if="bootstrapError && !activeKey" class="chat__placeholder">
          <p>{{ t('chat.messages.error') }}</p>
          <p class="chat__muted">{{ bootstrapError }}</p>
          <button type="button" class="chat__retry" @click="bootstrap">{{ t('chat.retry') }}</button>
        </div>

        <div v-else-if="error" class="chat__placeholder">
          <p>{{ t('chat.messages.error') }}</p>
          <p class="chat__muted">{{ error }}</p>
          <button type="button" class="chat__retry" @click="activeKey && openSession(activeKey)">
            {{ t('chat.retry') }}
          </button>
        </div>

        <div v-else-if="!activeKey || messages.length === 0" class="chat__placeholder">
          <p>{{ t('chat.messages.empty') }}</p>
          <p class="chat__muted">{{ t('chat.subtitle') }}</p>
        </div>

        <template v-else>
          <button
            v-if="hasOlder"
            type="button"
            class="chat__earlier"
            :disabled="loadingEarlier"
            @click="loadEarlier"
          >
            {{ loadingEarlier ? t('chat.loadEarlier.loading') : t('chat.loadEarlier') }}
          </button>
          <MessageBubble
            v-for="row in messages"
            :key="row.id"
            :message="row"
            :pending="row.id < 0 && row.state !== 'unconfirmed'"
          />
          <p v-if="unread > 0" class="chat__unread" aria-live="polite">
            {{ t('chat.newMessages') }} · {{ unread }}
          </p>
        </template>
      </div>

      <p v-if="noteError" class="chat__noteerror" role="alert">{{ noteError }}</p>

      <div
        v-for="entry in visibleUnsavedNotes"
        :key="`${entry.key}:${entry.text}`"
        class="chat__unsaved"
        role="alert"
      >
        <span class="chat__unsaved-text">{{ t('chat.note.unsaved', { text: entry.text }) }}</span>
        <button type="button" class="chat__retry" @click="saveNote(entry.text, entry.key)">
          {{ t('chat.retry') }}
        </button>
      </div>

      <NoteComposer
        v-model="draft"
        :disabled="!activeKey || loadingMessages"
        :saving="saving && savingKey === activeKey"
        :mode="isTalkSession ? 'talk' : 'note'"
        @submit="isTalkSession ? sendTalk($event) : saveNote($event)"
      />
    </section>

    <aside v-if="activeKey" class="chat__info">
      <h2>{{ t('chat.info.title') }}</h2>
      <dl>
        <dt>{{ t('chat.info.key') }}</dt>
        <dd class="chat__mono">{{ activeKey }}</dd>
        <dt>{{ t('chat.info.count') }}</dt>
        <dd>{{ activeSession?.message_count ?? messages.length }}</dd>
        <dt>{{ t('chat.info.scope') }}</dt>
        <dd>{{ scope === 'all' ? t('chat.info.scopeAll') : t('chat.info.scopeMember') }}</dd>
        <dt>{{ t('chat.role.note') }}</dt>
        <dd>{{ messages.filter((row) => row.role === 'note').length }}</dd>
      </dl>
      <p class="chat__muted chat__infonote">{{ t('chat.composer.notice') }}</p>
    </aside>
  </div>
</template>

<style scoped>
.chat {
  display: grid;
  grid-template-columns: 1fr;
  min-height: 100vh;
  min-height: 100dvh;
  background: var(--bg);
  color: var(--ink);
}

.chat__list {
  display: flex;
  flex-direction: column;
  min-height: 100vh;
  min-height: 100dvh;
  padding: 16px 14px;
  border-right: 1px solid var(--border);
  background: var(--surface);
}

.chat__listhead {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
}

.chat__mark {
  margin: 0 0 4px;
  font-family: var(--mono);
  font-size: 10px;
  letter-spacing: 0.14em;
  color: var(--brand);
}

.chat__listhead h1 {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  letter-spacing: -0.01em;
}

.chat__logout {
  border: 1px solid var(--border);
  border-radius: 7px;
  background: var(--surface-2);
  color: var(--ink-3);
  font: inherit;
  font-size: 11px;
  padding: 5px 8px;
  cursor: pointer;
}

.chat__logout:hover {
  border-color: var(--border-strong);
  color: var(--ink);
}

.chat__lede {
  margin: 8px 0 12px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--ink-3);
}

.chat__filters {
  display: grid;
  gap: 7px;
  margin-bottom: 10px;
}

.chat__search input {
  width: 100%;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface-2);
  color: var(--ink);
  font: inherit;
  font-size: 12px;
}

.chat__search input:focus-visible {
  border-color: var(--brand);
  outline: none;
  box-shadow: 0 0 0 3px var(--brand-soft);
}

.chat__check {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--ink-3);
}

.chat__sronly {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}

.sessions {
  display: grid;
  gap: 4px;
  margin: 0;
  padding: 0;
  list-style: none;
  overflow-y: auto;
}

.sessions__row {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 2px 8px;
  width: 100%;
  padding: 9px 10px;
  border: 1px solid transparent;
  border-radius: 9px;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: background 120ms ease, border-color 120ms ease;
}

.sessions__row:hover {
  background: var(--surface-3);
}

.sessions__row.is-active {
  border-color: var(--brand-line);
  background: var(--brand-soft);
}

.sessions__row:focus-visible {
  outline: 2px solid var(--brand);
  outline-offset: 1px;
}

.sessions__name {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink);
}

.sessions__meta {
  display: flex;
  gap: 8px;
  font-size: 10px;
  color: var(--ink-3);
  font-variant-numeric: tabular-nums;
}

.sessions__key {
  grid-column: 1 / -1;
  font-family: var(--mono);
  font-size: 10px;
  color: var(--ink-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat__main {
  display: flex;
  flex-direction: column;
  min-height: 100vh;
  min-height: 100dvh;
  min-width: 0;
  background: var(--bg);
}

.chat__mainhead {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border);
  background: color-mix(in srgb, var(--surface) 86%, transparent);
  backdrop-filter: blur(8px);
}

.chat__back {
  border: 1px solid var(--border);
  border-radius: 7px;
  background: var(--surface);
  color: var(--ink-2);
  font: inherit;
  font-size: 11px;
  padding: 5px 8px;
  cursor: pointer;
}

.chat__who {
  min-width: 0;
}

.chat__who h2 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat__keyline {
  margin: 1px 0 0;
  font-family: var(--mono);
  font-size: 10px;
  color: var(--ink-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat__stream {
  padding: 3px 8px;
  border-radius: 999px;
  font-size: 10px;
  color: var(--ink-3);
}

.chat__stream--down {
  border: 1px solid var(--border-strong);
  background: var(--surface-2);
  color: var(--warn);
}

.chat__scope {
  margin-left: auto;
  padding: 3px 8px;
  border: 1px solid var(--idle-line);
  border-radius: 999px;
  background: var(--surface);
  font-size: 10px;
  color: var(--ink-3);
  white-space: nowrap;
}

.chat__log {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px;
  overflow-y: auto;
  scrollbar-gutter: stable;
}

.chat__placeholder {
  margin: auto;
  max-width: 34ch;
  text-align: center;
  color: var(--ink-2);
  font-size: 13px;
}

.chat__placeholder .chat__muted {
  margin-top: 4px;
}

.chat__muted {
  color: var(--ink-3);
  font-size: 11px;
  line-height: 1.5;
}

.chat__retry {
  margin-top: 8px;
  border: 1px solid var(--border-strong);
  border-radius: 7px;
  background: var(--surface);
  color: var(--ink);
  font: inherit;
  font-size: 12px;
  padding: 5px 12px;
  cursor: pointer;
}

.chat__earlier {
  align-self: center;
  border: 1px solid var(--border-strong);
  border-radius: 999px;
  background: var(--surface);
  color: var(--ink-2);
  font: inherit;
  font-size: 11px;
  padding: 4px 12px;
  cursor: pointer;
}

.chat__earlier:hover:not(:disabled) {
  border-color: var(--brand);
  color: var(--ink);
}

.chat__earlier:disabled {
  color: var(--ink-3);
  cursor: default;
}

.chat__empty {
  padding: 14px 10px;
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius);
  text-align: center;
  font-size: 12px;
}

.chat__empty p {
  margin: 0;
}

.chat__unread {
  align-self: center;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--brand);
  color: var(--on-brand);
  font-size: 10px;
}

.chat__noteerror {
  margin: 0;
  padding: 6px 14px;
  background: var(--danger-soft);
  color: var(--danger);
  font-size: 11px;
}

.chat__unsaved {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 14px;
  background: var(--danger-soft);
  color: var(--danger);
  font-size: 11px;
}

.chat__unsaved-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat__info {
  display: none;
  padding: 16px 14px;
  border-left: 1px solid var(--border);
  background: var(--surface);
  font-size: 12px;
}

.chat__info h2 {
  margin: 0 0 10px;
  font-size: 12px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: var(--ink-3);
}

.chat__info dl {
  display: grid;
  gap: 2px;
  margin: 0;
}

.chat__info dt {
  margin-top: 8px;
  font-size: 10px;
  color: var(--ink-3);
}

.chat__info dd {
  margin: 0;
  font-size: 12px;
  color: var(--ink);
}

.chat__mono {
  font-family: var(--mono);
  font-size: 10px;
  overflow-wrap: anywhere;
}

.chat__infonote {
  margin-top: 14px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
}

@media (min-width: 960px) {
  .chat {
    grid-template-columns: 300px minmax(0, 1fr);
    height: 100vh;
  }

  .chat__list,
  .chat__main {
    min-height: 0;
    height: 100vh;
  }

  .chat__back {
    display: none;
  }
}

@media (min-width: 1280px) {
  .chat {
    grid-template-columns: 300px minmax(0, 1fr) 260px;
  }

  .chat__info {
    display: block;
    height: 100vh;
    overflow-y: auto;
  }
}

/* Mobile: one pane at a time. The list is the home; opening a session swaps panes.
   安全区：刘海/底部指示条（viewport-fit=cover 后 env() 才非零）；触控目标 ≥44px；
   输入 16px 防 iOS 聚焦自动放大。 */
@media (max-width: 959px) {
  .chat__main {
    display: none;
  }

  .chat__list,
  .chat__main {
    padding-bottom: env(safe-area-inset-bottom, 0px);
  }

  .chat__logout,
  .chat__back,
  .chat__retry {
    min-height: 44px;
  }

  .chat--detail .chat__list {
    display: none;
  }

  .chat--detail .chat__main {
    display: flex;
  }
}

@media (prefers-reduced-motion: reduce) {
  .sessions__row {
    transition: none;
  }
}
</style>
