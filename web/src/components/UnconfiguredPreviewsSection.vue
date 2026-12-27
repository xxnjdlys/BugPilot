<script setup lang="ts">
import { Check, ChevronRight, Copy } from 'lucide-vue-next'
import { computed, onBeforeUnmount, shallowRef } from 'vue'
import type { Project } from '../api'

const props = defineProps<{ project: Project }>()

type PreviewPlatform = NonNullable<Project['recommended_previews']>[number]

interface GuideEntry {
  key: PreviewPlatform
  odId: string
  title: string
  description: string
  command: string
  recommended: boolean
}

const copiedKey = shallowRef('')
let copyTimer: ReturnType<typeof setTimeout> | undefined

onBeforeUnmount(() => {
  if (copyTimer) clearTimeout(copyTimer)
})

const recommendedSet = computed<ReadonlySet<PreviewPlatform>>(() => {
  if (props.project.recommended_previews !== undefined) {
    return new Set(props.project.recommended_previews)
  }
  const stack = props.project.repos[0]?.stack ?? ''
  if (stack === 'flutter') return new Set<PreviewPlatform>(['android', 'ios'])
  if (stack === 'uni-app') return new Set<PreviewPlatform>(['wechat', 'android'])
  if (stack === 'android') return new Set<PreviewPlatform>(['android'])
  if (stack === 'swift') return new Set<PreviewPlatform>(['ios'])
  if (stack === 'static-html' || stack === 'vue' || stack === 'react')
    return new Set<PreviewPlatform>(['static'])
  return new Set<PreviewPlatform>()
})

const hasAnyConfigured = computed(
  () =>
    Boolean(props.project.wechat?.configured) ||
    Boolean(props.project.android?.configured) ||
    Boolean(props.project.ios?.configured) ||
    Boolean(props.project.static_preview?.configured),
)

const allUnconfigured = computed<GuideEntry[]>(() => {
  const pid = props.project.id
  const rec = recommendedSet.value
  const items: GuideEntry[] = []
  if (!props.project.wechat?.configured) {
    items.push({
      key: 'wechat',
      odId: 'unconfigured-wechat',
      title: '微信小程序预览',
      description:
        '在本机终端运行下方命令进入交互向导，自动识别构建脚本、产物目录与挂回项，一路选择即可完成登记。',
      command: `bugpilot wechat set --project ${pid}`,
      recommended: rec.has('wechat'),
    })
  }
  if (!props.project.android?.configured) {
    items.push({
      key: 'android',
      odId: 'unconfigured-android',
      title: 'Android 安装包',
      description:
        '在本机终端运行下方命令进入交互向导，自动识别包名、本机密钥库/Debug 签名与构建配方，并可一键开启自动打包。',
      command: `bugpilot android set --project ${pid}`,
      recommended: rec.has('android'),
    })
  }
  if (!props.project.ios?.configured) {
    items.push({
      key: 'ios',
      odId: 'unconfigured-ios',
      title: 'iOS 安装包',
      description:
        '在本机终端运行下方命令进入交互向导，自动从 Xcode 工程与本机描述文件识别 Bundle ID、签名证书与构建配方。',
      command: `bugpilot ios set --project ${pid}`,
      recommended: rec.has('ios'),
    })
  }
  if (!props.project.static_preview?.configured) {
    items.push({
      key: 'static',
      odId: 'unconfigured-static',
      title: '网页静态预览',
      description:
        '支持纯静态 HTML、build.sh、Vue、React、Vite、Astro 等前端项目；在本机终端运行下方命令进入交互向导，自动识别构建方式、产物目录与局域网手机扫码预览。',
      command: `bugpilot static-preview set --project ${pid}`,
      recommended: rec.has('static'),
    })
  }
  return items
})

const hasRecommendedUnconfigured = computed(() =>
  allUnconfigured.value.some((item) => item.recommended),
)

const primaryGuides = computed<GuideEntry[]>(() =>
  hasRecommendedUnconfigured.value
    ? allUnconfigured.value.filter((item) => item.recommended)
    : allUnconfigured.value,
)

const secondaryGuides = computed<GuideEntry[]>(() =>
  hasRecommendedUnconfigured.value ? allUnconfigured.value.filter((item) => !item.recommended) : [],
)

const secondarySummary = computed(() => secondaryGuides.value.map((item) => item.title).join('、'))

async function copyCli(key: string, command: string) {
  try {
    await navigator.clipboard?.writeText(command)
    copiedKey.value = key
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = ''
    }, 2000)
  } catch {
    copiedKey.value = ''
  }
}
</script>

