<script setup lang="ts">
import { onMounted } from 'vue'

import LoginView from './views/LoginView.vue'
import DashboardView from './views/DashboardView.vue'
import ProvidersView from './views/ProvidersView.vue'
import KeysView from './views/KeysView.vue'
import LogsView from './views/LogsView.vue'
import BillingView from './views/BillingView.vue'
import AccountsView from './views/AccountsView.vue'
import { bootstrapSession, clearSession, currentView, isAuthenticated, navigate, state, toastMessage, VIEWS } from './store'

const VIEW_COMPONENTS = {
  dashboard: DashboardView,
  providers: ProvidersView,
  keys: KeysView,
  logs: LogsView,
  billing: BillingView,
  accounts: AccountsView,
} as const

onMounted(bootstrapSession)

function logout(): void {
  clearSession()
  navigate('dashboard')
}
</script>

<template>
  <div v-if="!state.bootstrapped" class="cp-login-wrap">
    <div class="cp-login-card">正在加载控制台…</div>
  </div>

  <LoginView v-else-if="!isAuthenticated" />

  <div v-else class="cp-layout">
    <aside class="cp-sidebar">
      <div class="cp-brand">
        LLM 网关控制台
        <small>独立前端 · 只调用 /admin/v1</small>
      </div>
      <div
        v-for="view in VIEWS"
        :key="view.key"
        class="cp-nav-item"
        :class="{ active: currentView === view.key }"
        @click="navigate(view.key)"
      >
        {{ view.label }}
      </div>
      <div class="cp-spacer" />
      <div class="cp-nav-item" @click="logout">退出登录</div>
    </aside>

    <main class="cp-main">
      <header class="cp-topbar">
        <div>
          <strong>{{ VIEWS.find((v) => v.key === currentView)?.label }}</strong>
          <span class="cp-tag dim" style="margin-left: 10px">{{ state.user?.role }}</span>
        </div>
        <div class="cp-row">
          <span class="cp-tag dim">{{ state.user?.username }}</span>
          <span style="color: var(--cp-text-dim); font-size: 12px">
            操作会以你的账号写入审计
          </span>
        </div>
      </header>

      <section class="cp-content">
        <component :is="VIEW_COMPONENTS[currentView]" />
      </section>
    </main>

    <div v-if="toastMessage" class="cp-toast">{{ toastMessage }}</div>
  </div>
</template>

<style scoped>
.cp-toast {
  position: fixed;
  right: 20px;
  bottom: 20px;
  max-width: 420px;
  background: var(--cp-panel-2);
  border: 1px solid var(--cp-border);
  border-left: 3px solid var(--cp-accent);
  border-radius: 8px;
  padding: 12px 16px;
  font-size: 13px;
  line-height: 1.6;
  box-shadow: 0 8px 28px rgba(0, 0, 0, 0.4);
  z-index: 3000;
}
</style>
