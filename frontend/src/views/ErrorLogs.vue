<template>
  <div class="error-logs-page">
    <el-card>
      <template #header>
        <div class="card-header">
          <span class="card-title">错误日志</span>
          <el-button @click="loadData" :loading="loading">
            <el-icon><RefreshCw /></el-icon>
            刷新
          </el-button>
        </div>
      </template>

      <!-- 筛选栏 -->
      <div class="filter-row">
        <el-input
          v-model="filters.error_code"
          placeholder="精确查询，如 ERR-20261225-XXXXXX"
          clearable
          style="width: 260px;"
          @keyup.enter="handleSearch"
        >
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>

        <el-input
          v-model="filters.actor_loginid"
          placeholder="用户账号"
          clearable
          style="width: 150px;"
          @keyup.enter="handleSearch"
        />

        <el-input
          v-model="filters.source"
          placeholder="来源，如 GET /api/v1/..."
          clearable
          style="width: 210px;"
          @keyup.enter="handleSearch"
        />

        <el-select
          v-model="filters.category"
          placeholder="类别"
          style="width: 150px;"
          @change="handleSearch"
        >
          <el-option label="全部" value="" />
          <el-option label="http 接口" value="http" />
          <el-option label="task 异步任务" value="task" />
        </el-select>

        <el-date-picker
          v-model="filters.dateRange"
          type="daterange"
          range-separator="至"
          start-placeholder="开始日期"
          end-placeholder="结束日期"
          format="YYYY-MM-DD"
          value-format="YYYY-MM-DD"
          style="width: 250px;"
          @change="handleSearch"
        />

        <el-button type="primary" @click="handleSearch" :loading="loading">
          <el-icon><Search /></el-icon>
          查询
        </el-button>
        <el-button @click="handleReset">重置</el-button>
      </div>

      <!-- 表格 -->
      <el-table :data="items" v-loading="loading" stripe row-key="error_code" class="error-table">
        <el-table-column prop="error_code" label="错误编号" width="215">
          <template #default="{ row }">
            <div class="code-cell">
              <code class="error-code">{{ row.error_code || '—' }}</code>
              <el-button
                v-if="row.error_code"
                link
                size="small"
                title="复制错误编号"
                class="copy-icon-btn"
                @click.stop="handleCopy(row.error_code)"
              >
                <el-icon><Copy /></el-icon>
              </el-button>
            </div>
          </template>
        </el-table-column>

        <el-table-column prop="created_at" label="发生时间" width="170">
          <template #default="{ row }">
            <span class="time-text">{{ formatTime(row.created_at) }}</span>
          </template>
        </el-table-column>

        <el-table-column prop="actor_loginid" label="用户" width="130">
          <template #default="{ row }">
            <span class="actor-text">{{ row.actor_loginid || '—' }}</span>
          </template>
        </el-table-column>

        <el-table-column label="类别 / 状态码" width="150">
          <template #default="{ row }">
            <div class="tag-cell">
              <el-tag v-if="row.category" size="small" :type="categoryTagType(row.category)">
                {{ categoryLabel(row.category) }}
              </el-tag>
              <el-tag v-if="row.status_code != null" size="small" type="info">
                {{ row.status_code }}
              </el-tag>
              <span v-if="!row.category && row.status_code == null" class="muted">—</span>
            </div>
          </template>
        </el-table-column>

        <el-table-column prop="source" label="来源" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="source-text">{{ row.source || '—' }}</span>
          </template>
        </el-table-column>

        <el-table-column prop="meeting_id" label="关联会议" width="100">
          <template #default="{ row }">
            <router-link
              v-if="row.meeting_id"
              :to="`/meetings/${row.meeting_id}`"
              class="meeting-link"
            >
              #{{ row.meeting_id }}
            </router-link>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>

        <el-table-column prop="task_id" label="关联任务" width="100">
          <template #default="{ row }">
            <span v-if="row.task_id" class="mono-text">#{{ row.task_id }}</span>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>

        <el-table-column prop="user_message" label="人话原因" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">
            <span>{{ row.user_message || row.exception_message || '—' }}</span>
          </template>
        </el-table-column>

        <el-table-column label="是否最终失败" width="110">
          <template #default="{ row }">
            <el-tag size="small" effect="light" :type="row.is_final ? 'danger' : 'warning'">
              {{ row.is_final ? '最终失败' : '重试中' }}
            </el-tag>
          </template>
        </el-table-column>

        <el-table-column label="操作" width="80" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" size="small" @click="openDetail(row.error_code)">
              详情
            </el-button>
          </template>
        </el-table-column>

        <template #empty>
          <el-empty description="暂无错误日志" />
        </template>
      </el-table>

      <!-- 分页 -->
      <div class="pagination-wrapper">
        <el-pagination
          v-model:current-page="pagination.page"
          v-model:page-size="pagination.page_size"
          :page-sizes="[20, 50, 100, 200]"
          :total="pagination.total"
          layout="total, sizes, prev, pager, next, jumper"
          @size-change="loadData"
          @current-change="loadData"
        />
      </div>
    </el-card>

    <!-- 详情抽屉 -->
    <el-drawer
      v-model="detailVisible"
      title="错误详情"
      size="740px"
      direction="rtl"
    >
      <div v-loading="detailLoading" class="drawer-body">
        <template v-if="detail">
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="错误编号" :span="2">
              <div class="code-cell">
                <code class="error-code">{{ detail.error_code }}</code>
                <el-button link type="primary" size="small" @click="handleCopy(detail.error_code)">
                  <el-icon><Copy /></el-icon>
                  复制编号
                </el-button>
              </div>
            </el-descriptions-item>
            <el-descriptions-item label="发生时间">{{ formatTime(detail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="用户">{{ detail.actor_loginid || '—' }}</el-descriptions-item>
            <el-descriptions-item label="来源" :span="2">
              <span class="source-text">{{ detail.source || '—' }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="类别">
              <el-tag v-if="detail.category" size="small" :type="categoryTagType(detail.category)">
                {{ categoryLabel(detail.category) }}
              </el-tag>
              <span v-else class="muted">—</span>
            </el-descriptions-item>
            <el-descriptions-item label="状态码">
              {{ detail.status_code != null ? detail.status_code : '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="是否最终失败">
              <el-tag size="small" effect="light" :type="detail.is_final ? 'danger' : 'warning'">
                {{ detail.is_final ? '最终失败' : '重试中' }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="关联会议">
              <router-link
                v-if="detail.meeting_id"
                :to="`/meetings/${detail.meeting_id}`"
                class="meeting-link"
                @click="detailVisible = false"
              >
                #{{ detail.meeting_id }}
              </router-link>
              <span v-else class="muted">—</span>
            </el-descriptions-item>
            <el-descriptions-item label="关联任务 ID">
              <span v-if="detail.task_id" class="mono-text">#{{ detail.task_id }}</span>
              <span v-else class="muted">—</span>
            </el-descriptions-item>
            <el-descriptions-item label="人话原因" :span="2">
              {{ detail.user_message || '—' }}
            </el-descriptions-item>
          </el-descriptions>

          <!-- 同一任务历次失败记录 -->
          <div v-if="detail.related_task_errors && detail.related_task_errors.length" class="detail-section">
            <h4>同一任务历次失败记录</h4>
            <div class="related-timeline">
              <button
                v-for="item in detail.related_task_errors"
                :key="item.error_code"
                type="button"
                class="related-item"
                :class="{ 'is-current': item.error_code === detail.error_code }"
                @click="handleRelatedClick(item.error_code)"
              >
                <span class="related-dot" />
                <span class="related-main">
                  <span class="related-top">
                    <code class="related-code">{{ item.error_code }}</code>
                    <span class="related-time">{{ formatTime(item.created_at) }}</span>
                    <el-tag size="small" :type="item.is_final ? 'danger' : 'warning'">
                      {{ item.is_final ? '最终失败' : '重试中' }}
                    </el-tag>
                  </span>
                  <span class="related-msg">{{ item.user_message || item.exception_type || '—' }}</span>
                </span>
              </button>
            </div>
          </div>

          <!-- 异常类型与原始异常消息 -->
          <div class="detail-section">
            <h4>
              异常信息
              <span class="admin-only">仅管理员可见</span>
            </h4>
            <div class="exception-type">
              <span class="sub-label">异常类型</span>
              <code>{{ detail.exception_type || '—' }}</code>
            </div>
            <div class="sub-label">原始异常消息</div>
            <pre class="detail-pre exception-message">{{ detail.exception_message || '（无）' }}</pre>
          </div>

          <!-- 脱敏后的请求参数摘要 -->
          <div class="detail-section">
            <h4>脱敏后的请求参数摘要</h4>
            <pre class="detail-pre request-summary">{{ formatJson(detail.request_summary) }}</pre>
          </div>

          <!-- 完整堆栈 -->
          <div class="detail-section">
            <div class="section-head">
              <h4>完整堆栈</h4>
              <el-button v-if="detail.stack_trace" size="small" @click="handleCopyStack">
                <el-icon><Copy /></el-icon>
                复制堆栈
              </el-button>
            </div>
            <pre v-if="detail.stack_trace" class="stack-block">{{ detail.stack_trace }}</pre>
            <div v-else class="muted">（无堆栈信息）</div>
          </div>
        </template>

        <el-empty v-else-if="!detailLoading" description="暂无详情" />
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { Search, RefreshCw, Copy } from 'lucide-vue-next'
import { ElMessage } from 'element-plus'
import { formatDate } from '@/utils/timezone'
import { copyText } from '@/utils/clipboard'
import api from '@/api'

const items = ref([])
const loading = ref(false)

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref(null)

const filters = reactive({
  error_code: '',
  actor_loginid: '',
  source: '',
  category: '',
  dateRange: []
})

const pagination = reactive({
  page: 1,
  page_size: 20,
  total: 0
})

function formatTime(s) {
  if (!s) return '—'
  try {
    return formatDate(s, 'YYYY-MM-DD HH:mm:ss')
  } catch {
    return s
  }
}

function formatJson(v) {
  if (v === null || v === undefined || v === '') return '（无）'
  if (typeof v === 'string') {
    try {
      return JSON.stringify(JSON.parse(v), null, 2)
    } catch {
      return v
    }
  }
  try {
    return JSON.stringify(v, null, 2)
  } catch {
    return String(v)
  }
}

function categoryLabel(category) {
  if (category === 'http') return 'http 接口'
  if (category === 'task') return 'task 异步任务'
  return category || '—'
}

function categoryTagType(category) {
  if (category === 'http') return 'danger'
  if (category === 'task') return 'warning'
  return 'info'
}

async function handleCopy(text) {
  if (!text) return
  const copied = await copyText(String(text))
  if (copied) {
    ElMessage.success('已复制错误编号')
  } else {
    ElMessage.error('复制失败，请手动复制')
  }
}

async function handleCopyStack() {
  const stack = detail.value?.stack_trace
  if (!stack) return
  const copied = await copyText(stack)
  if (copied) {
    ElMessage.success('已复制堆栈')
  } else {
    ElMessage.error('复制失败，请手动复制')
  }
}

function buildParams() {
  const params = {
    page: pagination.page,
    page_size: pagination.page_size
  }
  const errorCode = (filters.error_code || '').trim()
  if (errorCode) params.error_code = errorCode
  const actor = (filters.actor_loginid || '').trim()
  if (actor) params.actor_loginid = actor
  const source = (filters.source || '').trim()
  if (source) params.source = source
  if (filters.category) params.category = filters.category
  if (filters.dateRange && filters.dateRange.length === 2) {
    params.date_from = filters.dateRange[0]
    params.date_to = filters.dateRange[1]
  }
  return params
}

async function loadData() {
  loading.value = true
  try {
    const res = await api.errorLogs.list(buildParams())
    items.value = res.items || []
    pagination.total = res.total || 0
  } catch (e) {
    console.error('加载错误日志失败', e)
    if (!e?._mcToastShown) {
      ElMessage.error('加载错误日志失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    loading.value = false
  }
}

function handleSearch() {
  pagination.page = 1
  loadData()
}

function handleReset() {
  filters.error_code = ''
  filters.actor_loginid = ''
  filters.source = ''
  filters.category = ''
  filters.dateRange = []
  pagination.page = 1
  loadData()
}

async function loadDetail(errorCode) {
  if (!errorCode) return
  detailLoading.value = true
  try {
    const res = await api.errorLogs.detail(errorCode)
    detail.value = res
  } catch (e) {
    console.error('加载错误详情失败', e)
    if (!e?._mcToastShown) {
      ElMessage.error('加载错误详情失败：' + (e?.response?.data?.detail || e.message))
    }
    if (!detail.value) detailVisible.value = false
  } finally {
    detailLoading.value = false
  }
}

async function openDetail(errorCode) {
  detail.value = null
  detailVisible.value = true
  await loadDetail(errorCode)
}

function handleRelatedClick(errorCode) {
  if (!errorCode || errorCode === detail.value?.error_code) return
  loadDetail(errorCode)
}

onMounted(() => {
  loadData()
})
</script>

<style scoped>
.error-logs-page {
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
  font-size: 16px;
  color: var(--mc-ink);
}

.filter-row {
  display: flex;
  gap: 12px;
  align-items: center;
  flex-wrap: wrap;
  margin-bottom: 16px;
}

.error-table {
  font-size: 13px;
}

.code-cell {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}

.error-code {
  background: rgba(180, 35, 24, 0.08);
  color: #b42318;
  padding: 1px 6px;
  border-radius: 3px;
  font-size: 12px;
  font-family: 'SF Mono', 'Consolas', 'Monaco', monospace;
  font-weight: 600;
  white-space: nowrap;
}

.copy-icon-btn {
  padding: 0 2px;
}

.time-text,
.mono-text {
  font-family: 'SF Mono', 'Consolas', 'Monaco', monospace;
  font-size: 12px;
}

.actor-text {
  font-weight: 500;
}

.tag-cell {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}

.source-text {
  font-family: 'SF Mono', 'Consolas', 'Monaco', monospace;
  font-size: 12px;
  word-break: break-all;
}

.meeting-link {
  color: var(--mc-accent);
  font-weight: 500;
  text-decoration: none;
}

.meeting-link:hover {
  text-decoration: underline;
}

.muted {
  color: var(--mc-muted);
  font-size: 12px;
}

.pagination-wrapper {
  margin-top: 20px;
  display: flex;
  justify-content: flex-end;
}

.drawer-body {
  min-height: 240px;
}

.detail-section {
  margin-top: 22px;
}

.detail-section h4 {
  margin: 0 0 10px;
  font-family: var(--mc-font-display);
  font-size: 14px;
  font-weight: 700;
  color: var(--mc-ink);
}

.section-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 10px;
}

.section-head h4 {
  margin: 0;
}

.admin-only {
  margin-left: 8px;
  padding: 1px 6px;
  border-radius: 3px;
  background: rgba(180, 35, 24, 0.08);
  color: #b42318;
  font-size: 11px;
  font-weight: 400;
}

.related-timeline {
  display: flex;
  flex-direction: column;
  gap: 6px;
  border-left: 2px solid var(--mc-hairline);
  padding-left: 14px;
}

.related-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  width: 100%;
  padding: 8px 10px;
  border: 1px solid var(--mc-hairline);
  border-radius: var(--mc-radius-sm);
  background: #fff;
  text-align: left;
  cursor: pointer;
  font: inherit;
  color: inherit;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.related-item:hover {
  border-color: var(--mc-accent);
  background: rgba(37, 99, 235, 0.03);
}

.related-item.is-current {
  border-color: #b42318;
  background: rgba(180, 35, 24, 0.05);
  cursor: default;
}

.related-dot {
  flex-shrink: 0;
  width: 7px;
  height: 7px;
  margin-top: 6px;
  border-radius: 50%;
  background: var(--mc-muted);
}

.related-item.is-current .related-dot {
  background: #b42318;
}

.related-main {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  flex: 1;
}

.related-top {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.related-code {
  font-family: 'SF Mono', 'Consolas', 'Monaco', monospace;
  font-size: 12px;
  font-weight: 600;
  color: #b42318;
}

.related-time {
  font-family: 'SF Mono', 'Consolas', 'Monaco', monospace;
  font-size: 11px;
  color: var(--mc-muted);
}

.related-msg {
  font-size: 12px;
  color: var(--mc-ink-soft, var(--mc-ink));
  word-break: break-word;
}

.exception-type {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
  font-size: 12px;
}

.exception-type code {
  font-family: 'SF Mono', 'Consolas', 'Monaco', monospace;
  padding: 1px 6px;
  border-radius: 3px;
  background: var(--mc-paper-deep, #f4f1ea);
}

.sub-label {
  margin-bottom: 6px;
  font-size: 12px;
  color: var(--mc-muted);
}

.detail-pre {
  margin: 0;
  padding: 12px;
  border: 1px solid var(--mc-hairline);
  border-radius: var(--mc-radius-sm);
  background: var(--mc-paper, #faf8f4);
  font-family: 'SF Mono', 'Consolas', 'Monaco', monospace;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
  overflow-x: auto;
}

.exception-message {
  color: #b42318;
}

.request-summary {
  max-height: 240px;
  overflow-y: auto;
}

.stack-block {
  margin: 0;
  padding: 14px;
  border-radius: var(--mc-radius-sm);
  background: #1e1b18;
  color: #f5f2ea;
  font-family: 'SF Mono', 'Consolas', 'Monaco', monospace;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre;
  overflow: auto;
  max-height: 380px;
}
</style>
