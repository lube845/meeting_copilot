/**
 * 复制文本：优先使用 navigator.clipboard，失败或不可用时降级到
 * 临时 textarea + document.execCommand('copy')，兼容明文 HTTP 部署。
 */
export async function copyText(text) {
  const value = String(text ?? '')

  const canUseClipboard = typeof navigator !== 'undefined' &&
    Boolean(navigator.clipboard?.writeText) &&
    (typeof window === 'undefined' || window.isSecureContext !== false)

  if (canUseClipboard) {
    try {
      await navigator.clipboard.writeText(value)
      return true
    } catch {
      // 某些浏览器在非安全上下文会暴露 API 但调用失败，继续降级
    }
  }

  if (typeof document === 'undefined') return false

  try {
    const textarea = document.createElement('textarea')
    textarea.value = value
    textarea.setAttribute('readonly', '')
    textarea.style.position = 'fixed'
    textarea.style.top = '-9999px'
    textarea.style.left = '-9999px'
    textarea.style.opacity = '0'
    document.body.appendChild(textarea)
    textarea.focus()
    textarea.select()
    textarea.setSelectionRange(0, value.length)
    const ok = document.execCommand('copy')
    document.body.removeChild(textarea)
    return ok
  } catch {
    return false
  }
}
