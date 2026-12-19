<script setup lang="ts">
/**
 * 纯 SVG 柱状/折线图。
 *
 * 为什么不用 echarts：本机离线、装不了包；而且控制台只需要「按时间桶看趋势」，
 * 一个 60 行的 SVG 组件就够，还省 1MB 依赖。
 */
import { computed } from 'vue'

interface Point {
  label: string
  value: number
}

const props = withDefaults(
  defineProps<{
    points: Point[]
    height?: number
    color?: string
    /** 是否画成面积折线；false 为柱状 */
    area?: boolean
    /** 数值单位后缀 */
    suffix?: string
  }>(),
  { height: 160, color: '#4f8cff', area: false, suffix: '' },
)

const WIDTH = 720
const PADDING = { top: 12, right: 12, bottom: 22, left: 40 }

const maxValue = computed(() => {
  const values = props.points.map((p) => p.value)
  return values.length ? Math.max(...values, 1) : 1
})

const innerWidth = computed(() => WIDTH - PADDING.left - PADDING.right)
const innerHeight = computed(() => props.height - PADDING.top - PADDING.bottom)

const slotWidth = computed(() =>
  props.points.length ? innerWidth.value / props.points.length : innerWidth.value,
)

const bars = computed(() =>
  props.points.map((point, index) => {
    const ratio = point.value / maxValue.value
    const h = Math.max(1, ratio * innerHeight.value)
    return {
      x: PADDING.left + index * slotWidth.value + slotWidth.value * 0.2,
      y: PADDING.top + innerHeight.value - h,
      w: slotWidth.value * 0.6,
      h,
      label: point.label,
      value: point.value,
    }
  }),
)

const linePath = computed(() => {
  if (!props.points.length) return ''
  const step = props.points.length > 1 ? innerWidth.value / (props.points.length - 1) : 0
  return props.points
    .map((point, index) => {
      const x = PADDING.left + index * step
      const y = PADDING.top + innerHeight.value - (point.value / maxValue.value) * innerHeight.value
      return `${index === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' ')
})

const areaPath = computed(() => {
  if (!linePath.value || !props.points.length) return ''
  const step = props.points.length > 1 ? innerWidth.value / (props.points.length - 1) : 0
  const lastX = PADDING.left + (props.points.length - 1) * step
  const baseY = PADDING.top + innerHeight.value
  return `${linePath.value} L${lastX.toFixed(1)},${baseY} L${PADDING.left},${baseY} Z`
})

const gridLines = computed(() =>
  [0, 0.25, 0.5, 0.75, 1].map((ratio) => ({
    y: PADDING.top + innerHeight.value - ratio * innerHeight.value,
    label: Math.round(ratio * maxValue.value),
  })),
)

const xLabels = computed(() =>
  bars.value
    .map((bar, index) => ({ index, x: bar.x + bar.w / 2, label: bar.label }))
    .filter((_, index) => index % Math.ceil(bars.value.length / 8 || 1) === 0),
)
</script>

<template>
  <div class="cp-chart">
    <svg v-if="points.length" :viewBox="`0 0 ${WIDTH} ${height}`" class="cp-chart-svg">
      <g>
        <line
          v-for="grid in gridLines"
          :key="grid.y"
          :x1="PADDING.left"
          :x2="WIDTH - PADDING.right"
          :y1="grid.y"
          :y2="grid.y"
          class="cp-chart-grid"
          stroke-width="1"
        />
        <text
          v-for="grid in gridLines"
          :key="`t-${grid.y}`"
          :x="PADDING.left - 6"
          :y="grid.y + 4"
          class="cp-chart-label"
          font-size="10"
          text-anchor="end"
        >
          {{ grid.label }}
        </text>
      </g>

      <template v-if="area">
        <path :d="areaPath" :fill="color" opacity="0.16" />
        <path :d="linePath" fill="none" :stroke="color" stroke-width="2" />
      </template>
      <template v-else>
        <rect
          v-for="bar in bars"
          :key="bar.x"
          :x="bar.x"
          :y="bar.y"
          :width="bar.w"
          :height="bar.h"
          :fill="color"
          opacity="0.75"
          rx="2"
        >
          <title>{{ bar.label }}：{{ bar.value }}{{ suffix }}</title>
        </rect>
      </template>

      <text
        v-for="label in xLabels"
        :key="`x-${label.index}`"
        :x="label.x"
        :y="height - 6"
        class="cp-chart-label"
        font-size="10"
        text-anchor="middle"
      >
        {{ label.label }}
      </text>
    </svg>
    <div v-else class="cp-empty">暂无数据</div>
  </div>
</template>

<style scoped>
.cp-chart-svg {
  width: 100%;
  height: auto;
  display: block;
}

.cp-chart-grid {
  stroke: var(--cp-border);
}

.cp-chart-label {
  fill: var(--cp-text-dim);
}
</style>
