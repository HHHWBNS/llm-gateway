<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import {
  api,
  type ImportResult,
  type ModelInstance,
  type Paged,
  type PluginInfo,
  type ProbeResult,
  type Provider,
  type ProviderPreset,
  type QuickAddResult,
  type ToolsProbeBatch,
  type ToolsProbeResult,
} from '../api'
import { showToast, state } from '../store'

const providers = ref<Provider[]>([])
const models = ref<ModelInstance[]>([])
const plugins = ref<PluginInfo[]>([])
const loading = ref(false)
const canWrite = computed(() => state.permissions.includes('model.write'))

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
  priceIn: 0,
  priceOut: 0,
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
    showToast('先选一家上游（或填地址）')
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
    showToast(exc instanceof Error ? exc.message : '拉取失败')
  } finally {
    quickProbing.value = false
  }
}

async function quickSave(): Promise<void> {
  if (!quick.models.length) {
    showToast('至少选一个模型')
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
      priceIn: quick.priceIn,
      priceOut: quick.priceOut,
    })
    const parts = [`已接入「${result.provider.name}」，建了 ${result.createdCount} 个模型`]
    if (result.skipped.length) parts.push(`跳过 ${result.skipped.length} 个已存在`)
    showToast(parts.join('，'))
    quickDialog.value = false
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '接入失败')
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
  timeoutMs: 60000,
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
    showToast('先填上游地址（或点右边的「用默认地址」）')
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
      showToast('探测失败，看下面的原因')
    }
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '探测失败')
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
  providerForm.timeoutMs = row?.timeoutMs ?? 60000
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
    showToast(exc instanceof Error ? exc.message : '保存失败')
  }
}

async function removeProvider(row: Provider): Promise<void> {
  if (!window.confirm(`确认删除供应商「${row.name}」？其下的 ${row.modelCount} 条模型实例会一并删除。`)) return
  try {
    const result = await api.del<{ deletedModels: number; configVersion: number }>(
      `/admin/v1/providers/${row.id}`,
    )
    // 同库同进程：删掉就是删掉了，不存在「本地删了但网关没收到」的中间态
    showToast(`已删除（连带 ${result.deletedModels} 条模型实例，配置版本 → ${result.configVersion}）`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '删除失败')
  }
}

async function checkHealth(row: Provider): Promise<void> {
  try {
    const result = await api.post<{ state: string; error: string | null }>(
      `/admin/v1/providers/${row.id}/health`,
    )
    showToast(`健康检查：${healthLabel(result.state)}${result.error ? `（${result.error}）` : ''}`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '健康检查失败')
  }
}

/** 批量探活：逐供应商试连上游，同时把结果回填到模型实例的健康位。 */
async function healthCheckAll(): Promise<void> {
  try {
    const result = await api.post<{ total: number; healthy: number }>('/admin/v1/health-check')
    showToast(`已探活 ${result.total} 个启用供应商，其中 ${result.healthy} 个正常`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '批量健康检查失败')
  }
}

/* ---------------- 从上游导入模型 ---------------- */
const importDialog = ref(false)
const importProviderId = ref(0)
const importProbe = ref<ProbeResult | null>(null)
const importSelected = ref<string[]>([])
const importBusy = ref(false)
const importDefaults = reactive({ priority: 100, weight: 100, priceIn: 0, priceOut: 0 })

/** 打开导入对话框：选了供应商就立刻探一次，省掉一次点击 */
async function openImport(providerId?: number): Promise<void> {
  importProviderId.value = providerId ?? providers.value[0]?.id ?? 0
  importSelected.value = []
  importProbe.value = null
  importDefaults.priority = 100
  importDefaults.weight = 100
  importDefaults.priceIn = 0
  importDefaults.priceOut = 0
  importDialog.value = true
  if (importProviderId.value) await probeForImport()
}

async function probeForImport(): Promise<void> {
  if (!importProviderId.value) {
    showToast('先选一个供应商')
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
      // 默认全选「还没建过的」，已存在的由后端跳过（并回报）
      const known = new Set(
        models.value
          .filter((m) => m.providerId === importProviderId.value)
          .map((m) => m.modelName),
      )
      importSelected.value = importProbe.value.models.filter((name) => !known.has(name))
    }
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '拉取失败')
  } finally {
    importBusy.value = false
  }
}

async function doImport(): Promise<void> {
  if (!importSelected.value.length) {
    showToast('先勾选要导入的模型')
    return
  }
  importBusy.value = true
  try {
    const result = await api.post<ImportResult>('/admin/v1/models/import', {
      providerId: importProviderId.value,
      upstreamModels: importSelected.value,
      priority: importDefaults.priority,
      weight: importDefaults.weight,
      priceIn: importDefaults.priceIn,
      priceOut: importDefaults.priceOut,
    })
    const parts = [`已建 ${result.createdCount} 条`]
    if (result.skipped.length) parts.push(`跳过已存在 ${result.skipped.length} 条`)
    if (result.failed.length) parts.push(`失败 ${result.failed.length} 条`)
    showToast(parts.join('，'))
    importDialog.value = false
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '导入失败')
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
  priceIn: 0,
  priceOut: 0,
})

