<script setup lang="ts">
import { shallowRef } from 'vue'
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
const comments = useMutation()
const images = useMutation()

function submitComment() {
  const text = comment.value.trim()
  commentInvalid.value = !text || text.length > 12_000
  if (commentInvalid.value) return
  void comments.run(async () => {
    await checked(
      api.POST('/api/projects/{pid}/bugs/{number}/comments', {
        params: { path: { pid: props.pid, number: props.number } },
        body: { text },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    comment.value = ''
    emit('changed')
  })
}
function upload() {
  if (!files.value.length || checking.value) return
  void images.run(async () => {
    let uploaded = false
    try {
      let file = files.value[0]
      while (file) {
        await uploadAttachment(props.pid, props.number, file)
        uploaded = true
        files.value = files.value.slice(1)
        file = files.value[0]
      }
    } finally {
      if (uploaded) emit('changed')
    }
  })
}
</script>

<template>
  <section class="panel" aria-labelledby="reply-title" data-od-id="issue-reply">
    <div class="panel-head"><h2 id="reply-title">补充信息</h2></div>
    <div class="inset stack">
      <form class="form-stack" @submit.prevent="submitComment">
        <label class="field"
          ><span>评论</span
          ><textarea
            v-model="comment"
            class="input"
            maxlength="12000"
            aria-required="true"
            :aria-invalid="commentInvalid"
            :disabled="comments.pending.value"
            placeholder="补充复现情况或记录复测结果…"
            @input="commentInvalid = false"
          />
        </label>
        <p v-if="commentInvalid || comments.error.value" class="inline-error" role="alert">
          {{ commentInvalid ? '请填写评论内容。' : comments.error.value }}
        </p>
        <div class="form-actions">
          <button type="submit" class="button button-secondary" :disabled="comments.pending.value">
            {{ comments.pending.value ? '正在发送…' : '发送评论' }}
          </button>
        </div>
      </form>
      <ImagePicker
        v-model="files"
        :limit="Math.max(0, IMAGE_LIMIT - attachmentCount)"
        :disabled="images.pending.value"
        @checking="checking = $event"
      />
      <p v-if="images.error.value" class="inline-error" role="alert">{{ images.error.value }}</p>
      <div v-if="files.length || images.pending.value" class="form-actions">
        <button
          class="button button-secondary"
          type="button"
          :disabled="images.pending.value || checking"
          @click="upload"
        >
          {{ images.pending.value ? '正在上传…' : '上传截图' }}
        </button>
      </div>
    </div>
  </section>
</template>
