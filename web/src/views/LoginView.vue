<script setup lang="ts">
import { ref } from 'vue'

import { api, setToken, type LoginResponse } from '../api'
import { setSession, showToast, state } from '../store'

const username = ref('')
const password = ref('')
const submitting = ref(false)
const error = ref('')

async function submit(): Promise<void> {
  if (!username.value || !password.value) {
    error.value = '请输入用户名与密码'
    return
  }
  submitting.value = true
  error.value = ''
  try {
    const payload = await api.post<LoginResponse>('/admin/v1/auth/login', {
      username: username.value,
      password: password.value,
    })
    setToken(payload.token)
    setSession(payload)
    showToast(`登录成功，欢迎 ${payload.user.username}`)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '登录失败'
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="cp-login-wrap">
    <div class="cp-login-card">
      <h1>LLM 网关管理控制台</h1>
      <p>
        控制台只调用网关的<strong>管理面</strong> <code>/admin/v1/*</code>；
        业务面 <code>/v1/*</code> 是给业务系统用 API Key 调的，这里不涉及。
      </p>

      <div v-if="error" class="cp-notice err">{{ error }}</div>

      <el-form label-position="top" @submit.prevent="submit">
        <el-form-item label="用户名">
          <el-input v-model="username" placeholder="admin" autocomplete="username" />
        </el-form-item>
        <el-form-item label="密码">
          <el-input
            v-model="password"
            type="password"
            show-password
            autocomplete="current-password"
            @keyup.enter="submit"
          />
        </el-form-item>
        <el-button
          type="primary"
          style="width: 100%"
          :loading="submitting"
          :disabled="state.bootstrapped === false"
          @click="submit"
        >
          登录
        </el-button>
      </el-form>

      <p style="margin-top: 16px">
        首次启动的超级管理员账号与密码由 <code>GW_BOOTSTRAP_ADMIN_*</code> 决定，
        密码只在启动日志里输出一次，登录后请立即修改。<br />
        忘了密码就用离线重置：<code>python tools\reset_admin_password.py --username admin</code>
        （新密码只打印一次，旧 token 立即失效）。
      </p>
    </div>
  </div>
</template>
