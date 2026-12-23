/**
 * 管理面 API 客户端。
 *
 * 三条约定：
 * 1. 只打 `/admin/v1/*`（管理面），**不碰**网关业务面 `/v1/*`；
 * 2. 凭证放 localStorage，401 统一跳登录；
 * 3. 错误统一抛 `ApiError`，页面只关心 `message`。
 *
 * 字段命名：管理面响应统一 camelCase（`admin_schemas.ApiModel` 的 alias 约定）。
 * 因此下面对齐的是**接口契约**，不是库表列名。
 */

const TOKEN_KEY = 'llm-gw-console-token'

export class ApiError extends Error {
  status: number
  detail: unknown

  constructor(message: string, status: number, detail?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) ?? ''
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token)
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY)
}

type Query = Record<string, string | number | boolean | undefined | null>

function buildUrl(path: string, query?: Query): string {
  const url = new URL(path, window.location.origin)
  if (query) {
    for (const [key, value] of Object.entries(query)) {
      if (value === undefined || value === null || value === '') continue
      url.searchParams.set(key, String(value))
    }
  }
  return url.pathname + url.search
}

async function request<T>(
  method: string,
  path: string,
  options: { query?: Query; body?: unknown; raw?: boolean } = {},
): Promise<T> {
  const headers: Record<string, string> = {}
  const token = getToken()
  if (token) headers.Authorization = `Bearer ${token}`
  if (options.body !== undefined) headers['Content-Type'] = 'application/json'

  const response = await fetch(buildUrl(path, options.query), {
    method,
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  })

  if (response.status === 401) {
    // 401 有两种完全不同的含义，必须分开：
    //   · **带了 token 还是 401** → 凭证失效（被吊销、改密后 token_version 变了）→ 清 token 跳登录；
    //   · **没带 token 的 401** → 就是这次请求本身没通过认证，最典型的是登录时密码输错。
    // 早期这里不分青红皂白都报「登录已失效，请重新登录」，结果**密码输错也提示「登录已失效」**，
    // 用户会以为是系统把他踢了，而不是自己打错了密码 —— 这是很误导人的坑。
    if (token) {
      clearToken()
      throw new ApiError('登录已失效，请重新登录', 401)
    }
    let detail: unknown
    try {
      detail = await response.json()
    } catch {
      detail = await response.text()
    }
    throw new ApiError(formatDetail(detail, 401), 401, detail)
  }

  if (options.raw) {
    if (!response.ok) {
      throw new ApiError(await readError(response), response.status)
    }
    return (await response.text()) as unknown as T
  }

  if (!response.ok) {
    let detail: unknown
    try {
      detail = await response.json()
    } catch {
      detail = await response.text()
    }
    throw new ApiError(formatDetail(detail, response.status), response.status, detail)
  }

  if (response.status === 204) return undefined as T
  const text = await response.text()
  if (!text) return undefined as T
  try {
    return JSON.parse(text) as T
  } catch {
    return text as unknown as T
  }
}

async function readError(response: Response): Promise<string> {
  try {
    const text = await response.text()
    return text.slice(0, 300) || `HTTP ${response.status}`
  } catch {
    return `HTTP ${response.status}`
  }
}

function formatDetail(detail: unknown, status: number): string {
  if (typeof detail === 'string') return detail
  if (detail && typeof detail === 'object') {
    const record = detail as Record<string, unknown>
    if (typeof record.detail === 'string') return record.detail
    if (Array.isArray(record.detail)) {
      // FastAPI 校验错误：拼出「字段: 原因」
      return record.detail
        .map((item) => {
          if (item && typeof item === 'object') {
            const row = item as Record<string, unknown>
            const loc = Array.isArray(row.loc) ? row.loc.slice(1).join('.') : ''
            return `${loc}: ${String(row.msg ?? '')}`.trim()
          }
          return String(item)
        })
        .join('；')
    }
  }
  return `请求失败（HTTP ${status}）`
}

