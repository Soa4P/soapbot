<script setup lang="ts">
import { computed, onActivated, onDeactivated, onUnmounted, ref, watch } from 'vue'

import { ApiError, api } from '@/api/client'
import EmptyState from '@/components/EmptyState.vue'
import {
  forgetRevokedBootstrap,
  rememberRevokedBootstrap,
  revokedBootstrap,
} from '@/lib/bootstrapNotice'
import { t } from '@/i18n'
import { datetime, num } from '@/lib/format'
import { usePolling } from '@/lib/polling'
import { useAsync } from '@/lib/useAsync'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()

const kind = ref('')

/**
 * How much of the audit ring this page asks for.
 *
 * The endpoint caps at 1000 (`Query(1000)`), and the ring itself is bounded, so this is
 * a window rather than a page-through. Growing it on demand keeps the first paint cheap
 * on a busy deployment while still letting an operator widen the view during triage —
 * the alternative was a fixed 300 that silently hid the events they were looking for.
 */
const AUDIT_STEP = 300
const AUDIT_MAX = 1000
const auditLimit = ref(AUDIT_STEP)
const audit = useAsync(() => api.audit(auditLimit.value, kind.value))
/**
 * The audit stream is ADMIN + credential; loopback is MEMBER. 401/403 here is an
 * arrangement ("this session cannot read it"), not a failure, and gets its own card.
 */
const auditNeedsCredential = computed(
  () => audit.errorStatus.value === 401 || audit.errorStatus.value === 403,
)
const access = useAsync(() => api.access())
// Approved definitions vs. what the runtime is actually observing. Read-only: this
// page reports drift, it does not decide whether a change is acceptable.
const integrity = useAsync(() => api.integrity())
const integrityServers = computed<any[]>(() => integrity.data.value?.mcp ?? [])
const pluginVerdicts = computed(
  () =>
    Object.entries(integrity.data.value?.plugins ?? {}) as [
      string,
      { ok: boolean; reason: string },
    ][],
)

const canLoadMoreAudit = computed(() => auditLimit.value < AUDIT_MAX)

function loadMoreAudit(): void {
  auditLimit.value = Math.min(auditLimit.value + AUDIT_STEP, AUDIT_MAX)
}

// --- screen safety: kill switch + operation ring -----------------------------
// Owner + token credential on the server; the buttons only render for a panel
// owner. The ring polls every 5s while the page is on screen — the operator should
// see what the bot did on the dedicated machine without refreshing by hand.
// `usePolling` skips a hidden tab and stops while KeepAlive has this page
// deactivated. This used to be an interval created in setup and cleared only on
// unmount, which under KeepAlive never comes: the request kept firing every five
// seconds for as long as the panel stayed open.
const screenOps = useAsync(() => api.screenOps(100))
usePolling(() => void screenOps.reload(), 5_000)
const screenKillBusy = ref(false)
const screenNote = ref('')
const screenError = ref('')
const screenKilled = computed(() => screenOps.data.value?.killed ?? false)
const screenKill = computed(() => screenOps.data.value?.kill ?? null)
const screenOpsRows = computed(() => screenOps.data.value?.ops ?? [])

// --- control hold (phase 2: keyboard/mouse injection) -------------------------
// Same poll feeds it: /ops carries the hold so one request covers the whole card.
// Engaging is owner + token on the server, like the kill switch; the window is
// in-memory, so a restart drops it regardless of what the panel shows.
const screenHold = computed(() => screenOps.data.value?.hold ?? null)
const holdMinutes = ref(15)
const holdBusy = ref(false)

async function engageHold(): Promise<void> {
  holdBusy.value = true
  screenNote.value = ''
  screenError.value = ''
  try {
    await api.screenHoldEngage(Math.max(1, Math.min(Number(holdMinutes.value) || 15, 60)))
    screenNote.value = t('security.screen.holdNote')
    await screenOps.reload()
  } catch (err) {
    screenError.value = err instanceof Error ? err.message : t('security.screen.error')
  } finally {
    holdBusy.value = false
  }
}

async function revokeHold(): Promise<void> {
  holdBusy.value = true
  screenNote.value = ''
  screenError.value = ''
  try {
    await api.screenHoldRevoke()
    screenNote.value = t('security.screen.holdRevokedNote')
    await screenOps.reload()
  } catch (err) {
    screenError.value = err instanceof Error ? err.message : t('security.screen.error')
  } finally {
    holdBusy.value = false
  }
}

