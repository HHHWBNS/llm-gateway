<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import { api, type AdminUser } from '../api'
import { confirmDialog, showToast, state } from '../store'

const rows = ref<AdminUser[]>([])
const loading = ref(false)
const canWrite = computed(() => state.permissions.includes('admin.write'))

const roleMatrix = ref<{
  roles: string[]
  matrix: Record<string, string[]>
  /** 权限点中文名与说明都由后端给，前端不硬编码权限语义 */
  labels?: Record<string, string>
  notes?: Record<string, string>
} | null>(null)

/** 权限点中文名：优先用后端返回的，缺了再退回本地兜底表。
    矩阵里若连兜底都没有，会显示成「原名（原名）」——
    这种排版错误不会报错，只会让人看不清，所以本地表保留一份完整覆盖。 */
function permissionLabel(permission: string): string {
  return roleMatrix.value?.labels?.[permission] ?? FALLBACK_PERMISSION_LABELS[permission] ?? permission
}

const dialog = ref(false)
const editing = ref<AdminUser | null>(null)
const form = reactive({ username: '', password: '', role: 'viewer', displayName: '', enabled: true })

const passwordDialog = ref(false)
const passwordForm = reactive({ oldPassword: '', newPassword: '' })

const ROLE_LABELS: Record<string, string> = {
  super_admin: '超级管理员',
  admin: '管理员',
  viewer: '只读账号',
}

/** 兜底的中文名（后端 `/auth/permissions` 会返回权威版本）。
    矩阵里 `key.reveal` 曾经显示成「key.reveal（key.reveal）」——
    截图才看出来，脚本断言不到，所以这里把覆盖补齐。 */
const FALLBACK_PERMISSION_LABELS: Record<string, string> = {
  read: '查看',
  'model.write': '模型/供应商配置',
  'key.write': '密钥管理',
  'alert.write': '告警规则',
  'billing.export': '账单导出',
  'admin.write': '账号管理',
  'key.reveal': '读回明文密钥',
}

async function load(): Promise<void> {
  loading.value = true
  try {
    roleMatrix.value = await api.get('/admin/v1/auth/permissions')
    if (canWrite.value) {
      rows.value = await api.get<AdminUser[]>('/admin/v1/admins')
    } else {
      rows.value = state.user ? [state.user] : []
    }
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '加载失败', 'error')
  } finally {
    loading.value = false
  }
}

function openCreate(): void {
  editing.value = null
  form.username = ''
  form.password = ''
  form.role = 'viewer'
  form.displayName = ''
  form.enabled = true
  dialog.value = true
}

function openEdit(row: AdminUser): void {
  editing.value = row
  form.username = row.username
  form.password = ''
  form.role = row.role
  form.displayName = row.displayName ?? ''
  form.enabled = row.enabled
  dialog.value = true
}

async function save(): Promise<void> {
  try {
    if (editing.value) {
      await api.patch(`/admin/v1/admins/${editing.value.id}`, {
        role: form.role,
        displayName: form.displayName,
        enabled: form.enabled,
      })
      showToast('账号已更新（该账号已签发的凭证立即失效）')
    } else {
      await api.post('/admin/v1/admins', {
        username: form.username,
        password: form.password,
        role: form.role,
        displayName: form.displayName,
        enabled: form.enabled,
      })
      showToast('账号已创建')
    }
    dialog.value = false
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '保存失败', 'error')
  }
}

async function remove(row: AdminUser): Promise<void> {
  const ok = await confirmDialog(`确认删除账号「${row.username}」？`, {
    confirmText: '删除',
    title: '删除账号',
  })
  if (!ok) return
  try {
    await api.del(`/admin/v1/admins/${row.id}`)
    showToast('账号已删除')
    await load()
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '删除失败', 'error')
  }
}

async function changePassword(): Promise<void> {
  if (passwordForm.newPassword.length < 8) {
    showToast('新密码至少 8 位', 'warning')
    return
  }
  try {
    await api.post('/admin/v1/auth/password', {
      oldPassword: passwordForm.oldPassword,
      newPassword: passwordForm.newPassword,
    })
    passwordDialog.value = false
    passwordForm.oldPassword = ''
    passwordForm.newPassword = ''
    showToast('密码已修改，请重新登录')
    window.setTimeout(() => window.location.reload(), 1200)
  } catch (exc) {
    showToast(exc instanceof Error ? exc.message : '修改失败', 'error')
  }
}

onMounted(load)
</script>