/** 模型表单里的「上游有哪些模型」下拉：按需拉取，不拉就一直空着 */
const upstreamOptions = ref<string[]>([])
const upstreamFetching = ref(false)

/** 「对外模型名」是否被人工改过：没改过就让它跟着上游名走 */
const modelNameTouched = ref(false)

async function fetchUpstreamForModelForm(): Promise<void> {
  const provider = providers.value.find((p) => p.id === modelForm.providerId)
  if (!provider) {
    showToast('先选供应商')
    return
  }
  upstreamFetching.value = true
  try {
    const result = await api.post<ProbeResult>('/admin/v1/providers/probe', {
      plugin: provider.plugin,
      baseUrl: provider.baseUrl,
      providerId: provider.id,
    })
    if (result.ok) {
      upstreamOptions.value = result.models
      showToast(`拉到 ${result.count} 个模型，点「上游模型名」下拉选一个`)
    } else {
      upstreamOptions.value = []
      showToast(`拉不到清单：${result.error ?? '未知原因'}（可以手工填模型名）`)
    }
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '拉取失败')
  } finally {
    upstreamFetching.value = false
  }
}

/** 从下拉选上游模型时，把「对外模型名」也一并填上（大多数人就想保持一致）。
 *
 *  **为什么要「没被人工改过才填」**：对外模型名是调用方请求时用的名字，
 *  改成跟上游一致会把已经对接好的调用方打断。所以只在「新建 + 用户还没自己填过」
 *  时才自动跟随 —— 帮人填对，但不擅自动已经定下来的名字。
 */
function onUpstreamPicked(value: string): void {
  if (!modelNameTouched.value) modelForm.modelName = value
}

function syncModelNameFromUpstream(): void {
  if (!modelNameTouched.value && modelForm.upstreamModel) {
    modelForm.modelName = modelForm.upstreamModel
  }
}

function onModelNameTyped(): void {
  modelNameTouched.value = true
}

/* ---------------- 能力探测：能不能被「强制函数调用」的调用方用 ---------------- */
const probingId = ref<number | null>(null)
const probingAll = ref(false)

function toolsLabel(value: boolean | null): string {
  if (value === true) return '支持'
  if (value === false) return '不支持'
  return '未探测'
}

function toolsTag(value: boolean | null): string {
  if (value === true) return 'ok'
  if (value === false) return 'err'
  return 'dim'
}

async function probeOneModel(row: ModelInstance): Promise<void> {
  probingId.value = row.id
  try {
    const result = await api.post<ToolsProbeResult>(`/admin/v1/models/${row.id}/tools-probe`)
    if (result.supportsTools === true) {
      showToast(`「${result.modelName}」支持强制函数调用`)
    } else if (result.supportsTools === false) {
      showToast(`「${result.modelName}」不能用于强制函数调用：${result.detail ?? ''}`)
    } else {
      showToast(`「${result.modelName}」无法判定：${result.detail ?? ''}`)
    }
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '探测失败')
  } finally {
    probingId.value = null
  }
}

async function probeAllModels(): Promise<void> {
  probingAll.value = true
  try {
    const result = await api.post<ToolsProbeBatch>('/admin/v1/models/tools-probe')
    showToast(`探测 ${result.total} 个模型，其中 ${result.usable} 个能用于强制函数调用`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '批量探测失败')
  } finally {
    probingAll.value = false
  }
}

function openModel(row?: ModelInstance): void {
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
  modelForm.priceIn = row?.priceIn ?? 0
  modelForm.priceOut = row?.priceOut ?? 0
  upstreamOptions.value = []
  modelDialog.value = true
}