async function engageScreenKill(): Promise<void> {
  const reason = window.prompt(t('security.screen.reasonPrompt'))
  if (!reason) return
  screenKillBusy.value = true
  screenNote.value = ''
  screenError.value = ''
  try {
    await api.screenKill(reason)
    screenNote.value = t('security.screen.killedNote')
    await screenOps.reload()
  } catch (err) {
    screenError.value = err instanceof Error ? err.message : t('security.screen.error')
  } finally {
    screenKillBusy.value = false
  }
}

async function reviveScreen(): Promise<void> {
  screenKillBusy.value = true
  screenNote.value = ''
  screenError.value = ''
  try {
    await api.screenRevive()
    screenNote.value = t('security.screen.revivedNote')
    await screenOps.reload()
  } catch (err) {
    screenError.value = err instanceof Error ? err.message : t('security.screen.error')
  } finally {
    screenKillBusy.value = false
  }
}

// ``useAsync`` already reloads on the global refresh signal; only the local filter and
// the requested window need their own trigger.
watch([kind, auditLimit], () => void audit.reload())

const events = computed<any[]>(() => [...(audit.data.value?.events ?? [])].reverse())

const counts = computed(() => {
  const list = audit.data.value?.events ?? []
  const deny = list.filter((e: any) => e.outcome === 'deny').length
  const block = list.filter((e: any) => e.outcome === 'block' || e.outcome === 'quarantine').length
  return { total: list.length, deny, block }
})

// Machine tokens from the audit record (`authz`, `injection`, `deny`, …). Deliberately
// left untranslated: these are the values an operator greps for in the log, and a
// translated copy would make the panel and the file disagree. `account` covers the
// lifecycle events — invite issued, membership granted, QQ bound, account disabled
// (S-AUTH-09) — which used to be logger lines only and therefore unfilterable here.
const kinds = [
  'authz',
  'injection',
  'memory',
  'command',
  'rate_limit',
  'plugin',
  'account',
  'login',
]

function outcomeClass(outcome: string): string {
  if (outcome === 'deny') return 'bad'
  if (outcome === 'block' || outcome === 'quarantine') return 'bad'
  return 'ok'
}

const floors = computed<any[]>(() => access.data.value?.permissions ?? [])
const roles = computed<any[]>(() => access.data.value?.roles ?? [])

// ----------------------------------------------------------------- 授权名单编辑
//
// The lists were read-only here while the real edit path was "ssh in, edit .env, restart".
// A panel that displays who holds power but cannot change it is a report, not a control.
//
// Draft-first: every edit lands in `draft`, and 保存 is the only thing that talks to the
// server — same read → review → write discipline the other config pages use.
const draft = ref<{ owners: string[]; admins: string[]; members: string[] }>({
  owners: [],
  admins: [],
  members: [],
})
const dirty = ref(false)
const addRole = ref<'owner' | 'admin' | 'member'>('admin')
const addId = ref('')
const authorityBusy = ref(false)
const authorityNote = ref('')
const authorityError = ref('')
//: The command the server says restarts *this* deployment. Rendered verbatim: a
//: hard-coded one named the wrong Windows task and made a successful save look broken.
const restartHint = ref('')

//: Saved lists only reach the running process after it restarts, and the panel reads
//: its own copy at startup. So the panel asks for a restart and then watches the
//: health endpoint; without this the operator sees the old list and concludes that
//: nothing was saved.
type RestartState = 'idle' | 'restarting' | 'done' | 'failed'
const restartState = ref<RestartState>('idle')
let restartAborted = false
/** Invalidates any poll loop started by an earlier save. */
let restartRun = 0
/** Wakes the sleep of whichever loop is currently between probes. */
let wakeRestartPoll: (() => void) | null = null
let restartBaseline = 0

function stopRestartPoll(): void {
  restartAborted = true
  restartRun += 1
  const wake = wakeRestartPoll
  wakeRestartPoll = null
  wake?.()
}

onUnmounted(stopRestartPoll)
// KeepAlive deactivation is "leaving the page" here, not unmount: a poll left behind
// would keep hitting /api/health for up to a minute for a page nobody is looking at.
onDeactivated(stopRestartPoll)
onActivated(() => {
  // Returning while the restart is still being watched resumes from the same baseline;
  // the old loop was cancelled on the way out.
  if (restartState.value !== 'restarting') return
  restartAborted = false
  const run = ++restartRun
  void waitForRestart(run, restartBaseline)
})

