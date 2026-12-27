/**
 * ChatView under out-of-order async work (audit round 6, W01–W05 and the talk path).
 *
 * Every case here is one request answering *after* the user moved on, or two
 * sources — a single receipt and the in-order read — bringing the same or
 * overlapping rows. The component is mounted against a mocked `chatApi` and a
 * scripted EventSource; responses are held back with deferred promises, so the
 * order they land in is the test's to choose, not the network's.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, KeepAlive, ref } from 'vue'

import type { ChatMessage, ChatMessagePage } from '@/api/client'
import { mountKept } from '@/test/keepAliveShell'

const replace = vi.fn()

/** The account's talk session; it is first in the list, so bootstrap opens it. */
const A = 'web:private:account-3'
/** An ordinary archive session: the note composer. */
const B = 'qq:group:1'

const chatApi = vi.hoisted(() => ({
  surfaces: vi.fn(async () => ({ web: true, app: false, desktop: false, talk: true })),
  me: vi.fn(async () => ({ id: 3, username: 'bob', role: 'member', sessions: [] })),
  sessions: vi.fn(async () => ({
    sessions: [
      { session_key: 'web:private:account-3', message_count: 1, last_at: 0 },
      { session_key: 'qq:group:1', message_count: 1, last_at: 0 },
    ],
    scope: 'member',
  })),
  messages: vi.fn(),
  talk: vi.fn(),
  note: vi.fn(),
  streamUrl: vi.fn(() => '/api/chat/stream'),
}))

vi.mock('vue-router', () => ({
  useRouter: () => ({ replace, push: vi.fn() }),
}))

vi.mock('@/api/client', () => ({
  ApiError: class ApiError extends Error {
    constructor(
      public status: number,
      message = 'api',
    ) {
      super(message)
    }
  },
  chatApi,
}))

import ChatView from './ChatView.vue'

/** The server stream, as a script: tests push archived rows in the order they choose. */
class FakeEventSource {
  static all: FakeEventSource[] = []
  onmessage: ((event: { data: string }) => void) | null = null
  onerror: (() => void) | null = null
  onopen: (() => void) | null = null
  closed = false
  /** EventSource.readyState: 0 connecting, 1 open, 2 closed. */
  readyState = 0

  constructor() {
    FakeEventSource.all.push(this)
  }

  close(): void {
    this.closed = true
  }

  push(row: ChatMessage): void {
    this.onmessage?.({ data: JSON.stringify(row) })
  }

