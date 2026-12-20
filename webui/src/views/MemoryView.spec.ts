/**
 * Page 05 — the memory page answering for what is on screen now.
 *
 * Four parts of this page start a request and write the answer into shared state:
 * the session timeline, the paged memory list, the knowledge form, and the scene
 * detail. None checked that the thing the answer was for was still the thing on screen.
 * The results were quiet: session B's header over session A's messages, a page of one
 * scope appended to another scope's list, a delete dialog that closed on a failed
 * delete, and a knowledge draft wiped while it was being typed.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  memorySessions: vi.fn(),
  memoryStats: vi.fn(),
  knowledge: vi.fn(),
  runtime: vi.fn(),
  memoryTimeline: vi.fn(),
  memoryItems: vi.fn(),
  deleteMemory: vi.fn(),
  ingestKnowledge: vi.fn(),
  deleteKnowledge: vi.fn(),
  memoryScenes: vi.fn(),
  memoryScene: vi.fn(),
  memorySkills: vi.fn(),
  memorySkillCandidates: vi.fn(),
  memorySceneRefresh: vi.fn(),
  generateSkill: vi.fn(),
  deleteSkill: vi.fn(),
  groupScope: vi.fn(),
  writeGroupScope: vi.fn(),
}))

vi.mock('@/api/client', () => ({ api }))
// The delete button is role-gated; the gate is not what these tests are about.
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ canManageMemory: true }) }))

import { t } from '@/i18n'

import MemoryView from './MemoryView.vue'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const memory = (id: number, scope = 'g1') => ({
  id,
  layer: 'semantic',
  scope,
  content: `memory ${id}`,
  importance: 0.5,
  created_at: 1_700_000_000 + id,
})

function mountView() {
  return mount(MemoryView, {
    global: { stubs: { RouterLink: true } },
    attachTo: document.body,
  })
}

type View = ReturnType<typeof mountView>

function button(wrapper: View, text: string, index = 0) {
  const found = wrapper.findAll('button').filter((b) => b.text() === text)[index]
  if (!found) throw new Error(`button "${text}" #${index} not rendered`)
  return found
}

/** The data table whose screen-reader caption is `caption`, by its rows. */
function tableRows(wrapper: View, caption: string) {
  const table = wrapper.findAll('table').find((candidate) => {
    const cap = candidate.find('caption')
    return cap.exists() && cap.text() === caption
  })
  if (!table) throw new Error(`table "${caption}" not rendered`)
  return table.findAll('tbody tr')
}

function dialog(): Element | null {
  return document.querySelector('[role="alertdialog"]')
}

function dialogButton(text: string): HTMLElement {
  const found = [...(dialog()?.querySelectorAll('button') ?? [])].find(
    (candidate) => candidate.textContent?.trim() === text,
  ) as HTMLElement | undefined
  if (!found) throw new Error(`dialog button "${text}" not rendered`)
  return found
}

