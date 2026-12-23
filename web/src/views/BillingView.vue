<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import { api, type AlertEvent, type AlertRule, type BillingReport, type MonthlyBilling, type Paged } from '../api'
import { confirmDialog, showToast, state } from '../store'
import BarChart from '../components/BarChart.vue'

const monthly = ref<MonthlyBilling | null>(null)
const range = reactive({ start: '', end: '' })
const realtime = ref<BillingReport | null>(null)
const loading = ref(false)
const canExport = computed(() => state.permissions.includes('billing.export'))

const rules = ref<AlertRule[]>([])
const events = ref<AlertEvent[]>([])
const ruleDialog = ref(false)
const ruleForm = reactive({
  name: '',
  metric: 'ttft_p95_ms',
  comparator: 'gt',
  threshold: 3000,
  windowSec: 300,
  severity: 'warning',
})

const METRIC_LABELS: Record<string, string> = {
  ttft_p95_ms: '首字延迟 P95 (ms)',
  ttft_avg_ms: '首字延迟均值 (ms)',
  error_rate: '错误率 (0~1)',
  qps: 'QPS',
  tokens_per_min: '每分钟 token',
  active_streams: '活跃 SSE 连接',
  requests: '请求数',
}

function defaultRange(): void {
  const end = new Date()
  const start = new Date(end.getTime() - 6 * 86400_000)
  range.end = end.toISOString().slice(0, 10)
  range.start = start.toISOString().slice(0, 10)
}

async function load(): Promise<void> {
  loading.value = true
  try {
    monthly.value = await api.get<MonthlyBilling>('/admin/v1/billing/monthly')
    if (!range.start) defaultRange()
    realtime.value = await api.get<BillingReport>('/admin/v1/billing/report', {
      start: range.start,
      end: range.end,
      source: 'realtime',
    })
    rules.value = await api.get<AlertRule[]>('/admin/v1/alerts/rules')
    const eventPage = await api.get<Paged<AlertEvent>>('/admin/v1/alerts/events', { pageSize: 20 })
    events.value = eventPage.items
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '加载失败', 'error')
  } finally {
    loading.value = false
  }
}

async function exportCsv(source: 'daily' | 'realtime'): Promise<void> {
  try {
    const text = await api.getText('/admin/v1/billing/export', {
      start: range.start,
      end: range.end,
      source,
    })
    const blob = new Blob([text], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `billing-${range.start}_${range.end}.csv`
    link.click()
    URL.revokeObjectURL(url)
    showToast(`已导出（${source === 'daily' ? '按天聚合口径' : '实时口径'}）`)
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '导出失败', 'error')
  }
}

async function rollup(): Promise<void> {
  try {
    // days 是查询参数，不是请求体 —— 走 api.post 的第三个参数传
    const result = await api.post<{ days: number; rows: number }>(
      '/admin/v1/billing/rollup',
      undefined,
      { days: 7 },
    )
    showToast(`已滚动最近 ${result.days} 天：写入 ${result.rows} 行聚合`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '滚动失败', 'error')
  }
}

async function saveRule(): Promise<void> {
  try {
    await api.post('/admin/v1/alerts/rules', {
      name: ruleForm.name,
      metric: ruleForm.metric,
      comparator: ruleForm.comparator,
      threshold: ruleForm.threshold,
      windowSec: ruleForm.windowSec,
      severity: ruleForm.severity,
      enabled: true,
    })
    ruleDialog.value = false
    showToast('告警规则已创建')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '创建失败', 'error')
  }
}

async function toggleRule(rule: AlertRule): Promise<void> {
  try {
    await api.patch(`/admin/v1/alerts/rules/${rule.id}`, { enabled: !rule.enabled })
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '更新失败', 'error')
  }
}

async function deleteRule(rule: AlertRule): Promise<void> {
  const ok = await confirmDialog(`确认删除规则「${rule.name}」？`, {
    confirmText: '删除',
    title: '删除告警规则',
  })
  if (!ok) return
  try {
    await api.del(`/admin/v1/alerts/rules/${rule.id}`)
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '删除失败', 'error')
  }
}

async function evaluateNow(): Promise<void> {
  try {
    const result = await api.get<{ count: number; fired: unknown[] }>('/admin/v1/alerts/evaluate')
    showToast(result.count ? `触发 ${result.count} 条告警` : '本次评估没有触发告警', result.count ? 'warning' : 'info')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '评估失败', 'error')
  }
}

function fmt(value: number | null | undefined, digits = 0): string {
  if (value === null || value === undefined) return '—'
  return value.toLocaleString('zh-CN', { maximumFractionDigits: digits })
}