export const api = {
  get: <T>(path: string, query?: Query) => request<T>('GET', path, { query }),
  /**
   * 把一个分页列表接口**拉全**：后端 `pageSize` 上限是 200，超过就逐页拼。
   *
   * 只给「确实需要全量」的场景用：下拉选择器、跨页的集合运算（「哪些已存在」）、
   * 要按 id 反查的内存索引。**表格展示一律走真正的分页** ——
   * 以前两处写死 `pageSize: 200`，数据一多就是「拉不全还不报错」：
   * 第 201 条起静默消失，而 `total` 变了前端根本不看。
   */
  getAll: async <T>(path: string, query?: Query): Promise<T[]> => {
    const items: T[] = []
    let page = 1
    for (;;) {
      const res = await request<Paged<T>>('GET', path, {
        query: { ...query, page, pageSize: 200 },
      })
      items.push(...res.items)
      // 两个终止条件缺一不可：某页返回空（页码越界）说明没有下一页了，
      // 而 total 拿满说明够了 —— 只判 total 的话，total 不准时会一直翻下去。
      if (res.items.length === 0 || items.length >= res.total) return items
      page += 1
    }
  },
  post: <T>(path: string, body?: unknown, query?: Query) =>
    request<T>('POST', path, { body, query }),
  patch: <T>(path: string, body?: unknown) => request<T>('PATCH', path, { body }),
  del: <T>(path: string) => request<T>('DELETE', path),
  /** 导出类接口：返回原始文本（CSV） */
  getText: (path: string, query?: Query) => request<string>('GET', path, { query, raw: true }),
}

/* -------------------------------------------------------------------------- */
/* 领域类型                                                                     */
/* -------------------------------------------------------------------------- */
export interface AdminUser {
  id: number
  username: string
  displayName: string | null
  role: string
  enabled: boolean
  status: string
  lastLoginAt: string | null
  createdAt?: string | null
  permissions: string[]
  /** 仅本地开发免登录模式下为 true */
  authDisabled?: boolean
}

export interface LoginResponse {
  token: string
  /** Unix 秒级时间戳 */
  expiresAt: number
  user: AdminUser
  permissions: string[]
}

export interface PluginInfo {
  key: string
  displayName: string
  defaultBaseUrl: string | null
  requiresApiKey: boolean
  frameKind: string
}

/** `POST /admin/v1/providers/probe` 的结果：通不通 + 上游有哪些模型 */
export interface ProbeResult {
  ok: boolean
  plugin: string
  baseUrl: string
  latencyMs: number
  count: number
  models: string[]
  error: string | null
  hint: string
}

/** `POST /admin/v1/models/import` 的结果 */
export interface ImportResult {
  providerId: number
  providerName: string
  created: Array<{ id: number; modelName: string; upstreamModel: string }>
  createdCount: number
  skipped: string[]
  failed: Array<{ model: string; error: string }>
  configVersion: number
}

/** `POST /admin/v1/models/bulk-delete` 的结果（多选删除） */
export interface BulkDeleteResult {
  deleted: number
  /** 请求里有、但库里已经没有的 id（多选期间被别人删了）—— 不算错误，原样回报 */
  notFound: number[]
  configVersion: number
}

/** `GET /admin/v1/provider-presets`：常见上游的预填信息 */
export interface ProviderPreset {
  key: string
  label: string
  plugin: string
  baseUrl: string
  requiresApiKey: boolean
  keyHint: string
  note: string
}

/** `POST /admin/v1/quick-add` 的结果：一次建好供应商 + 模型实例 */
export interface QuickAddResult {
  provider: Provider
  created: Array<{ id: number; modelName: string; upstreamModel: string }>
  createdCount: number
  skipped: string[]
  failed: Array<{ model: string; error: string }>
  availableModels: string[]
  configVersion: number
}

export interface Provider {
  id: number
  name: string
  plugin: string
  pluginName: string
  baseUrl: string
  hasApiKey: boolean
  /** 掩码形式的上游密钥（末 4 位），明文永不回显 */
  apiKeyMask: string
  extra: Record<string, unknown>
  timeoutMs: number
  connectMs: number
  maxConns: number
  enabled: boolean
  /** healthy / degraded / down / unknown */
  healthState: string
  healthAt: string | null
  healthError: string | null
  remark: string | null
  modelCount: number
}

