<script setup lang="ts">
import { AlertTriangle, Info } from 'lucide-vue-next'
import { computed, nextTick, shallowRef, useTemplateRef, watch } from 'vue'
import type { Bug, BuildPreview, Preview, RepairRisk, Transition, WechatTarget } from '../api'
import {
  buildingPlatforms,
  isBuilding,
  isLegacyWechat,
  isUploaded,
  platformSpecs,
  readyPlatforms,
} from '../buildPlatforms'
import { actionLabel, issueTitle, wechatTargetLabels } from '../presentation'
import { IMAGE_LIMIT } from '../uploads'
import ImagePicker from './ImagePicker.vue'
import PackageUploadField from './PackageUploadField.vue'

export type DialogAction = Transition['action']

const props = defineProps<{
  action: DialogAction | null
  conflictBranch?: string | undefined
  bug: Bug
  admin?: boolean
  preview?: Preview | undefined
  repairRisk?: RepairRisk | null | undefined
  // 动作作用于某个端时传入；单槽预览没有端。
  platform?: BuildPreview | undefined
  pending: boolean
  busy: boolean
  error: string
  snapshotRevision?: string | undefined
  snapshotRunId?: number | null | undefined
  acceptanceRunId: number | null
  attachmentCount?: number | undefined
}>()
const emit = defineEmits<{
  confirm: [body: Transition, files?: File[]]
  dismiss: []
}>()

const dialog = useTemplateRef<HTMLDialogElement>('dialog')
const note = shallowRef('')
const version = shallowRef('')
const invalidVersion = shallowRef(false)
const target = shallowRef<WechatTarget>('test')
const mergeOnClose = shallowRef(false)
const submitted = shallowRef(false)

const wechat = computed(() => (props.platform?.platform === 'wechat' ? props.platform : undefined))
// 只登记微信的项目沿用线上的弹窗：标题、按钮、说明与请求体都与改动前一致。
const legacyWechat = computed(() => isLegacyWechat(props.preview?.platforms ?? []))
const spec = computed(() => (props.platform ? platformSpecs[props.platform.platform] : undefined))
const shortCommit = computed(() => (props.preview?.commit ?? '').slice(0, 8))
// 其他端已就绪时，停止或重建这一个端不会让问题离开待复测。
const othersReady = computed(() =>
  readyPlatforms(props.preview).some((entry) => entry.platform !== props.platform?.platform),
)
const targets = computed<WechatTarget[]>(() => wechat.value?.wechat?.targets ?? ['test'])
const chosenTarget = computed<WechatTarget>(() =>
  target.value === 'prod' && targets.value.includes('prod') ? 'prod' : 'test',
)
const inFlight = computed(() => (props.platform ? isBuilding(props.platform) : false))
const rebuilding = computed(
  () => props.action === 'start_preview' && Boolean(props.platform) && props.snapshotRunId != null,
)
const directClose = computed(() => props.action === 'close' && props.bug.status !== 'retest')
const canChooseMerge = computed(
  () =>
    props.action === 'close' &&
    Boolean(props.admin) &&
    Boolean(
      (props.preview?.can_merge_on_close || props.preview?.merge_on_close) &&
      props.preview?.commit &&
      props.preview?.target_branch,
    ),
)
const webPreviewActive = computed(
  () => props.preview?.status === 'starting' || props.preview?.status === 'ready',
)
const acceptanceAction = computed(() => props.action === 'close' || props.action === 'reopen')
const previewRunAction = computed(
  () => rebuilding.value || props.action === 'stop_preview' || props.action === 'refresh_qr',
)
const currentRunId = computed(() =>
  props.platform ? props.platform.run_id : props.preview?.run_id,
)
const currentStatus = computed(() =>
  props.platform ? props.platform.status : props.preview?.status,
)
const acceptanceReplaced = computed(
  () =>
    (acceptanceAction.value && props.snapshotRunId !== props.acceptanceRunId) ||
    ((acceptanceAction.value || props.action === 'release') &&
      props.snapshotRevision !== props.preview?.revision),
)
const previewReplaced = computed(
  () =>
    previewRunAction.value &&
    (currentRunId.value !== props.snapshotRunId ||
      (rebuilding.value && currentStatus.value !== 'ready') ||
      (props.action === 'refresh_qr' && currentStatus.value !== 'ready')),
)
const riskChanged = computed(
  () =>
    props.action === 'approve_repair' &&
    (!props.admin ||
      !props.snapshotRevision ||
      props.snapshotRevision !== props.repairRisk?.revision),
)
const replaced = computed(
  () => acceptanceReplaced.value || previewReplaced.value || riskChanged.value,
)

