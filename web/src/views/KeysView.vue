<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import { api, type ApiKeyRow, type KeyCreated, type ModelInstance, type Paged } from '../api'
import { confirmDialog, showToast, state } from '../store'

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
    // 选择器要全量：以前写死 `pageSize: 200`，模型超过 200 个就「选不到」后面的。
    models.value = await api.getAll<ModelInstance>('/admin/v1/models')
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '加载失败', 'error')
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
    showToast(exc instanceof Error ? exc.message : '保存失败', 'error')
  }
}

async function revoke(row: ApiKeyRow): Promise<void> {
  const ok = await confirmDialog(
    `确认吊销「${row.name}」？\n吊销后使用该密钥的请求会立即 401，且不可恢复。`,
    { confirmText: '吊销', title: '吊销 API 密钥' },
  )
  if (!ok) return
  try {
    const result = await api.post<{ configVersion: number; evicted: number }>(
      `/admin/v1/keys/${row.id}/revoke`,
    )
    // 双保险：本实例立即逐出缓存，配置版本推进让其它实例在轮询周期内也清掉
    showToast(`已吊销并立即生效（逐出本实例缓存 ${result.evicted} 条，配置版本 → ${result.configVersion}）`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '吊销失败', 'error')
  }
}

async function resetQuota(row: ApiKeyRow): Promise<void> {
  const ok = await confirmDialog(
    `确认清零「${row.name}」本月的限流计数？\n审计与账单不受影响。`,
    { confirmText: '清零', title: '清零限流计数' },
  )
  if (!ok) return
  try {
    await api.post(`/admin/v1/keys/${row.id}/reset-quota`)
    showToast('已清零网关侧本月限流计数')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '操作失败', 'error')
  }
}

async function copyKey(): Promise<void> {
  if (!created.value) return
  try {
    await navigator.clipboard.writeText(created.value.key)
    showToast('已复制到剪贴板')
  } catch {
    showToast('浏览器拒绝了剪贴板访问，请手动复制', 'warning')
  }
}

function statusTag(status: string): 'ok' | 'warn' | 'err' | 'dim' {
  if (status === 'active') return 'ok'
  if (status === 'expired') return 'warn'
  if (status === 'revoked' || status === 'disabled') return 'err'
  return 'dim'
}

const STATUS_LABELS: Record<string, string> = {
  active: '启用中',
  expired: '已过期',
  revoked: '已吊销',
  disabled: '已禁用',
}

function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? status
}

function quotaPercent(row: ApiKeyRow): number {
  if (!row.monthlyTokenQuota) return 0
  return Math.min(100, Math.round(((row.monthTokensUsed ?? 0) / row.monthlyTokenQuota) * 100))
}

const activeCount = computed(() => rows.value.filter((row) => row.status === 'active').length)

function fmt(value: number | null): string {
  if (value === null || value === undefined) return '—'
  return value.toLocaleString('zh-CN')
}

onMounted(load)
</script>

