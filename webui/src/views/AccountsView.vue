<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { api } from '@/api/client'
import { t } from '@/i18n'
import { copyText } from '@/lib/clipboard'
import { useAsync } from '@/lib/useAsync'
import { useAuthStore } from '@/stores/auth'

/**
 * Page 15 — archive accounts, invites, conversation grants.
 *
 * These endpoints existed before this page; until now the only way to sign an invite
 * or disable an account was a raw API call, which meant the owner's day-to-day
 * administration ran through curl while the panel pretended the feature did not
 * exist. The page is deliberately thin over the four calls: list, invite, status,
 * grant. There is no delete — the backend refuses it by design (a deleted account
 * would take its membership grants with it), so the UI must not offer one.
 *
 * Every one of those calls is OWNER-only on the server, so the page is too. A member
 * used to get it unchanged: "no accounts yet" above a list that had merely been
 * refused, and an invite form that could only ever answer 403 — which reads as a
 * broken page rather than as a permission boundary.
 */

const auth = useAuthStore()

// Nothing is asked of the API for anyone the page is not for.
const accounts = useAsync(() =>
  auth.canEditAuthority ? api.accounts() : Promise.resolve({ accounts: [] }),
)

// A hard load of /accounts mounts this page before the shell's status read answers,
// so the owner gate can open after the first render: without this the page showed
// the owner-only notice and then, once the role arrived, an empty list it never
// fetched. A member's status never flips to owner, so it still sends nothing.
watch(
  () => auth.canEditAuthority,
  (can) => {
    if (can) void accounts.reload()
  },
)

type AccountRow = {
  id: number
  username: string
  role: string
  status: string
  qq_user_id?: string
}

const rows = computed<AccountRow[]>(() => accounts.data.value?.accounts ?? [])

// Labels resolve in computeds so a language switch re-renders them (the BudgetView
// import-time-array bug, documented there, applies to every page equally).
const roleLabel = (value: string): string =>
  value === 'owner' ? t('accounts.role.owner') : t('accounts.role.member')

const inviteRole = ref('member')
const inviteHours = ref(72)
const inviteMaxUses = ref(1)
const inviteSessionKeys = ref('')
const inviteResult = ref('')
const inviteError = ref('')
const inviteBusy = ref(false)
const inviteCopied = ref(false)

const grantAccountId = ref<number | ''>('')
const grantSessionKey = ref('')
const grantMessage = ref('')
const grantError = ref('')
const grantBusy = ref(false)

/**
 * Rows with a status change in flight. A set, not one id: with one id, clicking
 * Disable on a second row re-enabled the first row's button while its request was
 * still running, and the first request's completion re-enabled the second's.
 */
const statusBusy = ref(new Set<number>())
const statusError = ref('')

// QQ binding (unified chat): the owner draws the identity link between a QQ number
// and an account. Inline edit per row — the list stays the single place to see and
// change bindings, and an unbind is a deliberate click, not a text field emptied.
const bindingEditId = ref(0)
const bindingValue = ref('')
const bindingBusyId = ref(0)
const bindingError = ref('')
const bindingMessage = ref('')

/** Which editing session is open. Bumped by open, cancel and submit alike. */
let bindingSession = 0

/**
 * Called whenever the editor moves on from what a running request was submitted from.
 * The request finishes on its own; only its button state belongs to the old session.
 */
function moveBindingSession(): number {
  bindingSession += 1
  bindingBusyId.value = 0
  return bindingSession
}

function startBinding(row: AccountRow): void {
  moveBindingSession()
  bindingEditId.value = row.id
  bindingValue.value = row.qq_user_id ?? ''
  bindingError.value = ''
  bindingMessage.value = ''
}

function cancelBinding(): void {
  moveBindingSession()
  bindingEditId.value = 0
}

