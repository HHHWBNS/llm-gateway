<script setup lang="ts">
import { computed, onMounted, ref } from "vue";

import { api, type Overview, type PurgePreview } from "../api";
import { confirmDialog, showToast, state } from "../store";
import BarChart from "../components/BarChart.vue";
import ProviderLogo from "../components/ProviderLogo.vue";

const windowKey = ref("15m");
const overview = ref<Overview | null>(null);
const series = ref<
  Array<{
    label: string;
    requests: number;
    errors: number;
    tokens: number;
    cost: number;
    ttftAvgMs: number | null;
  }>
>([]);
const loading = ref(false);

const canWrite = computed(() => state.permissions.includes("model.write"));

async function load(): Promise<void> {
  loading.value = true;
  try {
    overview.value = await api.get<Overview>("/admin/v1/dashboard/overview", {
      window: windowKey.value,
    });
    const ts = await api.get<{ series: typeof series.value }>("/admin/v1/dashboard/timeseries", {
      window: "1h",
      buckets: 12,
    });
    series.value = ts.series;
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : "加载大盘失败", "error");
  } finally {
    loading.value = false;
  }
}

async function resetBreakers(): Promise<void> {
  const ok = await confirmDialog("确认重置所有熔断器？仅在确认上游已恢复时使用。", {
    confirmText: "重置",
    title: "重置熔断器",
  });
  if (!ok) return;
  try {
    const result = await api.post<{ cleared: number }>("/admin/v1/dashboard/breakers/reset");
    showToast(`已重置 ${result.cleared} 个熔断器`);
    await load();
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : "重置失败", "error");
  }
}

async function flushLedger(): Promise<void> {
  try {
    const result = await api.post<{ written: number; pending: number }>("/admin/v1/dashboard/flush");
    showToast(`已刷盘 ${result.written} 条，队列剩余 ${result.pending}`);
    await load();
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : "刷盘失败", "error");
  }
}

/** 清理过期日志：先演练拿到行数，再让用户确认 —— 删除不可逆。 */
async function purgeLogs(): Promise<void> {
  try {
    const preview = await api.post<PurgePreview>("/admin/v1/logs/purge", undefined, {
      dryRun: true,
    });
    const would = preview.wouldDelete ?? { requests: 0, conversations: 0 };
    if (would.requests === 0 && would.conversations === 0) {
      showToast(
        `没有超过保留期的数据（请求日志 ${preview.logRetentionDays} 天 / 对话采样 ${preview.conversationRetentionDays} 天）`,
        "info",
      );
      return;
    }
    const ok = await confirmDialog(
      `将删除（不可恢复）：\n` +
        `  请求日志 ${would.requests} 行（早于 ${preview.logRetentionDays} 天）\n` +
        `  对话采样 ${would.conversations} 行（早于 ${preview.conversationRetentionDays} 天）\n` +
        `这些是审计事实数据，删除后按 traceId 就查不到了。`,
      { confirmText: "删除", title: "清理过期日志" },
    );
    if (!ok) return;
    const result = await api.post<PurgePreview>("/admin/v1/logs/purge");
    const done = result.deleted ?? { requests: 0, conversations: 0 };
    showToast(`已清理：请求日志 ${done.requests} 行、对话采样 ${done.conversations} 行`);
    await load();
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : "清理失败", "error");
  }
}

function fmt(value: number | null | undefined, digits = 0): string {
  if (value === null || value === undefined) return "—";
  return value.toLocaleString("zh-CN", { maximumFractionDigits: digits });
}

onMounted(load);
</script>

