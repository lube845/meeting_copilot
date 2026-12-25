<template>
  <el-dialog
    v-model="visible"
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
</template>

<script setup>
import { ref, reactive, computed, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { normalizeKeyword } from '@/utils/search'
import api from '@/api'

const props = defineProps({
  modelValue: Boolean,
  meetingId: { type: Number, required: true },
  canEdit: Boolean,
})

const emit = defineEmits(['update:modelValue'])

const visible = computed({
  get: () => props.modelValue,
  set: (value) => emit('update:modelValue', value),
})

const shareLoading = ref(false)
const shareCandidateLoading = ref(false)
const shareCandidates = ref([])
const shareCandidateCache = reactive({})
const shareSelectedLoginids = ref([])
const shareItems = ref([])
const addingShares = ref(false)
const removingShareLoginid = ref(null)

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

function resetShareState() {
  shareSelectedLoginids.value = []
  shareCandidates.value = []
  shareItems.value = []
  Object.keys(shareCandidateCache).forEach((key) => delete shareCandidateCache[key])
}

watch(() => props.modelValue, (isOpen) => {
  if (!isOpen) return
  resetShareState()
  loadShareList()
  handleShareCandidateSearch('')
}, { immediate: true })

async function loadShareList() {
  const currentId = props.meetingId
  shareLoading.value = true
  try {
    const res = await api.meeting.listShares(currentId)
    if (currentId !== props.meetingId) return
    shareItems.value = Array.isArray(res?.items) ? res.items : []
  } catch (e) {
    if (currentId === props.meetingId && !e?._mcToastShown) {
      ElMessage.error('加载分享列表失败：' + (e?.response?.data?.detail || e.message))
    }
  } finally {
    if (currentId === props.meetingId) shareLoading.value = false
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
  if (!props.canEdit) return
  const loginids = Array.from(new Set(shareSelectedLoginids.value.filter(Boolean)))
  if (!loginids.length) {
    ElMessage.warning('请先选择要分享的同事')
    return
  }
  addingShares.value = true
  try {
    const res = await api.meeting.addShares(props.meetingId, loginids)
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
  if (!props.canEdit || !share?.loginid) return
  const loginid = share.loginid
  removingShareLoginid.value = loginid
  try {
    await api.meeting.removeShare(props.meetingId, loginid)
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
</script>
