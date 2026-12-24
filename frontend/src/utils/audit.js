/**
 * 前端埋点工具（移植自 VoxAudit）
 *
 * 用法：
 *   import { audit } from '@/utils/audit'
 *   audit('page.view', 'meeting', '/meetings/123', { from: '/home' })
 *   audit('ui.filter', 'meeting', null, { status: 'ready' })
 *
 * 行为：
 *   - 后端白名单仅允许 'page.view' 与 'ui.*'，其他 action 直接忽略
 *   - 5 分钟内同 actor + target + action 去重（防误点击刷屏）
 *   - 异步静默上报，不阻塞 UI、失败不弹 toast
 *   - 未登录直接 return
 */
import api from '@/api'
import { getUserInfo } from '@/utils/auth'

const DEDUP_WINDOW_MS = 5 * 60 * 1000
const recent = new Map()  // key → lastTimestamp(ms)

function buildKey(actor, action, targetType, targetId) {
  return `${actor}::${action}::${targetType || ''}::${targetId || ''}`
}

/**
 * 记录一条审计日志（前端埋点）
 *
 * @param {string} action          仅允许 'page.view' 或 'ui.*'
 * @param {string|null} target_type  例如 'meeting' / 'page'
 * @param {string|null} target_id    例如 meeting_id / route_path
 * @param {object|null} detail       业务上下文（不含敏感字段原值）
 */
export function audit(action, target_type, target_id, detail) {
  try {
    const isAllowedAction = action === 'page.view' ||
      (typeof action === 'string' && action.startsWith('ui.') && action.length > 3)
    if (!isAllowedAction) return

    const userInfo = getUserInfo()
    if (!userInfo) return

    const actor = userInfo.loginid
    const key = buildKey(actor, action, target_type, target_id)
    const now = Date.now()
    const last = recent.get(key)
    if (last && now - last < DEDUP_WINDOW_MS) return
    recent.set(key, now)

    // 异步静默上报，不 await
    api.audit
      .record({ action, target_type, target_id, detail })
      .catch(() => { /* 失败不影响业务 */ })
  } catch {
    // 静默吞掉所有异常
  }
}

/**
 * 清空去重缓存（仅测试用）
 */
export function _clearAuditDedup() {
  recent.clear()
}
