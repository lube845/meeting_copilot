/**
 * 纪要纯文本转换：剥离常见 Markdown 标记，用于「复制纯文本」。
 */
export function markdownToPlainText(markdown) {
  if (!markdown) return ''

  let text = String(markdown).replace(/\r\n?/g, '\n')

  // 代码块：保留代码内容，去掉围栏
  text = text.replace(/```[^\n]*\n?([\s\S]*?)```/g, '$1')
  text = text.replace(/```[^\n]*/g, '')
  text = text.replace(/`([^`\n]*)`/g, '$1')

  // 图片与链接：保留可读的替代文本
  text = text.replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
  text = text.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')

  // 标题、引用、分隔线、列表
  text = text.replace(/^\s{0,3}#{1,6}\s+/gm, '')
  text = text.replace(/^\s{0,3}>\s?/gm, '')
  text = text.replace(/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/gm, '')
  text = text.replace(/^\s{0,3}[-*+]\s+/gm, '')
  text = text.replace(/^\s{0,3}\d+[.)]\s+/gm, '')

  // 表格分隔行与单元格竖线
  text = text.replace(/^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?\s*$/gm, '')
  text = text.replace(/^\s*\|(.*)\|\s*$/gm, (_, cells) =>
    cells.split('|').map((cell) => cell.trim()).join(' ')
  )

  // 加粗 / 斜体 / 删除线
  text = text.replace(/(\*\*\*|___)(.*?)\1/g, '$2')
  text = text.replace(/(\*\*|__)(.*?)\1/g, '$2')
  text = text.replace(/(\*|_)(.*?)\1/g, '$2')
  text = text.replace(/~~(.*?)~~/g, '$1')

  return text
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}
