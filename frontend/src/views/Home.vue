<template>
  <div class="home-page">
    <!-- 统计卡片 -->
    <el-row :gutter="20" class="stat-row">
      <el-col :span="6">
        <el-card class="stat-card">
          <div class="stat-content">
            <div class="stat-info">
              <div class="stat-label">总会议数</div>
              <div class="stat-value mc-nums">{{ stats.total_meetings }}</div>
            </div>
            <FileText :size="22" class="stat-icon" />
          </div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card class="stat-card">
          <div class="stat-content">
            <div class="stat-info">
              <div class="stat-label">已生成纪要</div>
              <div class="stat-value mc-nums">{{ stats.ready_count }}</div>
            </div>
            <FileCheck :size="22" class="stat-icon" />
          </div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card class="stat-card">
          <div class="stat-content">
            <div class="stat-info">
              <div class="stat-label">总说话人次</div>
              <div class="stat-value mc-nums">{{ stats.total_speakers }}</div>
            </div>
            <Users :size="22" class="stat-icon" />
          </div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card class="stat-card stat-card-accent">
          <div class="stat-content">
            <div class="stat-info">
              <div class="stat-label">转写失败</div>
              <div class="stat-value accent mc-nums">{{ stats.failed_count }}</div>
            </div>
            <TriangleAlert :size="22" class="stat-icon accent" />
          </div>
        </el-card>
      </el-col>
    </el-row>

    <!-- 系统依赖状态（仅管理员可见） -->
    <el-row v-if="isAdmin" :gutter="20" class="health-row">
      <el-col :span="24">
        <el-card class="health-card" v-loading="healthLoading">
          <template #header>
            <div class="card-header">
              <span class="card-title">系统依赖状态</span>
              <div class="health-header-actions">
                <el-tag
                  v-if="health"
                  :type="health.status === 'ok' ? 'success' : 'danger'"
                  effect="dark"
                  size="small"
                >
                  {{ health.status === 'ok' ? '正常' : '降级' }}
                </el-tag>
                <el-button
                  size="small"
                  text
                  :loading="healthLoading"
                  @click="loadHealth"
                >
                  刷新探活
                </el-button>
              </div>
            </div>
          </template>
          <template v-if="health">
            <div class="health-meta">
              <span>版本 <strong class="mc-nums">{{ health.version }}</strong></span>
              <span>进程标识 <code class="health-boot-id">{{ health.boot_id }}</code></span>
              <span>启动时间 {{ health.started_at }}</span>
            </div>
            <div class="health-deps">
              <div
                v-for="item in healthItems"
                :key="item.key"
                class="health-dep"
                :class="{ 'is-error': item.data?.status === 'error' }"
              >
                <div class="health-dep-head">
                  <span class="health-dep-name">{{ item.label }}</span>
                  <el-tag :type="depTagType(item.data?.status)" size="small">
                    {{ depStatusLabel(item.data?.status) }}
                  </el-tag>
                </div>
                <div class="health-dep-detail">
                  {{ item.data?.detail || '—' }}
                </div>
                <div
                  v-if="item.data?.latency_ms !== undefined"
                  class="health-dep-latency mc-nums"
                >
                  耗时 {{ item.data.latency_ms }} ms
                </div>
              </div>
            </div>
          </template>
          <el-alert
            v-else-if="healthError"
            :title="healthError"
            type="error"
            show-icon
            :closable="false"
          />
        </el-card>
      </el-col>
    </el-row>

    <!-- 最近会议 -->
    <el-row :gutter="20" class="recent-row">
      <el-col :span="24">
        <el-card>
          <template #header>
            <div class="card-header">
              <span class="card-title">最近会议</span>
              <el-button text @click="$router.push('/meetings')">
                查看全部
                <el-icon><ArrowRight /></el-icon>
              </el-button>
            </div>
          </template>
          <el-table :data="recent" stripe v-loading="loading">
            <el-table-column prop="id" label="ID" width="60" />
            <el-table-column prop="file_name" label="文件名" show-overflow-tooltip />
            <el-table-column prop="meeting_topic" label="会议主题" show-overflow-tooltip>
              <template #default="{ row }">
                {{ row.meeting_topic || '—' }}
              </template>
            </el-table-column>
            <el-table-column label="状态" width="120">
              <template #default="{ row }">
                <el-tag :type="statusTagType(row.status)" size="small">
                  {{ statusLabel(row.status) }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="说话人" width="80" align="center">
              <template #default="{ row }">
                {{ row.speaker_cnt || 0 }}
              </template>
            </el-table-column>
            <el-table-column label="创建时间" width="170">
              <template #default="{ row }">
                {{ formatDate(row.created_at) }}
              </template>
            </el-table-column>
            <el-table-column label="操作" width="100" align="center">
              <template #default="{ row }">
                <el-button size="small" link type="primary" @click="$router.push(`/meetings/${row.id}`)">
                  查看
                </el-button>
              </template>
            </el-table-column>
            <template #empty>
              <el-empty description="暂无会议记录" />
            </template>
          </el-table>
        </el-card>
      </el-col>
    </el-row>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { FileText, FileCheck, Users, TriangleAlert, ArrowRight } from 'lucide-vue-next'
import { formatDate } from '@/utils/timezone'
import { getUserInfo } from '@/utils/auth'
import api from '@/api'

const stats = reactive({
  total_meetings: 0,
  ready_count: 0,
  failed_count: 0,
  transcribing_count: 0,
  total_speakers: 0,
  audio_file_count: 0,
  total_audio_bytes: 0,
})
const recent = ref([])
const loading = ref(false)

// 系统依赖状态（仅管理员展示；普通用户不请求也不展示卡片）
const isAdmin = computed(() => !!getUserInfo()?.is_admin)
const health = ref(null)
const healthLoading = ref(false)
const healthError = ref('')

const DEP_LABELS = {
  mysql: 'MySQL',
  minio: 'MinIO',
  asr: 'ASR',
  llm: 'LLM',
}

const healthItems = computed(() => {
  const h = health.value
  if (!h) return []
  return Object.keys(DEP_LABELS).map((key) => ({
    key,
    label: DEP_LABELS[key],
    data: h.components?.[key] || h[key] || null,
  }))
})

function depStatusLabel(s) {
  if (s === 'ok') return '正常'
  if (s === 'unconfigured') return '未配置'
  if (s === 'error') return '异常'
  return s || '未知'
}

function depTagType(s) {
  if (s === 'ok') return 'success'
  if (s === 'unconfigured') return 'info'
  if (s === 'error') return 'danger'
  return 'info'
}

async function loadHealth() {
  if (!isAdmin.value) return
  healthLoading.value = true
  healthError.value = ''
  try {
    health.value = await api.health.get()
  } catch (e) {
    health.value = null
    healthError.value = e?.response?.data?.detail || '探活请求失败'
  } finally {
    healthLoading.value = false
  }
}

function statusLabel(s) {
  const m = {
    uploading: '上传中',
    uploaded: '已上传',
    upload_failed: '上传失败',
    transcribing: '转写中',
    transcribed: '已转写',
    transcribe_failed: '转写失败',
    failed: '处理失败',
    ready: '已完成',
  }
  return m[s] || s || '未知'
}

function statusTagType(s) {
  if (s === 'ready' || s === 'transcribed') return 'success'
  if (s === 'failed' || s === 'transcribe_failed' || s === 'upload_failed') return 'danger'
  if (s === 'transcribing' || s === 'uploading') return 'warning'
  return 'info'
}

async function loadData() {
  loading.value = true
  try {
    // 统计走真实聚合接口（不受分页 100 条限制）；列表只取最近 5 条
    const [statsRes, listRes] = await Promise.all([
      api.meeting.stats(),
      api.meeting.list({ page: 1, page_size: 5 }),
    ])
    Object.assign(stats, statsRes || {})
    recent.value = listRes.items || []
  } catch (e) {
    console.error('加载失败', e)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  loadData()
  if (isAdmin.value) loadHealth()
})
</script>

<style scoped>
.home-page {
  padding: 0;
}

.stat-row {
  margin-bottom: 20px;
}

.stat-card {
  transition: border-color var(--mc-duration) var(--mc-ease);
}

.stat-card:hover {
  border-color: var(--mc-hairline-dark);
}

.stat-card-accent {
  border-top: 2px solid var(--mc-accent);
}

.stat-content {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  padding: 4px 0;
}

.stat-icon {
  color: var(--mc-muted);
  margin-top: 2px;
  flex-shrink: 0;
}

.stat-icon.accent {
  color: var(--mc-accent);
}

.stat-info {
  flex: 1;
}

.stat-value {
  font-family: var(--mc-font-display);
  font-size: 34px;
  font-weight: 700;
  color: var(--mc-ink);
  font-variant-numeric: tabular-nums;
  line-height: 1.2;
  margin-top: 6px;
}

.stat-value.accent {
  color: var(--mc-accent);
}

.stat-label {
  font-size: 12.5px;
  color: var(--mc-muted);
  letter-spacing: 0.06em;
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
}

.health-row {
  margin-bottom: 20px;
}

.health-header-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.health-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 24px;
  font-size: 12.5px;
  color: var(--mc-muted);
  margin-bottom: 16px;
}

.health-meta strong {
  color: var(--mc-ink);
  font-weight: 600;
}

.health-boot-id {
  font-family: var(--mc-font-mono, ui-monospace, monospace);
  color: var(--mc-ink);
}

.health-deps {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.health-dep {
  border: 1px solid var(--mc-hairline);
  border-radius: 8px;
  padding: 12px 14px;
  background: var(--mc-surface, transparent);
  transition: border-color var(--mc-duration) var(--mc-ease);
}

.health-dep.is-error {
  border-color: var(--mc-danger);
  background: var(--mc-accent-soft);
}

.health-dep-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}

.health-dep-name {
  font-weight: 600;
  font-size: 13.5px;
  color: var(--mc-ink);
}

.health-dep-detail {
  font-size: 12.5px;
  color: var(--mc-muted);
  line-height: 1.5;
  word-break: break-all;
}

.health-dep.is-error .health-dep-detail {
  color: var(--mc-danger);
  font-weight: 600;
}

.health-dep-latency {
  margin-top: 6px;
  font-size: 12px;
  color: var(--mc-muted);
}

@media (max-width: 960px) {
  .health-deps {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>