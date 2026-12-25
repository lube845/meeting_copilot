<template>
  <div class="meeting-detail-page" v-loading="loading">
    <!-- 顶部信息条 -->
    <el-card class="info-card" v-if="meeting">
      <el-page-header @back="$router.push('/meetings')">
        <template #content>
          <div class="info-header">
            <span class="file-name">{{ meeting.file_name }}</span>
            <el-tag :type="statusTagType(meeting.status)" size="small">
              {{ statusLabel(meeting.status) }}
            </el-tag>
            <el-tag
              v-if="meeting.is_shared || !canEdit"
              type="info"
              effect="light"
              size="small"
            >
              只读分享
            </el-tag>
            <span class="meta-info">
              创建：{{ formatDate(meeting.created_at) }}
            </span>
            <span v-if="isAdmin && meeting.owner_loginid" class="meta-info">
              归属人：{{ meeting.owner_loginid }}
            </span>
            <el-button
              v-if="canEdit"
              class="share-btn"
              size="small"
              type="primary"
              plain
              @click="openShareDialog"
            >
              <el-icon><Share2 /></el-icon>
              分享
            </el-button>
          </div>
        </template>
      </el-page-header>

      <!-- 后台任务进度条 -->
      <div v-if="task && (task.status === 'running' || task.status === 'pending' || task.status === 'retry')" class="task-progress">
        <div class="task-progress-row">
          <el-progress
            :percentage="task.progress || 0"
            :stroke-width="12"
            style="flex: 1;"
          />
          <el-button
            v-if="canEdit"
            size="small"
            type="danger"
            plain
            :loading="cancelling"
            @click="handleCancelTask"
          >
            取消任务
          </el-button>
        </div>
        <p class="task-progress-text">
          {{ task.progress_text || '处理中...' }}
          <span v-if="task.attempts > 1" class="retry-tag">（第 {{ task.attempts }} 次尝试）</span>
        </p>
      </div>

      <!-- 顶部音频播放器 + 清理原音频 -->
      <MeetingAudioPlayer
        ref="audioPlayerRef"
        :key="meetingId"
        v-model:auto-follow="autoFollow"
        :meeting="meeting"
        :audio-url="audioUrl"
        :show-cleanup="Boolean(canEdit && meeting.has_audio && (transcript || meeting.meeting_minutes))"
        :cleaning-audio="cleaningAudio"
        @timeupdate="handleAudioTimeUpdate"
        @loadedmetadata="handleAudioLoadedMetadata"
        @error="handleAudioError"
        @cleanup-audio="handleCleanupAudio"
      />

      <!-- 转写/纪要失败提示 + 错误编号 + 重试按钮 -->
      <el-alert
        v-if="meeting.status === 'failed' || meeting.status === 'transcribe_failed'"
        :title="meeting.error_message || '处理失败'"
        type="error"
        show-icon
        :closable="false"
        class="error-alert"
      >
        <template #default>
          <div v-if="meetingErrorCode" class="error-code-row">
            <span class="error-code-chip">错误编号：{{ meetingErrorCode }}</span>
            <el-button
              class="copy-code-btn"
              size="small"
              type="primary"
              plain
              @click="handleCopyErrorCode(meetingErrorCode)"
            >
              复制编号
            </el-button>
            <span class="error-code-hint">请将编号反馈管理员</span>
          </div>
          <div v-if="canEdit" style="margin-top: 8px;">
            <el-button
              size="small"
              type="primary"
              :loading="retrying"
              :disabled="retrying || hasActiveTask"
              @click="handleRetryTranscribe"
            >
              重新转写
            </el-button>
          </div>
        </template>
      </el-alert>

      <!-- 纪要任务失败持久提示 + 错误编号 + 快捷重试 -->
      <el-alert
        v-if="task && task.type === 'minutes' && task.status === 'failed' && task.error_message !== '用户已取消' && meeting.status !== 'failed' && meeting.status !== 'transcribe_failed'"
        :title="`会议纪要生成失败：${task.error_message || '请稍后重试'}`"
        type="error"
        show-icon
        :closable="false"
        class="error-alert"
      >
        <template #default>
          <div v-if="task.error_code" class="error-code-row">
            <span class="error-code-chip">错误编号：{{ task.error_code }}</span>
            <el-button
              class="copy-code-btn"
              size="small"
              type="primary"
              plain
              @click="handleCopyErrorCode(task.error_code)"
            >
              复制编号
            </el-button>
            <span class="error-code-hint">请将编号反馈管理员</span>
          </div>
          <div v-if="canEdit" style="margin-top: 8px;">
            <el-button
              size="small"
              type="primary"
              :loading="generating"
              :disabled="!canGenerate || hasActiveTask || generating"
              @click="handleGenerate"
            >
              重新生成纪要
            </el-button>
          </div>
        </template>
      </el-alert>
    </el-card>

    <div class="detail-body" v-if="meeting">
      <!-- 左：内容区 -->
      <div class="left-pane">
        <el-card class="content-card">
          <el-tabs v-model="activeTab" class="content-tabs">
            <el-tab-pane label="转写全文" name="transcript">
              <MeetingTranscriptPane
                :key="meetingId"
                :meeting-id="meetingId"
                :meeting="meeting"
                :transcript="transcript"
                :segments="segments"
                :can-edit="canEdit"
                :has-active-task="hasActiveTask"
                :retrying="retrying"
                :timestamps-are-millis="timestampsAreMillis"
                :auto-follow="autoFollow"
                :current-time="currentTime"
                :speaker-names="form.speaker_names"
                :speaker-titles="form.speaker_titles"
                @transcript-saved="handleTranscriptSaved"
                @update-speaker="handleUpdateSpeaker"
                @seek-audio="handleSeekAudio"
                @retry-transcribe="handleRetryTranscribe"
              />
            </el-tab-pane>
            <el-tab-pane label="会议纪要" name="minutes">
              <MeetingMinutesPane
                :key="meetingId"
                :meeting-id="meetingId"
                :meeting="meeting"
                :can-edit="canEdit"
                @minutes-updated="handleMinutesUpdated"
              />
            </el-tab-pane>
            <el-tab-pane label="合并预览" name="combined">
              <div class="content-area">
                <div class="markdown-content" v-html="renderedCombined" />
                <el-empty v-if="!transcript && !meeting.meeting_minutes" description="暂无内容" />
              </div>
            </el-tab-pane>
          </el-tabs>
        </el-card>
      </div>

      <!-- 右：信息表单 -->
      <div class="right-pane">
        <el-card>
          <template #header>
            <div class="card-header-row">
              <span class="card-title">会议信息</span>
              <el-button
                v-if="canEdit && transcript"
                size="small"
                type="primary"
                plain
                :loading="extractingInfo"
                @click="handleExtractInfo"
              >
                <el-icon><Sparkles /></el-icon>
                AI 智能提取
              </el-button>
            </div>
          </template>

          <el-form :model="form" label-width="84px" label-position="top" size="default">
            <el-form-item label="会议时间" required>
              <el-input
                v-model="form.meeting_time"
                :disabled="!canEdit"
                placeholder="例如：2025-10-30 14:00"
              />
            </el-form-item>
            <el-form-item label="会议主题" required>
              <el-input
                v-model="form.meeting_topic"
                :disabled="!canEdit"
                placeholder="请输入会议主题"
              />
            </el-form-item>
            <el-form-item label="会议议题">
              <el-input
                v-model="form.meeting_agenda"
                :disabled="!canEdit"
                type="textarea"
                :rows="2"
                placeholder="可选，会议具体议题"
              />
            </el-form-item>
            <el-form-item label="会议地址">
              <el-input
                v-model="form.meeting_address"
                :disabled="!canEdit"
                placeholder="可选，会议召开地点或线上会议链接"
              />
            </el-form-item>

            <el-form-item v-if="meeting.speaker_cnt > 0">
              <template #label>
                <span>参会人员（{{ meeting.speaker_cnt }}人）</span>
              </template>
              <div class="speakers-list">
                <div v-for="i in meeting.speaker_cnt" :key="i" class="speaker-row">
                  <span class="speaker-label">说话人{{ i - 1 }}</span>
                  <el-input
                    v-model="form.speaker_names[i - 1]"
                    :disabled="!canEdit"
                    placeholder="姓名"
                    size="small"
                    style="flex: 1;"
                  />
                  <el-input
                    v-model="form.speaker_titles[i - 1]"
                    :disabled="!canEdit"
                    placeholder="职称"
                    size="small"
                    style="flex: 1;"
                  />
                </div>
              </div>
            </el-form-item>

            <el-form-item label="会议纪要模板" required>
              <el-select
                v-model="form.template_key"
                :disabled="!canEdit"
                placeholder="选择模板"
                style="width: 100%;"
              >
                <el-option
                  v-for="(content, key) in templates"
                  :key="key"
                  :label="key"
                  :value="key"
                />
              </el-select>
            </el-form-item>

            <el-form-item v-if="canEdit">
              <el-button
                type="primary"
                :loading="generating"
                :disabled="!canGenerate || hasActiveTask || generating"
                @click="handleGenerate"
                style="width: 100%;"
              >
                <el-icon><Sparkles /></el-icon>
                生成会议纪要
              </el-button>
            </el-form-item>

            <el-form-item v-if="meeting.meeting_minutes">
              <el-button
                type="success"
                @click="handleDownload"
                style="width: 100%;"
              >
                <el-icon><Download /></el-icon>
                下载 Word
              </el-button>
            </el-form-item>
          </el-form>
        </el-card>
      </div>
    </div>

    <el-empty v-else-if="!loading" description="会议不存在" />

    <!-- 分享会议弹窗 -->
    <MeetingShareDialog
      v-model="shareDialogVisible"
      :meeting-id="meetingId"
      :can-edit="canEdit"
    />
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import { Sparkles, Download, Share2 } from 'lucide-vue-next'
import { ElMessage, ElMessageBox } from 'element-plus'
import { formatDate } from '@/utils/timezone'
import { copyText } from '@/utils/clipboard'
import { renderMarkdown } from '@/utils/markdown'
import { downloadFile } from '@/utils/docx'
import { getUserInfo } from '@/utils/auth'
import api from '@/api'
import MeetingAudioPlayer from '@/components/meeting/MeetingAudioPlayer.vue'
import MeetingTranscriptPane from '@/components/meeting/MeetingTranscriptPane.vue'
import MeetingMinutesPane from '@/components/meeting/MeetingMinutesPane.vue'
import MeetingShareDialog from '@/components/meeting/MeetingShareDialog.vue'

