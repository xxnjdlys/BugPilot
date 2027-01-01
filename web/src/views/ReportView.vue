<script setup lang="ts">
import { ArrowLeft, ArrowRight, ArrowUpRight, ShieldAlert } from 'lucide-vue-next'
import { computed, shallowRef, watch } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { api, checked } from '../api'
import type { Project, Submission } from '../api'
import AsyncState from '../components/AsyncState.vue'
import ReportForm from '../components/ReportForm.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { useMutation } from '../composables/useMutation'
import { useQuery } from '../composables/useQuery'
import { dateText, issueTitle, statusCount } from '../presentation'
import { findSimilarIssues } from '../similarIssues'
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
const draftDescription = shallowRef('')
const draftModule = shallowRef('')
const { run, pending, error } = useMutation()
const { data: provider, reload: refreshProvider } = useQuery(
  () => props.project.id,
  (pid, signal) =>
    checked(
      api.GET('/api/projects/{pid}/description-assist', { params: { path: { pid } }, signal }),
    ),
)
const recentOpen = useQuery(
  () => props.project.id,
  async (pid, signal) => {
    const result = await checked(
      api.GET('/api/bugs', {
        params: { query: { project_id: pid, status: 'open', limit: 20 } },
        signal,
      }),
    )
    if (result && typeof result === 'object' && Array.isArray(result.bugs)) return result
    return { bugs: [], available: 0, total: 0, reporters: {}, next_cursor: '' }
  },
)

watch(
  () => props.project.id,
  () => {
    draftDescription.value = ''
    draftModule.value = ''
  },
)

const openBugs = computed(() => recentOpen.data.value?.bugs ?? [])
const openIssuesTotal = computed(() => recentOpen.data.value?.total ?? openBugs.value.length)
const similarMatches = computed(() =>
  findSimilarIssues(openBugs.value, draftDescription.value, draftModule.value, 4),
)
const displayedIssues = computed(() =>
  similarMatches.value.length ? similarMatches.value : openBugs.value.slice(0, 3),
)

const agentMode = computed(
  () =>
    Boolean(props.project.unverified?.length) ||
    props.project.repos.some((repo) => repo.verify === 'agent'),
)
const repairMetaTone = computed(() =>
  !props.project.enabled ? 'is-paused' : agentMode.value ? 'is-agent' : 'is-enabled',
)
const repairExpectation = computed(() => {
  if (!props.project.enabled) {
    return '自动修复当前已暂停。提交后问题保留在待处理队列，等待管理员恢复或手动触发修复。'
  }
  if (agentMode.value) {
    return '提交后进入待处理队列；由 Agent 在独立工作树修复并自检，仅做本地提交，不自动发布。'
  }
  return '提交后进入待处理队列；自动修复在独立工作树完成并本地提交，复测确认前不自动发布。'
})
const pendingCount = computed(() => statusCount(props.project, 'pending'))
const fixingCount = computed(() => statusCount(props.project, 'fixing'))
const retestCount = computed(() => statusCount(props.project, 'retest'))

