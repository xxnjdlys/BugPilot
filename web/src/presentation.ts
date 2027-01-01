import type {
  Bug,
  BuildPreview,
  Preview,
  PreviewHint,
  Project,
  RepairRisk,
  Run,
  Transition,
  User,
} from './api'
import {
  isBuilding,
  isLegacyWechat,
  isPlatformKey,
  isUploaded,
  platformSpecs,
} from './buildPlatforms'

export const statusLabels = {
  pending: '待处理',
  fixing: '修复中',
  modified: '已修改',
  retest: '待复测',
  closed: '已关闭',
  more: '待补充',
  manual: '待人工确认',
} satisfies Record<Bug['status'], string>

export const OPEN_STATUS_FILTER = 'open' as const
export type StatusFilter = '' | typeof OPEN_STATUS_FILTER | Bug['status']

export function isStatusFilter(value: unknown): value is Exclude<StatusFilter, ''> {
  return (
    value === OPEN_STATUS_FILTER ||
    (typeof value === 'string' && Object.hasOwn(statusLabels, value))
  )
}

export function statusFilterLabel(value: Exclude<StatusFilter, ''>) {
  return value === OPEN_STATUS_FILTER ? '未关闭' : statusLabels[value]
}

export interface MemberFilterOption {
  value: string
  label: string
}

export function memberFilterOptions(
  reporters: Readonly<Record<string, string>>,
  currentUser?: User | null,
): MemberFilterOption[] {
  const entries = Object.entries(reporters).map(([key, name]) => {
    const id = Number(key)
    const isCurrent = Boolean(currentUser && id === currentUser.id)
    const currentName = isCurrent ? (currentUser?.name.trim() ?? '') : ''
    const baseName = currentName || name.trim() || `成员 #${id}`
    return { id, baseName, isCurrent }
  })
  const nameCounts = new Map<string, number>()
  for (const entry of entries) {
    nameCounts.set(entry.baseName, (nameCounts.get(entry.baseName) ?? 0) + 1)
  }
  return entries
    .sort((a, b) => {
      if (a.isCurrent !== b.isCurrent) return a.isCurrent ? -1 : 1
      return a.baseName.localeCompare(b.baseName, 'zh-CN') || a.id - b.id
    })
    .map((entry) => {
      const disambiguated =
        (nameCounts.get(entry.baseName) ?? 0) > 1
          ? `${entry.baseName} (#${entry.id})`
          : entry.baseName
      return {
        value: String(entry.id),
        label: entry.isCurrent ? `${disambiguated}（我）` : disambiguated,
      }
    })
}

export const flow = ['pending', 'fixing', 'modified', 'retest', 'closed'] as const
export const priorities = [0, 1, 2, 3] as const
export const priorityLabels = ['紧急', '高', '普通', '低'] as const

export function statusCount(project: Project, status: Bug['status']) {
  return project.counts[status] ?? 0
}

export function sumCounts(projects: Project[], status: Bug['status']) {
  return projects.reduce((total, project) => total + statusCount(project, status), 0)
}

export function issueTitle(description: string) {
  return description.split(/\r?\n/, 1)[0]?.trim() || '未填写描述'
}

const dateFormatter = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
})
const fullDateFormatter = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
})
export function dateText(value: string, full = false) {
  const date = new Date(value)
  return Number.isNaN(date.valueOf())
    ? '—'
    : (full ? fullDateFormatter : dateFormatter).format(date)
}

/** 安装包的大小：1 MiB 以上保留一位小数，其余取整到 KiB。 */
export function formatSize(bytes: number) {
  return bytes >= 1048576
    ? `${(bytes / 1048576).toFixed(1)} MiB`
    : `${Math.max(1, Math.round(bytes / 1024))} KiB`
}

export const resultLabels: Record<string, string> = {
  queued: '等待执行',
  running: '运行中',
  starting: '正在启动',
  building: '构建中',
  uploading: '出码中',
  ready: '可复测',
  released: '已发布',
  modified: '已修改',
  waiting: '等待合入',
  merged: '已合入',
  failed: '失败',
  stopped: '已停止',
  more: '待补充',
  manual: '待人工确认',
  interrupted: '运行中断',
}
export const stageLabels: Record<string, string> = {
  prepare: '准备工作区',
  agent: 'Agent 修复',
  validate: '运行验证',
  commit: '本地提交',
  preview: '隔离预览',
  wechat: '微信预览',
  release: '测试版本',
  build: '构建预览',
  merge: '合入基线分支',
  finished: '已结束',
}
export function runStatus(run: Run) {
  if (run.merge_hint === 'manually_merged') return '已手动合入'
  return resultLabels[run.result] ?? (run.result || '无结果')
}

