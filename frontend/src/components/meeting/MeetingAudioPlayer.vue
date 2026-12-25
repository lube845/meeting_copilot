<template>
  <div v-if="meeting?.has_audio && audioUrl" class="audio-player">
    <div class="audio-player-head">
      <el-icon><Volume2 /></el-icon>
      <span class="audio-player-title">会议录音播放</span>
      <span class="audio-player-file">{{ meeting.file_name }}</span>
      <div class="audio-player-controls">
        <label class="follow-switch">
          <span>自动跟随</span>
          <el-switch v-model="autoFollowModel" size="small" />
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
      @timeupdate="handleTimeUpdate"
      @loadedmetadata="handleLoadedMetadata"
      @error="handleError"
    />
  </div>

  <div v-if="showCleanup" class="audio-cleanup-row">
    <el-button
      type="warning"
      plain
      size="small"
      :loading="cleaningAudio"
      @click="emit('cleanup-audio')"
    >
      <el-icon><Trash2 /></el-icon>
      清理原音频
    </el-button>
    <span class="audio-cleanup-tip">清理后转写全文和会议纪要将保留，仅删除音频文件</span>
  </div>
</template>

<script setup>
import { ref, computed } from 'vue'
import { Volume2, Trash2 } from 'lucide-vue-next'

const props = defineProps({
  meeting: { type: Object, default: () => ({}) },
  audioUrl: { type: String, default: '' },
  showCleanup: Boolean,
  cleaningAudio: Boolean,
  autoFollow: { type: Boolean, default: true },
})

const emit = defineEmits([
  'update:autoFollow',
  'timeupdate',
  'loadedmetadata',
  'error',
  'cleanup-audio',
])

const audioRef = ref(null)
const playbackRate = ref(1)
const playbackRates = [
  { value: 1, label: '1x' },
  { value: 1.25, label: '1.25x' },
  { value: 1.5, label: '1.5x' },
  { value: 2, label: '2x' },
]

const autoFollowModel = computed({
  get: () => props.autoFollow,
  set: (value) => emit('update:autoFollow', value),
})

function setPlaybackRate(rate) {
  const value = Number(rate) || 1
  playbackRate.value = value
  const audio = audioRef.value
  if (audio) {
    audio.defaultPlaybackRate = value
    audio.playbackRate = value
  }
}

function handleTimeUpdate() {
  const audio = audioRef.value
  if (!audio) return
  const time = Number(audio.currentTime)
  if (!Number.isFinite(time)) return
  emit('timeupdate', time)
}

function handleLoadedMetadata() {
  const audio = audioRef.value
  const duration = Number(audio?.duration)
  // 更换 src / 续期重载后保持用户选定的倍速
  if (audio) {
    audio.defaultPlaybackRate = playbackRate.value
    audio.playbackRate = playbackRate.value
  }
  emit('loadedmetadata', Number.isFinite(duration) && duration > 0 ? duration : 0)
}

function handleError() {
  emit('error')
}

function seekAndPlay(seconds) {
  const audio = audioRef.value
  if (!audio) return false
  const target = Math.max(0, Number(seconds) || 0)
  try {
    audio.currentTime = target
  } catch (e) {
    console.error('设置播放位置失败', e)
  }
  const playPromise = audio.play?.()
  if (playPromise && typeof playPromise.catch === 'function') {
    playPromise.catch(() => {})
  }
  return true
}

function pause() {
  try {
    audioRef.value?.pause?.()
  } catch { /* ignore */ }
}

function getCurrentTime() {
  const t = Number(audioRef.value?.currentTime)
  return Number.isFinite(t) ? t : 0
}

function getDuration() {
  const d = Number(audioRef.value?.duration)
  return Number.isFinite(d) && d > 0 ? d : 0
}

function getReadyState() {
  return audioRef.value?.readyState ?? 0
}

defineExpose({
  seekAndPlay,
  pause,
  getCurrentTime,
  getDuration,
  getReadyState,
})
</script>
