<script setup lang="ts">
import { computed, onMounted, onUnmounted, shallowRef, useTemplateRef, watch } from 'vue'
import { api, checked } from '../api'
import { useMutation } from '../composables/useMutation'
import { IMAGE_LIMIT, uploadAttachment } from '../uploads'
import ImagePicker from './ImagePicker.vue'

const props = defineProps<{ pid: string; number: number; attachmentCount: number }>()
const emit = defineEmits<{ changed: [] }>()
const comment = shallowRef('')
const commentInvalid = shallowRef(false)
const files = shallowRef<File[]>([])
const checking = shallowRef(false)
const draggingFiles = shallowRef(false)
const picker = useTemplateRef<InstanceType<typeof ImagePicker>>('picker')
const reply = useMutation()
let dragDepth = 0

const remainingLimit = computed(() => Math.max(0, IMAGE_LIMIT - props.attachmentCount))
const canDropFiles = computed(
  () => !reply.pending.value && !checking.value && files.value.length < remainingLimit.value,
)
const acceptsDrop = computed(
  () => !reply.pending.value && !checking.value && remainingLimit.value > 0,
)

function resetFormDrag() {
  dragDepth = 0
  draggingFiles.value = false
}

watch(canDropFiles, (allowed) => {
  if (!allowed) resetFormDrag()
})

watch(files, (current) => {
  if (current.length && commentInvalid.value && comment.value.trim().length <= 12_000) {
    commentInvalid.value = false
  }
})

function hasFormFiles(event: DragEvent): boolean {
  return picker.value ? picker.value.hasDraggedFiles(event.dataTransfer) : false
}

function onFormDragEnter(event: DragEvent) {
  if (!hasFormFiles(event)) return
  event.preventDefault()
  dragDepth += 1
  draggingFiles.value = canDropFiles.value
}

function onFormDragOver(event: DragEvent) {
  if (!hasFormFiles(event)) return
  event.preventDefault()
  if (event.dataTransfer) {
    event.dataTransfer.dropEffect = acceptsDrop.value ? 'copy' : 'none'
  }
  if (dragDepth === 0) dragDepth = 1
  draggingFiles.value = canDropFiles.value
}

function onFormDragLeave(event: DragEvent) {
  if (!hasFormFiles(event)) return
  const target = event.currentTarget
  if (target instanceof HTMLElement && event.relatedTarget instanceof Node) {
    if (target.contains(event.relatedTarget)) {
      dragDepth = Math.max(1, dragDepth - 1)
    } else {
      resetFormDrag()
    }
    return
  }
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) draggingFiles.value = false
}

function onFormDrop(event: DragEvent) {
  resetFormDrag()
  if (event.defaultPrevented || !hasFormFiles(event)) return
  picker.value?.handleDrop(event)
}

onMounted(() => {
  window.addEventListener('dragend', resetFormDrag)
  window.addEventListener('blur', resetFormDrag)
})
onUnmounted(() => {
  window.removeEventListener('dragend', resetFormDrag)
  window.removeEventListener('blur', resetFormDrag)
})

const hasText = computed(() => comment.value.trim().length > 0)
const submitText = computed(() => {
  if (reply.pending.value) {
    return files.value.length ? '正在上传发送…' : '正在发送…'
  }
  if (files.value.length && hasText.value) return '发送评论并上传截图'
  if (files.value.length) return '上传截图'
  return '发送评论'
})

function submitReply() {
  if (reply.pending.value || checking.value) return
  const text = comment.value.trim()
  const hasImages = files.value.length > 0
  commentInvalid.value = (!text && !hasImages) || text.length > 12_000
  if (commentInvalid.value) return
  void reply.run(async () => {
    let changed = false
    try {
      let file = files.value[0]
      while (file) {
        await uploadAttachment(props.pid, props.number, file)
        changed = true
        files.value = files.value.slice(1)
        file = files.value[0]
      }
      if (text) {
        await checked(
          api.POST('/api/projects/{pid}/bugs/{number}/comments', {
            params: { path: { pid: props.pid, number: props.number } },
            body: { text },
            signal: AbortSignal.timeout(25_000),
          }),
        )
        comment.value = ''
        changed = true
      }
    } finally {
      if (changed) emit('changed')
    }
  })
}
</script>

<template>
  <section class="panel" aria-labelledby="reply-title" data-od-id="issue-reply">
    <div class="panel-head"><h2 id="reply-title">补充信息</h2></div>
    <div class="inset stack">
      <form
        class="form-stack reply-form"
        :class="{ 'reply-drop': draggingFiles && canDropFiles }"
        @submit.prevent="submitReply"
        @dragenter="onFormDragEnter"
        @dragover="onFormDragOver"
        @dragleave="onFormDragLeave"
        @drop="onFormDrop"
      >
        <label class="field"
          ><span>评论</span
          ><textarea
            v-model="comment"
            class="input"
            maxlength="12000"
            :aria-invalid="commentInvalid"
            :disabled="reply.pending.value"
            placeholder="补充复现情况或记录复测结果（可直接粘贴或拖入多张截图，图文一并发送）…"
            @input="commentInvalid = false"
          />
        </label>
        <ImagePicker
          ref="picker"
          v-model="files"
          :limit="remainingLimit"
          :disabled="reply.pending.value"
          @checking="checking = $event"
        />
        <p v-if="commentInvalid || reply.error.value" class="inline-error" role="alert">
          {{
            commentInvalid
              ? comment.trim().length > 12_000
                ? '评论内容不得超过 12,000 字符。'
                : '请填写评论内容或添加要上传的截图。'
              : reply.error.value
          }}
        </p>
        <div class="form-actions">
          <button
            type="submit"
            class="button button-secondary"
            :disabled="reply.pending.value || checking"
          >
            {{ submitText }}
          </button>
        </div>
      </form>
    </div>
  </section>
</template>

<style scoped>
.reply-form.reply-drop textarea.input {
  background: var(--yellow-soft);
}
</style>