const hasNote = computed(
  () =>
    props.action === 'close' ||
    props.action === 'retry' ||
    props.action === 'release' ||
    props.action === 'reopen' ||
    props.action === 'more' ||
    props.action === 'manual',
)
const title = computed(() => {
  switch (props.action) {
    case 'close':
      return '关闭问题'
    case 'retry':
      return '重新排队'
    case 'start_preview':
      if (props.platform) {
        if (legacyWechat.value) return '生成预览码'
        return rebuilding.value
          ? wechat.value
            ? '重新生成预览码'
            : '重新构建安装包'
          : (spec.value?.single.start ?? '生成预览码')
      }
      return '启动预览'
    case 'stop_preview':
      if (props.platform) {
        if (legacyWechat.value) return '停止预览'
        return inFlight.value ? '停止构建' : `停止并移除${spec.value?.noun ?? ''}`
      }
      return '停止预览'
    case 'release':
      // 待复测时替换管理员上传的安装包：同一次发布复测，标题说明这是替换。
      return replacing.value ? '替换安装包并发布复测' : '发布复测'
    default:
      return props.action ? actionLabel(props.action, props.platform) : ''
  }
})
// 生成或重建之后问题会怎样：替换现有预览时回到「已修改」等新预览就绪，除非别的端已经就绪。
const buildEffect = computed(() => {
  const noun = spec.value?.noun ?? ''
  if (legacyWechat.value) return ''
  if (rebuilding.value)
    return `新${noun}就绪后会替换当前的${noun}，复测版本编号随之更新。${
      othersReady.value ? '问题保持待复测。' : '问题回到「已修改」，就绪后重新进入待复测。'
    }`
  return othersReady.value
    ? `${noun}就绪后会出现在这张卡里，不影响其他端。`
    : `${noun}就绪后，问题从「已修改」进入「待复测」。`
})
// 停止非微信的端：构建中不会产出，就绪后移除当前产物。
const stopExplain = computed(() => {
  const noun = spec.value?.noun ?? ''
  if (inFlight.value)
    return othersReady.value
      ? `将停止 ${spec.value?.name ?? ''} 构建，不会产出${noun}；其他端不受影响。`
      : `将停止本轮构建，不会产出${noun}；问题保持「已修改」。`
  return `将移除当前${noun}，成员将不能再使用。${
    othersReady.value ? '其他端不受影响，问题保持待复测。' : '问题回到「已修改」。'
  }`
})
// 停止微信这一端：已发往微信的请求和旧二维码撤不回；别的端已就绪时问题保持待复测。
const wechatStopText = computed(() => {
  const tail = othersReady.value ? '其他端不受影响，问题保持待复测。' : ''
  return inFlight.value
    ? `停止后本轮不再继续；已发送到微信的请求无法撤回。${tail}`
    : `停止后本轮二维码不再提供，${
        othersReady.value ? '成员将不能再使用' : '问题回到「已修改」'
      }；已发送到微信的请求和旧二维码无法撤回。${tail}`
})
const readyEntries = computed(() => readyPlatforms(props.preview))
const prodReady = computed(() =>
  readyEntries.value.some(
    (entry) => entry.platform === 'wechat' && entry.wechat?.target === 'prod',
  ),
)
// 本次验收的每个端：标签、运行编号，以及微信的构建目标、提交与本地基线分支。
const acceptanceFacts = computed(() =>
  readyEntries.value.map((entry) => {
    // 上传的安装包没有「Android 预览 #N」：验收的是发布时填的测试版本。
    const uploaded = isUploaded(entry)
    return {
      platform: entry.platform,
      label: uploaded ? props.bug.test_version : platformSpecs[entry.platform].version,
      runId: uploaded ? null : entry.run_id,
      detail: [
        entry.platform === 'wechat' ? wechatTargetLabels[entry.wechat?.target ?? 'test'] : '',
        props.preview?.commit ? `提交 ${shortCommit.value}` : '',
        props.preview?.target_branch ? `本地基线分支 ${props.preview.target_branch}` : '',
      ]
        .filter(Boolean)
        .join('，'),
    }
  }),
)
const waitingEntries = computed(() => buildingPlatforms(props.preview))
const noteLabel = computed(() => {
  if (props.action === 'reopen') return '打回说明'
  if (props.action === 'close' || props.action === 'retry') return '补充说明'
  return '处理说明'
})
const notePlaceholder = computed(() => {
  switch (props.action) {
    case 'close':
      return directClose.value
        ? '例如：重复提报、无需修复或已在线下处理。'
        : '例如：已在测试版本中验证，翻页正常。'
    case 'retry':
      return props.bug.status === 'more'
        ? '例如：已补充复现步骤和截图，请继续排查。'
        : '例如：已核对现场，可由 Agent 重新修复。'
    case 'reopen':
      return '例如：弱网下仍复现，请继续排查。'
    case 'more':
      return '例如：请补充复现步骤、机型或截图。'
    case 'manual':
      return '例如：涉及权限调整，转为人工处理。'
    default:
      return '选填，记入时间线。'
  }
})
const noteHint = computed(() => {
  switch (props.action) {
    case 'close':
      return '随关闭动作记入时间线。'
    case 'retry':
      return '随重新排队动作记入时间线。'
    case 'reopen':
      return '随打回动作记入时间线。'
    default:
      return '随本次状态变更记入时间线。'
  }
})
const submitLabel = computed(() => {
  switch (props.action) {
    case 'close':
      return props.pending ? '关闭中…' : '确认并关闭'
    case 'retry':
      return props.pending ? '排队中…' : '确认重新排队'
    case 'approve_repair':
      return props.pending ? '排队中…' : '允许本次修复'
    case 'start_preview':
      if (props.platform) {
        if (legacyWechat.value) return props.pending ? '生成中…' : '确认生成预览码'
        if (props.pending) return wechat.value ? '生成中…' : '构建中…'
        return rebuilding.value
          ? wechat.value
            ? '确认重新生成'
            : '确认重建'
          : wechat.value
            ? '开始生成'
            : '开始构建'
      }
      return props.pending ? '启动中…' : '确认启动预览'
    case 'stop_preview':
      if (props.platform) {
        if (legacyWechat.value) return props.pending ? '停止中…' : '确认停止预览'
        return props.pending
          ? '停止中…'
          : inFlight.value
            ? '停止构建'
            : `移除${spec.value?.noun ?? ''}`
      }
      return props.pending ? '停止中…' : '确认停止预览'
    case 'refresh_qr':
      return props.pending ? '出码中…' : '确认重新出码'
    case 'release':
      return props.pending ? '发布中…' : '确认发布复测'
    case 'reopen':
      return props.pending ? '打回中…' : '确认打回重开'
    case 'more':
      return props.pending ? '提交中…' : '确认请求补充'
    case 'manual':
      return props.pending ? '提交中…' : '确认转人工确认'
    default:
      return '确认'
  }
})