async function submitBinding(row: AccountRow): Promise<void> {
  const value = bindingValue.value.trim()
  // The submit makes this session the current one: an older request settling now must
  // not close it or report under it.
  const session = moveBindingSession()
  bindingBusyId.value = row.id
  bindingError.value = ''
  bindingMessage.value = ''
  try {
    if (value) {
      await api.bindQqUser(row.id, value)
    } else {
      await api.unbindQqUser(row.id)
    }
    // The operator cancelled this editor and opened another row's while the request
    // ran. That row's typing is theirs to keep; this one's outcome is still worth saying
    // — and the write did happen, so the list is reloaded either way.
    bindingMessage.value = t(value ? 'accounts.binding.ok' : 'accounts.binding.removed')
    await accounts.reload()
    if (session !== bindingSession) return
    bindingEditId.value = 0
  } catch (err) {
    if (session !== bindingSession) return
    bindingError.value = err instanceof Error ? err.message : t('accounts.binding.error')
  } finally {
    if (session === bindingSession) bindingBusyId.value = 0
  }
}

const webTalkKey = (accountId: number): string => `web:private:account-${accountId}`

function selectForTalk(row: AccountRow): void {
  // One click = the whole conversation grant: the session key is derived, not typed,
  // so the owner never has to know the `web:private:account-<id>` shape.
  grantAccountId.value = row.id
  grantSessionKey.value = webTalkKey(row.id)
  grantMessage.value = ''
  grantError.value = ''
}

async function submitInvite(): Promise<void> {
  inviteBusy.value = true
  inviteError.value = ''
  try {
    const keys = inviteSessionKeys.value
      .split(/[\n,]/)
      .map((s) => s.trim())
      .filter(Boolean)
    const result = await api.createInvite({
      role: inviteRole.value,
      hours: inviteHours.value,
      max_uses: inviteMaxUses.value,
      session_keys: keys,
    })
    // Only a new code replaces the old one. Clearing first threw away a code that had
    // not been copied yet whenever the next request failed — and a lost code cannot be
    // shown again, only voided.
    inviteCopied.value = false
    inviteResult.value = result.invite
  } catch (err) {
    inviteError.value = err instanceof Error ? err.message : t('accounts.invite.error')
  } finally {
    inviteBusy.value = false
  }
}

async function copyInvite(): Promise<void> {
  if (!inviteResult.value) return
  inviteCopied.value = await copyText(inviteResult.value)
}

async function submitGrant(): Promise<void> {
  if (grantAccountId.value === '' || !grantSessionKey.value.trim()) return
  grantBusy.value = true
  grantError.value = ''
  grantMessage.value = ''
  try {
    await api.grantMembership(grantAccountId.value, grantSessionKey.value.trim())
    grantMessage.value = t('accounts.grant.ok')
  } catch (err) {
    grantError.value = err instanceof Error ? err.message : t('accounts.grant.error')
  } finally {
    grantBusy.value = false
  }
}

async function toggleStatus(row: AccountRow): Promise<void> {
  const next = row.status === 'active' ? 'disabled' : 'active'
  statusBusy.value.add(row.id)
  statusError.value = ''
  try {
    await api.setAccountStatus(row.id, next)
    await accounts.reload()
  } catch (err) {
    // The backend refuses to disable the last active owner; surface that reason.
    statusError.value = err instanceof Error ? err.message : t('accounts.status.error')
  } finally {
    statusBusy.value.delete(row.id)
  }
}
</script>

