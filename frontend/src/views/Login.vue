<template>
  <div class="login-container">
    <div class="login-box">
      <div class="brand">
        <AudioLines :size="26" class="brand-icon" />
        <h1 class="title">智能会议助手</h1>
        <p class="subtitle">ASR 转写 · LLM 纪要 · 一站式会议管理</p>
      </div>
      <el-form ref="formRef" :model="form" :rules="rules" class="login-form">
        <el-form-item prop="loginid">
          <el-input
            v-model="form.loginid"
            placeholder="账号"
            :prefix-icon="User"
            size="large"
          />
        </el-form-item>
        <el-form-item prop="password">
          <el-input
            v-model="form.password"
            :type="showPassword ? 'text' : 'password'"
            placeholder="密码"
            :prefix-icon="Lock"
            size="large"
            @keyup.enter="handleLogin"
          >
            <template #suffix>
              <el-icon class="password-toggle" @click="showPassword = !showPassword">
                <component :is="showPassword ? Eye : EyeOff" />
              </el-icon>
            </template>
          </el-input>
        </el-form-item>
        <el-form-item>
          <el-button
            type="primary"
            size="large"
            :loading="loading"
            class="login-button"
            @click="handleLogin"
          >
            登录
          </el-button>
        </el-form-item>
      </el-form>

      <div class="hint">
        首次使用请联系管理员获取登录凭据
      </div>
    </div>

    <div class="footer-note">Meeting Copilot · 智能会议助手</div>
  </div>
</template>

<script setup>
import { ref, reactive } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { User, Lock, Eye, EyeOff, AudioLines } from 'lucide-vue-next'
import { setAuthSession } from '@/utils/auth'
import api from '@/api'

const router = useRouter()
const route = useRoute()
const formRef = ref(null)
const loading = ref(false)
const showPassword = ref(false)

const form = reactive({
  loginid: '',
  password: ''
})

const rules = {
  loginid: [{ required: true, message: '请输入账号', trigger: 'blur' }],
  password: [{ required: true, message: '请输入密码', trigger: 'blur' }]
}

const handleLogin = async () => {
  const valid = await formRef.value.validate().catch(() => false)
  if (!valid) return

  loading.value = true
  try {
    const res = await api.auth.login(form)
    if (!res.success || !res.token || !res.user_info) {
      ElMessage.error(res.message || '登录失败')
      return
    }
    setAuthSession(res.token, res.user_info)
    ElMessage.success(res.message || '登录成功')
    const rawRedirect = route.query.redirect
    const redirect = (
      typeof rawRedirect === 'string' &&
      rawRedirect.startsWith('/') &&
      !rawRedirect.startsWith('//') &&
      rawRedirect !== '/login'
    ) ? rawRedirect : '/home'
    router.push(redirect)
  } catch (error) {
    if (!error?._mcToastShown) {
      ElMessage.error(error?.response?.data?.detail || error.message || '登录失败')
    }
  } finally {
    loading.value = false
  }
}
</script>

<style scoped>
.login-container {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 100vh;
  background-color: var(--mc-paper);
  /* 贵州银行品牌背景图（左侧留白给登录卡片，右侧是行标与吉祥物） */
  background-image: url('../assets/login_background.jpg');
  background-size: cover;
  background-position: center center;
  background-repeat: no-repeat;
  position: relative;
}

.login-container::before {
  content: '';
  position: absolute;
  inset: 0;
  /* 仅在卡片周围提亮一层，保证表单可读；其余区域保留品牌图原貌 */
  background: radial-gradient(
    ellipse 38% 46% at 50% 48%,
    rgba(255, 255, 255, 0.55),
    rgba(255, 255, 255, 0) 75%
  );
  pointer-events: none;
}

/* 背景图是 16:9 横图。视口比例明显窄于 3:2 时，cover 会在左右各裁掉约 8%，
   把左上角的行标和右侧的吉祥物切掉；此时改为整图缩放（contain），
   留白处由 --mc-paper 填充，保证品牌元素完整。 */
@media (max-aspect-ratio: 3/2) {
  .login-container {
    background-size: contain;
  }
}

.login-box {
  position: relative;
  width: 400px;
  padding: 48px 44px 40px;
  background: #fff;
  border: 1px solid var(--mc-hairline);
  border-radius: var(--mc-radius-md);
  box-shadow: 0 2px 6px rgba(33, 29, 24, 0.06), 0 16px 48px rgba(33, 29, 24, 0.12);
}

.login-box::before {
  content: '';
  position: absolute;
  top: -1px;
  left: 32px;
  right: 32px;
  height: 2px;
  background: var(--mc-accent);
}

.brand {
  text-align: center;
  margin-bottom: 32px;
}

.brand-icon {
  color: var(--mc-accent);
}

.title {
  margin: 14px 0 8px;
  font-family: var(--mc-font-display);
  font-size: 26px;
  font-weight: 700;
  color: var(--mc-ink);
  letter-spacing: 0.05em;
}

.subtitle {
  margin: 0;
  font-size: 12.5px;
  color: var(--mc-muted);
  letter-spacing: 0.12em;
}

.login-form {
  margin-top: 8px;
}

.login-button {
  width: 100%;
  letter-spacing: 0.3em;
  text-indent: 0.3em;
  font-weight: 600;
}

.hint {
  margin-top: 16px;
  text-align: center;
  font-size: 12px;
  color: var(--mc-muted);
}

.hint code {
  background: var(--mc-paper-deep);
  padding: 1px 6px;
  border-radius: 2px;
  font-family: 'SF Mono', 'Consolas', monospace;
  color: var(--mc-accent);
}

.footer-note {
  position: relative;
  margin-top: 28px;
  font-size: 12px;
  color: var(--mc-muted);
  letter-spacing: 0.2em;
}

.password-toggle {
  cursor: pointer;
  color: var(--mc-muted);
}

.password-toggle:hover {
  color: var(--mc-accent);
}
</style>