const HEALTH_TIMEOUT_MS = 3_000

async function probeHealth(): Promise<{ ok: boolean; uptime: number }> {
  // A half-open connection (proxy accepts TCP, never answers) used to pin the poll
  // loop forever: the 60 s deadline was only checked at the top of the while body,
  // which the pending fetch never returned to.
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), HEALTH_TIMEOUT_MS)
  try {
    const response = await fetch('/api/health', {
      cache: 'no-store',
      signal: controller.signal,
    })
    if (!response.ok) return { ok: false, uptime: 0 }
    const body = await response.json()
    return { ok: true, uptime: Number(body?.uptime_seconds) || 0 }
  } finally {
    clearTimeout(timer)
  }
}

async function waitForRestart(run: number, baselineUptime: number): Promise<void> {
  const deadline = Date.now() + 60_000
  let sawDown = false
  while (!restartAborted && run === restartRun && Date.now() < deadline) {
    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        wakeRestartPoll = null
        resolve()
      }, 2_000)
      wakeRestartPoll = () => {
        clearTimeout(timer)
        wakeRestartPoll = null
        resolve()
      }
    })
    if (restartAborted || run !== restartRun) return
    try {
      const probe = await probeHealth()
      if (!probe.ok) {
        sawDown = true
        continue
      }
      // A 200 from the OLD process is not a restart. `/api/health` is unauthenticated
      // and the old process keeps answering it happily, so polling for "healthy"
      // declared success even when `POST /api/system/restart` was refused outright —
      // the panel then showed the new list as effective while it was still only on
      // disk. A restarted process has a smaller uptime than the one that saved.
      const restarted =
        probe.uptime < baselineUptime - 0.5 || (sawDown && baselineUptime < 2)
      if (!restarted) continue
      if (restartAborted || run !== restartRun) return
      await access.reload()
      if (restartAborted || run !== restartRun) return
      // `useAsync.reload()` resolves even on failure and exposes the message on
      // `error`; without this check a 502 during startup still showed "已生效".
      restartState.value = access.error.value ? 'failed' : 'done'
      return
    } catch {
      sawDown = true // server is down mid-restart, keep polling
    }
  }
  if (!restartAborted && run === restartRun) restartState.value = 'failed'
}

function seedDraft(): void {
  draft.value = {
    owners: [...(access.data.value?.owners ?? [])],
    admins: [...(access.data.value?.admins ?? [])],
    members: [...(access.data.value?.members ?? [])],
  }
  dirty.value = false
}
watch(access.data, () => {
  if (!dirty.value) seedDraft()
})

/** The server refuses a write that would leave zero owners; catching it here too means the
 * button explains itself instead of the operator discovering the rule from a 400. */
const noOwnerLeft = computed(() => draft.value.owners.length === 0)

function addEntry(): boolean {
  const raw = addId.value.trim()
  if (!raw) return false
  // Digits-only pre-check so a paste with spaces/labels is normalised, but a non-number
  // is refused in place rather than stored and rejected by the server later.
  const id = String(raw).replace(/[＋+]/g, '').replace(/\D/g, '')
  if (!id) {
    authorityError.value = t('security.qqInvalid')
    return false
  }
  authorityError.value = ''
  // One account, one role. Permission resolution takes the highest rank, so adding the
  // same number to a second list changes nothing except to make the page lie: it would
  // show "member" for someone the runtime still treats as owner, and removing them from
  // that list would appear to do nothing.
  const other = (['owner', 'admin', 'member'] as const).find(
    (role) => role !== addRole.value && draft.value[roleKey[role]].includes(id),
  )
  if (other) {
    authorityError.value = t('security.roleConflictAdd', {
      id,
      role: other,
    })
    return false
  }
  const list = draft.value[roleKey[addRole.value]]
  if (!list.includes(id)) list.push(id)
  addId.value = ''
  dirty.value = true
  return true
}

/** Every QQ that appears in more than one list, with the roles it holds. */
const conflicts = computed(() => {
  const seen = new Map<string, string[]>()
  const add = (qq: string, role: string) => {
    seen.set(qq, [...(seen.get(qq) ?? []), role])
  }
  draft.value.owners.forEach((qq) => add(qq, 'owner'))
  draft.value.admins.forEach((qq) => add(qq, 'admin'))
  draft.value.members.forEach((qq) => add(qq, 'member'))
  return [...seen.entries()].filter(([, roles]) => roles.length > 1)
})

