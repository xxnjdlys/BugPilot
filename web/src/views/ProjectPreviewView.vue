<script setup lang="ts">
import {
  ArrowLeft,
  Check,
  ChevronRight,
  Copy,
  ExternalLink,
  GitBranch,
  Globe,
  Hammer,
  Info,
  MessageCircle,
  Package,
  PackageOpen,
  QrCode,
  RefreshCw,
  ScrollText,
  Settings,
  Smartphone,
  Square,
  TabletSmartphone,
  Trash2,
  X,
} from 'lucide-vue-next'
import { computed, nextTick, onScopeDispose, shallowRef, useTemplateRef, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { accessLost, api, checked, errorText } from '../api'
import type { Project, ProjectBuildPreview, ProjectPreview, ProjectPreviewAction } from '../api'
import {
  buildStatusText,
  buildStatusTone,
  isBuilding,
  phaseList,
  phasePosition,
  platformSpecs,
} from '../buildPlatforms'
import AsyncState from '../components/AsyncState.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import ProjectPreviewArtifact from '../components/ProjectPreviewArtifact.vue'
import { useCopyFeedback } from '../composables/useCopyFeedback'
import { usePackageScan } from '../composables/usePackageScan'
import { useRunLog } from '../composables/useRunLog'
import { useVisibleRefresh } from '../composables/useVisibleRefresh'
import { combineAbortSignals } from '../presentation'
import { useProjectPreviewStore } from '../stores/projectPreview'
import { useWorkspace } from '../stores/workspace'

type ProjectPlatform = ProjectBuildPreview['platform']

const props = defineProps<{ project: Project }>()
const workspace = useWorkspace()
const previewStore = useProjectPreviewStore()
const interactive = computed(() => Boolean(workspace.user && !workspace.user.preview))
const admin = computed(() => interactive.value && workspace.user?.admin === true)
const settingsTarget = computed(() => ({
  name: 'settings',
  params: { pid: props.project.id },
  hash: '#preview-settings',
}))
const data = shallowRef<ProjectPreview | undefined>(previewStore.get(props.project.id))
const now = shallowRef(Date.now())
const pending = shallowRef(!data.value)
const showLoading = shallowRef(false)
const error = shallowRef('')
const refreshTick = shallowRef(0)
let loadingTimer: number | undefined
function clearLoadingTimer() {
  if (loadingTimer !== undefined) {
    window.clearTimeout(loadingTimer)
    loadingTimer = undefined
  }
}
onScopeDispose(clearLoadingTimer)
watch(
  [() => props.project.id, refreshTick],
  async ([pid], old, cleanup) => {
    const controller = new AbortController()
    const timeout = window.setTimeout(() => controller.abort(), 25_000)
    let active = true
    cleanup(() => {
      active = false
      controller.abort()
      window.clearTimeout(timeout)
      clearLoadingTimer()
    })
    const switched = !old || pid !== old[0]
    if (switched) {
      data.value = previewStore.get(pid)
      error.value = ''
    }
    pending.value = true
    clearLoadingTimer()
    if (!data.value) {
      showLoading.value = false
      loadingTimer = window.setTimeout(() => {
        if (active && pending.value && !data.value) showLoading.value = true
      }, 180)
    } else {
      showLoading.value = false
    }
    try {
      const result = await checked(
        api.GET('/api/projects/{pid}/preview', {
          params: { path: { pid }, query: { include_progress: true } },
          signal: controller.signal,
        }),
      )
      if (!active) return
      data.value = result
      now.value = Date.now()
      error.value = ''
      previewStore.set(pid, result)
    } catch (cause) {
      if (!active) return
      if (accessLost(cause)) forgetPreview(pid)
      if (!data.value) error.value = errorText(cause)
      else actionError.value = errorText(cause)
    } finally {
      window.clearTimeout(timeout)
      clearLoadingTimer()
      if (active) {
        pending.value = false
        showLoading.value = false
      }
    }
  },
  { immediate: true },
)
function reload() {
  refreshTick.value += 1
}
function isReady(entry: ProjectBuildPreview) {
  return entry.status === 'ready' && entry.run_id != null
}
function canViewLog(entry: ProjectBuildPreview) {
  return entry.run_id != null && interactive.value && (admin.value || entry.can_view_log === true)
}
const platforms = computed(() =>
  (data.value?.platforms ?? []).filter(
    (entry) =>
      admin.value ||
      isReady(entry) ||
      canViewLog(entry) ||
      (interactive.value && entry.enabled && entry.wechat && entry.status === 'idle'),
  ),
)
const icons = {
  static: Globe,
  wechat: MessageCircle,
  android: Smartphone,
  ios: TabletSmartphone,
}
const startLabels: Record<ProjectPlatform, string> = {
  static: '启动预览',
  wechat: '生成预览码',
  android: '构建 APK',
  ios: '构建 IPA',
}
function platformName(platform: ProjectPlatform) {
  return platform === 'static' ? '网页静态预览' : platformSpecs[platform].name
}
function platformCaption(entry: ProjectBuildPreview) {
  if (entry.platform === 'static') {
    return entry.static?.access === 'lan' ? '局域网 HTTPS · 支持手机扫码' : '仅本机 127.0.0.1 访问'
  }
  if (entry.platform === 'wechat')
    return entry.wechat?.placeholder ? '占位码，不可扫码' : '用微信扫码打开'
  if (entry.platform === 'android') return '扫码下载 APK 安装包'
  return '用 Safari 扫码安装 IPA'
}

function statusText(entry: ProjectBuildPreview) {
  if (entry.platform === 'static') {
    if (isReady(entry)) return '预览已就绪'
    if (entry.status === 'stopped') return '已停止'
    if (isBuilding(entry)) return '正在构建'
    if (entry.status === 'failed') return '启动失败'
    if (!entry.configured) return '尚未登记'
    if (entry.enabled !== true) return '未启用'
    return '尚未构建'
  }
  if (isReady(entry)) {
    if (entry.wechat?.qr_refreshing) return '正在刷新预览码'
    if (entry.wechat?.qr_error) return '刷新失败，已保留旧码'
    if (entry.wechat?.placeholder) return '占位码已生成'
    return `${platformSpecs[entry.platform].noun}已就绪`
  }
  if (entry.status === 'stopped') return '已停止'
  if (entry.platform === 'wechat' && entry.status === 'uploading') return '正在生成预览码'
  if (entry.status === 'building') {
    const position = phasePosition(entry).current
    if (entry.platform !== 'wechat' && position != null && entry[entry.platform]?.step)
      return phaseList(entry)[position]?.full ?? '构建中'
  }
  if (entry.status && entry.status !== 'idle') return buildStatusText(entry.platform, entry.status)
  if (!entry.configured) return '尚未登记'
  if (entry.enabled !== true) return '未启用'
  if (!entry.build_ready) return entry.platform === 'wechat' ? '未登记测试构建' : '仅支持上传'
  return entry.platform === 'wechat' ? '尚未生成预览码' : '尚未构建'
}
function stopLabel(entry: ProjectBuildPreview) {
  if (entry.status === 'queued') return '取消任务'
  if (entry.status === 'uploading') return '停止出码'
  if (isBuilding(entry)) return '停止构建'
  if (entry.platform === 'static') return '停止预览'
  return entry.platform === 'wechat' ? '移除当前预览' : '移除安装包'
}
function sourceCurrent(entry: ProjectBuildPreview) {
  if (admin.value && data.value?.commit)
    return data.value.branch === entry.branch && data.value.commit === entry.commit
  return entry.source_current
}
function previewHint(entry: ProjectBuildPreview) {
  if (isReady(entry)) {
    if (!entry.enabled) return '该端已停用，仅可查看现有预览。'
    if (sourceCurrent(entry) === false)
      return admin.value ? '主分支已更新，请重新构建。' : '主分支已更新，请联系管理员重新构建。'
    if (entry.wechat && sourceCurrent(entry) == null) return '暂时无法核对主分支，无法刷新预览码。'
  }
  if (entry.status === 'failed') return entry.error
  if (
    !admin.value &&
    entry.platform === 'wechat' &&
    (entry.status === 'idle' || entry.status === 'stopped')
  )
    return '请联系管理员生成预览码。'
  return ''
}
function canStart(entry: ProjectBuildPreview) {
  return (
    admin.value &&
    !error.value &&
    Boolean(data.value?.commit) &&
    !data.value?.error &&
    entry.configured &&
    entry.enabled === true &&
    entry.build_ready &&
    !entry.reserved &&
    !isBuilding(entry) &&
    !entry.wechat?.qr_refreshing
  )
}
function offersRefresh(entry: ProjectBuildPreview) {
  return (
    interactive.value &&
    !error.value &&
    entry.platform === 'wechat' &&
    entry.enabled === true &&
    sourceCurrent(entry) === true &&
    isReady(entry) &&
    entry.wechat?.can_refresh === true &&
    entry.wechat.target === 'test'
  )
}
const cooldown = computed(() => {
  const wx = platforms.value.find(offersRefresh)?.wechat
  if (!wx || wx.qr_refreshing) return 0
  const last = Math.max(
    Date.parse(wx.qr_generated_at ?? '') || 0,
    Date.parse(wx.qr_refresh_requested_at ?? '') || 0,
  )
  return Math.max(0, Math.ceil((last + 60_000 - now.value) / 1000))
})
useVisibleRefresh(
  computed(() => (cooldown.value ? 1000 : 0)),
  () => (now.value = Date.now()),
)
function canRefresh(entry: ProjectBuildPreview) {
  return offersRefresh(entry) && !entry.wechat?.qr_refreshing && cooldown.value === 0
}
function canStop(entry: ProjectBuildPreview) {
  return (
    admin.value && !error.value && entry.run_id != null && (isBuilding(entry) || isReady(entry))
  )
}

const busy = shallowRef(false)
const actionError = shallowRef('')
const lifetime = new AbortController()
onScopeDispose(() => lifetime.abort())
useVisibleRefresh(
  computed(() => {
    if (workspace.user?.preview) return 0
    return platforms.value.some((entry) => isBuilding(entry) || entry.wechat?.qr_refreshing)
      ? 2500
      : 15_000
  }),
  () => {
    if (!workspace.user?.preview && !pending.value && !busy.value) reload()
  },
)

type Selected = { platform: ProjectPlatform; runId: number; mode: 'result' | 'log' }
const selected = shallowRef<Selected | null>(null)
const dialog = useTemplateRef<HTMLDialogElement>('details')
const runLog = useRunLog(() => props.project.id)
const logCopy = useCopyFeedback()
const latest = computed(() =>
  platforms.value.find((entry) => entry.platform === selected.value?.platform),
)
const selectedEntry = computed(() =>
  latest.value?.run_id === selected.value?.runId ? latest.value : undefined,
)
const result = computed(() =>
  selectedEntry.value && isReady(selectedEntry.value) ? selectedEntry.value : undefined,
)
watch(
  [
    () => selectedEntry.value?.status,
    () => selectedEntry.value?.wechat?.qr_refreshing,
    () => selectedEntry.value?.wechat?.qr_refresh_requested_at,
    () => selectedEntry.value?.wechat?.qr_generated_at,
    () => selectedEntry.value?.wechat?.qr_error,
  ],
  () => {
    const entry = selectedEntry.value
    if (selected.value?.mode !== 'log' || !entry || !canViewLog(entry)) {
      runLog.clear()
    } else if (runLog.runId.value === selected.value.runId) {
      reloadLog(selected.value.runId)
    }
  },
)
function reloadLog(runId: number) {
  logCopy.reset()
  void runLog.load(runId)
}
function copyRunLog() {
  if (runLog.text.value) void logCopy.copy(runLog.text.value)
}
let detailTrigger: HTMLElement | undefined
async function openDetails(entry: ProjectBuildPreview, mode: Selected['mode'], event?: Event) {
  if (entry.run_id == null || (mode === 'log' && !canViewLog(entry))) return
  if (!selected.value || event)
    detailTrigger = event?.currentTarget instanceof HTMLElement ? event.currentTarget : undefined
  logCopy.reset()
  selected.value = { platform: entry.platform, runId: entry.run_id, mode }
  await nextTick()
  if (!dialog.value?.open) dialog.value?.showModal()
  if (mode === 'log') void runLog.load(entry.run_id)
}
function closeDetails() {
  logCopy.reset()
  runLog.clear()
  selected.value = null
  detailTrigger?.focus({ preventScroll: true })
  detailTrigger = undefined
}
usePackageScan(
  () => props.project.id,
  () =>
    error.value
      ? undefined
      : platforms.value.filter(
          (entry): entry is ProjectBuildPreview & { platform: 'wechat' | 'android' | 'ios' } =>
            entry.platform !== 'static',
        ),
  (entry) => {
    void openDetails(entry, 'result')
  },
)

interface Choice {
  body: ProjectPreviewAction
  status: ProjectBuildPreview['status']
  branch: string
  commit: string
  label: string
  placeholder: boolean
}
const choice = shallowRef<Choice | null>(null)
watch([() => workspace.user?.id, admin, () => props.project.id], () => {
  if (selected.value?.mode === 'log') closeDetails()
  choice.value = null
})
function forgetPreview(pid: string) {
  previewStore.invalidate(pid)
  data.value = undefined
  actionError.value = ''
  choice.value = null
  closeDetails()
}
function allowed(action: ProjectPreviewAction['action'], entry: ProjectBuildPreview) {
  return action === 'start'
    ? canStart(entry)
    : action === 'stop'
      ? canStop(entry)
      : canRefresh(entry)
}
function isCurrent(snapshot: Choice) {
  const { body, status } = snapshot
  const entry = platforms.value.find((item) => item.platform === body.platform)
  return (
    entry &&
    allowed(body.action, entry) &&
    (entry.run_id ?? null) === body.expected_run_id &&
    entry.status === status &&
    Boolean(entry.wechat?.placeholder) === snapshot.placeholder &&
    (body.action !== 'start' ||
      (data.value?.branch === snapshot.branch && data.value.commit === body.expected_commit))
  )
}
async function submit(snapshot: Choice) {
  if (busy.value || !interactive.value) return
  if (!isCurrent(snapshot)) {
    choice.value = null
    actionError.value = '预览状态或主分支提交已更新，请核对后再试。'
    return
  }
  busy.value = true
  actionError.value = ''
  const pid = props.project.id
  const uid = workspace.user?.id
  const current = () =>
    !lifetime.signal.aborted && pid === props.project.id && uid === workspace.user?.id
  try {
    const updated = await checked(
      api.POST('/api/projects/{pid}/preview', {
        params: { path: { pid } },
        body: snapshot.body,
        signal: combineAbortSignals(lifetime.signal, 25_000),
      }),
    )
    if (current()) {
      data.value = updated
      now.value = Date.now()
      previewStore.set(pid, updated)
    }
  } catch (cause) {
    if (current()) {
      if (accessLost(cause)) forgetPreview(pid)
      actionError.value = errorText(cause)
    }
  } finally {
    if (current()) reload()
    busy.value = false
    choice.value = null
  }
}
function choose(action: ProjectPreviewAction['action'], entry: ProjectBuildPreview, label: string) {
  if (busy.value || !allowed(action, entry) || !data.value) return
  const { branch, commit } = action === 'start' ? data.value : entry
  const snapshot: Choice = {
    body: {
      platform: entry.platform,
      action,
      expected_run_id: entry.run_id ?? null,
      ...(action === 'start' ? { expected_commit: commit } : {}),
      ...(action === 'stop' && entry.status ? { expected_status: entry.status } : {}),
    },
    status: entry.status,
    branch,
    commit,
    label,
    placeholder: Boolean(entry.wechat?.placeholder),
  }
  actionError.value = ''
  if (action === 'start' && entry.platform !== 'wechat' && !isReady(entry)) void submit(snapshot)
  else {
    // 刷码期间保留原图和弹窗；同一运行的生成时间更新后自动换图。
    if (action !== 'refresh_qr') dialog.value?.close()
    choice.value = snapshot
  }
}
</script>

<template>
  <section
    class="panel project-preview"
    aria-labelledby="project-preview-title"
    data-od-id="project-preview"
  >
    <header class="panel-head">
      <div>
        <h2 id="project-preview-title">主分支预览</h2>
        <p class="quiet small">使用本机主分支的最新提交，不包含未提交的改动。</p>
      </div>
      <div v-if="admin && data?.branch" class="preview-source" aria-label="当前主分支提交">
        <span class="quiet small source-label">当前提交</span>
        <code class="mono"><GitBranch :size="15" />{{ data.branch }}</code>
        <code v-if="data.commit" class="mono short-commit" :title="data.commit">{{
          data.commit.slice(0, 7)
        }}</code>
      </div>
    </header>
    <AsyncState :pending="showLoading" :error="error" label="正在加载预览…" @retry="reload" />
    <p v-if="admin && data?.error" class="preview-notice inline-error small" role="alert">
      {{ data.error }}
    </p>
    <p v-if="actionError && !selected" class="preview-notice inline-error small" role="alert">
      {{ actionError }}
    </p>
    <template v-if="data && !error">
      <ul v-if="platforms.length" class="preview-list" :class="{ 'is-admin': admin }">
        <li
          v-for="entry in platforms"
          :key="entry.platform"
          class="preview-row"
          :data-platform="entry.platform"
        >
          <div class="preview-name">
            <component :is="icons[entry.platform]" :size="21" />
            <div>
              <h3>{{ platformName(entry.platform) }}</h3>
              <p v-if="isReady(entry)" class="quiet small preview-caption">
                {{ platformCaption(entry) }}
              </p>
            </div>
          </div>
          <div class="preview-status" aria-live="polite">
            <span>
              <i
                class="preview-lamp"
                :class="
                  entry.status === 'queued' || entry.wechat?.qr_refreshing
                    ? 'c'
                    : buildStatusTone(entry.wechat?.qr_error ? 'failed' : (entry.status ?? 'idle'))
                "
                aria-hidden="true"
              ></i>
              {{ statusText(entry) }}
            </span>
            <p
              v-if="
                entry.commit &&
                (!admin || entry.commit !== data.commit || entry.branch !== data.branch)
              "
              class="quiet small"
            >
              {{ isReady(entry) ? '产物来源' : '运行来源' }}：<code
                class="mono"
                :title="entry.commit"
                >{{ entry.branch }} · {{ entry.commit.slice(0, 7) }}</code
              >
              <span v-if="admin && data.commit && entry.status === 'stopped'">
                主分支已变化，请重新构建。
              </span>
            </p>
            <p
              v-if="previewHint(entry)"
              class="small"
              :class="entry.status === 'failed' ? 'inline-error' : 'quiet'"
            >
              {{ previewHint(entry) }}
            </p>
          </div>
          <div class="preview-controls">
            <template v-if="isReady(entry)">
              <button
                v-if="entry.platform === 'wechat' ? admin && offersRefresh(entry) : canStart(entry)"
                type="button"
                class="button button-secondary square-control preview-aux-control"
                :aria-label="`${platformName(entry.platform)}：${entry.platform === 'wechat' ? '刷新预览码' : '重新构建'}`"
                :title="
                  entry.platform === 'wechat'
                    ? cooldown
                      ? `${cooldown} 秒后可再次刷新`
                      : '刷新预览码'
                    : '重新构建'
                "
                :disabled="busy || (entry.platform === 'wechat' && !canRefresh(entry))"
                @click="
                  entry.platform === 'wechat'
                    ? choose('refresh_qr', entry, '刷新预览码')
                    : choose('start', entry, '重新构建')
                "
              >
                <RefreshCw :size="16" />
              </button>
              <button
                type="button"
                class="button button-primary preview-main-control"
                aria-haspopup="dialog"
                @click="openDetails(entry, 'result', $event)"
              >
                <component
                  :is="
                    entry.platform === 'static'
                      ? ExternalLink
                      : entry.platform === 'wechat'
                        ? QrCode
                        : PackageOpen
                  "
                  :size="16"
                />
                {{
                  entry.platform === 'static'
                    ? '查看预览'
                    : entry.platform === 'wechat'
                      ? '查看预览码'
                      : '查看安装包'
                }}
              </button>
            </template>
            <template v-else>
              <button
                v-if="
                  canViewLog(entry) &&
                  (isBuilding(entry) || entry.status === 'failed' || entry.status === 'stopped')
                "
                type="button"
                class="text-button"
                :class="admin ? 'preview-aux-control' : 'preview-main-control'"
                aria-haspopup="dialog"
                @click="openDetails(entry, 'log', $event)"
              >
                <ScrollText :size="15" /> 查看日志
              </button>
              <button
                v-if="canStop(entry)"
                type="button"
                class="button button-secondary preview-main-control"
                :disabled="busy"
                @click="choose('stop', entry, stopLabel(entry))"
              >
                <Square :size="15" /> {{ stopLabel(entry) }}
              </button>
              <button
                v-else-if="canStart(entry)"
                type="button"
                class="button button-secondary preview-main-control"
                :disabled="busy"
                @click="
                  choose(
                    'start',
                    entry,
                    entry.status === 'failed' ? '重试' : startLabels[entry.platform],
                  )
                "
              >
                <component
                  :is="
                    entry.platform === 'static'
                      ? Globe
                      : entry.platform === 'wechat'
                        ? QrCode
                        : Package
                  "
                  :size="16"
                />
                {{ entry.status === 'failed' ? '重试' : startLabels[entry.platform] }}
              </button>
              <RouterLink
                v-else-if="admin && (!entry.configured || !entry.enabled || !entry.build_ready)"
                :to="settingsTarget"
                class="button button-secondary preview-main-control"
              >
                <Settings :size="15" />
                {{ entry.configured && !entry.enabled ? '去启用' : '查看配置' }}
              </RouterLink>
            </template>
          </div>
        </li>
      </ul>
      <div v-else class="empty-state">
        <h3 v-if="workspace.user?.preview">隔离预览副本不提供项目预览</h3>
        <template v-else>
          <h3>{{ admin ? '未识别到匹配的构建预览端' : '暂无已就绪的项目预览' }}</h3>
          <p class="quiet">
            {{
              admin
                ? '当前仓库尚未绑定预览构建；如需手动配置网页静态预览或移动端构建，可前往预览设置。'
                : '预览就绪后，可在这里扫码或打开。'
            }}
          </p>
          <RouterLink v-if="admin" class="button button-secondary" :to="settingsTarget">
            <Settings :size="15" /> 前往预览设置
          </RouterLink>
        </template>
      </div>
    </template>
    <footer v-if="admin" class="preview-foot">
      <p class="quiet small"><Info :size="15" /> 各端可独立构建，不会更改问题状态。</p>
      <RouterLink class="text-button" :to="settingsTarget"
        ><Settings :size="15" /> 预览设置 <ChevronRight :size="14"
      /></RouterLink>
    </footer>
  </section>

  <dialog
    v-if="selected"
    ref="details"
    class="panel preview-dialog"
    :class="{ 'preview-log-dialog': selected.mode === 'log' }"
    aria-labelledby="project-preview-detail-title"
    @close="closeDetails"
  >
    <header class="panel-head">
      <div>
        <h2 id="project-preview-detail-title">
          {{ platformName(selected.platform) }} ·
          {{ selected.mode === 'log' ? (admin ? '构建日志' : '脱敏日志') : '主分支预览' }}
        </h2>
        <p class="quiet small">
          运行 #{{ selected.runId }}
          <template v-if="selected.mode === 'result' && result?.commit">
            ·
            <code class="mono" :title="result.commit"
              >{{ result.branch }} · {{ result.commit.slice(0, 7) }}</code
            >
          </template>
        </p>
      </div>
      <button
        type="button"
        class="button button-minimal button-icon"
        aria-label="关闭"
        autofocus
        @click="dialog?.close()"
      >
        <X :size="20" />
      </button>
    </header>
    <div class="inset stack" :class="{ 'preview-log-body': selected.mode === 'log' }">
      <p v-if="actionError" class="inline-error small" role="alert">{{ actionError }}</p>
      <template v-if="selected.mode === 'log' && selectedEntry && canViewLog(selectedEntry)">
        <p v-if="!admin" class="quiet small">仅显示运行阶段和结果，已隐藏构建命令及原始输出。</p>
        <p
          v-if="runLog.error.value && runLog.text.value !== null"
          class="inline-error small"
          role="alert"
        >
          {{ runLog.error.value }}
        </p>
        <div class="log-viewport">
          <AsyncState
            v-if="(runLog.pending.value || runLog.error.value) && runLog.text.value === null"
            :pending="runLog.pending.value"
            :error="runLog.error.value"
            label="正在加载日志…"
            @retry="reloadLog(selected.runId)"
          />
          <pre v-else-if="runLog.text.value" class="build-log">{{ runLog.text.value }}</pre>
          <p v-else class="quiet">执行器还没有写入日志。</p>
        </div>
        <div v-if="!(runLog.error.value && runLog.text.value === null)" class="log-actions">
          <p v-if="logCopy.failed.value" class="inline-error small log-copy-note" role="alert">
            无法访问剪贴板，请手动复制。
          </p>
          <div class="log-action-buttons">
            <button
              type="button"
              class="button button-secondary log-action-button"
              :disabled="!runLog.text.value"
              @click="copyRunLog"
            >
              <component :is="logCopy.copied.value ? Check : Copy" :size="15" />
              {{ logCopy.copied.value ? '已复制' : '复制日志' }}
            </button>
            <button
              type="button"
              class="button button-secondary log-action-button"
              :disabled="runLog.pending.value"
              @click="reloadLog(selected.runId)"
            >
              <RefreshCw :size="15" />
              {{ runLog.pending.value ? '刷新中…' : '刷新日志' }}
            </button>
          </div>
        </div>
        <button
          v-if="result?.platform === 'wechat'"
          type="button"
          class="text-button back-to-qr"
          @click="openDetails(result, 'result')"
        >
          <ArrowLeft :size="15" /> 查看预览码
        </button>
      </template>
      <template v-else-if="selected.mode === 'result' && result && workspace.user && !error">
        <p v-if="previewHint(result)" class="notice notice-warn small">{{ previewHint(result) }}</p>
        <ProjectPreviewArtifact
          :key="`${workspace.user.id}:${project.id}:${selected.runId}`"
          :pid="project.id"
          :entry="result"
          :run-id="selected.runId"
          :user="workspace.user"
        />
        <p v-if="cooldown && offersRefresh(result)" class="quiet small">
          {{ cooldown }} 秒后可再次刷新预览码
        </p>
        <div
          v-if="admin || canViewLog(result) || offersRefresh(result)"
          class="inline-actions result-controls"
        >
          <button
            v-if="canViewLog(result)"
            type="button"
            class="text-button"
            @click="openDetails(result, 'log')"
          >
            <ScrollText :size="15" /> 查看日志
          </button>
          <button
            v-if="offersRefresh(result)"
            type="button"
            class="text-button"
            :disabled="busy || !canRefresh(result)"
            @click="choose('refresh_qr', result, '刷新预览码')"
          >
            <RefreshCw :size="15" /> {{ result.wechat?.qr_refreshing ? '刷新中…' : '刷新预览码' }}
          </button>
          <button
            v-if="result.platform === 'wechat' && canStart(result)"
            type="button"
            class="text-button"
            :disabled="busy"
            @click="choose('start', result, '重新构建')"
          >
            <Hammer :size="15" /> 重新构建
          </button>
          <button
            v-if="canStop(result)"
            type="button"
            class="text-button remove-preview"
            :disabled="busy"
            @click="choose('stop', result, stopLabel(result))"
          >
            <Square v-if="result.platform === 'static'" :size="15" />
            <Trash2 v-else :size="15" />
            {{ stopLabel(result) }}
          </button>
        </div>
      </template>
      <p v-else-if="latest?.status === 'stopped'" class="quiet" role="status">
        当前预览已停止。{{ previewHint(latest) }}
      </p>
      <template v-else-if="latest?.run_id && latest.run_id !== selected.runId">
        <p class="quiet" role="status">
          该预览已被替换。最新运行 #{{ latest.run_id }} · {{ statusText(latest) }}
        </p>
        <button
          v-if="isReady(latest)"
          class="button button-primary"
          type="button"
          @click="openDetails(latest, 'result')"
        >
          {{ latest.platform === 'wechat' ? '查看最新预览码' : '查看最新预览' }}
        </button>
      </template>
      <p v-else class="quiet" role="status">该预览已变化或暂不可用，请关闭后查看最新结果。</p>
    </div>
  </dialog>

  <ConfirmDialog
    v-if="choice && (admin || choice.body.action === 'refresh_qr')"
    :open="true"
    :title="`${choice.label}？`"
    :subject="`${platformName(choice.body.platform)}${choice.commit ? ` · ${choice.branch} · ${choice.commit.slice(0, 7)}` : ''}`"
    :confirm-label="choice.body.action === 'refresh_qr' ? '确认刷新' : `确认${choice.label}`"
    pending-label="正在提交…"
    :pending="busy"
    :danger="choice.body.action === 'stop'"
    :error="isCurrent(choice) || busy ? '' : '预览状态或主分支提交已更新，请取消后重试。'"
    @dismiss="choice = null"
    @confirm="submit(choice)"
  >
    <template v-if="choice.body.action === 'stop'">
      <p v-if="choice.status === 'queued'">取消后，本次任务将退出队列。</p>
      <p v-else-if="choice.status !== 'ready'">
        本次任务将停止，不再提供新的预览。
        <template v-if="choice.body.platform === 'wechat' && !choice.placeholder"
          >已发往微信的请求无法撤回。</template
        >
      </p>
      <p v-else-if="choice.body.platform === 'static'">
        停止会关闭当前运行的网页静态预览服务，预览链接与二维码将立即失效。
      </p>
      <template v-else-if="choice.body.platform === 'wechat'">
        <p>移除后，所有项目成员都无法再从 BugPilot 查看此预览码。如需再次预览，请重新构建。</p>
        <p v-if="!choice.placeholder" class="quiet small">已保存的二维码仍可能有效。</p>
      </template>
      <p v-else>
        移除后，所有项目成员都无法再下载这个安装包，相关安装链接也会失效。已下载的文件无法收回。
      </p>
    </template>
    <template v-else>
      <p v-if="choice.status === 'ready' && choice.body.action === 'start'">
        重新构建会替换这个端现有的预览。
      </p>
      <p v-if="choice.body.action === 'refresh_qr'">
        使用同一构建包更新所有成员看到的预览码。刷新失败会保留旧码，60 秒内无法再次刷新。
      </p>
      <p v-if="choice.placeholder && choice.status === 'ready'" class="notice notice-warn">
        本次只生成占位码，不会上传至微信，无法扫码打开小程序。
      </p>
      <p v-else-if="choice.body.action === 'refresh_qr'" class="notice notice-warn">
        刷新会将现有测试包再次发送至微信，发送后无法撤回。
      </p>
      <p v-else-if="choice.body.platform === 'wechat'" class="notice notice-warn">
        仅生成测试构建。出码会将构建包发送至微信，发送后无法撤回。
      </p>
    </template>
  </ConfirmDialog>
</template>

<style scoped>
.project-preview .panel-head {
  padding: 18px 20px;
}
.preview-source,
.preview-source code,
.preview-name,
.preview-status > span,
.preview-foot,
.preview-foot p {
  display: flex;
  align-items: center;
  gap: 8px;
}
.preview-source {
  flex-wrap: wrap;
  overflow-wrap: anywhere;
}
.preview-source > code:first-of-type {
  font-weight: 700;
}
.short-commit {
  border-left: 1px solid var(--dim);
  padding-left: 10px;
  font-size: 13px;
}
.preview-list {
  list-style: none;
  margin: 0;
  padding: 0;
}
.preview-row {
  display: grid;
  grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr) 138px;
  align-items: center;
  gap: 8px 20px;
  min-height: 85px;
  padding: 16px 20px;
}
.preview-list.is-admin .preview-row {
  grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr) 248px;
}
.preview-row + .preview-row,
.preview-foot {
  border-top: 1px solid var(--line-soft);
}
.preview-name {
  gap: 15px;
}
.preview-name h3 {
  font-size: 16px;
}
.preview-name > svg {
  flex-shrink: 0;
}
.preview-status {
  font-size: 14px;
  overflow-wrap: anywhere;
}
.preview-lamp {
  width: 11px;
  height: 11px;
  flex: none;
  border: 2px solid var(--ink);
  border-radius: 2px;
}
.preview-lamp.y {
  background: var(--yellow);
}
.preview-lamp.c {
  background: var(--cyan);
}
.preview-lamp.p {
  background: var(--pink);
}
.preview-controls {
  display: grid;
  grid-template-columns: 138px;
  align-items: center;
  justify-content: end;
  gap: 10px;
}
.preview-list.is-admin .preview-controls {
  grid-template-columns: minmax(0, 1fr) 138px;
}
.preview-aux-control {
  grid-column: 1;
  justify-self: end;
}
.preview-main-control {
  grid-column: 1;
  width: 100%;
}
.preview-list.is-admin .preview-main-control {
  grid-column: 2;
}
.text-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  min-height: 32px;
  padding: 0 4px;
  color: var(--ink-2);
  font-size: 14px;
  font-weight: 700;
  white-space: nowrap;
  transition: color var(--motion);
}
.text-button:hover:not(:disabled) {
  color: var(--ink);
  text-decoration: underline;
  text-decoration-thickness: 2px;
  text-underline-offset: 0.22em;
}
.text-button:disabled {
  color: var(--dim);
}
.preview-controls .text-button {
  min-height: 36px;
}
@media (max-width: 850px) {
  .preview-name > svg,
  .preview-caption {
    display: none;
  }
  .preview-row {
    grid-template-columns: minmax(0, 0.9fr) minmax(0, 1fr) 126px;
  }
  .preview-list.is-admin .preview-row {
    grid-template-columns: minmax(0, 0.9fr) minmax(0, 1fr) 232px;
  }
  .preview-controls {
    grid-template-columns: 126px;
  }
  .preview-list.is-admin .preview-controls {
    grid-template-columns: minmax(0, 1fr) 126px;
  }
  .preview-main-control {
    padding-inline: 10px;
  }
}
.square-control {
  width: 36px;
  min-width: 36px;
  padding: 0;
}
.preview-foot {
  justify-content: space-between;
  flex-wrap: wrap;
  padding: 14px 20px;
}
.preview-foot .text-button {
  color: var(--ink);
}
.preview-notice {
  padding: 12px 20px;
  overflow-wrap: anywhere;
}
.preview-dialog {
  width: min(560px, calc(100% - 32px));
  max-height: calc(100dvh - 26px);
  margin: auto;
  padding: 0;
  color: var(--ink);
  overscroll-behavior: contain;
}
.preview-dialog.preview-log-dialog {
  width: min(720px, calc(100% - 32px));
}
.preview-dialog.preview-log-dialog[open] {
  display: flex;
  flex-direction: column;
  height: min(620px, calc(100dvh - 48px));
}
.preview-dialog.preview-log-dialog > .panel-head {
  flex: 0 0 auto;
}
.preview-dialog::backdrop {
  background: rgba(17, 17, 17, 0.55);
}
.preview-log-body {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.preview-log-body > :not(.log-viewport) {
  flex: 0 0 auto;
}
.log-viewport {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: auto;
  padding: 10px 12px;
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  background: var(--bg);
  overscroll-behavior: contain;
}
.log-viewport :deep(.async-state) {
  flex: 1 1 auto;
}
.build-log {
  margin: 0;
  font:
    400 12px/1.65 var(--font-mono),
    monospace;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.log-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 10px 12px;
}
.log-copy-note {
  margin-right: auto;
}
.log-action-buttons {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.log-action-button {
  min-width: 112px;
}
.result-controls {
  border-top: 1px solid var(--line-soft);
  padding-top: 12px;
}
.text-button.remove-preview:not(:disabled) {
  color: var(--danger);
  margin-left: auto;
}
.back-to-qr {
  justify-self: start;
  align-self: flex-start;
}
@media (max-width: 600px) {
  .project-preview .panel-head,
  .preview-row,
  .preview-foot {
    padding-inline: 16px;
  }
  .project-preview .panel-head {
    align-items: flex-start;
  }
  .preview-row,
  .preview-list.is-admin .preview-row {
    grid-template-columns: minmax(0, 1fr) 132px;
    grid-template-rows: auto 1fr;
    align-items: start;
    gap: 4px 10px;
    min-height: 77px;
  }
  .preview-caption,
  .preview-name > svg,
  .source-label,
  .preview-foot p {
    display: none;
  }
  .preview-controls,
  .preview-list.is-admin .preview-controls {
    grid-column: 2;
    grid-row: 1 / span 2;
    align-self: start;
    grid-template-columns: 132px;
    justify-items: end;
    gap: 6px;
  }
  .preview-main-control,
  .preview-list.is-admin .preview-main-control {
    grid-column: 1;
    grid-row: 1;
    width: 100%;
    min-height: 44px;
    padding-inline: 10px;
  }
  .preview-aux-control {
    grid-column: 1;
    grid-row: 2;
    justify-self: end;
  }
  .preview-controls .text-button {
    min-height: 36px;
  }
  .preview-controls .square-control {
    width: 40px;
    min-width: 40px;
    min-height: 40px;
    padding: 0;
  }
  .preview-status {
    grid-column: 1;
  }
}
@media (max-width: 470px) {
  .preview-dialog .panel-head {
    flex-wrap: nowrap;
    align-items: flex-start;
    overflow-wrap: anywhere;
  }
  .preview-dialog .panel-head h2 {
    font-size: 17px;
  }
  .result-controls {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 4px 8px;
  }
  .result-controls .text-button {
    width: 100%;
    min-height: 44px;
    justify-content: flex-start;
  }
  .log-action-buttons {
    width: 100%;
  }
  .log-action-button {
    flex: 1;
  }
}
</style>