<template>
  <div>
    <div class="cp-page-head">
      <div>
        <h2>监控大盘</h2>
        <p>实时掌握请求流量、延迟、成本与网关保护状态；数据来自落库事实 + 进程实时指标。</p>
      </div>
      <div class="cp-page-actions">
        <el-radio-group v-model="windowKey" size="small" @change="load">
          <el-radio-button value="5m">5 分钟</el-radio-button>
          <el-radio-button value="15m">15 分钟</el-radio-button>
          <el-radio-button value="1h">1 小时</el-radio-button>
          <el-radio-button value="24h">24 小时</el-radio-button>
          <el-radio-button value="7d">7 天</el-radio-button>
        </el-radio-group>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
        <el-button size="small" @click="flushLedger">立即刷盘审计</el-button>
        <el-button v-if="canWrite" size="small" @click="purgeLogs">清理过期日志</el-button>
        <el-button v-if="canWrite" size="small" @click="resetBreakers">重置熔断器</el-button>
      </div>
    </div>

    <div class="cp-notice info">
      同一个进程同时提供业务面 <code>/v1/*</code> 与管理面 <code>/admin/v1/*</code>，配置同库即写即生效；
      页面配置就是网关正在读的那份数据。
    </div>

    <div class="cp-grid cp-grid-4" v-loading="loading">
      <div class="cp-stat">
        <div class="label">请求量</div>
        <div class="value">{{ fmt(overview?.metrics.requests) }}</div>
        <div class="hint">
          窗口 {{ overview?.window }} · 流式 {{ fmt(overview?.metrics.streamRequests) }}
        </div>
      </div>
      <div class="cp-stat" :class="(overview?.metrics.errorRate ?? 0) > 0.05 ? 'red' : 'green'">
        <div class="label">错误率</div>
        <div
          class="value"
          :style="{ color: (overview?.metrics.errorRate ?? 0) > 0.05 ? 'var(--cp-err)' : undefined }"
        >
          {{ ((overview?.metrics.errorRate ?? 0) * 100).toFixed(2) }}%
        </div>
        <div class="hint">失败 {{ fmt(overview?.metrics.errors) }} 次</div>
      </div>
      <div class="cp-stat violet">
        <div class="label">Token 消耗</div>
        <div class="value">{{ fmt(overview?.metrics.totalTokens) }}</div>
        <div class="hint">
          输入 {{ fmt(overview?.metrics.promptTokens) }} / 输出
          {{ fmt(overview?.metrics.completionTokens) }}
        </div>
      </div>
      <div class="cp-stat amber">
        <div class="label">成本</div>
        <div class="value">¥{{ fmt(overview?.metrics.cost, 4) }}</div>
        <div class="hint">按模型登记单价估算</div>
      </div>
      <div class="cp-stat">
        <div class="label">首字延迟 P95</div>
        <div class="value">{{ fmt(overview?.metrics.ttftP95Ms) }}<small> ms</small></div>
        <div class="hint">
          平均 {{ fmt(overview?.metrics.ttftAvgMs, 1) }} ms · 仅统计拿到过首字的请求
        </div>
      </div>
      <div class="cp-stat green">
        <div class="label">活跃 SSE 连接</div>
        <div class="value">{{ fmt(overview?.gatewayRuntime.activeStreams) }}</div>
        <div class="hint">进程级 · 单实例视角</div>
      </div>
      <div class="cp-stat violet">
        <div class="label">审计队列积压</div>
        <div class="value">
          {{ fmt(overview?.gatewayRuntime.auditQueue?.queued as number) }}
        </div>
        <div class="hint">
          已落库 {{ fmt(overview?.gatewayRuntime.auditQueue?.flushed as number) }} · 丢弃
          {{ fmt(overview?.gatewayRuntime.auditQueue?.dropped as number) }}
        </div>
      </div>
      <div class="cp-stat" :class="overview?.gatewayRuntime.limiter?.degraded ? 'red' : 'green'">
        <div class="label">限流后端</div>
        <div class="value" style="font-size: 18px">
          <span class="cp-tag" :class="overview?.gatewayRuntime.limiter?.degraded ? 'err' : 'ok'">
            {{ overview?.gatewayRuntime.limiter?.backend ?? "未知" }}
          </span>
        </div>
        <div class="hint">
          {{
            overview?.gatewayRuntime.limiter?.degraded
              ? "已降级为内存限流，多实例会放大配额"
              : "Redis 滑动窗口正常"
          }}
        </div>
      </div>
    </div>

    <div class="cp-row" style="color: var(--cp-text-dim); font-size: 11.5px; gap: 16px">
      <span>配置版本：{{ overview?.configVersion ?? "—" }}（写入后各实例 ≤3 秒热加载）</span>
      <span>数据保留：请求日志 {{ overview?.retention?.logRetentionDays ?? "—" }} 天 · 对话采样 {{ overview?.retention?.conversationRetentionDays ?? "—" }} 天</span>
    </div>

    <div class="cp-grid cp-grid-2">
      <div class="cp-card">
        <div class="cp-card-head">
          <div>
            <h3>请求量趋势</h3>
            <div class="desc">近 1 小时，按 12 个等分桶</div>
          </div>
        </div>
        <BarChart
          :points="series.map((s) => ({ label: s.label, value: s.requests }))"
          :height="180"
        />
      </div>
      <div class="cp-card">
        <div class="cp-card-head">
          <div>
            <h3>Token 消耗趋势</h3>
            <div class="desc">近 1 小时</div>
          </div>
        </div>
        <BarChart
          :points="series.map((s) => ({ label: s.label, value: s.tokens }))"
          :height="180"
          color="#16a34a"
        />
      </div>
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>分模型指标</h3>
          <div class="desc">窗口内按模型聚合；延迟分位来自逐条日志重算，不是估算值</div>
        </div>
      </div>
      <el-table :data="overview?.byModel ?? []" size="small" empty-text="窗口内没有请求" show-overflow-tooltip>
        <el-table-column prop="modelName" label="模型" min-width="160" />
        <el-table-column label="供应商" min-width="150" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="cp-logo-cell">
              <ProviderLogo :name="row.providerName" :size="16" />
              <span>{{ row.providerName }}</span>
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="requests" label="请求" width="90" />
        <el-table-column label="错误率" width="100">
          <template #default="{ row }">{{ ((row.errorRate ?? 0) * 100).toFixed(2) }}%</template>
        </el-table-column>
        <el-table-column label="TTFT P95" width="110">
          <template #default="{ row }">{{ fmt(row.ttftP95Ms) }} ms</template>
        </el-table-column>
        <el-table-column label="Token" width="120">
          <template #default="{ row }">{{ fmt(row.totalTokens) }}</template>
        </el-table-column>
        <el-table-column label="成本" width="110">
          <template #default="{ row }">¥{{ fmt(row.cost, 4) }}</template>
        </el-table-column>
      </el-table>
    </div>

    <div class="cp-grid cp-grid-2">
      <div class="cp-card">
        <div class="cp-card-head">
          <div>
            <h3>网关保护状态</h3>
            <div class="desc">熔断器与在途并发（进程级）</div>
          </div>
        </div>
        <el-table
          :data="overview?.gatewayRuntime.breakers ?? []"
          size="small"
          empty-text="没有熔断记录"
        >
          <el-table-column prop="key" label="候选（provider:model）" min-width="150" />
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <span
                class="cp-tag"
                :class="row.state === 'closed' ? 'ok' : row.state === 'open' ? 'err' : 'warn'"
              >
                {{ row.state }}
              </span>
            </template>
          </el-table-column>
          <el-table-column prop="failures" label="连续失败" width="90" />
          <el-table-column label="冷却剩余" width="100">
            <template #default="{ row }">{{ row.cooldown_remaining_sec }}s</template>
          </el-table-column>
        </el-table>
        <div v-if="overview?.gatewayRuntime.counters" style="margin-top: 10px" class="cp-row">
          <span
            v-for="(value, key) in overview.gatewayRuntime.counters"
            :key="key"
            class="cp-tag dim"
          >
            {{ key }}: {{ value }}
          </span>
        </div>
      </div>

      <div class="cp-card">
        <div class="cp-card-head">
          <div>
            <h3>库存与后台任务</h3>
            <div class="desc">配置即生效（同库），这里看规模与后台任务水位</div>
          </div>
        </div>
        <div class="cp-grid cp-grid-3">
          <div class="cp-stat">
            <div class="label">供应商</div>
            <div class="value">{{ overview?.inventory.providers ?? 0 }}</div>
            <div class="hint">启用 {{ overview?.inventory.providersEnabled ?? 0 }}</div>
          </div>
          <div class="cp-stat violet">
            <div class="label">模型实例</div>
            <div class="value">{{ overview?.inventory.models ?? 0 }}</div>
            <div class="hint">启用 {{ overview?.inventory.modelsEnabled ?? 0 }}</div>
          </div>
          <div class="cp-stat green">
            <div class="label">API 密钥</div>
            <div class="value">{{ overview?.inventory.keys ?? 0 }}</div>
            <div class="hint">不含已吊销</div>
          </div>
        </div>
        <div class="cp-grid cp-grid-2" style="margin-top: 14px; font-size: 12px; color: var(--cp-text-dim)">
          <div>配置重载次数：{{ overview?.backgroundJobs?.configReloads ?? "—" }}</div>
          <div>健康检查轮次：{{ overview?.backgroundJobs?.healthChecks ?? "—" }}</div>
          <div>累计触发告警：{{ overview?.backgroundJobs?.alertsFired ?? "—" }}</div>
          <div>最近账单滚动：{{ overview?.backgroundJobs?.lastRollup ?? "—" }}</div>
          <div>累计清理：{{ fmt(overview?.backgroundJobs?.purgedRows) }} 行</div>
          <div>最近一次清理：{{ overview?.backgroundJobs?.lastPurge ?? "—" }}</div>
        </div>
      </div>
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>最近告警</h3>
          <div class="desc">由进程内后台任务按周期评估（读旁路日志聚合 + 运行时指标）</div>
        </div>
      </div>
      <el-table :data="overview?.recentAlerts ?? []" size="small" empty-text="没有告警事件" show-overflow-tooltip>
        <el-table-column prop="createdAt" label="时间（UTC）" width="180" />
        <el-table-column prop="ruleName" label="规则" min-width="160" />
        <el-table-column label="严重度" width="100">
          <template #default="{ row }">
            <span
              class="cp-tag"
              :class="
                row.severity === 'critical' ? 'err' : row.severity === 'warning' ? 'warn' : 'dim'
              "
            >
              {{ row.severity }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="value" label="实测值" width="110" />
        <el-table-column prop="threshold" label="阈值" width="100" />
        <el-table-column prop="message" label="说明" min-width="240" />
      </el-table>
    </div>
  </div>
</template>