/** Role names are singular; the list keys (and the API fields) are plural. */
const roleKey = {
  owner: 'owners',
  admin: 'admins',
  member: 'members',
} as const

function removeEntry(role: 'owner' | 'admin' | 'member', id: string): void {
  const key = roleKey[role]
  draft.value[key] = draft.value[key].filter((x) => x !== id)
  dirty.value = true
}

async function saveAuthority(): Promise<void> {
  // A second click while a restart is in flight starts a second poll loop sharing the
  // same state ref; the older loop then overwrites `done` with `failed` on timeout.
  if (authorityBusy.value || restartState.value === 'restarting') return
  // A number typed into the box but never "added" is exactly the state an operator
  // believes is saved. Commit it first; leaving the button disabled with no message
  // is what made the page look broken.
  if (addId.value.trim()) addEntry()
  if (!dirty.value && !noOwnerLeft.value && !conflicts.value.length) {
    authorityNote.value = t('security.nothingToSave')
    return
  }
  if (noOwnerLeft.value) {
    authorityError.value = t('security.lastOwnerGuard')
    return
  }
  if (conflicts.value.length) {
    // The server refuses this too; saying it here means the person sees which number
    // and which roles before a failed round trip.
    authorityError.value = t('security.roleConflictSave', {
      detail: conflicts.value.map(([qq, roles]) => `${qq}(${roles.join('/')})`).join(', '),
    })
    return
  }
  authorityBusy.value = true
  authorityError.value = ''
  try {
    // Read the old process's uptime BEFORE asking it to restart. It is the only
    // evidence the poll loop has that a healthy 200 came from a new process.
    let baselineUptime = 0
    try {
      baselineUptime = (await probeHealth()).uptime
    } catch {
      // fallback: health already unreachable means `sawDown` in the poll loop will be
      // the restart signal instead of the uptime comparison.
    }

    const body = await api.writeAuthority({
      owners: draft.value.owners,
      admins: draft.value.admins,
      members: draft.value.members,
    })
    draft.value = { owners: body.owners, admins: body.admins, members: body.members }
    dirty.value = false
    authorityNote.value = t('security.authoritySaved')
    restartHint.value = String(body.restart_hint || '')
    restartState.value = 'restarting'
    restartAborted = false
    restartBaseline = baselineUptime
    const run = ++restartRun
    try {
      await api.restartService()
    } catch (err) {
      if (err instanceof ApiError && err.status >= 400) {
        // A 401/403/409 is a refusal, not a race: the process never intended to
        // leave. Silently treating it like a dropped connection and polling health
        // would report a restart that cannot happen.
        restartState.value = 'failed'
        authorityError.value = err.message
        return
      }
      // status 0 is a transport failure — the process may have exited before the
      // response landed, which is the expected success path. Let the poll decide.
    }
    void waitForRestart(run, baselineUptime)
  } catch (error) {
    authorityError.value = (error as Error).message
    // Clear a stale "已生效"/"重启失败" banner from a previous attempt; otherwise it
    // sits directly above this error and contradicts it.
    restartState.value = 'idle'
    restartHint.value = ''
  } finally {
    authorityBusy.value = false
  }
}

// ------------------------------------------------------------------ 令牌生命周期
//
// A signed token used to be valid for its whole ttl whatever happened to it. This panel
// is the operator's only way to see that a credential *was* killed, and to kill all of
// them when a device is lost — without rotating the signing secret, which logs everyone
// out and therefore never gets used.
const revocations = useAsync(() => api.revocations())
const tokenBusy = ref(false)
const tokenNote = ref('')
const tokenError = ref('')
// The recovery credential the server mints while revoking. Shown once, in this panel:
// the operator is logged out by the same request, so this is the only place it can
// appear without a round trip to the server (S-FE-03).
// Module-scoped: answering revoke-all starts an identity epoch that unmounts this
// view before the answer is handed back (the same response cleared the cookie), so a
// component-local ref disappeared together with the instance and the operator never
// saw the recovery credential. The store is cleared by the API client when the next
// session is established.
const newBootstrap = revokedBootstrap

