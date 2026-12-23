<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'

import {
  api,
  type BulkDeleteResult,
  type CapabilityEntry,
  type CapabilityProbeBatch,
  type CapabilityProbeResponse,
  type ImportResult,
  type ModelInstance,
  type Paged,
  type PluginInfo,
  type ProbeResult,
  type Provider,
  type ProviderPreset,
  type QuickAddResult,
} from '../api'
import { confirmDialog, showToast, state } from '../store'
import { QuestionFilled } from '@element-plus/icons-vue'
import ProviderLogo from '../components/ProviderLogo.vue'

const providers = ref<Provider[]>([])
/** 模型实例**只有当前页** —— 分页是服务端的，翻页/搜索都重新打接口。 */
const models = ref<ModelInstance[]>([])
const plugins = ref<PluginInfo[]>([])
/** 供应商 + 插件的加载态（模型实例表有自己的 `modelLoading`，翻页不该让供应商表也转圈） */
const loading = ref(false)
const modelLoading = ref(false)
const canWrite = computed(() => state.permissions.includes('model.write'))
const providerKeyword = ref('')
const modelKeyword = ref('')

/** 模型实例表的分页参数。
 *
 * 以前是 `pageSize: 200` 写死 + 客户端过滤，两个坑叠在一起：
 *   ① 后端 `pageSize` 上限就是 200 —— 第 201 条起**静默消失**，不报错、不提示，
 *      `total` 变了但前端根本不看 `total`；
 *   ② 搜索是在「已加载的那 200 条」里搜，不是全库搜 —— 搜不到会让人以为没配过。
 * 现在翻页和搜索都交给后端。 */
const modelPageNo = ref(1)
const modelPageSize = ref(50)
const modelTotal = ref(0)

/** 供应商保持**客户端**过滤：它全量在内存里（见 load），而且只有几十条的量级。 */
const filteredProviders = computed(() => {
  const kw = providerKeyword.value.trim().toLowerCase()
  if (!kw) return providers.value
  return providers.value.filter((p) =>
    [p.name, p.pluginName, p.baseUrl, p.remark ?? ''].some((text) => text.toLowerCase().includes(kw)),
  )
})

/** 搜索已下放后端，所以要防抖：每敲一个字母打一次接口会把管理面打爆。
 *  同时把页码拨回第 1 页 —— 停在第 5 页搜一个只在第 1 页命中的词，会看到一张空表。 */
let modelSearchTimer: ReturnType<typeof setTimeout> | undefined
watch(modelKeyword, () => {
  clearTimeout(modelSearchTimer)
  modelSearchTimer = setTimeout(() => {
    modelPageNo.value = 1
    void loadModels()
  }, 300)
})

/** 按 id 找供应商：模型实例表里只有 providerId，商标要认域名/插件得把记录捞出来。
 *  表格是纯展示，找不到就退回只用名字匹配（商标库有名字关键词兜底）。 */
function providerOf(id: number): Provider | undefined {
  return providers.value.find((p) => p.id === id)
}

/** 插件默认上游地址 —— 用来省掉「去翻文档记 baseUrl」。
    来源是后端 `/plugins` 里各适配器自己声明的 defaultBaseUrl，不在这里硬编码。 */
function defaultBaseUrl(pluginKey: string): string {
  return plugins.value.find((p) => p.key === pluginKey)?.defaultBaseUrl ?? ''
}

/* ---------------- 快速接入（像 IDE 里加模型那样） ---------------- */
const quickDialog = ref(false)
const presets = ref<ProviderPreset[]>([])
const quick = reactive({
  preset: 'deepseek',
  baseUrl: '',
  apiKey: '',
  name: '',
  models: [] as string[],
})
const quickProbing = ref(false)
const quickSaving = ref(false)
const quickProbe = ref<ProbeResult | null>(null)

function currentPreset(): ProviderPreset | undefined {
  return presets.value.find((p) => p.key === quick.preset)
}

function onPresetChange(): void {
  const preset = currentPreset()
  quick.baseUrl = preset?.baseUrl ?? ''
  quick.name = preset && preset.key !== 'custom' ? preset.key : ''
  quick.models = []
  quickProbe.value = null
}

async function openQuick(): Promise<void> {
  quickDialog.value = true
  quickProbe.value = null
  if (!presets.value.length) {
    try {
      presets.value = await api.get<ProviderPreset[]>('/admin/v1/provider-presets')
    } catch {
      presets.value = []
    }
  }
  if (!quick.baseUrl) onPresetChange()
}

async function quickFetchModels(): Promise<void> {
  const preset = currentPreset()
  if (!quick.baseUrl) {
    showToast('先选一家上游（或填地址）', 'warning')
    return
  }
  quickProbing.value = true
  quickProbe.value = null
  try {
    quickProbe.value = await api.post<ProbeResult>('/admin/v1/providers/probe', {
      plugin: preset?.plugin ?? 'openai',
      baseUrl: quick.baseUrl,
      apiKey: quick.apiKey || undefined,
    })
    if (quickProbe.value.ok) {
      // 默认选中第一个：多数人就是要把这家模型接进来，勾一个就能保存
      quick.models = quickProbe.value.models.slice(0, 1)
    }
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '拉取失败', 'error')
  } finally {
    quickProbing.value = false
  }
}

async function quickSave(): Promise<void> {
  if (!quick.models.length) {
    showToast('至少选一个模型', 'warning')
    return
  }
  quickSaving.value = true
  try {
    const preset = currentPreset()
    const result = await api.post<QuickAddResult>('/admin/v1/quick-add', {
      preset: quick.preset,
      name: quick.name || undefined,
      plugin: preset?.plugin ?? 'openai',
      baseUrl: quick.baseUrl,
      apiKey: quick.apiKey || undefined,
      models: quick.models,
    })
    const parts = [`已接入「${result.provider.name}」，建了 ${result.createdCount} 个模型`]
    if (result.skipped.length) parts.push(`跳过 ${result.skipped.length} 个已存在`)
    showToast(parts.join('，'))
    quickDialog.value = false
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '接入失败', 'error')
  } finally {
    quickSaving.value = false
  }
}

/* ---------------- 供应商 ---------------- */
const providerDialog = ref(false)
const editingProvider = ref<Provider | null>(null)
const providerForm = reactive({
  name: '',
  plugin: 'openai',
  baseUrl: '',
  apiKey: '',
  timeoutMs: 300000,
  connectMs: 10000,
  maxConns: 64,
  enabled: true,
})

/** 表单里的地址是用户自己填过、还是被自动填的 —— 决定换插件时要不要覆盖它 */
const baseUrlTouched = ref(false)

function onPluginChange(pluginKey: string): void {
  if (baseUrlTouched.value && providerForm.baseUrl) return
  providerForm.baseUrl = defaultBaseUrl(pluginKey)
  baseUrlTouched.value = false
}

function fillDefaultBaseUrl(): void {
  providerForm.baseUrl = defaultBaseUrl(providerForm.plugin)
  baseUrlTouched.value = false
  showToast('已填入该插件的默认上游地址')
}

