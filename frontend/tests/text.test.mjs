import test from 'node:test'
import assert from 'node:assert/strict'
import { markdownToPlainText } from '../src/utils/text.js'

test('markdownToPlainText strips common Markdown markers while keeping content', () => {
  const md = [
    '# 会议纪要',
    '',
    '> **重要**结论：`上线` 时间',
    '',
    '- 第一项',
    '- 第二项',
    '',
    '1. 步骤 [链接](https://example.com)',
    '2. 图片 ![示意图](https://example.com/a.png)',
    '',
    '~~删除线~~',
    '',
    '---',
    '',
    '```js',
    'const a = 1',
    '```',
  ].join('\n')

  const plain = markdownToPlainText(md)

  assert.equal(plain.includes('# '), false)
  assert.equal(plain.includes('**'), false)
  assert.equal(plain.includes('`'), false)
  assert.equal(plain.includes('~~'), false)
  assert.equal(plain.includes('https://example.com'), false)
  assert.equal(plain.includes('---'), false)
  assert.match(plain, /会议纪要/)
  assert.match(plain, /重要结论：上线 时间/)
  assert.match(plain, /第一项/)
  assert.match(plain, /链接/)
  assert.match(plain, /示意图/)
  assert.match(plain, /删除线/)
  assert.match(plain, /const a = 1/)
})

test('markdownToPlainText handles empty and null-ish input', () => {
  assert.equal(markdownToPlainText(''), '')
  assert.equal(markdownToPlainText(null), '')
})
