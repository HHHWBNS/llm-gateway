<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'

import { api, type AdminAuditRow, type ConversationRow, type Paged, type RequestLog } from '../api'
import { showToast } from '../store'
import ProviderLogo from '../components/ProviderLogo.vue'

const tab = ref('requests')

/* ---------------- 请求日志 ---------------- */
const rows = ref<RequestLog[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(50)
const loading = ref(false)
const filters = reactive({
  traceId: '',
  modelName: '',
  status: '',
  keyId: '' as string | number,
  start: '',
  end: '',
})

const detailVisible = ref(false)
const detail = ref<Record<string, unknown> | null>(null)

const STATUS_OPTIONS = [
  'ok',
  'upstream_error',
  'rate_limited',
  'auth_error',
  'rejected',
  'client_abort',
]

async function loadRequests(): Promise<void> {
  loading.value = true
  try {
    const result = await api.get<Paged<RequestLog>>('/admin/v1/logs/requests', {
      traceId: filters.traceId || undefined,
      modelName: filters.modelName || undefined,
      status: filters.status || undefined,
      keyId: filters.keyId || undefined,
      start: filters.start || undefined,
      end: filters.end || undefined,
      page: page.value,
      pageSize: pageSize.value,
    })
    rows.value = result.items
    total.value = result.total
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '加载失败', 'error')
  } finally {
    loading.value = false
  }
}

async function openDetail(traceId: string): Promise<void> {
  try {
    detail.value = await api.get<Record<string, unknown>>(`/admin/v1/logs/requests/${traceId}`)
    detailVisible.value = true
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '查询详情失败', 'error')
  }
}

/* ---------------- 管理审计 ---------------- */
const audits = ref<AdminAuditRow[]>([])
const auditTotal = ref(0)
const auditPage = ref(1)
const auditFilters = reactive({ actor: '', action: '', result: '' })

async function loadAudits(): Promise<void> {
  loading.value = true
  try {
    const result = await api.get<Paged<AdminAuditRow>>('/admin/v1/logs/admin', {
      actor: auditFilters.actor || undefined,
      action: auditFilters.action || undefined,
      result: auditFilters.result || undefined,
      page: auditPage.value,
      pageSize: pageSize.value,
    })
    audits.value = result.items
    auditTotal.value = result.total
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '加载失败', 'error')
  } finally {
    loading.value = false
  }
}

/* ---------------- 对话采样 ---------------- */
const conversations = ref<ConversationRow[]>([])
const conversationTotal = ref(0)
const conversationPage = ref(1)

async function loadConversations(): Promise<void> {
  loading.value = true
  try {
    const result = await api.get<Paged<ConversationRow>>('/admin/v1/logs/conversations', {
      page: conversationPage.value,
      pageSize: 20,
    })
    conversations.value = result.items
    conversationTotal.value = result.total
  } catch (exc) {
    // 网关可能会关闭对话采样（采样率 0），这不影响审计页可用
    conversations.value = []
    conversationTotal.value = 0
    showToast(exc instanceof Error ? exc.message : '拉取对话采样失败', 'error')
  } finally {
    loading.value = false
  }
}

function statusTag(status: string): 'ok' | 'warn' | 'err' | 'dim' {
  if (status === 'ok') return 'ok'
  if (status === 'rate_limited' || status === 'client_abort' || status === 'rejected') return 'warn'
  return 'err'
}

function fmt(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return value.toLocaleString('zh-CN')
}

