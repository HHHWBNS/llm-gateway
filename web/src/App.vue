<script setup lang="ts">
import { computed, onMounted } from 'vue'
import {
  CircleCheck,
  CircleClose,
  CloseBold,
  Connection,
  Document,
  InfoFilled,
  Key,
  Monitor,
  SwitchButton,
  User,
  Wallet,
  Warning,
} from '@element-plus/icons-vue'

import LoginView from './views/LoginView.vue'
import DashboardView from './views/DashboardView.vue'
import ProvidersView from './views/ProvidersView.vue'
import KeysView from './views/KeysView.vue'
import LogsView from './views/LogsView.vue'
import BillingView from './views/BillingView.vue'
import AccountsView from './views/AccountsView.vue'
import {
  bootstrapSession,
  clearSession,
  currentView,
  dismissToast,
  isAuthenticated,
  navigate,
  state,
  toasts,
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

const TOAST_ICONS = {
  success: CircleCheck,
  error: CircleClose,
  warning: Warning,
  info: InfoFilled,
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

    <div class="cp-toast-stack" aria-live="polite">
      <transition-group name="cp-toast">
        <div
          v-for="item in toasts"
          :key="item.id"
          class="cp-toast-bubble"
          :class="item.type"
          role="alert"
        >
          <div class="cp-toast-icon">
            <el-icon><component :is="TOAST_ICONS[item.type]" /></el-icon>
          </div>
          <div class="cp-toast-body">
            <strong>{{ item.title }}</strong>
            <span>{{ item.message }}</span>
          </div>
          <button
            type="button"
            class="cp-toast-close"
            aria-label="关闭提示"
            @click="dismissToast(item.id)"
          >
            <el-icon><CloseBold /></el-icon>
          </button>
        </div>
      </transition-group>
    </div>
  </div>
</template>
