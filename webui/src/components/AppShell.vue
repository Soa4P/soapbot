<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'

import { SESSION_CHANGED_EVENT, UNAUTHORIZED_EVENT } from '@/api/client'
import LoginDialog from '@/components/LoginDialog.vue'
import PageIntro from '@/components/PageIntro.vue'
import { t } from '@/i18n'
import { useIdentityEpoch } from '@/lib/identity'
import { bumpRefresh } from '@/lib/refresh'
import { uptime as fmtUptime } from '@/lib/format'
import { usePolling } from '@/lib/polling'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const route = useRoute()

const health = ref<{ status: string; version: string; uptime_seconds: number } | null>(null)
const healthError = ref('')
/** 502/503/504 during an install or upgrade is a restart, not a broken deployment —
 * the banner should say which, because the two need different reactions. */
const healthStatus = ref(0)

/**
 * The numbers are stable identifiers, not sort order. An operator on a support call
 * says "the 04 page" and it means something; 07 and 08 were appended rather than
 * inserted for the same reason. Never renumber — add 09, 10, 11.
 */
/**
 * Labels are i18n keys, not literals, so switching language re-renders the rail.
 * The index stays a fixed string: it is an identifier ("the 04 page"), and would stop
 * being one if it were renumbered per locale.
 */
const nav = [
  { to: '/', key: 'nav.01', index: '01' },
  { to: '/runtime', key: 'nav.02', index: '02' },
  { to: '/plugins', key: 'nav.03', index: '03' },
  { to: '/security', key: 'nav.04', index: '04' },
  { to: '/memory', key: 'nav.05', index: '05' },
  { to: '/budget', key: 'nav.06', index: '06' },
  { to: '/config', key: 'nav.07', index: '07' },
  { to: '/logs', key: 'nav.08', index: '08' },
  { to: '/pipeline', key: 'nav.09', index: '09' },
  { to: '/metrics', key: 'nav.10', index: '10' },
  { to: '/market', key: 'nav.11', index: '11' },
  { to: '/settings', key: 'nav.12', index: '12' },
  { to: '/chat', key: 'nav.13', index: '13' },
  { to: '/accounts', key: 'nav.15', index: '15' },
]

/**
 * Page title comes from the route's own key when it has one, so the heading and the
 * rail can never disagree. Routes keep a Chinese `title` in `meta` for the document
 * title fallback (browser tab before the catalogue loads).
 */
const title = computed(() => {
  const key = route.meta.titleKey as string | undefined
  if (key) return t(key)
  return (route.meta.title as string | undefined) ?? t('app.console')
})

const healthPill = computed(() => {
  if (healthError.value) return { cls: 'bad', text: t('app.health.unreachable') }
  if (!health.value) return { cls: '', text: t('app.health.connecting') }
  return { cls: 'ok', text: t('app.health.online') }
})

const authPill = computed(() => {
  switch (auth.mode) {
    case 'token':
      return { cls: 'lamp', text: `${t('app.auth.token')} · ${auth.status?.subject || 'operator'}` }
    case 'loopback':
      return { cls: 'warn', text: t('app.auth.loopback') }
    case 'invalid':
      return { cls: 'bad', text: t('app.auth.invalid') }
    default:
      return { cls: '', text: t('app.auth.none') }
  }
})

async function loadHealth(): Promise<void> {
  try {
    const response = await fetch('/api/health')
    healthStatus.value = response.status
    if (!response.ok) throw new Error(String(response.status))
    health.value = await response.json()
    healthError.value = ''
  } catch (err) {
    healthError.value = (err as Error).message
  }
}

// Delegated to the store, which owns the re-entrancy guard. Calling `refresh()` here
// directly is what made an expired cookie loop: the refresh itself answers 401 and
// dispatches this same event again.
function onUnauthorized(): void {
  void auth.handleUnauthorized()
}

// A login or a logout was answered somewhere in the app — by this store's dialog, or
// by the chat sign-in page, which never talks to it. What the store holds about the
// session is stale until it asks again; the header's pill and the role gates read it.
function onSessionChanged(event: Event): void {
  // An announcement without a detail is still a change of session; only the "which
  // way" is lost, and that is answered the safe way: as a sign-in.
  const { signedOut } = (event as CustomEvent<{ signedOut?: boolean } | null>).detail ?? {}
  void auth.sessionAnswered(signedOut === true)
}