// ---- 可选：附安装包（Android APK / iOS IPA） ----------------------------------------------------------

// 项目登记了 Android 或 iOS 端时，发布复测可以附安装包；其余项目的弹窗保持原样。
const offersApk = computed(() =>
  (props.preview?.platforms ?? []).some((entry) => entry.platform === 'android'),
)
const offersIpa = computed(() =>
  (props.preview?.platforms ?? []).some((entry) => entry.platform === 'ios' && !entry.reserved),
)
const packageIntro = computed(() => {
  if (offersApk.value && offersIpa.value)
    return '由管理员提供已准备好的测试版本，可以附 Android（APK）或 iOS（IPA）安装包，供项目成员在详情页安装或下载。'
  if (offersIpa.value)
    return '由管理员提供已准备好的测试版本，可以附一个 iOS 安装包（IPA），供项目成员在详情页无线安装或下载。'
  return '由管理员提供已准备好的测试版本，可以附一个 Android 安装包，供项目成员在详情页下载。'
})
// 待复测时管理员上传的安装包已就绪：这次发布是替换它。
const replacing = computed(() =>
  (props.preview?.platforms ?? []).some((entry) => entry.status === 'ready' && isUploaded(entry)),
)
const apkToken = shallowRef('')
const apkUploading = shallowRef(false)
const apkWaiting = shallowRef(false)
const ipaToken = shallowRef('')
const ipaUploading = shallowRef(false)
const ipaWaiting = shallowRef(false)
const noteFiles = shallowRef<File[]>([])
const noteImagesChecking = shallowRef(false)
const remainingImages = computed(() =>
  props.attachmentCount === undefined ? 0 : Math.max(0, IMAGE_LIMIT - props.attachmentCount),
)
const offersInlineImages = computed(
  () => (props.action === 'reopen' || props.action === 'retry') && remainingImages.value > 0,
)