const route = useRoute()
const meetingId = computed(() => Number(route.params.id))

// 管理员能看到归属人，普通用户只看到自己的会议
const isAdmin = computed(() => !!getUserInfo()?.is_admin)

const loading = ref(false)
const meeting = ref(null)
// 只读分享用户接口返回 can_edit=false；缺省值保持可编辑以兼容旧响应
const canEdit = computed(() => meeting.value?.can_edit !== false)
const meetingErrorCode = computed(() => {
  const m = meeting.value
  if (!m) return ''
  if (m.error_code) return m.error_code
  if (task.value?.status === 'failed' && task.value?.error_code) return task.value.error_code
  return ''
})
const transcript = ref('')
const templates = ref({})
const activeTab = ref('transcript')
const generating = ref(false)
const task = ref(null)
const retrying = ref(false)
const cancelling = ref(false)
const cleaningAudio = ref(false)

const audioPlayerRef = ref(null)
const audioUrl = ref('')
const audioDuration = ref(0)
const segments = ref([])
const autoFollow = ref(true)
const currentTime = ref(0)

// AI 智能提取
const extractingInfo = ref(false)

// 分享弹窗
const shareDialogVisible = ref(false)

const form = reactive({
  meeting_time: '',
  meeting_topic: '',
  meeting_agenda: '',
  meeting_address: '',
  speaker_names: [],
  speaker_titles: [],
  template_key: '',
})

