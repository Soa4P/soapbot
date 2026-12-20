<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'

import { api, ApiError } from '@/api/client'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import { t } from '@/i18n'
import { datetime, money, num, untilFuture } from '@/lib/format'
import { usePolling } from '@/lib/polling'
import { useAsync } from '@/lib/useAsync'

type Decision = { id: number; kind: 'approve' | 'deny'; sessionKey: string }

const status = ref('')
const budget = useAsync(() => api.budget({ status: status.value, limit: 200 }))
// Separate fetch: the token cap exists whether or not the money ledger is enabled,
// and a failure to read one must not blank the other.
const usage = useAsync(() => api.llmUsage())

watch(status, () => void budget.reload())

const enabled = computed(() => Boolean(budget.data.value?.enabled))
const policy = computed<any>(() => budget.data.value?.policy ?? {})
const requests = computed<any[]>(() => budget.data.value?.requests ?? [])
const tokens = computed<any>(() => usage.data.value ?? {})
const tokensEnabled = computed(() => Boolean(tokens.value.enabled))

const totals = computed(() => {
  let pending = 0
  let approved = 0
  for (const row of requests.value) {
    if (row.status === 'pending' || row.status === 'reserved') pending += row.amount_minor
    if (row.status === 'approved') approved += row.amount_minor
  }
  return { pending, approved }
})

/**
 * Labels are resolved inside a computed, not in a module-level array.
 *
 * A plain `const statuses = [{ label: t('...') }]` is evaluated once at import, so the
 * dropdown would keep the language it happened to load in while the rest of the page
 * switched. The bug is invisible in a screenshot and obvious to the person who flips
 * the switch, which is the wrong way round.
 */
const statuses = computed(() => [
  { value: '', label: t('common.all') },
  { value: 'pending', label: t('budget.status.pending') },
  { value: 'approved', label: t('budget.status.approved') },
  { value: 'denied', label: t('budget.status.denied') },
  { value: 'expired', label: t('budget.status.expired') },
  { value: 'cancelled', label: t('budget.status.cancelled') },
])

function statusLabel(value: string): string {
  return statuses.value.find((s) => s.value === value)?.label ?? value
}

function statusClass(value: string): string {
  if (value === 'pending' || value === 'reserved') return 'lamp'
  if (value === 'approved') return 'ok'
  if (value === 'denied') return 'bad'
  return ''
}

function canDecide(row: any): boolean {
  return row.status === 'pending' || row.status === 'reserved'
}

const pendingDecision = ref<Decision | null>(null)
const decisionBusy = ref(false)
const decisionError = ref('')

const decisionDialog = computed(() => {
  const decision = pendingDecision.value
  return {
    open: decision !== null,
    title: decision?.kind === 'approve'
      ? t('budget.confirmApproveTitle')
      : t('budget.confirmDenyTitle'),
    detail: decision ? t('budget.confirmDetail', { id: decision.id }) : '',
  }
})

// Cross-class tool combinations wait only a bounded time (default 30s), so this
// panel polls instead of relying on the global refresh button. Through `usePolling`:
// a hidden tab skips the tick, and a page deactivated by KeepAlive does not poll at
// all — this used to be a bare `setInterval` cleared only on unmount, which under
// KeepAlive never came, so the request kept firing every two seconds for as long as
// the panel stayed open, from every tab.
const toolApprovals = ref<any[]>([])
const toolUnavailable = ref(false)
const toolError = ref('')
const toolBusy = ref(false)

async function loadToolApprovals(): Promise<void> {
  try {
    const data = await api.toolApprovals()
    toolApprovals.value = Array.isArray(data?.requests) ? data.requests : []
    toolUnavailable.value = false
    toolError.value = ''
  } catch (err) {
    if (err instanceof ApiError && err.status === 503) {
      toolApprovals.value = []
      toolUnavailable.value = true
      toolError.value = ''
      return
    }
    toolError.value = err instanceof Error ? err.message : String(err)
  }
}

async function decideTool(row: any, kind: 'approve' | 'deny'): Promise<void> {
  if (toolBusy.value) return
  toolBusy.value = true
  toolError.value = ''
  try {
    if (kind === 'approve') {
      await api.approveTool(row.id)
    } else {
      await api.denyTool(row.id)
    }
    await loadToolApprovals()
  } catch (err) {
    toolError.value = err instanceof Error ? err.message : String(err)
  } finally {
    toolBusy.value = false
  }
}

onMounted(() => void loadToolApprovals())
usePolling(loadToolApprovals, 2000)

function askDecision(row: any, kind: 'approve' | 'deny'): void {
  decisionError.value = ''
  pendingDecision.value = { id: row.id, kind, sessionKey: row.session_key }
}

