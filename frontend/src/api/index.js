import axios from 'axios'
import { ElMessage } from 'element-plus'
import { getAuthToken, clearAuthSession } from '@/utils/auth'

const request = axios.create({
  baseURL: '/api/v1',
  timeout: 600000  // 10分钟，长任务用
})

// 并发 401 时只跳转/提示一次
let isRedirecting401 = false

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
  error => {
    const { response, config } = error
    const message = response?.data?.detail || response?.data?.message || '请求失败'
    // silent: true 的请求失败由调用方自行处理（例如后台审计埋点、页面自定义错误 UI）
    const silent = Boolean(config?.silent)
    error._mcToastShown = false

    // 401 统一处理：清掉登录态，由路由守卫拦截
    if (response?.status === 401) {
      clearAuthSession()
      // 避免在登录页重复提示；登录接口错误由 Login.vue 的 catch 展示
      if (window.location.pathname !== '/login') {
        error._mcToastShown = true
        if (!isRedirecting401) {
          isRedirecting401 = true
          if (!silent) {
            ElMessage.error(message || '登录已过期')
          }
          setTimeout(() => {
            window.location.href = '/login'
          }, 500)
        }
      }
      return Promise.reject(error)
    }

    if (!silent) {
      ElMessage.error(message)
      error._mcToastShown = true
    }
    return Promise.reject(error)
  }
)

export default {
  auth: {
    login: (data) => request.post('/auth/login', data),
    logout: () => request.post('/auth/logout', null, { silent: true }),
    me: () => request.get('/auth/me'),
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
    getPlayUrl: (id) => request.get(`/meetings/${id}/play`),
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

  asr: {
    health: () => request.get('/asr/health')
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