const revokedTokens = computed<any[]>(() => revocations.data.value?.tokens ?? [])
const revokedBefore = computed(() => Number(revocations.data.value?.revoked_before ?? 0))

async function revokeEveryToken(): Promise<void> {
  tokenBusy.value = true
  tokenNote.value = ''
  tokenError.value = ''
  forgetRevokedBootstrap()
  try {
    const result = await api.revokeAllTokens()
    // No session token comes back any more — the closure redesign removed that. What
    // arrives is a single-use bootstrap credential that has to be redeemed through
    // /api/auth/login, which is exactly why it must be shown rather than dropped.
    rememberRevokedBootstrap(result.bootstrap_token || '')
    tokenNote.value = t('security.tokensRevoked')
    // Deliberately *not* calling auth.refresh() here. It would flip the shell back to
    // the login dialog and unmount this panel — taking the credential the operator
    // needs to get back in with it. The next request will 401 on its own.
  } catch (error) {
    tokenError.value = (error as Error).message
  } finally {
    tokenBusy.value = false
  }
}
</script>

<template>
  <div class="grid cols-3">
    <div class="readout">
      <span class="readout__label">{{ t('security.eventsInWindow') }}</span>
      <span class="readout__value">{{ num(counts.total) }}</span>
    </div>
    <div class="readout">
      <span class="readout__label">{{ t('security.denied') }}</span>
      <span class="readout__value" style="color: var(--danger)">{{ num(counts.deny) }}</span>
    </div>
    <div class="readout">
      <span class="readout__label">{{ t('security.blocked') }}</span>
      <span class="readout__value" style="color: var(--warn)">{{ num(counts.block) }}</span>
    </div>
  </div>

  <section class="panel">
    <div class="panel__head">
      <h2>{{ t('security.tokens') }}</h2>
      <span class="strip__spacer" />
      <button class="btn ghost" type="button" :disabled="tokenBusy" @click="revokeEveryToken">
        {{ tokenBusy ? t('common.working') : t('security.revokeAll') }}
      </button>
    </div>
    <div class="panel__body stack">
      <p class="hint">{{ t('security.tokensHint') }}</p>
      <p v-if="revokedBefore" class="hint">
        {{ t('security.revokedBefore', { when: datetime(revokedBefore) }) }}
      </p>
      <p v-if="tokenNote" class="hint" role="status">{{ tokenNote }}</p>
      <div v-if="newBootstrap" class="stack" role="status">
        <p class="hint">{{ t('security.bootstrapAfterRevoke') }}</p>
        <p class="key mono" style="word-break: break-all">{{ newBootstrap }}</p>
        <p class="hint">{{ t('security.bootstrapShownOnce') }}</p>
      </div>
      <p v-if="tokenError" class="hint" role="alert" style="color: var(--danger)">
        {{ tokenError }}
      </p>
      <table v-if="revokedTokens.length" class="data">
        <caption class="visually-hidden">{{ t('security.tokens') }}</caption>
        <thead>
          <tr>
            <th scope="col">{{ t('security.tokenId') }}</th>
            <th scope="col">{{ t('security.expires') }}</th>
            <th scope="col">{{ t('security.state') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in revokedTokens" :key="item.jti">
            <td class="key mono">{{ item.jti }}</td>
            <td>{{ datetime(item.expires_at) }}</td>
            <td>
              <span class="tag" :class="item.expired ? '' : 'bad'">
                {{ item.expired ? t('security.expired') : t('security.revoked') }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="hint">{{ t('security.noRevoked') }}</p>
    </div>
  </section>

  <section class="panel">
    <div class="panel__head">
      <h2>{{ t('security.screen.title') }}</h2>
      <span class="strip__spacer" />
      <span class="tag" :class="screenKilled ? 'bad' : 'ok'">
        {{ screenKilled ? t('security.screen.killed') : t('security.screen.armed') }}
      </span>
      <button
        v-if="!screenKilled"
        class="btn ghost"
        type="button"
        :disabled="screenKillBusy"
        @click="engageScreenKill"
      >
        {{ t('security.screen.killBtn') }}
      </button>
      <button
        v-else
        class="btn"
        type="button"
        :disabled="screenKillBusy"
        @click="reviveScreen"
      >
        {{ t('security.screen.reviveBtn') }}
      </button>
    </div>
    <div class="panel__body stack">
      <p class="hint">{{ t('security.screen.hint') }}</p>
      <p class="hint">{{ t('security.screen.holdHint') }}</p>
      <div class="hold-row" style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap">
        <template v-if="screenHold">
          <span class="tag ok">
            {{ t('security.screen.holdActive', { minutes: screenHold.minutes, by: screenHold.by }) }}
          </span>
          <button class="btn ghost" type="button" :disabled="holdBusy" @click="revokeHold">
            {{ t('security.screen.holdRevokeBtn') }}
          </button>
        </template>
        <template v-else>
          <label class="hold-minutes" style="display: inline-flex; gap: 6px; align-items: center">
            {{ t('security.screen.holdMinutes') }}
            <input v-model.number="holdMinutes" type="number" min="1" max="60" style="width: 70px" />
          </label>
          <button class="btn ghost" type="button" :disabled="holdBusy" @click="engageHold">
            {{ t('security.screen.holdBtn') }}
          </button>
        </template>
      </div>
      <p v-if="screenKilled && screenKill" class="hint" role="alert" style="color: var(--danger)">
        {{ t('security.screen.killedDetail', { reason: screenKill.reason, when: datetime(screenKill.ts) }) }}
      </p>
      <p v-if="screenNote" class="hint" role="status">{{ screenNote }}</p>
      <p v-if="screenError" class="hint" role="alert" style="color: var(--danger)">
        {{ screenError }}
      </p>
      <table v-if="screenOpsRows.length" class="data">
        <caption class="visually-hidden">{{ t('security.screen.title') }}</caption>
        <thead>
          <tr>
            <th scope="col">{{ t('security.screen.colTime') }}</th>
            <th scope="col">{{ t('security.screen.colAction') }}</th>
            <th scope="col">{{ t('common.status') }}</th>
            <th scope="col">{{ t('security.screen.colSession') }}</th>
            <th scope="col">{{ t('security.screen.colFrames') }}</th>
            <th scope="col">{{ t('security.screen.colReason') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, index) in screenOpsRows" :key="index">
            <td class="mono">{{ datetime(row.ts) }}</td>
            <td class="mono">{{ row.action }}</td>
            <td>
              <span class="tag" :class="row.outcome === 'allow' ? 'ok' : 'bad'">{{ row.outcome }}</span>
            </td>
            <td class="mono">{{ row.session || row.plugin || '—' }}</td>
            <td>{{ row.frames || '—' }}</td>
            <td class="mono">{{ row.reason || '—' }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else class="hint">{{ t('security.screen.opsEmpty') }}</p>
    </div>
  </section>

  <section class="panel">
    <div class="panel__head">
      <h2>{{ t('security.auditStream') }}</h2>
      <span class="strip__spacer" />
      <select v-model="kind" class="field" style="width: 180px" :aria-label="t('common.filterByType')">
        <option value="">{{ t('security.allKinds') }}</option>
        <option v-for="item in kinds" :key="item" :value="item">{{ item }}</option>
      </select>
      <button
        v-if="canLoadMoreAudit && events.length"
        class="btn ghost"
        type="button"
        :disabled="audit.loading.value"
        @click="loadMoreAudit"
      >
        {{ t('common.loadMore') }}
      </button>
    </div>
    <!-- The page used to be a table with no explanation of what gets recorded. Answering
         "what counts as an event" on the page itself is cheaper than making someone read
         the source to find out. -->
    <details class="audit-help">
      <summary>{{ t('security.auditWhat') }}</summary>
      <p class="hint" style="margin: 6px 0 0">{{ t('security.auditWhatBody') }}</p>
      <p class="hint" style="margin: 4px 0 0">{{ t('security.auditKinds') }}</p>
    </details>
    <div class="panel__body flush">
      <div class="scroll">
        <table v-if="events.length" class="data"><caption class="visually-hidden">{{ t('security.auditStream') }}</caption>
          <thead>
            <tr>
              <th scope="col">{{ t('common.time') }}</th>
              <th scope="col">{{ t('common.type') }}</th>
              <th scope="col">{{ t('common.action') }}</th>
              <th scope="col">{{ t('common.result') }}</th>
              <th scope="col">{{ t('common.user') }}</th>
              <th scope="col">{{ t('common.role') }}</th>
              <th scope="col">{{ t('common.group') }}</th>
              <th scope="col">{{ t('common.detail') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="event in events" :key="`${event.ts}-${event.trace_id}-${event.action}`">
              <td style="white-space: nowrap">{{ datetime(event.ts) }}</td>
              <td>{{ event.kind }}</td>
              <td class="key" style="max-width: 220px">{{ event.action }}</td>
              <td>
                <span class="tag" :class="outcomeClass(event.outcome)">{{ event.outcome }}</span>
              </td>
              <td>{{ event.user_id || '—' }}</td>
              <td>{{ event.role || '—' }}</td>
              <td>{{ event.group_id || '—' }}</td>
              <td style="max-width: 380px">{{ event.detail || '—' }}</td>
            </tr>
          </tbody>
        </table>
        <EmptyState
          v-else
          :lead="t('security.noEvents')"
          :hint="t('security.noEventsHint')"
          to="/settings"
          :action="t('security.noEventsAction')"
        />
      </div>
    </div>
  </section>

  <section class="panel">
    <div class="panel__head">
      <h2>{{ t('security.integrityTitle') }}</h2>
      <span class="hint">{{ t('security.integrityHint') }}</span>
    </div>
    <div class="panel__body stack">
      <p v-if="!integrity.data.value?.available" class="hint">
        {{ t('security.integrityUnavailable') }}
      </p>
      <template v-else>
        <p class="hint">
          {{ t('security.integrityBoot', { boot: integrity.data.value?.trace?.boot_id || '—' }) }}
          · {{ integrity.data.value?.trace?.recoverable ? t('security.integrityRecoverable') : t('security.integrityNotRecoverable') }}
        </p>
        <table v-if="integrityServers.length" class="data">
          <caption class="visually-hidden">{{ t('security.integrityMcp') }}</caption>
          <thead>
            <tr>
              <th scope="col">{{ t('security.integrityServer') }}</th>
              <th scope="col">{{ t('security.integrityMetadata') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in integrityServers" :key="row.name">
              <td class="key">{{ row.name }}</td>
              <td>
                <span class="tag" :class="row.metadata_approved ? '' : 'lamp'">
                  {{ row.metadata_approved ? t('security.integrityApproved') : t('security.integrityNotApproved') }}
                </span>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-if="pluginVerdicts.length" class="hint">
          {{ t('security.integrityPlugins') }}:
          <span
            v-for="[name, verdict] in pluginVerdicts"
            :key="name"
            class="tag"
            :class="verdict.ok ? '' : 'lamp'"
          >{{ name }} · {{ verdict.reason }}</span>
        </p>
        <p class="hint">{{ t('security.integrityGate') }}</p>
      </template>
      <p v-if="integrity.error.value" class="hint" role="alert" style="color: var(--danger)">
        {{ integrity.error.value }}
      </p>
    </div>
  </section>

  <div class="grid cols-2">
    <section class="panel">
      <div class="panel__head">
        <h2>{{ t('security.floors') }}</h2>
        <span class="hint">{{ t('security.floorsHint') }}</span>
      </div>
      <div class="panel__body flush">
        <table class="data"><caption class="visually-hidden">{{ t('security.floors') }}</caption>
          <thead>
            <tr>
              <th scope="col">{{ t('security.permission') }}</th>
              <th scope="col">{{ t('security.minRole') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in floors" :key="row.name">
              <td class="key">{{ row.name }}</td>
              <td>
                <span class="tag" :class="row.min_role === 'owner' ? 'lamp' : ''">
                  {{ row.min_role }}
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="panel">
      <div class="panel__head">
        <h2>{{ t('security.rolesAndLists') }}</h2>
      </div>
      <div class="panel__body stack">
        <table class="data"><caption class="visually-hidden">{{ t('security.rolesAndLists') }}</caption>
          <thead>
            <tr>
              <th scope="col">{{ t('common.role') }}</th>
              <th scope="col" class="num">Rank</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="role in roles" :key="role.name">
              <td class="key">{{ role.name }}</td>
              <td class="num">{{ role.rank }}</td>
            </tr>
          </tbody>
        </table>

        <div v-if="auth.canReadAuthority" class="stack">
          <div v-for="role in (['owner', 'admin', 'member'] as const)" :key="role" class="row">
            <span class="eyebrow" style="width: 66px">{{ role }}</span>
            <span
              v-for="id in draft[roleKey[role]]"
              :key="`${role}-${id}`"
              class="tag"
              :class="role === 'owner' ? 'lamp' : ''"
            >
              {{ id }}
              <button
                v-if="auth.canEditAuthority"
                class="tag__remove"
                type="button"
                :aria-label="t('security.removeAria', { id, role })"
                @click="removeEntry(role, id)"
              >
                ×
              </button>
            </span>
            <span v-if="!draft[roleKey[role]].length" class="faint">
              {{ t('common.notConfigured') }}
            </span>
          </div>
        </div>
        <p v-else class="hint" style="margin: 0">
          {{ t('security.listsRestricted', { role: auth.role }) }}
        </p>

        <!-- The edit affordance lives next to the list it edits: a separate "权限管理"
             page would separate the decision from the state it changes. Reading the
             lists needs ADMIN and editing needs OWNER (audit S-AIM-07 / S-AUTH-11);
             the server enforces both, this only decides what to render. A form that
             always answers 403 looks broken rather than forbidden. -->
        <div v-if="auth.canEditAuthority" class="row" style="flex-wrap: wrap; gap: 8px">
          <select v-model="addRole" class="field" style="width: 110px" :aria-label="t('security.roleAria')">
            <option value="owner">owner</option>
            <option value="admin">admin</option>
            <option value="member">member</option>
          </select>
          <input
            v-model="addId"
            class="field"
            style="width: 200px"
            inputmode="numeric"
            :placeholder="t('security.qqPlaceholder')"
            :aria-label="t('security.qqAria')"
            @keydown.enter.prevent="addEntry"
          />
          <button class="btn ghost" type="button" @click="addEntry">
            {{ t('security.add') }}
          </button>
          <span class="strip__spacer" />
          <button
            class="btn"
            type="button"
            :disabled="authorityBusy || restartState === 'restarting' || conflicts.length > 0"
            @click="saveAuthority"
          >
            {{
              authorityBusy
                ? t('security.saving')
                : restartState === 'restarting'
                  ? t('security.restarting')
                  : t('security.save')
            }}
          </button>
        </div>
        <p v-else class="hint" style="margin: 0">
          {{ t('security.authorityReadOnly', { role: auth.role }) }}
        </p>
        <p v-if="authorityNote" class="hint" style="margin: 0; color: var(--ok)">
          {{ authorityNote }}
          <span v-if="restartHint" class="mono" style="display: block; margin-top: 4px">
            {{ restartHint }}
          </span>
        </p>
        <p
          v-if="restartState !== 'idle'"
          class="hint"
          role="status"
          :style="{
            margin: 0,
            color: restartState === 'failed' ? 'var(--danger)' : 'var(--ink-2)',
          }"
        >
          <span v-if="restartState === 'restarting'">{{ t('security.restarting') }}</span>
          <span v-else-if="restartState === 'done'">{{ t('security.restartDone') }}</span>
          <span v-else>{{ t('security.restartFailed') }}</span>
        </p>
        <p v-if="authorityError" class="hint" style="margin: 0; color: var(--danger)">
          {{ authorityError }}
        </p>
        <p class="hint" style="margin: 0">{{ t('security.authorityHint') }}</p>

        <!-- The `key=value` reading gets its own line: it is a config value to compare
             against a file, not a word in a sentence, and splitting a sentence around
             it is what makes the old text untranslatable. -->
        <p class="hint" style="margin: 0">
          {{ t('security.allowListHint') }}
          <span class="mono" style="display: block; margin: 4px 0">
            trust_protocol_roles={{ access.data.value?.trust_protocol_roles }}
          </span>
          {{ t('security.trustWarn') }}
        </p>
      </div>
    </section>
  </div>

  <!--
    The audit stream needs ADMIN *with a credential*. A loopback session is a read-only
    MEMBER by design (strict_loopback_auth), so the desktop shell can open this page but
    not read what it shows. Printing the raw 401 body ("a credential is required") in a
    Chinese panel is a server string on a translated surface; explain the arrangement
    instead, including the one command that produces a credential.
  -->
  <section v-if="auditNeedsCredential" class="panel">
    <div class="panel__head">
      <h2>{{ t('security.needsCredentialTitle') }}</h2>
    </div>
    <div class="panel__body">
      <p class="hint" style="margin: 0">{{ t('security.needsCredentialBody') }}</p>
      <p class="hint mono" style="margin: 8px 0 0">soapbot token</p>
    </div>
  </section>
  <div v-else-if="audit.error.value" class="error-banner">{{ audit.error.value }}</div>
</template>
