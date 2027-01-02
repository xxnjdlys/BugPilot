<script setup lang="ts">
import { computed, h } from 'vue'

const props = defineProps<{ text: string }>()

type Block = {
  tag: 'p' | 'ol' | 'ul' | 'blockquote' | 'pre' | 'h4' | 'h5' | 'h6'
  lines: string[]
  start?: number
  acceptanceLabel?: string
}

const blocks = computed(() => {
  const result: Block[] = []
  let current: Block | undefined
  let fence = ''
  for (const line of props.text.split(/\r\n?|\n/)) {
    if (current?.tag === 'pre') {
      if (line.trim() === fence) current = undefined
      else current.lines.push(line)
      continue
    }
    const trimmed = line.trim()
    if (!trimmed) {
      current = undefined
      continue
    }
    const opening = /^ {0,3}(`{3,}|~{3,})/.exec(line)
    if (opening?.[1]) {
      fence = opening[1]
      current = { tag: 'pre', lines: [] }
      result.push(current)
      continue
    }
    const heading = /^ {0,3}(#{1,6})\s+(.+)$/.exec(line)
    if (heading?.[1] && heading[2]) {
      const level = heading[1].length
      result.push({ tag: level === 1 ? 'h4' : level === 2 ? 'h5' : 'h6', lines: [heading[2]] })
      current = undefined
      continue
    }
    const title = result.length === 0 && /^【([^【】]+)】$/.exec(trimmed)?.[1]
    if (title) {
      result.push({ tag: 'h4', lines: [title] })
      continue
    }
    if (
      /^(?:问题描述|问题现象|复现步骤|实际结果|预期结果|期望结果|(?:严格限制)?修改范围)[:：]$/.test(
        trimmed,
      )
    ) {
      result.push({ tag: 'h5', lines: [trimmed] })
      current = undefined
      continue
    }
    const acceptanceLabel = /^验收标准[:：]/.exec(trimmed)?.[0]
    if (acceptanceLabel) {
      result.push({ tag: 'p', acceptanceLabel, lines: [trimmed.slice(acceptanceLabel.length)] })
      current = undefined
      continue
    }
    const bullet = /^ {0,3}(?:(\d{1,9})[.)]|[-*+])\s+/.exec(line)
    const quote = /^ {0,3}> ?/.exec(line)
    const tag = bullet ? (bullet[1] ? 'ol' : 'ul') : quote ? 'blockquote' : 'p'
    if (current?.tag !== tag) {
      current = { tag, lines: [] }
      if (bullet?.[1]) current.start = Number(bullet[1])
      result.push(current)
    }
    current.lines.push(line.slice((bullet ?? quote)?.[0].length ?? 0))
  }
  return result
})

function Inline({ text }: { text: string }) {
  const markup =
    /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*|\b__[^_\n]+__\b|\b_[^_\n]+_\b|!?\[[^[\]\n]+\]\(https?:\/\/[^\s()]+\))/i
  return text.split(markup).map((part, index) => {
    if (index % 2 === 0 || part.startsWith('!')) return part
    if (part.startsWith('[')) {
      const end = part.indexOf('](')
      return h(
        'a',
        { href: part.slice(end + 2, -1), target: '_blank', rel: 'noopener noreferrer' },
        part.slice(1, end),
      )
    }
    if (part.startsWith('`')) return h('code', part.slice(1, -1))
    const width = part[0] === part[1] ? 2 : 1
    const content = part.slice(width, -width)
    if (content !== content.trim()) return part
    return h(width === 2 ? 'strong' : 'em', content)
  })
}
</script>

<template>
  <div class="description pre-wrap">
    <component :is="block.tag" v-for="(block, i) in blocks" :key="i" :start="block.start">
      <template v-if="block.tag === 'ol' || block.tag === 'ul'">
        <li v-for="(line, j) in block.lines" :key="j"><Inline :text="line" /></li>
      </template>
      <code v-else-if="block.tag === 'pre'">{{ block.lines.join('\n') }}</code>
      <template v-else>
        <strong v-if="block.acceptanceLabel" class="acceptance">{{ block.acceptanceLabel }}</strong>
        <Inline :text="block.lines.join('\n')" />
      </template>
    </component>
  </div>
</template>

<style scoped lang="scss">
.description {
  display: grid;
  gap: 12px;
  line-height: 1.75;
  grid-template-columns: minmax(0, 1fr);
}
.description > * {
  margin: 0;
}
h4,
h5,
h6 {
  font: 800 15px/1.4 var(--font-black);
}
h4 {
  font-size: 20px;
}
h5 {
  font-size: 17px;
}
.acceptance {
  background: var(--yellow-soft);
  border-radius: var(--r);
  padding: 2px 0 2px 5px;
  margin-right: 4px;
  font-family: var(--font-black);
}
ol,
ul {
  list-style: revert;
  padding-left: 1.65em;
}
li + li {
  margin-top: 6px;
}
blockquote {
  padding-left: 12px;
  border-left: 3px solid var(--yellow);
  color: var(--ink-2);
}
.description :deep(a) {
  color: var(--blue-ink);
  text-decoration: underline;
}
.description :deep(code) {
  font: 13px/1.6 var(--font-mono);
}
pre,
.description :deep(:not(pre) > code) {
  padding: 2px 4px;
  border-radius: var(--r);
  background: var(--bg);
}
pre {
  padding: 8px 12px;
  white-space: pre-wrap;
}
</style>
