import type { BugListItem } from './api'
import { issueTitle } from './presentation'

const GENERIC_CJK = new Set([
  '问题',
  '一下',
  '没有',
  '无法',
  '不能',
  '可以',
  '这个',
  '那个',
  '页面',
  '所在',
  '涉及',
  '文案',
  '图标',
  '资源',
  '组件',
  '路由',
  '点击',
  '之后',
  '时候',
  '发现',
  '还是',
  '应该',
  '但是',
  '出现',
  '导致',
])

const ASCII_TOKEN = /[a-z0-9_./#-]{2,}/g
const CJK_RUN = /[\u4e00-\u9fff]{2,}/g

function extractTokens(text: string) {
  const normalized = text.toLowerCase()
  const ascii = new Set<string>()
  for (const match of normalized.matchAll(ASCII_TOKEN)) {
    const token = match[0]
    if (token && !/^\d+$/.test(token)) ascii.add(token)
  }
  const cjk = new Set<string>()
  let rawCjkLength = 0
  for (const match of normalized.matchAll(CJK_RUN)) {
    const run = match[0]
    if (!run) continue
    rawCjkLength += run.length
    for (let i = 0; i < run.length - 1; i++) {
      const bigram = run.slice(i, i + 2)
      if (!GENERIC_CJK.has(bigram)) cjk.add(bigram)
    }
  }
  return { ascii: [...ascii], cjk: [...cjk], rawCjkLength }
}

/** 根据草稿描述与模块在近期未关闭问题中做轻量关键词匹配，辅助提交前防重。 */
export function findSimilarIssues(
  issues: readonly BugListItem[],
  description: string,
  moduleText = '',
  limit = 4,
): BugListItem[] {
  const trimmedModule = moduleText.trim().toLowerCase()
  const combined = `${trimmedModule} ${description.trim()}`.trim()
  if (combined.replace(/\s+/g, '').length < 2 || !issues.length) return []

  const { ascii, cjk, rawCjkLength } = extractTokens(combined)
  if (!ascii.length && !cjk.length && trimmedModule.length < 2) return []

  // 长中文描述至少需要命中两个不同双字片（或命中英文/模块），减少巧合误报。
  const minScore = ascii.length === 0 && trimmedModule.length < 2 && rawCjkLength >= 8 ? 4 : 2

  const scored: { bug: BugListItem; score: number }[] = []
  for (const bug of issues) {
    const title = issueTitle(bug.description).toLowerCase()
    const body = bug.description.toLowerCase()
    const bugModule = bug.module.toLowerCase()
    const haystack = `${bugModule} ${body}`
    let score = 0

    if (
      trimmedModule.length >= 2 &&
      (bugModule.includes(trimmedModule) || title.includes(trimmedModule))
    ) {
      score += 5
    }
    for (const token of ascii) {
      if (title.includes(token) || bugModule.includes(token)) score += 6
      else if (haystack.includes(token)) score += 4
    }
    for (const bigram of cjk) {
      if (title.includes(bigram) || bugModule.includes(bigram)) score += 3
      else if (haystack.includes(bigram)) score += 2
    }

    if (score >= minScore) scored.push({ bug, score })
  }

  return scored
    .sort((a, b) => b.score - a.score || b.bug.updated_at.localeCompare(a.bug.updated_at))
    .slice(0, limit)
    .map((entry) => entry.bug)
}