<template>
  <!-- Every call on this page is OWNER-only on the server. Shown to anyone else, the
       list read is refused and the page would say "no accounts yet" above a form that
       can only ever answer 403 — a broken page instead of a permission boundary. -->
  <section v-if="!auth.canEditAuthority" class="panel">
    <div class="panel__body">
      <p class="empty">{{ t('accounts.ownerOnly') }}</p>
    </div>
  </section>

  <!-- A failed (re)load is never silent. The list keeps its rows on a failed refresh,
       and when it is empty this banner replaces "no accounts yet" — that sentence sent
       an owner looking for a bootstrap token on an installation that had accounts. -->
  <div v-if="auth.canEditAuthority && accounts.error.value" class="error-banner">
    {{ accounts.error.value }}
  </div>

  <section v-if="auth.canEditAuthority" class="panel">
    <div class="panel__head">
      <h2>{{ t('accounts.list') }}</h2>
      <span class="tag">{{ rows.length }}</span>
    </div>
    <div class="panel__body flush">
      <div class="scroll">
        <table v-if="rows.length" class="data">
          <caption class="visually-hidden">{{ t('accounts.list') }}</caption>
          <thead>
            <tr>
              <th scope="col" class="num">#</th>
              <th scope="col">{{ t('accounts.username') }}</th>
              <th scope="col">{{ t('accounts.role.title') }}</th>
              <th scope="col">{{ t('common.status') }}</th>
              <th scope="col">{{ t('accounts.binding.title') }}</th>
              <th scope="col">{{ t('accounts.actions') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in rows" :key="row.id">
              <td class="num">{{ row.id }}</td>
              <td style="color: var(--ink)">{{ row.username }}</td>
              <td>
                <span class="tag" :class="row.role === 'owner' ? 'ok' : ''">
                  {{ roleLabel(row.role) }}
                </span>
              </td>
              <td>
                <span class="tag" :class="row.status === 'active' ? 'ok' : 'bad'">
                  {{ row.status === 'active' ? t('accounts.status.active') : t('accounts.status.disabled') }}
                </span>
              </td>
              <td>
                <div v-if="bindingEditId === row.id" class="accounts__actions">
                  <!-- Disabled while its own save runs: the value was captured when Save
                       was pressed, so typing after it would be silently dropped. -->
                  <input
                    v-model="bindingValue"
                    class="field mono"
                    type="text"
                    inputmode="numeric"
                    style="max-width: 14ch"
                    :placeholder="t('accounts.binding.placeholder')"
                    :aria-label="t('accounts.binding.title')"
                    :disabled="bindingBusyId === row.id"
                  />
                  <button type="button" class="btn" :disabled="bindingBusyId === row.id" @click="submitBinding(row)">
                    {{ t('accounts.binding.save') }}
                  </button>
                  <button type="button" class="btn" @click="cancelBinding">
                    {{ t('common.cancel') }}
                  </button>
                </div>
                <div v-else class="accounts__actions">
                  <code v-if="row.qq_user_id" class="mono">{{ row.qq_user_id }}</code>
                  <span v-else class="tag">{{ t('accounts.binding.unbound') }}</span>
                  <button type="button" class="btn" @click="startBinding(row)">
                    {{ row.qq_user_id ? t('accounts.binding.rebind') : t('accounts.binding.bind') }}
                  </button>
                </div>
              </td>
              <td>
                <div class="accounts__actions">
                  <button
                    type="button"
                    class="btn"
                    :disabled="statusBusy.has(row.id)"
                    @click="toggleStatus(row)"
                  >
                    {{
                      row.status === 'active' ? t('accounts.status.disable') : t('accounts.status.enable')
                    }}
                  </button>
                  <button type="button" class="btn" @click="selectForTalk(row)">
                    {{ t('accounts.grant.talk') }}
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
        <!-- A refused or failed read is not "no accounts yet": the banner above says
             why; the body says nothing instead of claiming the archive is empty. -->
        <div v-else-if="accounts.loading.value" class="empty">{{ t('accounts.loading') }}</div>
        <div v-else-if="!accounts.error.value" class="empty">{{ t('accounts.empty') }}</div>
      </div>
    </div>
  </section>

  <div v-if="auth.canEditAuthority && statusError" class="error-banner">{{ statusError }}</div>
  <div v-if="auth.canEditAuthority && bindingError" class="error-banner">{{ bindingError }}</div>
  <p v-if="auth.canEditAuthority && bindingMessage" class="hint" style="margin: 8px 16px; color: var(--ok, var(--ink))">
    {{ bindingMessage }}
  </p>

  <section v-if="auth.canEditAuthority" class="panel">
    <div class="panel__head">
      <h2>{{ t('accounts.invite.title') }}</h2>
    </div>
    <div class="panel__body">
      <p class="hint" style="margin: 0 0 12px">{{ t('accounts.invite.hint') }}</p>
      <div class="accounts__form">
        <label class="accounts__field">
          <span>{{ t('accounts.role.title') }}</span>
          <select v-model="inviteRole" class="field">
            <option value="member">{{ t('accounts.role.member') }}</option>
            <option value="owner">{{ t('accounts.role.owner') }}</option>
          </select>
        </label>
        <label class="accounts__field">
          <span>{{ t('accounts.invite.hours') }}</span>
          <input v-model.number="inviteHours" class="field" type="number" min="1" max="720" />
        </label>
        <label class="accounts__field">
          <span>{{ t('accounts.invite.maxUses') }}</span>
          <input v-model.number="inviteMaxUses" class="field" type="number" min="1" max="100" />
        </label>
      </div>
      <label class="accounts__field" style="margin-top: 10px">
        <span>{{ t('accounts.invite.sessionKeys') }}</span>
        <textarea
          v-model="inviteSessionKeys"
          class="field"
          rows="2"
          :placeholder="t('accounts.invite.sessionKeysHint')"
        />
      </label>
      <div class="accounts__actions" style="margin-top: 12px">
        <button type="button" class="btn" :disabled="inviteBusy" @click="submitInvite">
          {{ inviteBusy ? t('accounts.invite.busy') : t('accounts.invite.create') }}
        </button>
      </div>
      <div v-if="inviteResult" class="accounts__code">
        <code class="mono">{{ inviteResult }}</code>
        <button type="button" class="btn" @click="copyInvite">
          {{ inviteCopied ? t('accounts.copied') : t('accounts.copy') }}
        </button>
      </div>
      <p class="hint" style="margin: 8px 0 0">{{ t('accounts.invite.once') }}</p>
      <div v-if="inviteError" class="error-banner" style="margin-top: 10px">{{ inviteError }}</div>
    </div>
  </section>

  <section v-if="auth.canEditAuthority" class="panel">
    <div class="panel__head">
      <h2>{{ t('accounts.grant.title') }}</h2>
    </div>
    <div class="panel__body">
      <p class="hint" style="margin: 0 0 12px">{{ t('accounts.grant.hint') }}</p>
      <div class="accounts__form">
        <label class="accounts__field">
          <span>{{ t('accounts.grant.account') }}</span>
          <select v-model.number="grantAccountId" class="field">
            <option value="" disabled>{{ t('accounts.grant.pickAccount') }}</option>
            <option v-for="row in rows" :key="row.id" :value="row.id">{{ row.username }}</option>
          </select>
        </label>
        <label class="accounts__field" style="flex: 2">
          <span>{{ t('common.session') }}</span>
          <input v-model="grantSessionKey" class="field mono" type="text" spellcheck="false" />
        </label>
      </div>
      <div class="accounts__actions" style="margin-top: 12px">
        <button
          type="button"
          class="btn"
          :disabled="grantBusy || grantAccountId === '' || !grantSessionKey.trim()"
          @click="submitGrant"
        >
          {{ grantBusy ? t('accounts.grant.busy') : t('accounts.grant.submit') }}
        </button>
      </div>
      <p v-if="grantMessage" class="hint" style="margin: 8px 0 0; color: var(--ok, var(--ink))">
        {{ grantMessage }}
      </p>
      <div v-if="grantError" class="error-banner" style="margin-top: 10px">{{ grantError }}</div>
    </div>
  </section>
</template>

<style scoped>
.accounts__actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  align-items: center;
}

.accounts__form {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
}

.accounts__field {
  display: grid;
  gap: 4px;
  flex: 1;
  min-width: 140px;
  font-size: 12px;
  color: var(--ink-3);
}

.accounts__code {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 12px;
  padding: 10px 12px;
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius);
  background: var(--surface-2);
  overflow-wrap: anywhere;
}
</style>
