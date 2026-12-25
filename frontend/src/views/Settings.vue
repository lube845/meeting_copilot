<template>
  <div class="settings-page" v-loading="loading">
    <!-- LLM 配置 -->
    <el-card class="settings-card">
      <template #header>
        <div class="card-header">
          <span class="card-title">
            <el-icon><Bot /></el-icon>
            LLM 配置
          </span>
          <el-tag size="small">用于生成会议纪要</el-tag>
        </div>
      </template>

      <el-form :model="llmForm" label-width="120px" size="default">
        <el-form-item label="API 地址">
          <el-input v-model="llmForm.api_endpoint" placeholder="例如：http://host:port/v1/chat/completions" />
        </el-form-item>
        <el-form-item label="API Key">
          <el-input
            v-model="llmForm.api_key"
            type="password"
            show-password
            placeholder="留空表示不发送 Authorization"
          />
        </el-form-item>
        <el-form-item label="模型">
          <el-input v-model="llmForm.model" placeholder="例如：Qwen3-32B" />
        </el-form-item>
        <el-form-item label="温度">
          <el-input-number v-model="llmForm.temperature" :min="0" :max="2" :step="0.1" />
        </el-form-item>
        <el-form-item label="最大 Tokens">
          <el-input-number v-model="llmForm.max_tokens" :min="256" :max="32768" :step="512" />
        </el-form-item>
        <el-form-item label="思考模式">
          <el-switch v-model="llmForm.enable_thinking" />
          <span class="form-tip">开启后模型先输出思考过程</span>
        </el-form-item>
        <el-form-item label="推理强度">
          <el-select
            v-model="llmForm.reasoning_effort"
            clearable
            filterable
            allow-create
            default-first-option
            placeholder="留空表示不传 reasoning_effort"
            style="width: 240px"
          >
            <el-option label="low" value="low" />
            <el-option label="medium" value="medium" />
            <el-option label="high" value="high" />
            <el-option label="max" value="max" />
          </el-select>
          <span class="form-tip">
            如 DeepSeek-V4 等支持 reasoning_effort 的模型使用；设置后将发送 reasoning_effort 而非 chat_template_kwargs
          </span>
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="savingLlm" @click="handleSaveLlm">
            <el-icon><Save /></el-icon>
            保存 LLM 配置
          </el-button>
          <el-button :loading="testingLlm" @click="handleTestLlm">
            <el-icon><Plug /></el-icon>
            测试连接
          </el-button>
        </el-form-item>
        <el-form-item v-if="llmTestResult">
          <el-alert
            :type="llmTestResult.success ? 'success' : 'error'"
            :title="llmTestResult.message"
            :description="llmTestResult.success ? `耗时 ${llmTestResult.elapsed_ms} ms，预览：${llmTestResult.reply_preview}` : ''"
            :closable="false"
            show-icon
          />
        </el-form-item>
      </el-form>
    </el-card>

    <!-- ASR 配置 -->
    <el-card class="settings-card">
      <template #header>
        <div class="card-header">
          <span class="card-title">
            <el-icon><Mic /></el-icon>
            ASR 配置
          </span>
          <el-tag size="small" type="info">外部 ASR 服务配置</el-tag>
        </div>
      </template>

      <el-form :model="asrForm" label-width="120px" size="default">
        <el-form-item label="ASR API URL">
          <el-input v-model="asrForm.api_url" placeholder="可选 - 远程 ASR 服务的 base URL" />
        </el-form-item>
        <el-form-item label="API Key">
          <el-input
            v-model="asrForm.api_key"
            type="password"
            show-password
            placeholder="可选"
          />
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="savingAsr" @click="handleSaveAsr">
            <el-icon><Save /></el-icon>
            保存 ASR 配置
          </el-button>
          <el-button :loading="testingAsr" @click="handleTestAsr">
            <el-icon><Plug /></el-icon>
            测试连接
          </el-button>
        </el-form-item>
        <el-form-item v-if="asrTestResult">
          <el-alert
            :type="asrTestResult.success ? 'success' : 'error'"
            :title="asrTestResult.message"
            :closable="false"
            show-icon
          />
        </el-form-item>
      </el-form>
    </el-card>

    <!-- 存储与磁盘治理（仅管理员） -->
    <el-card v-if="isAdmin" class="settings-card" v-loading="storageLoading">
      <template #header>
        <div class="card-header">
          <span class="card-title">
            <el-icon><HardDrive /></el-icon>
            存储与磁盘治理
          </span>
          <el-tag size="small" type="info">原始音频清理</el-tag>
        </div>
      </template>

      <div class="storage-summary">
        <div class="storage-row">
          <span class="storage-label">磁盘使用率</span>
          <el-progress
            :percentage="diskPercent"
            :status="diskProgressStatus"
            :stroke-width="14"
            class="disk-progress"
          />
        </div>
        <div class="storage-metrics">
          <div class="metric">
            <div class="metric-label">磁盘总量</div>
            <div class="metric-value">{{ formatBytes(storageStats.disk_total_bytes) }}</div>
          </div>
          <div class="metric">
            <div class="metric-label">已使用</div>
            <div class="metric-value">{{ formatBytes(storageStats.disk_used_bytes) }}</div>
          </div>
          <div class="metric">
            <div class="metric-label">可用空间</div>
            <div class="metric-value">{{ formatBytes(storageStats.disk_free_bytes) }}</div>
          </div>
          <div class="metric">
            <div class="metric-label">已存音频</div>
            <div class="metric-value">{{ storageStats.audio_file_count }} 个 / {{ formatBytes(storageStats.total_audio_bytes) }}</div>
          </div>
        </div>
      </div>

      <el-divider />

      <el-form label-width="130px" size="default">
        <el-form-item label="清理保留天数">
          <el-input-number v-model="olderThanDays" :min="1" :max="3650" :step="1" />
          <span class="form-tip">仅清理该天数之前、已完成转写/纪要的会议原音频</span>
        </el-form-item>
        <el-form-item>
          <el-button :loading="previewingStorage" @click="handlePreviewCleanup">
            <el-icon><Eye /></el-icon>
            预览可清理项
          </el-button>
          <el-button
            type="danger"
            :loading="cleaningStorage"
            @click="handleExecuteCleanup"
          >
            <el-icon><Trash2 /></el-icon>
            执行清理
          </el-button>
          <el-button text @click="loadStorageStats">刷新统计</el-button>
        </el-form-item>
      </el-form>

      <el-alert
        v-if="lastCleanupResult"
        :type="lastCleanupResult.dry_run ? 'info' : 'success'"
        :closable="false"
        show-icon
        :title="lastCleanupResult.dry_run ? '清理预览结果' : '清理执行结果'"
        class="cleanup-result"
      >
        <template #default>
          <div>
            {{ lastCleanupResult.dry_run ? '匹配到' : '已清理' }}
            <strong>{{ lastCleanupResult.dry_run ? lastCleanupResult.matched_count : lastCleanupResult.deleted_count }}</strong>
            个音频文件（匹配 {{ lastCleanupResult.matched_count }} 个），
            {{ lastCleanupResult.dry_run ? '预计释放' : '实际释放' }}
            <strong>{{ formatBytes(lastCleanupResult.freed_bytes) }}</strong>。
            <template v-if="lastCleanupResult.dry_run">预览不会删除任何数据。</template>
            <template v-else>转写全文和会议纪要保持不变。</template>
          </div>
        </template>
      </el-alert>
    </el-card>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Bot, Mic, Save, Plug, HardDrive, Trash2, Eye } from 'lucide-vue-next'
