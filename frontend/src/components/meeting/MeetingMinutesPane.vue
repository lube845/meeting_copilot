<template>
  <div class="content-toolbar">
    <div class="toolbar-left">
      <el-button
        size="small"
        :disabled="!meeting?.meeting_minutes"
        @click="handleCopyMinutesMarkdown"
      >
        <el-icon><Copy /></el-icon>
        复制 Markdown
      </el-button>
      <el-button
        size="small"
        :disabled="!meeting?.meeting_minutes"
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
    <div v-else-if="meeting?.meeting_minutes" class="markdown-content" v-html="renderedMinutes" />
    <el-empty
      v-else
      :description="canEdit ? '尚未生成会议纪要，请在右侧填写信息并点击生成' : '尚未生成会议纪要'"
    />
  </div>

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
</template>

<script setup>
import { ref, reactive, computed, watch } from 'vue'
import { History, Copy, RotateCcw } from 'lucide-vue-next'
import { ElMessage, ElMessageBox } from 'element-plus'
import { formatDate } from '@/utils/timezone'
import { renderMarkdown } from '@/utils/markdown'
import { copyText } from '@/utils/clipboard'
import { markdownToPlainText } from '@/utils/text'
import api from '@/api'

const props = defineProps({
  meetingId: { type: Number, required: true },
  meeting: { type: Object, default: () => ({}) },
  canEdit: Boolean,
})

const emit = defineEmits(['minutes-updated'])

const editingMinutes = ref(false)
const minutesDraft = ref('')
const savingMinutes = ref(false)

// 纪要历史版本
const historyDrawerVisible = ref(false)
const historyLoading = ref(false)
const historyItems = ref([])
const expandedHistory = reactive({})
const restoringHistoryId = ref(null)

const renderedMinutes = computed(() =>
  props.meeting?.meeting_minutes ? renderMarkdown(props.meeting.meeting_minutes) : ''
)

watch(() => props.canEdit, (editable) => {
  if (!editable) editingMinutes.value = false
})

function startEditMinutes() {
  if (!props.canEdit) return
  minutesDraft.value = props.meeting?.meeting_minutes || ''
  editingMinutes.value = true
}

function cancelEditMinutes() {
  editingMinutes.value = false
  minutesDraft.value = ''
}

async function saveMinutes() {
  if (!props.canEdit) return
  savingMinutes.value = true
  const draft = minutesDraft.value
  try {
    const updated = await api.meeting.updateMinutes(props.meetingId, draft)
    emit('minutes-updated', { meeting: updated, minutes: draft })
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
  const minutes = props.meeting?.meeting_minutes || ''
  if (!minutes) {
    ElMessage.warning('暂无可复制的会议纪要')
    return
  }
  const ok = await copyText(minutes)
  if (ok) ElMessage.success('已复制 Markdown 格式纪要')
  else ElMessage.error('复制失败，请手动选择文本复制')
}

async function handleCopyMinutesPlain() {
  const minutes = props.meeting?.meeting_minutes || ''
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
  const currentId = props.meetingId
  historyLoading.value = true
  try {
    const res = await api.meeting.minutesHistory(currentId)
    if (currentId !== props.meetingId) return
    historyItems.value = Array.isArray(res?.items) ? res.items : []
  } catch (e) {
    if (currentId === props.meetingId && !e?._mcToastShown) {
      ElMessage.error('加载历史版本失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    if (currentId === props.meetingId) historyLoading.value = false
  }
}

function toggleHistoryExpand(item) {
  expandedHistory[item.id] = !expandedHistory[item.id]
}

async function handleRestoreHistory(item) {
  if (!props.canEdit || !item?.id) return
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
  const currentId = props.meetingId
  restoringHistoryId.value = item.id
  try {
    const updated = await api.meeting.restoreMinutes(currentId, item.id)
    if (currentId !== props.meetingId) return
    emit('minutes-updated', { meeting: updated, minutes: item.content || '' })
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
</script>