/* ---- 探测：不先保存也能用，直接在表单上调 ---- */
const probing = ref(false)
const probeResult = ref<ProbeResult | null>(null)

async function probeProvider(): Promise<void> {
  if (!providerForm.baseUrl) {
    showToast('先填上游地址（或点右边的「用默认地址」）', 'warning')
    return
  }
  probing.value = true
  probeResult.value = null
  try {
    probeResult.value = await api.post<ProbeResult>('/admin/v1/providers/probe', {
      plugin: providerForm.plugin,
      baseUrl: providerForm.baseUrl,
      // 编辑时留空 = 用库里已存的密钥；新建时必须填
      apiKey: providerForm.apiKey || undefined,
      providerId: editingProvider.value?.id,
    })
    if (probeResult.value.ok) {
      showToast(`连通正常，发现 ${probeResult.value.count} 个模型（${probeResult.value.latencyMs}ms）`)
    } else {
      showToast('探测失败，看下面的原因', 'warning')
    }
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '探测失败', 'error')
  } finally {
    probing.value = false
  }
}

function openProvider(row?: Provider): void {
  editingProvider.value = row ?? null
  providerForm.name = row?.name ?? ''
  providerForm.plugin = row?.plugin ?? 'openai'
  providerForm.baseUrl = row?.baseUrl ?? defaultBaseUrl(providerForm.plugin)
  baseUrlTouched.value = Boolean(row?.baseUrl)
  providerForm.apiKey = ''
  providerForm.timeoutMs = row?.timeoutMs ?? 300000
  providerForm.connectMs = row?.connectMs ?? 10000
  providerForm.maxConns = row?.maxConns ?? 64
  providerForm.enabled = row?.enabled ?? true
  probeResult.value = null
  providerDialog.value = true
}

async function saveProvider(): Promise<void> {
  const body: Record<string, unknown> = {
    name: providerForm.name,
    plugin: providerForm.plugin,
    baseUrl: providerForm.baseUrl,
    timeoutMs: providerForm.timeoutMs,
    connectMs: providerForm.connectMs,
    maxConns: providerForm.maxConns,
    enabled: providerForm.enabled,
  }
  if (providerForm.apiKey) body.apiKey = providerForm.apiKey
  try {
    if (editingProvider.value) {
      await api.patch(`/admin/v1/providers/${editingProvider.value.id}`, body)
    } else {
      await api.post('/admin/v1/providers', body)
    }
    providerDialog.value = false
    showToast('供应商已保存')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '保存失败', 'error')
  }
}

async function removeProvider(row: Provider): Promise<void> {
  const ok = await confirmDialog(
    `确认删除供应商「${row.name}」？\n其下的 ${row.modelCount} 条模型实例会一并删除。`,
    { confirmText: '删除', title: '删除供应商' },
  )
  if (!ok) return
  try {
    const result = await api.del<{ deletedModels: number; configVersion: number }>(
      `/admin/v1/providers/${row.id}`,
    )
    // 同库同进程：删掉就是删掉了，不存在「本地删了但网关没收到」的中间态
    showToast(`已删除（连带 ${result.deletedModels} 条模型实例，配置版本 → ${result.configVersion}）`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '删除失败', 'error')
  }
}

/** 正在探活的供应商行 id（0 = 没有）。行内「探活」是同步接口，不加锁用户会连点重发。 */
const healthRowId = ref(0)

async function checkHealth(row: Provider): Promise<void> {
  if (healthRowId.value) return
  healthRowId.value = row.id
  try {
    const result = await api.post<{ state: string; error: string | null }>(
      `/admin/v1/providers/${row.id}/health`,
    )
    showToast(`健康检查：${healthLabel(result.state)}${result.error ? `（${result.error}）` : ''}`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '健康检查失败', 'error')
  } finally {
    healthRowId.value = 0
  }
}

/* ---------------- 从上游导入模型 ---------------- */
const importDialog = ref(false)
const importProviderId = ref(0)
const importProbe = ref<ProbeResult | null>(null)
const importSelected = ref<string[]>([])
const importBusy = ref(false)
/** 该供应商已建过的对外模型名 —— 界面上直接灰掉，省得勾完才发现后端全跳过了 */
const importKnown = ref<Set<string>>(new Set())
/** 对清单做本地过滤：198 个里挑几个，光靠一条 240px 的滚动条是挑不动的 */
const importKeyword = ref('')
/** 默认只看「疑似对话模型」—— 其它那批在这个网关里根本调不通 */
const importHideOther = ref(true)
const importDefaults = reactive({
  priority: 100,
  weight: 100,
  /** 默认**停用**：导入 ≠ 上线。调不通的模型一旦启用就会参与调度、污染故障转移。
   *  正确路径是 导入 → 批量探测能力 → 只启用探测通过的。 */
  enabled: false,
})

/** 上游 `/models` 给的是「这个账号能碰的**全部**模型」，不是「对话模型」：
 *  DashScope 一个账号就有 `speech-02-*`(ASR)、`cosyvoice`/`qwen-tts`(TTS)、
 *  `text-embedding-*`(向量)、`qwen-image`/`wan2.2`(生图)……
 *  而这是个 chat-completion 网关，那些调用一律打不通。
 *  上游不返回类型元数据，只能按名字判；**判错了也不丢** ——
 *  「其它」组照样显示、可手动勾，这里只决定「默认展示/默认勾谁」。 */
const NON_CHAT_RE =
  /(speech|asr|tts|audio|voice|sound|music|song|sambert|cosyvoice|paraformer|transcribe|whisper|embedding|embed|rerank|sparse|text2vec|vector|image|img|draw|diffusion|dalle|veo|ocr|caption|video|t2v|i2v|moderation)/i

function isLikelyChatModel(name: string): boolean {
  return !NON_CHAT_RE.test(name)
}

/** 当前搜索词命中的清单（还没分组） */
const importMatched = computed(() => {
  const list = importProbe.value?.models ?? []
  const kw = importKeyword.value.trim().toLowerCase()
  if (!kw) return list
  return list.filter((name) => name.toLowerCase().includes(kw))
})
const importMatchedChat = computed(() => importMatched.value.filter(isLikelyChatModel))
const importMatchedOther = computed(() => importMatched.value.filter((n) => !isLikelyChatModel(n)))
/** 统计行用的是**全量**数字（不受搜索影响），否则「上游 198」会随着搜索变来变去 */
const importChatTotal = computed(
  () => (importProbe.value?.models ?? []).filter(isLikelyChatModel).length,
)
const importOtherTotal = computed(
  () => (importProbe.value?.models ?? []).length - importChatTotal.value,
)

/** 「选中当前 N 个」只作用于**筛选结果**，不碰筛选之外的 ——
 *  这是「全量导入」翻车的根源：勾选范围必须永远等于屏幕上看得见的范围。 */
function selectImportVisible(): void {
  const names = importHideOther.value ? importMatchedChat.value : importMatched.value
  importSelected.value = [...new Set([...importSelected.value, ...names])]
}

function clearImportSelection(): void {
  importSelected.value = []
}