export function previewHintLabel(hint: PreviewHint): string {
  const count = hint.count && hint.count > 1 ? hint.count : 2
  if (hint.state === 'failed') {
    if (hint.channel === 'wechat') return '微信预览失败'
    if (hint.channel === 'android') return 'Android 构建失败'
    if (hint.channel === 'ios') return 'iOS 构建失败'
    if (hint.channel === 'preview') return '预览启动失败'
    return `${count} 端预览失败`
  }
  if (hint.state === 'queued') {
    if (hint.channel === 'wechat') return '微信排队出码'
    if (hint.channel === 'android') return 'Android 排队构建'
    if (hint.channel === 'ios') return 'iOS 排队构建'
    if (hint.channel === 'preview') return '排队启动预览'
    return `${count} 端排队构建`
  }
  if (hint.state === 'uploading') {
    return hint.channel === 'wechat' ? '微信出码中' : '预览出码中'
  }
  if (hint.state === 'starting') {
    return hint.channel === 'preview' ? '预览启动中' : '正在启动预览'
  }
  if (hint.channel === 'wechat') return '微信构建中'
  if (hint.channel === 'android') return 'Android 构建中'
  if (hint.channel === 'ios') return 'iOS 构建中'
  if (hint.channel === 'preview') return '预览构建中'
  return `${count} 端构建中`
}
// 构建运行按端命名：Android 与 iOS 各有自己的预览，看不出端时退回通用叫法。
export function runStageLabel(run: Run) {
  if (run.number == null) {
    if (run.stage === 'preview') return '网页静态预览 · 主分支预览'
    const platform = run.stage === 'wechat' ? 'wechat' : run.platform
    return isPlatformKey(platform) ? `${platformSpecs[platform].name} · 主分支预览` : '主分支预览'
  }
  if (run.stage !== 'build') return stageLabels[run.stage] ?? run.stage
  return isPlatformKey(run.platform)
    ? platformSpecs[run.platform].version
    : (stageLabels.build ?? '')
}

export function runTarget(run: Run) {
  return run.number == null
    ? { name: 'project-preview', params: { pid: run.project_id } }
    : { name: 'issue', params: { pid: run.project_id, number: run.number } }
}

export const actionLabels = {
  release: '发布复测',
  close: '确认并关闭',
  cancel_merge: '取消等待合入',
  resolve_conflict: 'AI 隔离解决冲突',
  reopen: '打回重开',
  retry: '重新排队',
  approve_repair: '确认风险，允许 AI 修复',
  manual: '转人工确认',
  more: '请求补充',
  start_preview: '启动预览',
  stop_preview: '停止预览',
  refresh_qr: '重新出码',
} satisfies Record<Transition['action'], string>

/** 按钮与弹窗标题共用的动作文案：作用于某个端时取端注册表的叫法，其余沿用通用文案。 */
export function actionLabel(
  action: Transition['action'],
  platform?: BuildPreview | undefined,
  multi = false,
) {
  if (!platform) return actionLabels[action]
  // 只登记微信的项目沿用线上的叫法：生成与停止都用通用文案。
  if (!multi && platform.platform === 'wechat')
    return action === 'start_preview' ? '生成预览码' : actionLabels[action]
  const words = multi
    ? platformSpecs[platform.platform].multi
    : platformSpecs[platform.platform].single
  if (action === 'start_preview') {
    return platform.status === 'ready' || platform.status === 'failed' ? words.retry : words.start
  }
  return action === 'stop_preview' ? words.stop : actionLabels[action]
}

export const wechatTargetLabels = { test: '测试构建', prod: '正式构建' } as const

export interface IssueAction {
  action: Transition['action']
  /** 这个动作作用于哪个端；不带端的是单槽预览或整条问题的动作 */
  platform?: BuildPreview['platform']
}

/** 各构建端是否已登记构建命令；传入布尔值时对 Android 与 iOS 同时生效。 */
export type BuildReady = boolean | { android?: boolean; ios?: boolean }

