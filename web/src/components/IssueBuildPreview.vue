<script setup lang="ts">
import {
  AlertTriangle,
  Check,
  ChevronDown,
  Clock,
  Copy,
  Download,
  Package,
  QrCode,
  RefreshCw,
  ScrollText,
  ShieldCheck,
  Smartphone,
  Square,
  Upload,
} from 'lucide-vue-next'
import {
  computed,
  nextTick,
  onMounted,
  onUnmounted,
  shallowRef,
  useId,
  useTemplateRef,
  watch,
} from 'vue'
import { api, checked, errorText } from '../api'
import type {
  Bug,
  BuildPreview,
  InstallLink,
  IosExportMethod,
  Preview,
  Run,
  Transition,
  User,
} from '../api'
import {
  androidSourceLabels,
  buildBadgeTones,
  buildStatusText,
  buildStatusTone,
  buildingPlatforms,
  iosExportMethodLabels,
  isBuilding,
  isUploaded,
  originText,
  phaseList,
  phasePosition,
  type PlatformKey,
  platformLabel,
  platformSpecs,
  platformWords,
  readyPlatforms,
} from '../buildPlatforms'
import {
  type BuildReady,
  copyText,
  dateText,
  formatSize,
  isPlatformBuildReady,
  issueActions,
} from '../presentation'
import { useCopyFeedback } from '../composables/useCopyFeedback'
import { useRunLog } from '../composables/useRunLog'
import { useVisibleRefresh } from '../composables/useVisibleRefresh'
import { requestInstallLink, safePackageDownloadUrl as safeDownloadUrl } from '../installLink'
import BuildPhaseStrip from './BuildPhaseStrip.vue'
import LanCertDialog from './LanCertDialog.vue'
import QrFigure from './QrFigure.vue'
import WechatPreviewQr from './WechatPreviewQr.vue'

// 登记了多个端、或只登记 Android 的项目用这张统一卡；只登记微信的项目沿用线上微信卡。
const props = defineProps<{
  number: number
  pid: string
  bug: Bug
  user: User
  preview: Preview
  runs: Run[]
  /** 各端是否已登记构建命令：没有它对应端不能构建，成员拿不到登记状态，按不能构建处理 */
  buildReady: BuildReady
  /** 扫码 ?ipa=<run_id> 进入时自动切换到指定端 */
  focusPlatform?: PlatformKey | null
}>()
const emit = defineEmits<{
  action: [payload: { action: Transition['action']; platform?: PlatformKey; event: Event }]
}>()

const uid = useId()
const certDialog = useTemplateRef<InstanceType<typeof LanCertDialog>>('certDialog')
const titleId = `${uid}-title`
const panelId = `${uid}-body`
const tabId = (entry: BuildPreview) => `${uid}-tab-${entry.platform}`
const headerIcons = { wechat: QrCode, android: Package, ios: Smartphone }
const tabKeys = ['ArrowLeft', 'ArrowRight', 'Home', 'End']

const platforms = computed(() => props.preview.platforms ?? [])
const multi = computed(() => platforms.value.length > 1)
const admin = computed(() => props.user.admin === true)
const actions = computed(() => issueActions(props.bug, props.user, props.preview, props.buildReady))
const names = computed(() => platforms.value.map((entry) => platformSpecs[entry.platform].name))

// 用户手动选过的端保持选中；扫码带入 focusPlatform 时切到对应端；否则取就绪且运行编号最大的端，再否则最后一项。
const picked = shallowRef<PlatformKey | null>(null)
watch(
  () => props.focusPlatform,
  (targetPlatform) => {
    if (targetPlatform && platforms.value.some((entry) => entry.platform === targetPlatform)) {
      picked.value = targetPlatform
    }
  },
  { immediate: true },
)
const selected = computed(() => {
  const chosen = platforms.value.find((entry) => entry.platform === picked.value)
  if (chosen) return chosen
  const ready = readyPlatforms(props.preview)
  return ready.length
    ? ready.reduce((latest, entry) => ((entry.run_id ?? 0) > (latest.run_id ?? 0) ? entry : latest))
    : platforms.value[platforms.value.length - 1]
})

const current = computed(() => {
  const entry = selected.value
  if (!entry) return null
  const key = entry.platform
  return {
    entry,
    key,
    spec: platformSpecs[key],
    // 上传的安装包走「上传 → 校验 → 就绪」，其余走各自的构建阶段。
    phases: phaseList(entry),
    words: platformWords(platforms.value, key),
    status: entry.status ?? 'idle',
    runId: entry.run_id ?? null,
    position: phasePosition(entry),
    wechat: key === 'wechat' ? (entry.wechat ?? null) : null,
  }
})

// 已关闭、已打回与仅文字测试版本属于整条问题，对全部端生效。
const scene = computed(() => {
  const status = props.bug.status
  if (status === 'closed') return 'closed'
  if (
    (status === 'pending' || status === 'fixing') &&
    platforms.value.some((entry) => entry.status === 'stopped')
  )
    return 'reopened'
  if (
    status === 'retest' &&
    props.preview.acceptance_platform === 'release' &&
    !readyPlatforms(props.preview).length
  )
    return 'manual'
  return 'platform'
})

function statusText(entry: BuildPreview) {
  if (scene.value === 'closed') return '已清理'
  if (scene.value === 'reopened') return '已移除'
  if (scene.value === 'manual') return '无安装包'
  return buildStatusText(entry.platform, entry.status ?? 'idle')
}

// 单端卡头的状态徽章与线上微信卡同款；整条问题的状态下灯保持白色。
const badgeTone = computed(
  () =>
    buildBadgeTones[
      scene.value === 'platform' && current.value ? buildStatusTone(current.value.status) : ''
    ],
)

// ---- 端切换 ---------------------------------------------------------------------------------------------

const tabs = useTemplateRef<HTMLButtonElement[]>('tab')

async function onTabKey(event: KeyboardEvent, index: number) {
  if (!tabKeys.includes(event.key)) return
  event.preventDefault()
  const count = platforms.value.length
  const moved =
    event.key === 'Home'
      ? 0
      : event.key === 'End'
        ? count - 1
        : (index + (event.key === 'ArrowRight' ? 1 : -1) + count) % count
  const next = platforms.value[moved]
  if (!next) return
  picked.value = next.platform
  await nextTick()
  tabs.value?.[moved]?.focus()
}

// ---- 卡身：所选端的运行信息 -------------------------------------------------------------------------------

const shortCommit = computed(() => (props.preview.commit ?? '').slice(0, 8))
const othersReady = computed(() =>
  readyPlatforms(props.preview).some((entry) => entry.platform !== current.value?.key),
)
const otherInFlight = computed(() =>
  buildingPlatforms(props.preview).some((entry) => entry.platform !== current.value?.key),
)

const inFlight = computed(() => current.value != null && isBuilding(current.value.entry))
// 已用时按秒更新，只在所选端排队或构建时计时。
const now = shallowRef(Date.now())
useVisibleRefresh(
  computed(() => (inFlight.value ? 1000 : 0)),
  () => {
    now.value = Date.now()
  },
)
const elapsed = computed(() => {
  const entry = current.value
  if (!inFlight.value || !entry || entry.runId == null) return ''
  const started = props.runs.find((run) => run.id === entry.runId)?.started_at
  const ms = started ? now.value - Date.parse(started) : Number.NaN
  if (!Number.isFinite(ms)) return ''
  const seconds = Math.max(0, Math.floor(ms / 1000))
  const duration = Math.floor(seconds / 60)
    ? `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`
    : `${seconds} 秒`
  return `${entry.status === 'queued' ? '已等待' : '已用时'} ${duration}`
})

const wechatHelp: Record<string, string> = {
  queued: '等待执行器开始构建。',
  building: '正在从本轮修复提交构建小程序。',
  uploading: '正在请求微信生成临时预览码。',
}

const progress = computed(() => {
  const view = current.value
  if (!view) return null
  const phase = view.phases[view.position.current ?? view.spec.buildAt]
  const title =
    view.status === 'queued'
      ? view.key === 'wechat'
        ? '排队中'
        : '排队等待执行器'
      : view.status === 'uploading'
        ? '出码中'
        : view.key === 'wechat'
          ? '构建中'
          : `正在${phase?.full ?? '构建'}`
  const help =
    view.key !== 'wechat'
      ? '构建在隔离目录里进行，单轮最长 35 分钟；完成后自动进入待复测。'
      : view.wechat?.placeholder && view.status === 'uploading'
        ? '正在生成占位二维码，不上传微信。'
        : (wechatHelp[view.status] ?? '')
  return {
    title,
    help,
    step:
      view.position.current == null
        ? ''
        : `第 ${view.position.current + 1} 步 / 共 ${view.phases.length} 步`,
  }
})

