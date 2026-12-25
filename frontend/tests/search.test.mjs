import test from 'node:test'
import assert from 'node:assert/strict'
import {
  escapeHtml,
  normalizeKeyword,
  findMatches,
  highlightPlainText,
} from '../src/utils/search.js'

test('normalizeKeyword trims and handles empty input', () => {
  assert.equal(normalizeKeyword('  hello  '), 'hello')
  assert.equal(normalizeKeyword(null), '')
  assert.equal(normalizeKeyword(undefined), '')
})

test('escapeHtml escapes characters that could inject markup', () => {
  assert.equal(
    escapeHtml('<img src=x onerror="alert(1)">&\''),
    '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;&amp;&#39;'
  )
})

test('findMatches treats keyword literally, not as a regular expression', () => {
  assert.deepEqual(findMatches('a+b a+b', 'a+b'), [
    { start: 0, end: 3 },
    { start: 4, end: 7 },
  ])
  assert.deepEqual(findMatches('anything', ''), [])
  assert.deepEqual(findMatches('abc', '   '), [])
})

test('highlightPlainText escapes source text and marks matches safely', () => {
  const { html, count } = highlightPlainText(
    'hello <b>world</b>',
    'world',
    { currentIndex: 0, startIndex: 0 }
  )
  assert.equal(count, 1)
  assert.equal(
    html,
    'hello &lt;b&gt;<mark class="search-hit is-current">world</mark>&lt;/b&gt;'
  )
})

test('highlightPlainText never injects an XSS keyword or text', () => {
  const { html, count } = highlightPlainText(
    '<script>alert(1)</script>',
    '<script>',
    { currentIndex: 0, startIndex: 0 }
  )
  assert.equal(count, 1)
  assert.equal(html.includes('<script>'), false)
  assert.equal(
    html,
    '<mark class="search-hit is-current">&lt;script&gt;</mark>alert(1)&lt;/script&gt;'
  )
})

test('highlightPlainText maps local matches onto the global current index', () => {
  const { html } = highlightPlainText('foo foo', 'foo', {
    currentIndex: 3,
    startIndex: 2,
  })
  assert.equal(
    html,
    '<mark class="search-hit">foo</mark> <mark class="search-hit is-current">foo</mark>'
  )
})
