<script setup lang="ts">
import { computed } from 'vue'
import QrFigure from './QrFigure.vue'

// 微信预览码：只登记微信的卡与统一卡共用。这里只给出微信的文案，放大与保存在通用的二维码图里。
const props = defineProps<{
  url: string
  runId: number
  generatedAt: string
  placeholder?: boolean
  unavailableText?: string
  retryable?: boolean
}>()
// 占位出码时图注与替代文本直接说明不可扫码，避免被当成可用预览码。
const caption = computed(() => (props.placeholder ? '占位二维码，不可扫码' : '用微信扫一扫'))
const alt = computed(() =>
  props.placeholder ? '占位二维码：未上传微信，不可扫码' : '微信预览二维码',
)
</script>

<template>
  <QrFigure
    :url="url"
    :stamp="generatedAt"
    :caption="caption"
    :alt="alt"
    :filename="`微信预览-${runId}.png`"
    title="微信预览二维码"
    :unavailable-text="unavailableText"
    :retryable="retryable"
  >
    <template #subject
      >微信预览 <span class="mono">#{{ runId }}</span></template
    >
  </QrFigure>
</template>