/** 还没有供应商时，「导入模型 / 手动加模型」两条路都走不通（下拉是空的、保存也找不到上游）。
 *  与其让人打开一个填不了的对话框，不如直接把人送去「快速接入」。返回 true = 已经改道，调用方直接 return。 */
function needProviderFirst(): boolean {
  if (providers.value.length) return false
  showToast('还没有供应商，先用「快速接入」建一个', 'warning')
  void openQuick()
  return true
}

/** 打开导入对话框：选了供应商就立刻探一次，省掉一次点击 */
async function openImport(providerId?: number): Promise<void> {
  if (needProviderFirst()) return
  importProviderId.value = providerId ?? providers.value[0]?.id ?? 0
  importSelected.value = []
  importProbe.value = null
  importKnown.value = new Set()
  importKeyword.value = ''
  importHideOther.value = true
  importDefaults.priority = 100
  importDefaults.weight = 100
  // 默认停用（导入 ≠ 上线），每次打开都回到这个安全值，免得上次顺手开了就一路沿用
  importDefaults.enabled = false
  importDialog.value = true
  if (importProviderId.value) await probeForImport()
}

async function probeForImport(): Promise<void> {
  if (!importProviderId.value) {
    showToast('先选一个供应商', 'warning')
    return
  }
  importBusy.value = true
  importProbe.value = null
  try {
    // providerId + 不传 apiKey = 用库里已存的密钥探测
    importProbe.value = await api.post<ProbeResult>('/admin/v1/providers/probe', {
      plugin: providers.value.find((p) => p.id === importProviderId.value)?.plugin ?? 'openai',
      baseUrl: providers.value.find((p) => p.id === importProviderId.value)?.baseUrl ?? '',
      providerId: importProviderId.value,
    })
    if (importProbe.value.ok) {
      // 「哪些已建过」是**跨页**的集合运算，不能拿当前页的 models.value 算 ——
      // 分页后它只有 50 条，标记会漏。
      const existing = await api.getAll<ModelInstance>('/admin/v1/models', {
        providerId: importProviderId.value,
      })
      importKnown.value = new Set(existing.map((m) => m.modelName))
      // **一个都不默认勾**。以前这里默认勾中「所有未建过的」，打开对话框就是 198 个、
      // 点一下全进去 —— 而上游清单里大半是 TTS/ASR/向量/生图，在这个网关里调不通。
      // 勾选权交回给人，配上面的过滤框慢慢挑。
      importSelected.value = []
    }
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '拉取失败', 'error')
  } finally {
    importBusy.value = false
  }
}

async function doImport(): Promise<void> {
  if (!importSelected.value.length) {
    showToast('先勾选要导入的模型', 'warning')
    return
  }
  importBusy.value = true
  try {
    const result = await api.post<ImportResult>('/admin/v1/models/import', {
      providerId: importProviderId.value,
      upstreamModels: importSelected.value,
      priority: importDefaults.priority,
      weight: importDefaults.weight,
      enabled: importDefaults.enabled,
    })
    const parts = [`已建 ${result.createdCount} 条`]
    if (!importDefaults.enabled) parts.push('停用状态，探测通过后再启用')
    if (result.skipped.length) parts.push(`跳过已存在 ${result.skipped.length} 条`)
    if (result.failed.length) parts.push(`失败 ${result.failed.length} 条`)
    showToast(parts.join('，'), result.failed.length ? 'warning' : 'success')
    importDialog.value = false
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '导入失败', 'error')
  } finally {
    importBusy.value = false
  }
}

/* ---------------- 模型实例 ---------------- */
const modelDialog = ref(false)
const editingModel = ref<ModelInstance | null>(null)
const modelForm = reactive({
  providerId: 0,
  modelName: '',
  upstreamModel: '',
  weight: 100,
  priority: 100,
  enabled: true,
  supportsStream: true,
})

/** 「对外模型名」是否被人工改过：没改过就让它跟着上游名走 */
const modelNameTouched = ref(false)

/** 从上游选模型时，把「对外模型名」也一并填上（大多数人就想保持一致）。
 *
 *  **为什么要「没被人工改过才填」**：对外模型名是调用方请求时用的名字，
 *  改成跟上游一致会把已经对接好的调用方打断。所以只在「新建 + 用户还没自己填过」
 *  时才自动跟随 —— 帮人填对，但不擅自动已经定下来的名字。
 */
function syncModelNameFromUpstream(): void {
  if (!modelNameTouched.value && modelForm.upstreamModel) {
    modelForm.modelName = modelForm.upstreamModel
  }
}

function onModelNameTyped(): void {
  modelNameTouched.value = true
}

/* ---------------- 能力探测：能不能被「强制函数调用」的调用方用 ---------------- */
const CAPABILITY_META = [
  { key: 'chat', label: '对话' },
  { key: 'stream', label: '流式' },
  { key: 'tools', label: '工具' },
  { key: 'tools_auto', label: '自动工具' },
  { key: 'reasoning', label: '推理' },
  { key: 'json', label: 'JSON' },
  { key: 'vision', label: '视觉' },
] as const

const capabilityProbingId = ref<number | null>(null)
const capabilityProbingAll = ref(false)
const capabilityDialog = ref(false)
const capabilityModel = ref<ModelInstance | null>(null)

function capEntry(row: ModelInstance, key: string): CapabilityEntry | null {
  const entry = row.capabilities?.results?.[key]
  if (entry) return entry
  // 兼容旧版只探测过强制函数调用的数据
  if (key === 'tools' && row.supportsTools !== null && row.supportsTools !== undefined) {
    return {
      status: row.supportsTools ? 'supported' : 'unsupported',
      detail: row.toolsProbeError,
      latencyMs: null,
    }
  }
  return null
}

function capStatusLabel(entry: CapabilityEntry | null): string {
  if (!entry) return '未探测'
  if (entry.status === 'supported') return '支持'
  if (entry.status === 'unsupported') return '不支持'
  return '无法判定'
}

function capClass(entry: CapabilityEntry | null): string {
  if (!entry) return 'dim'
  if (entry.status === 'supported') return 'ok'
  if (entry.status === 'unsupported') return 'err'
  return 'warn'
}

function capTitle(row: ModelInstance, label: string, key: string): string {
  const entry = capEntry(row, key)
  const parts = [`${label}：${capStatusLabel(entry)}`]
  if (entry?.detail) parts.push(entry.detail)
  if (entry?.latencyMs !== null && entry?.latencyMs !== undefined) {
    parts.push(`${entry.latencyMs}ms`)
  }
  return parts.join(' · ')
}

const capabilityRows = computed(() => {
  const row = capabilityModel.value
  if (!row) return []
  return CAPABILITY_META.map((item) => ({
    ...item,
    entry: capEntry(row, item.key),
  }))
})

function openCapabilityDetail(row: ModelInstance): void {
  capabilityModel.value = row
  capabilityDialog.value = true
}

