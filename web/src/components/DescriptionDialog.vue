<script setup lang="ts">
import { Check, MessageCircleQuestionMark, X } from 'lucide-vue-next'
import { computed, onBeforeUnmount, onMounted, shallowRef, useTemplateRef } from 'vue'
import { api, ApiError, checked, type DescriptionDraft } from '../api'
import { useMutation } from '../composables/useMutation'
import { combineAbortSignals } from '../presentation'

const props = defineProps<{ pid: string; provider: string; description: string }>()
const emit = defineEmits<{ apply: [text: string]; dismiss: [refresh: boolean] }>()
const dialog = useTemplateRef<HTMLDialogElement>('dialog')
const original = props.description
const controller = new AbortController()
const { pending, error, run } = useMutation()
const refresh = shallowRef(false)
const draft = shallowRef('')
const question = shallowRef<DescriptionDraft['question']>()
const answer = shallowRef<string>()
const valid = computed(() => !!draft.value.trim() && draft.value.length <= 12000)

function generate() {
  void run(async () => {
    try {
      const result = await checked(
        api.POST('/api/projects/{pid}/description-assist', {
          params: { path: { pid: props.pid } },
          body: { provider: props.provider, description: original },
          signal: combineAbortSignals(controller.signal, 12_000),
        }),
      )
      draft.value = result.description
      question.value = result.question
    } catch (cause) {
      refresh.value = cause instanceof ApiError && cause.status === 409
      throw cause
    }
  })
}

// Only replace our own answer. Once edited by hand, the line belongs to the user.
function choose(text: string) {
  const previous = answer.value
  const next = text === previous ? undefined : text
  const line = next ? '\n【补充】' + next : ''
  if (previous) {
    draft.value = draft.value.replace('\n【补充】' + previous, () => line)
  } else {
    draft.value = draft.value.trimEnd() + line
  }
  answer.value = next
}

function edit() {
  if (answer.value && !draft.value.includes('\n【补充】' + answer.value)) {
    question.value = null
  }
}

onMounted(() => {
  dialog.value?.showModal()
  generate()
})
onBeforeUnmount(() => {
  controller.abort()
  dialog.value?.close()
})
</script>

<template>
  <dialog
    ref="dialog"
    aria-labelledby="draft-title"
    class="panel draft-dialog"
    @cancel.prevent="emit('dismiss', refresh)"
  >
    <header class="panel-head">
      <img src="../assets/description-helper.svg" alt="" width="46" height="40" />
      <h2 id="draft-title">{{ pending || error ? '整理问题描述' : '整理好了，看看对不对' }}</h2>
      <button
        type="button"
        class="button button-minimal button-icon"
        aria-label="关闭并保留原文"
        @click="emit('dismiss', refresh)"
      >
        <X :size="20" />
      </button>
    </header>
    <div class="form-stack inset">
      <div class="original small">
        <strong>你的原话</strong>
        <p class="quiet pre-wrap">{{ original }}</p>
      </div>
      <p v-if="pending" role="status">正在整理你的描述…</p>
      <p v-else-if="error" class="inline-error" role="alert">{{ error }}</p>
      <template v-else>
        <div class="field">
          <div class="draft-label">
            <label for="description-draft">整理后的描述 <small>可编辑</small></label>
            <span class="quiet small">首行用作问题标题</span>
          </div>
          <textarea
            id="description-draft"
            v-model="draft"
            class="input"
            maxlength="12000"
            rows="6"
            :aria-invalid="!valid"
            @input="edit"
          />
          <small v-if="!valid" class="inline-error" role="alert"
            >描述不能为空或超过 12,000 字符。</small
          >
        </div>
        <div v-if="question" class="question stack" role="group" aria-labelledby="draft-question">
          <p id="draft-question">
            <MessageCircleQuestionMark :size="16" />
            <strong>{{ question.text }}</strong> <span class="small">选填</span>
          </p>
          <div class="toolbar">
            <button
              v-for="choice in question.choices"
              :key="choice.text"
              type="button"
              class="button"
              :aria-pressed="answer === choice.text"
              @click="choose(choice.text)"
            >
              {{ choice.label }}
            </button>
            <button type="button" class="button" :aria-pressed="answer === ''" @click="choose('')">
              不确定
            </button>
          </div>
        </div>
      </template>
      <div class="form-actions">
        <button type="button" class="button button-secondary" @click="emit('dismiss', refresh)">
          保留原文
        </button>
        <button
          v-if="error && !refresh"
          type="button"
          class="button button-primary"
          @click="generate"
        >
          重试
        </button>
        <button
          v-else-if="!pending && !error"
          type="button"
          class="button button-primary"
          :disabled="!valid || original !== description"
          @click="emit('apply', draft.trim())"
        >
          <Check :size="16" /> 填入描述
        </button>
      </div>
    </div>
  </dialog>
</template>

<style scoped>
.draft-dialog {
  width: min(554px, calc(100% - 26px));
  max-height: calc(100dvh - 28px);
  margin: auto;
  padding: 0;
  color: var(--ink);
  overscroll-behavior: contain;
}
.draft-dialog::backdrop {
  background: rgba(17, 17, 17, 0.5);
}
.panel-head {
  background: var(--bg);
  padding: 10px 14px;
  flex-wrap: nowrap;
}
.panel-head h2 {
  flex: 1;
  font-size: 18px;
}
.panel-head .button {
  background: transparent;
}
.input {
  field-sizing: content;
  min-height: 10rem;
  max-height: min(22rem, 42dvh);
}
.original {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 4px 12px;
}
.original p {
  max-height: 7em;
  overflow: auto;
  overflow-wrap: anywhere;
}
.draft-label {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
}
.draft-label label {
  font-weight: 700;
}
.question {
  padding: 12px;
  gap: 10px;
  border-radius: var(--r);
  background: var(--yellow-soft);
  overflow-wrap: anywhere;
}
.question svg {
  vertical-align: text-bottom;
  margin-right: 5px;
}
.question .button {
  white-space: normal;
  max-width: 100%;
  padding: 4px 10px;
  font-size: 13px;
}
.question .button[aria-pressed='true'] {
  background: var(--ink);
  color: var(--surface);
}
@media (max-width: 470px) {
  .original {
    grid-template-columns: minmax(0, 1fr);
  }
  .panel-head,
  .inset {
    padding: 12px;
  }
  .panel-head h2 {
    font-size: 16px;
  }
  .panel-head {
    gap: 5px;
  }
  .panel-head img {
    width: 36px;
    height: auto;
  }
}
</style>
