/**
 * Overlays under KeepAlive.
 *
 * `ConfirmDialog` and the stage sandbox are teleported into `document.body`. KeepAlive
 * deactivates a page by moving its own DOM aside, and what was teleported out of it is
 * not part of that DOM: an open dialog stayed on top of whichever page came next — a
 * page the operator had already left — with its Confirm still wired to the old page's
 * action. Browser Back/Forward and a keyboard-reached link in the rail both reach this.
 *
 * The sandbox's arrow keys are pinned here too: they went through the drop handler,
 * which acts on what a drag is holding, so they did nothing — or moved an earlier stage
 * that a drag let go off-target had left "held".
 */
import { flushPromises, mount } from '@vue/test-utils'
import { h } from 'vue'
import { afterEach, describe, expect, it } from 'vitest'

import { mountKept, unmountKept } from '@/test/keepAliveShell'

import ConfirmDialog from './ConfirmDialog.vue'
import StageGraph from './StageGraph.vue'

function overlay(): Element | null {
  return document.querySelector('.overlay')
}

afterEach(() => {
  document.body.innerHTML = ''
})

describe('ConfirmDialog under KeepAlive', () => {
  afterEach(unmountKept)

  it('is taken off screen when its page is deactivated', async () => {
    const page = {
      setup: () => () =>
        h(ConfirmDialog, { open: true, title: 'Delete this?', detail: 'It cannot be undone.' }),
    }
    const shell = mountKept(page)
    await flushPromises()
    expect(overlay()).not.toBeNull()

    await shell.leave()
    await flushPromises()

    expect(overlay()).toBeNull()
  })

  it('cancels, so the page that owns it knows the dialog is gone', async () => {
    let cancels = 0
    const page = {
      setup: () => () =>
        h(ConfirmDialog, {
          open: true,
          title: 'Delete this?',
          detail: 'It cannot be undone.',
          onCancel: () => {
            cancels += 1
          },
        }),
    }
    const shell = mountKept(page)
    await flushPromises()

    await shell.leave()
    await flushPromises()

    // Leaving removes what is on screen; the page's own "a dialog is open" state is
    // reset through the same path as the Cancel button, or it would reopen on return.
    expect(cancels).toBe(1)
  })
})

describe('StageGraph sandbox', () => {
  const stages = [
    { name: 'sanitize', label: 'Sanitise', order: 0 },
    { name: 'injection_screen', label: 'Injection screen', order: 1 },
    { name: 'reply', label: 'Reply', order: 2 },
  ]

  function sandboxStages(): string[] {
    return [...document.querySelectorAll('.chain--compact .node__name')].map(
      (node) => node.textContent?.trim() ?? '',
    )
  }

  function sandboxRows(): HTMLElement[] {
    return [...document.querySelectorAll<HTMLElement>('.chain--compact .node')]
  }

  const key = (target: HTMLElement, name: string) =>
    target.dispatchEvent(new KeyboardEvent('keydown', { key: name, bubbles: true }))

  afterEach(unmountKept)

  it('closes when its page is deactivated', async () => {
    const page = { setup: () => () => h(StageGraph, { stages }) }
    const shell = mountKept(page)
    await flushPromises()
    await shell.wrapper.findAll('button')[0]!.trigger('click')
    await flushPromises()
    expect(overlay()).not.toBeNull()

    await shell.leave()
    await flushPromises()

    expect(overlay()).toBeNull()
  })

  it('moves the focused stage with the arrow keys', async () => {
    const wrapper = mount(StageGraph, { props: { stages }, attachTo: document.body })
    try {
      await wrapper.findAll('button')[0]!.trigger('click')
      await flushPromises()
      expect(sandboxStages()).toEqual(['sanitize', 'injection_screen', 'reply'])

      key(sandboxRows()[2]!, 'ArrowUp')
      await flushPromises()
      expect(sandboxStages()).toEqual(['sanitize', 'reply', 'injection_screen'])

      key(sandboxRows()[1]!, 'ArrowDown')
      await flushPromises()
      expect(sandboxStages()).toEqual(['sanitize', 'injection_screen', 'reply'])
    } finally {
      wrapper.unmount()
    }
  })

  it('does not act on a drag that was let go off-target', async () => {
    const wrapper = mount(StageGraph, { props: { stages }, attachTo: document.body })
    try {
      await wrapper.findAll('button')[0]!.trigger('click')
      await flushPromises()

      // Pick the first stage up and let go of it outside any row. A later drop on
      // another row, and the arrow keys on any row, must move nothing but their own.
      const first = sandboxRows()[0]!
      first.dispatchEvent(new Event('dragstart', { bubbles: true }))
      first.dispatchEvent(new Event('dragend', { bubbles: true }))
      sandboxRows()[2]!.dispatchEvent(new Event('drop', { bubbles: true }))
      key(sandboxRows()[2]!, 'ArrowDown')
      await flushPromises()

      expect(sandboxStages()).toEqual(['sanitize', 'injection_screen', 'reply'])
    } finally {
      wrapper.unmount()
    }
  })
})
