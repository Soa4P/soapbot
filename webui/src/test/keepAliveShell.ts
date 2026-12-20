import { mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h, KeepAlive, nextTick, ref, type Component } from 'vue'

/**
 * Mounts a page the way ``AppShell`` does — inside ``<KeepAlive>`` — and can take the
 * user away from it and back without remounting it. For specs only; nothing in the app
 * imports this file.
 *
 * It exists because "leaving a page" is not one thing under KeepAlive: ``unmounted`` does
 * not fire, ``deactivated`` does, and whatever a page teleported into ``document.body``
 * is not moved along with it. A spec that mounts a view with a plain ``mount()`` cannot
 * see any of the bugs that follow from that.
 */
const mounted: VueWrapper[] = []

export function mountKept(page: Component) {
  const shown = ref(true)
  const Shell = defineComponent({
    setup: () => () => h(KeepAlive, null, shown.value ? [h(page)] : []),
  })
  const wrapper = mount(Shell, { attachTo: document.body })
  mounted.push(wrapper)
  return {
    wrapper,
    /** The user navigates to another page: this one is deactivated, not unmounted. */
    async leave(): Promise<void> {
      shown.value = false
      await nextTick()
    },
    /** And comes back: the same instance is re-activated. */
    async enter(): Promise<void> {
      shown.value = true
      await nextTick()
    },
    /**
     * Unmounts the shell — KeepAlive and the cached page with it — for specs that go on
     * to assert what the page does *after* unmount. Other specs can just leave it to
     * `unmountKept`.
     */
    unmount(): void {
      const at = mounted.indexOf(wrapper)
      if (at >= 0) mounted.splice(at, 1)
      wrapper.unmount()
    },
  }
}

/** Unmounts every shell this spec file has not unmounted itself; call from `afterEach`. */
export function unmountKept(): void {
  for (const wrapper of mounted.splice(0)) wrapper.unmount()
}