function onDraftChange(draft: { description: string; module: string }) {
  draftDescription.value = draft.description
  draftModule.value = draft.module
}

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
  <div class="stack report-workspace">
    <div class="report-wayfinding">
      <RouterLink
        class="button button-minimal"
        :to="{ name: 'project', params: { pid: project.id } }"
      >
        <ArrowLeft :size="16" /> 返回问题列表
      </RouterLink>
      <span class="wayfinding-crumb" aria-current="page">
        <span class="wayfinding-lamp" aria-hidden="true"></span>
        <span>正在提交新问题</span>
      </span>
    </div>
    <div class="report-grid">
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
          @draft-change="onDraftChange"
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

      <aside class="report-aside" aria-label="提报参考信息">
        <section
          class="panel triage-panel triage-panel-issues"
          :class="{ 'is-matching': similarMatches.length > 0 }"
          aria-labelledby="recent-issues-title"
          data-od-id="report-triage"
        >
          <div class="panel-head triage-head">
            <div>
              <h2 id="recent-issues-title">
                {{ similarMatches.length ? '可能相关的问题' : '近期未关闭问题' }}
              </h2>
              <p class="quiet small" role="status">
                {{
                  similarMatches.length
                    ? `找到 ${similarMatches.length} 条相似问题，提交前可先确认`
                    : openIssuesTotal
                      ? `本项目现有 ${openIssuesTotal} 条未关闭问题`
                      : '当前没有未关闭问题'
                }}
              </p>
            </div>
            <span
              v-if="similarMatches.length"
              class="triage-count is-match mono"
              aria-hidden="true"
              >{{ similarMatches.length }}</span
            >
            <span v-else-if="openIssuesTotal" class="triage-count mono" aria-hidden="true">{{
              openIssuesTotal
            }}</span>
          </div>
          <AsyncState
            v-if="(recentOpen.pending.value && !recentOpen.data.value) || recentOpen.error.value"
            :pending="recentOpen.pending.value && !recentOpen.data.value"
            :error="recentOpen.error.value"
            label="正在加载近期问题…"
            @retry="recentOpen.reload"
          />
          <template v-else-if="displayedIssues.length">
            <ul class="triage-list">
              <li v-for="item in displayedIssues" :key="item.number">
                <RouterLink
                  class="triage-item"
                  :to="{ name: 'issue', params: { pid: project.id, number: item.number } }"
                  target="_blank"
                  rel="noopener"
                >
                  <div class="triage-item-top">
                    <span class="mono triage-id">#{{ item.number }}</span>
                    <StatusBadge :status="item.status" />
                    <ArrowUpRight class="quiet triage-open" :size="14" aria-hidden="true" />
                  </div>
                  <strong class="triage-title">{{ issueTitle(item.description) }}</strong>
                  <span class="quiet small triage-meta">
                    <span v-if="item.module">{{ item.module }}</span>
                    <time class="mono" :datetime="item.updated_at">{{
                      dateText(item.updated_at)
                    }}</time>
                  </span>
                </RouterLink>
              </li>
            </ul>
            <div class="triage-foot">
              <RouterLink
                class="button button-minimal"
                :to="{ name: 'project', params: { pid: project.id } }"
              >
                查看全部问题 <ArrowRight :size="15" />
              </RouterLink>
            </div>
          </template>
          <p v-else class="triage-empty quiet small">
            当前没有待跟进的未关闭问题，可以直接提交新问题。
          </p>
        </section>

        <section
          class="panel triage-panel triage-panel-expectation"
          aria-labelledby="expectation-title"
          data-od-id="report-expectation"
        >
          <div class="panel-head triage-head">
            <div>
              <h2 id="expectation-title">处理预期</h2>
              <p class="quiet small">当前队列与修复边界</p>
            </div>
          </div>
          <div class="triage-summary">
            <dl class="queue-strip" aria-label="当前队列概况">
              <div>
                <dt>待处理</dt>
                <dd class="mono">{{ pendingCount }}</dd>
              </div>
              <div>
                <dt>修复中</dt>
                <dd class="mono">{{ fixingCount }}</dd>
              </div>
              <div>
                <dt>待复测</dt>
                <dd class="mono">{{ retestCount }}</dd>
              </div>
            </dl>
            <ul class="expectation-list small">
              <li>
                <span class="expectation-lamp" :class="repairMetaTone" aria-hidden="true"></span>
                <span>{{ repairExpectation }}</span>
              </li>
              <li>
                <ShieldAlert :size="15" class="expectation-icon" aria-hidden="true" />
                <span
                  >开启自动修复时，描述、评论与截图会发给所选模型服务商；请先对账号、密钥与隐私信息脱敏。</span
                >
              </li>
            </ul>
          </div>
        </section>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.report-wayfinding {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 16px;
}
.report-wayfinding .button-minimal {
  background: transparent;
  padding-inline: 2px;
}
.wayfinding-crumb {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 13px;
  font-weight: 700;
  color: var(--ink);
}
.wayfinding-lamp {
  width: 9px;
  height: 9px;
  flex-shrink: 0;
  border: 2px solid var(--ink);
  border-radius: 2px;
  background: var(--yellow);
}
.report-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(280px, 340px);
  align-items: stretch;
  gap: 16px;
  max-width: 1180px;
}
.report-panel {
  display: flex;
  flex-direction: column;
  max-width: 825px;
  width: 100%;
  min-height: 580px;
}
.report-panel :deep(form) {
  flex: 1;
  display: flex;
  flex-direction: column;
}
.report-panel :deep(.report-description) {
  min-height: 152px;
}
.report-panel :deep(.form-actions) {
  margin-top: auto;
  padding-top: 4px;
}
.report-aside {
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-width: 0;
}
.triage-panel-issues {
  flex: 1;
  display: flex;
  flex-direction: column;
}
.triage-panel-expectation {
  flex: none;
}
.triage-head h2 {
  font-size: 16px;
}
.triage-panel.is-matching .triage-head {
  background: var(--yellow-soft);
}
.triage-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 26px;
  padding: 1px 7px;
  border: 1.5px solid var(--ink);
  border-radius: 3px;
  font-size: 12px;
  font-weight: 800;
  color: var(--ink);
  background: var(--bg);
}
.triage-count.is-match {
  background: var(--yellow);
}
.triage-list {
  margin: 0;
  padding: 0;
  list-style: none;
}
.triage-list li + li {
  border-top: 1px solid var(--border);
}
.triage-item {
  display: grid;
  gap: 4px;
  padding: 10px 17px;
  transition: background-color var(--motion);
}
.triage-item:hover {
  background: var(--yellow-soft);
}
.triage-item-top {
  display: flex;
  align-items: center;
  gap: 8px;
}
.triage-id {
  font-size: 13px;
  font-weight: 800;
  color: var(--dim);
}
.triage-open {
  margin-left: auto;
}
.triage-title {
  display: -webkit-box;
  overflow: hidden;
  overflow-wrap: anywhere;
  font-size: 14px;
  line-height: 1.4;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 1;
}
.triage-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 10px;
}
.triage-foot {
  margin-top: auto;
  padding: 4px 12px;
  border-top: 1px solid var(--border);
}
.triage-empty {
  flex: 1;
  padding: 18px 17px;
}
.triage-summary {
  display: grid;
  gap: 12px;
  padding: 13px 17px 15px;
}
.queue-strip {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  border: 2px solid var(--ink);
  border-radius: var(--r);
  background: var(--bg);
  overflow: hidden;
}
.queue-strip > div {
  display: grid;
  gap: 2px;
  padding: 7px 10px;
}
.queue-strip > div + div {
  border-left: 1.5px solid var(--ink);
}
.queue-strip dt {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.04em;
  color: var(--dim);
}
.queue-strip dd {
  font:
    800 20px/1.2 var(--font-black),
    sans-serif;
  color: var(--ink);
}
.expectation-list {
  display: grid;
  gap: 8px;
  color: var(--ink-2);
}
.expectation-list li {
  display: grid;
  grid-template-columns: 16px minmax(0, 1fr);
  align-items: start;
  gap: 8px;
}
.expectation-lamp {
  width: 10px;
  height: 10px;
  margin-top: 5px;
  justify-self: center;
  border: 2px solid var(--ink);
  border-radius: 2px;
  background: var(--surface);
}
.expectation-lamp.is-enabled {
  background: var(--lime);
}
.expectation-lamp.is-agent {
  background: var(--cyan);
}
.expectation-lamp.is-paused {
  background: linear-gradient(90deg, var(--yellow) 50%, var(--surface) 50%);
}
.expectation-icon {
  margin-top: 3px;
  color: var(--amber-ink);
}
@media (max-width: 1060px) {
  .report-grid {
    grid-template-columns: minmax(0, 1fr);
    align-items: start;
  }
  .report-panel {
    max-width: none;
    min-height: 0;
  }
  .report-panel :deep(.report-description) {
    min-height: 125px;
  }
  .triage-panel-issues {
    flex: none;
  }
}
</style>
