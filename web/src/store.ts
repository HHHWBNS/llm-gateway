/**
 * 应用状态、轻量路由与全局消息气泡（Toast）。
 *
 * 刻意不引入 vue-router：控制台只有 6 个平级页面、没有嵌套路由与守卫需求，
 * 用 hash + ref 就能表达，还少一个依赖文件。
 */
import { computed, reactive, ref } from 'vue'

import { api, clearToken, type AdminUser, type LoginResponse } from './api'

export const VIEWS = [
  { key: 'dashboard', label: '监控大盘', permission: 'read', icon: 'Monitor' },
  { key: 'providers', label: '模型管理', permission: 'read', icon: 'Connection' },
  { key: 'keys', label: 'API 密钥', permission: 'read', icon: 'Key' },
  { key: 'logs', label: '审计日志', permission: 'read', icon: 'Document' },
  { key: 'billing', label: '账单计量', permission: 'read', icon: 'Wallet' },
  { key: 'accounts', label: '账号与权限', permission: 'read', icon: 'User' },
] as const

export type ViewKey = (typeof VIEWS)[number]['key']

export type ToastType = 'success' | 'error' | 'warning' | 'info'

export interface ToastItem {
  id: number
  type: ToastType
  title: string
  message: string
}

export const state = reactive({
  user: null as AdminUser | null,
  permissions: [] as string[],
  bootstrapped: false,
  authDisabled: false,
})

export const currentView = ref<ViewKey>('dashboard')
export const toasts = ref<ToastItem[]>([])
export const loading = ref(false)

export const isAuthenticated = computed(() => Boolean(state.user))

export function can(permission: string): boolean {
  return state.permissions.includes(permission)
}

let toastSeq = 0

const TOAST_TITLES: Record<ToastType, string> = {
  success: '操作成功',
  error: '请求异常',
  warning: '请注意',
  info: '提示',
}

/** 弹出气泡消息：错误/警告/成功/提示统一从右上角冒泡，并自动消失。 */
export function showToast(
  message: string,
  type: ToastType = 'success',
  options: { title?: string; duration?: number } = {},
): void {
  const id = ++toastSeq
  const duration =
    options.duration ?? (type === 'error' ? 6500 : type === 'warning' ? 4800 : 3200)
  toasts.value = [
    ...toasts.value.slice(-3),
    { id, type, title: options.title ?? TOAST_TITLES[type], message },
  ]
  window.setTimeout(() => dismissToast(id), duration)
}

export function dismissToast(id: number): void {
  toasts.value = toasts.value.filter((item) => item.id !== id)
}

export function setSession(payload: LoginResponse): void {
  state.user = payload.user
  state.permissions = payload.permissions
  state.authDisabled = false
}

export function clearSession(): void {
  state.user = null
  state.permissions = []
  state.authDisabled = false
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

/** 启动时用本地 token 换一次 /auth/me；无 token 也询问一次以支持仅本地开发的免登录模式。 */
export async function bootstrapSession(): Promise<void> {
  window.addEventListener('hashchange', () => {
    currentView.value = readHash()
  })
  currentView.value = readHash()

  try {
    const me = await api.get<AdminUser>('/admin/v1/auth/me')
    state.user = me
    state.permissions = me.permissions
    state.authDisabled = Boolean(me.authDisabled)
  } catch {
    clearSession()
  } finally {
    state.bootstrapped = true
  }
}
