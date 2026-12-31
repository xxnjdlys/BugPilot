<script setup lang="ts">
import { computed, shallowRef, watch } from 'vue'
import type { Bug, Preview, RepairRisk, Transition, User } from '../api'
import {
  type PlatformKey,
  buildingPlatforms,
  isLegacyWechat,
  isUploaded,
  platformSpecs,
} from '../buildPlatforms'
import {
  actionLabel,
  type BuildReady,
  canAdminClose,
  issueActions,
  type IssueAction,
} from '../presentation'
import IssueActionDialog from './IssueActionDialog.vue'
import type { DialogAction } from './IssueActionDialog.vue'

const props = withDefaults(
  defineProps<{
    bug: Bug
    user: User
    conflictBranch?: string | undefined
    preview?: Preview | undefined
    repairRisk?: RepairRisk | null | undefined
    pending: boolean
    error: string
    /** 各端是否已登记构建命令；没登记时对应端不出构建按钮 */
    buildReady?: BuildReady
    attachmentCount?: number | undefined
  }>(),
  {
    conflictBranch: undefined,
    preview: undefined,
    repairRisk: null,
    buildReady: true,
    attachmentCount: undefined,
  },
)
const emit = defineEmits<{ transition: [body: Transition, files?: File[]] }>()
const actions = computed(() =>
  issueActions(props.bug, props.user, props.preview, props.buildReady, props.repairRisk).filter(
    ({ action }) =>
      !props.conflictBranch ||
      props.bug.reporter_id === props.user.id ||
      !['close', 'reopen'].includes(action),
  ),
)
const busy = computed(() => props.pending)
const acceptanceRunId = computed(() => props.preview?.acceptance_run_id ?? null)
const multi = computed(() => (props.preview?.platforms?.length ?? 0) > 1)

const dialogAction = shallowRef<DialogAction | null>(null)
const dialogPlatformKey = shallowRef<PlatformKey | undefined>(undefined)
const dialogPlatform = computed(() =>
  dialogPlatformKey.value
    ? props.preview?.platforms?.find((entry) => entry.platform === dialogPlatformKey.value)
    : undefined,
)
const snapshotRevision = shallowRef<string>()
const snapshotRunId = shallowRef<number | null | undefined>()
function canRun(action: Transition['action'], platform?: PlatformKey) {
  if (actions.value.some((item) => item.action === action && item.platform === platform))
    return true
  return (
    action === 'close' &&
    platform === undefined &&
    canAdminClose(props.bug, props.user) &&
    (!props.conflictBranch || (!props.preview?.commit && props.bug.status !== 'retest'))
  )
}

const canDialogAction = computed(
  () => dialogAction.value != null && canRun(dialogAction.value, dialogPlatformKey.value),
)
let dialogTrigger: HTMLElement | undefined

// 替换安装包的发布复测不改变问题状态：成功后以上传那一端的运行编号变化为准关闭弹窗。
const uploadedRunKey = computed(() =>
  (props.preview?.platforms ?? [])
    .filter(isUploaded)
    .map((entry) => `${entry.platform}:${entry.run_id ?? ''}`)
    .join(','),
)
watch(
  [canDialogAction, () => props.bug.status, uploadedRunKey],
  ([allowed, status, runKey], [, prevStatus, prevRunKey]) => {
    if (dialogAction.value && (!allowed || status !== prevStatus || runKey !== prevRunKey))
      dismissDialog()
  },
)

function entryOf(item: IssueAction) {
  return item.platform
    ? props.preview?.platforms?.find((entry) => entry.platform === item.platform)
    : undefined
}

function triggerLabel(item: IssueAction) {
  if (item.action === 'close') return '关闭'
  if (item.action === 'retry')
    return props.bug.status === 'more' ? '补充完成，重新排队' : '重新排队'
  return actionLabel(item.action, entryOf(item), multi.value)
}