// 进行中与失败的运行信息里写明来源：修复后自动构建，或管理员手动。
const origin = computed(() => (current.value ? originText(current.value.entry) : ''))

const fail = computed(() => {
  const view = current.value
  if (!view) return null
  const tail = othersReady.value
    ? '其他端已就绪，仍可继续复测。'
    : otherInFlight.value
      ? '其他端仍在构建，不受影响。'
      : props.bug.status === 'modified'
        ? '问题仍为「已修改」。'
        : ''
  return {
    title: view.key === 'wechat' ? '生成失败' : '构建失败',
    // 失败原因可能为空，为空时只说本轮没有产出。
    text: `${view.entry.error ? `${view.entry.error}，` : ''}本轮没有产出${view.spec.noun}${tail ? `，${tail}` : '。'}`,
  }
})

interface EmptyText {
  title: string
  text: string
  // 修复提交的短哈希；没有修复提交时为空
  pendingFix: string
}

const empty = computed<EmptyText | null>(() => {
  const view = current.value
  if (!view) return null
  if (view.key === 'wechat') {
    return view.status === 'stopped'
      ? {
          title: '预览码已移除',
          text: '本轮二维码不再提供。已发送到微信的请求和旧二维码无法撤回。',
          pendingFix: '',
        }
      : {
          title: '尚未生成二维码',
          text: '可由管理员生成预览码，或使用「发布复测」提供测试版本。',
          pendingFix: '',
        }
  }
  if (view.status === 'stopped') {
    // 上传的那一包被移除后，除了重新构建，还可以在发布复测时再传一个；没登记构建命令时只有后者。
    const again = isUploaded(view.entry)
      ? isPlatformBuildReady(view.key, props.buildReady)
        ? '可以重新构建，或在发布复测时上传新的安装包。'
        : '可以在发布复测时上传新的安装包。'
      : ''
    return {
      title: '安装包已移除',
      text: othersReady.value
        ? '其他已就绪的端不受影响，仍可继续复测。'
        : props.bug.status === 'modified'
          ? `问题回到「已修改」。${again}`
          : '',
      pendingFix: '',
    }
  }
  return {
    title: '还没有安装包',
    text: '安装包就绪后，问题自动进入待复测。',
    pendingFix: shortCommit.value,
  }
})

// ---- 就绪的安装包（Android APK / iOS IPA） --------------------------------------------------------------

const overwrite = '会覆盖已安装的正式版并保留数据；设备上的版本更高时，需要先卸载。'
const iosInstallNotice =
  '无线安装需在 iPhone Safari 打开局域网 HTTPS 地址并先信任根证书；Development / Ad Hoc 包仅限描述文件已登记 UDID 的设备安装。'
const scanHint = '用系统相机或浏览器扫码，微信扫一扫不能下载 APK。'
const iosScanHint =
  '用 iPhone 系统相机或 Safari 扫码（微信扫一扫不支持无线安装 IPA）；首次使用需先信任 BugPilot 根证书。'

// 所选的端是管理员上传的安装包：阶段条、页脚与管理菜单都按它来。
const uploaded = computed(() => current.value != null && isUploaded(current.value.entry))

interface ReadyPackageView {
  kind: 'android' | 'ios'
  source: 'build' | 'upload'
  name: string
  version: string
  packageName: string
  versionCode: number
  buildNumber: string
  exportMethod: IosExportMethod
  deviceCount: number
  profileExpiresAt: string
  teamId: string
  size: number
  sha256: string
  cert: string
  readyAt: string
  downloadUrl: string
  qrUrl: string
  versionLabel: string
}

const pkg = computed<ReadyPackageView | null>(() => {
  const view = current.value
  if (!view || view.status !== 'ready' || view.key === 'wechat') return null
  if (view.key === 'ios') {
    const info = view.entry.ios
    const name = info?.label || info?.bundle_id || view.spec.title
    return {
      kind: 'ios',
      source: info?.source ?? 'build',
      name,
      version: info?.version_name ?? '',
      packageName: info?.bundle_id ?? '',
      versionCode: 0,
      buildNumber: info?.build_number ?? '',
      exportMethod: info?.export_method ?? 'development',
      deviceCount: info?.device_count ?? 0,
      profileExpiresAt: info?.profile_expires_at ?? '',
      teamId: info?.team_id ?? '',
      size: info?.size ?? 0,
      sha256: info?.sha256 ?? '',
      cert: info?.cert_sha256 ?? '',
      readyAt: info?.ready_at ?? '',
      downloadUrl: info?.download_url ?? '',
      qrUrl: info?.qr_url ?? '',
      versionLabel: isUploaded(view.entry)
        ? props.bug.test_version || platformLabel(view.entry)
        : platformLabel(view.entry),
    }
  }
  const info = view.entry.android
  // 应用名依次退回包名与端的叫法。
  const name = info?.label || info?.package_name || view.spec.title
  return {
    kind: 'android',
    source: info?.source ?? 'build',
    name,
    version: info?.version_name ?? '',
    packageName: info?.package_name ?? '',
    versionCode: info?.version_code ?? 0,
    buildNumber: '',
    exportMethod: 'development',
    deviceCount: 0,
    profileExpiresAt: '',
    teamId: '',
    size: info?.size ?? 0,
    sha256: info?.sha256 ?? '',
    cert: info?.cert_sha256 ?? '',
    readyAt: info?.ready_at ?? '',
    downloadUrl: info?.download_url ?? '',
    qrUrl: info?.qr_url ?? '',
    // 上传的包随发布复测来，版本写发布时填的测试版本。
    versionLabel: isUploaded(view.entry)
      ? props.bug.test_version || platformLabel(view.entry)
      : platformLabel(view.entry),
  }
})

const isExternalEntry = computed(() => {
  if (props.user.entry === 'external') return true
  if (props.user.entry === 'lan') return false
  if (typeof window === 'undefined') return false
  return window.location.hostname.endsWith('.workers.dev')
})

// 免登直装链接绑定签发者、项目、端和运行编号。
const installLinks = shallowRef<Record<string, InstallLink | undefined>>({})
const installLinkPending = shallowRef(false)
const installLinkCopied = shallowRef(false)
let installRequest = 0
let copyResetTimer: ReturnType<typeof setTimeout> | undefined

watch([() => props.user.id, () => props.pid], () => {
  installLinks.value = {}
})

const activeInstallKey = computed(() => {
  if (!pkg.value || current.value?.runId == null) return ''
  return `${props.user.id}:${props.pid}:${pkg.value.kind}:${current.value.runId}`
})
const activeInstallLink = computed<InstallLink | null>(() => {
  const key = activeInstallKey.value
  return key ? (installLinks.value[key] ?? null) : null
})
watch(activeInstallLink, (link, _, cleanup) => {
  if (!link) return
  const key = activeInstallKey.value
  const timer = window.setTimeout(
    () => {
      installLinks.value = { ...installLinks.value, [key]: undefined }
    },
    Date.parse(link.expires_at) - Date.now(),
  )
  cleanup(() => window.clearTimeout(timer))
})
const activeTrustedCert = computed(() => activeInstallLink.value?.trusted_cert === true)
const activeQrUrl = computed(() => activeInstallLink.value?.qr_data_url || pkg.value?.qrUrl || '')
const activeQrCaption = computed(() => {
  if (!pkg.value) return ''
  if (activeTrustedCert.value) {
    return pkg.value.kind === 'ios' ? '微信 / 相机扫码免登无线安装' : '微信 / 相机扫码免登下载'
  }
  if (activeInstallLink.value) {
    return pkg.value.kind === 'ios' ? 'iPhone 相机 / Safari 免登安装' : '系统相机 / 浏览器免登下载'
  }
  return pkg.value.kind === 'ios' ? 'iPhone 相机或 Safari 扫码' : '系统相机或浏览器扫码'
})
const activeQrHint = computed(() => {
  if (!pkg.value) return ''
  const externalNote = isExternalEntry.value
    ? ' 直装二维码指向局域网地址，仅同 Wi-Fi 设备可用；不在局域网请直接点击左侧按钮下载安装包。'
    : ''
  if (activeTrustedCert.value) {
    return (
      (pkg.value.kind === 'ios'
        ? '支持微信、iPhone 系统相机或 Safari 扫码无线安装（微信内按提示点右上角转 Safari 打开；免登录、免装根证书，30 分钟有效）。'
        : '支持微信、系统相机或浏览器扫码下载安装（微信内按提示点右上角转浏览器打开；免登录、免装根证书，30 分钟有效）。') +
      externalNote
    )
  }
  if (activeInstallLink.value) {
    return (
      (pkg.value.kind === 'ios'
        ? '用 iPhone 系统相机或 Safari 扫码，免登录直接无线安装（需同一 Wi-Fi，30 分钟有效；首次使用需先信任 BugPilot 根证书）。'
        : '用系统相机或手机浏览器扫码，免登录直接下载安装（需同一 Wi-Fi，30 分钟有效；微信扫一扫不支持下载 APK）。') +
      externalNote
    )
  }
  return pkg.value.kind === 'ios' ? iosScanHint : scanHint
})

