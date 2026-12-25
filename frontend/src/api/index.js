import { h } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'
import { getAuthToken, clearAuthSession } from '@/utils/auth'
import { copyText } from '@/utils/clipboard'

const request = axios.create({
  baseURL: '/api/v1',
  timeout: 600000  // 10分钟，长任务用
})

// 并发 401 时只跳转/提示一次
let isRedirecting401 = false

// 5xx 只展示脱敏后的人话提示，绝不把堆栈/SQL/内网地址透传给用户
const UNSAFE_SERVER_DETAIL_RE = /(traceback|stack\s*trace|sqlstate|sql\s+syntax|select\s+.+\s+from|insert\s+into|update\s+.+\s+set|delete\s+from|exception|error:|file\s+"[^"]+",\s+line\s+\d+|https?:\/\/|\b(?:localhost|127\.0\.0\.1|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b|mysql|redis|minio|pymysql|sqlalchemy)/i

function isSafeServerMessage(text) {
  if (typeof text !== 'string') return false
  const trimmed = text.trim()
  if (!trimmed || trimmed.length > 200 || /[\r\n]/.test(trimmed)) return false
  return !UNSAFE_SERVER_DETAIL_RE.test(trimmed)
}

function resolveErrorMessage(response) {
  const status = Number(response?.status) || 0
  const raw = response?.data?.detail || response?.data?.message || ''
  if (status >= 500) {
    return isSafeServerMessage(raw) ? raw.trim() : '操作失败'
  }
  return typeof raw === 'string' && raw.trim() ? raw : '请求失败'
}

function showErrorCodeToast(baseMsg, errorCode) {
  const handleCopy = async () => {
    const copied = await copyText(errorCode)
    if (copied) {
      ElMessage.success('已复制错误编号')
    } else {
      ElMessage.error('复制失败，请手动复制')
    }
  }
  ElMessage({
    type: 'error',
    duration: 8000,
    showClose: true,
    message: h(
      'div',
      { style: 'display:flex;align-items:center;gap:10px;flex-wrap:wrap;line-height:1.5;' },
      [
        h('span', `${baseMsg}（错误编号：${errorCode}），请将编号反馈管理员`),
        h(
          'button',
          {
            type: 'button',
            onClick: handleCopy,
            style: 'border:1px solid currentColor;background:transparent;color:inherit;border-radius:4px;padding:1px 6px;font-size:12px;line-height:1.5;cursor:pointer;white-space:nowrap;'
          },
          '复制编号'
        )
      ]
    )
  })
}

// 自动注入 X-User-Info 头（HMAC 签名 token）
request.interceptors.request.use(
  config => {
    const token = getAuthToken()
    if (token) {
      config.headers['X-User-Info'] = token
    }
    return config
  },
  error => Promise.reject(error)
)

request.interceptors.response.use(
  response => response.data,
  async error => {
    const { response, config } = error
    // Blob 响应（文件导出）出错时后端返回 JSON，需先从 Blob 解析出错误体
    if (response?.data instanceof Blob) {
      try {
        const text = await response.data.text()
        response.data = JSON.parse(text)
      } catch {}
    }
    const message = resolveErrorMessage(response)
    const errorCode = response?.data?.error_code
      || response?.headers?.['x-error-code']
      || response?.headers?.['X-Error-Code']
      || null
    // silent: true 的请求失败由调用方自行处理（例如后台审计埋点、页面自定义错误 UI）
    const silent = Boolean(config?.silent)
    error._mcToastShown = false
    if (errorCode) error._mcErrorCode = errorCode

    // 401 统一处理：清掉登录态，由路由守卫拦截
    if (response?.status === 401) {
      clearAuthSession()
      // 避免在登录页重复提示；登录接口错误由 Login.vue 的 catch 展示
      if (window.location.pathname !== '/login') {
        error._mcToastShown = true
        if (!isRedirecting401) {
          isRedirecting401 = true
          // 首个 401 即使是 silent 后台请求，也提示一次过期后再跳转登录页
          ElMessage.error('登录已过期，请重新登录')
          setTimeout(() => {
            window.location.href = '/login'
          }, 500)
        }
      }
      return Promise.reject(error)
    }

    if (!silent) {
      if (errorCode) {
        showErrorCodeToast(message, errorCode)
      } else {
        ElMessage.error(message)
      }
      error._mcToastShown = true
    }
    return Promise.reject(error)
  }
)

