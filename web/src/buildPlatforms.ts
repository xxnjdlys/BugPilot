import type { BuildPreview, Preview, ProjectBuildPreview } from './api'

export type PlatformKey = BuildPreview['platform']
export type BuildStatus = NonNullable<BuildPreview['status']>
export type AndroidInfo = NonNullable<BuildPreview['android']>
export type IosInfo = NonNullable<BuildPreview['ios']>

export interface BuildPhase {
  /** 就绪之前的各格对应运行记录里的阶段名 */
  key: string
  /** 全称 */
  full: string
  /** 手机上只显示的短标签 */
  short?: string
}

export interface PlatformWords {
  start: string
  retry: string
  stop: string
}

/** 每个端各自的叫法、阶段与按钮文案，取自设计稿 prototype/build-preview/_src/app.js。 */
export interface PlatformSpec {
  /** 端名：端切换、「处理问题」和句子里的称呼 */
  name: string
  /** 只登记这一个端时的卡头 */
  title: string
  subtitle: string
  /** 运行名，例如「Android 构建 #15」 */
  run: string
  /** 复测版本标签的前缀，例如「Android 预览 #15」 */
  version: string
  /** 产物的叫法 */
  noun: string
  phases: BuildPhase[]
  /** 管理员上传的安装包没有构建过程：上传、校验、就绪（目前只有 Android 有） */
  uploadPhases?: BuildPhase[]
  /** 构建中拿不到更细的阶段时高亮的那一格 */
  buildAt: number
  /** 失败拿不到更细的阶段时高亮的那一格 */
  failAt: number
  /** single 是只登记这一个端时的文案；multi 是登记了多个端、要带上端名时的文案。 */
  single: PlatformWords
  multi: PlatformWords
  /** 只占位、尚不能构建的端（iOS）：不提供任何操作 */
  reserved?: boolean
}

export const platformSpecs: Record<PlatformKey, PlatformSpec> = {
  wechat: {
    name: '微信小程序',
    title: '微信小程序预览',
    subtitle: '用微信真机复测本轮修复。',
    run: '微信构建',
    version: '微信预览',
    noun: '预览码',
    phases: [
      { key: 'queued', full: '排队' },
      { key: 'building', full: '构建' },
      { key: 'uploading', full: '出码' },
      { key: 'ready', full: '就绪' },
    ],
    buildAt: 1,
    failAt: 1,
    single: { start: '生成预览码', retry: '重新生成', stop: '停止构建' },
    multi: { start: '生成微信预览码', retry: '重新生成微信预览码', stop: '停止微信构建' },
  },
  android: {
    name: 'Android',
    title: 'Android 安装包',
    subtitle: '先看这一包走到哪一步，再下载或等待。',
    run: 'Android 构建',
    version: 'Android 预览',
    noun: '安装包',
    phases: [
      { key: 'queued', full: '排队', short: '排队' },
      { key: 'install', full: '安装依赖', short: '依赖' },
      { key: 'compile', full: '编译资源', short: '编译' },
      { key: 'pack', full: '打包签名', short: '打包' },
      { key: 'ready', full: '就绪', short: '就绪' },
    ],
    uploadPhases: [
      { key: 'upload', full: '上传' },
      { key: 'verify', full: '校验' },
      { key: 'ready', full: '就绪' },
    ],
    buildAt: 3,
    failAt: 3,
    single: { start: '构建安装包', retry: '重试构建', stop: '停止构建' },
    multi: { start: '构建 Android 安装包', retry: '重试 Android 构建', stop: '停止 Android 构建' },
  },
  ios: {
    name: 'iOS',
    title: 'iOS 安装包',
    subtitle: '先看这一包走到哪一步，再安装或等待。',
    run: 'iOS 构建',
    version: 'iOS 预览',
    noun: '安装包',
    phases: [
      { key: 'queued', full: '排队', short: '排队' },
      { key: 'install', full: '安装依赖', short: '依赖' },
      { key: 'compile', full: '编译签名', short: '编译' },
      { key: 'export', full: '导出安装包', short: '导出' },
      { key: 'ready', full: '就绪', short: '就绪' },
    ],
    uploadPhases: [
      { key: 'upload', full: '上传' },
      { key: 'verify', full: '校验' },
      { key: 'ready', full: '就绪' },
    ],
    buildAt: 2,
    failAt: 2,
    single: { start: '构建安装包', retry: '重试构建', stop: '停止构建' },
    multi: { start: '构建 iOS 安装包', retry: '重试 iOS 构建', stop: '停止 iOS 构建' },
  },
}

export function isPlatformKey(value: string | undefined): value is PlatformKey {
  return value === 'wechat' || value === 'android' || value === 'ios'
}

/** 只登记微信的项目：卡片、按钮、弹窗与请求体都沿用线上的样子，不带端名。 */
export function isLegacyWechat(platforms: BuildPreview[]): boolean {
  const [first, second] = platforms
  return !second && first?.platform === 'wechat'
}

/** 按钮文案随登记的端数变化：只有一个端时不必带上端名。 */
export function platformWords(platforms: BuildPreview[], key: PlatformKey): PlatformWords {
  return platforms.length > 1 ? platformSpecs[key].multi : platformSpecs[key].single
}

const buildStatusTexts: Record<BuildStatus, string> = {
  ready: '可复测',
  queued: '排队中',
  building: '构建中',
  uploading: '出码中',
  failed: '构建失败',
  idle: '未构建',
  stopped: '已移除',
}

