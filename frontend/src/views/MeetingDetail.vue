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

      <!-- 顶部音频播放器 -->
      <div v-if="meeting.has_audio && audioUrl" class="audio-player">
        <div class="audio-player-head">
          <el-icon><Volume2 /></el-icon>
          <span class="audio-player-title">会议录音播放</span>
          <span class="audio-player-file">{{ meeting.file_name }}</span>
          <div class="audio-player-controls">
            <label class="follow-switch">
              <span>自动跟随</span>
              <el-switch v-model="autoFollow" size="small" />
            </label>
            <el-button-group class="speed-group" size="small">
              <el-button
                v-for="item in playbackRates"
                :key="item.value"
                :type="playbackRate === item.value ? 'primary' : ''"
                @click="setPlaybackRate(item.value)"
              >
                {{ item.label }}
              </el-button>
            </el-button-group>
          </div>
        </div>
        <audio
          ref="audioRef"
          :src="audioUrl"
          controls
          preload="metadata"
          style="width:100%"
          @timeupdate="handleAudioTimeUpdate"
          @error="handleAudioError"
          @loadedmetadata="handleAudioLoadedMetadata"
        />
      </div>

      <!-- 清理原音频（转写/纪要存在时提供，释放 MinIO 存储） -->
      <div
        v-if="canEdit && meeting.has_audio && (transcript || meeting.meeting_minutes)"
        class="audio-cleanup-row"
      >
        <el-button
          type="warning"
          plain
          size="small"
          :loading="cleaningAudio"
          @click="handleCleanupAudio"
        >
          <el-icon><Trash2 /></el-icon>
          清理原音频
        </el-button>
        <span class="audio-cleanup-tip">清理后转写全文和会议纪要将保留，仅删除音频文件</span>
      </div>

      <!-- 转写/纪要失败提示 + 重试按钮 -->
      <el-alert
        v-if="meeting.status === 'failed' || meeting.status === 'transcribe_failed'"
        :title="meeting.error_message || '处理失败'"
        type="error"
        show-icon
        :closable="false"
        class="error-alert"
      >
        <template #default>
          <div v-if="canEdit" style="margin-top: 8px;">
            <el-button size="small" type="primary" :loading="retrying" @click="handleRetryTranscribe">
              重新转写
            </el-button>
          </div>
        </template>
      </el-alert>

      <!-- 纪要任务失败持久提示 + 快捷重试 -->
      <el-alert
        v-if="task && task.type === 'minutes' && task.status === 'failed' && task.error_message !== '用户已取消' && meeting.status !== 'failed' && meeting.status !== 'transcribe_failed'"
        :title="`会议纪要生成失败：${task.error_message || '请稍后重试'}`"
        type="error"
        show-icon
        :closable="false"
        class="error-alert"
      >
        <template #default>
          <div v-if="canEdit" style="margin-top: 8px;">
            <el-button
              size="small"
              type="primary"
              :disabled="!canGenerate || hasActiveTask"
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
              <div class="content-toolbar">
                <div class="toolbar-left">
                  <el-button-group v-if="!editingTranscript && segments.length" size="small">
                    <el-button
                      :type="transcriptView === 'dialogue' ? 'primary' : ''"
                      @click="transcriptView = 'dialogue'"
                    >
                      对话段落
                    </el-button>
                    <el-button
                      :type="transcriptView === 'markdown' ? 'primary' : ''"
                      @click="transcriptView = 'markdown'"
                    >
                      Markdown 全文
                    </el-button>
                  </el-button-group>
                  <div v-if="transcript && !editingTranscript" class="search-bar">
                    <el-input
                      v-model="searchKeyword"
                      size="small"
                      clearable
                      placeholder="搜索转写全文"
                      class="search-input"
                    >
                      <template #prefix>
                        <el-icon><Search /></el-icon>
                      </template>
                    </el-input>
                    <span v-if="normalizedSearchKeyword" class="search-count">
                      {{ searchCounterText }}
                    </span>
                    <el-button-group size="small">
                      <el-button
                        :disabled="!searchTotal"
                        title="上一条"
                        @click="goPrevSearchHit"
                      >
                        <el-icon><ChevronLeft /></el-icon>
                      </el-button>
                      <el-button
                        :disabled="!searchTotal"
                        title="下一条"
                        @click="goNextSearchHit"
                      >
                        <el-icon><ChevronRight /></el-icon>
                      </el-button>
                    </el-button-group>
                  </div>
                </div>
                <div class="toolbar-right" v-if="canEdit">
                  <template v-if="!editingTranscript">
                    <el-button size="small" @click="startEditTranscript">编辑</el-button>
                  </template>
                  <template v-else>
                    <el-button
                      size="small"
                      type="primary"
                      :loading="savingTranscript"
                      @click="saveTranscript"
                    >
                      保存
                    </el-button>
                    <el-button size="small" @click="cancelEditTranscript">取消</el-button>
                  </template>
                </div>
              </div>
              <div ref="transcriptContentRef" class="content-area">
                <template v-if="editingTranscript">
                  <el-input
                    v-model="transcriptDraft"
                    type="textarea"
                    :rows="18"
                    placeholder="编辑转写全文（支持 Markdown）"
                  />
                </template>
                <template v-else>
                  <div
                    v-if="segments.length && transcriptView === 'dialogue'"
                    class="segment-list"
                  >
                    <div
                      v-for="(seg, idx) in segments"
                      :key="idx"
                      class="segment-item"
                      :class="{ 'is-active': activeSegmentIdx === idx }"
                      :data-segment-index="idx"
                    >
                      <div class="segment-meta">
                        <button
                          v-if="canEdit && speakerIndexFor(seg.speaker) !== null"
                          type="button"
                          class="segment-speaker segment-speaker-btn"
                          title="点击编辑说话人姓名与职称"
                          @click="openSpeakerDialog(speakerIndexFor(seg.speaker))"
                        >
                          {{ speakerDisplay(seg.speaker, idx) }}
                        </button>
                        <span v-else class="segment-speaker">
                          {{ speakerDisplay(seg.speaker, idx) }}
                        </span>
                        <button
                          v-if="hasTimestamp(seg)"
                          type="button"
                          class="segment-time"
                          @click="seekToSegment(seg)"
                        >
                          {{ formatSegmentTime(seg.start) }} - {{ formatSegmentTime(seg.end) }}
                        </button>
                      </div>
                      <div class="segment-text" v-html="renderSegmentText(seg, idx)"></div>
                    </div>
                  </div>
                  <div
                    v-else-if="transcript"
                    class="markdown-content"
                    v-html="usingMarkdownView ? markdownSearchResult.html : renderedTranscript"
                  />
                  <el-empty
                    v-else-if="meeting.status === 'uploaded' && !hasActiveTask"
                    description="尚未开始转写"
                  >
                    <el-button
                      v-if="canEdit"
                      size="small"
                      type="primary"
                      :loading="retrying"
                      @click="handleRetryTranscribe"
                    >
                      开始转写
                    </el-button>
                  </el-empty>
                  <el-empty
                    v-else-if="meeting.status === 'transcribing' || (meeting.status === 'uploaded' && hasActiveTask)"
                    description="正在转写中..."
                  />
                  <el-empty v-else description="暂无转写内容" />
                </template>
              </div>
            </el-tab-pane>
            <el-tab-pane label="会议纪要" name="minutes">
              <div class="content-toolbar">
                <div class="toolbar-left">
                  <el-button
                    size="small"
                    :disabled="!meeting.meeting_minutes"
                    @click="handleCopyMinutesMarkdown"
                  >
                    <el-icon><Copy /></el-icon>
                    复制 Markdown
                  </el-button>
                  <el-button
                    size="small"
                    :disabled="!meeting.meeting_minutes"
                    @click="handleCopyMinutesPlain"
                  >
                    <el-icon><Copy /></el-icon>
                    复制纯文本
                  </el-button>
                  <el-button size="small" @click="openHistoryDrawer">
                    <el-icon><History /></el-icon>
                    历史版本
                  </el-button>
                </div>
                <div class="toolbar-right" v-if="canEdit">
                  <template v-if="!editingMinutes">
                    <el-button size="small" @click="startEditMinutes">编辑</el-button>
                  </template>
                  <template v-else>
                    <el-button
                      size="small"
                      type="primary"
                      :loading="savingMinutes"
                      @click="saveMinutes"
                    >
                      保存
                    </el-button>
                    <el-button size="small" @click="cancelEditMinutes">取消</el-button>
                  </template>
                </div>
              </div>
              <div class="content-area">
                <el-input
                  v-if="editingMinutes"
                  v-model="minutesDraft"
                  type="textarea"
                  :rows="18"
                  placeholder="编辑会议纪要（支持 Markdown）"
                />
                <div v-else-if="meeting.meeting_minutes" class="markdown-content" v-html="renderedMinutes" />
                <el-empty
                  v-else
                  :description="canEdit ? '尚未生成会议纪要，请在右侧填写信息并点击生成' : '尚未生成会议纪要'"
                />
              </div>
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
                :disabled="!canGenerate || hasActiveTask"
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

    <!-- 纪要历史版本抽屉 -->
    <el-drawer
      v-model="historyDrawerVisible"
      title="纪要历史版本"
      size="520px"
      destroy-on-close
    >
      <div v-loading="historyLoading" class="history-drawer-body">
        <el-empty
          v-if="!historyLoading && !historyItems.length"
          description="暂无历史版本"
        />
        <div v-for="item in historyItems" :key="item.id" class="history-item">
          <div class="history-item-head">
            <div class="history-version-row">
              <span class="history-version">v{{ item.version_no }}</span>
              <el-tag size="small" :type="historySourceTagType(item.source)">
                {{ historySourceLabel(item.source) }}
              </el-tag>
              <span class="history-time">{{ formatDate(item.created_at) }}</span>
            </div>
            <div class="history-template">模板：{{ item.template_key || '—' }}</div>
          </div>
          <div
            v-if="expandedHistory[item.id]"
            class="history-content markdown-content"
            v-html="renderMarkdown(item.content)"
          />
          <div v-else class="history-preview">
            {{ item.preview || '（空）' }}{{ (item.content || '').length > (item.preview || '').length ? '…' : '' }}
          </div>
          <div class="history-actions">
            <el-button
              size="small"
              link
              type="primary"
              @click="toggleHistoryExpand(item)"
            >
              {{ expandedHistory[item.id] ? '收起全文' : '展开全文' }}
            </el-button>
            <el-button
              v-if="canEdit"
              size="small"
              type="primary"
              plain
              :loading="restoringHistoryId === item.id"
              @click="handleRestoreHistory(item)"
            >
              <el-icon><RotateCcw /></el-icon>
              恢复此版本
            </el-button>
          </div>
        </div>
      </div>
    </el-drawer>

    <!-- 说话人姓名/职称编辑弹窗 -->
    <el-dialog
      v-model="speakerDialogVisible"
      title="编辑说话人"
      width="360px"
      append-to-body
    >
      <el-form label-position="top" size="default" @submit.prevent>
        <el-form-item label="姓名">
          <el-input
            v-model="speakerEdit.name"
            placeholder="请输入姓名"
            @keyup.enter="confirmSpeakerEdit"
          />
        </el-form-item>
        <el-form-item label="职称">
          <el-input
            v-model="speakerEdit.title"
            placeholder="请输入职称"
            @keyup.enter="confirmSpeakerEdit"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="speakerDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="confirmSpeakerEdit">确定</el-button>
      </template>
    </el-dialog>

    <!-- 分享会议弹窗 -->
    <el-dialog
      v-model="shareDialogVisible"
      title="分享会议"
      width="580px"
      :close-on-click-modal="false"
    >
      <div v-loading="shareLoading" class="share-dialog-body">
        <div class="share-section">
          <div class="share-section-title">添加同事</div>
          <div class="share-add-row">
            <el-select
              v-model="shareSelectedLoginids"
              multiple
              filterable
              remote
              :remote-method="handleShareCandidateSearch"
              :loading="shareCandidateLoading"
              placeholder="搜索姓名 / 账号 / 部门"
              style="flex: 1;"
            >
              <el-option
                v-for="user in shareCandidateOptions"
                :key="user.loginid"
                :label="shareCandidateLabel(user)"
                :value="user.loginid"
                :disabled="isAlreadyShared(user.loginid)"
              />
            </el-select>
            <el-button
              type="primary"
              :loading="addingShares"
              :disabled="!shareSelectedLoginids.length"
              @click="handleAddShares"
            >
              添加分享
            </el-button>
          </div>
        </div>
        <div class="share-section">
          <div class="share-section-title">已分享同事（{{ shareItems.length }}）</div>
          <el-empty
            v-if="!shareItems.length"
            description="暂未分享给其他同事"
            :image-size="60"
          />
          <div v-for="share in shareItems" :key="share.loginid" class="share-item">
            <div class="share-item-info">
              <div class="share-item-name">
                {{ share.name || share.loginid }}
                <span class="share-item-loginid">{{ share.loginid }}</span>
              </div>
              <div class="share-item-dept">{{ share.department || '—' }}</div>
            </div>
            <el-button
              size="small"
              link
              type="danger"
              :loading="removingShareLoginid === share.loginid"
              @click="handleRemoveShare(share)"
            >
              移除
            </el-button>
          </div>
        </div>
      </div>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import {
  Sparkles,
  Download,
  Trash2,
  Volume2,
  Share2,
  History,
  Copy,
  Search,
  ChevronLeft,
  ChevronRight,
  RotateCcw,
} from 'lucide-vue-next'
import { ElMessage, ElMessageBox } from 'element-plus'
import { formatDate } from '@/utils/timezone'
import { renderMarkdown } from '@/utils/markdown'
import { downloadFile } from '@/utils/docx'
import { copyText } from '@/utils/clipboard'
import { markdownToPlainText } from '@/utils/text'
import {
  escapeHtml,
  findMatches,
  highlightPlainText,
  highlightRenderedHtml,
  normalizeKeyword,
} from '@/utils/search'
import { getUserInfo } from '@/utils/auth'
import api from '@/api'

