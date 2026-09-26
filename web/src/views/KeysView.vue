<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import { api, type ApiKeyRow, type KeyCreated, type ModelInstance, type Paged } from '../api'
import { showToast, state } from '../store'

const rows = ref<ApiKeyRow[]>([])
const models = ref<ModelInstance[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const keyword = ref('')
const loading = ref(false)
const canWrite = computed(() => state.permissions.includes('key.write'))

const dialog = ref(false)
const editing = ref<ApiKeyRow | null>(null)
const form = reactive({
  name: '',
  rpmLimit: 60,
  tpmLimit: 0,
  monthlyTokenQuota: 0,
  concurrencyLimit: 0,
  allowedModels: [] as string[],
  expiresAt: '' as string,
  remark: '',
  enabled: true,
})

/** 创建成功后的明文展示：只在这一处出现 */
const created = ref<KeyCreated | null>(null)
const createdDialog = ref(false)

const modelOptions = computed(() => Array.from(new Set(models.value.map((m) => m.modelName))))

async function load(): Promise<void> {
  loading.value = true
  try {
    const result = await api.get<Paged<ApiKeyRow>>('/admin/v1/keys', {
      keyword: keyword.value,
      page: page.value,
      pageSize: pageSize.value,
    })
    rows.value = result.items
    total.value = result.total
    const modelPage = await api.get<Paged<ModelInstance>>('/admin/v1/models', { pageSize: 200 })
    models.value = modelPage.items
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '加载失败')
  } finally {
    loading.value = false
  }
}

function openCreate(): void {
  editing.value = null
  form.name = ''
  form.rpmLimit = 60
  form.tpmLimit = 0
  form.monthlyTokenQuota = 0
  form.concurrencyLimit = 0
  form.allowedModels = []
  form.expiresAt = ''
  form.remark = ''
  form.enabled = true
  dialog.value = true
}

function openEdit(row: ApiKeyRow): void {
  editing.value = row
  form.name = row.name
  form.rpmLimit = row.rpmLimit
  form.tpmLimit = row.tpmLimit
  form.monthlyTokenQuota = row.monthlyTokenQuota
  form.concurrencyLimit = row.concurrencyLimit
  form.allowedModels = row.allowedModels ? [...row.allowedModels] : []
  form.expiresAt = row.expiresAt ?? ''
  form.remark = row.remark ?? ''
  form.enabled = row.enabled
  dialog.value = true
}

async function save(): Promise<void> {
  const base: Record<string, unknown> = {
    name: form.name,
    // 管理面出入都是 camelCase（schema 用 alias_generator）
    rpmLimit: form.rpmLimit,
    tpmLimit: form.tpmLimit,
    monthlyTokenQuota: form.monthlyTokenQuota,
    concurrencyLimit: form.concurrencyLimit,
    allowedModels: form.allowedModels.length ? form.allowedModels : null,
    remark: form.remark || null,
  }
  if (form.expiresAt) base.expiresAt = form.expiresAt
  try {
    if (editing.value) {
      await api.patch(`/admin/v1/keys/${editing.value.id}`, { ...base, enabled: form.enabled })
      showToast('密钥配置已更新（立即生效）')
      dialog.value = false
    } else {
      const result = await api.post<KeyCreated>('/admin/v1/keys', base)
      created.value = result
      createdDialog.value = true
      dialog.value = false
    }
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '保存失败')
  }
}

async function revoke(row: ApiKeyRow): Promise<void> {
  if (!window.confirm(`确认吊销「${row.name}」？吊销后使用该密钥的请求会立即 401，且不可恢复。`)) return
  try {
    const result = await api.post<{ configVersion: number; evicted: number }>(
      `/admin/v1/keys/${row.id}/revoke`,
    )
    // 双保险：本实例立即逐出缓存，配置版本推进让其它实例在轮询周期内也清掉
    showToast(`已吊销并立即生效（逐出本实例缓存 ${result.evicted} 条，配置版本 → ${result.configVersion}）`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '吊销失败')
  }
}