// 待复测时还没就绪的端会被关闭取消；已修改时说明什么时候进入待复测。
const note = computed(() => {
  // 只登记微信的项目沿用线上的样子：这里不加说明。
  if (isLegacyWechat(props.preview?.platforms ?? [])) return ''
  const waiting = buildingPlatforms(props.preview)
  if (!waiting.length) return ''
  if (props.bug.status === 'retest')
    return `${waiting.map((entry) => platformSpecs[entry.platform].name).join('、')} 还没就绪，关闭会取消这些构建。`
  if (props.bug.status !== 'modified') return ''
  const platforms = props.preview?.platforms ?? []
  const only = platforms.length === 1 ? platforms[0] : undefined
  return only
    ? `${platformSpecs[only.platform].noun}就绪后才进入待复测。`
    : '任一端就绪后进入待复测。'
})

// 这里渲染成按钮的动作。登记了构建端的项目在待复测时只留关闭与打回：
// 各端的重建、重新出码与停止在统一卡里；只登记微信的项目与单槽预览沿用原来的按钮。
const buttons = computed(() => {
  const platforms = props.preview?.platforms ?? []
  return props.bug.status === 'retest' && platforms.length && !isLegacyWechat(platforms)
    ? actions.value.filter((item) => item.action === 'close' || item.action === 'reopen')
    : actions.value
})

function choose(action: Transition['action'], event: Event, platform?: PlatformKey) {
  if (busy.value || dialogAction.value || !canRun(action, platform)) return
  const entry = platform
    ? props.preview?.platforms?.find((item) => item.platform === platform)
    : undefined
  const current = entry ? entry.run_id : props.preview?.run_id
  if (action === 'approve_repair') snapshotRevision.value = props.repairRisk?.revision
  else if (['release', 'close', 'reopen'].includes(action))
    snapshotRevision.value = props.preview?.revision
  else snapshotRevision.value = undefined
  // 运行编号只在服务端要求时携带：关闭/打回带验收编号，停止/重新出码/就绪态重建带当前预览运行编号。
  if (action === 'close' || action === 'reopen') snapshotRunId.value = acceptanceRunId.value
  else if (action === 'stop_preview' || action === 'refresh_qr')
    snapshotRunId.value = current ?? undefined
  else if (action === 'start_preview' && (entry ? entry.status : props.preview?.status) === 'ready')
    snapshotRunId.value = current ?? undefined
  else snapshotRunId.value = undefined
  dialogTrigger = event.currentTarget instanceof HTMLElement ? event.currentTarget : undefined
  dialogPlatformKey.value = platform
  dialogAction.value = action
}

function dismissDialog() {
  dialogAction.value = null
  dialogPlatformKey.value = undefined
  snapshotRunId.value = undefined
  snapshotRevision.value = undefined
  dialogTrigger?.focus()
  dialogTrigger = undefined
}

function confirmDialog(body: Transition, files?: File[]) {
  if (busy.value || !canDialogAction.value) return
  if (files?.length) emit('transition', body, files)
  else emit('transition', body)
}

// 统一卡里的按钮也打开同一个确认弹窗；event 用来在关闭弹窗后把焦点还给触发它的元素。
defineExpose({ choose })
</script>

<template>
  <section v-if="actions.length" class="panel" data-od-id="issue-actions">
    <div class="panel-head">
      <div>
        <h2>处理问题</h2>
        <p class="quiet small">状态变化会记录在时间线中。</p>
      </div>
    </div>
    <div class="inset stack">
      <div class="inline-actions">
        <button
          v-for="item in buttons"
          :key="`${item.action}:${item.platform ?? ''}`"
          class="button button-secondary"
          type="button"
          :disabled="busy"
          aria-haspopup="dialog"
          @click="choose(item.action, $event, item.platform)"
        >
          {{ triggerLabel(item) }}
        </button>
      </div>
      <p v-if="note" class="quiet small">{{ note }}</p>
    </div>
  </section>
  <IssueActionDialog
    :action="dialogAction"
    :bug="bug"
    :admin="user.admin"
    :preview="preview"
    :conflict-branch="conflictBranch"
    :repair-risk="repairRisk"
    :platform="dialogPlatform"
    :pending="pending"
    :busy="busy"
    :error="error"
    :snapshot-run-id="snapshotRunId"
    :snapshot-revision="snapshotRevision"
    :acceptance-run-id="acceptanceRunId"
    :attachment-count="attachmentCount"
    @confirm="confirmDialog"
    @dismiss="dismissDialog"
  />
</template>