export function isPlatformBuildReady(
  platform: BuildPreview['platform'],
  buildReady: BuildReady = true,
): boolean {
  if (platform !== 'android' && platform !== 'ios') return true
  if (typeof buildReady === 'boolean') return buildReady
  return platform === 'ios' ? buildReady.ios === true : buildReady.android === true
}

// 端预览从排队到停止前的状态；服务端对同样的集合做权限与运行编号校验。
const platformActive = new Set<NonNullable<BuildPreview['status']>>([
  'queued',
  'building',
  'uploading',
  'ready',
])

function platformActions(
  bug: Bug,
  user: User,
  reporter: boolean,
  platforms: BuildPreview[],
  buildReady: BuildReady,
): IssueAction[] {
  const actions: IssueAction[] = []
  const active = (entry: BuildPreview) => entry.status != null && platformActive.has(entry.status)
  const wechat = platforms.find((entry) => entry.platform === 'wechat')
  if (wechat && isLegacyWechat(platforms)) {
    // 只登记微信的项目：动作、条件与顺序都与线上一致，只是每项带上端。
    const status = wechat.status
    const current = status != null && platformActive.has(status)
    const ready = status === 'ready'
    if (
      user.admin &&
      wechat.enabled &&
      ((bug.status === 'modified' && !current) || (bug.status === 'retest' && ready))
    )
      actions.push({ action: 'start_preview', platform: 'wechat' })
    if (user.admin && current && (bug.status === 'modified' || bug.status === 'retest'))
      actions.push({ action: 'stop_preview', platform: 'wechat' })
    if (refreshable(bug, user, reporter, wechat))
      actions.push({ action: 'refresh_qr', platform: 'wechat' })
    if (bug.status === 'modified' && user.admin && !current) actions.push({ action: 'release' })
    if (bug.status === 'retest' && (user.admin || reporter))
      actions.push({ action: 'close' }, { action: 'reopen' })
    if ((bug.status === 'pending' || bug.status === 'modified') && user.admin && !current)
      actions.push({ action: 'more' }, { action: 'manual' })
    return actions
  }
  // 其余构建预览项目按设计稿。这张清单同时供卡片使用：待复测时各端的重建、
  // 重新出码与停止放在卡片里，「处理问题」只显示关闭与打回。
  if (bug.status === 'retest' && (user.admin || reporter))
    actions.push({ action: 'close' }, { action: 'reopen' })
  if (user.admin && (bug.status === 'modified' || bug.status === 'retest')) {
    // 没在构建的端可以生成、重试或重建；项目停用或尚未支持的端不再生成。
    // Android / iOS 没登记构建命令时同样不生成：卡片与「处理问题」以同一份清单为准。
    for (const entry of platforms) {
      if (
        entry.enabled &&
        !entry.reserved &&
        !isBuilding(entry) &&
        isPlatformBuildReady(entry.platform, buildReady)
      )
        actions.push({ action: 'start_preview', platform: entry.platform })
    }
    // 就绪与构建中的端可以停止：项目停用后仍保留对现有就绪预览的停止。
    for (const entry of platforms) {
      if (entry.status === 'ready' || isBuilding(entry))
        actions.push({ action: 'stop_preview', platform: entry.platform })
    }
  }
  // 重新出码只属于微信：测试构建提报人可用，正式构建只属于管理员；刷码进行中不再提供。
  if (wechat && refreshable(bug, user, reporter, wechat))
    actions.push({ action: 'refresh_qr', platform: 'wechat' })
  // 发布复测、「请求补充」与「转人工确认」要求没有任何端在排队、构建、出码或就绪。
  if (
    (bug.status === 'pending' || bug.status === 'modified') &&
    user.admin &&
    !platforms.some(active)
  ) {
    if (bug.status === 'modified') actions.push({ action: 'release' })
    actions.push({ action: 'more' }, { action: 'manual' })
  }
  // 管理员上传的安装包在待复测时可以换一个：重新打开发布复测，新包随发布替换旧包。
  // 其他端在排队、构建或出码时不发布，与已修改时的发布复测一致。
  if (
    bug.status === 'retest' &&
    user.admin &&
    !platforms.some(isBuilding) &&
    platforms.some((entry) => entry.status === 'ready' && isUploaded(entry))
  )
    actions.push({ action: 'release' })
  return actions
}

