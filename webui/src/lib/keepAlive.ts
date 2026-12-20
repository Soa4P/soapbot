import { onActivated } from 'vue'

/**
 * Run when a page is *returned to* — not on its first mount.
 *
 * Every panel page lives inside ``<KeepAlive>`` (``AppShell``), and Vue fires
 * ``activated`` right after ``mounted`` as well as on every return. A view that loads
 * in ``onMounted`` and refreshes in ``onActivated`` therefore asks for the same data
 * twice during its first paint; this keeps the second hook for real returns only.
 *
 * A view mounted outside ``KeepAlive`` never fires ``activated`` and never runs the
 * hook, which is also right: there is no page to return to.
 */
export function onReactivated(hook: () => void): void {
  let entered = false
  onActivated(() => {
    if (!entered) {
      entered = true
      return
    }
    hook()
  })
}