function expireClockText(iso: string): string {
  const parsed = Date.parse(iso)
  if (!Number.isFinite(parsed)) return ''
  const date = new Date(parsed)
  const hh = String(date.getHours()).padStart(2, '0')
  const mm = String(date.getMinutes()).padStart(2, '0')
  return `${hh}:${mm}`
}

async function fetchInstallLink(kind: 'android' | 'ios', runId: number, revokePrevious = false) {
  const key = activeInstallKey.value
  const request = ++installRequest
  installLinkPending.value = true
  try {
    const link = await requestInstallLink(
      props.pid,
      runId,
      { platform: kind, revoke_previous: revokePrevious },
      AbortSignal.timeout(10_000),
    )
    if (link && request === installRequest && key === activeInstallKey.value) {
      installLinks.value = {
        ...installLinks.value,
        [key]: link === 'inaccessible' ? undefined : link,
      }
    }
  } finally {
    if (request === installRequest) installLinkPending.value = false
  }
}

watch(
  () => [activeInstallKey.value, pkg.value?.kind, current.value?.runId] as const,
  ([key, kind, runId], previous) => {
    if (key === previous?.[0] && installLinkPending.value) return
    installLinkCopied.value = false
    installLinkPending.value = false
    if (!kind || runId == null) return
    const existing = installLinks.value[key]
    const stillValid = existing && Date.parse(existing.expires_at) - Date.now() > 60_000
    if (!stillValid) {
      void fetchInstallLink(kind, runId, false)
    }
  },
  { immediate: true },
)

async function refreshInstallLink() {
  if (!pkg.value || current.value?.runId == null || installLinkPending.value) return
  installLinkCopied.value = false
  await fetchInstallLink(pkg.value.kind, current.value.runId, true)
}

async function copyInstallLink() {
  const url = activeInstallLink.value?.install_url
  if (!url) return
  const ok = await copyText(url)
  installLinkCopied.value = ok
  if (copyResetTimer) clearTimeout(copyResetTimer)
  if (ok) {
    copyResetTimer = setTimeout(() => {
      installLinkCopied.value = false
    }, 2200)
  }
}

// 局域网 HTTPS 下提供 iOS 无线 OTA 直装（itms-services://）；回环 HTTP 或外网入口降级为下载 IPA。
const canOtaInstall = computed(() => {
  if (typeof window === 'undefined') return false
  if (isExternalEntry.value) return false
  const { protocol, hostname } = window.location
  return (
    protocol === 'https:' &&
    hostname !== '127.0.0.1' &&
    hostname !== 'localhost' &&
    hostname !== '[::1]'
  )
})
const otaPending = shallowRef(false)
const otaError = shallowRef('')
watch(
  () => [current.value?.key, current.value?.runId],
  () => {
    otaError.value = ''
    otaPending.value = false
  },
)

async function installIpaOnDevice() {
  const runId = current.value?.runId
  if (runId == null || otaPending.value) return
  otaPending.value = true
  otaError.value = ''
  try {
    const link = await checked(
      api.POST('/api/projects/{pid}/runs/{run_id}/ipa/ota-token', {
        params: { path: { pid: props.pid, run_id: runId } },
        signal: AbortSignal.timeout(15_000),
      }),
    )
    if (link.install_url.startsWith('itms-services://')) {
      window.location.assign(link.install_url)
    }
  } catch (cause) {
    otaError.value = errorText(cause)
  } finally {
    otaPending.value = false
  }
}

// ---- 就绪的微信预览 ---------------------------------------------------------------------------------------

const placeholder = computed(() => current.value?.wechat?.placeholder === true)
const target = computed(() => current.value?.wechat?.target ?? 'test')
const targetLabel = computed(() => (target.value === 'prod' ? '正式构建' : '测试构建'))
const robot = computed(() => {
  const value = current.value?.wechat?.robot ?? 0
  return value > 0 ? value : null
})

// ---- 关闭后的说明 -----------------------------------------------------------------------------------------

const mergeQueued = computed(() =>
  props.runs.some((run) => run.stage === 'merge' && ['queued', 'running'].includes(run.result)),
)
// 关闭或打回后整卡只剩一段说明；历史验收版本取后端在关闭时留下的测试版本。
const issueNote = computed(() => {
  if (scene.value === 'closed') {
    const cleaned = multi.value ? `${names.value.join('、')} 的预览已清理` : '安装包已清理'
    const history = props.bug.test_version ? `历史验收版本：${props.bug.test_version}。` : ''
    return `${cleaned}${mergeQueued.value ? '，本地合入已排队' : ''}。${history}`
  }
  if (scene.value === 'reopened')
    return `${multi.value ? '本轮各端的预览已移除。' : '本轮安装包已移除。'}新的修复提交完成后会重新构建。`
  return ''
})

// ---- 动作：卡内的按钮都交给「处理问题」的确认弹窗 ---------------------------------------------------------

function can(action: Transition['action'], platform?: PlatformKey) {
  return actions.value.some((item) => item.action === action && item.platform === platform)
}

// 项目启用了 Android 或 iOS 却没登记构建命令：这一端不能构建（动作清单里没有它）。只向管理员说明，成员本来就不能构建。
const noBuild = computed(() => {
  const view = current.value
  if (!admin.value || !view || view.entry.reserved || view.entry.enabled === false) return false
  if (view.key !== 'android' && view.key !== 'ios') return false
  return !isPlatformBuildReady(view.key, props.buildReady)
})
// 能发布复测时顺带说可以附上传的安装包；待复测等不能发布的状态只说不能构建。
const noBuildText = computed(() =>
  can('release')
    ? '尚未登记构建命令，暂不能构建；可在发布复测时附上安装包。'
    : '尚未登记构建命令，暂不能构建。',
)

function fire(action: Transition['action'], event: Event, platform?: PlatformKey) {
  closeMenu()
  emit('action', { action, ...(platform ? { platform } : {}), event })
}

// 页脚的主按钮与说明：微信重新出码；管理员上传的安装包用替换（再发布一次复测）；其余重新构建。
// 能做什么由动作清单决定，例如别的端还在构建时不能发布，上传的那一端也退回重新构建。
const footMain = computed(() => {
  const view = current.value
  if (!view) return 'none'
  if (view.key === 'wechat' && can('refresh_qr', 'wechat')) return 'refresh'
  if (uploaded.value && can('release')) return 'replace'
  if (can('start_preview', view.key)) return 'rebuild'
  return 'none'
})
const footNote = computed(() => {
  const view = current.value
  if (!view) return ''
  if (view.entry.enabled === false) return '项目已停用该端预览，仅保留当前就绪版本。'
  if (view.key === 'wechat')
    return '重新出码只换二维码，本轮复测版本不变；重新生成会更新复测版本编号。'
  if (footMain.value === 'replace') return '替换后旧安装包会被移除，复测版本以新上传的为准。'
  // 没登记构建命令时页脚没有「重新构建」，说明换成原因。
  if (noBuild.value) return noBuildText.value
  return '重新构建会替换当前安装包并更新复测版本编号，不影响确认关闭。'
})

// 「管理」菜单：点外面或按 Esc 收起。
const menu = useTemplateRef<HTMLDetailsElement>('menu')
function closeMenu() {
  if (menu.value?.open) menu.value.open = false
}
function onDocumentClick(event: MouseEvent) {
  const element = menu.value
  if (element?.open && event.target instanceof Node && !element.contains(event.target))
    element.open = false
}
function onDocumentKeydown(event: KeyboardEvent) {
  const element = menu.value
  if (event.key !== 'Escape' || !element?.open) return
  element.open = false
  element.querySelector('summary')?.focus({ preventScroll: true })
}
onMounted(() => {
  document.addEventListener('click', onDocumentClick)
  document.addEventListener('keydown', onDocumentKeydown)
})
onUnmounted(() => {
  document.removeEventListener('click', onDocumentClick)
  document.removeEventListener('keydown', onDocumentKeydown)
  if (copyResetTimer) clearTimeout(copyResetTimer)
})