function refreshable(bug: Bug, user: User, reporter: boolean, wechat: BuildPreview) {
  return (
    bug.status === 'retest' &&
    wechat.status === 'ready' &&
    wechat.enabled &&
    !wechat.wechat?.qr_refreshing &&
    (user.admin || (reporter && wechat.wechat?.target === 'test')) &&
    wechat.wechat?.can_refresh !== false
  )
}

/** 管理员可在除「修复中」「已关闭」外的所有状态直接关闭问题。 */
export function canAdminClose(bug: Bug, user?: User | null) {
  return user?.admin === true && bug.status !== 'fixing' && bug.status !== 'closed'
}

export function issueActions(
  bug: Bug,
  user: User,
  preview?: Preview,
  buildReady: BuildReady = true,
  repairRisk?: RepairRisk | null,
): IssueAction[] {
  const reporter = bug.reporter_id === user.id
  if (
    bug.status === 'manual' &&
    user.admin &&
    !user.preview &&
    repairRisk?.revision &&
    repairRisk.matches.length
  )
    return [{ action: 'approve_repair' }, { action: 'retry' }]
  // 重新排队只取决于问题状态和权限，与预览类型无关。
  if (bug.status === 'more' || bug.status === 'manual')
    return user.admin || (bug.status === 'more' && reporter) ? [{ action: 'retry' }] : []
  const platforms = preview?.platforms ?? []
  const previewActive = preview?.status === 'starting' || preview?.status === 'ready'
  if (platforms.length) {
    const actions = platformActions(bug, user, reporter, platforms, buildReady)
    if (user.admin && bug.status === 'modified' && preview?.enabled && !previewActive)
      actions.unshift({ action: 'start_preview' })
    if (user.admin && (bug.status === 'modified' || bug.status === 'retest') && previewActive)
      actions.push({ action: 'stop_preview' })
    return actions
  }
  const actions: IssueAction[] = []
  if (bug.status === 'modified' && user.admin) {
    if (preview?.enabled && !previewActive) actions.push({ action: 'start_preview' })
    if (previewActive) actions.push({ action: 'stop_preview' })
    if (!previewActive) actions.push({ action: 'release' })
  }
  if (bug.status === 'retest' && (user.admin || reporter))
    actions.push({ action: 'close' }, { action: 'reopen' })
  if (bug.status === 'retest' && user.admin && preview?.status === 'ready')
    actions.push({ action: 'stop_preview' })
  if ((bug.status === 'pending' || bug.status === 'modified') && user.admin && !previewActive)
    actions.push({ action: 'more' }, { action: 'manual' })
  return actions
}

export function projectLinks(project: Project) {
  const local = project.lan_url ?? (project.access === 'lan' ? project.url : null)
  const links = []
  if (local) {
    const label = local.startsWith('https://127.0.0.1:') ? '仅本机链接' : '局域网链接'
    links.push({ label, url: local })
  }
  if (project.access === 'both' && project.url !== local) {
    links.push({ label: '外网链接', url: project.url })
  }
  return links
}

export function isIosDevice(): boolean {
  if (typeof navigator === 'undefined') return false
  const ua = navigator.userAgent || ''
  return /iPhone|iPad|iPod/i.test(ua) || (/Macintosh/i.test(ua) && navigator.maxTouchPoints > 1)
}

export function combineAbortSignals(signal: AbortSignal, timeoutMs: number): AbortSignal {
  if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.any === 'function') {
    return AbortSignal.any([signal, AbortSignal.timeout(timeoutMs)])
  }
  const controller = new AbortController()
  if (signal.aborted) {
    controller.abort(signal.reason)
    return controller.signal
  }
  const onAbort = () => {
    window.clearTimeout(timer)
    controller.abort(signal.reason)
  }
  const timer = window.setTimeout(() => {
    signal.removeEventListener('abort', onAbort)
    controller.abort(new DOMException('TimeoutError', 'TimeoutError'))
  }, timeoutMs)
  signal.addEventListener('abort', onAbort, { once: true })
  return controller.signal
}

export async function copyText(value: string) {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value)
      return true
    } catch {
      // Fall through to execCommand fallback for non-secure LAN HTTP origins.
    }
  }
  if (typeof document === 'undefined' || !document.body) return false
  const textarea = document.createElement('textarea')
  textarea.value = value
  textarea.setAttribute('readonly', '')
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  textarea.style.pointerEvents = 'none'
  document.body.appendChild(textarea)
  textarea.focus()
  textarea.select()
  try {
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    document.body.removeChild(textarea)
  }
}
