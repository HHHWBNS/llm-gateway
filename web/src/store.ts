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

/** 弹出气泡消息：成功/失败/警告/信息统一**顶部居中**冒泡，自动消失。
 *
 * 为什么居中不靠右：右上角是页面标题与操作按钮区，提示压在那里
 * 会把要点的东西盖住。 */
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

/* ------------------------------ 居中确认框 ------------------------------ */

export interface ConfirmState {
  visible: boolean
  title: string
  message: string
  confirmText: string
  cancelText: string
  /** 确认按钮标红：调用这里的全是删除 / 吊销 / 清零 / 重置这类不可逆动作 */
  danger: boolean
}

/** 全局唯一 —— 同时只允许一个确认框在场。 */
export const confirmState = reactive<ConfirmState>({
  visible: false,
  title: '',
  message: '',
  confirmText: '确认',
  cancelText: '取消',
  danger: true,
})

let confirmSettle: ((value: boolean) => void) | null = null

/**
 * 居中的弹出确认框，用在**不可逆**动作上（删除 / 吊销 / 清零 / 重置 / 改名）。
 *
 * 为什么不是右上角冒泡：确认框挤在角落会盖住页头的操作按钮，
 * 而且「等你表态的事」和「已经发生的事」不该长得一样 ——
 * 前者要显眼、要挡住你继续操作，后者扫一眼就该过去。
 *
 * 为什么不用 `window.confirm`：原生模态样式不受控、塞不下上下文、阻塞主线程。
 *
 * 取消有三条路，方向都一样安全：点「取消」、点遮罩、按 Esc —— 都返回 false。
 * **没有超时**：模态就该等人表态，不该自己消失。
 */
export function confirmDialog(
  message: string,
  options: {
    title?: string
    confirmText?: string
    cancelText?: string
    danger?: boolean
  } = {},
): Promise<boolean> {
  // 先把上一个未表态的取消掉，否则它的调用方会一直悬着
  settleConfirm(false)
  return new Promise<boolean>((resolve) => {
    confirmSettle = resolve
    confirmState.visible = true
    confirmState.title = options.title ?? '请确认'
    confirmState.message = message
    confirmState.confirmText = options.confirmText ?? '确认'
    confirmState.cancelText = options.cancelText ?? '取消'
    confirmState.danger = options.danger ?? true
  })
}

/** 收起确认框并把结果交回给等待中的调用方。点确认 / 取消 / 遮罩 / Esc 都走这里。 */
export function settleConfirm(value: boolean): void {
  confirmState.visible = false
  const settle = confirmSettle
  confirmSettle = null
  settle?.(value)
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