export default {
  auth: {
    login: (data) => request.post('/auth/login', data),
    logout: () => request.post('/auth/logout', null, { silent: true }),
  },

  meeting: {
    list: (params) => request.get('/meetings', { params }).then(res => {
      if (res.items) {
        res.items = res.items.map(item => ({ ...item, id: Number(item.id) }))
      }
      return res
    }),
    stats: () => request.get('/meetings/stats'),
    get: (id, config = {}) => request.get(`/meetings/${id}`, config),
    owners: () => request.get('/meetings/owners'),
    initUpload: (data) => request.post('/meetings/init-upload', data),
    upload: (id, formData) => request.post(`/meetings/${id}/upload`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' }
    }),
    delete: (id) => request.delete(`/meetings/${id}`),
    deleteAudio: (id) => request.delete(`/meetings/${id}/audio`),
    generateMinutes: (id, data) => request.post(`/meetings/${id}/minutes`, data),
    retranscribe: (id) => request.post(`/meetings/${id}/retranscribe`),
    getTask: (id, config = {}) => request.get(`/meetings/${id}/task`, config),
    play: (id) => request.get(`/meetings/${id}/play`),
    updateTranscript: (id, transcript_markdown) => request.put(`/meetings/${id}/transcript`, { transcript_markdown }),
    updateMinutes: (id, meeting_minutes) => request.put(`/meetings/${id}/minutes`, { meeting_minutes }),
    cancelTask: (id) => request.post(`/meetings/${id}/task/cancel`),
    exportDocx: (id) => request.get(`/meetings/${id}/export-docx`, { responseType: 'blob' }),
    extractInfo: (id) => request.post(`/meetings/${id}/extract-info`),
    minutesHistory: (id) => request.get(`/meetings/${id}/minutes/history`),
    restoreMinutes: (id, historyId) => request.post(`/meetings/${id}/minutes/history/${historyId}/restore`),
    shareCandidates: (params) => request.get('/meetings/share-candidates', { params }),
    listShares: (id) => request.get(`/meetings/${id}/shares`),
    addShares: (id, loginids) => request.post(`/meetings/${id}/shares`, { loginids }),
    removeShare: (id, loginid) => request.delete(`/meetings/${id}/shares/${encodeURIComponent(loginid)}`),
  },

  users: {
    list: (params) => request.get('/admin/users', { params }),
    update: (userId, data) => request.put(`/admin/users/${encodeURIComponent(userId)}`, data),
  },

  storage: {
    stats: () => request.get('/admin/storage/stats'),
    cleanupAudio: (data) => request.post('/admin/storage/cleanup-audio', data),
  },

  errorLogs: {
    list: (params) => request.get('/admin/error-logs', { params }),
    detail: (errorCode) => request.get(`/admin/error-logs/${encodeURIComponent(errorCode)}`),
  },

  health: {
    get: () => request.get('/admin/health', { silent: true }),
  },

  audit: {
    list: (params, config = {}) => request.get('/admin/audit-logs', { params, ...config }),
    actions: (config = {}) => request.get('/admin/audit-logs/actions', config),
    actors: (config = {}) => request.get('/admin/audit-logs/actors', config),
    export: (params, config = {}) => request.get('/admin/audit-logs/export', {
      params, responseType: 'blob', ...config,
    }),
    // 前端埋点写入入口（任意已登录用户）；后台静默上报，失败不弹 toast
    record: (data) => request.post('/admin/audit-logs/record', data, { silent: true }),
  },

  transcript: {
    get: (id, config = {}) => request.get(`/meetings/${id}/transcript`, config)
  },

  settings: {
    getLlm: () => request.get('/settings/llm'),
    updateLlm: (data) => request.put('/settings/llm', data),
    testLlm: (data) => request.post('/settings/llm/test', data, { silent: true }),

    getAsr: () => request.get('/settings/asr'),
    updateAsr: (data) => request.put('/settings/asr', data),
    testAsr: (data) => request.post('/settings/asr/test', data, { silent: true }),

    getTemplates: () => request.get('/settings/templates'),

    getPrompts: () => request.get('/settings/prompts'),
    updatePrompt: (key, data) => request.put(`/settings/prompts/${encodeURIComponent(key)}`, data),
    resetPrompt: (key) => request.post(`/settings/prompts/${encodeURIComponent(key)}/reset`),
  },

  templates: {
    list: () => request.get('/settings/templates'),
    upsert: (key, content) => request.put('/settings/templates', { key, content }),
    delete: (key) => request.delete(`/settings/templates/${encodeURIComponent(key)}`),
  }
}