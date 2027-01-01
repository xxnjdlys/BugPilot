<script setup lang="ts">
import { ArrowRight, Check, ChevronDown, Undo2 } from 'lucide-vue-next'
import { computed, reactive, shallowRef, useTemplateRef, watch } from 'vue'
import type { Submission } from '../api'
import { priorities, priorityLabels } from '../presentation'
import { IMAGE_LIMIT } from '../uploads'
import DescriptionDialog from './DescriptionDialog.vue'
import ImagePicker from './ImagePicker.vue'

const props = defineProps<{
  pending: boolean
  created: boolean
  awaitingImages?: boolean
  maxImages?: number
  error: string
  progress: string
  assistant?: { pid: string; provider: string } | undefined
}>()
const emit = defineEmits<{
  submit: [body: Submission]
  retry: []
  refreshProvider: []
  draftChange: [draft: { description: string; module: string }]
}>()
const files = defineModel<File[]>({ required: true })
const form = reactive({
  description: '',
  priority: 2 as (typeof priorities)[number],
  module: '',
  device: '',
  version: '',
  steps: '',
  expected: '',
})
watch(
  () => [form.description, form.module] as const,
  ([description, module]) => emit('draftChange', { description, module }),
)
const field = useTemplateRef<HTMLTextAreaElement>('description')
const invalid = shallowRef(false)
const checking = shallowRef(false)
const assisting = shallowRef<typeof props.assistant>()
const showExample = shallowRef(false)
const original = shallowRef<string>()
const submitLabel = computed(() => {
  if (props.pending) return '正在提交…'
  if (!props.created) return '提交问题'
  if (files.value.length) return '继续上传'
  return props.awaitingImages ? '重试排队' : '查看问题'
})
const longText = 12_000
const shortText = 160

function openAssistant() {
  if (!form.description.trim()) {
    showExample.value = true
    invalid.value = false
    field.value?.focus()
    return
  }
  assisting.value = props.assistant
}

function descriptionChanged() {
  original.value = undefined
  invalid.value = false
  showExample.value = false
}

function applyDraft(text: string) {
  assisting.value = undefined
  if (text !== form.description) {
    original.value = form.description
    form.description = text
    invalid.value = false
  }
}

function undoDraft() {
  if (original.value === undefined) return
  form.description = original.value
  descriptionChanged()
  field.value?.focus()
}

function dismissAssistant(refresh: boolean) {
  assisting.value = undefined
  if (refresh) emit('refreshProvider')
}

function insertHint(snippet: string) {
  descriptionChanged()
  const el = field.value
  const current = form.description
  if (!el) {
    form.description = current ? `${current}\n${snippet}` : snippet
    return
  }
  const start = el.selectionStart ?? current.length
  const end = el.selectionEnd ?? current.length
  const prefix = start > 0 && current[start - 1] !== '\n' ? '\n' : ''
  const inserted = `${prefix}${snippet}`
  form.description = current.slice(0, start) + inserted + current.slice(end)
  requestAnimationFrame(() => {
    const pos = start + inserted.length
    el.focus()
    el.setSelectionRange(pos, pos)
  })
}

function submit() {
  if (props.pending || checking.value || assisting.value) return
  if (props.created) {
    emit('retry')
    return
  }
  const description = form.description.trim()
  invalid.value = !description || description.length > longText
  if (invalid.value) {
    field.value?.focus()
    return
  }
  emit('submit', {
    description,
    priority: form.priority,
    module: form.module.trim(),
    device: form.device.trim(),
    version: form.version.trim(),
    steps: form.steps.trim(),
    expected: form.expected.trim(),
  })
}
</script>