  static live(): FakeEventSource[] {
    return FakeEventSource.all.filter((stream) => !stream.closed)
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const row = (
  id: number,
  key: string,
  content: string,
  role = 'user',
  extra: Partial<ChatMessage> = {},
): ChatMessage => ({ id, session_key: key, role, content, created_at: 0, ...extra })

const page = (key: string, messages: ChatMessage[], hasOlder = false): ChatMessagePage => ({
  session_key: key,
  messages,
  has_older: hasOlder,
})

async function mountView() {
  const wrapper = mount(ChatView, { attachTo: document.body })
  await flushPromises()
  return wrapper
}

type View = Awaited<ReturnType<typeof mountView>>

const bodies = (wrapper: View) => wrapper.findAll('.bubble__body').map((node) => node.text())
const sessionRows = (wrapper: View) => wrapper.findAll('.sessions__row')
const textarea = (wrapper: View) => wrapper.find('textarea')
const mutedTags = (wrapper: View) =>
  wrapper.findAll('.bubble__tag--muted').map((node) => node.text())
const rejectedTags = (wrapper: View) =>
  wrapper.findAll('.bubble__tag--rejected').map((node) => node.text())

async function submit(wrapper: View, text: string): Promise<void> {
  await textarea(wrapper).setValue(text)
  await wrapper.find('form').trigger('submit')
  await flushPromises()
}

/** The list as bootstrap and the 30 s refresh read it; a describe that scripts it restores this. */
function restoreSessions(): void {
  chatApi.sessions.mockReset()
  chatApi.sessions.mockImplementation(async () => ({
    sessions: [
      { session_key: A, message_count: 1, last_at: 0 },
      { session_key: B, message_count: 1, last_at: 0 },
    ],
    scope: 'member',
  }))
}

/** The one stream still serving the open session. */
function liveStream(): FakeEventSource {
  const live = FakeEventSource.live()
  expect(live).toHaveLength(1)
  return live[0]!
}

describe('ChatView session switching (W01)', () => {
  beforeEach(() => {
    vi.stubGlobal('EventSource', FakeEventSource)
    FakeEventSource.all.length = 0
    localStorage.clear()
    window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList)
    Element.prototype.scrollTo = Element.prototype.scrollTo || (() => {})
    chatApi.messages.mockReset()
    // A opens on its own row; "load earlier" answers with one older row; the forward
    // read is empty until a test scripts it.
    chatApi.messages.mockImplementation(
      async (key: string, opts: { latest?: boolean; beforeId?: number; afterId?: number } = {}) => {
        if (opts.latest) return page(key, [row(key === A ? 10 : 20, key, `${key} base`)])
        if (opts.beforeId !== undefined) {
          return page(key, [row(opts.beforeId - 1, key, `${key} history`)], true)
        }
        return { session_key: key, messages: [], next_after_id: opts.afterId ?? 0 }
      },
    )
    chatApi.talk.mockReset()
    chatApi.note.mockReset()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it('W01: a page that lands after the user left its session does not overwrite the open one', async () => {
    const wrapper = await mountView()
    const lateB = deferred<ChatMessagePage>()
    chatApi.messages.mockImplementationOnce(() => lateB.promise)
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()

    chatApi.messages.mockResolvedValueOnce(page(A, [row(11, A, 'A new')]))
    await sessionRows(wrapper)[0]!.trigger('click')
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['A new'])

    lateB.resolve(page(B, [row(101, B, 'B late')]))
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['A new'])
    expect(wrapper.find('.chat__who h2').text()).toBe('Conversation with the bot')
    wrapper.unmount()
  })

  it('W01: an earlier page for a session just left is not prepended to the open one', async () => {
    chatApi.messages.mockResolvedValueOnce(page(A, [row(10, A, 'A base')], true))
    const wrapper = await mountView()
    const earlier = deferred<ChatMessagePage>()
    chatApi.messages.mockImplementationOnce(() => earlier.promise)
    await wrapper.find('.chat__earlier').trigger('click')
    await flushPromises()

    chatApi.messages.mockResolvedValueOnce(page(B, [row(100, B, 'B new')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()
    earlier.resolve(page(A, [row(9, A, 'A history')]))
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['B new'])
    wrapper.unmount()
  })

  it('W01: reopening a session wins over its own first open, even when that lands last', async () => {
    // A → B → A. The first screen of A fails, the user hits retry, and that retry
    // turns out to be the slowest request of all: it lands after B and after the
    // second open of A. A stale page must not replace what is open now.
    chatApi.messages.mockRejectedValueOnce(new Error('boom'))
    const wrapper = await mountView()
    expect(wrapper.find('.chat__retry').exists()).toBe(true)

    const firstA = deferred<ChatMessagePage>()
    chatApi.messages.mockImplementationOnce(() => firstA.promise)
    await wrapper.find('.chat__retry').trigger('click')
    await flushPromises()

    chatApi.messages.mockResolvedValueOnce(page(B, [row(100, B, 'B page')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['B page'])

    chatApi.messages.mockResolvedValueOnce(page(A, [row(12, A, 'A second')]))
    await sessionRows(wrapper)[0]!.trigger('click')
    await flushPromises()

    firstA.resolve(page(A, [row(10, A, 'A first')]))
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['A second'])
    expect(wrapper.find('.chat__retry').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('ChatView notes: receipts versus the read (W02–W04)', () => {
  beforeEach(() => {
    vi.stubGlobal('EventSource', FakeEventSource)
    FakeEventSource.all.length = 0
    localStorage.clear()
    window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList)
    Element.prototype.scrollTo = Element.prototype.scrollTo || (() => {})
    chatApi.messages.mockReset()
    chatApi.messages.mockImplementation(
      async (key: string, opts: { latest?: boolean; beforeId?: number; afterId?: number } = {}) => {
        if (opts.latest) return page(key, [row(key === A ? 10 : 20, key, `${key} base`)])
        if (opts.beforeId !== undefined) return page(key, [], true)
        return { session_key: key, messages: [], next_after_id: opts.afterId ?? 0 }
      },
    )
    chatApi.talk.mockReset()
    chatApi.note.mockReset()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  /** Open B, the note session, on its base row. */
  async function openNotes(): Promise<View> {
    const wrapper = await mountView()
    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['B base'])
    return wrapper
  }

  it('W03: a receipt for another session does not hide what the open one delivers next', async () => {
    const wrapper = await openNotes()
    const receipt = deferred<{ note: ChatMessage; delivered: boolean }>()
    chatApi.note.mockReturnValueOnce(receipt.promise)
    await textarea(wrapper).setValue('note in B')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    // Back to A while B's note is still in flight: A is read up to its row 10.
    chatApi.messages.mockResolvedValueOnce(page(A, [row(10, A, 'A base')]))
    await sessionRows(wrapper)[0]!.trigger('click')
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['A base'])

    // B's receipt names row 40 — ids are global, so it is far ahead of A's rows.
    receipt.resolve({ note: row(40, B, 'note in B', 'note'), delivered: false })
    await flushPromises()
    liveStream().push(row(30, A, 'A thirty'))
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['A base', 'A thirty'])
    wrapper.unmount()
  })

  it('W04: a note the stream already delivered is not shown twice by its receipt', async () => {
    const wrapper = await openNotes()
    const receipt = deferred<{ note: ChatMessage; delivered: boolean }>()
    chatApi.note.mockReturnValueOnce(receipt.promise)
    await textarea(wrapper).setValue('memo')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    liveStream().push(row(21, B, 'memo', 'note'))
    await flushPromises()
    receipt.resolve({ note: row(21, B, 'memo', 'note'), delivered: false })
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['B base', 'memo'])
    wrapper.unmount()
  })

  it('W04: a receipt ahead of the read does not hide the rows in between', async () => {
    const wrapper = await openNotes()
    const receipt = deferred<{ note: ChatMessage; delivered: boolean }>()
    chatApi.note.mockReturnValueOnce(receipt.promise)
    await textarea(wrapper).setValue('later')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    receipt.resolve({ note: row(22, B, 'later', 'note'), delivered: false })
    await flushPromises()

    // The stream replays from the read position: 21 first, then 22 again.
    const stream = liveStream()
    stream.push(row(21, B, 'middle'))
    stream.push(row(22, B, 'later', 'note'))
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['B base', 'middle', 'later'])
    wrapper.unmount()
  })

  it('W02: a failed note goes back into the composer that was cleared for it', async () => {
    const wrapper = await openNotes()
    chatApi.note.mockRejectedValueOnce(new TypeError('network down'))

    await submit(wrapper, 'retry-text')

    expect((textarea(wrapper).element as HTMLTextAreaElement).value).toBe('retry-text')
    expect(bodies(wrapper)).toEqual(['B base'])
    expect(wrapper.find('.chat__unsaved').exists()).toBe(false)
    wrapper.unmount()
  })

  it('W02: a note that fails after the user switched sessions is kept as the draft of that session', async () => {
    const wrapper = await openNotes()
    const receipt = deferred<{ note: ChatMessage; delivered: boolean }>()
    chatApi.note.mockReturnValueOnce(receipt.promise)
    await textarea(wrapper).setValue('for b')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    chatApi.messages.mockResolvedValueOnce(page(A, [row(10, A, 'A base')]))
    await sessionRows(wrapper)[0]!.trigger('click')
    await flushPromises()
    receipt.reject(new TypeError('network down'))
    await flushPromises()

    // A's composer is untouched; B's draft holds the note.
    expect((textarea(wrapper).element as HTMLTextAreaElement).value).toBe('')
    expect(localStorage.getItem('soapbot.draft.3.qq:group:1')).toBe('for b')

    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()
    expect((textarea(wrapper).element as HTMLTextAreaElement).value).toBe('for b')
    wrapper.unmount()
  })

  it('W02: a note that reached the archive despite the failed request is not offered again', async () => {
    const wrapper = await openNotes()
    chatApi.note.mockRejectedValueOnce(new TypeError('network down'))
    // The check after the failure finds the note already archived.
    chatApi.messages.mockResolvedValueOnce(page(B, [row(21, B, 'maybe', 'note')]))

    await submit(wrapper, 'maybe')

    expect((textarea(wrapper).element as HTMLTextAreaElement).value).toBe('')
    expect(bodies(wrapper)).toEqual(['B base', 'maybe'])
    wrapper.unmount()
  })

  it('W02: a failed note stays reachable as a retry entry when the composer is taken', async () => {
    const wrapper = await openNotes()
    const receipt = deferred<{ note: ChatMessage; delivered: boolean }>()
    chatApi.note.mockReturnValueOnce(receipt.promise)
    await textarea(wrapper).setValue('first')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    // The user has moved on to the next note while the first one was in flight.
    await textarea(wrapper).setValue('second')
    receipt.reject(new TypeError('network down'))
    await flushPromises()

    expect((textarea(wrapper).element as HTMLTextAreaElement).value).toBe('second')
    expect(wrapper.find('.chat__unsaved').text()).toContain('first')

    chatApi.note.mockResolvedValueOnce({
      note: row(21, B, 'first', 'note'),
      delivered: false,
    })
    await wrapper.find('.chat__unsaved .chat__retry').trigger('click')
    await flushPromises()

    expect(wrapper.find('.chat__unsaved').exists()).toBe(false)
    expect(bodies(wrapper)).toEqual(['B base', 'first'])
    expect((textarea(wrapper).element as HTMLTextAreaElement).value).toBe('second')
    wrapper.unmount()
  })

  it('W02: a note failure whose check lands after a sign-out puts nothing back', async () => {
    const wrapper = await openNotes()
    const receipt = deferred<{ note: ChatMessage; delivered: boolean }>()
    chatApi.note.mockReturnValueOnce(receipt.promise)
    await textarea(wrapper).setValue('for b')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    chatApi.messages.mockResolvedValueOnce(page(A, [row(10, A, 'A base')]))
    await sessionRows(wrapper)[0]!.trigger('click')
    await flushPromises()

    // The archive check for the failed note is held open; the user signs out meanwhile.
    const tail = deferred<ChatMessagePage>()
    chatApi.messages.mockReturnValueOnce(tail.promise)
    receipt.reject(new TypeError('network down'))
    await flushPromises()
    const { clearAllDrafts } = await import('@/lib/drafts')
    clearAllDrafts()
    tail.resolve(page(B, []))
    await flushPromises()

    expect(localStorage.getItem(`soapbot.draft.3.${B}`)).toBeNull()
    expect(wrapper.find('.chat__unsaved').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('ChatView talk: the POST answer is not the sync result (M01/W04)', () => {
  beforeEach(() => {
    vi.stubGlobal('EventSource', FakeEventSource)
    FakeEventSource.all.length = 0
    localStorage.clear()
    window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList)
    Element.prototype.scrollTo = Element.prototype.scrollTo || (() => {})
    // A is open on its base row; forward reads are empty until a test scripts them.
    chatApi.messages.mockReset()
    chatApi.messages.mockImplementation(
      async (key: string, opts: { latest?: boolean; beforeId?: number; afterId?: number } = {}) => {
        if (opts.latest) return page(key, [row(10, key, 'A base')])
        return { session_key: key, messages: [], next_after_id: opts.afterId ?? 0 }
      },
    )
    chatApi.talk.mockReset()
    chatApi.note.mockReset()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  /** The mocked `ApiError`, read through the same module path the component uses. */
  async function apiError(status: number, message: string): Promise<Error & { status: number }> {
    const ctor = (await import('@/api/client')).ApiError as unknown as new (
      status: number,
      detail: string,
    ) => Error & { status: number }
    return new ctor(status, message)
  }

  it('an accepted message is not marked failed when the tail read fails, and shows once after', async () => {
    const wrapper = await mountView()
    chatApi.talk.mockResolvedValueOnce({ session_key: A, reply: 'pong', trace_id: 't' })
    chatApi.messages.mockRejectedValueOnce(new TypeError('network down'))

    await submit(wrapper, 'hello')

    // The POST was accepted: the read failing is not the message failing.
    expect(bodies(wrapper)).toEqual(['A base', 'hello'])
    expect(mutedTags(wrapper)).not.toContain('Send failed')

    const stream = liveStream()
    stream.push(row(11, A, 'hello'))
    stream.push(row(12, A, 'pong', 'assistant'))
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['A base', 'hello', 'pong'])
    expect(mutedTags(wrapper)).not.toContain('Not sent')
    wrapper.unmount()
  })

  it('a refusal keeps its reason on the bubble until the archived rejected row replaces it', async () => {
    const wrapper = await mountView()
    chatApi.talk.mockRejectedValueOnce(await apiError(429, 'abuse_rate_limited'))
    chatApi.messages.mockRejectedValueOnce(new TypeError('network down'))

    await submit(wrapper, 'nope')

    expect(bodies(wrapper)).toEqual(['A base', 'nope'])
    expect(rejectedTags(wrapper)).toEqual(['Rejected (abuse_rate_limited)'])

    liveStream().push(row(11, A, 'nope', 'user', { state: 'rejected', reason: 'abuse_rate_limited' }))
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['A base', 'nope'])
    expect(rejectedTags(wrapper)).toEqual(['Rejected (abuse_rate_limited)'])
    wrapper.unmount()
  })

  it('an accepted message the stream delivered before the response shows once', async () => {
    const wrapper = await mountView()
    const response = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(response.promise)
    await textarea(wrapper).setValue('slow')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    // The pipeline took longer than a stream tick, and this backend sends no
    // receipt: both rows land before the POST answers.
    const stream = liveStream()
    stream.push(row(11, A, 'slow'))
    stream.push(row(12, A, 'late reply', 'assistant'))
    await flushPromises()
    response.resolve({ session_key: A, reply: 'late reply', trace_id: 't' })
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['A base', 'slow', 'late reply'])
    expect(mutedTags(wrapper)).not.toContain('Not sent')
    wrapper.unmount()
  })

  it('a refusal whose rejected row the stream delivered before the 429 shows once', async () => {
    const wrapper = await mountView()
    const response = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(response.promise)
    await textarea(wrapper).setValue('nope')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    // The server archives the rejected row before it raises the 429, so the
    // stream can win the race against the response.
    liveStream().push(
      row(11, A, 'nope', 'user', { state: 'rejected', reason: 'abuse_rate_limited' }),
    )
    await flushPromises()
    response.reject(await apiError(429, 'abuse_rate_limited'))
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['A base', 'nope'])
    expect(rejectedTags(wrapper)).toEqual(['Rejected (abuse_rate_limited)'])
    wrapper.unmount()
  })

  it('two sends of the same text each give way to their own archived row', async () => {
    const wrapper = await mountView()
    chatApi.talk.mockResolvedValue({ session_key: A, reply: 'ok', trace_id: 't' })
    await submit(wrapper, 'same')
    await submit(wrapper, 'same')
    expect(bodies(wrapper)).toEqual(['A base', 'same', 'same'])

    const stream = liveStream()
    stream.push(row(11, A, 'same'))
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['A base', 'same', 'same'])
    stream.push(row(12, A, 'same'))
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['A base', 'same', 'same'])
    expect(mutedTags(wrapper)).not.toContain('Not sent')
    wrapper.unmount()
  })

  it('the receipt swaps the bubble for its archived row without moving the read position', async () => {
    const wrapper = await mountView()
    chatApi.talk.mockResolvedValueOnce({
      session_key: A,
      reply: 'ok',
      trace_id: 't',
      message: row(12, A, 'hi'),
    })

    await submit(wrapper, 'hi')

    // The receipt is server row 12; the read is still at 10, so row 11 is still owed.
    expect(bodies(wrapper)).toEqual(['A base', 'hi'])
    expect(mutedTags(wrapper)).not.toContain('Not sent')

    const stream = liveStream()
    stream.push(row(11, A, 'other'))
    stream.push(row(12, A, 'hi'))
    await flushPromises()
    expect(bodies(wrapper)).toEqual(['A base', 'other', 'hi'])
    wrapper.unmount()
  })
})

describe('ChatView lifecycle under KeepAlive (W05)', () => {
  beforeEach(() => {
    vi.stubGlobal('EventSource', FakeEventSource)
    FakeEventSource.all.length = 0
    localStorage.clear()
    window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList)
    Element.prototype.scrollTo = Element.prototype.scrollTo || (() => {})
    chatApi.messages.mockReset()
    chatApi.messages.mockImplementation(async (key: string) => page(key, [row(10, key, 'base')]))
    chatApi.talk.mockReset()
    chatApi.note.mockReset()
    // R3 scripts the list with one-shot answers: a failure midway must not leak
    // the unconsumed ones into the next test.
    restoreSessions()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it('polls once per window, and not at all while deactivated or after unmount', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const shown = ref(true)
    // The shell's own shape: the view lives inside <KeepAlive> and is toggled, not
    // remounted, when the user navigates away.
    const Host = defineComponent({
      setup: () => () => h(KeepAlive, null, shown.value ? [h(ChatView)] : []),
    })
    const wrapper = mount(Host, { attachTo: document.body })
    await flushPromises()

    const polls = () => chatApi.sessions.mock.calls.length
    expect(polls()).toBe(1)
    await vi.advanceTimersByTimeAsync(30_500)
    await flushPromises()
    expect(polls()).toBe(2)

    shown.value = false
    await flushPromises()
    expect(FakeEventSource.live()).toHaveLength(0)
    await vi.advanceTimersByTimeAsync(30_500)
    await flushPromises()
    expect(polls()).toBe(2)

    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(30_500)
    await flushPromises()
    expect(polls()).toBe(2)
  })

  it('R3: a list response from before a deactivation cannot overwrite the refreshed list', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const initial = {
      sessions: [
        { session_key: 'web:private:account-3', message_count: 1, last_at: 0 },
        { session_key: 'qq:group:1', message_count: 1, last_at: 0 },
      ],
      scope: 'member' as const,
    }
    const old = deferred<typeof initial>()
    const fresh = deferred<{
      sessions: { session_key: string; message_count: number; last_at: number }[]
      scope: 'member'
    }>()
    chatApi.sessions
      .mockResolvedValueOnce(initial)
      .mockImplementationOnce(() => old.promise)
      .mockImplementationOnce(() => fresh.promise)
    const shell = mountKept(ChatView)
    const wrapper = shell.wrapper
    await flushPromises()

    // Timer tick starts a refresh that is still in flight when the page is left.
    await vi.advanceTimersByTimeAsync(30_500)
    await flushPromises()
    await shell.leave()
    await shell.enter()
    await flushPromises()

    // The activation's own refresh answers first; the pre-deactivation one lands last.
    fresh.resolve({
      sessions: [{ session_key: 'qq:group:1', message_count: 99, last_at: 0 }],
      scope: 'member',
    })
    await flushPromises()
    expect(sessionRows(wrapper)).toHaveLength(1)
    expect(wrapper.find('.sessions').text()).toContain('99')

    old.resolve(initial)
    await flushPromises()
    expect(sessionRows(wrapper)).toHaveLength(1)
    expect(wrapper.find('.sessions').text()).toContain('99')
    shell.unmount()
  })
})

describe('ChatView round 7: lost receipts, scoped errors and pending order (R1–R4)', () => {
  beforeEach(() => {
    vi.stubGlobal('EventSource', FakeEventSource)
    FakeEventSource.all.length = 0
    localStorage.clear()
    window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList)
    Element.prototype.scrollTo = Element.prototype.scrollTo || (() => {})
    chatApi.messages.mockReset()
    chatApi.messages.mockImplementation(
      async (key: string, opts: { latest?: boolean; beforeId?: number; afterId?: number } = {}) => {
        if (opts.latest) return page(key, [row(key === A ? 10 : 20, key, `${key} base`)])
        return { session_key: key, messages: [], next_after_id: opts.afterId ?? 0 }
      },
    )
    chatApi.talk.mockReset()
    chatApi.note.mockReset()
    restoreSessions()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  async function apiError(status: number, message: string): Promise<Error & { status: number }> {
    const ctor = (await import('@/api/client')).ApiError as unknown as new (
      status: number,
      detail: string,
    ) => Error & { status: number }
    return new ctor(status, message)
  }

  it('R2: a row delivered before the timeout leaves one bubble, not a failed duplicate', async () => {
    const wrapper = await mountView()
    const answer = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(answer.promise)
    await textarea(wrapper).setValue('lost')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    const clientId = chatApi.talk.mock.calls[0]![1] as string
    expect(clientId).toBeTruthy()

    // The server archived the row and the stream delivered it before the POST timed out.
    liveStream().push(row(11, A, 'lost', 'user', { client_id: clientId }))
    await flushPromises()
    answer.reject(await apiError(0, 'timeout'))
    await flushPromises()

    expect(bodies(wrapper)).toEqual([`${A} base`, 'lost'])
    expect(mutedTags(wrapper)).not.toContain('Send failed')
    expect(mutedTags(wrapper)).not.toContain('Result unconfirmed')
    wrapper.unmount()
  })

  it('R2: a timeout shows "result unconfirmed" and the row clears it later', async () => {
    const wrapper = await mountView()
    chatApi.talk.mockRejectedValueOnce(await apiError(0, 'timeout'))
    await submit(wrapper, 'maybe')
    const clientId = chatApi.talk.mock.calls[0]![1] as string
    expect(bodies(wrapper)).toEqual([`${A} base`, 'maybe'])
    expect(mutedTags(wrapper)).toContain('Result unconfirmed')
    expect(mutedTags(wrapper)).not.toContain('Send failed')

    liveStream().push(row(11, A, 'maybe', 'user', { client_id: clientId }))
    await flushPromises()
    expect(bodies(wrapper)).toEqual([`${A} base`, 'maybe'])
    expect(mutedTags(wrapper)).not.toContain('Result unconfirmed')
    wrapper.unmount()
  })

  it('R2: an unconfirmed send is not matched by text to a legacy row', async () => {
    const wrapper = await mountView()
    chatApi.talk.mockRejectedValueOnce(await apiError(0, 'timeout'))
    await submit(wrapper, 'same')
    // No client id on the row: merging by text would let two same-text sends claim
    // each other's archive rows.
    liveStream().push(row(11, A, 'same'))
    await flushPromises()
    expect(mutedTags(wrapper)).toContain('Result unconfirmed')
    expect(bodies(wrapper)).toEqual([`${A} base`, 'same', 'same'])
    wrapper.unmount()
  })

  it('R1: a note error from one session is not shown in the next', async () => {
    const wrapper = await mountView()
    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()
    chatApi.note.mockRejectedValueOnce(new TypeError('network down'))
    await submit(wrapper, 'memo')
    expect(wrapper.find('.chat__noteerror').exists()).toBe(true)

    chatApi.messages.mockResolvedValueOnce(page(A, [row(10, A, 'A base')]))
    await sessionRows(wrapper)[0]!.trigger('click')
    await flushPromises()
    expect(wrapper.find('.chat__noteerror').exists()).toBe(false)
    wrapper.unmount()
  })

  it('R1: a late talk failure in the session left behind does not surface in the open one', async () => {
    const wrapper = await mountView()
    const answer = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(answer.promise)
    await textarea(wrapper).setValue('boom')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()
    answer.reject(await apiError(400, 'bad request'))
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['B base'])
    expect(wrapper.find('.chat__noteerror').exists()).toBe(false)
    // A definite failure belongs to the session it was written in: its draft gets it.
    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBe('boom')
    wrapper.unmount()
  })

  it('R4: an archived row arriving during a send is placed before the pending bubble', async () => {
    const wrapper = await mountView()
    const answer = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(answer.promise)
    await textarea(wrapper).setValue('sending')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    liveStream().push(row(11, A, 'earlier'))
    await flushPromises()
    // Archived rows stay in id order; the pending bubble stays at the tail.
    expect(bodies(wrapper)).toEqual([`${A} base`, 'earlier', 'sending'])
    answer.resolve({ session_key: A, reply: 'ok', trace_id: 't' })
    await flushPromises()
    wrapper.unmount()
  })

  it('R2: a 408 from an intermediary is a lost outcome, not a refusal', async () => {
    const wrapper = await mountView()
    chatApi.talk.mockRejectedValueOnce(await apiError(408, 'request timeout'))
    await submit(wrapper, 'slow')
    expect(mutedTags(wrapper)).toContain('Result unconfirmed')
    expect(mutedTags(wrapper)).not.toContain('Send failed')
    wrapper.unmount()
  })

  it('R2: an unconfirmed send turns into a failure once the grace passes with no row', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const wrapper = await mountView()
    chatApi.talk.mockRejectedValueOnce(await apiError(0, 'timeout'))
    await submit(wrapper, 'maybe')
    expect(mutedTags(wrapper)).toContain('Result unconfirmed')

    await vi.advanceTimersByTimeAsync(60_500)
    await flushPromises()
    // The tail read answered and holds no row for the send: it never arrived.
    expect(bodies(wrapper)).toEqual([`${A} base`, 'maybe'])
    expect(mutedTags(wrapper)).toContain('Send failed')
    expect(mutedTags(wrapper)).not.toContain('Result unconfirmed')
    wrapper.unmount()
  })

  it('R2: a row that lands inside the grace ends the wait', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const wrapper = await mountView()
    chatApi.talk.mockRejectedValueOnce(await apiError(0, 'timeout'))
    await submit(wrapper, 'maybe')
    const clientId = chatApi.talk.mock.calls[0]![1] as string
    liveStream().push(row(11, A, 'maybe', 'user', { client_id: clientId }))
    await flushPromises()

    await vi.advanceTimersByTimeAsync(60_500)
    await flushPromises()
    expect(bodies(wrapper)).toEqual([`${A} base`, 'maybe'])
    expect(mutedTags(wrapper)).toEqual([])
    wrapper.unmount()
  })

  it('R2: a grace check that cannot read the archive waits another grace', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const wrapper = await mountView()
    chatApi.talk.mockRejectedValueOnce(await apiError(0, 'timeout'))
    await submit(wrapper, 'later')
    // The tail read at the first deadline fails; the one at the second answers.
    chatApi.messages.mockRejectedValueOnce(new TypeError('network down'))

    await vi.advanceTimersByTimeAsync(60_500)
    await flushPromises()
    expect(mutedTags(wrapper)).toContain('Result unconfirmed')

    await vi.advanceTimersByTimeAsync(60_500)
    await flushPromises()
    expect(mutedTags(wrapper)).toContain('Send failed')
    expect(mutedTags(wrapper)).not.toContain('Result unconfirmed')
    wrapper.unmount()
  })

  it('R1: a lost outcome after the user left keeps the text as that session\'s draft', async () => {
    const wrapper = await mountView()
    const answer = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(answer.promise)
    await textarea(wrapper).setValue('gone')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()
    answer.reject(await apiError(0, 'timeout'))
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['B base'])
    expect(wrapper.find('.chat__noteerror').exists()).toBe(false)
    // The tail of the session left behind holds no row: the send never arrived.
    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBe('gone')
    wrapper.unmount()
  })

  it('R1: no draft is kept when the session left behind already archived the send', async () => {
    const wrapper = await mountView()
    const answer = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(answer.promise)
    await textarea(wrapper).setValue('kept')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    const clientId = chatApi.talk.mock.calls[0]![1] as string

    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()
    chatApi.messages.mockResolvedValueOnce({
      session_key: A,
      messages: [row(11, A, 'kept', 'user', { client_id: clientId })],
      next_after_id: 11,
    })
    answer.reject(await apiError(0, 'timeout'))
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['B base'])
    // A draft beside the archived message would only invite a second copy.
    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBeNull()
    wrapper.unmount()
  })