async function probeOneModel(row: ModelInstance): Promise<void> {
  capabilityProbingId.value = row.id
  try {
    const result = await api.post<CapabilityProbeResponse>(
      `/admin/v1/models/${row.id}/capability-probe`,
    )
    const results = result.capabilities?.results ?? {}
    const supported = CAPABILITY_META.filter(
      (item) => results[item.key]?.status === 'supported',
    ).map((item) => item.label)
    showToast(
      `「${result.modelName}」探测完成：${supported.length ? `支持 ${supported.join('、')}` : '暂无确认支持项'}`,
      supported.length ? 'success' : 'warning',
    )
    await load()
    const fresh = models.value.find((item) => item.id === row.id)
    if (fresh && capabilityDialog.value && capabilityModel.value?.id === row.id) {
      capabilityModel.value = fresh
    }
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '能力探测失败', 'error')
  } finally {
    capabilityProbingId.value = null
  }
}

async function probeAllModels(): Promise<void> {
  capabilityProbingAll.value = true
  try {
    const result = await api.post<CapabilityProbeBatch>('/admin/v1/models/capability-probe')
    const chatSupported = result.summary?.chat?.supported ?? 0
    showToast(`已探测 ${result.total} 个模型，对话可用 ${chatSupported} 个`, 'info')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '批量能力探测失败', 'error')
  } finally {
    capabilityProbingAll.value = false
  }
}

function openModel(row?: ModelInstance): void {
  // 新建（不带 row）才需要供应商；从表格行点「编辑」时供应商必然存在
  if (!row && needProviderFirst()) return
  editingModel.value = row ?? null
  modelForm.providerId = row?.providerId ?? providers.value[0]?.id ?? 0
  modelForm.modelName = row?.modelName ?? ''
  // 已有实例：名字是既成事实，不自动跟随；新建：允许跟随上游名
  modelNameTouched.value = Boolean(row)
  modelForm.upstreamModel = row?.upstreamModel ?? ''
  modelForm.weight = row?.weight ?? 100
  modelForm.priority = row?.priority ?? 100
  modelForm.enabled = row?.enabled ?? true
  modelForm.supportsStream = row?.supportsStream ?? true
  modelDialog.value = true
}

async function saveModel(): Promise<void> {
  // 新建时没填对外名：跟上游名保持一致（绝大多数场景两者本来就该一致）
  if (!editingModel.value && !modelForm.modelName && modelForm.upstreamModel) {
    modelForm.modelName = modelForm.upstreamModel
  }
  if (!modelForm.modelName.trim()) {
    showToast('对外模型名不能为空', 'warning')
    return
  }
  // 改已有实例的对外名 = 打断所有调用方，必须让人确认而不是顺手改掉
  if (editingModel.value && modelForm.modelName !== editingModel.value.modelName) {
    const ok = await confirmDialog(
      `要把「对外模型名」从 ${editingModel.value.modelName} 改成 ${modelForm.modelName}？\n` +
        '这个名字是调用方请求时填的。改完调用方不改，请求会直接 404，\n' +
        '而且连续失败会触发调用方的熔断（要等冷却）。\n' +
        '更稳的做法：先新增一条新名字的实例，让调用方切过去，确认没问题再删旧的。',
      { confirmText: '仍要改', title: '改名会影响所有调用方' },
    )
    if (!ok) return
  }
  const body = { ...modelForm }
  try {
    if (editingModel.value) {
      await api.patch(`/admin/v1/models/${editingModel.value.id}`, body)
    } else {
      await api.post('/admin/v1/models', body)
    }
    modelDialog.value = false
    showToast('模型实例已保存')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '保存失败', 'error')
  }
}

async function removeModel(row: ModelInstance): Promise<void> {
  const ok = await confirmDialog(
    `确认删除模型实例「${row.modelName}@${row.providerName}」？`,
    { confirmText: '删除', title: '删除模型实例' },
  )
  if (!ok) return
  try {
    await api.del(`/admin/v1/models/${row.id}`)
    // 单条删也要把它从跨页保留的勾选里摘掉，否则批量删除时会带上一个已不存在的 id
    modelTableRef.value?.toggleRowSelection(row, false)
    showToast('已删除')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '删除失败', 'error')
  }
}

/* ---------------- 多选批量删除 ---------------- */

/** 表格模板引用：用来清掉表头勾选（`el-table` 没有直接的数据绑定入口）。 */
const modelTableRef = ref<{
  clearSelection: () => void
  toggleRowSelection: (row: ModelInstance, selected?: boolean) => void
} | null>(null)
/** 当前勾选的模型实例。开了 `reserve-selection`，**跨页也会保留** ——
 *  清理 181 条垃圾模型本来就要翻好几页，选到一半被翻页清掉会很崩溃。 */
const selectedModels = ref<ModelInstance[]>([])
const bulkDeleting = ref(false)

function clearModelSelection(): void {
  modelTableRef.value?.clearSelection()
}

async function bulkDeleteModels(): Promise<void> {
  const ids = selectedModels.value.map((m) => m.id)
  if (!ids.length) return
  const ok = await confirmDialog(
    `确认删除选中的 ${ids.length} 条模型实例？\n` +
      '删除后调用方按这些「对外模型名」请求会直接 404，且不可恢复。',
    { confirmText: `删除 ${ids.length} 条`, title: '批量删除模型实例' },
  )
  if (!ok) return
  bulkDeleting.value = true
  try {
    // 一次请求、一次配置版本推进、一条审计 —— 而不是循环打 181 次 DELETE
    //（那会推进 181 次版本，其它网关实例跟着重载 181 次配置）。
    const result = await api.post<BulkDeleteResult>('/admin/v1/models/bulk-delete', {
      modelIds: ids,
    })
    const parts = [`已删除 ${result.deleted} 条`]
    if (result.notFound.length) parts.push(`${result.notFound.length} 条已不存在`)
    showToast(parts.join('，'), result.notFound.length ? 'warning' : 'success')
    clearModelSelection()
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '批量删除失败', 'error')
  } finally {
    bulkDeleting.value = false
  }
}

/** 健康状态标签。

    合并成单服务后不再有 `syncState`：管理面写进 `gw_provider` / `gw_model`
    就是网关读的那份数据，不存在「下发失败」的中间态。这个位置改成展示
    上游探活结果（`health_state`），运维看的才是真问题。
  */
function healthTag(state: string): 'ok' | 'warn' | 'err' | 'dim' {
  if (state === 'healthy') return 'ok'
  if (state === 'degraded') return 'warn'
  if (state === 'down') return 'err'
  return 'dim'
}

function healthLabel(state: string): string {
  const map: Record<string, string> = {
    healthy: '正常',
    degraded: '降级',
    down: '不可达',
    unknown: '未探测',
  }
  return map[state] ?? state
}

async function loadModels(): Promise<void> {
  modelLoading.value = true
  try {
    const page = await api.get<Paged<ModelInstance>>('/admin/v1/models', {
      page: modelPageNo.value,
      pageSize: modelPageSize.value,
      keyword: modelKeyword.value.trim() || undefined,
    })
    models.value = page.items
    modelTotal.value = page.total
    // 删掉当前页最后一条（或搜索把本页清空）会停在一张空表上：
    // 自动往前挪一页再拉一次，否则用户看到「0 条」会以为数据没了。
    if (!page.items.length && modelPageNo.value > 1) {
      modelPageNo.value -= 1
      await loadModels()
    }
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '加载模型实例失败', 'error')
  } finally {
    modelLoading.value = false
  }
}

