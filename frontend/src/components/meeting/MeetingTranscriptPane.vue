<template>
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
        v-else-if="meeting?.status === 'uploaded' && !hasActiveTask"
        description="尚未开始转写"
      >
        <el-button
          v-if="canEdit"
          size="small"
          type="primary"
          :loading="retrying"
          :disabled="retrying || hasActiveTask"
          @click="emit('retry-transcribe')"
        >
          开始转写
        </el-button>
      </el-empty>
      <el-empty
        v-else-if="meeting?.status === 'transcribing' || (meeting?.status === 'uploaded' && hasActiveTask)"
        description="正在转写中..."
      />
      <el-empty v-else description="暂无转写内容" />
    </template>
  </div>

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
</template>

<script setup>
import { ref, reactive, computed, watch, nextTick } from 'vue'
import { Search, ChevronLeft, ChevronRight } from 'lucide-vue-next'
import { ElMessage } from 'element-plus'
import { renderMarkdown } from '@/utils/markdown'
import {
  escapeHtml,
  findMatches,
  highlightPlainText,
  highlightRenderedHtml,
  normalizeKeyword,
} from '@/utils/search'
import api from '@/api'

const props = defineProps({
  meetingId: { type: Number, required: true },
  meeting: { type: Object, default: () => ({}) },
  transcript: { type: String, default: '' },
  segments: { type: Array, default: () => [] },
  canEdit: Boolean,
  hasActiveTask: Boolean,
  retrying: Boolean,
  timestampsAreMillis: Boolean,
  autoFollow: { type: Boolean, default: true },
  currentTime: { type: Number, default: 0 },
  speakerNames: { type: Array, default: () => [] },
  speakerTitles: { type: Array, default: () => [] },
})

const emit = defineEmits([
  'transcript-saved',
  'update-speaker',
  'seek-audio',
  'retry-transcribe',
])

const transcriptView = ref('dialogue')
const editingTranscript = ref(false)
const transcriptDraft = ref('')
const savingTranscript = ref(false)
const activeSegmentIdx = ref(-1)
const transcriptContentRef = ref(null)

// 转写关键词搜索
const searchKeyword = ref('')
const searchCurrentIndex = ref(0)
const normalizedSearchKeyword = computed(() => normalizeKeyword(searchKeyword.value))
const usingMarkdownView = computed(
  () => transcriptView.value === 'markdown' || !props.segments.length
)

// 说话人编辑
const speakerDialogVisible = ref(false)
const speakerEdit = reactive({ index: 0, name: '', title: '' })

const renderedTranscript = computed(() =>
  props.transcript ? renderMarkdown(props.transcript) : ''
)

const dialogueSearch = computed(() => {
  const keyword = normalizedSearchKeyword.value
  let total = 0
  const perSegment = props.segments.map((seg) => {
    const matches = keyword ? findMatches(seg.text, keyword) : []
    const startIndex = total
    total += matches.length
    return { matches, startIndex }
  })
  return { perSegment, total }
})

const markdownSearchResult = computed(() => {
  if (!props.transcript) return { html: '', total: 0 }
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

watch(() => props.canEdit, (editable) => {
  if (!editable) {
    editingTranscript.value = false
    speakerDialogVisible.value = false
  }
})

function toSeconds(value) {
  const n = Number(value)
  if (!Number.isFinite(n)) return 0
  return props.timestampsAreMillis ? n / 1000 : n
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
    const name = (props.speakerNames[idx] || '').trim()
    const title = (props.speakerTitles[idx] || '').trim()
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
  if (!props.canEdit || idx === null || idx === undefined) return
  const speakerIdx = Number(idx)
  if (!Number.isFinite(speakerIdx) || speakerIdx < 0) return
  speakerEdit.index = speakerIdx
  speakerEdit.name = props.speakerNames[speakerIdx] || ''
  speakerEdit.title = props.speakerTitles[speakerIdx] || ''
  speakerDialogVisible.value = true
}

function confirmSpeakerEdit() {
  if (!props.canEdit) {
    speakerDialogVisible.value = false
    return
  }
  const idx = speakerEdit.index
  const name = String(speakerEdit.name || '').trim()
  const title = String(speakerEdit.title || '').trim()
  emit('update-speaker', { index: idx, name, title })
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
  emit('seek-audio', seg)
}

function findActiveSegmentIndex(time) {
  const list = props.segments || []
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

function applyCurrentTime(time) {
  if (!Number.isFinite(time)) return
  const nextIdx = findActiveSegmentIndex(time)
  if (nextIdx === activeSegmentIdx.value) return
  activeSegmentIdx.value = nextIdx
  if (
    nextIdx >= 0 &&
    props.autoFollow &&
    !usingMarkdownView.value &&
    !editingTranscript.value
  ) {
    nextTick(() => scrollSegmentIntoView(nextIdx))
  }
}

watch(() => props.currentTime, applyCurrentTime)

watch(() => props.autoFollow, (enabled) => {
  if (
    enabled &&
    activeSegmentIdx.value >= 0 &&
    !usingMarkdownView.value &&
    !editingTranscript.value
  ) {
    nextTick(() => scrollSegmentIntoView(activeSegmentIdx.value))
  }
})

function startEditTranscript() {
  if (!props.canEdit) return
  transcriptDraft.value = props.transcript || ''
  editingTranscript.value = true
}

function cancelEditTranscript() {
  editingTranscript.value = false
  transcriptDraft.value = ''
}

async function saveTranscript() {
  if (!props.canEdit) return
  savingTranscript.value = true
  const savedText = transcriptDraft.value
  try {
    const updated = await api.meeting.updateTranscript(props.meetingId, savedText)
    editingTranscript.value = false
    transcriptDraft.value = ''
    // 保存后切到 Markdown 视图，立即看到刚保存的内容（而不是旧的分段视图）
    transcriptView.value = 'markdown'
    emit('transcript-saved', { transcript: savedText, meeting: updated })
    ElMessage.success('转写全文已保存')
  } catch (e) {
    if (!e?._mcToastShown) {
      ElMessage.error('保存失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    savingTranscript.value = false
  }
}
</script>