const route = useRoute()
const meetingId = computed(() => Number(route.params.id))

// 管理员能看到归属人，普通用户只看到自己的会议
const isAdmin = computed(() => !!getUserInfo()?.is_admin)

const loading = ref(false)
const meeting = ref(null)
// 只读分享用户接口返回 can_edit=false；缺省值保持可编辑以兼容旧响应
const canEdit = computed(() => meeting.value?.can_edit !== false)
const transcript = ref('')
const templates = ref({})
const activeTab = ref('transcript')
const generating = ref(false)
const task = ref(null)
const retrying = ref(false)
const cancelling = ref(false)
const cleaningAudio = ref(false)

const audioRef = ref(null)
const audioUrl = ref('')
const audioDuration = ref(0)
const segments = ref([])
const transcriptView = ref('dialogue')
const editingTranscript = ref(false)
const transcriptDraft = ref('')
const savingTranscript = ref(false)
const editingMinutes = ref(false)
const minutesDraft = ref('')
const savingMinutes = ref(false)

// 播放跟读
const autoFollow = ref(true)
const activeSegmentIdx = ref(-1)
const playbackRate = ref(1)
const playbackRates = [
  { value: 1, label: '1x' },
  { value: 1.25, label: '1.25x' },
  { value: 1.5, label: '1.5x' },
  { value: 2, label: '2x' },
]
const transcriptContentRef = ref(null)