  it('R1: leaving a session with a failed talk bubble keeps its text as that session\'s draft', async () => {
    const wrapper = await mountView()
    chatApi.talk.mockRejectedValueOnce(await apiError(400, 'bad request'))
    await submit(wrapper, 'keepme')
    expect(mutedTags(wrapper)).toContain('Send failed')

    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()

    expect(bodies(wrapper)).toEqual(['B base'])
    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBe('keepme')
    wrapper.unmount()
  })

  it('R1: a late failure appends to a draft that is already taken instead of dropping it', async () => {
    const wrapper = await mountView()
    const answer = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(answer.promise)
    await textarea(wrapper).setValue('first send')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    // While the send is in flight the user types another draft and switches away.
    await textarea(wrapper).setValue('second draft')
    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()

    answer.reject(await apiError(400, 'bad request'))
    await flushPromises()

    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBe('second draft\nfirst send')
    wrapper.unmount()
  })

  it('R1: a stored draft is cleared once its text is archived', async () => {
    const wrapper = await mountView()
    // A draft is stored on the way out and restored on the way back.
    await textarea(wrapper).setValue('old')
    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()
    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBe('old')

    chatApi.messages.mockResolvedValueOnce(page(A, [row(10, A, 'A base')]))
    await sessionRows(wrapper)[0]!.trigger('click')
    await flushPromises()
    expect((textarea(wrapper).element as HTMLTextAreaElement).value).toBe('old')

    chatApi.talk.mockResolvedValueOnce({ session_key: A, reply: 'ok', trace_id: 't' })
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    // A reload must not bring the sent text back as unsent input.
    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBeNull()
    wrapper.unmount()
  })