function resetUploads() {
  apkToken.value = ''
  apkUploading.value = false
  apkWaiting.value = false
  ipaToken.value = ''
  ipaUploading.value = false
  ipaWaiting.value = false
  noteFiles.value = []
  noteImagesChecking.value = false
}

watch(
  () => props.action,
  async (action) => {
    if (!action) {
      resetUploads()
      if (dialog.value?.open) dialog.value.close()
      return
    }
    resetUploads()
    note.value = ''
    version.value = ''
    invalidVersion.value = false
    target.value = props.platform?.wechat?.target ?? 'test'
    mergeOnClose.value = false
    submitted.value = false
    await nextTick()
    if (props.action !== action) return
    dialog.value?.showModal()
  },
)

function dismiss(event?: Event) {
  event?.preventDefault()
  if (event && props.pending) return
  if (dialog.value?.open) dialog.value.close()
  emit('dismiss')
}

function emitConfirm(body: Transition) {
  if (props.snapshotRevision) body.expected_revision = props.snapshotRevision
  if (noteFiles.value.length) emit('confirm', body, [...noteFiles.value])
  else emit('confirm', body)
}

function submit() {
  if (!props.action || props.busy || replaced.value || noteImagesChecking.value) return
  const tag = version.value.trim()
  invalidVersion.value = props.action === 'release' && (!tag || tag.length > 160)
  if (invalidVersion.value) return
  // 安装包还在上传：留在弹窗里等它传完，不提交。
  if (props.action === 'release' && (apkUploading.value || ipaUploading.value)) {
    apkWaiting.value = apkUploading.value
    ipaWaiting.value = ipaUploading.value
    return
  }
  submitted.value = true
  const text = note.value.trim()
  if (props.action === 'close') {
    emitConfirm({
      action: 'close',
      expected_run_id: props.snapshotRunId ?? null,
      ...(canChooseMerge.value ? { merge: mergeOnClose.value } : {}),
      ...(text ? { text } : {}),
    })
    return
  }
  if (props.action === 'reopen') {
    emitConfirm({
      action: 'reopen',
      expected_run_id: props.snapshotRunId ?? null,
      ...(text ? { text } : {}),
    })
    return
  }
  if (props.action === 'start_preview') {
    emitConfirm({
      action: 'start_preview',
      ...(props.snapshotRunId != null ? { expected_run_id: props.snapshotRunId } : {}),
      // 作用于某个端的生成与停止带上端，服务端据此找到那一个端的运行；只登记微信的不带。
      ...(props.platform && !legacyWechat.value ? { platform: props.platform.platform } : {}),
      ...(wechat.value ? { target: chosenTarget.value } : {}),
    })
    return
  }
  if (props.action === 'stop_preview' || props.action === 'refresh_qr') {
    emitConfirm({
      action: props.action,
      ...(props.snapshotRunId != null ? { expected_run_id: props.snapshotRunId } : {}),
      ...(props.action === 'stop_preview' && props.platform && !legacyWechat.value
        ? { platform: props.platform.platform }
        : {}),
    })
    return
  }
  if (props.action === 'release') {
    // 带上已通过校验的安装包；没选文件就是纯文字发布。
    emitConfirm({
      action: 'release',
      version: tag,
      ...(text ? { text } : {}),
      ...(apkToken.value ? { apk: apkToken.value } : {}),
      ...(ipaToken.value ? { ipa: ipaToken.value } : {}),
    })
    return
  }
  emitConfirm({
    action: props.action,
    ...(text ? { text } : {}),
  })
}
</script>