// 转写关键词搜索
const searchKeyword = ref('')
const searchCurrentIndex = ref(0)
const normalizedSearchKeyword = computed(() => normalizeKeyword(searchKeyword.value))
const usingMarkdownView = computed(
  () => transcriptView.value === 'markdown' || !segments.value.length
)

// 纪要历史版本
const historyDrawerVisible = ref(false)
const historyLoading = ref(false)
const historyItems = ref([])
const expandedHistory = reactive({})
const restoringHistoryId = ref(null)

// 说话人编辑
const speakerDialogVisible = ref(false)
const speakerEdit = reactive({ index: 0, name: '', title: '' })

// AI 智能提取
const extractingInfo = ref(false)

// 分享弹窗
const shareDialogVisible = ref(false)
const shareLoading = ref(false)
const shareCandidateLoading = ref(false)
const shareCandidates = ref([])
const shareCandidateCache = reactive({})
const shareSelectedLoginids = ref([])
const shareItems = ref([])
const addingShares = ref(false)
const removingShareLoginid = ref(null)

const form = reactive({
  meeting_time: '',
  meeting_topic: '',
  meeting_agenda: '',
  meeting_address: '',
  speaker_names: [],
  speaker_titles: [],
  template_key: '',
})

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

const renderedTranscript = computed(() =>
  transcript.value ? renderMarkdown(transcript.value) : ''
)
const renderedMinutes = computed(() =>
  meeting.value?.meeting_minutes ? renderMarkdown(meeting.value.meeting_minutes) : ''
)
const renderedCombined = computed(() => {
  const m = meeting.value
  if (!m) return ''
  const parts = []
  if (m.meeting_minutes) parts.push(`# 会议纪要\n\n${m.meeting_minutes}`)
  if (transcript.value) parts.push(`# 转写全文\n\n${transcript.value}`)
  return parts.length ? renderMarkdown(parts.join('\n\n---\n\n')) : ''
})