<template>
  <div>
    <div class="cp-page-head">
      <div>
        <h2>API 密钥</h2>
        <p>为业务系统签发调用网关的密钥，支持 RPM / TPM / 月度配额 / 模型白名单与即时吊销。</p>
      </div>
      <div class="cp-page-actions">
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
        <el-button v-if="canWrite" size="small" type="primary" @click="openCreate">创建密钥</el-button>
      </div>
    </div>

    <div class="cp-notice info">
      明文密钥<strong>只在创建响应里出现一次</strong>：库里只存 sha256 哈希，
      事后任何角色、任何接口都读不回明文。请创建后立即保存到密码管理器。
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>密钥列表</h3>
          <div class="desc">
            共 {{ total }} 个密钥，当前页启用中 {{ activeCount }} 个；修改配额、禁用或吊销都会立即生效
          </div>
        </div>
        <div class="cp-row">
          <el-input
            v-model="keyword"
            placeholder="按名称或前缀搜索"
            size="small"
            style="width: 210px"
            clearable
            @keyup.enter="load"
            @clear="page = 1; load()"
          />
          <el-button size="small" :loading="loading" @click="page = 1; load()">查询</el-button>
        </div>
      </div>
      <el-table :data="rows" size="small" v-loading="loading" empty-text="还没有密钥" show-overflow-tooltip>
        <el-table-column label="名称" width="130" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="cp-key-name">{{ row.name }}</span>
          </template>
        </el-table-column>
        <el-table-column label="密钥（掩码）" width="180">
          <template #default="{ row }">
            <span class="cp-mono cp-key-mask">{{ row.masked }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="86">
          <template #default="{ row }">
            <span class="cp-tag" :class="statusTag(row.status)">{{ statusLabel(row.status) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="RPM / TPM" width="112" align="center">
          <template #default="{ row }">
            <span class="cp-limit-value">{{ row.rpmLimit || '∞' }} / {{ row.tpmLimit || '∞' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="月度配额用量" width="146">
          <template #default="{ row }">
            <template v-if="row.monthlyTokenQuota > 0">
              <div class="cp-quota-line">
                {{ fmt(row.monthTokensUsed) }} / {{ fmt(row.monthlyTokenQuota) }}
              </div>
              <el-progress
                :percentage="quotaPercent(row)"
                :stroke-width="5"
                :show-text="false"
                :status="quotaPercent(row) >= 90 ? 'exception' : undefined"
                style="margin-top: 4px"
              />
            </template>
            <span v-else class="cp-muted">不限</span>
          </template>
        </el-table-column>
        <el-table-column label="绑定模型" width="175">
          <template #default="{ row }">
            <span v-if="!row.allowedModels || row.allowedModels.length === 0" class="cp-tag dim">
              全部模型
            </span>
            <el-popover
              v-else
              placement="top"
              :width="300"
              trigger="hover"
              :show-after="200"
            >
              <template #reference>
                <span class="cp-model-bind">
                  <span class="cp-model-bind-name">{{ row.allowedModels[0] }}</span>
                  <span v-if="row.allowedModels.length > 1" class="cp-tag dim">
                    +{{ row.allowedModels.length - 1 }}
                  </span>
                </span>
              </template>
              <div class="cp-model-pop">
                <div class="cp-model-pop-title">绑定模型（{{ row.allowedModels.length }}）</div>
                <div class="cp-model-pop-list">
                  <span v-for="name in row.allowedModels" :key="name" class="cp-mono">
                    {{ name }}
                  </span>
                </div>
              </div>
            </el-popover>
          </template>
        </el-table-column>
        <el-table-column label="备注" width="145" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="cp-cell-muted">{{ row.remark || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="最近使用" width="140" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="cp-cell-muted">{{ row.lastUsedAt || '从未使用' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="180" fixed="right">
          <template #default="{ row }">
            <div class="cp-actions-cell">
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
            </div>
          </template>
        </el-table-column>
      </el-table>

      <div class="cp-table-footer cp-keys-footer">
        <span class="cp-field-help">密钥仅在创建时展示一次明文，列表只显示前缀与末 4 位</span>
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
    <el-dialog v-model="dialog" :title="editing ? '编辑密钥配置' : '创建密钥'" width="620">
      <el-form label-position="top" class="cp-compact-form">
        <div class="cp-form-grid">
          <el-form-item label="密钥名称" class="cp-span-2">
            <el-input v-model="form.name" placeholder="例如：erp-agent-prod" />
          </el-form-item>
          <el-form-item label="RPM（每分钟请求）">
            <el-input-number v-model="form.rpmLimit" :min="0" :max="1000000" controls-position="right" />
            <div class="cp-field-help">0 表示不限制</div>
          </el-form-item>
          <el-form-item label="TPM（每分钟 token）">
            <el-input-number v-model="form.tpmLimit" :min="0" :max="1000000000" :step="1000" controls-position="right" />
            <div class="cp-field-help">0 表示不限制</div>
          </el-form-item>
          <el-form-item label="月度 token 配额">
            <el-input-number v-model="form.monthlyTokenQuota" :min="0" :step="100000" controls-position="right" />
            <div class="cp-field-help">0 表示不限制</div>
          </el-form-item>
          <el-form-item label="并发流上限">
            <el-input-number v-model="form.concurrencyLimit" :min="0" :max="100000" controls-position="right" />
            <div class="cp-field-help">0 表示不限制</div>
          </el-form-item>
          <el-form-item label="绑定可用模型" class="cp-span-2">
            <el-select
              v-model="form.allowedModels"
              multiple
              filterable
              allow-create
              collapse-tags
              collapse-tags-tooltip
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
          <el-form-item v-if="editing" label="启用状态">
            <div class="cp-switch-line">
              <el-switch v-model="form.enabled" />
              <span class="cp-field-help" style="margin-top: 0">关闭后请求立即 401</span>
            </div>
          </el-form-item>
          <el-form-item label="备注" class="cp-span-2">
            <el-input v-model="form.remark" placeholder="给谁用、绑哪个业务（可选）" />
          </el-form-item>
        </div>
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
      width="560"
      :close-on-click-modal="false"
      @closed="created = null"
    >
      <div class="cp-notice warn">
        这是<strong>唯一一次</strong>显示明文密钥。关闭本窗口后，任何接口都无法再取回它。
      </div>
      <div class="cp-key-once cp-key-once--strong">{{ created?.key }}</div>
      <div class="cp-row" style="margin-top: 12px">
        <el-button size="small" type="primary" plain @click="copyKey">复制密钥</el-button>
        <span class="cp-spacer" />
        <span class="cp-tag ok">已写入网关库，立即生效</span>
      </div>
      <div class="cp-secret-grid">
        <div><span>名称</span><strong>{{ created?.name }}</strong></div>
        <div><span>前缀</span><strong class="cp-mono">{{ created?.keyPrefix }}…</strong></div>
        <div><span>RPM 上限</span><strong>{{ created?.rpmLimit || '不限' }}</strong></div>
        <div><span>绑定模型</span><strong>{{ created?.allowedModels?.length ? `${created.allowedModels.length} 个` : '全部' }}</strong></div>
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
