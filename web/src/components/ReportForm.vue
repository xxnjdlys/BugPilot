<script setup lang="ts">
import { ArrowRight, ChevronDown } from 'lucide-vue-next'
import { reactive, shallowRef, useTemplateRef } from 'vue'
import type { Submission } from '../api'
import { priorities, priorityLabels } from '../presentation'
import { IMAGE_LIMIT } from '../uploads'
import ImagePicker from './ImagePicker.vue'

const props = defineProps<{ pending: boolean; created: boolean; error: string; progress: string }>()
const emit = defineEmits<{ submit: [body: Submission]; retry: [] }>()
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
const field = useTemplateRef<HTMLTextAreaElement>('description')
const invalid = shallowRef(false)
const checking = shallowRef(false)
const longText = 12_000
const shortText = 160

function submit() {
  if (props.pending || checking.value) return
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
      <label class="field"
        ><span>问题描述 <span class="quiet small">必填</span></span>
        <textarea
          ref="description"
          v-model="form.description"
          class="input report-description"
          name="description"
          maxlength="12000"
          placeholder="发生了什么？例如：保存设置后，页面没有更新。"
          :aria-invalid="invalid"
          :aria-describedby="invalid ? 'description-error' : undefined"
          aria-required="true"
          @input="invalid = false"
        />
        <small v-if="invalid" id="description-error" class="inline-error" role="alert"
          >请填写问题描述（最多 12,000 字符）。</small
        >
      </label>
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
          ><span>模块 <span class="quiet small">选填</span></span
          ><input
            v-model="form.module"
            class="input"
            :maxlength="shortText"
            placeholder="如：项目设置"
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
      :limit="IMAGE_LIMIT"
      @checking="checking = $event"
    />
    <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
    <p v-if="progress" class="quiet small" role="status">{{ progress }}</p>
    <div class="form-actions">
      <slot name="cancel" />
      <button class="button button-primary" type="submit" :disabled="pending || checking">
        {{
          pending ? '正在提交…' : created ? (files.length ? '继续上传' : '完成提交') : '提交问题'
        }}
        <ArrowRight v-if="!pending" :size="16" />
      </button>
    </div>
  </form>
</template>

<style scoped>
.report-description {
  min-height: 125px;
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