// ---- 日志：仅管理员，仅微信与 Android 运行 ----------------------------------------------------------------

const inlineLog = useRunLog(() => props.pid)
const dialogLog = useRunLog(() => props.pid)
const logCopy = useCopyFeedback()
const logDialog = useTemplateRef<HTMLDialogElement>('logDialog')
const logTitleId = `${uid}-log-title`
const logTarget = shallowRef<{ runId: number; label: string } | null>(null)
let logTrigger: HTMLElement | undefined

function copyDialogLog() {
  if (dialogLog.text.value) void logCopy.copy(dialogLog.text.value)
}

function onInlineToggle(event: Event) {
  const entry = current.value
  if (entry?.runId != null && (event.target as HTMLDetailsElement).open)
    void inlineLog.load(entry.runId)
}

// 日志弹窗只在打开时渲染：选中的运行决定标题，关闭即移除。
async function openLog(event: MouseEvent) {
  const entry = current.value
  if (entry?.runId == null) return
  closeMenu()
  logCopy.reset()
  logTrigger = event.currentTarget instanceof HTMLElement ? event.currentTarget : undefined
  logTarget.value = { runId: entry.runId, label: `${entry.spec.run} #${entry.runId}` }
  await nextTick()
  if (!logDialog.value) return
  if (!logDialog.value.open) logDialog.value.showModal()
  void dialogLog.load(entry.runId)
}

function closeLog() {
  if (logDialog.value?.open) logDialog.value.close()
}

// 弹窗关闭后回到打开它的按钮或「管理」菜单的触发按钮。
function onLogClose() {
  logCopy.reset()
  logTarget.value = null
  logTrigger?.focus({ preventScroll: true })
  logTrigger = undefined
}

// ---- 安装步骤与校验信息：卡内的两个弹窗，内容全部来自当前就绪的安装包 ------------------------------------

type Sheet = 'steps' | 'verify'
const sheetTitle: Record<Sheet, string> = { steps: '安装步骤', verify: '校验信息' }
const sheet = shallowRef<Sheet | null>(null)
const sheetDialog = useTemplateRef<HTMLDialogElement>('sheetDialog')
const sheetTitleId = `${uid}-sheet-title`
let sheetTrigger: HTMLElement | undefined

// 弹窗只在打开时渲染，关闭即移除。
async function openSheet(kind: Sheet, event: MouseEvent) {
  sheetTrigger = event.currentTarget instanceof HTMLElement ? event.currentTarget : undefined
  sheet.value = kind
  await nextTick()
  if (sheetDialog.value && !sheetDialog.value.open) sheetDialog.value.showModal()
}

function closeSheet() {
  if (sheetDialog.value?.open) sheetDialog.value.close()
}

function onSheetClose() {
  sheet.value = null
  sheetTrigger?.focus({ preventScroll: true })
  sheetTrigger = undefined
}
</script>