async function confirmDecision(): Promise<void> {
  const decision = pendingDecision.value
  if (!decision || decisionBusy.value) return
  decisionBusy.value = true
  decisionError.value = ''
  try {
    if (decision.kind === 'approve') {
      await api.approveBudget(decision.id, decision.sessionKey)
    } else {
      await api.denyBudget(decision.id, decision.sessionKey)
    }
    pendingDecision.value = null
    await budget.reload()
  } catch (err) {
    decisionError.value = err instanceof Error ? err.message : String(err)
  } finally {
    decisionBusy.value = false
  }
}
</script>

<template>
  <!-- The env var is lifted onto its own line rather than left mid-sentence. It is the
       one thing the operator has to act on, and a value buried in prose is scrolled
       past; it also lets the sentence itself stay one translatable unit. -->
  <div v-if="!enabled" class="warn-banner">
    <strong>{{ t('budget.disabledTitle') }}</strong>
    <div class="mono" style="margin: 4px 0">SOAPBOT_ENABLE_BUDGET=true</div>
    {{ t('budget.disabledHint') }}
  </div>

  <div class="grid cols-4">
    <div class="readout">
      <span class="readout__label">{{ t('budget.cap.period') }}</span>
      <span class="readout__value">{{ money(policy.period_cap_minor, policy.currency) }}</span>
    </div>
    <div class="readout">
      <span class="readout__label">{{ t('budget.cap.request') }}</span>
      <span class="readout__value">{{ money(policy.per_request_cap_minor, policy.currency) }}</span>
    </div>
    <div class="readout">
      <span class="readout__label">{{ t('budget.pendingInList') }}</span>
      <span class="readout__value" style="color: var(--brand)">
        {{ money(totals.pending, policy.currency) }}
      </span>
    </div>
    <div class="readout">
      <span class="readout__label">{{ t('budget.approvedInList') }}</span>
      <span class="readout__value">{{ money(totals.approved, policy.currency) }}</span>
    </div>
  </div>

  <!-- Model token cap: shown only when the operator set one. It is deployment-wide and
       persisted, so the number is "today", not "this conversation" — the per-session
       ceiling is a different, in-memory limit that has no dashboard. -->
  <section v-if="tokensEnabled" class="panel">
    <div class="panel__head">
      <h2>{{ t('budget.tokensTitle') }}</h2>
      <span class="tag">{{ num(tokens.limit) }}</span>
    </div>
    <div class="panel__body">
      <div class="grid cols-3">
        <div class="readout">
          <span class="readout__label">{{ t('budget.tokensUsed') }}</span>
          <span class="readout__value">{{ num(tokens.used) }}</span>
        </div>
        <div class="readout">
          <span class="readout__label">{{ t('budget.tokensRemaining') }}</span>
          <span class="readout__value" style="color: var(--brand)">{{ num(tokens.remaining) }}</span>
        </div>
        <div class="readout">
          <span class="readout__label">{{ t('budget.tokensDay') }}</span>
          <span class="readout__value mono">{{ tokens.date }}</span>
        </div>
      </div>
      <p class="hint">{{ t('budget.tokensHint') }}</p>
    </div>
  </section>

  <section class="panel">
    <div class="panel__head">
      <h2>{{ t('toolApproval.title') }}</h2>
      <span class="tag">{{ toolApprovals.length }}</span>
    </div>
    <div class="panel__body">
      <p v-if="toolUnavailable" class="hint">{{ t('toolApproval.unavailable') }}</p>
      <div v-else-if="toolApprovals.length" class="scroll">
        <table class="data" :aria-label="t('toolApproval.title')">
          <thead>
            <tr>
              <th scope="col" class="num">#</th>
              <th scope="col">{{ t('toolApproval.tool') }}</th>
              <th scope="col">{{ t('toolApproval.classes') }}</th>
              <th scope="col">{{ t('budget.requester') }}</th>
              <th scope="col">{{ t('toolApproval.session') }}</th>
              <th scope="col">{{ t('toolApproval.expires') }}</th>
              <th scope="col">{{ t('budget.action') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in toolApprovals" :key="row.id">
              <td class="num">{{ row.id }}</td>
              <td class="key">{{ row.tool }}</td>
              <td class="key">{{ row.prior_class }} → {{ row.tool_class }}</td>
              <td>{{ row.requester_name || row.requester_id || '—' }}</td>
              <td style="max-width: 200px">{{ row.session_key }}</td>
              <td style="white-space: nowrap">{{ datetime(row.expires_at) }}</td>
              <td>
                <div class="strip">
                  <button class="btn" :disabled="toolBusy" @click="decideTool(row, 'approve')">
                    {{ t('toolApproval.approve') }}
                  </button>
                  <button class="btn ghost" :disabled="toolBusy" @click="decideTool(row, 'deny')">
                    {{ t('toolApproval.deny') }}
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="hint">{{ t('toolApproval.empty') }}</p>
      <p class="hint">{{ t('toolApproval.hint') }}</p>
    </div>
  </section>

  <section class="panel">
    <div class="panel__head">
      <h2>{{ t('budget.requests') }}</h2>
      <span class="tag">{{ requests.length }}</span>
      <span class="strip__spacer" />
      <select v-model="status" class="field" style="width: 150px" :aria-label="t('common.filterByStatus')">
        <option v-for="item in statuses" :key="item.value" :value="item.value">
          {{ item.label }}
        </option>
      </select>
    </div>
    <div class="panel__body flush">
      <div class="scroll">
        <table v-if="requests.length" class="data"><caption class="visually-hidden">{{ t('budget.requests') }}</caption>
          <thead>
            <tr>
              <th scope="col" class="num">#</th>
              <th scope="col" class="num">{{ t('budget.amount') }}</th>
              <th scope="col">{{ t('budget.purpose') }}</th>
              <th scope="col">{{ t('budget.requester') }}</th>
              <th scope="col">{{ t('common.session') }}</th>
              <th scope="col">{{ t('common.status') }}</th>
              <th scope="col">{{ t('budget.created') }}</th>
              <th scope="col">{{ t('budget.decided') }}</th>
              <th scope="col">{{ t('budget.note') }}</th>
              <th scope="col">{{ t('budget.action') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in requests" :key="row.id">
              <td class="num">{{ row.id }}</td>
              <td class="num" style="color: var(--ink)">
                {{ money(row.amount_minor, row.currency) }}
              </td>
              <td class="key" style="max-width: 220px">{{ row.purpose || t('budget.blankPurpose') }}</td>
              <td>{{ row.requester_name || row.requester_id || '—' }}</td>
              <td style="max-width: 200px">{{ row.session_key }}</td>
              <td>
                <span class="tag" :class="statusClass(row.status)">{{ statusLabel(row.status) }}</span>
              </td>
              <td style="white-space: nowrap">{{ datetime(row.created_at) }}</td>
              <td style="white-space: nowrap">
                <template v-if="row.decided_at">
                  {{ datetime(row.decided_at) }}
                  <span class="faint">/ {{ row.decided_by || '—' }}</span>
                </template>
                <span v-else class="faint">{{ t('budget.expiresIn', { when: untilFuture(row.expires_at) }) }}</span>
              </td>
              <td style="max-width: 220px">{{ row.decision_note || '—' }}</td>
              <td>
                <div v-if="canDecide(row)" class="strip">
                  <button class="btn" :disabled="decisionBusy" @click="askDecision(row, 'approve')">
                    {{ t('budget.approve') }}
                  </button>
                  <button class="btn ghost" :disabled="decisionBusy" @click="askDecision(row, 'deny')">
                    {{ t('budget.deny') }}
                  </button>
                </div>
                <span v-else class="faint">—</span>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-else class="empty">
          {{ enabled ? t('budget.emptyFiltered') : t('budget.emptyDisabled') }}
        </div>
      </div>
    </div>
  </section>

  <section class="panel">
    <div class="panel__head">
      <h2>{{ t('budget.policy') }}</h2>
    </div>
    <div class="panel__body">
      <table class="data" :aria-label="t('budget.policy')">
        <tbody>
          <tr>
            <th scope="row">{{ t('budget.currency') }}</th>
            <td class="key">{{ policy.currency || '—' }}</td>
          </tr>
          <tr>
            <th scope="row">{{ t('budget.period') }}</th>
            <td class="key">
              {{ policy.period || '—' }}{{ t('budget.periodCurrent', { key: policy.period_key || '—' }) }}
            </td>
          </tr>
          <tr>
            <th scope="row">{{ t('budget.ttl') }}</th>
            <td class="key">{{ t('common.seconds', { n: num(policy.request_ttl_seconds) }) }}</td>
          </tr>
          <tr v-if="enabled">
            <th scope="row">{{ t('budget.distinctApprover') }}</th>
            <td class="key">
              {{ policy.require_distinct_approver === false
                ? t('budget.distinctApproverOff')
                : t('budget.distinctApproverOn') }}
            </td>
          </tr>
        </tbody>
      </table>
      <p class="hint" style="margin: 12px 0 0">
        {{ t('budget.note.money') }}
        {{ t('budget.note.approveLead') }}
        <span class="mono">APPROVE_PAYMENT</span>{{ t('budget.note.approveTail') }}
      </p>
    </div>
  </section>

  <div v-if="budget.error.value" class="error-banner">{{ budget.error.value }}</div>
  <div v-if="decisionError" class="error-banner">{{ decisionError }}</div>
  <div v-if="toolError" class="error-banner">{{ toolError }}</div>

  <ConfirmDialog
    :open="decisionDialog.open"
    :title="decisionDialog.title"
    :detail="decisionDialog.detail"
    :tone="pendingDecision?.kind === 'approve' ? 'danger' : 'default'"
    :irreversible="true"
    :busy="decisionBusy"
    @confirm="confirmDecision"
    @cancel="pendingDecision = null"
  />
</template>
