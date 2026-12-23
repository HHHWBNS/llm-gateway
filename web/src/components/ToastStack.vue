<script setup lang="ts">
/**
 * 全局冒泡提示（Toast）—— 应用里**普通提示**的唯一出口。
 *
 * 只负责「已经发生的事」：成功 / 失败 / 警告 / 信息，顶部居中、自动消失。
 * 「还需要人表态的确认」不走这里，那是 `ConfirmDialog`。
 *
 * 顶部居中而不是右上角：右上角是页面标题与操作按钮区，
 * 提示压在那里会把要点的东西盖住。
 */
import {
  CircleCheck,
  CircleClose,
  CloseBold,
  InfoFilled,
  Warning,
} from '@element-plus/icons-vue'

import { dismissToast, toasts, type ToastType } from '../store'

const TOAST_ICONS: Record<ToastType, typeof CircleCheck> = {
  success: CircleCheck,
  error: CircleClose,
  warning: Warning,
  info: InfoFilled,
}
</script>

<template>
  <div class="cp-toast-stack" aria-live="polite">
    <transition-group name="cp-toast">
      <div
        v-for="item in toasts"
        :key="item.id"
        class="cp-toast-bubble"
        :class="item.type"
        role="alert"
      >
        <div class="cp-toast-icon">
          <el-icon><component :is="TOAST_ICONS[item.type]" /></el-icon>
        </div>
        <div class="cp-toast-body">
          <strong>{{ item.title }}</strong>
          <span>{{ item.message }}</span>
        </div>
        <button
          type="button"
          class="cp-toast-close"
          aria-label="关闭提示"
          @click="dismissToast(item.id)"
        >
          <el-icon><CloseBold /></el-icon>
        </button>
      </div>
    </transition-group>
  </div>
</template>