<template>
  <dialog
    v-if="action"
    ref="dialog"
    class="panel action-dialog"
    aria-labelledby="action-dialog-title"
    aria-describedby="action-dialog-subject action-dialog-effect"
    @cancel="dismiss"
  >
    <form @submit.prevent="submit">
      <header class="panel-head">
        <div>
          <h2 id="action-dialog-title">{{ title }}</h2>
          <p id="action-dialog-subject" class="action-dialog-subject">
            <span class="mono">#{{ bug.number }}</span> {{ issueTitle(bug.description) }}
          </p>
        </div>
      </header>
      <div class="form-stack action-dialog-content">
        <label v-if="action === 'release'" class="field"
          ><span><strong>测试版本</strong> <span class="quiet small">必填</span></span
          ><input
            v-model="version"
            class="input"
            maxlength="160"
            :aria-invalid="invalidVersion"
            aria-required="true"
            placeholder="如：1.4.2-beta.1"
            :disabled="pending"
            @input="invalidVersion = false"
          /><small v-if="invalidVersion" class="inline-error" role="alert"
            >请输入测试版本。</small
          ></label
        >
        <template v-if="action === 'release' && (offersApk || offersIpa)">
          <p class="quiet small">{{ packageIntro }}</p>
          <PackageUploadField
            v-if="offersApk"
            :pid="bug.project_id"
            kind="apk"
            :pending="pending"
            :submitted="submitted"
            :waiting="apkWaiting"
            @update:token="apkToken = $event"
            @update:uploading="apkUploading = $event"
            @clear-waiting="apkWaiting = false"
          />
          <PackageUploadField
            v-if="offersIpa"
            :pid="bug.project_id"
            kind="ipa"
            :pending="pending"
            :submitted="submitted"
            :waiting="ipaWaiting"
            @update:token="ipaToken = $event"
            @update:uploading="ipaUploading = $event"
            @clear-waiting="ipaWaiting = false"
          />
        </template>
        <div v-if="hasNote" class="field">
          <label for="action-dialog-note"
            ><strong>{{ noteLabel }}</strong> <span class="quiet small">选填</span></label
          >
          <textarea
            id="action-dialog-note"
            v-model="note"
            class="input"
            maxlength="12000"
            rows="3"
            :placeholder="notePlaceholder"
            aria-describedby="action-dialog-note-hint"
            :disabled="pending"
          />
          <p id="action-dialog-note-hint" class="quiet small">{{ noteHint }}</p>
        </div>
        <ImagePicker
          v-if="offersInlineImages"
          v-model="noteFiles"
          :limit="remainingImages"
          :disabled="pending"
          @checking="noteImagesChecking = $event"
        />
        <p
          v-if="acceptanceReplaced"
          id="action-dialog-effect"
          class="notice notice-warn"
          role="alert"
        >
          修复、合入目标或复测版本已变化，请取消并重新核对。
        </p>
        <p
          v-else-if="previewReplaced"
          id="action-dialog-effect"
          class="notice notice-warn"
          role="alert"
        >
          当前预览运行已变化，请取消并核对新状态后重试。
        </p>
        <template v-else-if="action === 'start_preview' && wechat">
          <label class="field"
            ><span><strong>构建目标</strong></span
            ><select v-model="target" class="input" :disabled="pending">
              <option v-for="item in targets" :key="item" :value="item">
                {{ wechatTargetLabels[item] }}
              </option></select
            ><small class="quiet">
              未登记正式构建时只有测试构建；正式构建只能在常驻 Mac 上用
              <code class="mono">bugpilot wechat set</code> 登记。</small
            ></label
          >
          <div v-if="chosenTarget === 'prod'" class="close-production small" role="alert">
            <AlertTriangle :size="17" aria-hidden="true" />
            <div>
              <strong>可能操作正式服务端数据</strong>
              <p>
                正式构建使用正式 AppID，真机上运行的是 Agent
                修改后的业务代码。请使用专用测试账号和可重置数据；BugPilot
                无法验证它实际连接的服务端环境。
              </p>
            </div>
          </div>
          <dl v-if="!legacyWechat" class="dialog-facts small">
            <dt>提交</dt>
            <dd>
              <code class="mono">{{ shortCommit }}</code>
            </dd>
            <dt>来源</dt>
            <dd>修复分支快照 · 隔离目录</dd>
            <dt>预计</dt>
            <dd>单轮最长 35 分钟</dd>
          </dl>
          <div id="action-dialog-effect" class="notice">
            <div>
              将从修复提交 <code class="mono">{{ shortCommit }}</code> 在隔离环境中构建并生成{{
                wechatTargetLabels[chosenTarget]
              }}二维码；不上传正式版本、不发布。{{ buildEffect }}
            </div>
          </div>
          <div v-if="rebuilding && snapshotRunId != null" class="notice notice-warn">
            <div>
              将停止当前预览 <code class="mono">#{{ snapshotRunId }}</code>
              并重新生成，旧二维码随即失效；已发送到微信的请求无法撤回。
            </div>
          </div>
        </template>
        <template v-else-if="action === 'start_preview' && platform">
          <dl class="dialog-facts small">
            <dt>提交</dt>
            <dd>
              <code class="mono">{{ shortCommit }}</code>
            </dd>
            <dt>来源</dt>
            <dd>修复分支快照 · 隔离目录</dd>
            <dt>预计</dt>
            <dd>单轮最长 35 分钟</dd>
          </dl>
          <div id="action-dialog-effect" class="notice">
            <div>{{ buildEffect }}</div>
          </div>
        </template>
        <p v-else-if="action === 'start_preview'" id="action-dialog-effect" class="notice">
          隔离预览基于修复提交创建，通常在修复完成后自动启动。预览使用独立数据，不影响正式环境中的问题或业务仓库。
        </p>
        <div
          v-else-if="action === 'stop_preview'"
          id="action-dialog-effect"
          class="notice notice-warn"
        >
          <div v-if="wechat">{{ wechatStopText }}</div>
          <div v-else-if="platform">{{ stopExplain }}</div>
          <div v-else>停止后将结束当前隔离预览，问题回到「已修改」。</div>
        </div>
        <div v-else-if="action === 'refresh_qr'" id="action-dialog-effect" class="notice">
          <div>重新出码不改变本轮复测版本；失败时保留旧码。距离上次出码不足 60 秒时无法发起。</div>
        </div>
        <p
          v-else-if="action === 'release' && preview?.commit"
          id="action-dialog-effect"
          class="notice"
        >
          <span>
            <template v-if="replacing">旧安装包会被移除，复测版本以这次填写的为准。</template>
            测试版本将绑定修复提交 <code class="mono">{{ preview.commit.slice(0, 8) }}</code>。
            请确认测试版本由这个提交构建。
            <template v-if="preview.auto_merge">
              提报人确认关闭后会排队合入本地 <strong>{{ preview.target_branch }}</strong>。
              管理员关闭时需另选合入。
            </template>
          </span>
        </p>
        <p v-else-if="action === 'release'" id="action-dialog-effect" class="notice">
          <!-- 替换时问题已在待复测：说明的是旧包被移除、版本换新。 -->
          <template v-if="replacing"
            >旧安装包会被移除，复测版本以这次填写的为准；问题保持「待复测」，</template
          >
          <template v-else>发布后问题进入「待复测」，</template>由提报人或管理员验证并确认关闭。
        </p>
        <template v-else-if="action === 'close'">
          <p
            v-if="conflictBranch && (mergeOnClose || (!admin && preview?.merge_on_close))"
            class="notice notice-warn"
          >
            将先更新原修复分支 {{ conflictBranch }}，再合入本地
            {{ preview?.target_branch }}。若相关文件又有改动，需要重新复测。
          </p>
          <fieldset v-if="canChooseMerge" class="merge-choices">
            <legend>本地主分支处理</legend>
            <label class="merge-option" :class="{ 'is-selected': !mergeOnClose }">
              <input
                v-model="mergeOnClose"
                type="radio"
                name="close-merge"
                :value="false"
                :disabled="pending"
              />
              <span>
                <strong>不合入本地主分支</strong>
                <small class="quiet">默认。只更新问题状态，保留修复分支。</small>
              </span>
            </label>
            <label class="merge-option" :class="{ 'is-selected': mergeOnClose }">
              <input
                v-model="mergeOnClose"
                type="radio"
                name="close-merge"
                :value="true"
                :disabled="pending"
              />
              <span>
                <strong>合入本地主分支</strong>
                <small class="quiet"
                  >排队将提交 <code class="mono">{{ shortCommit }}</code> 合入本地
                  <strong class="mono">{{
                    preview?.target_branch
                  }}</strong>，不推送、不部署。</small
                >
              </span>
            </label>
          </fieldset>
          <div id="action-dialog-effect" class="notice notice-warn">
            <div class="close-facts">
              <template v-if="!directClose">
                <div v-if="prodReady" class="close-production" role="alert">
                  <AlertTriangle :size="16" aria-hidden="true" />
                  <div>
                    <strong>可能操作正式服务端数据</strong>
                    <p>本次验收的是正式构建，真机上的操作可能影响正式数据。</p>
                  </div>
                </div>
                <!-- 本次验收列出全部就绪的端；端名与运行编号之间的间隔由样式给出，不依赖空白。 -->
                <p v-if="acceptanceFacts.length" class="close-acceptance">
                  本次验收：<template v-for="(item, index) in acceptanceFacts" :key="item.platform">
                    <span v-if="index">、</span>
                    <strong>{{ item.label }}</strong>
                    <code v-if="item.runId != null" class="mono close-run">#{{ item.runId }}</code>
                    <span>（{{ item.detail }}）</span> </template
                  >。
                </p>
              </template>
              <template v-if="canChooseMerge">
                <div v-if="mergeOnClose && preview?.commit && preview?.target_branch">
                  <strong
                    >关闭后将排队合入本地
                    <span class="mono">{{ preview.target_branch }}</span> 分支</strong
                  >
                  <p>
                    提交 <code class="mono">{{ preview.commit.slice(0, 8) }}</code>。<span
                      class="close-effect-part"
                      >不推送、不部署。{{
                        directClose && webPreviewActive ? '当前隔离预览会随之停止。' : ''
                      }}</span
                    >
                  </p>
                </div>
                <p v-else-if="directClose">
                  直接关闭只更新问题状态，不会自动合入本地基线分支。{{
                    webPreviewActive ? '当前隔离预览会随之停止。' : ''
                  }}
                </p>
                <p v-else>关闭只更新问题状态，不会自动合入本地基线分支。</p>
              </template>
              <template v-else-if="directClose">
                <p>
                  直接关闭只更新问题状态，不会自动合入本地基线分支。{{
                    webPreviewActive ? '当前隔离预览会随之停止。' : ''
                  }}
                </p>
              </template>
              <template v-else>
                <div v-if="preview?.merge_on_close && preview.commit && preview.target_branch">
                  <strong>关闭后将排队自动合入</strong>
                  <p>
                    目标：本地 <strong class="mono">{{ preview.target_branch }}</strong> 分支<span
                      class="close-effect-part"
                      >（提交 <code class="mono">{{ preview.commit.slice(0, 8) }}</code>）。</span
                    ><span class="close-effect-part">不推送、不部署。</span>
                  </p>
                </div>
                <p v-else-if="preview?.auto_merge">
                  没有与当前修复提交绑定的预览或测试版本；关闭只更新状态，修复分支需手动合并。
                </p>
                <p v-else>关闭只更新状态，不会自动合并或部署。</p>
              </template>
              <p v-if="waitingEntries.length" class="close-cancel">
                <Info :size="16" aria-hidden="true" />
                <span
                  >{{
                    waitingEntries.map((entry) => platformSpecs[entry.platform].name).join('、')
                  }}
                  还没就绪，关闭会取消这些构建。</span
                >
              </p>
            </div>
          </div>
        </template>
        <p
          v-else-if="riskChanged"
          id="action-dialog-effect"
          class="notice notice-warn"
          role="alert"
        >
          问题内容已变化，请取消并重新核对风险。
        </p>
        <template v-else-if="action === 'approve_repair' && repairRisk">
          <div v-for="(match, index) in repairRisk.matches" :key="index" class="risk-match">
            <strong>{{ match.source }}命中「{{ match.keywords.join('」「') }}」</strong>
            <p class="pre-wrap">{{ match.text }}</p>
          </div>
          <div id="action-dialog-effect" class="notice notice-warn">
            <AlertTriangle :size="17" aria-hidden="true" />
            <div>
              <strong>仅对当前内容生效一次</strong>
              <p>
                确认后重新排队，允许 AI
                读取问题、反馈和截图并尝试修复。领取前新增反馈或截图，确认将失效。
              </p>
              <p>仅放行本次敏感词预检。隔离、代码禁区和提交前检查仍然生效。</p>
            </div>
          </div>
        </template>
        <p v-else-if="action === 'retry' && repairRisk" id="action-dialog-effect" class="notice">
          重新排队仍会检查敏感词。若要允许本次修复，请取消并选择「确认风险，允许 AI 修复」。
        </p>
        <p v-else-if="action === 'retry'" id="action-dialog-effect" class="notice">
          {{
            bug.status === 'more'
              ? '补充信息会保留。确认后问题回到「待处理」，由系统调度，管理员也可点击「立即请求修复」。'
              : '确认后问题回到「待处理」，由系统调度，管理员也可点击「立即请求修复」。'
          }}
        </p>
        <p v-else-if="action === 'reopen'" id="action-dialog-effect" class="notice notice-warn">
          打回后问题回到「待处理」，当前预览会停止并清理，不合入本地基线分支。
        </p>
        <p v-else-if="action === 'more'" id="action-dialog-effect" class="notice">
          问题将进入「待补充」，暂停自动修复；提报人补充信息并重新排队后才回到待处理。
        </p>
        <p v-else-if="action === 'manual'" id="action-dialog-effect" class="notice">
          问题将进入「待人工确认」，暂停自动修复，由管理员核查后决定下一步。
        </p>
        <p v-if="submitted && error && !replaced" class="inline-error" role="alert">
          {{ error }}
        </p>
      </div>
      <footer class="form-actions action-dialog-footer">
        <button
          class="button button-secondary"
          type="button"
          :disabled="pending"
          autofocus
          @click="dismiss"
        >
          取消
        </button>
        <button
          class="button"
          :class="action === 'approve_repair' ? 'button-danger' : 'button-primary'"
          type="submit"
          :disabled="busy || replaced || noteImagesChecking"
        >
          {{ submitLabel }}
        </button>
      </footer>
    </form>
  </dialog>