onMounted(load)
</script>

<template>
  <div>
    <div class="cp-page-head">
      <div>
        <h2>账单计量</h2>
        <p>按区间查看请求量、Token、成本与配额占用，同时管理网关告警规则与告警事件。</p>
      </div>
      <div class="cp-page-actions">
        <el-date-picker v-model="range.start" type="date" size="small" value-format="YYYY-MM-DD" placeholder="开始" style="width: 130px" />
        <el-date-picker v-model="range.end" type="date" size="small" value-format="YYYY-MM-DD" placeholder="结束" style="width: 130px" />
        <el-button size="small" :loading="loading" @click="load">查询</el-button>
        <el-button size="small" @click="rollup">滚动聚合</el-button>
        <el-button v-if="canExport" size="small" @click="exportCsv('realtime')">导出（实时口径）</el-button>
        <el-button v-if="canExport" size="small" type="primary" @click="exportCsv('daily')">导出（账单口径）</el-button>
      </div>
    </div>

    <div class="cp-notice info">
      两套口径，页面上都要分得清：<strong>实时口径</strong>直接聚合日志副本（秒级可见），
      <strong>账单口径</strong>按天滚动聚合（导出用，避免全表扫明细）。两者同源、粒度不同。
    </div>

    <div class="cp-grid cp-grid-4" v-loading="loading">
      <div class="cp-stat">
        <div class="label">请求数（区间）</div>
        <div class="value">{{ fmt(realtime?.summary.requests) }}</div>
        <div class="hint">成功 {{ fmt(realtime?.summary.success) }} / 失败 {{ fmt(realtime?.summary.errors) }}</div>
      </div>
      <div class="cp-stat violet">
        <div class="label">Token 总量</div>
        <div class="value">{{ fmt(realtime?.summary.totalTokens) }}</div>
        <div class="hint">
          输入 {{ fmt(realtime?.summary.promptTokens) }} / 输出 {{ fmt(realtime?.summary.completionTokens) }}
        </div>
      </div>
      <div class="cp-stat amber">
        <div class="label">成本合计</div>
        <div class="value">¥{{ fmt(realtime?.summary.cost, 4) }}</div>
        <div class="hint">按模型登记单价估算（元）</div>
      </div>
      <div class="cp-stat green">
        <div class="label">本月</div>
        <div class="value" style="font-size: 18px">{{ monthly?.month ?? '—' }}</div>
        <div class="hint">
          本月请求 {{ fmt(monthly?.report.summary.requests) }} · ¥{{ fmt(monthly?.report.summary.cost, 4) }}
        </div>
      </div>
    </div>

    <div class="cp-grid cp-grid-2">
      <div class="cp-card">
        <div class="cp-card-head">
          <div>
            <h3>按天趋势</h3>
            <div class="desc">{{ range.start }} ~ {{ range.end }}</div>
          </div>
        </div>
        <BarChart
          :points="(realtime?.byDay ?? []).map((d) => ({ label: d.statDate.slice(5), value: d.totalTokens }))"
          color="#16a34a"
        />
      </div>
      <div class="cp-card">
        <div class="cp-card-head">
          <div>
            <h3>本月配额占用</h3>
            <div class="desc">按密钥统计，配额为 0 表示不限</div>
          </div>
        </div>
        <el-table :data="monthly?.keys ?? []" size="small" empty-text="没有密钥" max-height="260" show-overflow-tooltip>
          <el-table-column prop="name" label="密钥" min-width="130" />
          <el-table-column label="已用 / 配额" min-width="180">
            <template #default="{ row }">
              <template v-if="row.monthlyTokenQuota > 0">
                {{ fmt(row.monthTokensUsed) }} / {{ fmt(row.monthlyTokenQuota) }}
                <el-progress
                  :percentage="Math.min(100, Math.round((row.usageRatio ?? 0) * 100))"
                  :stroke-width="6"
                  :show-text="false"
                  :status="(row.usageRatio ?? 0) > 0.9 ? 'exception' : undefined"
                  style="margin-top: 4px"
                />
              </template>
              <span v-else>{{ fmt(row.monthTokensUsed) }} / 不限</span>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="90">
            <template #default="{ row }">
              <span class="cp-tag" :class="row.status === 'active' ? 'ok' : 'dim'">{{ row.status }}</span>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <div class="cp-grid cp-grid-2">
      <div class="cp-card">
        <div class="cp-card-head">
          <div>
            <h3>按模型</h3>
            <div class="desc">区间内 token 与成本</div>
          </div>
        </div>
        <el-table :data="realtime?.byModel ?? []" size="small" empty-text="区间内没有请求" show-overflow-tooltip>
          <el-table-column prop="modelName" label="模型" min-width="150" />
          <el-table-column label="请求" width="90">
            <template #default="{ row }">{{ fmt(row.requests) }}</template>
          </el-table-column>
          <el-table-column label="Token" width="120">
            <template #default="{ row }">{{ fmt(row.totalTokens) }}</template>
          </el-table-column>
          <el-table-column label="成本" width="120">
            <template #default="{ row }">¥{{ fmt(row.cost, 4) }}</template>
          </el-table-column>
        </el-table>
      </div>

      <div class="cp-card">
        <div class="cp-card-head">
          <div>
            <h3>告警规则</h3>
            <div class="desc">阈值命中即写告警事件；同窗口内同一规则只报一次</div>
          </div>
          <div class="cp-row">
            <el-button size="small" @click="evaluateNow">立即评估</el-button>
            <el-button size="small" type="primary" @click="ruleDialog = true">新增规则</el-button>
          </div>
        </div>
        <el-table :data="rules" size="small" empty-text="没有告警规则" show-overflow-tooltip>
          <el-table-column prop="name" label="名称" min-width="140" />
          <el-table-column label="指标" min-width="150">
            <template #default="{ row }">{{ METRIC_LABELS[row.metric] ?? row.metric }}</template>
          </el-table-column>
          <el-table-column label="条件" width="120">
            <template #default="{ row }">{{ row.comparator }} {{ row.threshold }}</template>
          </el-table-column>
          <el-table-column label="窗口" width="90">
            <template #default="{ row }">{{ row.windowSec }}s</template>
          </el-table-column>
          <el-table-column label="严重度" width="100">
            <template #default="{ row }">
              <span class="cp-tag" :class="row.severity === 'critical' ? 'err' : row.severity === 'warning' ? 'warn' : 'dim'">
                {{ row.severity }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="启用" width="80">
            <template #default="{ row }">
              <el-switch :model-value="row.enabled" size="small" @change="toggleRule(row)" />
            </template>
          </el-table-column>
          <el-table-column label="操作" width="80">
            <template #default="{ row }">
              <el-button link size="small" type="danger" @click="deleteRule(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>告警事件</h3>
          <div class="desc">最近 20 条</div>
        </div>
      </div>
      <el-table :data="events" size="small" empty-text="没有告警事件" show-overflow-tooltip>
        <el-table-column prop="createdAt" label="时间（UTC）" width="180" />
        <el-table-column prop="ruleName" label="规则" min-width="150" />
        <el-table-column prop="metric" label="指标" width="150" />
        <el-table-column prop="value" label="实测值" width="110" />
        <el-table-column prop="threshold" label="阈值" width="100" />
        <el-table-column label="严重度" width="100">
          <template #default="{ row }">
            <span class="cp-tag" :class="row.severity === 'critical' ? 'err' : 'warn'">{{ row.severity }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="message" label="说明" min-width="240" />
      </el-table>
    </div>

    <el-dialog v-model="ruleDialog" title="新增告警规则" width="520">
      <el-form label-width="130px">
        <el-form-item label="名称">
          <el-input v-model="ruleForm.name" placeholder="例如：网关首字延迟过高" />
        </el-form-item>
        <el-form-item label="指标">
          <el-select v-model="ruleForm.metric" style="width: 100%">
            <el-option v-for="(label, key) in METRIC_LABELS" :key="key" :label="label" :value="key" />
          </el-select>
        </el-form-item>
        <el-form-item label="比较">
          <el-select v-model="ruleForm.comparator" style="width: 100%">
            <el-option label="大于 (gt)" value="gt" />
            <el-option label="大于等于 (gte)" value="gte" />
            <el-option label="小于 (lt)" value="lt" />
            <el-option label="小于等于 (lte)" value="lte" />
          </el-select>
        </el-form-item>
        <el-form-item label="阈值">
          <el-input-number v-model="ruleForm.threshold" :precision="4" />
        </el-form-item>
        <el-form-item label="统计窗口 (秒)">
          <el-input-number v-model="ruleForm.windowSec" :min="30" :max="86400" :step="30" />
        </el-form-item>
        <el-form-item label="严重度">
          <el-select v-model="ruleForm.severity" style="width: 100%">
            <el-option label="提示" value="info" />
            <el-option label="警告" value="warning" />
            <el-option label="严重" value="critical" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="ruleDialog = false">取消</el-button>
        <el-button type="primary" @click="saveRule">创建</el-button>
      </template>
    </el-dialog>
  </div>
</template>