<template>
  <div>
    <div class="cp-page-head">
      <div>
        <h2>账号与权限</h2>
        <p>管理管理员账号与 RBAC 权限矩阵；密码只保存哈希，写操作全部写入操作审计。</p>
      </div>
      <div class="cp-page-actions">
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
        <el-button size="small" @click="passwordDialog = true">修改我的密码</el-button>
        <el-button v-if="canWrite" size="small" type="primary" @click="openCreate">新增账号</el-button>
      </div>
    </div>

    <div class="cp-notice info">
      角色是<strong>白名单语义</strong>：权限点没在矩阵里就是拒绝。
      任何角色的写操作都会记入操作审计（含前后值、来源 IP）。
      明文密钥连超级管理员也读不回 —— 那是设计上的不可能，不是权限问题。
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>账号</h3>
          <div class="desc">
            {{ canWrite ? '可管理全部账号' : '当前角色只能查看自己的账号信息' }}
          </div>
        </div>
      </div>
      <el-table :data="rows" size="small" v-loading="loading" empty-text="没有账号" show-overflow-tooltip>
        <el-table-column prop="username" label="用户名" min-width="130" />
        <el-table-column prop="displayName" label="显示名" min-width="120" />
        <el-table-column label="角色" width="130">
          <template #default="{ row }">
            <span class="cp-tag" :class="row.role === 'super_admin' ? 'err' : row.role === 'admin' ? 'warn' : 'dim'">
              {{ ROLE_LABELS[row.role] ?? row.role }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <span class="cp-tag" :class="row.enabled ? 'ok' : 'dim'">{{ row.status }}</span>
          </template>
        </el-table-column>
        <el-table-column label="权限" min-width="260">
          <template #default="{ row }">
            <span v-for="p in row.permissions" :key="p" class="cp-tag dim" style="margin-right: 4px">
              {{ permissionLabel(p) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="最近登录" width="170">
          <template #default="{ row }">{{ row.lastLoginAt ?? '—' }}</template>
        </el-table-column>
        <el-table-column v-if="canWrite" label="操作" width="140" fixed="right">
          <template #default="{ row }">
            <div class="cp-actions-cell">
              <el-button link size="small" @click="openEdit(row)">编辑</el-button>
              <el-button
                v-if="row.id !== state.user?.id"
                link
                size="small"
                type="danger"
                @click="remove(row)"
              >
                删除
              </el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <div class="cp-card">
      <div class="cp-card-head">
        <div>
          <h3>RBAC 权限矩阵</h3>
          <div class="desc">由后端返回，前端不硬编码权限归属</div>
        </div>
      </div>
      <div
        v-for="(note, permission) in roleMatrix?.notes ?? {}"
        :key="permission"
        class="cp-notice info"
        style="margin-bottom: 8px"
      >
        <code>{{ permission }}</code>：{{ note }}
      </div>
      <el-table :data="Object.entries(roleMatrix?.matrix ?? {}).map(([permission, roles]) => ({ permission, roles }))" size="small" show-overflow-tooltip>
        <el-table-column label="权限点" min-width="220">
          <template #default="{ row }">
            {{ permissionLabel(row.permission) }}
            <span class="cp-mono" style="color: var(--cp-text-dim)">（{{ row.permission }}）</span>
          </template>
        </el-table-column>
        <el-table-column v-for="role in roleMatrix?.roles ?? []" :key="role" :label="ROLE_LABELS[role] ?? role" width="150">
          <template #default="{ row }">
            <span class="cp-tag" :class="row.roles.includes(role) ? 'ok' : 'dim'">
              {{ row.roles.includes(role) ? '允许' : '拒绝' }}
            </span>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-dialog v-model="dialog" :title="editing ? '编辑账号' : '新增账号'" width="520">
      <el-form label-width="120px">
        <el-form-item label="用户名">
          <el-input v-model="form.username" :disabled="Boolean(editing)" placeholder="字母数字与 . _ -" />
        </el-form-item>
        <el-form-item v-if="!editing" label="初始密码">
          <el-input v-model="form.password" type="password" show-password placeholder="至少 8 位" />
        </el-form-item>
        <el-form-item label="显示名">
          <el-input v-model="form.displayName" placeholder="可选" />
        </el-form-item>
        <el-form-item label="角色">
          <el-select v-model="form.role" style="width: 100%">
            <el-option label="超级管理员（可管账号）" value="super_admin" />
            <el-option label="管理员（可改配置）" value="admin" />
            <el-option label="只读账号" value="viewer" />
          </el-select>
        </el-form-item>
        <el-form-item label="启用">
          <el-switch v-model="form.enabled" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialog = false">取消</el-button>
        <el-button type="primary" @click="save">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="passwordDialog" title="修改我的密码" width="480">
      <el-form label-width="110px">
        <el-form-item label="当前密码">
          <el-input v-model="passwordForm.oldPassword" type="password" show-password />
        </el-form-item>
        <el-form-item label="新密码">
          <el-input v-model="passwordForm.newPassword" type="password" show-password placeholder="至少 8 位" />
        </el-form-item>
      </el-form>
      <div class="cp-notice warn">改密后该账号所有已签发的凭证立即失效，需要重新登录。</div>
      <template #footer>
        <el-button @click="passwordDialog = false">取消</el-button>
        <el-button type="primary" @click="changePassword">确认修改</el-button>
      </template>
    </el-dialog>
  </div>
</template>
