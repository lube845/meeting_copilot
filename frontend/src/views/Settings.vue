<template>
  <div class="settings-page" v-loading="loading">
    <!-- 系统依赖状态（仅管理员） -->
    <el-card v-if="isAdmin" class="settings-card" v-loading="healthLoading">
      <template #header>
        <div class="card-header">
          <span class="card-title">
            <el-icon><Activity /></el-icon>
            系统依赖状态
          </span>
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

    <!-- Prompt 提示词配置 -->
    <el-card class="settings-card" v-loading="promptsLoading">
      <template #header>
        <div class="card-header">
          <span class="card-title">
            <el-icon><FileText /></el-icon>
            Prompt 提示词配置
          </span>
          <el-tag size="small" type="info">在线查看 / 修改 / 恢复默认</el-tag>
        </div>
      </template>

      <el-tabs v-model="activePromptKey">
        <el-tab-pane
          v-for="p in prompts"
          :key="p.key"
          :label="p.label"
          :name="p.key"
        >
          <div v-if="promptForms[p.key]" class="prompt-pane">
            <div class="prompt-meta">
              <el-tag :type="p.is_custom ? 'warning' : 'success'" size="small">
                {{ p.is_custom ? '已自定义' : '默认' }}
              </el-tag>
              <span class="prompt-desc">{{ p.description }}</span>
            </div>

            <div class="placeholder-row">
              <span class="placeholder-label">可用占位符：</span>
              <el-tag
                v-for="ph in p.placeholders"
                :key="ph"
                size="small"
                class="placeholder-tag"
                :title="`点击插入到 User Prompt 末尾：${ph}`"
                @click="insertPlaceholder(p.key, ph)"
              >
                {{ ph }}
              </el-tag>
              <span class="form-tip">点击标签插入到 User Prompt 末尾</span>
            </div>

            <div class="prompt-field">
              <div class="field-label">System Prompt</div>
              <el-input
                v-model="promptForms[p.key].system_prompt"
                type="textarea"
                :rows="6"
                placeholder="系统提示词"
                :readonly="!isAdmin"
              />
            </div>

            <div class="prompt-field">
              <div class="field-label">User Prompt</div>
              <el-input
                v-model="promptForms[p.key].user_prompt"
                type="textarea"
                :rows="14"
                class="prompt-textarea"
                placeholder="用户提示词"
                :readonly="!isAdmin"
              />
            </div>

            <div class="prompt-actions" v-if="isAdmin">
              <el-button
                type="primary"
                :loading="savingPromptKey === p.key"
                @click="handleSavePrompt(p)"
              >
                <el-icon><Save /></el-icon>
                保存 Prompt
              </el-button>
              <el-button
                type="danger"
                plain
                :loading="resettingPromptKey === p.key"
                @click="handleResetPrompt(p)"
              >
                <el-icon><RotateCcw /></el-icon>
                恢复默认
              </el-button>
            </div>
          </div>
        </el-tab-pane>
      </el-tabs>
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
import { Bot, Mic, Save, Plug, HardDrive, Trash2, Eye, FileText, RotateCcw, Activity } from 'lucide-vue-next'
import api from '@/api'
import { getUserInfo } from '@/utils/auth'

const isAdmin = computed(() => !!getUserInfo()?.is_admin)

const loading = ref(false)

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

const promptsLoading = ref(false)
const prompts = ref([])
const activePromptKey = ref('prompt_meeting_minutes')
const promptForms = reactive({})
const savingPromptKey = ref('')
const resettingPromptKey = ref('')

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
  promptsLoading.value = true
  try {
    const [llm, asr, promptRes] = await Promise.all([
      api.settings.getLlm(),
      api.settings.getAsr(),
      api.settings.getPrompts(),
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
    syncPrompts(promptRes?.prompts || [])
  } catch (e) {
    console.error('加载配置失败', e)
  } finally {
    loading.value = false
    promptsLoading.value = false
  }
}

function syncPrompts(list) {
  prompts.value = (list || []).map(item => ({ ...item }))
  for (const item of prompts.value) {
    promptForms[item.key] = {
      system_prompt: item.system_prompt || '',
      user_prompt: item.user_prompt || '',
    }
  }
  if (prompts.value.length && !prompts.value.some(p => p.key === activePromptKey.value)) {
    activePromptKey.value = prompts.value[0].key
  }
}

function applyPromptUpdate(item) {
  const idx = prompts.value.findIndex(p => p.key === item.key)
  if (idx >= 0) {
    prompts.value[idx] = { ...item }
  } else {
    prompts.value.push({ ...item })
  }
  promptForms[item.key] = {
    system_prompt: item.system_prompt || '',
    user_prompt: item.user_prompt || '',
  }
}

function insertPlaceholder(key, placeholder) {
  const form = promptForms[key]
  if (!form) return
  const current = form.user_prompt || ''
  if (current.includes(placeholder)) {
    ElMessage.info(`${placeholder} 已存在`)
    return
  }
  form.user_prompt = current ? `${current}\n${placeholder}` : placeholder
  ElMessage.success(`已插入 ${placeholder}`)
}

async function handleSavePrompt(prompt) {
  const form = promptForms[prompt.key]
  if (!form) return
  if (!(form.user_prompt || '').trim()) {
    ElMessage.warning('User Prompt 不能为空')
    return
  }
  savingPromptKey.value = prompt.key
  try {
    const updated = await api.settings.updatePrompt(prompt.key, {
      system_prompt: form.system_prompt,
      user_prompt: form.user_prompt,
    })
    applyPromptUpdate(updated)
    ElMessage.success('Prompt 已保存')
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('保存失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    savingPromptKey.value = ''
  }
}

async function handleResetPrompt(prompt) {
  try {
    await ElMessageBox.confirm(
      `确定将「${prompt.label}」恢复为默认 Prompt 吗？当前自定义内容将被清除。`,
      '恢复默认 Prompt',
      {
        type: 'warning',
        confirmButtonText: '恢复默认',
        cancelButtonText: '取消',
      }
    )
  } catch {
    return
  }
  resettingPromptKey.value = prompt.key
  try {
    const updated = await api.settings.resetPrompt(prompt.key)
    applyPromptUpdate(updated)
    ElMessage.success('已恢复默认 Prompt')
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('恢复默认失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    resettingPromptKey.value = ''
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
    loadHealth()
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
    loadHealth()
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
  loadHealth()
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

.prompt-pane {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.prompt-meta {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.prompt-desc {
  font-size: 13px;
  color: var(--mc-ink-soft);
}

.placeholder-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.placeholder-label {
  font-size: 13px;
  color: var(--mc-ink-soft);
}

.placeholder-tag {
  cursor: pointer;
  user-select: none;
}

.prompt-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.field-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--mc-ink-soft);
}

:deep(.prompt-textarea .el-textarea__inner) {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 13px;
  line-height: 1.55;
}

.prompt-actions {
  display: flex;
  gap: 10px;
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