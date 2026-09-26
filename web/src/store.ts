/**
 * 应用状态与极简路由。
 *
 * 刻意不引入 vue-router：控制台只有 6 个平级页面、没有嵌套路由与守卫需求，
 * 用 hash + ref 就能表达，还少一个依赖。
 */
import { computed, reactive, ref } from 'vue'

import { api, clearToken, getToken, type AdminUser, type LoginResponse } from './api'

export const VIEWS = [
  { key: 'dashboard', label: '监控大盘', permission: 'read' },
  { key: 'providers', label: '模型管理', permission: 'read' },
  { key: 'keys', label: 'API 密钥', permission: 'read' },
  { key: 'logs', label: '审计日志', permission: 'read' },
  { key: 'billing', label: '账单计量', permission: 'read' },
  { key: 'accounts', label: '账号与权限', permission: 'read' },
] as const

export type ViewKey = (typeof VIEWS)[number]['key']

export const state = reactive({
  user: null as AdminUser | null,
  permissions: [] as string[],
  bootstrapped: false,
})

export const currentView = ref<ViewKey>('dashboard')
export const toastMessage = ref('')
export const loading = ref(false)

export const isAuthenticated = computed(() => Boolean(state.user))

export function can(permission: string): boolean {
  return state.permissions.includes(permission)
}

export function setSession(payload: LoginResponse): void {
  state.user = payload.user
  state.permissions = payload.permissions
}

export function clearSession(): void {
  state.user = null
  state.permissions = []
  clearToken()
}

/** 从 URL hash 读视图，保证刷新后停在原页面且可分享链接。 */
function readHash(): ViewKey {
  const raw = window.location.hash.replace(/^#\/?/, '').trim()
  const found = VIEWS.find((view) => view.key === raw)
  return found ? found.key : 'dashboard'
}

export function navigate(view: ViewKey): void {
  currentView.value = view
  window.location.hash = `#/${view}`
}

export function showToast(message: string): void {
  toastMessage.value = message
  window.setTimeout(() => {
    if (toastMessage.value === message) toastMessage.value = ''
  }, 3600)
}

/** 启动时用本地 token 换一次 /auth/me，避免刷新后误判为未登录。 */
export async function bootstrapSession(): Promise<void> {
  window.addEventListener('hashchange', () => {
    currentView.value = readHash()
  })
  currentView.value = readHash()

  if (!getToken()) {
    state.bootstrapped = true
    return
  }
  try {
    const me = await api.get<AdminUser>('/admin/v1/auth/me')
    state.user = me
    state.permissions = me.permissions
  } catch {
    clearSession()
  } finally {
    state.bootstrapped = true
  }
}
