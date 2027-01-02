<script setup lang="ts">
import { ArrowLeft, ChevronDown, CircleX, Copy, GitMerge, RefreshCw } from 'lucide-vue-next'
import { computed, nextTick, shallowRef, useTemplateRef, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { ApiError, api, checked } from '../api'
import type { BuildPreview, MergeConflict, Project, Transition } from '../api'
import { isBuilding, type PlatformKey, testVersionLabels } from '../buildPlatforms'
import AsyncState from '../components/AsyncState.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import IssueActions from '../components/IssueActions.vue'
import IssueBuildPreview from '../components/IssueBuildPreview.vue'
import IssueDescription from '../components/IssueDescription.vue'
import IssuePreview from '../components/IssuePreview.vue'
import IssueWechatPreview from '../components/IssueWechatPreview.vue'
import IssueReply from '../components/IssueReply.vue'
import IssueTimeline from '../components/IssueTimeline.vue'
import RunRecord from '../components/RunRecord.vue'
import StatusBadge from '../components/StatusBadge.vue'
import ToastMessage from '../components/ToastMessage.vue'
import { useMutation } from '../composables/useMutation'
import { usePackageScan } from '../composables/usePackageScan'
import { useQuery } from '../composables/useQuery'
import { useToast } from '../composables/useToast'
import { useVisibleRefresh } from '../composables/useVisibleRefresh'
import { copyIssueDetail } from '../issueCopy'
import { paginationQuery, parsePage, parsePageSize } from '../pagination'
import { canAdminClose, dateText, priorityLabels } from '../presentation'
import { useWorkspace } from '../stores/workspace'
import { uploadAttachment } from '../uploads'

const props = defineProps<{ project: Project }>()
const route = useRoute()
const fromWorkspace = computed(() => route.query?.from === 'issues')
const listPagingQuery = computed(() =>
  paginationQuery(parsePage(route.query?.page), parsePageSize(route.query?.size)),
)
const listTarget = computed(() => {
  if (fromWorkspace.value) {
    return {
      name: 'issues',
      query: {
        ...(route.query?.status !== undefined && { status: route.query.status }),
        ...listPagingQuery.value,
      },
    }
  }
  return {
    name: 'project',
    params: { pid: props.project.id },
    ...(Object.keys(listPagingQuery.value).length && { query: listPagingQuery.value }),
  }
})
const workspace = useWorkspace()
const number = computed(() => Number(route.params.number))
const detail = useQuery(number, (issueNumber, signal) =>
  checked(
    api.GET('/api/projects/{pid}/bugs/{number}', {
      params: { path: { pid: props.project.id, number: issueNumber } },
      signal,
    }),
  ),
)
const transition = useMutation()
const detailTitle = shallowRef<HTMLHeadingElement>()
const attachments = computed(
  () => detail.data.value?.events.filter((event) => event.attachment_id != null).length ?? 0,
)
const runs = computed(() => [...(detail.data.value?.runs ?? [])].sort((a, b) => b.id - a.id))
const recentRunLimit = 5
const showAllRuns = shallowRef(false)
const visibleRuns = computed(() =>
  showAllRuns.value ? runs.value : runs.value.slice(0, recentRunLimit),
)
const progress = computed(() => detail.data.value?.conflict_progress)
const manuallyMerged = computed(
  () =>
    detail.data.value?.bug.status === 'closed' &&
    detail.data.value.merge_hint === 'manually_merged',
)
const latestMerge = computed(() =>
  runs.value.find(
    (run) => run.stage === 'merge' && (!progress.value || run.id === progress.value.merge_id),
  ),
)
const conflict = shallowRef<MergeConflict>()
const preflight = useMutation()
const conflictId = computed(() => {
  const current = detail.data.value
  return workspace.user?.admin &&
    !workspace.user.preview &&
    !manuallyMerged.value &&
    current?.bug.status === 'closed' &&
    latestMerge.value?.result === 'manual' &&
    latestMerge.value.id === current.conflict_run_id
    ? current.conflict_run_id
    : undefined
})
function checkConflict(id: number) {
  const path = { pid: props.project.id, number: number.value }
  void preflight.run(async () => {
    const plan = await checked(
      api.GET('/api/projects/{pid}/bugs/{number}/merge-conflict', {
        params: { path, query: { run_id: id } },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    if (
      path.pid === props.project.id &&
      path.number === number.value &&
      plan.run_id === conflictId.value
    ) {
      transition.error.value = ''
      conflict.value = plan
    }
  })
}
function startConflictRepair() {
  if (!conflict.value || conflict.value.run_id !== conflictId.value) return
  change({
    action: 'resolve_conflict',
    expected_run_id: conflict.value.run_id,
    expected_revision: conflict.value.revision,
  })
}
watch([number, () => props.project.id, conflictId], () => {
  conflict.value = undefined
  preflight.error.value = ''
})
const cancelMergeId = shallowRef<number>()
function askCancelMerge(id: number) {
  transition.error.value = ''
  cancelMergeId.value = id
}
function confirmCancelMerge() {
  if (cancelMergeId.value !== undefined) {
    change({ action: 'cancel_merge', expected_run_id: cancelMergeId.value })
  }
}
watch(
  [number, () => props.project.id, () => latestMerge.value?.result, () => latestMerge.value?.id],
  () => {
    cancelMergeId.value = undefined
  },
)
// 只登记微信的项目沿用线上微信卡；其余登记了端的项目用统一的构建预览卡。
const wechatEntry = computed(() => {
  const [first, second] = detail.data.value?.preview?.platforms ?? []
  return !second && first?.platform === 'wechat' ? first : undefined
})
const buildPlatforms = computed(() =>
  wechatEntry.value ? [] : (detail.data.value?.preview?.platforms ?? []),
)
// 构建命令的登记状态只对管理员返回；成员拿不到，卡片按不能构建处理。
const buildReady = computed(() => ({
  android: workspace.user?.admin === true && props.project.android?.build_ready === true,
  ios: workspace.user?.admin === true && props.project.ios?.build_ready === true,
}))
// 「测试版本」列出全部就绪的端；发布复测或单槽预览提供验收时沿用问题上的文字。
const testVersions = computed(() =>
  detail.data.value
    ? testVersionLabels(detail.data.value.preview, detail.data.value.bug.test_version)
    : [],
)
const focusedPlatform = shallowRef<PlatformKey | null>(null)
watch(number, () => (focusedPlatform.value = null))
usePackageScan(
  number,
  () => detail.data.value?.preview?.platforms,
  (entry) => {
    if (entry.platform === 'ios') focusedPlatform.value = 'ios'
  },
)
const actions = useTemplateRef<InstanceType<typeof IssueActions>>('actions')
const showAdminClose = computed(() =>
  detail.data.value
    ? canAdminClose(detail.data.value.bug, workspace.user) &&
      (!progress.value ||
        (detail.data.value.bug.status === 'retest'
          ? detail.data.value.bug.reporter_id === workspace.user?.id
          : !detail.data.value.preview?.commit))
    : false,
)
function openCloseDialog(event: Event) {
  actions.value?.choose('close', event)
}
// 统一卡里的按钮走「处理问题」的同一个确认弹窗。
function onBuildAction(payload: {
  action: Transition['action']
  platform?: BuildPreview['platform']
  event: Event
}) {
  actions.value?.choose(payload.action, payload.event, payload.platform)
}
const pollingMs = computed(() => {
  const preview = detail.data.value?.preview
  const status = preview?.status
  const merge = latestMerge.value?.result
  const bugStatus = detail.data.value?.bug.status
  const intervals: number[] = []
  if (bugStatus === 'pending') intervals.push(10000)
  if (bugStatus === 'fixing') intervals.push(5000)
  if (status === 'starting') intervals.push(2000)
  const refreshing = (preview?.platforms ?? []).some(
    (entry) => entry.platform === 'wechat' && entry.wechat?.qr_refreshing,
  )
  if ((preview?.platforms ?? []).some(isBuilding) || refreshing) intervals.push(5000)
  if (merge === 'queued' || merge === 'running') intervals.push(2000)
  else if (merge === 'waiting') intervals.push(10000)
  else if (
    bugStatus === 'closed' &&
    (merge === 'manual' || (!merge && runs.value.some((run) => run.result === 'modified')))
  )
    intervals.push(15000)
  return intervals.length ? Math.min(...intervals) : 0
})
useVisibleRefresh(pollingMs, () => {
  if (!detail.pending.value && !transition.pending.value) detail.reloadSilent()
})
const flashingHead = shallowRef(false)
let flashTimer: ReturnType<typeof setTimeout> | undefined
watch(
  () => detail.data.value?.bug.status,
  (next, before) => {
    if (!next || !before || next === before) return
    flashingHead.value = true
    if (flashTimer) clearTimeout(flashTimer)
    flashTimer = setTimeout(() => {
      flashingHead.value = false
    }, 900)
  },
)
function change(body: Transition, files?: File[]) {
  void transition.run(async () => {
    if (files?.length) {
      while (files.length) {
        const next = files[0]
        if (!next) break
        await uploadAttachment(props.project.id, number.value, next)
        files.shift()
      }
    }
    const bug = await checked(
      api.POST('/api/projects/{pid}/bugs/{number}/transition', {
        params: { path: { pid: props.project.id, number: number.value } },
        body,
        signal: AbortSignal.timeout(25_000),
      }),
    ).catch((cause: unknown) => {
      if (
        (body.expected_run_id !== undefined || body.expected_revision !== undefined) &&
        cause instanceof ApiError &&
        cause.status === 409
      ) {
        cancelMergeId.value = undefined
        conflict.value = undefined
        detail.reload()
        showToast(cause.message, 'error')
      }
      throw cause
    })
    if (body.action === 'close' && bug.status === 'pending') {
      showToast('相关文件已更新，正在准备新的复测版本。', 'info')
    }
    if (body.action === 'cancel_merge') cancelMergeId.value = undefined
    if (body.action === 'resolve_conflict') {
      conflict.value = undefined
      showToast('冲突修复已排队，完成后需由原提报人重新复测。', 'info')
    }
    if (detail.data.value) detail.data.value = { ...detail.data.value, bug }
    detail.reloadSilent()
    void workspace.loadProjects({ silent: true })
    await nextTick()
    detailTitle.value?.focus({ preventScroll: true })
  })
}
const copying = shallowRef(false)
// 复制结果用浮层 toast 提示：不占文档流，工具栏下方的内容不会跳动。
const { message: toastMessage, tone: toastTone, show: showToast } = useToast()
async function copyDetail() {
  const data = detail.data.value
  if (!data || copying.value) return
  copying.value = true
  try {
    const outcome = await copyIssueDetail(data.bug, data.events)
    const hasScreenshots = data.events.some((event) => event.attachment_id != null)
    showToast(
      {
        rich: '已复制详情和截图。',
        plain: hasScreenshots ? '已复制详情文字（截图未包含）。' : '已复制详情。',
        failed: '无法访问剪贴板，请手动复制。',
      }[outcome],
      outcome === 'failed' ? 'error' : 'info',
    )
  } finally {
    copying.value = false
  }
}
</script>

<template>
  <div class="stack">
    <div class="issue-detail-toolbar">
      <RouterLink class="button button-minimal" :to="listTarget">
        <ArrowLeft :size="16" /> {{ fromWorkspace ? '返回筛选结果' : '返回问题列表' }}
      </RouterLink>
      <div class="toolbar-actions">
        <button
          v-if="showAdminClose"
          class="button button-secondary"
          type="button"
          :disabled="transition.pending.value"
          aria-haspopup="dialog"
          @click="openCloseDialog"
        >
          <CircleX :size="15" /> 关闭问题
        </button>
        <button
          class="button button-secondary"
          type="button"
          :disabled="!detail.data.value || copying"
          @click="copyDetail"
        >
          <Copy :size="15" /> {{ copying ? '复制中…' : '复制详情' }}
        </button>
        <button
          class="button button-secondary"
          type="button"
          :disabled="detail.reloading.value"
          @click="detail.reload"
        >
          <RefreshCw :size="15" /> 刷新
        </button>
      </div>
    </div>
    <div v-if="!detail.data.value || detail.error.value" class="panel">
      <AsyncState
        :pending="detail.pending.value && !detail.data.value"
        :error="detail.error.value"
        label="正在加载问题详情…"
        @retry="detail.reload"
      />
    </div>
    <template v-if="detail.data.value">
      <div class="detail-grid">
        <div class="stack">
          <section class="panel" aria-labelledby="detail-title" data-od-id="issue-details">
            <div class="panel-head" :class="{ 'is-flash': flashingHead }">
              <div>
                <p class="section-caption mono">问题 #{{ detail.data.value.bug.number }}</p>
                <h2 id="detail-title" ref="detailTitle" tabindex="-1">问题详情</h2>
              </div>
              <StatusBadge :status="detail.data.value.bug.status" />
            </div>
            <div class="inset stack">
              <div v-if="testVersions.length" class="notice notice-warn">
                <span
                  ><strong>测试版本</strong>
                  <code v-for="item in testVersions" :key="item" class="mono">{{
                    item
                  }}</code></span
                >
              </div>
              <div v-if="manuallyMerged" class="notice notice-good" role="status">
                <GitMerge :size="18" />
                <span
                  ><strong>已手动合入</strong>本地基线。<template
                    v-if="latestMerge?.result === 'waiting'"
                    >原合入任务仍在等待重试。</template
                  ></span
                >
              </div>
              <div
                v-else-if="latestMerge"
                class="notice"
                :class="{ 'notice-warn': latestMerge.result !== 'merged' }"
                role="status"
              >
                <span v-if="progress?.written && latestMerge.result !== 'merged'">
                  原修复分支 {{ progress.branch }} 已更新，{{
                    latestMerge.result === 'manual'
                      ? '基线合入受阻，请查看运行记录。'
                      : '正在等待基线合入。'
                  }}
                </span>
                <span v-else-if="['queued', 'running'].includes(latestMerge.result)">
                  正在合入本地基线分支，请稍候…
                </span>
                <span v-else-if="latestMerge.result === 'waiting'">
                  等待合入：处理本地改动后会自动重试。
                </span>
                <span v-else-if="latestMerge.result === 'merged'">
                  修复已合入本地基线分支；未推送、未部署。
                </span>
                <span v-else-if="conflictId"
                  >修复未自动合入。展开运行 #{{ conflictId }}，可检查能否由 AI 隔离解决冲突。</span
                >
                <span v-else>修复未自动合入，请按运行记录人工处理。</span>
              </div>
              <div v-else-if="progress" class="notice" role="status">
                <span v-if="detail.data.value.bug.status === 'closed'"
                  >已关闭，未自动更新原修复分支或基线。</span
                >
                <span v-else
                  >冲突修复使用独立工作树。新版本须由原提报人
                  {{ detail.data.value.bug.reporter }} 复测，通过前不会更新
                  <code>{{ progress.branch }}</code> 或基线。</span
                >
              </div>
              <div
                v-if="
                  workspace.user?.admin &&
                  !workspace.user.preview &&
                  latestMerge?.result === 'waiting' &&
                  detail.data.value.bug.status === 'closed'
                "
              >
                <button
                  class="button button-secondary"
                  type="button"
                  aria-haspopup="dialog"
                  :disabled="transition.pending.value"
                  @click="askCancelMerge(latestMerge.id)"
                >
                  取消等待合入
                </button>
                <ConfirmDialog
                  :open="cancelMergeId !== undefined"
                  title="取消等待合入？"
                  :subject="`问题 #${number} · 合入记录 #${cancelMergeId}`"
                  confirm-label="停止重试"
                  pending-label="正在取消…"
                  :pending="transition.pending.value"
                  :error="transition.error.value"
                  danger
                  @confirm="confirmCancelMerge"
                  @dismiss="cancelMergeId = undefined"
                >
                  <p>
                    问题保持关闭，修复分支和本地改动都会保留。此后不再自动重试，如需合入请手动处理。
                  </p>
                </ConfirmDialog>
              </div>
              <div class="detail-copy">
                <h3>描述</h3>
                <IssueDescription :text="detail.data.value.bug.description" />
              </div>
              <div v-if="detail.data.value.bug.steps" class="detail-copy">
                <h3>复现步骤</h3>
                <p class="pre-wrap">{{ detail.data.value.bug.steps }}</p>
              </div>
              <div v-if="detail.data.value.bug.expected" class="detail-copy">
                <h3>期望结果</h3>
                <p class="pre-wrap">{{ detail.data.value.bug.expected }}</p>
              </div>
            </div>
          </section>
          <IssuePreview
            v-if="detail.data.value.preview?.enabled"
            :preview="detail.data.value.preview"
            :pid="project.id"
            :admin="workspace.user?.admin === true"
          />
          <IssueWechatPreview
            v-if="wechatEntry"
            :key="`wechat-${number}`"
            :platform="wechatEntry"
            :commit="detail.data.value.preview?.commit ?? ''"
            :number="number"
            :admin="workspace.user?.admin === true"
          />
          <IssueBuildPreview
            v-else-if="buildPlatforms.length && workspace.user"
            :key="number"
            :pid="project.id"
            :number="number"
            :bug="detail.data.value.bug"
            :user="workspace.user"
            :preview="detail.data.value.preview ?? { enabled: false, status: 'idle' }"
            :runs="runs"
            :build-ready="buildReady"
            :focus-platform="focusedPlatform"
            @action="onBuildAction"
          />
          <IssueActions
            v-if="workspace.user"
            ref="actions"
            :bug="detail.data.value.bug"
            :user="workspace.user"
            :preview="detail.data.value.preview"
            :repair-risk="detail.data.value.repair_risk"
            :conflict-branch="progress?.branch"
            :pending="transition.pending.value"
            :error="transition.error.value"
            :build-ready="buildReady"
            :attachment-count="attachments"
            @transition="change"
          />
          <IssueReply
            :pid="project.id"
            :number="number"
            :attachment-count="attachments"
            @changed="detail.reloadSilent"
          />
        </div>
        <aside class="stack detail-aside" aria-label="问题属性、修复运行和时间线">
          <section class="panel" aria-label="问题属性">
            <div class="panel-head"><h2>问题属性</h2></div>
            <dl class="detail-meta">
              <div>
                <dt>优先级</dt>
                <dd>
                  <span class="priority" :class="`priority-${detail.data.value.bug.priority}`"
                    >P{{ detail.data.value.bug.priority }}</span
                  >
                  · {{ priorityLabels[detail.data.value.bug.priority] }}
                </dd>
              </div>
              <div>
                <dt>提报人</dt>
                <dd>{{ detail.data.value.bug.reporter }}</dd>
              </div>
              <div v-if="detail.data.value.bug.module">
                <dt>模块</dt>
                <dd>{{ detail.data.value.bug.module }}</dd>
              </div>
              <div v-if="detail.data.value.bug.version">
                <dt>遇到问题的版本</dt>
                <dd class="mono">{{ detail.data.value.bug.version }}</dd>
              </div>
              <div v-if="detail.data.value.bug.device">
                <dt>设备 / 环境</dt>
                <dd>{{ detail.data.value.bug.device }}</dd>
              </div>
              <div>
                <dt>提交于</dt>
                <dd>
                  <time class="mono" :datetime="detail.data.value.bug.created_at">{{
                    dateText(detail.data.value.bug.created_at, true)
                  }}</time>
                </dd>
              </div>
              <div>
                <dt>更新于</dt>
                <dd>
                  <time class="mono" :datetime="detail.data.value.bug.updated_at">{{
                    dateText(detail.data.value.bug.updated_at, true)
                  }}</time>
                </dd>
              </div>
            </dl>
          </section>
          <details open class="panel runs-panel" data-od-id="issue-runs">
            <summary class="panel-head">
              <div>
                <h2>修复运行</h2>
                <p class="quiet small">保留每一轮的记录</p>
              </div>
              <span class="inline-actions">
                <span class="badge mono">{{ runs.length }}</span>
                <ChevronDown class="runs-chevron quiet" :size="18" aria-hidden="true" />
              </span>
            </summary>
            <template v-if="runs.length">
              <RunRecord
                v-for="entry in visibleRuns"
                :key="entry.id"
                :run="entry"
                :manually-merged="
                  manuallyMerged && entry.id === latestMerge?.id && entry.result === 'manual'
                "
              >
                <div v-if="entry.id === conflictId" class="stack">
                  <div class="inline-actions">
                    <button
                      class="button button-primary"
                      type="button"
                      aria-haspopup="dialog"
                      :disabled="preflight.pending.value || transition.pending.value"
                      @click="checkConflict(entry.id)"
                    >
                      {{ preflight.pending.value ? '正在检查冲突…' : 'AI 隔离解决冲突' }}
                    </button>
                  </div>
                  <p v-if="preflight.error.value" class="inline-error small" role="alert">
                    {{ preflight.error.value }}
                  </p>
                </div>
              </RunRecord>
              <button
                v-if="runs.length > recentRunLimit"
                class="button button-minimal runs-more"
                type="button"
                :aria-expanded="showAllRuns"
                @click="showAllRuns = !showAllRuns"
              >
                {{
                  showAllRuns ? `只看最近 ${recentRunLimit} 条` : `查看全部 ${runs.length} 条运行`
                }}
              </button>
            </template>
            <p v-else class="inset quiet small">还没有修复运行。</p>
          </details>
          <IssueTimeline :events="detail.data.value.events" />
        </aside>
      </div>
    </template>
    <ConfirmDialog
      :open="!!conflict"
      title="让 AI 隔离解决冲突？"
      :subject="conflict ? `问题 #${number} · 合入记录 #${conflict.run_id}` : undefined"
      confirm-label="开始隔离修复"
      pending-label="正在排队…"
      :pending="transition.pending.value"
      :error="transition.error.value"
      @confirm="startConflictRepair"
      @dismiss="conflict = undefined"
    >
      <template v-if="conflict">
        <p>当前有 {{ conflict.files.length }} 个文本冲突文件</p>
        <ul class="conflict-files mono small">
          <li v-for="file in conflict.files" :key="file">{{ file }}</li>
        </ul>
        <p>AI 会在独立工作树中解决冲突并自测。仅在自测失败时，可补改原修复涉及的必要关联文件。</p>
        <p>
          旧验收失效。新版本由原提报人重新复测，确认并授权合入后，先更新
          <code>{{ conflict.branch }}</code>，再合入本地 <code>{{ conflict.target }}</code>。
        </p>
      </template>
    </ConfirmDialog>
    <ToastMessage :message="toastMessage" :tone="toastTone" />
  </div>
</template>

<style scoped lang="scss">
.conflict-files {
  padding-left: 1.3rem;
  max-height: 25vh;
  overflow: auto;
  overflow-wrap: anywhere;
}
.issue-detail-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 9px;
}
.toolbar-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 9px;
}
.detail-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(285px, 0.59fr);
  align-items: start;
  gap: 15px;
}
.detail-copy h3 {
  margin-bottom: 5px;
}
// 「测试版本」里有多个端时，各端的标签之间留出间隔。
.notice code + code {
  margin-left: 10px;
}
.detail-meta {
  display: grid;
  gap: 9px;
  margin: 0;
  padding: 15px 17px;
  font-size: 13px;
}
.detail-meta > div {
  display: grid;
  grid-template-columns: minmax(68px, auto) minmax(0, 1fr);
  gap: 8px;
}
.detail-meta dt {
  color: var(--muted);
}
.detail-meta dd {
  margin: 0;
  overflow-wrap: anywhere;
  text-align: end;
}
.runs-panel > summary {
  cursor: pointer;
  list-style: none;
}
.runs-panel > summary::-webkit-details-marker {
  display: none;
}
.runs-panel:not([open]) > summary {
  border-bottom: 0;
}
.runs-panel[open] .runs-chevron {
  transform: rotate(180deg);
}
.runs-more {
  width: 100%;
  min-height: 44px;
  border-top: 1px solid var(--border);
  border-radius: 0;
}
@media (max-width: 1060px) {
  .detail-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