import api from '@/api'
import { getUserInfo } from '@/utils/auth'

const isAdmin = computed(() => !!getUserInfo()?.is_admin)

const loading = ref(false)

const llmForm = reactive({
  api_endpoint: '',
  api_key: '',
  model: '',
  temperature: 0.1,
  max_tokens: 16384,
  enable_thinking: false,
  reasoning_effort: '',
})

const asrForm = reactive({
  api_url: '',
  api_key: '',
})

const savingLlm = ref(false)
const testingLlm = ref(false)
const llmTestResult = ref(null)

const savingAsr = ref(false)
const testingAsr = ref(false)
const asrTestResult = ref(null)

const storageLoading = ref(false)
const previewingStorage = ref(false)
const cleaningStorage = ref(false)
const olderThanDays = ref(30)
const lastCleanupResult = ref(null)

// 清理天数变化后旧预览结果已失效，避免误用旧结果执行清理
watch(olderThanDays, () => {
  lastCleanupResult.value = null
})
const storageStats = reactive({
  audio_file_count: 0,
  total_audio_bytes: 0,
  disk_total_bytes: 0,
  disk_used_bytes: 0,
  disk_free_bytes: 0,
  disk_used_percent: 0,
})

const diskPercent = computed(() => {
  const p = Number(storageStats.disk_used_percent) || 0
  return Math.min(100, Math.max(0, Math.round(p * 10) / 10))
})

const diskProgressStatus = computed(() => {
  if (diskPercent.value >= 90) return 'exception'
  if (diskPercent.value >= 75) return 'warning'
  return 'success'
})

