/**
 * The plugin page's confirm dialog for "revoke approval" and "delete files".
 *
 * Both actions fail for reasons worth reading — a read-only data directory, a plugin
 * that is still exporting a command. The dialog used to close as soon as the request
 * settled either way, because the functions it called caught their own errors and
 * reported them to a banner at the top of the page. So a failed delete looked finished:
 * the dialog went away and the plugin was still listed.
 */
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  plugins: vi.fn(),
  pluginTasks: vi.fn(),
  revokePlugin: vi.fn(),
  deletePlugin: vi.fn(),
}))

vi.mock('@/api/client', async (importOriginal) => ({ ...(await importOriginal<typeof import('@/api/client')>()), api }))

import { t } from '@/i18n'

import PluginsView from './PluginsView.vue'

function mountView() {
  return mount(PluginsView, { global: { stubs: { CommunityPlugins: true } }, attachTo: document.body })
}

function button(wrapper: ReturnType<typeof mountView>, text: string) {
  const found = wrapper.findAll('button').find((b) => b.text() === text)
  if (!found) throw new Error(`button "${text}" not rendered`)
  return found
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

describe('PluginsView confirm dialog', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    api.plugins.mockResolvedValue({
      installed: [
        {
          name: 'demo',
          version: '1.0.0',
          channel: 'official',
          trust: 'trusted',
          capabilities: ['http'],
          pending: [],
          granted: ['http'],
          approved: true,
          loaded: false,
        },
      ],
    })
    api.pluginTasks.mockResolvedValue({ tasks: [] })
  })

  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('stays open, with the reason, when the action fails', async () => {
    api.revokePlugin.mockRejectedValue(new Error('data directory is read-only'))
    const wrapper = mountView()
    await flushPromises()

    await button(wrapper, t('plugins.revoke')).trigger('click')
    await flushPromises()
    expect(dialog()).not.toBeNull()
    dialogButton(t('common.confirm')).click()
    await flushPromises()

    expect(api.revokePlugin).toHaveBeenCalledWith('demo')
    expect(dialog()).not.toBeNull()
    expect(dialog()?.textContent).toContain('data directory is read-only')
    wrapper.unmount()
  })

  it('closes once the action has succeeded', async () => {
    api.deletePlugin.mockResolvedValue({ ok: true })
    const wrapper = mountView()
    await flushPromises()

    await button(wrapper, t('common.delete')).trigger('click')
    await flushPromises()
    dialogButton(t('common.confirm')).click()
    await flushPromises()

    expect(api.deletePlugin).toHaveBeenCalledWith('demo')
    expect(dialog()).toBeNull()
    wrapper.unmount()
  })
})
