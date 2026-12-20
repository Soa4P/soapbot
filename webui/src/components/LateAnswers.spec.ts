/**
 * Three small components, one question each: what happens to an answer that arrives
 * after the thing it was asking about has moved on.
 *
 *  - `GroupScopeCard` re-seeded its two fields on every load, so the global refresh
 *    button took unsaved typing with it — and a save replaced the fields with the
 *    server's copy of the text, dropping whatever was typed while the request ran.
 *  - `PersonaAvatar` answered a change of persona with whichever request landed last,
 *    so the preview path of one persona was built from another persona's answer.
 *  - `Adapters` cleared its status line at the end of the reload that follows a
 *    successful write, so the one message the operator was waiting for never showed;
 *    and its probe results outlived the rows they described.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { AdapterProbeResult } from '@/api/client'

const api = vi.hoisted(() => ({
  groupScope: vi.fn(),
  writeGroupScope: vi.fn(),
  personaAvatar: vi.fn(),
  configAdapters: vi.fn(),
  configAdaptersTest: vi.fn(),
  configAdaptersDiff: vi.fn(),
  configAdaptersApply: vi.fn(),
  napcatStatus: vi.fn(),
  protocolScan: vi.fn(),
}))

vi.mock('@/api/client', () => ({ api }))

import { t } from '@/i18n'
import { bumpRefresh } from '@/lib/refresh'

import Adapters from './Adapters.vue'
import GroupScopeCard from './GroupScopeCard.vue'
import PersonaAvatar from './PersonaAvatar.vue'

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((res) => {
    resolve = res
  })
  return { promise, resolve }
}

function button(wrapper: { findAll: (s: string) => Array<{ text: () => string; trigger: (e: string) => Promise<void> }> }, text: string) {
  const found = wrapper.findAll('button').find((b) => b.text() === text)
  if (!found) throw new Error(`button "${text}" not rendered`)
  return found
}

const mounted: Array<{ unmount: () => void }> = []

afterEach(() => {
  for (const wrapper of mounted.splice(0)) wrapper.unmount()
  vi.resetAllMocks()
})

describe('GroupScopeCard', () => {
  beforeEach(() => {
    // A new object per call: the page's watch compares by reference, and one shared
    // object would make a reload look like "nothing changed".
    api.groupScope.mockImplementation(async () => ({
      reply_groups: [111, 222],
      memory_collect_groups: [],
    }))
  })

  function mountCard() {
    const wrapper = mount(GroupScopeCard)
    mounted.push(wrapper)
    return wrapper
  }

  const replyBox = (wrapper: ReturnType<typeof mountCard>) =>
    wrapper.findAll('input[type="text"]')[0]!.element as HTMLInputElement

  it('a reload does not take unsaved typing with it', async () => {
    const wrapper = mountCard()
    await flushPromises()
    expect(replyBox(wrapper).value).toBe('111, 222')

    await wrapper.findAll('input[type="text"]')[0]!.setValue('111, 222, 333')
    // The global refresh button: every `useAsync` on the page reloads.
    const reads = api.groupScope.mock.calls.length
    bumpRefresh()
    await flushPromises()
    expect(api.groupScope.mock.calls.length).toBe(reads + 1)

    expect(replyBox(wrapper).value).toBe('111, 222, 333')
  })

  it('text typed while the save runs is not replaced by the saved text', async () => {
    const written = deferred<{ reply_groups: number[]; memory_collect_groups: number[] }>()
    api.writeGroupScope.mockImplementation(() => written.promise)
    const wrapper = mountCard()
    await flushPromises()
    const box = wrapper.findAll('input[type="text"]')[0]!
    await box.setValue('111, 222, 111')
    await button(wrapper, t('scope.save')).trigger('click')

    await box.setValue('111, 222, 444')
    written.resolve({ reply_groups: [111, 222], memory_collect_groups: [] })
    await flushPromises()

    // The server's copy of the older text. Applied, it dropped the 444 just typed.
    expect(replyBox(wrapper).value).toBe('111, 222, 444')
  })
})

describe('PersonaAvatar', () => {
  it('shows the persona asked about last, not the one that answered last', async () => {
    const alpha = deferred<{ available: boolean; model?: string; textures?: string[] }>()
    const beta = deferred<{ available: boolean; model?: string; textures?: string[] }>()
    api.personaAvatar.mockImplementation((id: string) => (id === 'alpha' ? alpha.promise : beta.promise))

    const wrapper = mount(PersonaAvatar, { props: { personaId: 'alpha' } })
    mounted.push(wrapper)
    await wrapper.setProps({ personaId: 'beta' })
    beta.resolve({ available: true, model: 'model.of.beta', textures: [] })
    await flushPromises()
    expect(wrapper.text()).toContain('model.of.beta')

    alpha.resolve({ available: true, model: 'model.of.alpha', textures: ['alpha.png'] })
    await flushPromises()

    expect(wrapper.text()).toContain('model.of.beta')
    expect(wrapper.text()).not.toContain('model.of.alpha')
  })

  it('clears the previous persona when the id becomes empty', async () => {
    const alpha = deferred<{ available: boolean; model?: string; textures?: string[] }>()
    api.personaAvatar.mockImplementation(() => alpha.promise)

    const wrapper = mount(PersonaAvatar, { props: { personaId: 'alpha' } })
    mounted.push(wrapper)
    await wrapper.setProps({ personaId: '' })
    alpha.resolve({ available: true, model: 'model.of.alpha', textures: ['alpha.png'] })
    await flushPromises()

    // Without this the old answer landed under "no persona" and built a preview path
    // from the previous persona's file name.
    expect(wrapper.text()).not.toContain('model.of.alpha')
  })
})

describe('Adapters', () => {
  const probe: AdapterProbeResult = {
    ok: true,
    target: 'ws://127.0.0.1:3001',
    status_code: null,
    elapsed_ms: 5,
    error: '',
    hint: '',
    credential_sent: false,
    mode: 'forward',
    state: 'handshake_ok',
    detail: '',
  }

  beforeEach(() => {
    api.configAdapters.mockResolvedValue({
      base_hash: 'h1',
      document: {
        adapters: [{ kind: 'onebot11', mode: 'forward', account_id: '', ws_url: 'ws://127.0.0.1:3001' }],
      },
    })
    api.configAdaptersTest.mockResolvedValue(probe)
    api.configAdaptersDiff.mockResolvedValue({ diff: '+ adapters.yaml', new_hash: 'h2', empty: false })
    api.configAdaptersApply.mockResolvedValue({ written: true })
    api.napcatStatus.mockResolvedValue({ access_token: '' })
  })

  function mountCard() {
    const wrapper = mount(Adapters)
    mounted.push(wrapper)
    return wrapper
  }

  it('says the write happened after the form has reloaded', async () => {
    const wrapper = mountCard()
    await flushPromises()
    await button(wrapper, t('adapters.preview')).trigger('click')
    await flushPromises()
    await button(wrapper, t('adapters.write')).trigger('click')
    await flushPromises()

    // The reload that follows a successful write ended by clearing the status line,
    // so a write that worked looked exactly like a button that did nothing.
    expect(api.configAdapters).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain(t('adapters.written'))
  })

  it('a probe result does not outlive the rows it described', async () => {
    const wrapper = mountCard()
    await flushPromises()
    await button(wrapper, t('probe.test')).trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.probe')).toHaveLength(1)

    await button(wrapper, t('adapters.preview')).trigger('click')
    await flushPromises()
    await button(wrapper, t('adapters.write')).trigger('click')
    await flushPromises()

    // Every row is a new object after a reload; the old answer was still next to it.
    expect(wrapper.findAll('.probe')).toHaveLength(0)
  })
})