const dialogueSearch = computed(() => {
  const keyword = normalizedSearchKeyword.value
  let total = 0
  const perSegment = segments.value.map((seg) => {
    const matches = keyword ? findMatches(seg.text, keyword) : []
    const startIndex = total
    total += matches.length
    return { matches, startIndex }
  })
  return { perSegment, total }
})

const markdownSearchResult = computed(() => {
  if (!transcript.value) return { html: '', total: 0 }
  if (!normalizedSearchKeyword.value) {
    return { html: renderedTranscript.value, total: 0 }
  }
  const result = highlightRenderedHtml(
    renderedTranscript.value,
    normalizedSearchKeyword.value,
    searchCurrentIndex.value
  )
  return { html: result.html, total: result.count }
})

const searchTotal = computed(() => (
  usingMarkdownView.value
    ? markdownSearchResult.value.total
    : dialogueSearch.value.total
))

const searchCounterText = computed(() => {
  const total = searchTotal.value
  if (!total) return '0 / 0'
  const current = Math.min(Math.max(searchCurrentIndex.value, 0), total - 1)
  return `${current + 1} / ${total}`
})

watch([searchKeyword, usingMarkdownView], () => {
  searchCurrentIndex.value = 0
})

watch(searchTotal, (total) => {
  if (searchCurrentIndex.value >= total) searchCurrentIndex.value = 0
})

