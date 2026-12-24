<template>
  <div class="users-page">
    <el-card>
      <template #header>
        <div class="card-header">
          <span class="card-title">
            <el-icon><Shield /></el-icon>
            用户与权限管理
          </span>
          <el-tag size="small" type="info">共 {{ total }} 个账号</el-tag>
        </div>
      </template>

      <div class="toolbar">
        <el-input
          v-model="keyword"
          placeholder="搜索账号 / 姓名 / 部门"
          clearable
          style="width: 320px"
          @keyup.enter="handleSearch"
          @clear="handleSearch"
        >
          <template #prefix>
            <el-icon><Search /></el-icon>
          </template>
        </el-input>
        <el-button type="primary" @click="handleSearch">搜索</el-button>
      </div>

      <el-table :data="rows" stripe v-loading="loading">
        <el-table-column prop="loginid" label="账号" min-width="130" />
        <el-table-column prop="name" label="姓名" min-width="110">
          <template #default="{ row }">{{ row.name || '—' }}</template>
        </el-table-column>
        <el-table-column prop="department" label="部门" min-width="130">
          <template #default="{ row }">{{ row.department || '—' }}</template>
        </el-table-column>
        <el-table-column label="来源" width="90" align="center">
          <template #default="{ row }">
            <el-tag :type="row.auth_source === 'oa' ? 'warning' : 'info'" size="small">
              {{ row.auth_source === 'oa' ? 'OA' : '本地' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="管理员" width="110" align="center">
          <template #default="{ row }">
            <el-switch
              :model-value="!!row.is_admin"
              :disabled="isSelf(row)"
              @change="val => handleToggle(row, 'is_admin', val)"
            />
          </template>
        </el-table-column>
        <el-table-column label="启用" width="110" align="center">
          <template #default="{ row }">
            <el-switch
              :model-value="row.is_active !== false"
              :disabled="isSelf(row)"
              @change="val => handleToggle(row, 'is_active', val)"
            />
          </template>
        </el-table-column>
        <el-table-column label="最后登录" width="170">
          <template #default="{ row }">
            {{ row.last_login_at ? formatDate(row.last_login_at) : '—' }}
          </template>
        </el-table-column>
        <template #empty>
          <el-empty description="暂无用户" />
        </template>
      </el-table>

      <div class="pagination-row">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :total="total"
          :page-sizes="[10, 20, 50, 100]"
          layout="total, sizes, prev, pager, next"
          @current-change="loadUsers"
          @size-change="handleSizeChange"
        />
      </div>
    </el-card>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import { Shield, Search } from 'lucide-vue-next'
import api from '@/api'
import { getUserInfo } from '@/utils/auth'
import { formatDate } from '@/utils/timezone'

const keyword = ref('')
const rows = ref([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const currentUser = getUserInfo() || {}

function isSelf(row) {
  return row.loginid === currentUser.loginid || row.id === currentUser.loginid
}

async function loadUsers() {
  loading.value = true
  try {
    const res = await api.users.list({
      keyword: keyword.value || undefined,
      page: page.value,
      page_size: pageSize.value,
    })
    rows.value = res.items || []
    total.value = res.total || 0
  } catch (e) {
    console.error('加载用户失败', e)
  } finally {
    loading.value = false
  }
}

function handleSearch() {
  page.value = 1
  loadUsers()
}

function handleSizeChange() {
  page.value = 1
  loadUsers()
}

async function handleToggle(row, field, value) {
  if (isSelf(row) && value === false) {
    ElMessage.warning('不能对自己降权或禁用')
    return
  }
  const userId = row.id || row.loginid
  try {
    const res = await api.users.update(userId, { [field]: value })
    const updated = res?.item || res
    if (updated && typeof updated === 'object') {
      Object.assign(row, updated)
    } else {
      row[field] = value
    }
    ElMessage.success('权限已更新')
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('更新失败：' + (e?.response?.data?.detail || e.message))
    }
  }
}

onMounted(() => {
  loadUsers()
})
</script>

<style scoped>
.users-page {
  padding: 0;
}

.card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.card-title {
  font-family: var(--mc-font-display);
  font-weight: 700;
  font-size: 15.5px;
  color: var(--mc-ink);
  display: flex;
  align-items: center;
  gap: 8px;
}

.toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 16px;
}

.pagination-row {
  display: flex;
  justify-content: flex-end;
  margin-top: 16px;
}
</style>