describe('MemoryView', () => {
  beforeEach(() => {
    // Reset, not clear: a rejection installed by one test must not leak into the next.
    vi.resetAllMocks()
    api.memorySessions.mockResolvedValue({
      sessions: [
        { session_key: 'sess-a', message_count: 1, last_at: 1 },
        { session_key: 'sess-b', message_count: 1, last_at: 2 },
      ],
    })
    api.memoryStats.mockResolvedValue({ layers: {}, total: 0 })
    api.knowledge.mockResolvedValue({ documents: [] })
    api.runtime.mockResolvedValue({ adapter_count: 1 })
    api.memoryItems.mockResolvedValue({ memories: [memory(7), memory(6, 'g2')] })
    api.groupScope.mockResolvedValue({ reply_groups: [], memory_collect_groups: [] })
  })

  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('shows the timeline of the session clicked last, not the one that answered last', async () => {
    const a = deferred<{ messages: unknown[] }>()
    const b = deferred<{ messages: unknown[] }>()
    const messages = (text: string) => [{ role: 'user', content: text, created_at: 1 }]
    api.memoryTimeline.mockImplementation((key: string) =>
      key === 'sess-a' ? a.promise : b.promise,
    )

    const wrapper = mountView()
    await flushPromises()
    const sessions = tableRows(wrapper, t('common.session'))
    await sessions[0]!.trigger('click')
    await sessions[1]!.trigger('click')
    b.resolve({ messages: messages('message of B') })
    await flushPromises()

    // The first click's slower answer. Applied, it put session A's messages under the
    // header of the session the operator is actually reading.
    a.resolve({ messages: messages('message of A') })
    await flushPromises()

    expect(wrapper.text()).toContain('sess-b')
    expect(wrapper.text()).toContain('message of B')
    expect(wrapper.text()).not.toContain('message of A')
    wrapper.unmount()
  })

  it('a page for the previous filter arriving late is not appended to the new list', async () => {
    const page = deferred<{ memories: unknown[] }>()
    const first = Array.from({ length: 50 }, (_, i) => memory(100 - i))
    api.memoryItems.mockImplementation(({ scope, offset }: { scope: string; offset: number }) => {
      if (scope === 'g1') return Promise.resolve({ memories: [memory(5, 'g1'), memory(4, 'g1')] })
      return offset === 0 ? Promise.resolve({ memories: first }) : page.promise
    })

    const wrapper = mountView()
    await flushPromises()
    expect(tableRows(wrapper, t('memory.rows'))).toHaveLength(50)

    // "Load more" for every scope is still in flight when the filter narrows the list.
    await button(wrapper, t('common.loadMore')).trigger('click')
    const filter = wrapper.find(`input[placeholder="${t('memory.scopeFilter')}"]`)
    await filter.setValue('g1')
    await filter.trigger('keydown.enter')
    await flushPromises()
    expect(tableRows(wrapper, t('memory.rows'))).toHaveLength(2)

    page.resolve({ memories: [memory(50), memory(49)] })
    await flushPromises()

    // Memories of other scopes, under a filter that excludes them.
    expect(tableRows(wrapper, t('memory.rows'))).toHaveLength(2)
    expect(wrapper.text()).toContain('memory 5')
    expect(wrapper.text()).not.toContain('memory 50')
    wrapper.unmount()
  })

  it('a row the bot inserted above the page is not shown twice', async () => {
    // The server pages newest-first by offset. One new memory pushes every row down, so
    // the next page starts at what was already the last row on screen.
    let server = Array.from({ length: 120 }, (_, i) => memory(200 - i))
    api.memoryItems.mockImplementation(async ({ offset, limit }: { offset: number; limit: number }) => ({
      memories: server.slice(offset, offset + limit),
    }))

    const wrapper = mountView()
    await flushPromises()
    server = [memory(201), ...server]
    await button(wrapper, t('common.loadMore')).trigger('click')
    await flushPromises()

    const rows = tableRows(wrapper, t('memory.rows'))
    // Fifty, then forty-nine: the repeated row is left out, and nothing else is.
    expect(rows).toHaveLength(99)
    const shown = (id: number) => rows.filter((row) => row.findAll('td')[0]!.text() === String(id))
    expect(shown(151)).toHaveLength(1)
    expect(shown(152)).toHaveLength(1)
    expect(shown(102)).toHaveLength(1)
    expect(shown(101)).toHaveLength(0)
    wrapper.unmount()
  })

  it('keeps the delete dialog open, with the reason, when the delete fails', async () => {
    api.deleteMemory.mockRejectedValue(new Error('refused: not the owner of this memory'))

    const wrapper = mountView()
    await flushPromises()
    const row = tableRows(wrapper, t('memory.rows'))[0]!
    await row.findAll('button')[0]!.trigger('click')
    await flushPromises()
    expect(dialog()).not.toBeNull()

    dialogButton(t('common.confirm')).click()
    await flushPromises()

    // Closed, it made a failed delete look finished; the row was still there.
    expect(dialog()).not.toBeNull()
    expect(dialog()?.textContent).toContain('refused: not the owner of this memory')
    wrapper.unmount()
  })

  it('does not wipe knowledge text typed while the previous text was being written', async () => {
    const written = deferred<{ doc_id: string; replaced: boolean; chunks: number }>()
    api.ingestKnowledge.mockImplementation(() => written.promise)

    const wrapper = mountView()
    await flushPromises()
    await wrapper.find(`input[placeholder="${t('memory.titlePlaceholder')}"]`).setValue('notes')
    const body = wrapper.find('textarea')
    await body.setValue('the first draft')
    await button(wrapper, t('memory.write')).trigger('click')

    // The form is not locked during the save; the operator starts on the next document.
    await body.setValue('the second draft, typed during the save')
    written.resolve({ doc_id: 'notes', replaced: false, chunks: 1 })
    await flushPromises()

    expect((body.element as HTMLTextAreaElement).value).toBe('the second draft, typed during the save')
    wrapper.unmount()
  })

  it("a skill deleted in one scene is not reported under another scene", async () => {
    const removed = deferred<{ ok: boolean }>()
    api.memoryScenes.mockResolvedValue({
      scenes: [
        { scope: 'g1', title: 'Scene One', memory_count: 3, has_card: true },
        { scope: 'g2', title: 'Scene Two', memory_count: 3, has_card: true },
      ],
    })
    api.memoryScene.mockImplementation(async (scope: string) => ({
      card: { memory_count: 1, topics: [], people: [], prompt: `prompt of ${scope}` },
      portrait: null,
    }))
    api.memorySkills.mockImplementation(async (scope: string) => ({
      skills: [
        { skill_id: `s-${scope}`, title: `skill of ${scope}`, support: 2, confidence: 0.9, body: '', file: 'x.md' },
      ],
    }))
    api.memorySkillCandidates.mockResolvedValue({ candidates: [] })
    api.deleteSkill.mockImplementation(() => removed.promise)

    const wrapper = mountView()
    await flushPromises()
    const scene = (title: string) => {
      const found = wrapper.findAll('.scene-item').find((b) => b.text().includes(title))
      if (!found) throw new Error(`scene "${title}" not rendered`)
      return found
    }

    await scene('Scene One').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('skill of g1')
    const skillDelete = wrapper.find('li.skill-item button')
    if (!skillDelete.exists()) throw new Error('skill delete button not rendered')
    await skillDelete.trigger('click')
    await flushPromises()
    dialogButton(t('common.confirm')).click()
    await flushPromises()
    expect(api.deleteSkill).toHaveBeenCalledWith('g1', 's-g1')

    // The operator moves on to another scene while the file is being removed.
    await scene('Scene Two').trigger('click')
    await flushPromises()
    removed.resolve({ ok: true })
    await flushPromises()

    expect(wrapper.text()).not.toContain(t('memory.skillDeleted', { name: 'skill of g1' }))
    expect(wrapper.text()).toContain('skill of g2')
    wrapper.unmount()
  })

  it('clearing the star map filter clears the list filter too', async () => {
    api.memoryItems.mockImplementation(async ({ scope }: { scope: string }) => ({
      memories: [memory(7, 'g1'), memory(6, 'g2')].filter((row) => !scope || row.scope === scope),
    }))

    const wrapper = mountView()
    await flushPromises()
    // Pick the star of one scope: the list narrows and the map says so.
    await wrapper.findAll('circle.starmap__star')[0]!.trigger('click')
    await flushPromises()
    expect(tableRows(wrapper, t('memory.rows'))).toHaveLength(1)

    await button(wrapper, t('memory.starmap.clear')).trigger('click')
    await flushPromises()

    // Before the fix only the highlight went: the list stayed filtered with nothing
    // on screen saying so, and the map — which plots the filtered rows — lost a star.
    const filter = wrapper.find(`input[placeholder="${t('memory.scopeFilter')}"]`).element
    expect((filter as HTMLInputElement).value).toBe('')
    expect(tableRows(wrapper, t('memory.rows'))).toHaveLength(2)
    wrapper.unmount()
  })
})
