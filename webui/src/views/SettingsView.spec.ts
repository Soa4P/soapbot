/**
 * Page 12 — the settings toggles telling the truth.
 *
 * A toggle here saves on change. When that save failed, the checkbox stayed as clicked:
 * the page showed a setting that was not in effect, and once the next save cleared the
 * card's error, nothing on screen said otherwise. The controls were also editable before
 * the first load landed, so a draft typed in that window was overwritten by the values
 * the load then seeded — and "busy" was one shared name, so a second card's save
 * re-enabled the first card's button while its own request was still running.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  settings: vi.fn(),
  saveSettings: vi.fn(),
}))

vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  api,
}))

import { t } from '@/i18n'

import SettingsView from './SettingsView.vue'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const loaded = {
  values: { default_locale: 'zh-CN', voice_enabled: false, voice_tts_enabled: false, voice_tts_voice: '' },
  voice: { tts_available: true, tts_install_hint: '' },
  mcp: { servers: [], tools: 0 },
  schema_version: 1,
  expected_schema_version: 1,
  config_dir: '/etc/soapbot',
  config_dir_writable: true,
  version: '1.0.0',
}

function mountView() {
  return mount(SettingsView, { global: { stubs: { GroupScopeCard: true } } })
}

describe('SettingsView', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    api.settings.mockResolvedValue(loaded)
    api.saveSettings.mockResolvedValue({ restart_required: true })
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('puts a toggle back when its save fails, and leaves it there', async () => {
    // Real timers with the acknowledgement fade stubbed out is more setup than it is
    // worth; the acknowledgement is not what this test reads.
    vi.useFakeTimers()
    api.saveSettings.mockRejectedValueOnce(new Error('config directory is read-only'))
    const wrapper = mountView()
    await flushPromises()

    const inbound = wrapper.findAll('input[type="checkbox"]')[0]!
    const outbound = wrapper.findAll('input[type="checkbox"]')[1]!
    await inbound.setValue(true)
    await flushPromises()

    expect(wrapper.text()).toContain('config directory is read-only')
    // Nothing was written; left clicked, it showed voice-in as on.
    expect((inbound.element as HTMLInputElement).checked).toBe(false)

    // The other toggle saves fine. Its success clears the card's error, so the first
    // one must already be back to the truth.
    await outbound.setValue(true)
    await flushPromises()
    expect(api.saveSettings).toHaveBeenLastCalledWith({ voice_tts_enabled: true })
    expect((inbound.element as HTMLInputElement).checked).toBe(false)
    expect((outbound.element as HTMLInputElement).checked).toBe(true)
    wrapper.unmount()
  })

  it('does not offer the controls until the settings have loaded', async () => {
    const answer = deferred<typeof loaded>()
    api.settings.mockImplementation(() => answer.promise)
    const wrapper = mountView()

    expect((wrapper.findAll('input[type="checkbox"]')[0]!.element as HTMLInputElement).disabled).toBe(true)

    answer.resolve(loaded)
    await flushPromises()

    expect((wrapper.findAll('input[type="checkbox"]')[0]!.element as HTMLInputElement).disabled).toBe(false)
    wrapper.unmount()
  })

  it("one card's save does not re-enable another card's button", async () => {
    vi.useFakeTimers()
    const language = deferred<{ restart_required: boolean }>()
    const voice = deferred<{ restart_required: boolean }>()
    api.saveSettings
      .mockImplementationOnce(() => language.promise)
      .mockImplementationOnce(() => voice.promise)
    const wrapper = mountView()
    await flushPromises()
    const inbound = wrapper.findAll('input[type="checkbox"]')[0]!
    // The two cards' Save buttons in page order; their text changes while busy.
    const saveButtons = () =>
      wrapper.findAll('button').filter((b) => [t('settings.save'), t('settings.saving')].includes(b.text()))
    const languageSave = () => saveButtons()[0]!

    // Pick another reply language — the second select; the first is the panel's own
    // language switch — so the language card's Save becomes clickable.
    await wrapper.findAll('select')[1]!.setValue('en-US')
    expect(languageSave().attributes('disabled')).toBeUndefined()
    await languageSave().trigger('click')
    expect(languageSave().attributes('disabled')).toBeDefined()

    // Then toggle voice while the language save is still running.
    await inbound.setValue(true)

    // With one shared "busy" name, the language button came back at this point.
    expect(languageSave().attributes('disabled')).toBeDefined()
    expect((inbound.element as HTMLInputElement).disabled).toBe(true)

    language.resolve({ restart_required: true })
    await flushPromises()

    expect(languageSave().attributes('disabled')).toBeUndefined()
    // And the language request's completion re-enabled the voice controls here.
    expect((inbound.element as HTMLInputElement).disabled).toBe(true)

    voice.resolve({ restart_required: true })
    await flushPromises()
    expect((inbound.element as HTMLInputElement).disabled).toBe(false)
    wrapper.unmount()
  })
})