/**
 * The identity the kept-alive pages below were built under. Its value is the key of
 * the page tree: every change of it (a sign-in, a sign-out, another account on the
 * same browser profile, a new role) unmounts every cached page, and what the next
 * account sees is what the next account's session loads. Why that has to be here and
 * not in each page: ``lib/identity.ts``.
 */
const identityEpoch = useIdentityEpoch(() => auth.status)

onMounted(() => {
  void loadHealth()
  void auth.refresh()
  window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized)
  window.addEventListener(SESSION_CHANGED_EVENT, onSessionChanged)
})

// 60 s, not 20: this is a process-alive indicator, not a live counter, and it is the one
// request every open tab makes.
usePolling(loadHealth, 60_000)

onBeforeUnmount(() => {
  window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized)
  window.removeEventListener(SESSION_CHANGED_EVENT, onSessionChanged)
})
</script>

<template>
  <a class="skip-link" href="#main-content">{{ t('shell.skipToMain') }}</a>

  <div class="shell">
    <aside class="rail">
      <div class="rail__brand">
        <strong>SOAPBOT</strong>
        <span>control surface</span>
      </div>

      <nav class="rail__nav" :aria-label="t('shell.mainNav')">
        <RouterLink v-for="item in nav" :key="item.to" :to="item.to" class="rail__link">
          <span class="idx" aria-hidden="true">{{ item.index }}</span>
          <span>{{ t(item.key) }}</span>
        </RouterLink>
      </nav>

      <div class="rail__foot">
        <span>v{{ health?.version ?? '—' }}</span>
        <span>{{ health ? fmtUptime(health.uptime_seconds) : '—' }}</span>
        <span>{{ auth.status?.loopback ? 'loopback' : 'remote' }}</span>
      </div>
    </aside>

    <main id="main-content" class="main" tabindex="-1">
      <header class="strip">
        <span class="strip__title">{{ title }}</span>
        <span class="pill" :class="healthPill.cls"><i class="dot" />{{ healthPill.text }}</span>
        <span class="pill" :class="authPill.cls"><i class="dot" />{{ authPill.text }}</span>

        <span class="strip__spacer" />

        <button class="btn ghost" type="button" @click="bumpRefresh()">{{ t('common.refresh') }}</button>
        <button
          v-if="auth.hasToken"
          class="btn ghost"
          type="button"
          @click="auth.logout()"
        >
          {{ t('shell.logout') }}
        </button>
        <button v-else class="btn lamp" type="button" @click="auth.openDialog()">
          {{ auth.mode === 'loopback' ? t('shell.getToken') : t('shell.login') }}
        </button>
      </header>

      <div class="page">
        <div v-if="healthError" class="error-banner" role="alert">
          {{
            [502, 503, 504].includes(healthStatus)
              ? t('shell.apiRestarting', { error: healthError })
              : t('shell.apiUnreachable', { error: healthError })
          }}
        </div>
        <div v-else-if="!auth.authenticated" class="warn-banner" role="status">
          {{ t('shell.unauthenticated') }}
        </div>

        <!-- One sentence per page saying what it is for. Rendered here rather than in
             twelve views so a new page cannot ship without that sentence existing. -->
        <PageIntro />
        <!-- KeepAlive: 十五个面板页切换时不再整页重挂载——状态与滚动位置保留，
             useAsync 的缓存让回访页面零请求渲染。离开页面只触发 deactivated，所以
             带定时器的页面一律用 usePolling / onReactivated 配对停与续；
             polling.spec.ts 的结构门禁盯住自己 setInterval 的视图。
             :key 绑定登录身份（lib/identity.ts）：换账号、登出或角色变化时整棵
             缓存页重建，上一个账号的聊天记录、草稿与面板数据不会留给下一个账号。 -->
        <RouterView v-slot="{ Component }">
          <KeepAlive :key="identityEpoch">
            <component :is="Component" />
          </KeepAlive>
        </RouterView>
      </div>
    </main>

    <LoginDialog />
  </div>
</template>