<template>
  <form class="form-stack inset" @submit.prevent="submit">
    <fieldset class="form-stack" :disabled="pending || created">
      <div class="field">
        <div class="description-heading">
          <label for="report-description">问题描述 <span class="quiet small">必填</span></label>
          <template v-if="assistant && !created">
            <span id="recipient" class="quiet small recipient"
              >整理时只把描述发给 {{ assistant.provider }}</span
            >
            <button
              class="button assist-button"
              type="button"
              aria-haspopup="dialog"
              aria-describedby="recipient"
              @click="openAssistant"
            >
              <img src="../assets/description-helper.svg" alt="" width="40" height="35" />
              AI 帮我整理
            </button>
          </template>
        </div>
        <textarea
          id="report-description"
          ref="description"
          v-model="form.description"
          class="input report-description"
          name="description"
          maxlength="12000"
          placeholder="刚才做了什么？哪里和你想的不一样？记得页面、按钮原文或报错的话，也可以一起写下。"
          :aria-invalid="invalid"
          :aria-describedby="invalid ? 'description-error' : 'description-hint'"
          aria-required="true"
          @input="descriptionChanged"
        />
        <small v-if="invalid" id="description-error" class="inline-error" role="alert"
          >请填写问题描述（最多 12,000 字符）。</small
        >
        <p v-else-if="showExample" class="draft-notice small" role="status">
          先随便说一句吧，比如「我只点了一下发送，朋友却收到了两条消息」。
        </p>
        <div v-else-if="original !== undefined && !created" class="draft-notice small">
          <span role="status"><Check :size="16" /> 已填入描述，尚未提交</span>
          <button type="button" class="button button-minimal" @click="undoDraft">
            <Undo2 :size="15" /> 撤销
          </button>
        </div>
        <div id="description-hint" class="location-hints">
          <span class="quiet small">快捷补充定位线索（选填）：</span>
          <button
            type="button"
            class="button button-minimal hint-chip"
            @click="insertHint('所在页面/路由：')"
          >
            + 页面/路由
          </button>
          <button
            type="button"
            class="button button-minimal hint-chip"
            @click="insertHint('涉及文案/图标/组件：')"
          >
            + 文案/图标资源
          </button>
        </div>
      </div>
      <div class="form-grid">
        <label class="field"
          ><span>优先级</span
          ><select v-model="form.priority" class="input">
            <option v-for="value in priorities" :key="value" :value="value">
              P{{ value }} · {{ priorityLabels[value] }}
            </option>
          </select></label
        >
        <label class="field"
          ><span>模块 / 页面路径 <span class="quiet small">选填</span></span
          ><input
            v-model="form.module"
            class="input"
            :maxlength="shortText"
            placeholder="如：项目设置、/settings 或 logo.svg"
        /></label>
      </div>
      <details class="report-optional">
        <summary>
          <ChevronDown :size="16" /> 补充复现信息 <span class="quiet small">选填</span>
        </summary>
        <div class="form-stack optional-fields">
          <div class="form-grid">
            <label class="field"
              ><span>遇到问题的版本</span
              ><input
                v-model="form.version"
                class="input"
                :maxlength="shortText"
                placeholder="如：1.4.2"
            /></label>
            <label class="field"
              ><span>设备 / 环境</span
              ><input
                v-model="form.device"
                class="input"
                :maxlength="shortText"
                placeholder="如：iPhone / Safari"
            /></label>
          </div>
          <label class="field"
            ><span>复现步骤</span
            ><textarea v-model="form.steps" class="input" :maxlength="longText" />
          </label>
          <label class="field"
            ><span>期望结果</span
            ><textarea v-model="form.expected" class="input" :maxlength="longText" />
          </label>
        </div>
      </details>
    </fieldset>
    <ImagePicker
      v-model="files"
      :disabled="pending"
      :limit="Math.max(0, maxImages ?? IMAGE_LIMIT)"
      @checking="checking = $event"
    />
    <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
    <p v-if="progress" class="quiet small" role="status">{{ progress }}</p>
    <div class="form-actions">
      <slot name="cancel" />
      <button class="button button-primary" type="submit" :disabled="pending || checking">
        {{ submitLabel }}
        <ArrowRight v-if="!pending" :size="16" />
      </button>
    </div>
  </form>
  <DescriptionDialog
    v-if="assisting"
    :pid="assisting.pid"
    :provider="assisting.provider"
    :description="form.description"
    @dismiss="dismissAssistant"
    @apply="applyDraft"
  />
</template>

<style scoped>
.description-heading,
.draft-notice,
.draft-notice span {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 12px;
}
.description-heading label {
  font-weight: 700;
}
.recipient {
  margin-left: auto;
  overflow-wrap: anywhere;
}
.assist-button {
  padding: 2px 11px 2px 6px;
  background: var(--yellow);
}
.draft-notice {
  justify-content: space-between;
  padding: 6px 10px;
  border-radius: var(--r);
  background: var(--yellow-soft);
}
.draft-notice span {
  gap: 6px;
}
@media (max-width: 600px), (min-width: 1061px) and (max-width: 1200px) {
  .description-heading {
    justify-content: space-between;
    column-gap: 4px;
  }
  .assist-button {
    font-size: 13px;
    padding-inline: 5px 9px;
    gap: 4px;
  }
  .recipient {
    order: 1;
    width: 100%;
    text-align: right;
  }
}
.report-description {
  min-height: 100px;
  height: clamp(125px, 19vh, 22rem);
  overflow-y: auto;
}
@media (min-width: 1061px) {
  .form-stack {
    gap: 12px;
  }
  .form-stack :deep(.picker-top) {
    flex-wrap: nowrap;
  }
}
@media (min-width: 1061px) and ((max-height: 899px) or (max-width: 1399px)) {
  .form-stack {
    gap: 8px;
  }
  .inset {
    padding: 10px 16px;
  }
  .report-description {
    height: clamp(100px, 100vh - 650px, 171px);
  }
  .form-stack :deep(.picker) {
    padding-block: 6px;
  }
}
.location-hints {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.hint-chip {
  font-size: 12px;
  min-height: 26px;
  padding: 2px 8px;
}
.report-optional {
  border: 2px solid var(--ink);
  border-radius: var(--r-c);
  background: var(--surface);
}
.report-optional summary {
  font-weight: 700;
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 40px;
  padding: 6px 9px;
  cursor: pointer;
  list-style: none;
}
.report-optional summary::-webkit-details-marker {
  display: none;
}
.report-optional:not([open]) summary svg {
  transform: rotate(-90deg);
}
.optional-fields {
  padding: 7px 12px 12px;
}
</style>