<template>
  <div v-if="allUnconfigured.length" class="setting-section stack">
    <h3>{{ hasAnyConfigured ? '其他构建预览（可选）' : '构建预览（可选）' }}</h3>
    <div v-if="hasRecommendedUnconfigured" class="init-callout" data-od-id="preview-init-callout">
      <p class="small">
        已根据工程技术栈优先列出匹配的预览端。在项目根目录终端运行
        <code class="mono">bugpilot init</code>
        可按向导一步完成多端绑定、签名识别与自动构建开关启用；也可展开下方单项单独登记。
      </p>
      <button
        type="button"
        class="button button-secondary button-small"
        @click="copyCli('init', 'bugpilot init')"
      >
        <Check v-if="copiedKey === 'init'" :size="14" />
        <Copy v-else :size="14" />
        {{ copiedKey === 'init' ? '已复制 bugpilot init' : '复制一站式向导命令' }}
      </button>
    </div>
    <p v-else class="quiet small">
      预览构建参数、私钥与签名证书只在本机终端通过交互向导登记，网页不填写。
    </p>

    <details
      v-for="item in primaryGuides"
      :key="item.key"
      class="preview-guide"
      :class="{ 'is-recommended': item.recommended }"
      :data-od-id="item.odId"
    >
      <summary>
        <ChevronRight :size="15" class="guide-chevron" aria-hidden="true" />
        <strong>{{ item.title }}</strong>
        <span v-if="item.recommended" class="recommend-tag">推荐</span>
        <span class="badge">尚未登记</span>
      </summary>
      <div class="guide-body stack">
        <p class="quiet small">{{ item.description }}</p>
        <pre class="cli-hint mono">{{ item.command }}</pre>
        <div class="guide-actions">
          <button
            type="button"
            class="button button-secondary button-small"
            @click="copyCli(item.key, item.command)"
          >
            <Check v-if="copiedKey === item.key" :size="14" />
            <Copy v-else :size="14" />
            {{ copiedKey === item.key ? '已复制命令' : '复制命令' }}
          </button>
        </div>
      </div>
    </details>

    <details
      v-if="secondaryGuides.length"
      class="other-previews"
      data-od-id="other-unconfigured-previews"
    >
      <summary class="quiet small">
        <ChevronRight :size="14" class="guide-chevron" aria-hidden="true" />
        <span>其他端预览（{{ secondarySummary }}）</span>
      </summary>
      <div class="other-previews-body stack">
        <details
          v-for="item in secondaryGuides"
          :key="item.key"
          class="preview-guide"
          :data-od-id="item.odId"
        >
          <summary>
            <ChevronRight :size="15" class="guide-chevron" aria-hidden="true" />
            <strong>{{ item.title }}</strong>
            <span class="badge">尚未登记</span>
          </summary>
          <div class="guide-body stack">
            <p class="quiet small">{{ item.description }}</p>
            <pre class="cli-hint mono">{{ item.command }}</pre>
            <div class="guide-actions">
              <button
                type="button"
                class="button button-secondary button-small"
                @click="copyCli(item.key, item.command)"
              >
                <Check v-if="copiedKey === item.key" :size="14" />
                <Copy v-else :size="14" />
                {{ copiedKey === item.key ? '已复制命令' : '复制命令' }}
              </button>
            </div>
          </div>
        </details>
      </div>
    </details>
  </div>
</template>

<style scoped lang="scss">
.setting-section {
  border-top: 1px solid var(--border);
  padding-top: 13px;
}
.setting-section h3 {
  font-size: 15px;
}
.init-callout {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 12px;
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  background: var(--yellow-soft);
}
.init-callout p {
  margin: 0;
  flex: 1 1 280px;
}
.preview-guide {
  border: 1.5px solid var(--border);
  border-radius: var(--r);
  background: var(--paper);
}
.preview-guide.is-recommended {
  border-color: var(--ink);
  background: var(--card);
}
.preview-guide summary {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 40px;
  padding: 6px 12px;
  cursor: pointer;
  list-style: none;
  font-size: 14px;
}
.preview-guide summary::-webkit-details-marker {
  display: none;
}
.preview-guide summary .badge {
  margin-left: auto;
}
.recommend-tag {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border: 1.5px solid var(--ink);
  border-radius: 3px;
  background: var(--yellow);
  color: var(--ink);
  font-size: 11px;
  font-weight: 700;
  line-height: 1.4;
}
.guide-chevron {
  flex: none;
  transition: transform var(--motion);
}
.preview-guide[open] > summary .guide-chevron,
.other-previews[open] > summary .guide-chevron {
  transform: rotate(90deg);
}
.guide-body {
  border-top: 1px solid var(--border);
  padding: 10px 12px 12px;
  gap: 9px;
}
.cli-hint {
  margin: 0;
  padding: 8px 10px;
  background: var(--card);
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.guide-actions {
  display: flex;
  align-items: center;
}
.button-small {
  min-height: 32px;
  padding: 3px 10px;
  font-size: 13px;
}
.other-previews {
  margin-top: 2px;
}
.other-previews > summary {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 2px;
  cursor: pointer;
  list-style: none;
}
.other-previews > summary::-webkit-details-marker {
  display: none;
}
.other-previews-body {
  margin-top: 8px;
}
</style>