async function saveModel(): Promise<void> {
  // 新建时没填对外名：跟上游名保持一致（绝大多数场景两者本来就该一致）
  if (!editingModel.value && !modelForm.modelName && modelForm.upstreamModel) {
    modelForm.modelName = modelForm.upstreamModel
  }
  if (!modelForm.modelName.trim()) {
    showToast('对外模型名不能为空')
    return
  }
  // 改已有实例的对外名 = 打断所有调用方，必须让人确认而不是顺手改掉
  if (editingModel.value && modelForm.modelName !== editingModel.value.modelName) {
    const ok = window.confirm(
      `要把「对外模型名」从 ${editingModel.value.modelName} 改成 ${modelForm.modelName}？\n\n` +
        '这个名字是调用方请求时填的。改完调用方不改，请求会直接 404，\n' +
        '而且连续失败会触发调用方的熔断（要等冷却）。\n\n' +
        '更稳的做法：先新增一条新名字的实例，让调用方切过去，确认没问题再删旧的。\n\n' +
        '确定现在直接改吗？',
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
    showToast(exc instanceof Error ? exc.message : '保存失败')
  }
}

async function removeModel(row: ModelInstance): Promise<void> {
  if (!window.confirm(`确认删除模型实例「${row.modelName}@${row.providerName}」？`)) return
  try {
    await api.del(`/admin/v1/models/${row.id}`)
    showToast('已删除')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '删除失败')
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

async function load(): Promise<void> {
  loading.value = true
  try {
    // 两个列表接口都走统一分页包装（{items,total,page,pageSize,pages}），
    // 这里只取第一页：供应商/模型实例在单机规模下不会是几百条。
    const providerPage = await api.get<Paged<Provider>>('/admin/v1/providers', { pageSize: 200 })
    providers.value = providerPage.items
    const modelPage = await api.get<Paged<ModelInstance>>('/admin/v1/models', { pageSize: 200 })
    models.value = modelPage.items
    plugins.value = await api.get<PluginInfo[]>('/admin/v1/plugins')
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '加载失败')
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div>
    <div class="cp-notice info">
      模型是「对外模型名 × 供应商」的一条调度记录：同一个对外名挂多个供应商 =
      多条实例，网关按 <strong>优先级升序</strong> 故障转移、同优先级内按
      <strong>权重</strong> 平滑轮询。权重填 0 表示该实例不参与调度（临时摘除而不删配置）。
    </div>

    <div class="cp-toolbar">
      <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      <div class="cp-spacer" />
      <el-button v-if="canWrite" size="small" @click="healthCheckAll">批量健康检查</el-button>
      <el-button v-if="canWrite" size="small" type="primary" @click="openQuick">
        快速接入（填密钥 + 选模型）
      </el-button>
      <el-button v-if="canWrite" size="small" @click="openImport()">从上游导入模型</el-button>
      <el-button v-if="canWrite" size="small" plain @click="openModel()">高级：手动加模型实例</el-button>
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>供应商（上游连接）</h3>
          <div class="desc">地址 + 密钥 + 适配器插件 + 超时 + 并发上限；密钥只写入不回显</div>
        </div>
      </div>
      <el-table :data="providers" size="small" empty-text="还没有供应商，先新增一个">
        <el-table-column prop="name" label="标识" min-width="130" />
        <el-table-column prop="plugin" label="插件" width="100" />
        <el-table-column prop="baseUrl" label="上游地址" min-width="220" />
        <el-table-column label="密钥" width="100">
          <template #default="{ row }">
            <span class="cp-tag" :class="row.hasApiKey ? 'ok' : 'dim'">
              {{ row.hasApiKey ? row.apiKeyMask || '已配置' : '无' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="模型实例" width="90">
          <template #default="{ row }">{{ row.modelCount }}</template>
        </el-table-column>
        <el-table-column label="启用" width="80">
          <template #default="{ row }">
            <span class="cp-tag" :class="row.enabled ? 'ok' : 'dim'">{{ row.enabled ? '是' : '否' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="健康" width="110">
          <template #default="{ row }">
            <span class="cp-tag" :class="healthTag(row.healthState)">
              {{ healthLabel(row.healthState) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="230" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canWrite" link size="small" @click="openProvider(row)">编辑</el-button>
            <el-button v-if="canWrite" link size="small" @click="checkHealth(row)">探活</el-button>
            <el-button v-if="canWrite" link size="small" type="danger" @click="removeProvider(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>模型实例</h3>
          <div class="desc">优先级越小越先尝试；权重决定同优先级内的分流比例</div>
        </div>
        <el-button
          v-if="canWrite"
          size="small"
          :loading="probingAll"
          @click="probeAllModels"
        >
          批量探测函数调用能力
        </el-button>
      </div>
      <el-table :data="models" size="small" empty-text="还没有模型实例">
        <el-table-column prop="modelName" label="对外模型名" min-width="150" />
        <el-table-column prop="providerName" label="供应商" min-width="120" />
        <el-table-column prop="upstreamModel" label="上游模型名" min-width="150" />
        <el-table-column prop="priority" label="优先级" width="80" />
        <el-table-column prop="weight" label="权重" width="80" />
        <el-table-column label="单价(元/千token)" width="150">
          <template #default="{ row }">入 {{ row.priceIn }} / 出 {{ row.priceOut }}</template>
        </el-table-column>
        <el-table-column label="流式" width="70">
          <template #default="{ row }">
            <span class="cp-tag" :class="row.supportsStream ? 'ok' : 'dim'">
              {{ row.supportsStream ? '支持' : '否' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="函数调用" width="110">
          <template #default="{ row }">
            <span
              class="cp-tag"
              :class="toolsTag(row.supportsTools)"
              :title="row.toolsProbeError || '能用于需要强制函数调用（tool_choice）的调用方'"
            >
              {{ toolsLabel(row.supportsTools) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="健康" width="100">
          <template #default="{ row }">
            <span class="cp-tag" :class="healthTag(row.healthState)">
              {{ healthLabel(row.healthState) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="210" fixed="right">
          <template #default="{ row }">
            <el-button
              v-if="canWrite"
              link
              size="small"
              :loading="probingId === row.id"
              @click="probeOneModel(row)"
            >
              探测能力
            </el-button>
            <el-button v-if="canWrite" link size="small" @click="openModel(row)">编辑</el-button>
            <el-button v-if="canWrite" link size="small" type="danger" @click="removeModel(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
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
            <el-option v-for="p in providers" :key="p.id" :label="`${p.name}（${p.plugin}）`" :value="p.id" />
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
          <div style="display: flex; gap: 6px; width: 100%">
            <el-select
              v-if="upstreamOptions.length"
              v-model="modelForm.upstreamModel"
              filterable
              allow-create
              placeholder="从上游清单里选，或直接输入"
              style="flex: 1"
              @change="onUpstreamPicked"
            >
              <el-option v-for="name in upstreamOptions" :key="name" :label="name" :value="name" />
            </el-select>
            <el-input
              v-else
              v-model="modelForm.upstreamModel"
              placeholder="deepseek-chat（真正发给上游的）"
              style="flex: 1"
              @input="syncModelNameFromUpstream"
            />
            <el-button size="small" :loading="upstreamFetching" @click="fetchUpstreamForModelForm">
              拉取清单
            </el-button>
          </div>
          <div style="color: var(--cp-text-dim); font-size: 12px; margin-top: 4px">
            点「拉取清单」可以直接从上游问「你有哪些模型」，不用去猜模型名。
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
        <el-form-item label="输入单价">
          <el-input-number v-model="modelForm.priceIn" :min="0" :precision="4" :step="0.1" />
          <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">元/千 token</span>
        </el-form-item>
        <el-form-item label="输出单价">
          <el-input-number v-model="modelForm.priceOut" :min="0" :precision="4" :step="0.1" />
          <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">元/千 token</span>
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
            <el-option v-for="p in presets" :key="p.key" :label="p.label" :value="p.key" />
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
              「对外模型名」与上游名相同，之后可在列表里改成别名或补单价。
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
        <el-form-item label="单价（可选）">
          <div class="cp-row" style="gap: 10px">
            <span>入 <el-input-number v-model="quick.priceIn" :min="0" :precision="4" size="small" style="width: 110px" /></span>
            <span>出 <el-input-number v-model="quick.priceOut" :min="0" :precision="4" size="small" style="width: 110px" /></span>
            <span style="color: var(--cp-text-dim); font-size: 12px">元/千 token，只影响账单估算</span>
          </div>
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
            <el-option
              v-for="p in providers"
              :key="p.id"
              :label="`${p.name}（${p.plugin}）`"
              :value="p.id"
            />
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
          <div style="width: 100%">
            <div style="margin-bottom: 6px; font-size: 12px; color: var(--cp-text-dim)">
              上游共 {{ importProbe.count }} 个；已建过的会自动跳过。对外模型名默认与上游相同，
              导入后可以在列表里逐条改成别名或补单价。
            </div>
            <el-checkbox-group v-model="importSelected">
              <div style="display: flex; flex-wrap: wrap; gap: 4px 14px; max-height: 240px; overflow: auto">
                <el-checkbox v-for="name in importProbe.models" :key="name" :value="name" :label="name">
                  {{ name }}
                </el-checkbox>
              </div>
            </el-checkbox-group>
          </div>
        </el-form-item>

        <el-form-item v-if="importProbe?.ok" label="统一默认值">
          <div class="cp-row" style="gap: 10px; flex-wrap: wrap">
            <span>优先级 <el-input-number v-model="importDefaults.priority" :min="1" size="small" style="width: 100px" /></span>
            <span>权重 <el-input-number v-model="importDefaults.weight" :min="0" size="small" style="width: 100px" /></span>
            <span>入单价 <el-input-number v-model="importDefaults.priceIn" :min="0" :precision="4" size="small" style="width: 110px" /></span>
            <span>出单价 <el-input-number v-model="importDefaults.priceOut" :min="0" :precision="4" size="small" style="width: 110px" /></span>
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
          导入选中的 {{ importSelected.length }} 个模型
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>
