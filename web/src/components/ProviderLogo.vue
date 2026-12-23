<script setup lang="ts">
/**
 * 供应商商标（统一渲染入口）。
 *
 * 取材、匹配规则、兜底策略全在 `src/logos.ts`，这个组件只负责画：
 * 有官方商标就画官方图形，没有就画一个「供应商名首字」的色块——
 * 这样即使某家我们暂时没收录商标，表格里也不会出现空白。
 *
 * 尺寸统一由 `size` 控制（默认 18px，和表格行高匹配），
 * 颜色和间距用内联样式/类名，不往全局 CSS 里塞。
 */
import { computed } from 'vue'
import { resolveProviderLogo, type ResolvedLogo } from '../logos'

const props = withDefaults(
  defineProps<{
    /** 预设 key（「快速接入」对话框里选中的那家） */
    presetKey?: string
    /** 上游地址（用来认域名） */
    baseUrl?: string
    /** 供应商名（兜底取首字） */
    name?: string
    /** 插件（兜底匹配） */
    plugin?: string
    /** 边长，px */
    size?: number
  }>(),
  { size: 18 },
)

const logo = computed<ResolvedLogo>(() =>
  resolveProviderLogo({
    presetKey: props.presetKey,
    baseUrl: props.baseUrl,
    name: props.name,
    plugin: props.plugin,
  }),
)

const boxStyle = computed(() => ({
  width: `${props.size}px`,
  height: `${props.size}px`,
}))

const textStyle = computed(() => ({
  background: logo.value.color,
  fontSize: `${Math.round(props.size * 0.56)}px`,
}))
</script>

<template>
  <span class="provider-logo" :style="boxStyle" :title="name || presetKey || ''">
    <img v-if="logo.src" class="provider-logo__img" :src="logo.src" :alt="name" />
    <span v-else class="provider-logo__letter" :style="textStyle">{{ logo.letter }}</span>
  </span>
</template>

<style scoped>
.provider-logo {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  vertical-align: middle;
  border-radius: 4px;
  overflow: hidden;
}

.provider-logo__img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: contain;
}

.provider-logo__letter {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
  color: #fff;
  font-weight: 600;
  line-height: 1;
  border-radius: 4px;
}
</style>