</template>

<style scoped lang="scss">
.action-dialog {
  width: min(506px, calc(100% - 32px));
  max-height: calc(100dvh - 26px);
  margin: auto;
  padding: 0;
  color: var(--ink);
  overscroll-behavior: contain;
}
.action-dialog::backdrop {
  background: rgba(17, 17, 17, 0.55);
}
.action-dialog .panel-head,
.action-dialog-content,
.action-dialog-footer {
  padding-inline: clamp(14px, 4vw, 20px);
}
.action-dialog-subject {
  color: var(--ink-2);
  overflow-wrap: anywhere;
}
.action-dialog-content {
  padding-block: 16px;
}
.action-dialog-content .notice {
  padding: 8px 10px;
  box-shadow: none;
}
.risk-match {
  overflow-wrap: anywhere;
}
.risk-match strong {
  color: var(--red-ink);
}
.risk-match p {
  margin-top: 4px;
}
.dialog-facts {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 3px 10px;
  margin: 0 0 6px;
}
.dialog-facts dt {
  color: var(--muted);
}
.dialog-facts dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.close-facts {
  display: grid;
  gap: 6px;
  min-width: 0;
}
.close-facts p {
  margin: 0;
}
.close-run {
  margin-left: 4px;
}
.close-production {
  display: flex;
  gap: 8px;
  padding: 7px 10px;
  border: 1px solid var(--red-ink);
  border-radius: var(--r);
  background: var(--surface);
  color: var(--red-ink);
}
.close-production p {
  margin-top: 2px;
}
.close-cancel {
  display: flex;
  gap: 8px;
  padding: 7px 10px;
  border: 1px solid var(--ink);
  border-radius: var(--r);
  background: var(--surface);
  color: var(--ink-2);
}
.close-cancel svg {
  margin-top: 3px;
  color: var(--amber-ink);
}
.close-effect-part {
  display: inline-block;
  max-width: 100%;
}
.merge-choices {
  display: grid;
  gap: 8px;
  margin: 0;
  padding: 0;
  border: 0;
  min-width: 0;
}
.merge-choices legend {
  padding: 0;
  margin-bottom: 6px;
  font-weight: 700;
}
.merge-option {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 9px 12px;
  border: 2px solid var(--ink);
  border-radius: var(--r);
  background: var(--surface);
  cursor: pointer;
  transition: background-color var(--motion);
}
.merge-option:hover {
  background: var(--yellow-soft);
}
.merge-option.is-selected {
  background: var(--yellow-soft);
}
.merge-option input {
  margin-top: 3px;
  flex-shrink: 0;
  accent-color: var(--ink);
}
.merge-option span {
  display: grid;
  gap: 2px;
  min-width: 0;
}
.action-dialog-footer {
  padding-block: 12px 15px;
  border-top: 1px solid var(--line-soft);
  background: var(--bg);
}
</style>
