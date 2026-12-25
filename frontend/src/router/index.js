import { createRouter, createWebHistory } from 'vue-router'
import { getUserInfo, getAuthToken, isSessionExpired, clearAuthSession } from '@/utils/auth'
import { audit } from '@/utils/audit'

const routes = [
  {
    path: '/login',
    name: 'Login',
    component: () => import('@/views/Login.vue'),
    meta: { public: true }
  },
  {
    path: '/',
    name: 'Layout',
    component: () => import('@/views/Layout.vue'),
    redirect: '/home',
    children: [
      {
        path: '/home',
        name: 'Home',
        component: () => import('@/views/Home.vue')
      },
      {
        path: '/meetings',
        name: 'MeetingList',
        component: () => import('@/views/MeetingList.vue')
      },
      {
        path: '/meetings/:id',
        name: 'MeetingDetail',
        component: () => import('@/views/MeetingDetail.vue')
      },
      {
        path: '/templates',
        name: 'Templates',
        component: () => import('@/views/Templates.vue'),
        meta: { adminOnly: true }
      },
      {
        path: '/settings',
        name: 'Settings',
        component: () => import('@/views/Settings.vue'),
        meta: { adminOnly: true }
      },
      {
        path: '/users',
        name: 'Users',
        component: () => import('@/views/Users.vue'),
        meta: { requiresAuth: true, requiresAdmin: true }
      },
      {
        path: '/audit-logs',
        name: 'AuditLogs',
        component: () => import('@/views/AuditLogs.vue'),
        meta: { adminOnly: true }
      },
      {
        path: '/error-logs',
        name: 'ErrorLogs',
        component: () => import('@/views/ErrorLogs.vue'),
        meta: { requiresAuth: true, requiresAdmin: true }
      }
    ]
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'NotFound',
    redirect: () => {
      const hasToken = !!getAuthToken()
      const userInfo = getUserInfo()
      return hasToken && userInfo ? '/home' : '/login'
    }
  }
]

const router = createRouter({
  history: createWebHistory(),
  routes
})

router.beforeEach((to, from, next) => {
  const userInfo = getUserInfo()
  const hasToken = !!getAuthToken()

  // 公开页（/login）放行
  if (to.meta.public) {
    if (!hasToken || !userInfo) {
      // 清理残留的不完整登录态，避免后续守卫/页面拿半截 session
      clearAuthSession()
    }
    if (hasToken && userInfo && to.path === '/login') {
      // 已登录用户访问 /login → 跳转主页
      next('/home')
      return
    }
    next()
    return
  }

  // 受保护页面：未登录/登录态不完整先清 session 再跳 /login
  if (!hasToken || !userInfo) {
    clearAuthSession()
    next({ path: '/login', query: { redirect: to.fullPath } })
    return
  }

  // admin-only 页面：非管理员跳 /home
  if ((to.meta.adminOnly || to.meta.requiresAdmin) && !userInfo.is_admin) {
    next({ path: '/home' })
    return
  }

  // 已过期清掉并跳登录
  if (isSessionExpired()) {
    clearAuthSession()
    next({ path: '/login', query: { redirect: to.fullPath } })
    return
  }

  next()
})

// ——— 路由守卫：每次路由切换记录 page.view ———
router.afterEach((to, from) => {
  // 不记登录页（避免刷一堆 page.view 噪音）
  if (to.path === '/login') return

  const userInfo = getUserInfo()
  if (!userInfo) return  // 未登录不记

  // 从路由路径推断 target_type
  // 例：/meetings → "meeting"，/meetings/123 → "meeting_detail"
  const segments = to.path.split('/').filter(Boolean)
  if (!segments.length) return

  const seg0 = segments[0]
  let targetType = seg0
  if (seg0 === 'meetings' && segments.length > 1) {
    targetType = 'meeting_detail'
  }
  // target_id 用完整路由路径（含 query）
  const targetId = to.fullPath

  audit('page.view', targetType, targetId, {
    from: from.fullPath || '',
  })
})

export default router