export interface ModelInstance {
  id: number
  providerId: number
  providerName: string
  providerEnabled: boolean
  plugin: string
  modelName: string
  upstreamModel: string
  weight: number
  priority: number
  enabled: boolean
  supportsStream: boolean
  maxTokensCap: number | null
  contextWindow: number | null
  unit: string
  priceIn: number
  priceOut: number
  currency: string
  healthState: string
  healthAt: string | null
  healthError: string | null
  p95TtftMs: number | null
  /** 旧版单项能力探测：强制函数调用（兼容字段，tool=强制 tool_choice） */
  supportsTools: boolean | null
  toolsProbeAt: string | null
  toolsProbeError: string | null
  /** 统一能力探测结果：chat/stream/tools/tools_auto/reasoning/json/vision */
  capabilities?: CapabilityProbeResult | null
  createdAt: string | null
  updatedAt: string | null
}

export type CapabilityStatus = 'supported' | 'unsupported' | 'unknown'

export interface CapabilityEntry {
  status: CapabilityStatus
  detail?: string | null
  latencyMs?: number | null
}

export interface CapabilityProbeResult {
  probedAt?: string | null
  results: Record<string, CapabilityEntry>
}

export interface CapabilityProbeResponse {
  modelId: number
  modelName: string
  upstreamModel: string
  capabilities: CapabilityProbeResult
  probedAt: string | null
  supportsTools: boolean | null
}

export interface CapabilityProbeBatch {
  total: number
  probedAt: string
  summary: Record<string, Record<string, number>>
  items: Array<{
    modelId: number
    modelName: string
    upstreamModel: string
    provider: string
    capabilities: CapabilityProbeResult
    probedAt: string | null
  }>
}

/** 单条模型的能力探测结果 */
export interface ToolsProbeResult {
  modelId: number
  modelName: string
  upstreamModel: string
  supportsTools: boolean | null
  detail: string | null
  probedAt?: string | null
}

/** 批量能力探测结果 */
export interface ToolsProbeBatch {
  total: number
  usable: number
  items: Array<{
    modelId: number
    modelName: string
    upstreamModel: string
    provider: string
    supportsTools: boolean | null
    detail: string | null
  }>
}

export interface ApiKeyRow {
  id: number
  name: string
  keyPrefix: string
  keyLast4: string
  masked: string
  status: string
  enabled: boolean
  rpmLimit: number
  tpmLimit: number
  monthlyTokenQuota: number
  concurrencyLimit: number
  allowedModels: string[] | null
  expiresAt: string | null
  remark: string | null
  ownerId: number | null
  lastUsedAt: string | null
  revokedAt: string | null
  createdAt: string | null
  /** 仅列表/详情返回：本月已用 token */
  monthTokensUsed?: number | null
  createdByName?: string | null
}

/** 创建密钥的响应：**唯一**一次出现明文（`key` 字段）。 */
export interface KeyCreated {
  key: string
  warning: string
  id: number
  name: string
  keyPrefix: string
  rpmLimit: number
  tpmLimit: number
  monthlyTokenQuota: number
  concurrencyLimit: number
  allowedModels: string[] | null
  expiresAt: string | null
}

export interface RequestLog {
  id: number
  traceId: string
  keyId: number | null
  keyPrefix: string | null
  modelName: string | null
  providerId: number | null
  providerName: string | null
  upstreamModel: string | null
  isStream: boolean
  status: string
  httpStatus: number
  errorCode: string | null
  errorMessage: string | null
  promptTokens: number
  completionTokens: number
  totalTokens: number
  usageSource: string
  ttftMs: number | null
  durationMs: number
  retryCount: number
  candidateIndex: number | null
  cost: number
  clientIp: string | null
  userAgent: string | null
  requestId: string | null
  clientAborted: boolean
  createdAt: string
}

export interface ConversationRow {
  id: number
  traceId: string
  keyId: number | null
  modelName: string | null
  messages: unknown
  responseText: string | null
  createdAt: string
}

export interface Paged<T> {
  items: T[]
  total: number
  page: number
  pageSize: number
  pages: number
}

export interface MetricsSnapshot {
  windowSec: number
  requests: number
  success: number
  errors: number
  errorRate: number
  clientAborted: number
  promptTokens: number
  completionTokens: number
  totalTokens: number
  cost: number
  streamRequests: number
  durationAvgMs: number | null
  ttftAvgMs: number | null
  ttftP50Ms: number | null
  ttftP95Ms: number | null
}