async function resetQuota(row: ApiKeyRow): Promise<void> {
  if (!window.confirm(`确认清零「${row.name}」本月的限流计数？审计与账单不受影响。`)) return
  try {
    await api.post(`/admin/v1/keys/${row.id}/reset-quota`)
    showToast('已清零网关侧本月限流计数')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '操作失败')
  }
}

async function copyKey(): Promise<void> {
  if (!created.value) return
  try {
    await navigator.clipboard.writeText(created.value.key)
    showToast('已复制到剪贴板')
  } catch {
    showToast('浏览器拒绝了剪贴板访问，请手动复制')
  }
}

function statusTag(status: string): 'ok' | 'warn' | 'err' | 'dim' {
  if (status === 'active') return 'ok'
  if (status === 'expired') return 'warn'
  if (status === 'revoked' || status === 'disabled') return 'err'
  return 'dim'
}

function fmt(value: number | null): string {
  if (value === null || value === undefined) return '—'
  return value.toLocaleString('zh-CN')
}

onMounted(load)
</script>

<template>
  <div>
    <div class="cp-notice info">
      明文密钥<strong>只在创建响应里出现一次</strong>：库里只存 sha256 哈希，
      事后任何角色、任何接口都读不回明文。请创建后立即保存到密码管理器。
    </div>

    <div class="cp-toolbar">
      <el-input
        v-model="keyword"
        placeholder="按名称或前缀搜索"
        size="small"
        style="width: 220px"
        clearable
        @keyup.enter="load"
      />
      <el-button size="small" :loading="loading" @click="load">查询</el-button>
      <div class="cp-spacer" />
      <el-button v-if="canWrite" size="small" type="primary" @click="openCreate">创建密钥</el-button>
    </div>

    <div class="cp-card">
      <el-table :data="rows" size="small" empty-text="还没有密钥">
        <el-table-column prop="name" label="名称" min-width="140" />
        <el-table-column label="密钥（掩码）" min-width="180">
          <template #default="{ row }">
            <span class="cp-mono">{{ row.masked }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <span class="cp-tag" :class="statusTag(row.status)">{{ row.status }}</span>
          </template>
        </el-table-column>
        <el-table-column label="RPM / TPM" width="130">
          <template #default="{ row }">
            {{ row.rpmLimit || '∞' }} / {{ row.tpmLimit || '∞' }}
          </template>
        </el-table-column>
        <el-table-column label="月度配额用量" min-width="180">
          <template #default="{ row }">
            <template v-if="row.monthlyTokenQuota > 0">
              {{ fmt(row.monthTokensUsed) }} / {{ fmt(row.monthlyTokenQuota) }}
              <el-progress
                :percentage="Math.min(100, Math.round(((row.monthTokensUsed ?? 0) / row.monthlyTokenQuota) * 100))"
                :stroke-width="6"
                :show-text="false"
                style="margin-top: 4px"
              />
            </template>
            <span v-else>不限</span>
          </template>
        </el-table-column>
        <el-table-column label="绑定模型" min-width="150">
          <template #default="{ row }">
            <span v-if="!row.allowedModels || row.allowedModels.length === 0" class="cp-tag dim">全部</span>
            <span v-else class="cp-mono">{{ row.allowedModels.join(', ') }}</span>
          </template>
        </el-table-column>
        <el-table-column label="备注" min-width="140">
          <template #default="{ row }">{{ row.remark ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="最近使用" width="160">
          <template #default="{ row }">{{ row.lastUsedAt ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="操作" width="200" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canWrite" link size="small" @click="openEdit(row)">编辑</el-button>
            <el-button
              v-if="canWrite && row.status !== 'revoked'"
              link
              size="small"
              @click="resetQuota(row)"
            >
              清零计数
            </el-button>
            <el-button
              v-if="canWrite && row.status !== 'revoked'"
              link
              size="small"
              type="danger"
              @click="revoke(row)"
            >
              吊销
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="cp-row" style="margin-top: 12px; justify-content: flex-end">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :total="total"
          :page-sizes="[20, 50, 100]"
          layout="total, sizes, prev, pager, next"
          size="small"
          @current-change="load"
          @size-change="load"
        />
      </div>
    </div>

    <!-- 创建/编辑 -->
    <el-dialog v-model="dialog" :title="editing ? '编辑密钥配置' : '创建密钥'" width="560">
      <el-form label-width="150px">
        <el-form-item label="名称">
          <el-input v-model="form.name" placeholder="例如：erp-agent-prod" />
        </el-form-item>
        <el-form-item label="RPM（每分钟请求）">
          <el-input-number v-model="form.rpmLimit" :min="0" :max="1000000" />
          <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">0 = 不限</span>
        </el-form-item>
        <el-form-item label="TPM（每分钟 token）">
          <el-input-number v-model="form.tpmLimit" :min="0" :max="1000000000" :step="1000" />
          <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">0 = 不限</span>
        </el-form-item>
        <el-form-item label="月度 token 配额">
          <el-input-number v-model="form.monthlyTokenQuota" :min="0" :step="100000" />
          <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">0 = 不限</span>
        </el-form-item>
        <el-form-item label="并发流上限">
          <el-input-number v-model="form.concurrencyLimit" :min="0" :max="100000" />
          <span style="margin-left: 8px; color: var(--cp-text-dim); font-size: 12px">0 = 不限</span>
        </el-form-item>
        <el-form-item label="绑定可用模型">
          <el-select
            v-model="form.allowedModels"
            multiple
            filterable
            allow-create
            placeholder="留空 = 可用全部已启用模型"
            style="width: 100%"
          >
            <el-option v-for="name in modelOptions" :key="name" :label="name" :value="name" />
          </el-select>
        </el-form-item>
        <el-form-item label="过期时间">
          <el-date-picker
            v-model="form.expiresAt"
            type="datetime"
            placeholder="留空 = 永不过期"
            value-format="YYYY-MM-DDTHH:mm:ss"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="form.remark" placeholder="给谁用、绑哪个业务（可选）" />
        </el-form-item>
        <el-form-item v-if="editing" label="启用">
          <el-switch v-model="form.enabled" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialog = false">取消</el-button>
        <el-button type="primary" @click="save">{{ editing ? '保存' : '创建' }}</el-button>
      </template>
    </el-dialog>

    <!-- 明文一次性展示 -->
    <el-dialog
      v-model="createdDialog"
      title="密钥创建成功"
      width="600"
      :close-on-click-modal="false"
      @closed="created = null"
    >
      <div class="cp-notice warn">
        这是<strong>唯一一次</strong>显示明文密钥。关闭本窗口后，任何接口都无法再取回它。
      </div>
      <div class="cp-key-once">{{ created?.key }}</div>
      <div class="cp-row" style="margin-top: 12px">
        <el-button size="small" @click="copyKey">复制密钥</el-button>
        <span class="cp-spacer" />
        <span class="cp-tag ok">已写入网关库，立即生效</span>
      </div>
      <div style="margin-top: 14px; color: var(--cp-text-dim); font-size: 12px; line-height: 1.9">
        <div>名称：{{ created?.name }}</div>
        <div>前缀：{{ created?.keyPrefix }}（列表里用它识别）</div>
        <div>RPM 上限：{{ created?.rpmLimit || '不限' }}</div>
      </div>
      <template #footer>
        <el-button type="primary" @click="createdDialog = false">我已保存</el-button>
      </template>
    </el-dialog>

    <div v-if="created && !createdDialog" class="cp-notice warn">
      上一个密钥的明文已不再显示（只出现一次）。
    </div>
  </div>
</template>
