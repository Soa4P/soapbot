<script setup lang="ts">
/**
 * The community catalogue, rendered as a list of *claims*, with one-click install.
 *
 * The install chain (server side, `POST /api/plugins/install-from-index`) is what
 * makes this safe now: download the release zip → verify it against the index-declared
 * SHA-256 → run the same installer → land as `approved: false`. A compromised index
 * therefore degrades to "the download doesn't match what was published, so it is
 * refused" — a denial of service, not an execution. The approval screen, where a human
 * ticks capability boxes, is unchanged and is still the gate that matters.
 */
import { computed, ref } from 'vue'

import { api } from '@/api/client'
import { t } from '@/i18n'
import { blockKey } from '@/lib/pluginVersions'
import { useAsync } from '@/lib/useAsync'

/**
 * `forceNext` is read by the loader at request time. The button must send
 * `?refresh=true`: without it the request hits the server's 15-minute cache and
 * "重新获取" is a no-op that looks like a broken index.
 */
const forceNext = ref(false)
const catalogue = useAsync(() => api.discoverPlugins(forceNext.value))

const refreshing = ref(false)
const installing = ref('')
const installNote = ref('')
const installError = ref('')

/** 安装成功后把用户送到批准页：三步流（安装→批准→加载）的第一跳由组件自己接住，
 *  而不是让用户在文案里找下一步。 */
const emit = defineEmits<{ installed: [name: string] }>()

const entries = computed(() => catalogue.data.value?.entries ?? [])
const blocked = computed<Record<string, string>>(() => catalogue.data.value?.blocked ?? {})
const available = computed(() => catalogue.data.value?.available ?? false)
const warnings = computed(() => catalogue.data.value?.warnings ?? [])
/** 服务端会拒绝对未签名索引的一键安装（409）。在按下按钮之前就把这件事说清楚：
 *  否则操作者点一次、吃到一条错误，才知道这个部署不能一键装。 */
const signed = computed(() => catalogue.data.value?.signed === true)
const signatureError = computed(() => String(catalogue.data.value?.signature_error ?? ''))
const signatureKey = computed(() => String(catalogue.data.value?.signature_key_id ?? ''))

/** A plugin is "blocked" if any of its listed versions is blocked. */
function blockedVersions(name: string, versions: string[]): { version: string; reason: string }[] {
  return versions
    // Canonical key, not `${name}@${version}`: the backend normalises versions when
    // it writes this map, so `1.0` in the index must match a block on `1.0.0`.
    .map((version) => ({ version, reason: blocked.value[blockKey(name, version)] ?? '' }))
    .filter((item) => item.reason !== '')
}

function isBlocked(name: string, versions: string[]): boolean {
  return blockedVersions(name, versions).length > 0
}

async function refresh(): Promise<void> {
  refreshing.value = true
  forceNext.value = true
  try {
    await catalogue.reload()
  } finally {
    forceNext.value = false
    refreshing.value = false
  }
}

async function install(name: string, version: string): Promise<void> {
  installing.value = `${name}@${version}`
  installNote.value = ''
  installError.value = ''
  try {
    const result = await api.installFromIndex(name, version)
    installNote.value = t('plugins.installDone', {
      name: String(result.name ?? name),
      version: String(result.version ?? version),
    })
    emit('installed', String(result.name ?? name))
    await catalogue.reload()
  } catch (err) {
    installError.value = err instanceof Error ? err.message : t('plugins.installFailed')
  } finally {
    installing.value = ''
  }
}
</script>

