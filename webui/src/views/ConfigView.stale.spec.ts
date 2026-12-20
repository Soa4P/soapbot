/**
 * Page 07 — answers that arrive after the question has changed.
 *
 * The persona editor re-reads a card before opening it (the list truncates the prompt),
 * and the provider table keys its probe and model answers by row position. Both are
 * round trips, and neither used to check that what was on screen was still what the
 * answer was for: the card opened last lost to a slower earlier one, a save's receipt
 * landed on whatever card was open by the time it arrived, and a probe answered after
 * its row was removed was shown next to the row that moved into its place.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { PersonaCard, ProbeResult } from '@/api/client'

const api = vi.hoisted(() => ({
  providers: vi.fn(async () => ({
    providers: [],
    stats: {},
    count: 0,
    breaker: { open: false, retry_after: 0, consecutive_total_failures: 0 },
  })),
  personas: vi.fn(),
  persona: vi.fn(),
  writePersona: vi.fn(),
  configProviders: vi.fn(),
  configProvidersTest: vi.fn(),
  configProviderModels: vi.fn(),
}))

vi.mock('@/api/client', () => ({ api }))

import { t } from '@/i18n'

import ConfigView from './ConfigView.vue'

/** Button labels in whichever language the test environment starts in. */
const label = {
  edit: t('config.personaEdit'),
  newCard: t('config.personaNew'),
  save: t('config.personaSave'),
  load: t('config.loadToEdit'),
  test: t('probe.test'),
  remove: t('config.remove'),
  models: t('config.modelsList'),
}

/** The page's heavy children call their own endpoints; none of them is under test. */
const stubs = {
  Adapters: true,
  ProtocolEnd: true,
  McpServers: true,
  PersonaBindingCard: true,
}

