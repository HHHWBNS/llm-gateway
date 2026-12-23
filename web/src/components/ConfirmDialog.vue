<script setup lang="ts">
/**
 * 居中的弹出确认框 —— 全局唯一，用在**不可逆**动作上（删除 / 吊销 / 清零 / 重置）。
 *
 * 和冒泡提示是两回事：
 *   · 提示（Toast）＝ 已经发生的事，顶部居中、自动消失，扫一眼就过去；
 *   · 确认（本组件）＝ 还没发生、要你表态的事，居中、挡住页面、必须点一个。
 *
 * 取消路径有三条，方向一致地安全：点「取消」、点遮罩、按 Esc —— 都返回 false。
 * 没有超时：模态就该等人表态，不该自己消失。
 */
import { nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { Warning } from '@element-plus/icons-vue'

import { confirmState, settleConfirm } from '../store'

const mask = ref<HTMLElement | null>(null)

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && confirmState.visible) {
    event.preventDefault()
    settleConfirm(false)
  }
}

watch(
  () => confirmState.visible,
  (visible) => {
    if (visible) {
      // 打开时把焦点放到遮罩上：Tab 的第一站自然是「取消」，
      // 也就是说**回车不会误确认** —— 默认焦点必须给安全的那个选项。
      void nextTick(() => mask.value?.focus())
    }
  },
)

onMounted(() => document.addEventListener('keydown', onKeydown))
onUnmounted(() => document.removeEventListener('keydown', onKeydown))
</script>

<template>
  <transition name="cp-confirm">
    <div
      v-if="confirmState.visible"
      ref="mask"
      class="cp-confirm-mask"
      tabindex="-1"
      role="presentation"
      @click.self="settleConfirm(false)"
    >
      <div
        class="cp-confirm-box"
        role="alertdialog"
        aria-modal="true"
        :aria-label="confirmState.title"
      >
        <div class="cp-confirm-head">
          <span class="cp-confirm-icon"><el-icon><Warning /></el-icon></span>
          <strong class="cp-confirm-title">{{ confirmState.title }}</strong>
        </div>
        <!-- 消息按 \n 分段：确认框要写得下「会发生什么 + 为什么危险 + 更稳的做法」 -->
        <p class="cp-confirm-message">{{ confirmState.message }}</p>
        <div class="cp-confirm-actions">
          <el-button @click="settleConfirm(false)">{{ confirmState.cancelText }}</el-button>
          <el-button
            :type="confirmState.danger ? 'danger' : 'primary'"
            @click="settleConfirm(true)"
          >
            {{ confirmState.confirmText }}
          </el-button>
        </div>
      </div>
    </div>
  </transition>
</template>