<template>
  <section class="panel build-preview" :aria-labelledby="titleId" data-od-id="issue-build-preview">
    <div class="panel-head">
      <div>
        <h2 :id="titleId" class="head-title">
          <component
            :is="multi ? Package : current ? headerIcons[current.key] : Package"
            :size="21"
            aria-hidden="true"
          />
          {{ multi ? '构建预览' : current?.spec.title }}
        </h2>
        <p class="quiet small">
          {{ multi ? '每一端单独构建；任一端就绪即可复测。' : current?.spec.subtitle }}
        </p>
      </div>
      <div v-if="multi" class="segments" role="tablist" aria-label="选择要查看的端">
        <button
          v-for="(entry, index) in platforms"
          :id="tabId(entry)"
          :key="entry.platform"
          ref="tab"
          type="button"
          role="tab"
          class="segment"
          :aria-selected="entry.platform === selected?.platform"
          :aria-controls="panelId"
          :tabindex="entry.platform === selected?.platform ? 0 : -1"
          @click="picked = entry.platform"
          @keydown="onTabKey($event, index)"
        >
          <span
            class="lamp"
            :class="scene === 'platform' ? buildStatusTone(entry.status ?? 'idle') : ''"
            aria-hidden="true"
          ></span>
          {{ platformSpecs[entry.platform].name }}
          <span v-if="entry.reserved" class="tag">预留</span>
          <span class="sr-only">，{{ statusText(entry) }}</span>
        </button>
      </div>
      <span v-else-if="current" class="badge" :class="badgeTone" role="status">
        <span class="badge-dot" aria-hidden="true"></span>{{ statusText(current.entry) }}
      </span>
    </div>

    <div
      v-if="current"
      :id="panelId"
      class="inset stack body"
      :role="multi ? 'tabpanel' : undefined"
      :aria-labelledby="multi ? tabId(current.entry) : undefined"
    >
      <div v-if="scene === 'closed'" class="pending">
        <h3>已确认关闭</h3>
        <p class="quiet small">{{ issueNote }}</p>
      </div>
      <div v-else-if="scene === 'reopened'" class="pending">
        <h3>问题已打回</h3>
        <p class="quiet small">{{ issueNote }}</p>
      </div>
      <div v-else-if="scene === 'manual'" class="pending">
        <h3>没有附安装包</h3>
        <p class="quiet small">
          <span>管理员发布了文字测试版本</span>
          <strong class="release-version">{{ bug.test_version }}</strong>
          <span>，请按管理员说明的方式安装复测。</span>
        </p>
      </div>
      <template v-else>
        <BuildPhaseStrip
          :phases="current.phases"
          :current="current.position.current"
          :failed="current.position.failed"
          :label="`${current.spec.name}阶段`"
        />
        <div :key="`${current.key}:${current.runId}`" class="stack body-block">
          <template v-if="current.key === 'wechat' && current.status === 'ready'">
            <div
              v-if="placeholder"
              class="notice notice-warn small placeholder-warning"
              role="status"
              data-od-id="wechat-placeholder"
            >
              <AlertTriangle :size="17" aria-hidden="true" />
              <div>
                <strong>占位二维码：未上传微信，不可扫码</strong>
                <p>
                  常驻 Mac
                  开启了占位出码：不向微信上传任何内容，生成的图片只用于走通流程，无法在微信中打开。
                </p>
              </div>
            </div>
            <p v-if="current.entry.enabled === false" class="notice small" role="status">
              项目已停用微信预览：当前已就绪的预览仍可查看、停止、关闭或打回，不能重新生成或刷码。
            </p>
            <div v-if="target === 'prod'" class="notice production-warning small">
              <AlertTriangle :size="17" aria-hidden="true" />
              <div>
                <strong>可能操作正式服务端数据</strong>
                <p>请用专用测试账号和可重置数据。BugPilot 无法验证此构建实际连接的服务端环境。</p>
              </div>
            </div>
            <div class="ready-layout">
              <WechatPreviewQr
                :key="current.runId ?? 0"
                :url="current.wechat?.qr_url ?? ''"
                :run-id="current.runId ?? 0"
                :generated-at="current.wechat?.qr_generated_at ?? ''"
                :placeholder="placeholder"
              />
              <div class="version-info">
                <span class="badge target-badge" :class="`target-${target}`">
                  <span class="badge-dot" aria-hidden="true"></span>{{ targetLabel }}
                </span>
                <h3 v-if="current.runId != null">
                  微信预览 <span class="mono">#{{ current.runId }}</span>
                </h3>
                <dl class="version-meta small">
                  <dt>提交</dt>
                  <dd>
                    <code class="mono">{{ shortCommit }}</code>
                  </dd>
                  <template v-if="current.wechat?.qr_generated_at">
                    <dt>生成时间</dt>
                    <dd>
                      <time class="mono" :datetime="current.wechat.qr_generated_at">{{
                        dateText(current.wechat.qr_generated_at)
                      }}</time>
                    </dd>
                  </template>
                  <template v-if="current.wechat?.appid">
                    <dt>AppID</dt>
                    <dd>
                      <code class="mono">{{ current.wechat.appid }}</code>
                    </dd>
                  </template>
                  <template v-if="robot != null">
                    <dt>CI 机器人</dt>
                    <dd>
                      <code class="mono">#{{ robot }}</code>
                    </dd>
                  </template>
                </dl>
                <div class="notice verification small">
                  <div>
                    <strong>在微信备注中核对</strong>
                    <p>
                      <span
                        >问题 <code class="mono">#{{ number }}</code></span
                      >
                      <span
                        >运行 <code class="mono">#{{ current.runId }}</code></span
                      >
                      <span
                        >提交 <code class="mono">{{ shortCommit }}</code></span
                      >
                    </p>
                  </div>
                </div>
                <p class="quiet small expiry">
                  <template v-if="placeholder"
                    >占位图片仅用于验证流程，有效期与扫码均不适用。</template
                  >
                  <template v-else>
                    二维码有效期以微信为准。
                    <button
                      v-if="can('refresh_qr', 'wechat')"
                      type="button"
                      class="text-button"
                      @click="fire('refresh_qr', $event, 'wechat')"
                    >
                      <RefreshCw :size="14" aria-hidden="true" /> 重新出码
                    </button>
                  </template>
                </p>
                <p v-if="!placeholder" class="quiet small album-hint">
                  同一部手机可保存图片，再尝试在微信扫一扫中从相册识别。
                </p>
                <p class="quiet small">需有开发版权限；无权限请联系管理员改用「发布复测」。</p>
              </div>
            </div>
            <p v-if="current.wechat?.qr_refreshing" class="notice small" role="status">
              正在重新出码，暂时保留旧二维码。本轮复测版本不变。
            </p>
            <p v-else-if="current.wechat?.qr_error" class="notice notice-error small" role="alert">
              {{ current.wechat.qr_error }}，旧二维码仍保留。
            </p>
          </template>

          <div v-else-if="pkg" class="ready-layout package-layout">
            <div class="version-info">
              <div class="package-badges">
                <span class="badge source-badge" :class="{ upload: uploaded }">
                  <span class="source-dot" aria-hidden="true"></span
                  >{{ androidSourceLabels[pkg.source] }}
                </span>
                <span v-if="pkg.kind === 'ios'" class="badge method-badge">
                  {{ iosExportMethodLabels[pkg.exportMethod] }}
                </span>
              </div>
              <h3 class="package-title">
                {{ pkg.name
                }}<span v-if="pkg.version" class="ver mono"
                  >{{ pkg.version
                  }}<template v-if="pkg.kind === 'ios' && pkg.buildNumber">
                    ({{ pkg.buildNumber }})</template
                  ></span
                >
              </h3>
              <div class="inline-actions package-actions">
                <template v-if="pkg.kind === 'ios' && canOtaInstall">
                  <button
                    type="button"
                    class="button button-primary install-button"
                    :disabled="otaPending"
                    data-od-id="ios-ota-install"
                    @click="installIpaOnDevice"
                  >
                    <span class="install-label">
                      <Smartphone :size="19" aria-hidden="true" />
                      {{ otaPending ? '正在准备无线安装…' : '在 iPhone 上安装' }}
                    </span>
                    <span v-if="pkg.size" class="install-size mono">{{
                      formatSize(pkg.size)
                    }}</span>
                  </button>
                  <a
                    v-if="safeDownloadUrl(pkg.downloadUrl)"
                    class="text-button"
                    :href="safeDownloadUrl(pkg.downloadUrl)"
                    download
                  >
                    下载 IPA
                  </a>
                </template>
                <a
                  v-else-if="safeDownloadUrl(pkg.downloadUrl)"
                  class="button button-primary install-button"
                  :href="safeDownloadUrl(pkg.downloadUrl)"
                  download
                >
                  <span class="install-label">
                    <Download :size="19" aria-hidden="true" />
                    {{ pkg.kind === 'ios' ? '下载 IPA' : '下载安装' }}
                  </span>
                  <span v-if="pkg.size" class="install-size mono">{{ formatSize(pkg.size) }}</span>
                </a>
                <button
                  type="button"
                  class="text-button"
                  aria-haspopup="dialog"
                  @click="openSheet('steps', $event)"
                >
                  安装步骤
                </button>
                <button
                  v-if="pkg.sha256 || pkg.cert"
                  type="button"
                  class="text-button"
                  aria-haspopup="dialog"
                  @click="openSheet('verify', $event)"
                >
                  校验信息
                </button>
                <button
                  v-if="pkg.kind === 'ios' && !activeTrustedCert"
                  type="button"
                  class="text-button"
                  aria-haspopup="dialog"
                  @click="certDialog?.open($event)"
                >
                  <ShieldCheck :size="14" aria-hidden="true" /> 局域网根证书
                </button>
              </div>
              <p v-if="otaError" class="inline-error small" role="alert">{{ otaError }}</p>
              <dl v-if="pkg.kind === 'android'" class="version-meta small">
                <template v-if="pkg.packageName">
                  <dt>包名</dt>
                  <dd>
                    <code class="mono">{{ pkg.packageName }}</code>
                  </dd>
                </template>
                <template v-if="pkg.versionCode">
                  <dt>版本号</dt>
                  <dd>
                    <code class="mono">{{ pkg.versionCode }}</code>
                  </dd>
                </template>
                <template v-if="shortCommit">
                  <dt>提交</dt>
                  <dd>
                    <code class="mono">{{ shortCommit }}</code>
                  </dd>
                </template>
                <template v-if="pkg.readyAt">
                  <dt>就绪</dt>
                  <dd>
                    <time class="mono" :datetime="pkg.readyAt">{{ dateText(pkg.readyAt) }}</time>
                  </dd>
                </template>
              </dl>
              <dl v-else class="version-meta small">
                <template v-if="pkg.packageName">
                  <dt>Bundle ID</dt>
                  <dd>
                    <code class="mono">{{ pkg.packageName }}</code>
                  </dd>
                </template>
                <template v-if="pkg.buildNumber">
                  <dt>构建号</dt>
                  <dd>
                    <code class="mono">{{ pkg.buildNumber }}</code>
                  </dd>
                </template>
                <dt>分发方式</dt>
                <dd>
                  {{ iosExportMethodLabels[pkg.exportMethod]
                  }}<template v-if="pkg.deviceCount">
                    · 已登记 {{ pkg.deviceCount }} 台设备</template
                  >
                </dd>
                <template v-if="pkg.profileExpiresAt">
                  <dt>描述文件有效至</dt>
                  <dd>
                    <time class="mono" :datetime="pkg.profileExpiresAt">{{
                      dateText(pkg.profileExpiresAt, true)
                    }}</time>
                  </dd>
                </template>
                <template v-if="shortCommit">
                  <dt>提交</dt>
                  <dd>
                    <code class="mono">{{ shortCommit }}</code>
                  </dd>
                </template>
                <template v-if="pkg.readyAt">
                  <dt>就绪</dt>
                  <dd>
                    <time class="mono" :datetime="pkg.readyAt">{{ dateText(pkg.readyAt) }}</time>
                  </dd>
                </template>
              </dl>
              <div class="notice small overwrite-note">
                <AlertTriangle :size="17" aria-hidden="true" />
                <div>
                  <strong>安装前知道</strong>
                  <br />{{ pkg.kind === 'ios' ? iosInstallNotice : overwrite }}
                </div>
              </div>
            </div>
            <div v-if="activeQrUrl" class="package-qr package-qr-col">
              <QrFigure
                :url="activeQrUrl"
                :caption="activeQrCaption"
                :alt="pkg.kind === 'ios' ? '安装 iOS 应用的二维码' : '下载安装包的二维码'"
                :filename="`${pkg.kind === 'ios' ? 'iOS安装包二维码' : '安装包下载二维码'}-${current.runId ?? 0}.png`"
                :title="pkg.kind === 'ios' ? 'iOS 安装包二维码' : '安装包下载二维码'"
                :hint="activeQrHint"
              >
                <template #subject>{{ pkg.versionLabel }}</template>
              </QrFigure>
              <div v-if="activeInstallLink" class="direct-qr-meta small">
                <span class="quiet">
                  免登直装 · 截至
                  <time class="mono" :datetime="activeInstallLink.expires_at">{{
                    expireClockText(activeInstallLink.expires_at)
                  }}</time>
                </span>
                <div class="inline-actions direct-qr-actions">
                  <button
                    type="button"
                    class="text-button"
                    data-od-id="copy-install-link"
                    @click="copyInstallLink"
                  >
                    <Copy :size="13" aria-hidden="true" />
                    {{ installLinkCopied ? '已复制链接' : '复制链接' }}
                  </button>
                  <button
                    type="button"
                    class="text-button"
                    :disabled="installLinkPending"
                    data-od-id="refresh-install-link"
                    @click="refreshInstallLink"
                  >
                    <RefreshCw :size="13" aria-hidden="true" />
                    {{ installLinkPending ? '更新中…' : '换新码' }}
                  </button>
                </div>
                <p class="quiet">
                  {{
                    admin
                      ? '换新会作废该安装包的全部旧直装码。'
                      : '换新只会作废你为该安装包生成的旧直装码。'
                  }}
                </p>
                <p v-if="isExternalEntry" class="quiet">仅限同局域网 Wi-Fi 设备扫码直装。</p>
              </div>
            </div>
          </div>

          <div v-else-if="inFlight" class="pending">
            <div class="phase-label">
              <component
                :is="current.status === 'queued' ? Clock : Package"
                :size="19"
                aria-hidden="true"
              />
              <strong>{{ progress?.title }}</strong>
              <span v-if="progress?.step" class="quiet small">
                {{ progress.step }}<template v-if="elapsed"> · {{ elapsed }}</template>
              </span>
            </div>
            <dl class="version-meta small">
              <dt>运行</dt>
              <dd>
                {{ current.spec.run }} <code class="mono">#{{ current.runId }}</code> · {{ origin }}
              </dd>
              <dt>提交</dt>
              <dd>
                <code class="mono">{{ shortCommit }}</code>
              </dd>
            </dl>
            <p class="quiet small">{{ progress?.help }}</p>
            <details v-if="admin" class="disclose" @toggle="onInlineToggle">
              <summary><ScrollText :size="15" aria-hidden="true" /> 查看日志</summary>
              <p
                v-if="inlineLog.runId.value !== current.runId || inlineLog.pending.value"
                class="quiet small"
                role="status"
              >
                正在加载日志…
              </p>
              <p
                v-else-if="inlineLog.runId.value === current.runId && inlineLog.error.value"
                class="inline-error"
                role="alert"
              >
                {{ inlineLog.error.value }}
              </p>
              <template v-else>
                <pre v-if="inlineLog.text.value" class="build-log">{{ inlineLog.text.value }}</pre>
                <p v-else class="quiet small">执行器还没有写入日志。</p>
              </template>
            </details>
            <div v-if="can('stop_preview', current.key)" class="inline-actions">
              <button
                class="button"
                type="button"
                aria-haspopup="dialog"
                @click="fire('stop_preview', $event, current.key)"
              >
                <Square :size="15" aria-hidden="true" /> {{ current.words.stop }}
              </button>
            </div>
            <p v-else-if="!admin" class="quiet small">仅管理员可以停止构建或查看日志。</p>
          </div>

          <div v-else-if="current.status === 'failed'" class="pending">
            <p class="notice danger-note small" role="alert">
              <AlertTriangle :size="17" aria-hidden="true" />
              <span
                ><strong>{{ fail?.title }}</strong
                ><br />{{ fail?.text }}</span
              >
            </p>
            <dl class="version-meta small">
              <dt>运行</dt>
              <dd>
                {{ current.spec.run }} <code class="mono">#{{ current.runId }}</code> · {{ origin }}
              </dd>
              <dt>提交</dt>
              <dd>
                <code class="mono">{{ shortCommit }}</code>
              </dd>
            </dl>
            <div
              v-if="admin && (can('start_preview', current.key) || current.runId != null)"
              class="inline-actions"
            >
              <button
                v-if="can('start_preview', current.key)"
                class="button"
                type="button"
                aria-haspopup="dialog"
                @click="fire('start_preview', $event, current.key)"
              >
                <RefreshCw :size="15" aria-hidden="true" /> {{ current.words.retry }}
              </button>
              <button
                v-if="current.runId != null"
                class="text-button"
                type="button"
                aria-haspopup="dialog"
                @click="openLog"
              >
                <ScrollText :size="15" aria-hidden="true" /> 查看日志
              </button>
            </div>
            <p v-else-if="!admin" class="quiet small">已通知管理员处理，请等待新的复测版本。</p>
            <p v-if="noBuild" class="quiet small">{{ noBuildText }}</p>
          </div>

          <div v-else class="pending">
            <h3>{{ empty?.title }}</h3>
            <p class="quiet small">
              <span v-if="empty?.pendingFix"
                >修复提交 <code class="mono">{{ empty.pendingFix }}</code> 尚未构建。</span
              ><span>{{ empty?.text }}</span>
            </p>
            <div
              v-if="admin && (can('start_preview', current.key) || can('release'))"
              class="inline-actions"
            >
              <button
                v-if="can('start_preview', current.key)"
                class="button"
                :class="multi ? 'button-secondary' : 'button-primary'"
                type="button"
                aria-haspopup="dialog"
                @click="fire('start_preview', $event, current.key)"
              >
                <Package :size="15" aria-hidden="true" /> {{ current.words.start }}
              </button>
              <button
                v-if="can('release')"
                class="button"
                type="button"
                aria-haspopup="dialog"
                @click="fire('release', $event)"
              >
                发布复测…
              </button>
            </div>
            <p v-else-if="!admin && current.key !== 'wechat'" class="quiet small">
              等待管理员构建或发布复测。
            </p>
            <p v-if="noBuild" class="quiet small">{{ noBuildText }}</p>
          </div>
        </div>
      </template>
    </div>

    <footer
      v-if="scene === 'platform' && current && current.status === 'ready' && admin"
      class="preview-foot"
    >
      <div class="inline-actions">
        <button
          v-if="footMain === 'refresh'"
          class="button"
          type="button"
          aria-haspopup="dialog"
          @click="fire('refresh_qr', $event, 'wechat')"
        >
          <RefreshCw :size="15" aria-hidden="true" /> 重新出码
        </button>
        <button
          v-else-if="footMain === 'replace'"
          class="button"
          type="button"
          aria-haspopup="dialog"
          @click="fire('release', $event)"
        >
          <Upload :size="15" aria-hidden="true" /> 替换安装包…
        </button>
        <button
          v-else-if="footMain === 'rebuild'"
          class="button"
          type="button"
          aria-haspopup="dialog"
          @click="fire('start_preview', $event, current.key)"
        >
          <RefreshCw :size="15" aria-hidden="true" /> 重新构建
        </button>
        <details ref="menu" class="context-menu">
          <summary class="button context-trigger" aria-haspopup="menu">
            <Square :size="15" aria-hidden="true" /> 管理
            <ChevronDown :size="15" aria-hidden="true" />
          </summary>
          <div class="menu-items" role="menu">
            <button
              v-if="current.key === 'wechat' && can('start_preview', 'wechat')"
              type="button"
              role="menuitem"
              @click="fire('start_preview', $event, 'wechat')"
            >
              重新生成预览码
            </button>
            <a
              v-if="uploaded && safeDownloadUrl(pkg?.downloadUrl)"
              class="menu-item"
              role="menuitem"
              :href="safeDownloadUrl(pkg?.downloadUrl)"
              download
            >
              下载安装包
            </a>
            <button v-else-if="!uploaded" type="button" role="menuitem" @click="openLog">
              查看构建日志
            </button>
            <button
              v-if="can('stop_preview', current.key)"
              type="button"
              role="menuitem"
              class="warn-action"
              @click="fire('stop_preview', $event, current.key)"
            >
              停止并移除…
            </button>
          </div>
        </details>
      </div>
      <p class="quiet small">{{ footNote }}</p>
    </footer>

    <dialog
      v-if="sheet"
      ref="sheetDialog"
      class="panel sheet-dialog"
      :aria-labelledby="sheetTitleId"
      @cancel="closeSheet"
      @close="onSheetClose"
    >
      <header class="panel-head">
        <div>
          <h2 :id="sheetTitleId">{{ sheetTitle[sheet] }}</h2>
          <p class="quiet small">
            <template v-if="sheet === 'steps' && pkg?.kind === 'ios'"
              >在 iPhone / iPad 上安装 {{ pkg?.name }}</template
            >
            <template v-else-if="sheet === 'steps'">在 Android 手机上安装 {{ pkg?.name }}</template>
            <template v-else>{{ pkg?.versionLabel }}</template>
          </p>
        </div>
      </header>
      <div class="inset sheet-body">
        <ol v-if="sheet === 'steps' && pkg?.kind === 'ios'" class="steps-list">
          <li>
            <span aria-hidden="true">1</span>
            <div>
              首次使用先在 iPhone 的 <strong>Safari</strong> 安装 BugPilot 局域网根证书，并在「设置
              → 通用 → 关于本机 → 证书信任设置」中开启完全信任。
              <button
                type="button"
                class="text-button"
                aria-haspopup="dialog"
                @click="certDialog?.open($event)"
              >
                获取证书与扫码引导
              </button>
            </div>
          </li>
          <li>
            <span aria-hidden="true">2</span>
            <div>
              在 Safari 中通过<strong>局域网 HTTPS 地址</strong>登录
              BugPilot，打开本问题详情页，点击<strong>「在 iPhone 上安装」</strong
              >并在系统弹窗中确认「安装」。
            </div>
          </li>
          <li>
            <span aria-hidden="true">3</span>
            <div>
              返回主屏幕等待应用图标安装完成（Development / Ad Hoc 包要求该设备的 UDID
              已包含在描述文件中）。
            </div>
          </li>
          <li>
            <span aria-hidden="true">4</span>
            <div>
              首次打开<strong>{{ pkg?.name }}</strong
              >若提示未受信任的开发者或需启用开发者模式，按系统设置提示授权后即可复测。
            </div>
          </li>
        </ol>
        <!-- 下载链接要会话，所以先登录再下载；其余按 Android 浏览器安装未知来源应用的流程。 -->
        <ol v-else-if="sheet === 'steps'" class="steps-list">
          <li>
            <span aria-hidden="true">1</span>
            <div>
              先在手机浏览器<strong>登录 BugPilot</strong
              >，下载链接需要登录。下载后点开安装包；浏览器提示文件有风险时，选择「仍要打开」。
            </div>
          </li>
          <li>
            <span aria-hidden="true">2</span>
            <div>
              首次安装需要允许浏览器<strong>安装未知应用</strong>，授权后回到安装界面点「安装」。
            </div>
          </li>
          <li>
            <span aria-hidden="true">3</span>
            <div>
              安装完成后打开<strong>{{ pkg?.name }}</strong
              >复测，再回到这里确认关闭或打回。
            </div>
          </li>
        </ol>
        <!-- 校验值与证书指纹给完整值，过长的行在弹窗里换行。 -->
        <dl v-else-if="pkg?.kind === 'ios'" class="version-meta small">
          <dt>Bundle ID</dt>
          <dd>
            <code class="mono">{{ pkg.packageName }}</code>
          </dd>
          <dt>构建号</dt>
          <dd>
            <code class="mono">{{ pkg.buildNumber }}</code>
          </dd>
          <dt>分发方式</dt>
          <dd>
            {{ iosExportMethodLabels[pkg.exportMethod]
            }}<template v-if="pkg.deviceCount"> · {{ pkg.deviceCount }} 台设备</template>
          </dd>
          <template v-if="pkg.teamId">
            <dt>Team ID</dt>
            <dd>
              <code class="mono">{{ pkg.teamId }}</code>
            </dd>
          </template>
          <dt>大小</dt>
          <dd>{{ pkg.size ? formatSize(pkg.size) : '—' }}</dd>
          <dt>SHA-256</dt>
          <dd>
            <code class="mono">{{ pkg.sha256 }}</code>
          </dd>
          <dt>签名证书</dt>
          <dd>
            <code class="mono">{{ pkg.cert }}</code>
            <br />与登记一致
          </dd>
        </dl>
        <dl v-else class="version-meta small">
          <dt>包名</dt>
          <dd>
            <code class="mono">{{ pkg?.packageName }}</code>
          </dd>
          <dt>版本号</dt>
          <dd>
            <code class="mono">{{ pkg?.versionCode }}</code>
          </dd>
          <dt>大小</dt>
          <dd>{{ pkg?.size ? formatSize(pkg.size) : '—' }}</dd>
          <dt>SHA-256</dt>
          <dd>
            <code class="mono">{{ pkg?.sha256 }}</code>
          </dd>
          <dt>签名证书</dt>
          <dd>
            <code class="mono">{{ pkg?.cert }}</code>
            <br />与登记一致
          </dd>
        </dl>
        <div v-if="sheet === 'steps'" class="notice small overwrite-note">
          <AlertTriangle :size="17" aria-hidden="true" />
          <div>{{ pkg?.kind === 'ios' ? iosInstallNotice : overwrite }}</div>
        </div>
      </div>
      <form method="dialog" class="form-actions sheet-foot">
        <p v-if="logCopy.failed.value" class="inline-error small log-copy-note" role="alert">
          无法访问剪贴板，请手动复制。
        </p>
        <button
          type="button"
          class="button button-secondary log-copy-button"
          :disabled="dialogLog.pending.value || !dialogLog.text.value"
          @click="copyDialogLog"
        >
          <component :is="logCopy.copied.value ? Check : Copy" :size="15" aria-hidden="true" />
          {{ logCopy.copied.value ? '已复制' : '复制日志' }}
        </button>
        <button class="button button-secondary" type="submit" autofocus>返回</button>
      </form>
    </dialog>

    <dialog
      v-if="logTarget"
      ref="logDialog"
      class="panel log-dialog sheet-dialog"
      :aria-labelledby="logTitleId"
      @cancel="closeLog"
      @close="onLogClose"
    >
      <header class="panel-head">
        <div>
          <h2 :id="logTitleId">构建日志</h2>
          <p class="quiet small">
            {{ logTarget.label }} · <code class="mono">{{ shortCommit }}</code>
          </p>
        </div>
      </header>
      <div class="inset log-body">
        <div class="log-viewport">
          <p v-if="dialogLog.pending.value" class="quiet small" role="status">正在加载日志…</p>
          <p v-else-if="dialogLog.error.value" class="inline-error" role="alert">
            {{ dialogLog.error.value }}
          </p>
          <pre v-else-if="dialogLog.text.value" class="build-log">{{ dialogLog.text.value }}</pre>
          <p v-else class="quiet">执行器还没有写入日志。</p>
        </div>
        <p class="quiet small">
          日志已脱敏，完整内容在常驻 Mac 上用
          <code class="mono">bugpilot log {{ logTarget.runId }}</code> 查看。
        </p>
      </div>
      <form method="dialog" class="form-actions sheet-foot">
        <p v-if="logCopy.failed.value" class="inline-error small log-copy-note" role="alert">
          无法访问剪贴板，请手动复制。
        </p>
        <button
          type="button"
          class="button button-secondary log-copy-button"
          :disabled="dialogLog.pending.value || !dialogLog.text.value"
          @click="copyDialogLog"
        >
          <component :is="logCopy.copied.value ? Check : Copy" :size="15" aria-hidden="true" />
          {{ logCopy.copied.value ? '已复制' : '复制日志' }}
        </button>
        <button class="button button-secondary" type="submit" autofocus>返回</button>
      </form>
    </dialog>
    <LanCertDialog ref="certDialog" />
  </section>
