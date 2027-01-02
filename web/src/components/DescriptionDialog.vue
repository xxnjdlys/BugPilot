<script setup lang="ts">
import { Check, MessageCircleQuestionMark, X } from 'lucide-vue-next'
import { computed, nextTick, onBeforeUnmount, onMounted, shallowRef, useTemplateRef } from 'vue'
import { api, ApiError, checked, type DescriptionDraft } from '../api'
import { useMutation } from '../composables/useMutation'
import { combineAbortSignals } from '../presentation'

const requestTimeoutMs = 65_000
const slowHintDelayMs = 6_000

const props = defineProps<{ pid: string; provider: string; description: string }>()
const emit = defineEmits<{ apply: [text: string]; dismiss: [refresh: boolean] }>()
const dialog = useTemplateRef<HTMLDialogElement>('dialog')
const draftInput = useTemplateRef<HTMLTextAreaElement>('draftInput')
const original = props.description
const controller = new AbortController()
const { pending, error, run } = useMutation()
const slow = shallowRef(false)
let slowTimer: ReturnType<typeof setTimeout> | undefined
const refresh = shallowRef(false)
const draft = shallowRef('')
const needsDetails = shallowRef(false)
const title = computed(() => {
  if (pending.value || error.value) return '整理问题描述'
  return needsDetails.value ? '再补充一点细节' : '整理好了，看看对不对'
})
const question = shallowRef<DescriptionDraft['question']>()
const choices = computed(() =>
  question.value?.choices.filter(
    (choice) => !['不确定', '不知道', '不清楚'].includes(choice.label),
  ),
)
const answer = shallowRef<string>()
const valid = computed(() => !!draft.value.trim() && draft.value.length <= 12000)

function clearSlowTimer() {
  if (slowTimer !== undefined) {
    clearTimeout(slowTimer)
    slowTimer = undefined
  }
  slow.value = false
}

function generate() {
  if (pending.value) return
  answer.value = undefined
  clearSlowTimer()
  slowTimer = setTimeout(() => {
    slow.value = true
  }, slowHintDelayMs)
  void run(async () => {
    try {
      const result = await checked(
        api.POST('/api/projects/{pid}/description-assist', {
          params: { path: { pid: props.pid } },
          body: { provider: props.provider, description: original },
          signal: combineAbortSignals(controller.signal, requestTimeoutMs),
        }),
      )
      draft.value = result.description
      needsDetails.value = !!result.needs_details
      question.value = result.question
    } catch (cause) {
      refresh.value = cause instanceof ApiError && cause.status === 409
      throw cause
    } finally {
      clearSlowTimer()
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
  if (next) {
    void nextTick(() => {
      if (draftInput.value) draftInput.value.scrollTop = draftInput.value.scrollHeight
    })
  }
}

function edit() {
  if (answer.value && !draft.value.includes('\n【补充】' + answer.value)) {
    question.value = null
    answer.value = undefined
  }
}

onMounted(() => {
  dialog.value?.showModal()
  generate()
})
onBeforeUnmount(() => {
  clearSlowTimer()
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
      <h2 id="draft-title">{{ title }}</h2>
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
      <details class="original small">
        <summary>查看原文</summary>
        <p class="quiet pre-wrap">{{ original }}</p>
      </details>
      <p v-if="pending" class="status" role="status">
        {{ slow ? '模型响应较慢，仍在整理中…也可先点「保留原文」' : '正在整理你的描述…' }}
      </p>
      <p v-else-if="error" class="status inline-error" role="alert">{{ error }}</p>
      <template v-else>
        <div class="field">
          <div class="draft-label">
            <label for="description-draft">
              {{ needsDetails ? '问题描述' : '整理后的描述' }} <small>可编辑</small>
            </label>
            <span class="quiet small">首行用作问题标题</span>
          </div>
          <textarea
            id="description-draft"
            ref="draftInput"
            v-model="draft"
            class="input"
            maxlength="12000"
            rows="3"
            :aria-invalid="!valid"
            @input="edit"
          />
          <small v-if="!valid" class="inline-error" role="alert"
            >描述不能为空或超过 12,000 字符。</small
          >
        </div>
        <div
          v-if="question && choices?.length"
          class="question stack"
          role="group"
          aria-labelledby="draft-question"
        >
          <p id="draft-question">
            <MessageCircleQuestionMark :size="16" />
            <strong>{{ question.text }}</strong> <span class="small">选填</span>
          </p>
          <div class="toolbar">
            <button
              v-for="choice in choices"
              :key="choice.text"
              type="button"
              class="button"
              :title="choice.text"
              :aria-pressed="answer === choice.text"
              @click="choose(choice.text)"
            >
              {{ choice.label }}
            </button>
            <button type="button" class="button" :aria-pressed="answer === ''" @click="choose('')">
              不确定
            </button>
          </div>
          <p v-if="answer" class="quiet small answer-preview">已补充：{{ answer }}</p>
        </div>
        <p v-else-if="needsDetails" class="quiet small">
          AI 保留了原文。可以补充一下做了什么、看到了什么，以及希望有什么变化。
        </p>
      </template>
    </div>
    <footer class="form-actions inset">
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
        v-else-if="!error"
        type="button"
        class="button button-primary"
        :disabled="pending || !valid || original !== description"
        @click="emit('apply', draft.trim())"
      >
        <Check :size="16" /> 填入描述
      </button>
    </footer>
  </dialog>
</template>

<style scoped>
.draft-dialog {
  width: min(554px, calc(100% - 26px));
  height: 540px;
  max-height: calc(100dvh - 28px);
  margin: auto;
  padding: 0;
  color: var(--ink);
}
.draft-dialog[open] {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr) auto;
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
.form-stack {
  grid-template-rows: auto 1fr;
  overflow: auto;
  overscroll-behavior: contain;
}
.status {
  place-self: center;
}
.field {
  grid-template-rows: auto 1fr;
}
.input {
  height: 100%;
  resize: none;
}
.original summary {
  cursor: pointer;
  font-weight: 700;
}
.original p {
  margin-top: 6px;
  max-height: 7em;
  overflow: auto;
}
.form-actions {
  border-top: 1px solid var(--line-soft);
}
.form-actions .button-primary {
  min-width: 112px;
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
.answer-preview {
  margin: 0;
  line-height: 1.45;
}
@media (max-width: 720px) {
  .form-stack {
    gap: 10px;
  }
  .original summary {
    line-height: 44px;
  }
}
@media (max-width: 470px) {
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
