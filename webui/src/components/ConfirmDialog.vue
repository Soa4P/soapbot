<script setup lang="ts">
import { computed, onActivated, onDeactivated, ref, watch } from 'vue'

import { t } from '@/i18n'
import { useFocusTrap } from '@/lib/useFocusTrap'

/**
 * Confirmation for an action that changes state.
 *
 * The `tone` prop exists because "delete this plugin" and "revoke approval" need
 * different words. A single generic "Are you sure?" trains people to click through
 * it; naming what is lost — and whether it can be undone — is the only thing that
 * makes a confirmation dialog worth the interruption.
 */
const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    /** Consequence in plain language. Say what is destroyed, not "this action". */
    detail: string
    confirmLabel?: string
    cancelLabel?: string
    tone?: 'default' | 'danger'
    /** True when the action cannot be undone; rendered as a separate warning line. */
    irreversible?: boolean
    busy?: boolean
    /**
     * Why the confirmed action did not happen.
     *
     * A dialog that closes before it knows the outcome makes a failed delete look
     * finished. Callers keep it open on failure and pass the reason here, because the
     * page's own error banner sits behind the overlay while the dialog is up.
     */
    error?: string
  }>(),
  {
    confirmLabel: '',
    cancelLabel: '',
    tone: 'default',
    irreversible: false,
    busy: false,
    error: '',
  },
)

const emit = defineEmits<{ confirm: []; cancel: [] }>()

// Empty default, resolved at render time. A literal default is evaluated once when the
// component definition is created, so it would keep the language the module happened to
// load in — the same trap as a module-level label array.
const cancelText = computed(() => props.cancelLabel || t('common.cancel'))
const confirmText = computed(() => props.confirmLabel || t('common.confirm'))

const panel = ref<HTMLElement | null>(null)
// The cancel button used to carry a `ref="confirmBtn"` nothing read: the trap focuses
// the first focusable inside the panel, which *is* cancel. Removed rather than kept
// "for later" — a misnamed dead ref is how the next reader gets it wrong.
const isOpen = ref(false)

// `open` is mirrored into a local ref so the trap can watch one reactive source and
// so that Esc can be refused without mutating a prop.
//
// This has to be a *watch*, not a one-time assignment. The dialog is mounted with
// `open=false` and every caller flips the prop later, so the old
// `isOpen.value = props.open` copied `false` once and never again: the focus trap
// never armed, Esc never reached `onEscape`, and focus stayed on the page behind an
// `aria-modal` dialog. `immediate` keeps the initial state correct for a dialog that
// is mounted already-open.
watch(
  () => props.open,
  (open) => {
    isOpen.value = open
  },
  { immediate: true },
)

/**
 * False while KeepAlive has the page that owns this dialog deactivated.
 *
 * The dialog lives in `document.body` (the Teleport below), and deactivating a page
 * moves only the page's own DOM aside: an open dialog stayed on top of whichever page
 * came next, still armed for the previous page's action, and still holding focus. So
 * the overlay and the trap are taken down here, whatever the owner does; and the owner
 * is told through the same `cancel` a click on Cancel produces, so its own "a dialog
 * is open" state is reset too.
 */
const pageShown = ref(true)
const trapping = computed(() => isOpen.value && pageShown.value)

useFocusTrap(panel, trapping, {
  // Cancel is the default target: pressing Enter on a destructive dialog should not
  // be the fastest path to deleting something.
  onEscape: () => emit('cancel'),
})

onDeactivated(() => {
  pageShown.value = false
  // A request already in flight is not cancelled by leaving the page: the owner keeps
  // its dialog open (and will show the failure in it), only the overlay goes away.
  if (isOpen.value && !props.busy) emit('cancel')
})

onActivated(() => {
  pageShown.value = true
})
</script>

<template>
  <Teleport to="body">
    <div v-if="open && pageShown" class="overlay" @click.self="emit('cancel')">
      <div
        ref="panel"
        class="dialog"
        role="alertdialog"
        aria-modal="true"
        :aria-labelledby="'cf-title'"
        :aria-describedby="'cf-detail'"
      >
        <div class="dialog__head">
          <h2 id="cf-title">{{ title }}</h2>
        </div>
        <div class="dialog__body">
          <p id="cf-detail" style="margin: 0">{{ detail }}</p>
          <p v-if="irreversible" class="warn-banner" style="margin: 0">
            {{ t('common.irreversible') }}
          </p>
          <p v-if="error" class="error-banner" role="alert" style="margin: 0">{{ error }}</p>
        </div>
        <div class="dialog__foot">
          <button class="btn ghost" type="button" :disabled="busy" @click="emit('cancel')">
            {{ cancelText }}
          </button>
          <button
            class="btn"
            :class="tone === 'danger' ? 'danger' : 'lamp'"
            type="button"
            :disabled="busy"
            @click="emit('confirm')"
          >
            {{ busy ? t('common.working') : confirmText }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