  it('a first page that lands after unmount does not open a stream', async () => {
    chatApi.messages.mockReset()
    const late = deferred<ChatMessagePage>()
    chatApi.messages.mockReturnValueOnce(late.promise)
    const wrapper = mount(ChatView, { attachTo: document.body })
    await flushPromises()

    wrapper.unmount()
    late.resolve(page(A, [row(10, A, 'late')]))
    await flushPromises()

    expect(FakeEventSource.all).toHaveLength(0)
  })

  it('a 401 that lands after a sign-out cleared every draft does not write the text back', async () => {
    const wrapper = await mountView()
    const answer = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(answer.promise)
    await textarea(wrapper).setValue('expired')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    const { clearAllDrafts } = await import('@/lib/drafts')
    clearAllDrafts()
    answer.reject(await apiError(401, 'account no longer exists'))
    await flushPromises()

    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBeNull()
    wrapper.unmount()
  })

  it('a failed bootstrap shows why and retries the initial load', async () => {
    chatApi.me.mockRejectedValueOnce(new Error('backend down'))
    const wrapper = await mountView()

    expect(wrapper.text()).toContain('backend down')
    expect(wrapper.find('.sessions').exists()).toBe(false)
    const retries = wrapper.findAll('.chat__retry')
    expect(retries.length).toBeGreaterThan(0)

    await retries[0]!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('backend down')
    expect(bodies(wrapper)).toEqual([`${A} base`])
    wrapper.unmount()
  })