<template>
  <div class="stack">
    <div class="row" style="justify-content: space-between; align-items: baseline">
      <p class="hint" style="margin: 0">{{ t('plugins.communityNote') }}</p>
      <button class="btn ghost" type="button" :disabled="refreshing" @click="refresh">
        {{ t('plugins.refreshIndex') }}
      </button>
    </div>

    <!-- Degraded but still usable: the most important one is a missing/corrupt local
         blocklist, which otherwise reads exactly like "nothing is blocked". Rendered
         before the state chain so it does not break the v-if / v-else-if sequence. -->
    <div v-for="warning in warnings" :key="warning" class="warn-banner" role="status">
      {{ warning }}
    </div>

    <!-- An unsigned index is not an error (discovery still works) but it *is* the
         reason every install button below is disabled. Saying it once, above the cards,
         beats making the operator discover it by clicking. -->
    <div v-if="available && !signed" class="warn-banner" role="status">
      {{ t('plugins.indexUnsigned', { reason: signatureError || t('plugins.indexUnsignedNoReason') }) }}
      <span class="hint">{{ t('plugins.indexUnsignedHow') }}</span>
    </div>
    <p v-else-if="available && signed" class="hint" style="margin: 0">
      {{ t('plugins.indexSigned', { key: signatureKey || '—' }) }}
    </p>

    <!-- Four states, because "cannot reach the index", "nothing listed", "still asking"
         and "no index configured" need different actions from the operator. Collapsing
         them hides that; a failed request used to render as "no index configured".
         The error replaces the list only when there is no list yet: a refresh that
         failed behind cached entries must not hide what the operator can still use. -->
    <div v-if="catalogue.error.value && !catalogue.data.value" class="error-banner">
      {{ catalogue.error.value }}
    </div>
    <div v-else-if="catalogue.loading.value && !catalogue.data.value" class="empty">
      {{ t('common.loading') }}
    </div>
    <div v-else-if="!available && catalogue.data.value?.error" class="error-banner">
      {{ t('plugins.discoverUnavailable', { reason: catalogue.data.value.error }) }}
    </div>
    <div v-else-if="!available" class="empty">{{ t('plugins.discoverNoIndex') }}</div>
    <div v-else-if="!entries.length" class="empty">{{ t('plugins.discoverEmpty') }}</div>

    <div v-else class="cards">
      <article
        v-for="entry in entries"
        :key="entry.name"
        class="card"
        :class="{ 'card--muted': isBlocked(entry.name, entry.versions) }"
      >
        <header class="card__head">
          <h3>{{ entry.name }}</h3>
          <span class="tag">{{ t('plugins.latest') }} {{ entry.latest || '—' }}</span>
        </header>

        <p class="card__summary">{{ entry.summary || '—' }}</p>

        <dl class="card__meta">
          <div>
            <dt>{{ t('plugins.versions') }}</dt>
            <dd class="mono">{{ entry.versions.join(', ') || '—' }}</dd>
          </div>
          <div v-if="entry.author">
            <dt>{{ t('plugins.trust') }}</dt>
            <dd>{{ entry.author }}</dd>
          </div>
        </dl>

        <!-- Blocked versions are called out on the card itself. A blocked version that
             only appears in a details dialog is one an operator will try to install. -->
        <div
          v-for="item in blockedVersions(entry.name, entry.versions)"
          :key="item.version"
          class="card__blocked"
        >
          <span class="tag bad">{{ t('plugins.blockedVersion') }} {{ item.version }}</span>
          <span class="hint">{{ t('plugins.blockedReason', { reason: item.reason }) }}</span>
          <!-- Says what will actually happen, not just that the version is listed as
               bad. The install path refuses it server-side, so an operator who reads
               only "Blocked" and then installs gets a rejection with no warning that
               this card already knew. -->
          <span class="hint">{{ t('plugins.blockedInstall') }}</span>
        </div>

        <!-- One-click = download + digest verify + install. Approval is still a
             separate screen: the button says what happens after it, not "install and
             run". -->
        <div class="card__actions">
          <button
            class="btn"
            type="button"
            :disabled="installing !== '' || !signed"
            :title="signed ? '' : t('plugins.indexUnsignedHow')"
            @click="install(entry.name, entry.latest)"
          >
            {{
              installing === `${entry.name}@${entry.latest}`
                ? t('plugins.installing')
                : t('plugins.installBtn', { version: entry.latest })
            }}
          </button>
        </div>
        <p class="hint" style="margin: 0">{{ t('plugins.communityHint') }}</p>
      </article>
    </div>

    <p v-if="installNote" class="hint" role="status" style="margin: 0">
      {{ installNote }}
      <button class="btn" type="button" style="margin-left: 8px" @click="emit('installed', '')">
        {{ t('plugins.goApprove') }}
      </button>
    </p>
    <p v-if="installError" class="error-banner" role="alert">{{ installError }}</p>

    <p v-if="catalogue.data.value?.source" class="hint" style="margin: 0">
      {{ t('plugins.source') }}: <span class="mono">{{ catalogue.data.value.source }}</span>
    </p>
  </div>
</template>

<style scoped>
.cards {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 12px;
}

.card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px 16px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
}

/* Desaturated rather than hidden: an operator who already installed a blocked version
   still needs to find it in this list to read why. */
.card--muted {
  opacity: 0.72;
}

.card__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}

.card__head h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--ink);
}

.card__summary {
  margin: 0;
  color: var(--ink-2);
}

.card__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  margin: 0;
}

.card__meta div {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.card__meta dt {
  color: var(--ink-3);
  font-size: 11px;
}

.card__meta dd {
  margin: 0;
  color: var(--ink-2);
}

.card__blocked {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 10px;
  background: var(--danger-soft);
  border-radius: 8px;
}

.card__actions {
  display: flex;
  gap: 8px;
  align-items: center;
}
</style>