export interface ModelAggregate {
  modelName: string
  providerName: string | null
  requests: number
  success: number
  errors: number
  errorRate: number
  totalTokens: number
  cost: number
  ttftAvgMs: number | null
  ttftP95Ms: number | null
  avgDurationMs: number | null
}

export interface KeyAggregate {
  keyId: number | null
  keyPrefix: string | null
  requests: number
  totalTokens: number
  cost: number
}

export interface AlertEvent {
  id: number
  ruleId: number | null
  ruleName: string | null
  metric: string | null
  scopeType: string | null
  scopeValue: string | null
  value: number | null
  threshold: number | null
  severity: string
  message: string | null
  createdAt: string | null
}

export interface BreakerRow {
  key: string
  state: string
  failures: number
  cooldown_remaining_sec: number
  last_error: string | null
}

export interface Overview {
  window: string
  windowSec: number
  generatedAt: string
  metrics: MetricsSnapshot
  byModel: ModelAggregate[]
  byKey: KeyAggregate[]
  statusBreakdown: Array<{ status: string; requests: number }>
  gatewayRuntime: {
    reachable?: boolean
    error?: string
    activeStreams?: number
    totalStreams?: number
    ttftP95Ms?: number | null
    auditQueue?: Record<string, number | string | null>
    breakers?: BreakerRow[]
    inflight?: Record<string, number>
    counters?: Record<string, number>
    limiter?: { backend: string; degraded: boolean; reason?: string | null }
    scope?: string
  }
  /** 配置版本。写入后各实例在 GW_CONFIG_POLL_INTERVAL_SEC 内热加载，无需重启 */
  configVersion?: number
  /** 进程内后台任务的水位（配置重载 / 健康检查 / 告警 / 账单滚动 / 数据保留） */
  backgroundJobs?: {
    configReloads: number | null
    healthChecks: number | null
    alertsFired: number | null
    lastRollup: string | null
    purgedRows: number | null
    lastPurge: string | null
  } | null
  /** 数据保留策略（0 = 永久保留） */
  retention?: {
    logRetentionDays: number | null
    conversationRetentionDays: number | null
    note: string
  }
  protection?: Record<string, number | null>
  inventory: {
    providers: number
    providersEnabled: number
    providersUnhealthy: number
    models: number
    modelsEnabled: number
    keys: number
  }
  recentAlerts: AlertEvent[]
}

export interface BillingReport {
  range: { start: string; end: string }
  source: string
  summary: {
    requests: number
    success: number
    errors: number
    promptTokens: number
    completionTokens: number
    totalTokens: number
    cost: number
    currency: string
  }
  byDay: Array<{ statDate: string; requests: number; totalTokens: number; cost: number }>
  byKey: Array<{
    keyId: number
    keyName: string
    keyPrefix: string
    requests: number
    totalTokens: number
    cost: number
  }>
  byModel: Array<{
    modelName: string
    requests: number
    promptTokens: number
    completionTokens: number
    totalTokens: number
    cost: number
  }>
}

export interface MonthlyKeyUsage {
  keyId: number
  name: string
  keyPrefix: string
  status: string
  monthTokensUsed: number
  monthlyTokenQuota: number
  usageRatio: number | null
}

export interface MonthlyBilling {
  month: string
  range: { start: string; end: string }
  report: BillingReport
  keys: MonthlyKeyUsage[]
}

export interface AdminAuditRow {
  id: number
  actorId: number | null
  actorName: string | null
  action: string
  targetType: string | null
  targetId: string | null
  /** 已解析的 JSON（不是字符串） */
  before: unknown
  after: unknown
  result: string
  message: string | null
  clientIp: string | null
  createdAt: string
}

export interface PurgePreview {
  dryRun: boolean
  logRetentionDays: number
  conversationRetentionDays: number
  wouldDelete?: { requests: number; conversations: number }
  deleted?: { requests: number; conversations: number }
  note?: string
}

export interface AlertRule {
  id: number
  name: string
  metric: string
  scopeType: string
  scopeValue: string | null
  comparator: string
  threshold: number
  windowSec: number
  minSamples: number
  severity: string
  enabled: boolean
  createdAt?: string | null
  updatedAt?: string | null
}