function card(id: string, prompt: string): PersonaCard {
  return {
    id,
    name: id,
    system_prompt: prompt,
    style: '',
    wake_words: [],
    banned_words: [],
    max_reply_chars: 500,
    temperature: null,
    enabled: true,
    locale: '',
    version: 1,
  } as PersonaCard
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

function mountView() {
  // The editor and the persona list are teleported into the page's own
  // `#persona-card-slot`, which is part of the page's DOM, so `wrapper` sees them.
  return mount(ConfigView, { global: { stubs }, attachTo: document.body })
}

function button(wrapper: ReturnType<typeof mountView>, text: string, index = 0) {
  const found = wrapper.findAll('button').filter((b) => b.text() === text)[index]
  if (!found) throw new Error(`button "${text}" #${index} not rendered`)
  return found
}

/** The editor's prompt textarea; it is in the teleported part of the page. */
function promptBox(wrapper: ReturnType<typeof mountView>) {
  const found = wrapper.findAll('textarea')[0]
  if (!found) throw new Error('editor not rendered')
  return found.element as HTMLTextAreaElement
}

describe('ConfigView persona editor', () => {
  beforeEach(() => {
    api.personas.mockResolvedValue({
      personas: [
        { id: 'alpha', name: 'alpha', wake_words: [], system_prompt: 'a' },
        { id: 'beta', name: 'beta', wake_words: [], system_prompt: 'b' },
      ],
      binding: {},
    })
    api.persona.mockReset()
    api.writePersona.mockReset()
  })

  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('edits the card clicked last, not the one that answered last', async () => {
    const alpha = deferred<PersonaCard>()
    const beta = deferred<PersonaCard>()
    api.persona.mockImplementation((id: string) => (id === 'alpha' ? alpha.promise : beta.promise))

    const wrapper = mountView()
    await flushPromises()
    await button(wrapper, label.edit, 0).trigger('click')
    await button(wrapper, label.edit, 1).trigger('click')
    beta.resolve(card('beta', 'prompt of beta'))
    await flushPromises()
    expect(promptBox(wrapper).value).toBe('prompt of beta')

    // The first click's slower answer. Applied, it put alpha's prompt under beta's title
    // — and the next Save wrote alpha.
    alpha.resolve(card('alpha', 'prompt of alpha'))
    await flushPromises()

    expect(wrapper.text()).toContain(t('config.personaEditTitle', { id: 'beta' }))
    expect(promptBox(wrapper).value).toBe('prompt of beta')
    wrapper.unmount()
  })

  it('a card that finishes loading does not replace a new card opened meanwhile', async () => {
    const alpha = deferred<PersonaCard>()
    api.persona.mockImplementation(() => alpha.promise)

    const wrapper = mountView()
    await flushPromises()
    await button(wrapper, label.edit, 0).trigger('click')
    await button(wrapper, label.newCard).trigger('click')
    await flushPromises()

    alpha.resolve(card('alpha', 'prompt of alpha'))
    await flushPromises()

    expect(wrapper.text()).toContain(t('config.personaNewTitle'))
    expect(promptBox(wrapper).value).toBe('')
    wrapper.unmount()
  })

  it("a save's receipt is not stamped onto the card opened while it ran", async () => {
    const written = deferred<{ file: string; version: number }>()
    api.persona.mockImplementation(async (id: string) => card(id, `prompt of ${id}`))
    api.writePersona.mockImplementation(() => written.promise)

    const wrapper = mountView()
    await flushPromises()
    await button(wrapper, label.edit, 0).trigger('click')
    await flushPromises()
    await button(wrapper, label.save).trigger('click')

    // The form stays usable during a save, so the operator can move on to a new card.
    await button(wrapper, label.newCard).trigger('click')
    const idField = wrapper.find('input[placeholder="grumpy"]').element as HTMLInputElement
    expect(idField.disabled).toBe(false)

    written.resolve({ file: 'alpha.md', version: 2 })
    await flushPromises()

    // Alpha's version on a card that does not exist yet would disable its id field,
    // and the note would say the new card had been written.
    expect(idField.disabled).toBe(false)
    expect(wrapper.text()).not.toContain(t('config.personaSaved', { file: 'alpha.md' }))
    wrapper.unmount()
  })
})

describe('ConfigView provider rows', () => {
  const row = (id: string) => ({
    id,
    kind: 'openai_compat',
    base_url: `https://${id}.example/v1`,
    api_key: '',
    model: 'm',
    priority: 10,
    enabled: true,
  })
  const ok: ProbeResult = {
    ok: true,
    target: 'https://a.example/v1',
    status_code: 200,
    elapsed_ms: 12,
    error: '',
    hint: '',
    credential_sent: false,
  }

  beforeEach(() => {
    api.personas.mockResolvedValue({ personas: [], binding: {} })
    api.configProviders.mockResolvedValue({
      base_hash: 'h1',
      mask: '********',
      document: { providers: [row('a'), row('b'), row('c')] },
    })
    api.configProvidersTest.mockReset()
    api.configProviderModels.mockReset()
  })

  afterEach(() => {
    document.body.innerHTML = ''
  })

  async function loadForm() {
    const wrapper = mountView()
    await flushPromises()
    await button(wrapper, label.load).trigger('click')
    await flushPromises()
    return wrapper
  }

  it('a probe answered after its row was removed lands on nothing', async () => {
    const answer = deferred<ProbeResult>()
    api.configProvidersTest.mockImplementation(() => answer.promise)
    const wrapper = await loadForm()

    await button(wrapper, label.test, 0).trigger('click')
    // Remove the row that asked while its probe is in flight; `b` takes position 0.
    await button(wrapper, label.remove, 0).trigger('click')
    answer.resolve(ok)
    await flushPromises()

    // Before the fix the badge and the answer belonged to `b`, and `b`'s button was
    // left disabled from the removed row's "testing" state.
    expect(wrapper.findAll('.probe')).toHaveLength(0)
    expect(button(wrapper, label.test, 0).attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('a probe still lands on its row when a row above it is removed', async () => {
    const answer = deferred<ProbeResult>()
    api.configProvidersTest.mockImplementation(() => answer.promise)
    const wrapper = await loadForm()

    // Probe row 1 ("b"), then remove row 0 ("a"): b moves up and its stored "testing"
    // state moves with it. The answer must land on b at its new index and clear it.
    await button(wrapper, label.test, 1).trigger('click')
    await button(wrapper, label.remove, 0).trigger('click')
    answer.resolve(ok)
    await flushPromises()

    expect(wrapper.findAll('.probe')).toHaveLength(1)
    expect(button(wrapper, label.test, 0).attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('a model list answered after the form was reloaded is dropped', async () => {
    const answer = deferred<{ ok: boolean; models: string[] }>()
    api.configProviderModels.mockImplementation(() => answer.promise)
    const wrapper = await loadForm()

    await button(wrapper, label.models, 0).trigger('click')
    // Once loaded, the same button reads "reload".
    await button(wrapper, t('config.reload')).trigger('click')
    await flushPromises()
    answer.resolve({ ok: true, models: ['stale-model'] })
    await flushPromises()

    // The list lands in a datalist, whose options carry no text: assert on the option.
    expect(wrapper.find('datalist option[value="stale-model"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
