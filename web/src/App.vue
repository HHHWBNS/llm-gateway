<script setup lang="ts">
import { computed, onMounted } from 'vue'
import {
  Connection,
  Document,
  Key,
  Monitor,
  SwitchButton,
  User,
  Wallet,
} from '@element-plus/icons-vue'

import LoginView from './views/LoginView.vue'
import DashboardView from './views/DashboardView.vue'
import ProvidersView from './views/ProvidersView.vue'
import KeysView from './views/KeysView.vue'
import LogsView from './views/LogsView.vue'
import BillingView from './views/BillingView.vue'
import AccountsView from './views/AccountsView.vue'
import ToastStack from './components/ToastStack.vue'
import ConfirmDialog from './components/ConfirmDialog.vue'
import {
  bootstrapSession,
  clearSession,
  currentView,
  isAuthenticated,
  navigate,
  state,
  VIEWS,
} from './store'

const VIEW_COMPONENTS = {
  dashboard: DashboardView,
  providers: ProvidersView,
  keys: KeysView,
  logs: LogsView,
  billing: BillingView,
  accounts: AccountsView,
} as const

const VIEW_ICONS = {
  Monitor,
  Connection,
  Key,
  Document,
  Wallet,
  User,
} as const

const currentViewMeta = computed(() => VIEWS.find((view) => view.key === currentView.value))

onMounted(bootstrapSession)

function logout(): void {
  clearSession()
  navigate('dashboard')
}
</script>

<template>
  <div v-if="!state.bootstrapped" class="cp-login-wrap">
    <div class="cp-login-card cp-boot-card">正在加载控制台…</div>
  </div>

  <LoginView v-else-if="!isAuthenticated" />

  <div v-else class="cp-layout">
    <aside class="cp-sidebar">
      <div class="cp-brand">
        <div class="cp-brand-mark">L</div>
        <div class="cp-brand-text">
          <strong>LLM Gateway</strong>
          <small>管理控制台</small>
        </div>
      </div>

      <div class="cp-nav-section">导航</div>
      <nav class="cp-nav">
        <button
          v-for="view in VIEWS"
          :key="view.key"
          type="button"
          class="cp-nav-item"
          :class="{ active: currentView === view.key }"
          @click="navigate(view.key)"
        >
          <el-icon class="cp-nav-icon">
            <component :is="VIEW_ICONS[view.icon]" />
          </el-icon>
          <span>{{ view.label }}</span>
        </button>
      </nav>

      <div class="cp-sidebar-foot">
        <div class="cp-user-card">
          <div class="cp-avatar">{{ (state.user?.username || 'U').slice(0, 1).toUpperCase() }}</div>
          <div class="cp-user-meta">
            <strong>{{ state.user?.username }}</strong>
            <span>{{ state.authDisabled ? '本地免登录' : state.user?.role }}</span>
          </div>
          <button v-if="!state.authDisabled" type="button" class="cp-logout-btn" title="退出登录" @click="logout">
            <el-icon><SwitchButton /></el-icon>
          </button>
        </div>
        <div v-if="state.authDisabled" class="cp-local-mode-tag">免登录模式</div>
      </div>
    </aside>

    <div class="cp-main">
      <header class="cp-topbar">
        <div class="cp-breadcrumb">
          <span class="cp-breadcrumb-root">控制台</span>
          <span class="cp-breadcrumb-sep">/</span>
          <strong>{{ currentViewMeta?.label }}</strong>
        </div>
        <div class="cp-topbar-right">
          <span class="cp-topbar-status"><i /> 运行中</span>
          <span class="cp-topbar-sep" />
          <span class="cp-topbar-meta">/admin/v1</span>
          <span class="cp-topbar-user">{{ state.user?.displayName || state.user?.username }}</span>
        </div>
      </header>

      <main class="cp-content">
        <div class="cp-page">
          <component :is="VIEW_COMPONENTS[currentView]" />
        </div>
      </main>
    </div>
  </div>

  <!-- 全局 UI：**唯一**的提示出口 + 唯一的确认框。
       刻意放在 `v-else` 布局之外 —— 登录失败、密码输错这些提示发生在未登录页，
       挂在布局里的话它们会被 `v-if` 一起渲染掉，用户点了「登录」却什么都没看到。 -->
  <ToastStack />
  <ConfirmDialog />
</template>