async function handleCopyErrorCode(code) {
  if (!code) return
  const copied = await copyText(code)
  if (copied) {
    ElMessage.success('已复制错误编号')
  } else {
    ElMessage.error('复制失败，请手动复制')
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

const renderedCombined = computed(() => {
  const m = meeting.value
  if (!m) return ''
  const parts = []
  if (m.meeting_minutes) parts.push(`# 会议纪要\n\n${m.meeting_minutes}`)
  if (transcript.value) parts.push(`# 转写全文\n\n${transcript.value}`)
  return parts.length ? renderMarkdown(parts.join('\n\n---\n\n')) : ''
})

const canGenerate = computed(() => {
  return Boolean(form.meeting_time && form.meeting_topic && form.template_key && transcript.value)
})

const hasActiveTask = computed(() => {
  const s = task.value?.status
  return s === 'pending' || s === 'running' || s === 'retry'
})

// 判断 ASR 时间戳单位：优先看是否有小数（秒）；再看音频真实时长数量级；
// 都不可用时参考 ASR 契约（默认毫秒），用单句时长中位数区分毫秒/秒。
const timestampsAreMillis = computed(() => {
  const list = (segments.value || [])
    .map((seg) => ({ start: Number(seg.start), end: Number(seg.end) }))
    .filter((seg) => Number.isFinite(seg.start) || Number.isFinite(seg.end))
  if (!list.length) return false

  const values = []
  for (const seg of list) {
    if (Number.isFinite(seg.start)) values.push(seg.start)
    if (Number.isFinite(seg.end)) values.push(seg.end)
  }
  // 出现非整数浮点（如 1.25 秒）→ 一定是秒
  if (values.some((v) => !Number.isInteger(v))) return false

  const maxEnd = Math.max(
    ...list
      .map((seg) => (Number.isFinite(seg.end) ? seg.end : seg.start))
      .filter((v) => Number.isFinite(v))
  )
  if (!Number.isFinite(maxEnd)) return false

  const duration = Number(audioDuration.value || audioPlayerRef.value?.getDuration?.())
  if (Number.isFinite(duration) && duration > 0) {
    if (maxEnd > duration * 5) return true
    if (maxEnd <= duration * 1.5) return false
  }

  const durations = list
    .map((seg) =>
      Number.isFinite(seg.end) && Number.isFinite(seg.start) ? seg.end - seg.start : NaN
    )
    .filter((d) => Number.isFinite(d) && d > 0)
    .sort((a, b) => a - b)
  if (!durations.length) return maxEnd >= 1000
  const mid = Math.floor(durations.length / 2)
  const median = durations.length % 2
    ? durations[mid]
    : (durations[mid - 1] + durations[mid]) / 2
  if (maxEnd < 1000) return false
  return median >= 100
})

function normalizeSegments(list) {
  return (Array.isArray(list) ? list : []).map((seg) => ({
    speaker: seg.speaker ?? seg.speaker_id ?? '',
    text: seg.text ?? '',
    start: seg.start ?? seg.start_time ?? seg.startTime ?? null,
    end: seg.end ?? seg.end_time ?? seg.endTime ?? null,
  }))
}

function toSeconds(value) {
  const n = Number(value)
  if (!Number.isFinite(n)) return 0
  return timestampsAreMillis.value ? n / 1000 : n
}

// ---- 音频播放、票据续期与清理 ----
function handleAudioTimeUpdate(time) {
  currentTime.value = time
}

let audioRetryCount = 0
let audioResumeTime = null

function resetAudioRetry() {
  audioRetryCount = 0
  audioResumeTime = null
}

function restoreAudioResume() {
  if (audioResumeTime === null) return
  const resumeTime = audioResumeTime
  audioResumeTime = null
  audioPlayerRef.value?.seekAndPlay(resumeTime)
}

function handleAudioLoadedMetadata(duration) {
  const d = Number(duration)
  if (Number.isFinite(d) && d > 0) {
    audioDuration.value = d
  }
  if (audioResumeTime !== null) restoreAudioResume()
}

// 短效票据过期/音频加载出错时自动续期 1 次，并保留 currentTime 恢复播放
async function handleAudioError() {
  const currentId = meetingId.value
  const player = audioPlayerRef.value
  const resumeTime = audioResumeTime ?? (player?.getCurrentTime?.() ?? 0)
  if (audioRetryCount >= 1) return
  audioRetryCount += 1
  try {
    const res = await api.meeting.play(currentId)
    if (currentId !== meetingId.value || !res?.play_url) return
    audioResumeTime = resumeTime || 0
    audioUrl.value = res.play_url
    await nextTick()
    if (currentId !== meetingId.value) return
    const el = audioPlayerRef.value
    if (!el) return
    if (el.getReadyState?.() >= 1) restoreAudioResume()
  } catch (e) {
    console.error('音频票据续期失败', e)
  }
}

async function loadPlayUrl(currentId) {
  try {
    const res = await api.meeting.play(currentId)
    if (currentId !== meetingId.value) return
    resetAudioRetry()
    audioDuration.value = 0
    audioUrl.value = res.play_url || ''
  } catch (e) {
    if (currentId !== meetingId.value) return
    audioUrl.value = ''
    console.error('获取音频播放地址失败', e)
  }
}

function handleSeekAudio(seg) {
  const player = audioPlayerRef.value
  const target = Math.max(0, toSeconds(seg.start))
  if (!player || player.seekAndPlay(target) === false) {
    ElMessage.warning('暂无可播放音频')
  }
}

async function handleCleanupAudio() {
  if (!canEdit.value) return
  try {
    await ElMessageBox.confirm(
      '确定清理原始音频吗？音频将被永久删除且无法恢复，转写全文和会议纪要将完整保留。',
      '清理原音频',
      {
        type: 'warning',
        confirmButtonText: '确定清理',
        cancelButtonText: '取消',
      }
    )
  } catch {
    return
  }
  cleaningAudio.value = true
  try {
    const res = await api.meeting.deleteAudio(meetingId.value)
    audioPlayerRef.value?.pause?.()
    audioUrl.value = ''
    if (meeting.value) {
      meeting.value = { ...meeting.value, has_audio: false, oss_object_key: null, file_size: 0 }
    }
    const freed = Number(res?.freed_bytes) || 0
    ElMessage.success(freed > 0 ? `已清理原音频，释放 ${formatBytes(freed)}` : '已清理原音频')
    await loadData()
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('清理失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    cleaningAudio.value = false
  }
}

function formatBytes(bytes) {
  const n = Number(bytes) || 0
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(2)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

// ---- 子组件回传：转写/纪要/说话人/分享 ----
function handleTranscriptSaved(payload = {}) {
  const text = payload.transcript ?? ''
  transcript.value = text
  if (payload.meeting && typeof payload.meeting === 'object') {
    meeting.value = payload.meeting
  } else if (meeting.value) {
    meeting.value = { ...meeting.value, transcript_markdown: text }
  }
}

function handleMinutesUpdated(payload = {}) {
  if (payload.meeting && typeof payload.meeting === 'object') {
    meeting.value = payload.meeting
  } else if (meeting.value) {
    meeting.value = { ...meeting.value, meeting_minutes: payload.minutes ?? '' }
  }
}

function handleUpdateSpeaker({ index, name, title } = {}) {
  if (!canEdit.value) return
  const idx = Number(index)
  if (!Number.isFinite(idx) || idx < 0) return
  while (form.speaker_names.length <= idx) form.speaker_names.push('')
  while (form.speaker_titles.length <= idx) form.speaker_titles.push('')
  form.speaker_names[idx] = String(name || '').trim()
  form.speaker_titles[idx] = String(title || '').trim()
}

function openShareDialog() {
  if (!canEdit.value) return
  shareDialogVisible.value = true
}

// ---- 任务、表单与数据加载 ----
async function handleExtractInfo() {
  if (!canEdit.value || !transcript.value) return
  extractingInfo.value = true
  try {
    const res = await api.meeting.extractInfo(meetingId.value)
    const payload = res && typeof res === 'object'
      ? (res.data && typeof res.data === 'object' ? res.data : res)
      : {}

    let applied = 0
    const applyTextField = (key) => {
      const value = payload[key]
      if (typeof value === 'string' && value.trim()) {
        form[key] = value.trim()
        applied += 1
      }
    }
    applyTextField('meeting_topic')
    applyTextField('meeting_agenda')
    applyTextField('meeting_address')

    const speakerNames = Array.isArray(payload.speaker_names) ? payload.speaker_names : []
    const speakerTitles = Array.isArray(payload.speaker_titles) ? payload.speaker_titles : []
    const speakerCount = Math.max(
      Number(meeting.value?.speaker_cnt) || 0,
      speakerNames.length,
      speakerTitles.length
    )
    while (form.speaker_names.length < speakerCount) form.speaker_names.push('')
    while (form.speaker_titles.length < speakerCount) form.speaker_titles.push('')
    for (let i = 0; i < speakerCount; i += 1) {
      const name = speakerNames[i]
      const title = speakerTitles[i]
      if (typeof name === 'string' && name.trim()) {
        form.speaker_names[i] = name.trim()
        applied += 1
      }
      if (typeof title === 'string' && title.trim()) {
        form.speaker_titles[i] = title.trim()
        applied += 1
      }
    }

    if (applied > 0) {
      ElMessage.success('AI 智能提取完成，已预填会议信息，请核对后生成纪要')
    } else {
      ElMessage.info('未提取到有效信息，请手动填写')
    }
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('智能提取失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    extractingInfo.value = false
  }
}

async function handleCancelTask() {
  if (!canEdit.value) return
  try {
    await ElMessageBox.confirm(
      '确定取消当前正在处理的任务吗？取消后可以重新提交。',
      '取消任务',
      {
        type: 'warning',
        confirmButtonText: '确定取消',
        cancelButtonText: '继续等待',
      }
    )
  } catch {
    return
  }
  cancelling.value = true
  try {
    const res = await api.meeting.cancelTask(meetingId.value)
    stopTaskPolling()
    task.value = null
    ElMessage.success(
      res?.cancelled_count > 0
        ? `已取消 ${res.cancelled_count} 个任务`
        : '任务已取消'
    )
    await loadData()
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('取消失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    cancelling.value = false
  }
}

function resetForm() {
  form.meeting_time = ''
  form.meeting_topic = ''
  form.meeting_agenda = ''
  form.meeting_address = ''
  form.speaker_names = []
  form.speaker_titles = []
  form.template_key = ''
}

async function loadData() {
  const currentId = meetingId.value
  loading.value = true
  try {
    const m = await api.meeting.get(currentId)
    if (currentId !== meetingId.value) return
    meeting.value = m

    // 无条件同步，避免路由切换后残留上一场会议的数据
    form.meeting_time = m.meeting_time || ''
    form.meeting_topic = m.meeting_topic || ''
    form.meeting_agenda = m.meeting_agenda || ''
    form.meeting_address = m.meeting_address || ''
    const cnt = Number(m.speaker_cnt) || 0
    const names = Array.isArray(m.speaker_names) ? m.speaker_names : []
    const titles = Array.isArray(m.speaker_titles) ? m.speaker_titles : []
    form.speaker_names = Array.from({ length: cnt }, (_, i) => names[i] || '')
    form.speaker_titles = Array.from({ length: cnt }, (_, i) => titles[i] || '')
    form.template_key = m.template_key || Object.keys(templates.value)[0] || ''

    // 加载音频播放地址（短效票据代理 URL）
    if (m.has_audio) {
      await loadPlayUrl(currentId)
    } else {
      audioUrl.value = ''
    }

    // 拉取转写
    try {
      const tr = await api.transcript.get(currentId, { silent: true })
      if (currentId !== meetingId.value) return
      transcript.value = tr.transcript_markdown || ''
      segments.value = normalizeSegments(tr.segments)
    } catch (e) {
      if (currentId === meetingId.value) {
        transcript.value = ''
        segments.value = []
      }
      console.error('加载转写失败', e)
    }

    // 始终查询最新任务：如果仍在排队/执行/重试，按任务类型恢复轮询（含生成纪要）
    try {
      const t = await api.meeting.getTask(currentId, { silent: true })
      if (currentId !== meetingId.value) return
      task.value = t && t.status !== 'none' ? t : null
      if (t && ['pending', 'running', 'retry'].includes(t.status)) {
        const purpose = t.type === 'transcribe' ? 'transcribe' : 'minutes'
        if (purpose === 'minutes') activeTab.value = 'minutes'
        startTaskPolling(purpose)
      }
    } catch (e) {
      if (currentId === meetingId.value) task.value = null
      console.error('加载任务状态失败', e)
    }
  } catch (e) {
    if (currentId !== meetingId.value) return
    console.error('加载会议失败', e)
    if (!e?._mcToastShown) ElMessage.error('会议不存在或加载失败')
  } finally {
    if (currentId === meetingId.value) loading.value = false
  }
}

async function loadTemplates() {
  try {
    const res = await api.settings.getTemplates()
    templates.value = res.templates || {}
    if (!form.template_key) {
      const keys = Object.keys(templates.value)
      if (keys.length) form.template_key = keys[0]
    }
  } catch (e) {
    console.error('加载模板失败', e)
  }
}

async function handleGenerate() {
  if (!canEdit.value || generating.value || hasActiveTask.value) return
  if (!canGenerate.value) {
    ElMessage.warning('请填写会议时间、主题并选择模板')
    return
  }
  generating.value = true
  try {
    const speakerCount = Number(meeting.value?.speaker_cnt) || 0
    // 规范化为长度为 speaker_cnt 的致密字符串数组，绝不发送 undefined / null
    const speaker_names = Array.from(
      { length: speakerCount },
      (_, i) => form.speaker_names[i] || ''
    )
    const speaker_titles = Array.from(
      { length: speakerCount },
      (_, i) => form.speaker_titles[i] || ''
    )
    await api.meeting.generateMinutes(meetingId.value, {
      meeting_time: form.meeting_time,
      meeting_topic: form.meeting_topic,
      meeting_agenda: form.meeting_agenda,
      meeting_address: form.meeting_address,
      speaker_names,
      speaker_titles,
      template_key: form.template_key,
    })
    task.value = { type: 'minutes', status: 'pending', progress: 0, progress_text: '等待执行', attempts: 0 }
    ElMessage.info('已入队，开始生成会议纪要...')
    activeTab.value = 'minutes'
    startTaskPolling()
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('入队失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    generating.value = false
  }
}

async function handleRetryTranscribe() {
  if (!canEdit.value || retrying.value || hasActiveTask.value) return
  retrying.value = true
  try {
    // 复用已上传的音频重新入队「转写」任务（不是生成纪要）
    if (meeting.value?.has_audio === false) {
      ElMessage.error('音频文件已丢失，请重新上传')
      return
    }
    await api.meeting.retranscribe(meetingId.value)
    task.value = { type: 'transcribe', status: 'pending', progress: 0, progress_text: '等待执行', attempts: 0 }
    meeting.value = { ...meeting.value, status: 'uploaded', error_message: null, error_code: null }
    ElMessage.success('已重新提交转写')
    activeTab.value = 'transcript'
    startTaskPolling('transcribe')
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('重试失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    retrying.value = false
  }
}

async function handleDownload() {
  try {
    const blob = await api.meeting.exportDocx(meetingId.value)
    const baseName = (meeting.value.file_name || 'meeting').replace(/\.[^.]+$/, '')
    downloadFile(blob, `会议纪要_${baseName}.docx`)
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('下载失败：' + (e?.response?.data?.detail || e.message))
    }
  }
}

// ---- 任务轮询（2s 递归 setTimeout） ----
let taskPollTimer = null
let taskPollToken = 0

function startTaskPolling(purpose = 'minutes') {
  stopTaskPolling()
  const token = ++taskPollToken
  const currentId = meetingId.value
  let ticks = 0
  // 转写最长等 30 分钟（与后端 ASR 超时一致），纪要 15 分钟
  const maxMinutes = purpose === 'transcribe' ? 30 : 15
  const MAX_TICKS = maxMinutes * 30  // 2s 一次

  const tick = async () => {
    if (token !== taskPollToken) return
    taskPollTimer = null
    ticks++
    let finished = false
    try {
      const [t, m] = await Promise.all([
        api.meeting.getTask(currentId, { silent: true }).catch(() => null),
        api.meeting.get(currentId, { silent: true }),
      ])
      if (token !== taskPollToken) return
      task.value = t
      meeting.value = m
      // 任务完成（成功或失败）→ 停轮询
      if (t && (t.status === 'success' || t.status === 'failed')) {
        finished = true
        stopTaskPolling()
        if (t.status === 'success') {
          if (purpose === 'transcribe') {
            ElMessage.success('转写完成！')
            activeTab.value = 'transcript'
          } else {
            ElMessage.success('会议纪要生成完成！')
            activeTab.value = 'minutes'
          }
        } else {
          const label = purpose === 'transcribe' ? '转写失败' : '生成失败'
          ElMessage.error(label + '：' + (t.error_message || ''))
        }
        // 重新拉一次完整数据
        loadData()
        return
      }
    } catch (e) {
      console.error('task poll error', e)
    }
    if (finished || token !== taskPollToken) return
    if (ticks >= MAX_TICKS) {
      stopTaskPolling()
      ElMessage.warning('处理超时，请稍后查看')
      return
    }
    // 当前请求 settle 后再安排下一次，避免请求堆叠/泄漏
    taskPollTimer = setTimeout(tick, 2000)
  }

  taskPollTimer = setTimeout(tick, 2000)
}

function stopTaskPolling() {
  taskPollToken++
  if (taskPollTimer !== null) {
    clearTimeout(taskPollTimer)
    taskPollTimer = null
  }
}

watch(meetingId, () => {
  stopTaskPolling()
  resetForm()
  transcript.value = ''
  segments.value = []
  audioUrl.value = ''
  audioDuration.value = 0
  currentTime.value = 0
  resetAudioRetry()
  autoFollow.value = true
  task.value = null
  meeting.value = null
  shareDialogVisible.value = false
  activeTab.value = 'transcript'
  loadData()
})

onMounted(() => {
  loadData()
  loadTemplates()
  // 如果一进来就处于转写中，自动启动轮询
  // （先拉一次状态由 loadData 完成）
})

onBeforeUnmount(() => {
  stopTaskPolling()
})
</script>