  it('R1: a talk send refused with 401 puts its text into the draft before the login redirect', async () => {
    const wrapper = await mountView()
    chatApi.talk.mockRejectedValueOnce(await apiError(401, 'account no longer exists'))
    await submit(wrapper, 'expired')

    expect(replace).toHaveBeenCalledWith({ path: '/chat/login', query: { next: '/chat' } })
    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBe('expired')
    wrapper.unmount()
  })

  it('a stream the browser gave up on (HTTP error) is recreated after a pause', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const wrapper = await mountView()
    const first = liveStream()
    first.readyState = 2 // EventSource.CLOSED
    first.onerror?.()
    await flushPromises()
    expect(FakeEventSource.all).toHaveLength(1)

    await vi.advanceTimersByTimeAsync(3_100)
    await flushPromises()

    expect(FakeEventSource.all).toHaveLength(2)
    expect(FakeEventSource.live()).toHaveLength(1)
    wrapper.unmount()
  })

  it('R1: a tail read that lands after a sign-out does not write the draft back', async () => {
    const wrapper = await mountView()
    const answer = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(answer.promise)
    await textarea(wrapper).setValue('late')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()

    // The tail read that decides whether the text needs a draft is held open; the
    // user signs out meanwhile, which clears every draft.
    const tail = deferred<ChatMessagePage>()
    chatApi.messages.mockReturnValueOnce(tail.promise)
    answer.reject(await apiError(0, 'timeout'))
    await flushPromises()
    const { clearAllDrafts } = await import('@/lib/drafts')
    clearAllDrafts()
    tail.resolve({ session_key: A, messages: [], next_after_id: 0 })
    await flushPromises()

    // Writing it now would undo the clear and leave plaintext for the next user.
    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBeNull()
    wrapper.unmount()
  })

  it('R1: a failed message that is only a substring of the draft is still appended', async () => {
    const wrapper = await mountView()
    const answer = deferred<{ session_key: string; reply: string; trace_id: string }>()
    chatApi.talk.mockReturnValueOnce(answer.promise)
    await textarea(wrapper).setValue('ok')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    await textarea(wrapper).setValue('okay')
    chatApi.messages.mockResolvedValueOnce(page(B, [row(20, B, 'B base')]))
    await sessionRows(wrapper)[1]!.trigger('click')
    await flushPromises()

    answer.reject(await apiError(400, 'bad request'))
    await flushPromises()

    // "ok" is not "okay": a substring check dropped the failed message.
    expect(localStorage.getItem(`soapbot.draft.3.${A}`)).toBe('okay\nok')
    wrapper.unmount()
  })
})