function pretty(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

function onTabChange(name: string | number): void {
  if (name === 'requests') void loadRequests()
  else if (name === 'admin') void loadAudits()
  else void loadConversations()
}

onMounted(loadRequests)
</script>

<template>
  <div>
    <div class="cp-page-head">
      <div>
        <h2>审计日志</h2>
        <p>按 traceId 检索请求全链路、查看管理操作审计与合规采样记录；请求入库即可见。</p>
      </div>
    </div>

    <el-tabs v-model="tab" class="cp-card" @tab-change="onTabChange">
      <el-tab-pane label="请求审计" name="requests">
        <div class="cp-filter-bar">
          <el-input
            v-model="filters.traceId"
            placeholder="traceId（支持前缀）"
            size="small"
            style="width: 240px"
            clearable
          />
          <el-input v-model="filters.modelName" placeholder="模型名" size="small" style="width: 150px" clearable />
          <el-select v-model="filters.status" placeholder="状态" size="small" style="width: 150px" clearable>
            <el-option v-for="s in STATUS_OPTIONS" :key="s" :label="s" :value="s" />
          </el-select>
          <el-input v-model="filters.keyId" placeholder="密钥 id" size="small" style="width: 110px" clearable />
          <el-date-picker
            v-model="filters.start"
            type="date"
            placeholder="开始日期"
            size="small"
            value-format="YYYY-MM-DD"
            style="width: 150px"
          />
          <el-date-picker
            v-model="filters.end"
            type="date"
            placeholder="结束日期"
            size="small"
            value-format="YYYY-MM-DD"
            style="width: 150px"
          />
          <el-button size="small" :loading="loading" @click="page = 1; loadRequests()">查询</el-button>
        </div>

        <div>
          <div class="cp-card-head">
            <div>
              <h3>请求日志</h3>
              <div class="desc">
                与管理面同库同进程：请求一落库这里就能查到，没有同步延迟。
                点某行看该 traceId 的完整记录与关联的管理操作
              </div>
            </div>
          </div>
          <el-table
            :data="rows"
            size="small"
            v-loading="loading"
            class="cp-clickable-table"
            empty-text="没有符合条件的请求"
            @row-click="(row: RequestLog) => openDetail(row.traceId)"
          >
            <el-table-column label="traceId" min-width="180">
              <template #default="{ row }">
                <span class="cp-mono">{{ row.traceId }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="createdAt" label="时间（UTC）" width="170" />
            <el-table-column prop="modelName" label="模型" width="130" />
            <el-table-column label="供应商" width="130" show-overflow-tooltip>
              <template #default="{ row }">
                <span class="cp-logo-cell">
                  <ProviderLogo :name="row.providerName" :size="16" />
                  <span>{{ row.providerName }}</span>
                </span>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="120">
              <template #default="{ row }">
                <span class="cp-tag" :class="statusTag(row.status)">{{ row.status }}</span>
              </template>
            </el-table-column>
            <el-table-column label="流式" width="70">
              <template #default="{ row }">{{ row.isStream ? '是' : '否' }}</template>
            </el-table-column>
            <el-table-column label="Token" width="110">
              <template #default="{ row }">{{ fmt(row.totalTokens) }}</template>
            </el-table-column>
            <el-table-column label="TTFT" width="90">
              <template #default="{ row }">{{ row.ttftMs ?? '—' }} ms</template>
            </el-table-column>
            <el-table-column label="耗时" width="90">
              <template #default="{ row }">{{ row.durationMs }} ms</template>
            </el-table-column>
            <el-table-column label="重试" width="70">
              <template #default="{ row }">{{ row.retryCount }}</template>
            </el-table-column>
            <el-table-column label="成本" width="100">
              <template #default="{ row }">¥{{ row.cost.toFixed(6) }}</template>
            </el-table-column>
          </el-table>
          <div class="cp-table-footer">
            <el-pagination
              v-model:current-page="page"
              v-model:page-size="pageSize"
              :total="total"
              :page-sizes="[50, 100, 200]"
              layout="total, sizes, prev, pager, next"
              size="small"
              @current-change="loadRequests"
              @size-change="loadRequests"
            />
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="管理操作审计" name="admin">
        <div class="cp-filter-bar">
          <el-input v-model="auditFilters.actor" placeholder="操作人" size="small" style="width: 150px" clearable />
          <el-input v-model="auditFilters.action" placeholder="动作（如 key.）" size="small" style="width: 170px" clearable />
          <el-select v-model="auditFilters.result" placeholder="结果" size="small" style="width: 120px" clearable>
            <el-option label="ok" value="ok" />
            <el-option label="denied" value="denied" />
            <el-option label="error" value="error" />
          </el-select>
          <el-button size="small" :loading="loading" @click="auditPage = 1; loadAudits()">查询</el-button>
        </div>
        <div>
          <el-table :data="audits" size="small" v-loading="loading" empty-text="没有操作记录" show-overflow-tooltip>
            <el-table-column prop="createdAt" label="时间（UTC）" width="180" />
            <el-table-column prop="actorName" label="操作人" width="120" />
            <el-table-column prop="action" label="动作" width="170" />
            <el-table-column label="目标" min-width="170">
              <template #default="{ row }">
                {{ row.targetType }}<span v-if="row.targetId">#{{ row.targetId }}</span>
              </template>
            </el-table-column>
            <el-table-column label="结果" width="90">
              <template #default="{ row }">
                <span class="cp-tag" :class="row.result === 'ok' ? 'ok' : row.result === 'denied' ? 'warn' : 'err'">
                  {{ row.result }}
                </span>
              </template>
            </el-table-column>
            <el-table-column prop="clientIp" label="来源 IP" width="130" />
            <el-table-column prop="message" label="说明" min-width="180" />
            <el-table-column label="变更内容" min-width="220">
              <template #default="{ row }">
                <el-popover placement="left" width="520" trigger="click">
                  <template #reference>
                    <el-button link size="small">查看</el-button>
                  </template>
                  <div class="cp-mono" style="white-space: pre-wrap; max-height: 400px; overflow: auto">
                    变更前：{{ pretty(row.before) }}
                    变更后：{{ pretty(row.after) }}
                  </div>
                </el-popover>
              </template>
            </el-table-column>
          </el-table>
          <div class="cp-table-footer">
            <el-pagination
              v-model:current-page="auditPage"
              :page-size="pageSize"
              :total="auditTotal"
              layout="total, prev, pager, next"
              size="small"
              @current-change="loadAudits"
            />
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="对话采样" name="conversations">
        <div class="cp-notice info">
          对话内容默认<strong>不落库</strong>（网关侧 <code>GW_CONVERSATION_SAMPLE_RATE=0</code>）。
          开启采样后这里才有数据；采样内容属于敏感信息，请按合规要求使用。
        </div>
        <div>
          <el-table :data="conversations" size="small" v-loading="loading" empty-text="没有采样数据（可能未开启采样）" show-overflow-tooltip>
            <el-table-column prop="traceId" label="traceId" width="220">
              <template #default="{ row }">
                <span class="cp-mono">{{ row.traceId }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="modelName" label="模型" width="150" />
            <el-table-column prop="createdAt" label="时间（UTC）" width="180" />
            <el-table-column label="内容" min-width="320">
              <template #default="{ row }">
                <el-popover placement="left" width="620" trigger="click">
                  <template #reference>
                    <el-button link size="small">展开</el-button>
                  </template>
                  <div class="cp-mono" style="white-space: pre-wrap; max-height: 420px; overflow: auto">
                    {{ pretty(row.messages) }}
                  </div>
                </el-popover>
              </template>
            </el-table-column>
          </el-table>
          <div class="cp-table-footer">
            <el-pagination
              v-model:current-page="conversationPage"
              :page-size="20"
              :total="conversationTotal"
              layout="total, prev, pager, next"
              size="small"
              @current-change="loadConversations"
            />
          </div>
        </div>
      </el-tab-pane>
    </el-tabs>

    <el-dialog v-model="detailVisible" title="traceId 详情" width="820">
      <template v-if="detail">
        <div class="cp-notice info">
          数据来源：{{ detail.source === 'gateway' ? '网关同库（请求日志 + 对话采样）' : detail.source }}
        </div>
        <el-descriptions :column="2" border size="small">
          <el-descriptions-item label="traceId">{{ (detail.request as Record<string, unknown>)?.traceId }}</el-descriptions-item>
          <el-descriptions-item label="状态">{{ (detail.request as Record<string, unknown>)?.status }}</el-descriptions-item>
          <el-descriptions-item label="模型">{{ (detail.request as Record<string, unknown>)?.modelName }}</el-descriptions-item>
          <el-descriptions-item label="供应商">
            <span class="cp-logo-cell">
              <ProviderLogo
                :name="(detail.request as Record<string, unknown>)?.providerName as string"
                :size="16"
              />
              <span>{{ (detail.request as Record<string, unknown>)?.providerName }}</span>
            </span>
          </el-descriptions-item>
          <el-descriptions-item label="输入 Token">{{ (detail.request as Record<string, unknown>)?.promptTokens }}</el-descriptions-item>
          <el-descriptions-item label="输出 Token">{{ (detail.request as Record<string, unknown>)?.completionTokens }}</el-descriptions-item>
          <el-descriptions-item label="TTFT">{{ (detail.request as Record<string, unknown>)?.ttftMs }} ms</el-descriptions-item>
          <el-descriptions-item label="故障转移次数">{{ (detail.request as Record<string, unknown>)?.retryCount }}</el-descriptions-item>
          <el-descriptions-item label="成本">¥{{ (detail.request as Record<string, unknown>)?.cost }}</el-descriptions-item>
          <el-descriptions-item label="用量来源">{{ (detail.request as Record<string, unknown>)?.usageSource }}</el-descriptions-item>
          <el-descriptions-item label="错误信息" :span="2">
            {{ (detail.request as Record<string, unknown>)?.errorMessage ?? '—' }}
          </el-descriptions-item>
        </el-descriptions>

        <div v-if="detail.conversation" style="margin-top: 14px">
          <h4 style="margin: 0 0 8px">对话内容（采样）</h4>
          <pre class="cp-mono" style="max-height: 300px; overflow: auto; background: var(--cp-code-bg); border: 1px solid var(--cp-border); padding: 12px; border-radius: 8px">{{ pretty((detail.conversation as Record<string, unknown>)?.messages) }}</pre>
        </div>

        <div v-if="(detail.relatedAdminActions as unknown[])?.length" style="margin-top: 14px">
          <h4 style="margin: 0 0 8px">关联的管理操作</h4>
          <el-table :data="detail.relatedAdminActions as AdminAuditRow[]" size="small" show-overflow-tooltip>
            <el-table-column prop="createdAt" label="时间" width="180" />
            <el-table-column prop="actorName" label="操作人" width="120" />
            <el-table-column prop="action" label="动作" width="160" />
            <el-table-column prop="result" label="结果" width="90" />
          </el-table>
        </div>
      </template>
    </el-dialog>
  </div>
</template>