const shareCandidateOptions = computed(() => {
  const map = new Map()
  shareCandidates.value.forEach((user) => {
    if (user?.loginid) map.set(user.loginid, user)
  })
  shareSelectedLoginids.value.forEach((loginid) => {
    if (!map.has(loginid) && shareCandidateCache[loginid]) {
      map.set(loginid, shareCandidateCache[loginid])
    }
  })
  return Array.from(map.values())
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

  const duration = Number(audioDuration.value || audioRef.value?.duration)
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

function formatSegmentTime(value) {
  const total = Math.max(0, Math.floor(toSeconds(value)))
  const minutes = Math.floor(total / 60)
  const seconds = total % 60
  return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`
}

function hasTimestamp(seg) {
  return seg.start !== null && seg.start !== undefined && Number.isFinite(Number(seg.start))
}

function parseSpeakerIndex(speaker) {
  if (speaker === null || speaker === undefined) return null
  const text = String(speaker).trim()
  if (/^\d+$/.test(text)) return Number(text)
  const match = text.match(/(\d+)\s*$/) || text.match(/^(\d+)/)
  return match ? Number(match[1]) : null
}

// 实时跟随右侧表单的说话人姓名 / 职称
function speakerDisplay(speaker, fallbackIndex = 0) {
  const idx = parseSpeakerIndex(speaker)
  const raw = speaker === null || speaker === undefined ? '' : String(speaker).trim()
  if (idx !== null) {
    const name = (form.speaker_names[idx] || '').trim()
    const title = (form.speaker_titles[idx] || '').trim()
    if (name || title) {
      if (name && title) return `${name}（${title}）`
      return name || title
    }
    // 纯数字 speaker（如 "0" / "1"）格式化为「说话人0」，不直接裸露数字
    if (/^\d+$/.test(raw)) return `说话人${idx}`
    return raw || `说话人${idx}`
  }
  return raw || `说话人${fallbackIndex}`
}

function speakerIndexFor(speaker) {
  return parseSpeakerIndex(speaker)
}

function openSpeakerDialog(idx) {
  if (!canEdit.value || idx === null || idx === undefined) return
  const speakerIdx = Number(idx)
  if (!Number.isFinite(speakerIdx) || speakerIdx < 0) return
  speakerEdit.index = speakerIdx
  speakerEdit.name = form.speaker_names[speakerIdx] || ''
  speakerEdit.title = form.speaker_titles[speakerIdx] || ''
  speakerDialogVisible.value = true
}

function confirmSpeakerEdit() {
  if (!canEdit.value) {
    speakerDialogVisible.value = false
    return
  }
  const idx = speakerEdit.index
  const name = String(speakerEdit.name || '').trim()
  const title = String(speakerEdit.title || '').trim()
  while (form.speaker_names.length <= idx) form.speaker_names.push('')
  while (form.speaker_titles.length <= idx) form.speaker_titles.push('')
  form.speaker_names[idx] = name
  form.speaker_titles[idx] = title
  speakerDialogVisible.value = false
  ElMessage.success('说话人信息已更新')
}

function renderSegmentText(seg, idx) {
  const raw = seg?.text ?? ''
  const keyword = normalizedSearchKeyword.value
  if (!keyword) return escapeHtml(raw)
  const info = dialogueSearch.value.perSegment[idx]
  if (!info) return escapeHtml(raw)
  return highlightPlainText(raw, keyword, {
    currentIndex: searchCurrentIndex.value,
    startIndex: info.startIndex,
  }).html
}

function currentHitSegmentIndex() {
  const current = searchCurrentIndex.value
  return dialogueSearch.value.perSegment.findIndex(
    (entry) =>
      entry.matches.length > 0 &&
      current >= entry.startIndex &&
      current < entry.startIndex + entry.matches.length
  )
}

async function scrollCurrentSearchHit() {
  await nextTick()
  const container = transcriptContentRef.value
  if (!container) return
  if (usingMarkdownView.value) {
    const target = container.querySelector('.markdown-content .search-hit.is-current')
    target?.scrollIntoView?.({ block: 'center', behavior: 'smooth' })
    return
  }
  const segIdx = currentHitSegmentIndex()
  if (segIdx < 0) return
  const segmentEl = container.querySelector(`[data-segment-index="${segIdx}"]`)
  const target = segmentEl?.querySelector('.search-hit.is-current') || segmentEl
  target?.scrollIntoView?.({ block: 'center', behavior: 'smooth' })
}

function goNextSearchHit() {
  const total = searchTotal.value
  if (!total) return
  searchCurrentIndex.value = (searchCurrentIndex.value + 1) % total
  scrollCurrentSearchHit()
}

function goPrevSearchHit() {
  const total = searchTotal.value
  if (!total) return
  searchCurrentIndex.value = (searchCurrentIndex.value - 1 + total) % total
  scrollCurrentSearchHit()
}

function seekToSegment(seg) {
  const audio = audioRef.value
  if (!audio) {
    ElMessage.warning('暂无可播放音频')
    return
  }
  const target = Math.max(0, toSeconds(seg.start))
  try {
    audio.currentTime = target
  } catch (e) {
    console.error('设置播放位置失败', e)
  }
  const playPromise = audio.play?.()
  if (playPromise && typeof playPromise.catch === 'function') {
    playPromise.catch(() => {})
  }
}

function findActiveSegmentIndex(time) {
  const list = segments.value || []
  for (let i = 0; i < list.length; i += 1) {
    const seg = list[i]
    if (!hasTimestamp(seg)) continue
    const start = toSeconds(seg.start)
    let end = null
    if (seg.end !== null && seg.end !== undefined && Number.isFinite(Number(seg.end))) {
      end = toSeconds(seg.end)
    } else {
      const next = list.slice(i + 1).find(hasTimestamp)
      end = next ? toSeconds(next.start) : null
    }
    if (time >= start && (end === null || time < end)) return i
  }
  return -1
}

function scrollSegmentIntoView(idx) {
  if (idx < 0 || !transcriptContentRef.value) return
  const el = transcriptContentRef.value.querySelector(`[data-segment-index="${idx}"]`)
  el?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' })
}

function handleAudioTimeUpdate() {
  const audio = audioRef.value
  if (!audio) return
  const time = Number(audio.currentTime)
  if (!Number.isFinite(time)) return
  const nextIdx = findActiveSegmentIndex(time)
  if (nextIdx === activeSegmentIdx.value) return
  activeSegmentIdx.value = nextIdx
  if (
    nextIdx >= 0 &&
    autoFollow.value &&
    !usingMarkdownView.value &&
    !editingTranscript.value
  ) {
    nextTick(() => scrollSegmentIntoView(nextIdx))
  }
}

function setPlaybackRate(rate) {
  const value = Number(rate) || 1
  playbackRate.value = value
  const audio = audioRef.value
  if (audio) {
    audio.defaultPlaybackRate = value
    audio.playbackRate = value
  }
}

watch(autoFollow, (enabled) => {
  if (
    enabled &&
    activeSegmentIdx.value >= 0 &&
    !usingMarkdownView.value &&
    !editingTranscript.value
  ) {
    nextTick(() => scrollSegmentIntoView(activeSegmentIdx.value))
  }
})

let audioRetryCount = 0
let audioResumeTime = null

function resetAudioRetry() {
  audioRetryCount = 0
  audioResumeTime = null
}

function handleAudioLoadedMetadata() {
  const audio = audioRef.value
  const duration = Number(audio?.duration)
  if (Number.isFinite(duration) && duration > 0) {
    audioDuration.value = duration
  }
  // 更换 src / 续期重载后保持用户选定的倍速
  if (audio) {
    audio.defaultPlaybackRate = playbackRate.value
    audio.playbackRate = playbackRate.value
  }
}

// 短效票据过期/音频加载出错时自动续期 1 次，并保留 currentTime 恢复播放
async function handleAudioError() {
  const currentId = meetingId.value
  const audio = audioRef.value
  const resumeTime = audioResumeTime ?? (Number.isFinite(audio?.currentTime) ? audio.currentTime : 0)
  if (audioRetryCount >= 1) return
  audioRetryCount += 1
  try {
    const res = await api.meeting.play(currentId)
    if (currentId !== meetingId.value || !res?.play_url) return
    audioResumeTime = resumeTime || 0
    audioUrl.value = res.play_url
    await nextTick()
    const el = audioRef.value
    if (!el) return
    const restore = () => {
      try {
        if (audioResumeTime > 0) el.currentTime = audioResumeTime
      } catch (e) {
        console.error('恢复播放位置失败', e)
      }
      audioResumeTime = null
      const p = el.play?.()
      if (p && typeof p.catch === 'function') p.catch(() => {})
      el.removeEventListener('loadedmetadata', restore)
    }
    if (el.readyState >= 1) restore()
    else el.addEventListener('loadedmetadata', restore)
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

function startEditTranscript() {
  if (!canEdit.value) return
  transcriptDraft.value = transcript.value || ''
  editingTranscript.value = true
}

function cancelEditTranscript() {
  editingTranscript.value = false
  transcriptDraft.value = ''
}

async function saveTranscript() {
  if (!canEdit.value) return
  savingTranscript.value = true
  try {
    const updated = await api.meeting.updateTranscript(meetingId.value, transcriptDraft.value)
    transcript.value = transcriptDraft.value
    if (updated && typeof updated === 'object') {
      meeting.value = updated
    } else if (meeting.value) {
      meeting.value = { ...meeting.value, transcript_markdown: transcriptDraft.value }
    }
    editingTranscript.value = false
    transcriptDraft.value = ''
    // 保存后切到 Markdown 视图，立即看到刚保存的内容（而不是旧的分段视图）
    transcriptView.value = 'markdown'
    ElMessage.success('转写全文已保存')
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('保存失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    savingTranscript.value = false
  }
}

function startEditMinutes() {
  if (!canEdit.value) return
  minutesDraft.value = meeting.value?.meeting_minutes || ''
  editingMinutes.value = true
}

function cancelEditMinutes() {
  editingMinutes.value = false
  minutesDraft.value = ''
}

async function saveMinutes() {
  if (!canEdit.value) return
  savingMinutes.value = true
  try {
    const updated = await api.meeting.updateMinutes(meetingId.value, minutesDraft.value)
    if (updated && typeof updated === 'object') {
      meeting.value = updated
    } else if (meeting.value) {
      meeting.value = { ...meeting.value, meeting_minutes: minutesDraft.value }
    }
    editingMinutes.value = false
    minutesDraft.value = ''
    ElMessage.success('会议纪要已保存')
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('保存失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    savingMinutes.value = false
  }
}

async function handleCopyMinutesMarkdown() {
  const minutes = meeting.value?.meeting_minutes || ''
  if (!minutes) {
    ElMessage.warning('暂无可复制的会议纪要')
    return
  }
  const ok = await copyText(minutes)
  if (ok) ElMessage.success('已复制 Markdown 格式纪要')
  else ElMessage.error('复制失败，请手动选择文本复制')
}

async function handleCopyMinutesPlain() {
  const minutes = meeting.value?.meeting_minutes || ''
  if (!minutes) {
    ElMessage.warning('暂无可复制的会议纪要')
    return
  }
  const plain = markdownToPlainText(minutes)
  if (!plain) {
    ElMessage.warning('纪要内容为空，无法复制')
    return
  }
  const ok = await copyText(plain)
  if (ok) ElMessage.success('已复制纯文本纪要')
  else ElMessage.error('复制失败，请手动选择文本复制')
}

function historySourceLabel(source) {
  const labels = {
    llm: 'AI生成',
    manual_edit: '手动编辑',
    restore: '版本恢复',
  }
  return labels[source] || source || '历史版本'
}

function historySourceTagType(source) {
  if (source === 'llm') return 'success'
  if (source === 'manual_edit') return 'warning'
  if (source === 'restore') return 'info'
  return 'info'
}

function openHistoryDrawer() {
  historyDrawerVisible.value = true
  loadMinutesHistory()
}

async function loadMinutesHistory() {
  const currentId = meetingId.value
  historyLoading.value = true
  try {
    const res = await api.meeting.minutesHistory(currentId)
    if (currentId !== meetingId.value) return
    historyItems.value = Array.isArray(res?.items) ? res.items : []
  } catch (e) {
    if (currentId === meetingId.value && !e?._mcToastShown) {
      ElMessage.error('加载历史版本失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    if (currentId === meetingId.value) historyLoading.value = false
  }
}

function toggleHistoryExpand(item) {
  expandedHistory[item.id] = !expandedHistory[item.id]
}

async function handleRestoreHistory(item) {
  if (!canEdit.value || !item?.id) return
  try {
    await ElMessageBox.confirm(
      `确定恢复到 v${item.version_no} 版本吗？当前会议纪要将自动保存为历史版本。`,
      '恢复历史版本',
      {
        type: 'warning',
        confirmButtonText: '确定恢复',
        cancelButtonText: '取消',
      }
    )
  } catch {
    return
  }
  const currentId = meetingId.value
  restoringHistoryId.value = item.id
  try {
    const updated = await api.meeting.restoreMinutes(currentId, item.id)
    if (currentId !== meetingId.value) return
    if (updated && typeof updated === 'object') {
      meeting.value = updated
    } else if (meeting.value) {
      meeting.value = { ...meeting.value, meeting_minutes: item.content || '' }
    }
    editingMinutes.value = false
    minutesDraft.value = ''
    ElMessage.success(`已恢复到 v${item.version_no} 版本`)
    await loadMinutesHistory()
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('恢复失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    if (restoringHistoryId.value === item.id) restoringHistoryId.value = null
  }
}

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

function openShareDialog() {
  if (!canEdit.value) return
  shareSelectedLoginids.value = []
  shareCandidates.value = []
  shareItems.value = []
  Object.keys(shareCandidateCache).forEach((key) => delete shareCandidateCache[key])
  shareDialogVisible.value = true
  loadShareList()
  handleShareCandidateSearch('')
}

async function loadShareList() {
  const currentId = meetingId.value
  shareLoading.value = true
  try {
    const res = await api.meeting.listShares(currentId)
    if (currentId !== meetingId.value) return
    shareItems.value = Array.isArray(res?.items) ? res.items : []
  } catch (e) {
    if (currentId === meetingId.value && !e?._mcToastShown) {
      ElMessage.error('加载分享列表失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    if (currentId === meetingId.value) shareLoading.value = false
  }
}

let shareCandidateSeq = 0

function shareCandidateLabel(user) {
  const loginid = user?.loginid || ''
  const name = user?.name || loginid
  let label = name === loginid ? loginid : `${name}（${loginid}）`
  if (user?.department) label += ` · ${user.department}`
  return label
}

async function handleShareCandidateSearch(keyword = '') {
  const seq = ++shareCandidateSeq
  shareCandidateLoading.value = true
  try {
    const trimmed = normalizeKeyword(keyword)
    const res = await api.meeting.shareCandidates(trimmed ? { keyword: trimmed } : {})
    if (seq !== shareCandidateSeq) return
    const items = Array.isArray(res?.items) ? res.items : []
    items.forEach((user) => {
      if (user?.loginid) shareCandidateCache[user.loginid] = user
    })
    shareCandidates.value = items
  } catch (e) {
    if (seq === shareCandidateSeq && !e?._mcToastShown) {
      ElMessage.error('搜索同事失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    if (seq === shareCandidateSeq) shareCandidateLoading.value = false
  }
}

function isAlreadyShared(loginid) {
  return shareItems.value.some((share) => share.loginid === loginid)
}

async function handleAddShares() {
  if (!canEdit.value) return
  const loginids = Array.from(new Set(shareSelectedLoginids.value.filter(Boolean)))
  if (!loginids.length) {
    ElMessage.warning('请先选择要分享的同事')
    return
  }
  addingShares.value = true
  try {
    const res = await api.meeting.addShares(meetingId.value, loginids)
    if (Array.isArray(res?.items)) {
      shareItems.value = res.items
    } else {
      await loadShareList()
    }
    shareSelectedLoginids.value = []
    ElMessage.success('已添加分享')
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('添加分享失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    addingShares.value = false
  }
}

async function handleRemoveShare(share) {
  if (!canEdit.value || !share?.loginid) return
  const loginid = share.loginid
  removingShareLoginid.value = loginid
  try {
    await api.meeting.removeShare(meetingId.value, loginid)
    shareItems.value = shareItems.value.filter((item) => item.loginid !== loginid)
    shareSelectedLoginids.value = shareSelectedLoginids.value.filter(
      (item) => item !== loginid
    )
    ElMessage.success('已移除分享')
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('移除分享失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    if (removingShareLoginid.value === loginid) removingShareLoginid.value = null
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
    try {
      audioRef.value?.pause?.()
    } catch { /* ignore */ }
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
    if (!canEdit.value) {
      editingTranscript.value = false
      editingMinutes.value = false
    }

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
    form.template_key = m.template_key || ''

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
  if (!canEdit.value) return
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
  if (!canEdit.value) return
  retrying.value = true
  try {
    // 复用已上传的音频重新入队「转写」任务（不是生成纪要）
    if (meeting.value?.has_audio === false) {
      ElMessage.error('音频文件已丢失，请重新上传')
      return
    }
    await api.meeting.retranscribe(meetingId.value)
    task.value = { type: 'transcribe', status: 'pending', progress: 0, progress_text: '等待执行', attempts: 0 }
    meeting.value = { ...meeting.value, status: 'uploaded', error_message: null }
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
  transcriptView.value = 'dialogue'
  audioUrl.value = ''
  audioDuration.value = 0
  resetAudioRetry()
  activeSegmentIdx.value = -1
  playbackRate.value = 1
  autoFollow.value = true
  searchKeyword.value = ''
  searchCurrentIndex.value = 0
  historyDrawerVisible.value = false
  historyItems.value = []
  Object.keys(expandedHistory).forEach((key) => delete expandedHistory[key])
  restoringHistoryId.value = null
  speakerDialogVisible.value = false
  shareDialogVisible.value = false
  shareSelectedLoginids.value = []
  shareItems.value = []
  editingTranscript.value = false
  editingMinutes.value = false
  transcriptDraft.value = ''
  minutesDraft.value = ''
  task.value = null
  meeting.value = null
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

<style scoped>
.meeting-detail-page {
  padding: 0;
}

.info-card {
  margin-bottom: 16px;
}

.task-progress {
  margin-top: 16px;
}

.task-progress-row {
  display: flex;
  align-items: center;
  gap: 12px;
}

.audio-player {
  margin-top: 16px;
  padding: 10px 12px;
  background: var(--mc-paper);
  border: 1px solid var(--mc-hairline);
  border-radius: var(--mc-radius-sm);
}

.audio-player-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  color: var(--mc-ink);
  flex-wrap: wrap;
}

.audio-player-title {
  font-family: var(--mc-font-display);
  font-weight: 700;
  font-size: 13px;
}

.audio-player-file {
  font-size: 12px;
  color: var(--mc-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex: 1;
  min-width: 100px;
}

.audio-player-controls {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-left: auto;
}

.follow-switch {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--mc-muted);
  white-space: nowrap;
}

.speed-group {
  white-space: nowrap;
}

.audio-cleanup-row {
  margin-top: 12px;
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.audio-cleanup-tip {
  font-size: 12px;
  color: var(--mc-muted);
}

.content-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}

.toolbar-left,
.toolbar-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.search-bar {
  display: flex;
  align-items: center;
  gap: 6px;
}

.search-input {
  width: 190px;
}

.search-count {
  font-size: 12px;
  color: var(--mc-muted);
  font-family: 'SF Mono', 'Consolas', monospace;
  white-space: nowrap;
}

.segment-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.segment-item {
  padding: 4px 8px 12px;
  border-bottom: 1px dashed var(--mc-hairline);
  border-left: 3px solid transparent;
  border-radius: var(--mc-radius-sm);
  transition: background-color 0.2s ease, border-color 0.2s ease;
}

.segment-item.is-active {
  background: rgba(37, 99, 235, 0.06);
  border-left-color: #2563eb;
}

.segment-item:last-child {
  border-bottom: none;
  padding-bottom: 0;
}

.segment-meta {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 6px;
}

.segment-speaker {
  font-weight: 600;
  font-size: 13px;
  color: var(--mc-ink);
}

.segment-speaker-btn {
  border: none;
  border-bottom: 1px dashed #93c5fd;
  background: transparent;
  padding: 0;
  font: inherit;
  cursor: pointer;
  color: #2563eb;
}

.segment-speaker-btn:hover {
  color: #1d4ed8;
  border-bottom-color: #1d4ed8;
}

.segment-time {
  border: 1px solid var(--mc-hairline);
  background: var(--mc-paper-deep);
  color: #2563eb;
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 12px;
  font-family: 'SF Mono', 'Consolas', monospace;
  cursor: pointer;
}

.segment-time:hover {
  border-color: #2563eb;
}

.segment-text {
  font-size: 14px;
  line-height: 1.75;
  color: var(--mc-ink);
  white-space: pre-wrap;
  word-break: break-word;
}

.segment-text :deep(.search-hit),
.markdown-content :deep(.search-hit) {
  background: #fef08a;
  color: inherit;
  padding: 0 1px;
  border-radius: 2px;
}

.segment-text :deep(.search-hit.is-current),
.markdown-content :deep(.search-hit.is-current) {
  background: #f59e0b;
  color: #fff;
  box-shadow: 0 0 0 2px rgba(245, 158, 11, 0.25);
}

.task-progress-text {
  margin-top: 6px;
  margin-bottom: 0;
  color: var(--mc-muted);
  font-size: 13px;
}

.retry-tag {
  margin-left: 8px;
  padding: 1px 6px;
  border-radius: 3px;
  background: rgba(245, 158, 11, 0.12);
  color: #b45309;
  font-size: 11px;
}

.info-header {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}

.share-btn {
  margin-left: auto;
}

.file-name {
  font-family: var(--mc-font-display);
  font-size: 18px;
  font-weight: 700;
  color: var(--mc-ink);
}

.meta-info {
  font-size: 13px;
  color: var(--mc-muted);
}

.detail-body {
  display: grid;
  grid-template-columns: 2fr 1fr;
  gap: 16px;
}

.left-pane,
.right-pane {
  min-width: 0;
}

.content-card {
  height: 100%;
}

.content-area {
  padding: 16px;
  min-height: 480px;
  max-height: 70vh;
  overflow-y: auto;
  background: var(--mc-paper);
  border-radius: var(--mc-radius-sm);
  border: 1px solid var(--mc-hairline);
}

.markdown-content {
  font-size: 14px;
  line-height: 1.8;
  color: var(--mc-ink);
}

.markdown-content :deep(h1),
.markdown-content :deep(h2),
.markdown-content :deep(h3) {
  margin-top: 16px;
  margin-bottom: 12px;
  font-family: var(--mc-font-display);
  font-weight: 700;
}

.markdown-content :deep(pre) {
  background: var(--mc-paper-deep);
  padding: 12px;
  border-radius: var(--mc-radius-sm);
  overflow-x: auto;
}

.markdown-content :deep(code) {
  background: var(--mc-paper-deep);
  padding: 2px 6px;
  border-radius: 3px;
  font-size: 13px;
}

.card-title {
  font-family: var(--mc-font-display);
  font-weight: 700;
  font-size: 15px;
  color: var(--mc-ink);
}

.card-header-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.speakers-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  width: 100%;
}

.speaker-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.speaker-label {
  font-size: 13px;
  color: var(--mc-muted);
  min-width: 56px;
}

.history-drawer-body {
  min-height: 200px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.history-item {
  border: 1px solid var(--mc-hairline);
  border-radius: var(--mc-radius-sm);
  padding: 12px;
  background: var(--mc-paper);
}

.history-item-head {
  margin-bottom: 8px;
}

.history-version-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.history-version {
  font-family: var(--mc-font-display);
  font-weight: 700;
  font-size: 15px;
  color: var(--mc-ink);
}

.history-time {
  font-size: 12px;
  color: var(--mc-muted);
}

.history-template {
  margin-top: 4px;
  font-size: 12px;
  color: var(--mc-muted);
}

.history-preview {
  font-size: 13px;
  line-height: 1.7;
  color: var(--mc-ink);
  white-space: pre-wrap;
  word-break: break-word;
  background: var(--mc-paper-deep);
  border-radius: var(--mc-radius-sm);
  padding: 8px 10px;
}

.history-content {
  font-size: 13px;
  background: var(--mc-paper-deep);
  border-radius: var(--mc-radius-sm);
  padding: 8px 10px;
  max-height: 360px;
  overflow-y: auto;
}

.history-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 8px;
}

.share-dialog-body {
  min-height: 160px;
}

.share-section + .share-section {
  margin-top: 18px;
}

.share-section-title {
  font-family: var(--mc-font-display);
  font-weight: 700;
  font-size: 14px;
  color: var(--mc-ink);
  margin-bottom: 8px;
}

.share-add-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.share-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 10px;
  border: 1px solid var(--mc-hairline);
  border-radius: var(--mc-radius-sm);
  background: var(--mc-paper);
}

.share-item + .share-item {
  margin-top: 8px;
}

.share-item-info {
  min-width: 0;
}

.share-item-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--mc-ink);
}

.share-item-loginid {
  margin-left: 6px;
  font-size: 12px;
  font-weight: 400;
  color: var(--mc-muted);
}

.share-item-dept {
  margin-top: 2px;
  font-size: 12px;
  color: var(--mc-muted);
}
</style>