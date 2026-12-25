/**
 * 转写全文站内搜索工具
 *
 * 所有进入 HTML 的文本都会先转义；高亮只使用受控的 <mark class="...">。
 */

export function normalizeKeyword(keyword) {
  return String(keyword ?? '').trim()
}

export function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

export function escapeRegExp(value) {
  return String(value ?? '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

export function findMatches(text, keyword) {
  const kw = normalizeKeyword(keyword)
  const source = String(text ?? '')
  if (!kw || !source) return []

  const regex = new RegExp(escapeRegExp(kw), 'gi')
  const matches = []
  let match
  while ((match = regex.exec(source)) !== null) {
    matches.push({ start: match.index, end: match.index + match[0].length })
    if (match[0].length === 0) regex.lastIndex += 1
  }
  return matches
}

export function highlightPlainText(text, keyword, options = {}) {
  const raw = String(text ?? '')
  const { currentIndex = -1, startIndex = 0 } = options
  const matches = findMatches(raw, keyword)
  if (!matches.length) return { html: escapeHtml(raw), count: 0 }

  let html = ''
  let cursor = 0
  matches.forEach((match, localIndex) => {
    const globalIndex = startIndex + localIndex
    html += escapeHtml(raw.slice(cursor, match.start))
    const className = globalIndex === currentIndex
      ? 'search-hit is-current'
      : 'search-hit'
    html += `<mark class="${className}">${escapeHtml(raw.slice(match.start, match.end))}</mark>`
    cursor = match.end
  })
  html += escapeHtml(raw.slice(cursor))
  return { html, count: matches.length }
}

/**
 * 在已由 DOMPurify 清洗过的 HTML 文本节点中安全高亮关键词。
 * 只重建文本节点和受控 mark 元素，不会改写标签结构或注入属性。
 */
export function highlightRenderedHtml(html, keyword, currentIndex = -1) {
  const source = String(html ?? '')
  const kw = normalizeKeyword(keyword)
  if (!source || !kw || typeof document === 'undefined') {
    return { html: source, count: 0 }
  }

  const container = document.createElement('div')
  container.innerHTML = source

  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT)
  const textNodes = []
  while (walker.nextNode()) textNodes.push(walker.currentNode)

  let globalIndex = 0
  textNodes.forEach((node) => {
    const text = node.nodeValue || ''
    const matches = findMatches(text, kw)
    if (!matches.length) return

    const fragment = document.createDocumentFragment()
    let cursor = 0
    matches.forEach((match) => {
      if (match.start > cursor) {
        fragment.appendChild(document.createTextNode(text.slice(cursor, match.start)))
      }
      const mark = document.createElement('mark')
      mark.className = globalIndex === currentIndex
        ? 'search-hit is-current'
        : 'search-hit'
      mark.textContent = text.slice(match.start, match.end)
      fragment.appendChild(mark)
      globalIndex += 1
      cursor = match.end
    })
    if (cursor < text.length) {
      fragment.appendChild(document.createTextNode(text.slice(cursor)))
    }
    node.parentNode?.replaceChild(fragment, node)
  })

  return { html: container.innerHTML, count: globalIndex }
}