</template>

<style scoped lang="scss">
// 卡头在窄列里换行时，行间距与原型一致。
.build-preview > .panel-head {
  row-gap: 12px;
}
.head-title {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.body {
  gap: 13px;
}
.body-block {
  gap: 12px;
}
.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  margin: -1px;
  padding: 0;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

// 端切换与阶段条同一套语法：一个外框、格与格之间一竖线；选中格黑底，状态灯沿用方块灯。
.segments {
  display: grid;
  grid-auto-flow: column;
  grid-auto-columns: minmax(max-content, 1fr);
  width: max-content;
  max-width: 100%;
  overflow: hidden;
  border: 2px solid var(--ink);
  border-radius: var(--r-c);
  background: var(--bg);
}
.segment {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  min-height: 40px;
  padding: 4px 14px;
  font-size: 14px;
  font-weight: 650;
  line-height: 1.25;
  color: var(--dim);
  white-space: nowrap;
}
.segment + .segment {
  border-left: 1px solid var(--ink);
}
.segment:hover {
  background: var(--yellow-soft);
  color: var(--ink);
}
.segment[aria-selected='true'] {
  background: var(--ink);
  color: var(--rail-ink);
}
.segment:focus-visible {
  outline-color: var(--yellow);
  outline-offset: -5px;
}
.lamp {
  width: 9px;
  height: 9px;
  flex: none;
  border: 1.5px solid var(--ink);
  border-radius: 2px;
  background: var(--surface);
}
.segment[aria-selected='true'] .lamp {
  border-color: var(--rail-ink);
}
.lamp.y {
  background: var(--yellow);
}
.lamp.c {
  background: var(--cyan);
}
.lamp.p {
  background: var(--pink);
}
.tag {
  padding: 0 5px;
  border: 1.5px solid currentColor;
  border-radius: 3px;
  font-size: 12px;
  line-height: 1.4;
}

.pending {
  display: grid;
  gap: 10px;
  min-width: 0;
}
.pending h3 {
  font-size: 17px;
}
// 失败提示按设计稿：白底、红边、红字。
.danger-note {
  border-color: var(--red-ink);
  background: var(--surface);
  color: var(--red-ink);
}
.danger-note strong,
.danger-note svg {
  color: var(--red-ink);
}
.release-version {
  margin-left: 4px;
}
.phase-label {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.version-meta {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 3px 10px;
  margin: 0;
}
.version-meta dt {
  color: var(--muted);
}
.version-meta dd {
  overflow-wrap: anywhere;
}
.text-button {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--blue-ink);
  font-size: inherit;
  font-weight: 700;
  text-decoration: underline;
  text-underline-offset: 3px;
}
.text-button:hover {
  color: var(--ink);
}

// 「查看日志」的折叠入口
.disclose > summary {
  display: flex;
  align-items: center;
  gap: 5px;
  width: fit-content;
  max-width: 100%;
  color: var(--blue-ink);
  font-size: 13px;
  font-weight: 650;
  text-decoration: underline;
  text-underline-offset: 4px;
  list-style: none;
  cursor: pointer;
}
.disclose > summary::-webkit-details-marker {
  display: none;
}
.disclose > summary:hover {
  color: var(--ink);
}
.disclose[open] > summary {
  margin-bottom: 8px;
}
.build-log {
  max-height: 170px;
  margin: 0;
  padding: 9px 11px;
  overflow: auto;
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  background: var(--bg);
  font:
    400 12px/1.65 var(--font-mono),
    monospace;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

// 就绪的微信预览：二维码在左，版本信息在右
.ready-layout {
  display: grid;
  grid-template-columns: minmax(154px, 1fr) minmax(0, 2.15fr);
  align-items: start;
  gap: 24px;
}
.version-info {
  display: grid;
  gap: 5px;
  min-width: 0;
}
.version-info h3 {
  font: 800 19px/1.35 var(--font-black);
}
.target-badge {
  justify-self: start;
  box-shadow: none;
}
.target-test {
  background: var(--yellow-soft);
}
.target-test .badge-dot {
  background: var(--yellow);
}
.target-prod {
  color: var(--red-ink);
}
.target-prod .badge-dot {
  background: var(--red-ink);
}
.verification {
  padding: 7px 10px;
  box-shadow: none;
}
.verification span {
  display: inline-block;
  margin-right: 8px;
}
.expiry {
  margin-top: 9px;
}
.expiry .text-button {
  margin-left: 6px;
}
.album-hint {
  display: none;
}
.placeholder-warning {
  padding: 8px 10px;
  box-shadow: none;
}
.placeholder-warning p {
  margin: 2px 0 0;
}
.production-warning {
  padding: 8px 10px;
  border-color: var(--red-ink);
  background: var(--surface);
  box-shadow: none;
}
.production-warning strong,
.production-warning svg {
  color: var(--red-ink);
}

// 就绪的安装包：信息在左，二维码在右（比微信预览码略小）。
.package-layout {
  grid-template-columns: minmax(0, 1.34fr) minmax(142px, 0.66fr);
}
.package-qr {
  --qr-size: 132px;
}
.package-badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.source-badge,
.method-badge {
  justify-self: start;
  box-shadow: none;
}
.method-badge {
  background: var(--bg);
}
.source-dot {
  width: 8px;
  height: 8px;
  flex: none;
  border: 1.5px solid var(--ink);
  border-radius: 2px;
  background: var(--yellow);
}
// 上传的包来源标签里是白点，与构建的黄点区分。
.source-badge.upload .source-dot {
  background: var(--surface);
}
.package-title {
  overflow-wrap: anywhere;
}
.package-title .ver {
  margin-left: 4px;
  font: 400 13px/1.5 var(--font-mono);
}
.package-actions {
  margin: 7px 0 5px;
}
.install-button {
  min-height: 46px;
  padding: 6px 14px;
  gap: 10px;
  font-size: 15px;
}
// 带大小时「下载安装」靠左、大小靠右；没有大小就居中。
.install-button:has(.install-size) {
  justify-content: space-between;
}
.install-label {
  display: inline-flex;
  align-items: center;
  gap: 7px;
}
.install-size {
  font-weight: 400;
  font-size: 13px;
}
.package-layout .version-meta,
.package-layout .overwrite-note {
  margin-top: 4px;
}
.overwrite-note {
  padding: 7px 10px;
  box-shadow: none;
}

// 页脚：「重新出码 / 重新构建」与「管理」菜单
.preview-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  padding: 10px 18px 13px;
  border-top: 1px solid var(--line-soft);
}
.preview-foot > p {
  flex-basis: 100%;
}
.context-menu {
  position: relative;
}
.context-trigger {
  list-style: none;
}
.context-trigger::-webkit-details-marker {
  display: none;
}
.context-menu[open] .context-trigger svg:last-child {
  transform: rotate(180deg);
}
.menu-items {
  position: absolute;
  top: calc(100% + 7px);
  left: 0;
  z-index: 2;
  min-width: 154px;
  width: max-content;
  padding: 4px;
  border: 2px solid var(--ink);
  border-radius: var(--r);
  background: var(--surface);
  box-shadow: var(--sh-s);
}
.menu-items button,
.menu-items a {
  display: block;
  width: 100%;
  padding: 8px 10px;
  border-radius: 2px;
  text-align: left;
  font-size: 13px;
}
.menu-items button:hover,
.menu-items a:hover {
  background: var(--yellow-soft);
}
.menu-items button:focus-visible,
.menu-items a:focus-visible {
  outline-offset: -2px;
}
.warn-action {
  color: var(--red-ink);
  border-top: 1px solid var(--line-soft);
}

// 卡内弹窗：构建日志、安装步骤与校验信息
.sheet-dialog {
  width: min(506px, calc(100% - 32px));
  max-height: calc(100dvh - 26px);
  margin: auto;
  padding: 0;
  color: var(--ink);
  overscroll-behavior: contain;
}
.log-dialog {
  width: min(720px, calc(100% - 32px));
}
.log-dialog[open] {
  display: flex;
  flex-direction: column;
  height: min(620px, calc(100dvh - 48px));
}
.log-dialog > .panel-head,
.log-dialog > .sheet-foot {
  flex: 0 0 auto;
}
.sheet-dialog::backdrop {
  background: rgba(17, 17, 17, 0.55);
}
.log-body {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding-block: 16px;
  overflow: hidden;
}
.log-body > :not(.log-viewport) {
  flex: 0 0 auto;
}
.log-viewport {
  flex: 1 1 auto;
  min-height: 0;
  overflow: auto;
  padding: 10px 12px;
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  background: var(--bg);
  overscroll-behavior: contain;
}
.log-viewport .build-log {
  max-height: none;
  padding: 0;
  overflow: visible;
  border: 0;
  border-radius: 0;
  background: transparent;
}
.sheet-body {
  display: grid;
  gap: 12px;
  padding-block: 16px;
}
.sheet-foot {
  padding: 12px 20px 15px;
  border-top: 1px solid var(--line-soft);
  background: var(--bg);
}
.log-copy-note {
  margin-right: auto;
}
.log-copy-button {
  min-width: 112px;
}
.steps-list li {
  display: grid;
  grid-template-columns: 22px minmax(0, 1fr);
  gap: 10px;
  align-items: start;
  font-size: 14px;
  line-height: 1.55;
  color: var(--ink-2);
}
.steps-list li > span {
  display: grid;
  place-items: center;
  width: 20px;
  height: 20px;
  margin-top: 3px;
  border: 1.5px solid var(--ink);
  border-radius: 3px;
  background: var(--yellow-soft);
  color: var(--ink);
  font: 700 11px/1 var(--font-mono);
}
.steps-list strong {
  color: var(--ink);
}
.package-qr-col {
  display: grid;
  justify-items: center;
  gap: 8px;
}
.direct-qr-meta {
  display: grid;
  justify-items: center;
  gap: 4px;
  text-align: center;
}
.direct-qr-actions {
  justify-content: center;
  gap: 10px;
}

@media (max-width: 720px) {
  // 手机：端切换独占一行、等分，每格不小于 44px。
  .segments {
    width: 100%;
  }
  .segment {
    min-height: 44px;
    padding-inline: 8px;
  }
  .album-hint {
    display: block;
  }
  .menu-items button,
  .menu-items a {
    min-height: 44px;
  }
}
@media (max-width: 540px) {
  .segment {
    gap: 5px;
    font-size: 13px;
  }
  .tag {
    padding: 0 3px;
    font-size: 11px;
  }
  // 窄屏上下堆叠：二维码在上，版本信息在下。
  .ready-layout {
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
  }
  .version-info {
    padding-top: 10px;
    border-top: 1px solid var(--line-soft);
  }
  // 安装包的信息在二维码之前：信息在上，二维码在下，下载按钮占满一行。
  .package-layout .version-info {
    padding-top: 0;
    border-top: 0;
  }
  .package-layout .package-qr {
    --qr-size: 142px;

    padding-top: 10px;
    border-top: 1px solid var(--line-soft);
  }
  .package-layout .package-qr :deep(.qr-figure) {
    justify-items: start;
  }
  .package-actions {
    row-gap: 9px;
  }
  .install-button {
    width: 100%;
  }
}
</style>
