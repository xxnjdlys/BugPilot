<script setup lang="ts">
import { LoaderCircle, Play } from 'lucide-vue-next'
import { computed, useId } from 'vue'
import { api, checked } from '../api'
import type { Project } from '../api'
import { useMutation } from '../composables/useMutation'
import { useToast } from '../composables/useToast'
import ToastMessage from './ToastMessage.vue'

const props = defineProps<{ project: Project }>()
const { pending, error, run } = useMutation()
const { message: toastMessage, tone: toastTone, show: showToast } = useToast()
const reasonId = useId()
const unavailable = computed(() => {
  if (props.project.blockers.length) return '处理预检阻塞项后才能运行'
  if (!props.project.enabled) return '请先在项目设置中启用自动修复'
  return ''
})

async function requestRun() {
  if (pending.value || unavailable.value) return
  await run(async () => {
    await checked(
      api.POST('/api/projects/{pid}/run', {
        params: { path: { pid: props.project.id } },
      }),
    )
  })
  // 手动运行结果用浮层 toast 提示：不占文档流，页头不会因为提示换行或跳动。
  if (error.value) showToast(error.value, 'error')
  else showToast('修复请求已排队，请等待执行。')
}
</script>

<template>
  <button
    class="button button-secondary"
    type="button"
    :disabled="pending || Boolean(unavailable)"
    :aria-describedby="unavailable ? reasonId : undefined"
    @click="requestRun"
  >
    <LoaderCircle v-if="pending" class="spinner" :size="15" />
    <Play v-else :size="15" />
    {{ pending ? '正在请求…' : '立即请求修复' }}
  </button>
  <p v-if="unavailable" :id="reasonId" class="manual-run-message quiet small">
    {{ unavailable }}
  </p>
  <ToastMessage :message="toastMessage" :tone="toastTone" />
</template>

<style scoped>
.manual-run-message {
  flex-basis: 100%;
  margin: 0;
  text-align: right;
}
@media (max-width: 600px) {
  .manual-run-message {
    text-align: left;
  }
}
</style>
