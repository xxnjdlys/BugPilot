<script setup lang="ts">
import { computed, shallowRef } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { api, checked } from '../api'
import type { Project, Submission } from '../api'
import ReportForm from '../components/ReportForm.vue'
import { useMutation } from '../composables/useMutation'
import { useQuery } from '../composables/useQuery'
import { useWorkspace } from '../stores/workspace'
import { uploadAttachment } from '../uploads'

const props = defineProps<{ project: Project }>()
const router = useRouter()
const workspace = useWorkspace()
const files = shallowRef<File[]>([])
const number = shallowRef<number>()
const uploadedCount = shallowRef(0)
const awaitingImages = shallowRef(false)
const progress = shallowRef('')
const { run, pending, error } = useMutation()
const { data: provider, reload: refreshProvider } = useQuery(
  () => (props.project.enabled ? props.project.id : null),
  (pid, signal) =>
    pid
      ? checked(
          api.GET('/api/projects/{pid}/description-assist', { params: { path: { pid } }, signal }),
        )
      : Promise.resolve(null),
)

const message = computed(() => {
  if (!error.value || number.value === undefined) return progress.value
  const created = `问题 #${number.value} 已创建。`
  if (files.value.length) return `${created}还有 ${files.value.length} 张截图未上传。`
  if (awaitingImages.value && !uploadedCount.value) return `${created}未附截图，可直接重新排队。`
  if (awaitingImages.value) return `${created}截图已上传，重新排队未成功。无需再次上传。`
  return `${created}请打开问题查看详情。`
})

async function upload(pid: string, issueNumber: number) {
  let file = files.value[0]
  while (file) {
    progress.value = `问题 #${issueNumber} 已创建，正在上传第 ${uploadedCount.value + 1} 张截图…`
    await uploadAttachment(pid, issueNumber, file)
    uploadedCount.value++
    files.value = files.value.slice(1)
    file = files.value[0]
  }
  if (awaitingImages.value) {
    progress.value = uploadedCount.value ? '截图已上传，正在重新排队…' : '正在重新排队…'
    await checked(
      api.POST('/api/projects/{pid}/bugs/{number}/transition', {
        params: { path: { pid, number: issueNumber } },
        body: { action: 'retry', text: uploadedCount.value ? '截图已上传' : '不附截图，重新排队' },
      }),
    )
    awaitingImages.value = false
  }
  void workspace.loadProjects()
  await router.push({ name: 'issue', params: { pid, number: issueNumber } })
}

function submit(body: Submission) {
  void run(async () => {
    const pid = props.project.id
    const bug = await checked(
      api.POST('/api/projects/{pid}/bugs', {
        params: { path: { pid }, query: { uploading: files.value.length > 0 } },
        body,
        signal: AbortSignal.timeout(25_000),
      }),
    )
    number.value = bug.number
    awaitingImages.value = bug.status === 'more'
    await upload(pid, bug.number)
  })
}
function retry() {
  const issueNumber = number.value
  if (issueNumber !== undefined) void run(() => upload(props.project.id, issueNumber))
}
</script>

<template>
  <section class="panel report-panel" aria-labelledby="report-title" data-od-id="report-form">
    <div class="panel-head">
      <div>
        <h2 id="report-title">提交问题</h2>
        <p class="quiet small">说个大概就行，其余信息可以稍后补充。</p>
      </div>
    </div>
    <ReportForm
      v-model="files"
      :assistant="provider ? { pid: project.id, provider } : undefined"
      :pending="pending"
      :created="number !== undefined"
      :error="error"
      :progress="message"
      :awaiting-images="awaitingImages"
      @submit="submit"
      @retry="retry"
      @refresh-provider="refreshProvider"
    >
      <template #cancel>
        <RouterLink
          v-if="!pending && number !== undefined"
          class="button button-secondary"
          :to="{ name: 'issue', params: { pid: project.id, number } }"
          >查看已创建的问题</RouterLink
        >
        <RouterLink
          v-else-if="!pending"
          class="button button-secondary"
          :to="{ name: 'project', params: { pid: project.id } }"
          >取消</RouterLink
        >
      </template>
    </ReportForm>
  </section>
</template>

<style scoped>
.report-panel {
  max-width: 825px;
}
</style>