/** 状态字与灯色：就绪黄、构建中与出码中青、失败粉，其余白。微信的产物是预览码，叫法不同。 */
export function buildStatusText(key: PlatformKey, status: BuildStatus): string {
  if (key === 'wechat') {
    if (status === 'failed') return '生成失败'
    if (status === 'idle') return '未生成'
  }
  return buildStatusTexts[status]
}

export type BuildTone = '' | 'y' | 'c' | 'p'

export function buildStatusTone(status: BuildStatus): BuildTone {
  if (status === 'ready') return 'y'
  if (status === 'building' || status === 'uploading') return 'c'
  if (status === 'failed') return 'p'
  return ''
}

export const buildBadgeTones: Record<BuildTone, string> = {
  '': 'badge-pending',
  y: 'badge-positive',
  c: 'badge-fixing',
  p: 'badge-negative',
}

/** 管理员在发布复测时附上的安装包：它挂在发布记录上，测试版本是发布时填的文字。 */
export function isUploaded(entry: BuildPreview | ProjectBuildPreview): boolean {
  return (
    (entry.platform === 'android' && entry.android?.source === 'upload') ||
    (entry.platform === 'ios' && entry.ios?.source === 'upload')
  )
}

/** 这一端该走哪条阶段条：上传的安装包是「上传 → 校验 → 就绪」，其余是各自的构建阶段。 */
export function phaseList(entry: BuildPreview | ProjectBuildPreview): BuildPhase[] {
  if (entry.platform === 'static') return []
  const spec = platformSpecs[entry.platform]
  return isUploaded(entry) && spec.uploadPhases ? spec.uploadPhases : spec.phases
}

/** 阶段条当前高亮哪一格：排队在第 0 格，就绪停在最后一格；构建与失败按执行器写入的阶段。 */
export function phasePosition(entry: BuildPreview | ProjectBuildPreview): {
  current: number | null
  failed: boolean
} {
  if (entry.platform === 'static') return { current: null, failed: false }
  const spec = platformSpecs[entry.platform]
  const phases = phaseList(entry)
  const steps = phases.length
  const step = entry.platform === 'ios' ? entry.ios?.step : entry.android?.step
  const at = step ? phases.findIndex((phase) => phase.key === step) : -1
  switch (entry.status ?? 'idle') {
    case 'queued':
      return { current: 0, failed: false }
    case 'building':
      return { current: at > 0 ? at : spec.buildAt, failed: false }
    case 'uploading':
      return { current: steps - 2, failed: false }
    case 'ready':
      return { current: steps - 1, failed: false }
    case 'failed':
      return { current: at > 0 ? at : spec.failAt, failed: true }
    default:
      return { current: null, failed: false }
  }
}

export function platformLabel(entry: BuildPreview | ProjectBuildPreview): string {
  if (entry.run_id == null) return ''
  const version =
    entry.platform === 'static' ? '网页静态预览' : platformSpecs[entry.platform].version
  return `${version} #${entry.run_id}`
}

/** 运行信息的来源：微信叫自动出码，Android 与 iOS 叫修复后自动构建，其余是管理员手动。 */
export function originText(entry: BuildPreview): string {
  if (entry.platform === 'wechat')
    return entry.wechat?.origin === 'auto' ? '自动出码' : '管理员手动'
  const origin = entry.platform === 'ios' ? entry.ios?.origin : entry.android?.origin
  return origin === 'auto' ? '修复后自动构建' : '管理员手动'
}

/** 就绪的安装包来自哪里：BugPilot 构建，或管理员在发布复测时上传。 */
export const androidSourceLabels: Record<NonNullable<AndroidInfo['source']>, string> = {
  build: 'BugPilot 构建',
  upload: '管理员上传',
}

/** iOS 描述文件分发方式标签。 */
export const iosExportMethodLabels: Record<NonNullable<IosInfo['export_method']>, string> = {
  development: 'Development',
  'ad-hoc': 'Ad Hoc',
  enterprise: 'Enterprise',
}

/** 排队、构建或出码中：还没有产出、也没有就绪的阶段。 */
export function isBuilding(entry: { status?: BuildStatus | undefined }): boolean {
  return entry.status === 'queued' || entry.status === 'building' || entry.status === 'uploading'
}

export function readyPlatforms(preview?: Preview | undefined): BuildPreview[] {
  return (preview?.platforms ?? []).filter(
    (entry) => entry.status === 'ready' && entry.run_id != null,
  )
}

export function buildingPlatforms(preview?: Preview | undefined): BuildPreview[] {
  return (preview?.platforms ?? []).filter(isBuilding)
}

/** 详情卡顶部的「测试版本」：发布复测沿用问题上的文字，否则列出全部就绪的端。 */
export function testVersionLabels(preview: Preview | undefined, testVersion: string): string[] {
  const source = preview?.acceptance_platform
  if (source === 'release' || source === 'web' || source === 'static')
    return testVersion ? [testVersion] : []
  // 上传的安装包没有「Android 预览 #N」：它随发布复测来，测试版本就是发布时填的文字。
  const ready = readyPlatforms(preview).map((entry) =>
    isUploaded(entry) && testVersion ? testVersion : platformLabel(entry),
  )
  if (ready.length) return ready
  return testVersion ? [testVersion] : []
}