async function load(): Promise<void> {
  loading.value = true
  try {
    plugins.value = await api.get<PluginInfo[]>('/admin/v1/plugins')
    // 供应商**不分页展示**，但必须拉全：4 处下拉（导入 / 模型表单 / 空态）和
    // providerOf 都吃全量。后端 pageSize 上限 200，超过就逐页拼。
    providers.value = await api.getAll<Provider>('/admin/v1/providers')
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '加载失败', 'error')
  } finally {
    loading.value = false
  }
  await loadModels()
}

onMounted(load)
</script>

<template>
  <div>
    <div class="cp-page-head">
      <div>
        <h2>模型管理</h2>
        <p>配置上游连接与对外模型；同名多实例按优先级故障转移，同优先级内按权重平滑轮询。</p>
      </div>
      <!-- 刻意不放操作按钮：创建动作全部跟对象走（供应商卡片「新增供应商」、
           模型卡片「新增模型」），运维动作在行内（探活 / 编辑 / 删除）。
           「刷新」也是多余的 —— 每次改动后代码都会重新 load，
           而健康状态只会在探活时变，探活本身已经带回最新结果。 -->
    </div>

    <div class="cp-notice info">
      模型是「对外模型名 × 供应商」的一条调度记录：同一个对外名挂多个供应商 =
      多条实例，网关按 <strong>优先级升序</strong> 故障转移、同优先级内按
      <strong>权重</strong> 平滑轮询。权重填 0 表示该实例不参与调度（临时摘除而不删配置）。
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>供应商（上游连接）</h3>
          <div class="desc">地址 + 密钥 + 适配器插件 + 超时 + 并发上限；密钥只写入不回显</div>
        </div>
        <div class="cp-row">
          <el-input
            v-model="providerKeyword"
            placeholder="搜索供应商..."
            size="small"
            clearable
            style="width: 200px"
          />
          <el-button v-if="canWrite" type="primary" size="small" @click="openProvider()">
            新增供应商
          </el-button>
        </div>
      </div>
      <el-table :data="filteredProviders" size="small" v-loading="loading" show-overflow-tooltip>
        <template #empty>
          <div class="cp-empty">
            <p>
              {{
                providerKeyword
                  ? '没有匹配的供应商'
                  : '还没有供应商。供应商 = 一条上游连接（地址 + 密钥 + 适配器插件）。'
              }}
            </p>
            <div v-if="!providerKeyword && canWrite" class="cp-empty-actions">
              <el-button type="primary" size="small" @click="openQuick">快速接入第一家</el-button>
              <el-button size="small" @click="openProvider()">手动新增供应商</el-button>
            </div>
          </div>
        </template>
        <el-table-column label="标识" width="150" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="cp-logo-cell">
              <ProviderLogo :name="row.name" :base-url="row.baseUrl" :plugin="row.plugin" :size="18" />
              <span>{{ row.name }}</span>
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="plugin" label="插件" width="90" show-overflow-tooltip />
        <el-table-column prop="baseUrl" label="上游地址" min-width="260" show-overflow-tooltip />
        <el-table-column label="密钥" width="130">
          <template #default="{ row }">
            <span v-if="row.hasApiKey" class="cp-key-cell">
              <span class="cp-tag ok">已配置</span>
              <span class="cp-key-tail">…{{ (row.apiKeyMask || '').slice(-4) }}</span>
            </span>
            <span v-else class="cp-tag dim">未配置</span>
          </template>
        </el-table-column>
        <el-table-column label="模型实例" width="84" align="right">
          <template #default="{ row }">{{ row.modelCount }}</template>
        </el-table-column>
        <el-table-column label="启用" width="72">
          <template #default="{ row }">
            <span class="cp-tag" :class="row.enabled ? 'ok' : 'dim'">{{ row.enabled ? '是' : '否' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="健康" width="84">
          <template #default="{ row }">
            <span class="cp-tag" :class="healthTag(row.healthState)">
              {{ healthLabel(row.healthState) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="170" fixed="right">
          <template #default="{ row }">
            <div class="cp-actions-cell">
              <el-button v-if="canWrite" link size="small" @click="openProvider(row)">编辑</el-button>
              <el-button
                v-if="canWrite"
                link
                size="small"
                :loading="healthRowId === row.id"
                @click="checkHealth(row)"
              >
                探活
              </el-button>
              <el-button v-if="canWrite" link size="small" type="danger" @click="removeProvider(row)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>模型实例</h3>
          <div class="desc">
            <strong>优先级与权重只在「同一个对外模型名」的多条实例之间比较，不同模型名互不比较</strong
            >：优先级越小越先尝试（故障转移），同优先级内按权重分流；权重填 0 = 不参与调度。<br />
            能力标签：绿=支持，红=不支持，黄=无法判定，灰=未探测
          </div>
        </div>
        <!-- 页头刻意不放任何操作按钮：创建动作跟对象走 ——
             供应商卡片管「新增供应商」，这里管「新增模型」（手填，给已有上游补一条）。
             「批量探测能力」是对已有行的运维动作，和搜索框同组放一起。 -->
        <div class="cp-row">
          <el-input
            v-model="modelKeyword"
            placeholder="搜索对外名 / 上游名 / 供应商..."
            size="small"
            clearable
            style="width: 250px"
          />
          <el-button
            v-if="canWrite"
            size="small"
            :loading="capabilityProbingAll"
            @click="probeAllModels"
          >
            批量探测能力
          </el-button>
          <el-button v-if="canWrite" type="primary" size="small" @click="openModel()">
            新增模型
          </el-button>
        </div>
      </div>
      <!-- 勾选后才出现的操作条：不占页头，也不挤走搜索框 -->
      <div v-if="selectedModels.length" class="cp-bulk-bar">
        <span class="cp-bulk-bar__count">
          已选 <strong>{{ selectedModels.length }}</strong> 条
        </span>
        <el-button size="small" @click="clearModelSelection">取消选择</el-button>
        <el-button size="small" type="danger" :loading="bulkDeleting" @click="bulkDeleteModels">
          批量删除
        </el-button>
      </div>
      <el-table
        ref="modelTableRef"
        :data="models"
        size="small"
        v-loading="modelLoading"
        show-overflow-tooltip
        row-key="id"
        @selection-change="selectedModels = $event"
      >
        <!-- reserve-selection：跨页保留勾选（清181 条要翻好几页）。
             它要求表格必须有 row-key，否则 EP 会直接 assert 报错。 -->
        <el-table-column type="selection" width="42" :reserve-selection="true" />
        <template #empty>
          <div class="cp-empty">
            <p>
              {{
                modelKeyword
                  ? '没有匹配的模型实例'
                  : '还没有模型实例。模型 =「对外模型名 × 供应商」的一条调度记录。'
              }}
            </p>
            <div v-if="!modelKeyword && canWrite" class="cp-empty-actions">
              <el-button type="primary" size="small" @click="openImport()">从上游导入</el-button>
              <el-button size="small" @click="openModel()">手动添加</el-button>
            </div>
          </div>
        </template>
        <el-table-column prop="modelName" label="对外模型名" min-width="170" show-overflow-tooltip />
        <el-table-column label="供应商" width="120" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="cp-logo-cell">
              <ProviderLogo
                :name="row.providerName"
                :base-url="providerOf(row.providerId)?.baseUrl"
                :plugin="row.plugin"
                :size="16"
              />
              <span>{{ row.providerName }}</span>
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="upstreamModel" label="上游模型名" min-width="180" show-overflow-tooltip />
        <!-- 优先级是**组内**字段：只在同一个对外模型名的多条实例之间比较。
             光看列名会读成全局排名（99 / 1 / 100 三条不同模型名放一起尤其误导），
             所以列头挂一个问号，把作用域和你眼前这几行的例子一起讲清楚。 -->
        <el-table-column prop="priority" label="优先级" width="88" align="right">
          <template #header>
            <span class="cp-th-tip">
              优先级
              <el-tooltip placement="top" effect="light" :show-after="120">
                <template #content>
                  <div class="cp-th-tip__body">
                    <strong>只在同一个「对外模型名」的多条实例之间比较</strong>
                    <p>数字越小越先尝试；整档失败或熔断了，才轮到下一档。</p>
                    <p>
                      不同对外模型名之间<strong>互不比较</strong> ——
                      glm-5.4 的 1 和 kimi-k3 的 100 没有可比性，它们不竞争。
                    </p>
                    <p>同优先级内按权重分流；权重填 0 表示该实例不参与调度。</p>
                  </div>
                </template>
                <el-icon class="cp-th-tip__icon"><QuestionFilled /></el-icon>
              </el-tooltip>
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="weight" label="权重" width="70" align="right" />
        <!-- min-width 400 而不是 260：7 个能力标签实测要 ~385px，
             260 的基础宽度分完剩余空间后只有 ~407px，贴着边，多一个标签就换行。
             这一列是 min-width（自适应），加大它会从「对外模型名 / 上游模型名」
             那两列分到更多宽度 —— 那两列都带 show-overflow-tooltip，变窄也不丢信息。 -->
        <el-table-column label="能力探测" min-width="400">
          <template #default="{ row }">
            <div
              class="cp-cap-cell"
              title="点击查看能力详情"
              @click="openCapabilityDetail(row)"
            >
              <span
                v-for="item in CAPABILITY_META"
                :key="item.key"
                class="cp-cap-tag"
                :class="capClass(capEntry(row, item.key))"
                :title="capTitle(row, item.label, item.key)"
              >
                {{ item.label }}
              </span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="健康" width="80">
          <template #default="{ row }">
            <span class="cp-tag" :class="healthTag(row.healthState)">
              {{ healthLabel(row.healthState) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="190" fixed="right">
          <template #default="{ row }">
            <div class="cp-actions-cell">
              <el-button
                v-if="canWrite"
                link
                size="small"
                :loading="capabilityProbingId === row.id"
                @click="probeOneModel(row)"
              >
                探测能力
              </el-button>
              <el-button v-if="canWrite" link size="small" @click="openModel(row)">编辑</el-button>
              <el-button v-if="canWrite" link size="small" type="danger" @click="removeModel(row)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
      <!-- 分页是服务端的：total 来自后端，翻页/改每页条数都重新打接口。
           搜索同样走后端（keyword 一次 OR 对外名/上游名/供应商名），所以不需要「查询」按钮。 -->
      <div class="cp-table-footer">
        <el-pagination
          v-model:current-page="modelPageNo"
          v-model:page-size="modelPageSize"
          :total="modelTotal"
          :page-sizes="[20, 50, 100, 200]"
          layout="total, sizes, prev, pager, next"
          size="small"
          @current-change="loadModels"
          @size-change="loadModels"
        />
      </div>
    </div>

    <!-- 供应商表单 -->
    <el-dialog v-model="providerDialog" :title="editingProvider ? '编辑供应商' : '新增供应商'" width="560">
      <el-form label-width="130px">
        <el-form-item label="唯一标识">
          <el-input v-model="providerForm.name" placeholder="deepseek-main" />
        </el-form-item>
        <el-form-item label="适配器插件">
          <el-select v-model="providerForm.plugin" style="width: 100%" @change="onPluginChange">
            <el-option v-for="p in plugins" :key="p.key" :label="`${p.displayName}（${p.key}）`" :value="p.key" />
          </el-select>
        </el-form-item>
        <el-form-item label="上游地址">
          <div style="display: flex; gap: 6px; width: 100%">
            <el-input
              v-model="providerForm.baseUrl"
              placeholder="https://api.deepseek.com/v1（要含 /v1 这类版本前缀）"
              @input="baseUrlTouched = true"
            />
            <el-button size="small" @click="fillDefaultBaseUrl">用默认</el-button>
          </div>
          <div style="color: var(--cp-text-dim); font-size: 12px; margin-top: 4px; line-height: 1.7">
            该插件的默认地址：<span class="cp-mono">{{ defaultBaseUrl(providerForm.plugin) || '（无）' }}</span>
            —— 留空/填错都会在上游返回 404，点下面的「测试连通」可以当场确认
          </div>
        </el-form-item>
        <el-form-item label="上游密钥">
          <el-input
            v-model="providerForm.apiKey"
            type="password"
            show-password
            :placeholder="editingProvider?.hasApiKey ? '留空表示不修改' : 'sk-...'"
          />
        </el-form-item>
        <el-form-item label=" ">
          <div style="width: 100%">
            <el-button size="small" :loading="probing" @click="probeProvider">测试连通并拉取模型清单</el-button>
            <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">
              不需要先保存，直接用上面的地址与密钥试
            </span>
            <div v-if="probeResult" style="margin-top: 8px">
              <div v-if="probeResult.ok" class="cp-notice info" style="margin: 0">
                连通正常（{{ probeResult.latencyMs }}ms），上游有 {{ probeResult.count }} 个模型：<br />
                <span class="cp-mono">{{ probeResult.models.slice(0, 12).join('、') }}</span>
                <span v-if="probeResult.count > 12">… 还有 {{ probeResult.count - 12 }} 个</span>
              </div>
              <div v-else class="cp-notice warn" style="margin: 0">
                {{ probeResult.error }}<br />{{ probeResult.hint }}
              </div>
            </div>
          </div>
        </el-form-item>
        <el-form-item label="总超时 (ms)">
          <el-input-number v-model="providerForm.timeoutMs" :min="1000" :max="600000" :step="1000" />
        </el-form-item>
        <el-form-item label="建连超时 (ms)">
          <el-input-number v-model="providerForm.connectMs" :min="500" :max="120000" :step="500" />
        </el-form-item>
        <el-form-item label="并发上限">
          <el-input-number v-model="providerForm.maxConns" :min="0" :max="10000" />
          <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">0 = 不限</span>
        </el-form-item>
        <el-form-item label="启用">
          <el-switch v-model="providerForm.enabled" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="providerDialog = false">取消</el-button>
        <el-button type="primary" @click="saveProvider">保存</el-button>
      </template>
    </el-dialog>

    <!-- 模型表单 -->
    <el-dialog v-model="modelDialog" :title="editingModel ? '编辑模型实例' : '新增模型实例'" width="560">
      <el-form label-width="130px">
        <el-form-item label="供应商">
          <el-select v-model="modelForm.providerId" style="width: 100%">
            <template #label="{ label }">
              <span class="cp-logo-cell">
                <ProviderLogo
                  :name="providerOf(modelForm.providerId)?.name"
                  :base-url="providerOf(modelForm.providerId)?.baseUrl"
                  :plugin="providerOf(modelForm.providerId)?.plugin"
                  :size="16"
                />
                <span>{{ label }}</span>
              </span>
            </template>
            <el-option
              v-for="p in providers"
              :key="p.id"
              :label="`${p.name}（${p.plugin}）`"
              :value="p.id"
            >
              <span class="cp-logo-cell">
                <ProviderLogo :name="p.name" :base-url="p.baseUrl" :plugin="p.plugin" :size="18" />
                <span>{{ p.name }}（{{ p.plugin }}）</span>
              </span>
            </el-option>
          </el-select>
        </el-form-item>
        <el-form-item label="对外模型名">
          <el-input
            v-model="modelForm.modelName"
            placeholder="deepseek-chat（调用方请求里填这个）"
            @input="onModelNameTyped"
          />
          <div style="color: var(--cp-text-dim); font-size: 12px; margin-top: 4px">
            调用方（平台侧）请求时填的就是这个名字，<strong>必须和它对上</strong>。
            改这个名字会让所有调用方 404 —— 正确做法是
            <strong>先加一条新名字的实例、让调用方切过去，确认没问题再删旧的</strong>。
          </div>
        </el-form-item>
        <el-form-item label="上游模型名">
          <el-input
            v-model="modelForm.upstreamModel"
            placeholder="deepseek-chat（真正发给上游的）"
            @input="syncModelNameFromUpstream"
          />
          <div style="color: var(--cp-text-dim); font-size: 12px; margin-top: 4px">
            这里<strong>不向上游拉清单</strong> —— 手动添加就是逐条手填；
            要按上游清单批量挑，走「从已有供应商导入」。
            「对外模型名」没被人工改过时会自动跟着它填。
          </div>
        </el-form-item>
        <el-form-item label="优先级">
          <el-input-number v-model="modelForm.priority" :min="1" :max="10000" />
          <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">越小越先尝试</span>
        </el-form-item>
        <el-form-item label="权重">
          <el-input-number v-model="modelForm.weight" :min="0" :max="100000" />
          <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">0 = 不参与调度</span>
        </el-form-item>
        <el-form-item label="支持流式">
          <el-switch v-model="modelForm.supportsStream" />
        </el-form-item>
        <el-form-item label="启用">
          <el-switch v-model="modelForm.enabled" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="modelDialog = false">取消</el-button>
        <el-button type="primary" @click="saveModel">保存</el-button>
      </template>
    </el-dialog>

    <!-- 快速接入：像 IDE 里加模型那样，只填密钥 + 选模型 -->
    <el-dialog v-model="quickDialog" title="快速接入上游模型" width="620">
      <div class="cp-notice info" style="margin-bottom: 12px">
        选一家 → 地址自动带上 → 粘贴密钥 → 点「获取可用模型」→ 勾选 → 保存。
        供应商与模型实例一次建好，不用分别配两遍。
      </div>
      <el-form label-width="110px">
        <el-form-item label="上游">
          <el-select v-model="quick.preset" style="width: 100%" @change="onPresetChange">
            <template #label="{ label }">
              <span class="cp-logo-cell">
                <ProviderLogo :preset-key="String(quick.preset)" :name="String(label)" :size="16" />
                <span>{{ label }}</span>
              </span>
            </template>
            <el-option v-for="p in presets" :key="p.key" :label="p.label" :value="p.key">
              <span class="cp-logo-cell">
                <ProviderLogo :preset-key="p.key" :name="p.label" :size="18" />
                <span>{{ p.label }}</span>
              </span>
            </el-option>
          </el-select>
          <div
            v-if="currentPreset()?.note"
            style="color: var(--cp-text-dim); font-size: 12px; margin-top: 4px; line-height: 1.7"
          >
            {{ currentPreset()?.note }}
          </div>
        </el-form-item>
        <el-form-item label="上游地址">
          <el-input v-model="quick.baseUrl" placeholder="https://api.deepseek.com/v1" />
        </el-form-item>
        <el-form-item v-if="currentPreset()?.requiresApiKey !== false" label="API Key">
          <el-input
            v-model="quick.apiKey"
            type="password"
            show-password
            placeholder="粘贴上游密钥即可，不用记地址"
          />
        </el-form-item>
        <el-form-item label=" ">
          <div style="width: 100%">
            <el-button size="small" type="primary" plain :loading="quickProbing" @click="quickFetchModels">
              获取可用模型
            </el-button>
            <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">
              用上面的地址与密钥直接问上游「你有哪些模型」
            </span>
            <div v-if="quickProbe && !quickProbe.ok" class="cp-notice warn" style="margin: 8px 0 0">
              {{ quickProbe.error }}<br />{{ quickProbe.hint }}
            </div>
          </div>
        </el-form-item>
        <el-form-item v-if="quickProbe?.ok" label="模型">
          <div style="width: 100%">
            <div style="margin-bottom: 6px; font-size: 12px; color: var(--cp-text-dim)">
              上游共 {{ quickProbe.count }} 个。勾选的会各建一条模型实例，
              「对外模型名」与上游名相同，之后可在列表里改成别名。
            </div>
            <el-checkbox-group v-model="quick.models">
              <div style="display: flex; flex-wrap: wrap; gap: 4px 14px; max-height: 220px; overflow: auto">
                <el-checkbox v-for="name in quickProbe.models" :key="name" :value="name" :label="name">
                  {{ name }}
                </el-checkbox>
              </div>
            </el-checkbox-group>
          </div>
        </el-form-item>
        <el-form-item label="供应商名">
          <el-input v-model="quick.name" placeholder="留空自动按上游命名（重名会自动加后缀）" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="quickDialog = false">取消</el-button>
        <el-button
          type="primary"
          :disabled="!quick.models.length"
          :loading="quickSaving"
          @click="quickSave"
        >
          接入并启用 {{ quick.models.length }} 个模型
        </el-button>
      </template>
    </el-dialog>

    <!-- 从上游导入模型 -->
    <el-dialog v-model="importDialog" title="从上游导入模型实例" width="640">
      <el-form label-width="120px">
        <el-form-item label="供应商">
          <el-select v-model="importProviderId" style="width: 100%" @change="probeForImport">
            <template #label="{ label }">
              <span class="cp-logo-cell">
                <ProviderLogo
                  :name="providerOf(importProviderId)?.name"
                  :base-url="providerOf(importProviderId)?.baseUrl"
                  :plugin="providerOf(importProviderId)?.plugin"
                  :size="16"
                />
                <span>{{ label }}</span>
              </span>
            </template>
            <el-option
              v-for="p in providers"
              :key="p.id"
              :label="`${p.name}（${p.plugin}）`"
              :value="p.id"
            >
              <span class="cp-logo-cell">
                <ProviderLogo :name="p.name" :base-url="p.baseUrl" :plugin="p.plugin" :size="18" />
                <span>{{ p.name }}（{{ p.plugin }}）</span>
              </span>
            </el-option>
          </el-select>
        </el-form-item>
        <el-form-item label=" ">
          <el-button size="small" :loading="importBusy" @click="probeForImport">重新拉取模型清单</el-button>
        </el-form-item>

        <el-form-item v-if="importProbe && !importProbe.ok" label=" ">
          <div class="cp-notice warn" style="margin: 0">
            {{ importProbe.error }}<br />{{ importProbe.hint }}
          </div>
        </el-form-item>

        <el-form-item v-if="importProbe?.ok" label="选择模型">
          <div class="cp-import">
            <!-- 过滤 + 全选范围：勾选范围必须永远等于屏幕上看得见的范围 -->
            <div class="cp-import-bar">
              <el-input
                v-model="importKeyword"
                placeholder="过滤模型名..."
                size="small"
                clearable
                style="width: 190px"
              />
              <el-checkbox v-model="importHideOther" size="small">只看疑似对话模型</el-checkbox>
              <div class="cp-import-bar__actions">
                <el-button size="small" @click="selectImportVisible">
                  选中当前 {{ importHideOther ? importMatchedChat.length : importMatched.length }} 个
                </el-button>
                <el-button size="small" :disabled="!importSelected.length" @click="clearImportSelection">
                  清空
                </el-button>
              </div>
            </div>

            <div class="cp-import-stats">
              上游 {{ importProbe.count }} 个 · 疑似对话 {{ importChatTotal }} · 其它
              {{ importOtherTotal }} · 已建 {{ importKnown.size }} · 已勾
              <strong>{{ importSelected.length }}</strong>
            </div>

            <el-checkbox-group v-model="importSelected">
              <div class="cp-import-list">
                <div class="cp-import-group">疑似对话模型（{{ importMatchedChat.length }}）</div>
                <div class="cp-import-grid">
                  <el-checkbox
                    v-for="name in importMatchedChat"
                    :key="name"
                    :value="name"
                    :disabled="importKnown.has(name)"
                  >
                    {{ name }}
                  </el-checkbox>
                  <span v-if="!importMatchedChat.length" class="cp-import-none">没有匹配的模型</span>
                </div>

                <template v-if="importHideOther">
                  <div v-if="importMatchedOther.length" class="cp-import-folded">
                    另有 {{ importMatchedOther.length }} 个非对话模型（TTS / ASR / 向量 / 生图…）已折叠
                    <el-button link size="small" @click="importHideOther = false">展开</el-button>
                  </div>
                </template>
                <template v-else>
                  <div class="cp-import-group">其它（{{ importMatchedOther.length }}）</div>
                  <div class="cp-import-grid">
                    <el-checkbox
                      v-for="name in importMatchedOther"
                      :key="name"
                      :value="name"
                      :disabled="importKnown.has(name)"
                    >
                      {{ name }}
                    </el-checkbox>
                    <span v-if="!importMatchedOther.length" class="cp-import-none">没有匹配的模型</span>
                  </div>
                </template>
              </div>
            </el-checkbox-group>

            <div class="cp-import-hint">
              默认一个都不勾：上游清单是「这个账号能用的<strong>全部</strong>模型」，
              其中 TTS / ASR / 向量 / 生图在这个网关里调不通，全量导入只会污染调度表。
              只挑你要对外暴露的那几个；对外模型名默认与上游相同，导入后可逐条改成别名。
            </div>
          </div>
        </el-form-item>

        <el-form-item v-if="importProbe?.ok" label="统一默认值">
          <div class="cp-row" style="gap: 14px; flex-wrap: wrap; align-items: center">
            <span>优先级 <el-input-number v-model="importDefaults.priority" :min="1" size="small" style="width: 100px" /></span>
            <span>权重 <el-input-number v-model="importDefaults.weight" :min="0" size="small" style="width: 100px" /></span>
            <span class="cp-import-enabled">
              <el-switch v-model="importDefaults.enabled" active-text="启用" inactive-text="停用" />
              <span class="cp-import-enabled__tip">
                默认停用：导入 ≠ 上线。先「批量探测能力」，只启用探测通过的，
                否则调不通的模型会参与调度、污染故障转移。
              </span>
            </span>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="importDialog = false">取消</el-button>
        <el-button
          type="primary"
          :disabled="!importProbe?.ok || !importSelected.length"
          :loading="importBusy"
          @click="doImport"
        >
          导入 {{ importSelected.length }} 个{{ importDefaults.enabled ? '' : '（停用）' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- 能力探测详情 -->
    <el-dialog v-model="capabilityDialog" title="模型能力详情" width="640">
      <template v-if="capabilityModel">
        <div class="cp-cap-detail-head">
          <div>
            <strong>{{ capabilityModel.modelName }}</strong>
            <span>上游模型：{{ capabilityModel.upstreamModel }} · 供应商：{{ capabilityModel.providerName }}</span>
          </div>
          <div class="cp-row">
            <span class="cp-field-help">
              {{
                capabilityModel.capabilities?.probedAt
                  ? `最近探测：${capabilityModel.capabilities.probedAt}`
                  : '尚未探测'
              }}
            </span>
            <el-button
              v-if="canWrite"
              size="small"
              :loading="capabilityProbingId === capabilityModel.id"
              @click="probeOneModel(capabilityModel)"
            >
              重新探测
            </el-button>
          </div>
        </div>
        <el-table :data="capabilityRows" size="small" empty-text="没有探测结果" show-overflow-tooltip>
          <el-table-column prop="label" label="能力项" width="100" />
          <el-table-column label="结论" width="96">
            <template #default="{ row }">
              <span class="cp-cap-tag" :class="capClass(row.entry)">
                {{ capStatusLabel(row.entry) }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="说明" min-width="260">
            <template #default="{ row }">{{ row.entry?.detail || '—' }}</template>
          </el-table-column>
          <el-table-column label="耗时" width="80">
            <template #default="{ row }">
              {{ row.entry?.latencyMs !== null && row.entry?.latencyMs !== undefined ? `${row.entry.latencyMs} ms` : '—' }}
            </template>
          </el-table-column>
        </el-table>
        <div class="cp-field-help" style="margin-top: 10px">
          探测会向该上游模型发送最小真实请求；推理探测会尝试开启思考并消耗少量 token。
          401/403/429/网络异常标记为“无法判定”，不当作“不支持”。
        </div>
      </template>
      <template #footer>
        <el-button type="primary" @click="capabilityDialog = false">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>