function formatBytes(bytes) {
  const n = Number(bytes) || 0
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(2)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

async function loadStorageStats() {
  if (!isAdmin.value) return
  storageLoading.value = true
  try {
    const data = await api.storage.stats()
    Object.assign(storageStats, data || {})
  } catch (e) {
    console.error('加载存储统计失败', e)
  } finally {
    storageLoading.value = false
  }
}

async function handlePreviewCleanup() {
  previewingStorage.value = true
  try {
    const res = await api.storage.cleanupAudio({
      older_than_days: Number(olderThanDays.value) || 30,
      dry_run: true,
    })
    lastCleanupResult.value = res
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('预览失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    previewingStorage.value = false
  }
}

async function handleExecuteCleanup() {
  const days = Number(olderThanDays.value) || 30
  const previewText = lastCleanupResult.value && lastCleanupResult.value.dry_run
    ? `预览匹配到 ${lastCleanupResult.value.matched_count} 个文件，预计释放 ${formatBytes(lastCleanupResult.value.freed_bytes)}。`
    : ''
  try {
    await ElMessageBox.confirm(
      `${previewText}确定清理 ${days} 天前的原始音频吗？删除后无法恢复，转写全文和会议纪要将保留。`,
      '执行音频清理',
      {
        type: 'warning',
        confirmButtonText: '确定清理',
        cancelButtonText: '取消',
      }
    )
  } catch {
    return
  }
  cleaningStorage.value = true
  try {
    const res = await api.storage.cleanupAudio({
      older_than_days: days,
      dry_run: false,
    })
    lastCleanupResult.value = res
    ElMessage.success(`已清理 ${res?.deleted_count ?? 0} 个音频文件`)
    await loadStorageStats()
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('清理失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    cleaningStorage.value = false
  }
}

async function loadData() {
  loading.value = true
  try {
    const [llm, asr] = await Promise.all([
      api.settings.getLlm(),
      api.settings.getAsr(),
    ])
    Object.assign(llmForm, {
      api_endpoint: llm.api_endpoint || '',
      api_key: llm.api_key || '',
      model: llm.model || '',
      temperature: llm.temperature ?? 0.1,
      max_tokens: llm.max_tokens ?? 16384,
      enable_thinking: !!llm.enable_thinking,
      reasoning_effort: llm.reasoning_effort || '',
    })
    Object.assign(asrForm, {
      api_url: asr.api_url || '',
      api_key: asr.api_key || '',
    })
  } catch (e) {
    console.error('加载配置失败', e)
  } finally {
    loading.value = false
  }
}

async function handleSaveLlm() {
  savingLlm.value = true
  try {
    await api.settings.updateLlm({
      api_endpoint: llmForm.api_endpoint,
      api_key: llmForm.api_key,
      model: llmForm.model,
      temperature: llmForm.temperature,
      max_tokens: llmForm.max_tokens,
      enable_thinking: llmForm.enable_thinking,
      reasoning_effort: (llmForm.reasoning_effort || '').trim(),
    })
    ElMessage.success('LLM 配置已保存')
  } catch (e) {
    if (!e?._mcToastShown) ElMessage.error('保存失败：' + (e?.response?.data?.detail || e.message))
  } finally {
    savingLlm.value = false
  }
}

async function handleTestLlm() {
  testingLlm.value = true
  llmTestResult.value = null
  try {
    llmTestResult.value = await api.settings.testLlm({
      api_endpoint: llmForm.api_endpoint,
      api_key: llmForm.api_key,
      model: llmForm.model,
      temperature: llmForm.temperature,
      enable_thinking: llmForm.enable_thinking,
      reasoning_effort: (llmForm.reasoning_effort || '').trim(),
    })
  } catch (e) {
    llmTestResult.value = { success: false, message: e?.response?.data?.detail || e.message }
  } finally {
    testingLlm.value = false
  }
}

async function handleSaveAsr() {
  savingAsr.value = true
  try {
    await api.settings.updateAsr({
      api_url: asrForm.api_url,
      api_key: asrForm.api_key,
    })
    ElMessage.success('ASR 配置已保存')
  } catch (e) {
    if (!e?._mcToastShown) ElMessage.error('保存失败：' + (e?.response?.data?.detail || e.message))
  } finally {
    savingAsr.value = false
  }
}

async function handleTestAsr() {
  testingAsr.value = true
  asrTestResult.value = null
  try {
    asrTestResult.value = await api.settings.testAsr({
      api_url: asrForm.api_url,
      api_key: asrForm.api_key,
    })
  } catch (e) {
    asrTestResult.value = { success: false, message: e?.response?.data?.detail || e.message }
  } finally {
    testingAsr.value = false
  }
}

onMounted(() => {
  loadData()
  loadStorageStats()
})
</script>

<style scoped>
.settings-page {
  max-width: 800px;
  margin: 0 auto;
}

.settings-card {
  margin-bottom: 20px;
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
  display: flex;
  align-items: center;
  gap: 8px;
}

.form-tip {
  margin-left: 12px;
  font-size: 12px;
  color: var(--mc-muted);
}

.storage-summary {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.storage-row {
  display: flex;
  align-items: center;
  gap: 16px;
}

.storage-label {
  width: 96px;
  font-size: 13px;
  color: var(--mc-ink-soft);
  flex-shrink: 0;
}

.disk-progress {
  flex: 1;
}

.storage-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.metric {
  padding: 12px;
  border: 1px solid var(--mc-hairline);
  border-radius: var(--mc-radius-sm);
  background: var(--mc-paper);
}

.metric-label {
  font-size: 12px;
  color: var(--mc-muted);
  margin-bottom: 6px;
}

.metric-value {
  font-family: var(--mc-font-display);
  font-weight: 700;
  font-size: 14.5px;
  color: var(--mc-ink);
  font-variant-numeric: tabular-nums;
}

.cleanup-result {
  margin-top: 12px;
}
</style>