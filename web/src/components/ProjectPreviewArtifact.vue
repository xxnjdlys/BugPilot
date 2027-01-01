<script setup lang="ts">
import { Copy, Download, ExternalLink, RefreshCw, ShieldCheck, Smartphone } from 'lucide-vue-next'
import { computed, onScopeDispose, shallowRef, useTemplateRef, watch } from 'vue'
import { api, checked, errorText } from '../api'
import type { InstallLink, ProjectBuildPreview, User } from '../api'
import { platformLabel } from '../buildPlatforms'
import { requestInstallLink, safePackageDownloadUrl } from '../installLink'
import { combineAbortSignals, copyText, dateText, formatSize, isIosDevice } from '../presentation'
import LanCertDialog from './LanCertDialog.vue'
import QrFigure from './QrFigure.vue'
import WechatPreviewQr from './WechatPreviewQr.vue'

const props = defineProps<{ pid: string; runId: number; entry: ProjectBuildPreview; user: User }>()
const isStatic = computed(() => props.entry.platform === 'static')
const staticInfo = computed(() => (isStatic.value ? props.entry.static : undefined))
const staticUrl = computed(() => {
  const raw = staticInfo.value?.url ?? ''
  return /^https?:\/\//.test(raw) ? raw : ''
})
const staticModeLabel: Record<string, string> = {
  direct: '纯静态直出',
  script: '本地脚本构建',
  node: 'Node 隔离构建',
}
const isIos = computed(() => props.entry.platform === 'ios')
const pkg = computed(() =>
  isStatic.value ? undefined : isIos.value ? props.entry.ios : props.entry.android,
)
const download = computed(() => safePackageDownloadUrl(pkg.value?.download_url))
const format = computed(() => (isIos.value ? 'IPA' : 'APK'))
const canOta = computed(() => {
  const { protocol, hostname } = window.location
  return (
    isIos.value &&
    isIosDevice() &&
    !props.user.preview &&
    props.user.entry !== 'external' &&
    protocol === 'https:' &&
    !['localhost', '127.0.0.1', '[::1]'].includes(hostname)
  )
})
const certificate = useTemplateRef<InstanceType<typeof LanCertDialog>>('certificate')
const link = shallowRef<InstallLink | null>(null)
const pending = shallowRef(false)
const hadDirectLink = shallowRef(false)
const copied = shallowRef(false)
const otaPending = shallowRef(false)
const otaError = shallowRef('')
const lifetime = new AbortController()
onScopeDispose(() => lifetime.abort())

// 不撤销其他成员已经分享或正在使用的链接；签发不可用时保留登录二维码。
async function loadInstallLink() {
  if (!pkg.value || props.user.preview || pending.value) return
  const platform = isIos.value ? 'ios' : 'android'
  pending.value = true
  copied.value = false
  const result = await requestInstallLink(
    props.pid,
    props.runId,
    { platform, revoke_previous: false },
    combineAbortSignals(lifetime.signal, 10_000),
  )
  if (lifetime.signal.aborted) return
  if (result === 'inaccessible') {
    link.value = null
    hadDirectLink.value = false
  } else if (result && Date.parse(result.expires_at) > Date.now()) {
    link.value = result
    hadDirectLink.value = true
  }
  pending.value = false
}
void loadInstallLink()
watch(link, (current, _, cleanup) => {
  if (!current) return
  const timer = window.setTimeout(
    () => (link.value = null),
    Date.parse(current.expires_at) - Date.now(),
  )
  cleanup(() => window.clearTimeout(timer))
})

async function copyLink() {
  const current = link.value
  if (current && (await copyText(current.install_url)) && current === link.value)
    copied.value = true
}

async function installOta() {
  if (!canOta.value || otaPending.value) return
  otaPending.value = true
  otaError.value = ''
  try {
    const result = await checked(
      api.POST('/api/projects/{pid}/runs/{run_id}/ipa/ota-token', {
        params: { path: { pid: props.pid, run_id: props.runId } },
        signal: combineAbortSignals(lifetime.signal, 15_000),
      }),
    )
    if (!lifetime.signal.aborted && result.install_url.startsWith('itms-services://'))
      window.location.assign(result.install_url)
  } catch (cause) {
    if (!lifetime.signal.aborted) otaError.value = errorText(cause)
  } finally {
    otaPending.value = false
  }
}
</script>

<template>
  <div v-if="isStatic && staticInfo" class="stack">
    <p class="quiet small">
      {{ staticModeLabel[staticInfo.mode ?? 'node'] ?? staticInfo.mode }}
      <template v-if="staticInfo.dist">
        · 产物 <code class="mono">{{ staticInfo.dist }}</code>
      </template>
    </p>
    <div v-if="staticInfo.access !== 'lan'" class="notice">仅宿主机本机，127.0.0.1</div>
    <div v-else class="notice">同一局域网可在新窗口打开或用手机扫码直接访问预览网页。</div>
    <div v-if="staticUrl" class="inline-actions">
      <a
        class="button button-primary"
        :href="staticUrl"
        target="_blank"
        rel="noopener noreferrer"
        data-od-id="project-static-open"
        >打开预览 <ExternalLink :size="16"
      /></a>
      <button
        v-if="staticInfo.access === 'lan' && !staticInfo.trusted_cert && !user.preview"
        type="button"
        class="text-button"
        aria-haspopup="dialog"
        @click="certificate?.open($event)"
      >
        <ShieldCheck :size="14" /> 局域网根证书
      </button>
    </div>
    <QrFigure
      v-if="staticInfo.access === 'lan' && staticInfo.qr_url"
      :url="staticInfo.qr_url"
      caption="局域网手机扫码打开"
      alt="局域网静态预览二维码"
      :filename="`网页静态预览二维码-${runId}.png`"
      title="网页静态预览二维码"
      hint="同一 Wi-Fi 内扫码直达预览网页（未配置自有域名证书时请先信任局域网根证书）。"
      unavailable-text="二维码暂不可用，请稍后重试。"
    >
      <template #subject>网页静态预览 #{{ runId }}</template>
    </QrFigure>
    <LanCertDialog v-if="staticInfo.access === 'lan' && !user.preview" ref="certificate" />
  </div>
  <div v-else-if="entry.platform === 'wechat' && entry.wechat" class="stack">
    <WechatPreviewQr
      :url="entry.wechat.qr_url ?? ''"
      :run-id="runId"
      :generated-at="entry.wechat.qr_generated_at ?? ''"
      :placeholder="entry.wechat.placeholder ?? false"
      unavailable-text="预览码图片加载失败。"
      retryable
    />
    <div class="quiet small">
      <p v-if="entry.wechat.qr_generated_at">
        生成时间
        <time class="mono" :datetime="entry.wechat.qr_generated_at">{{
          dateText(entry.wechat.qr_generated_at, true)
        }}</time>
      </p>
      <p v-if="entry.wechat.placeholder">未上传至微信，仅用于本地测试。</p>
      <p v-else>请使用有开发版权限的微信账号扫码。有效期以微信为准。</p>
    </div>
    <p v-if="entry.wechat.qr_refreshing" class="notice small" role="status">
      正在刷新预览码，暂时显示旧码。新码生成后会自动替换。
    </p>
    <p v-else-if="entry.wechat.qr_error" class="inline-error small" role="alert">
      刷新失败，已保留旧码。{{ entry.wechat.qr_error }}
    </p>
  </div>
  <div v-else-if="pkg" class="stack">
    <p v-if="pkg.label || pkg.version_name">
      <strong>{{ pkg.label }}</strong> <code class="mono">{{ pkg.version_name }}</code>
      <span v-if="pkg.size" class="quiet small"> · {{ formatSize(pkg.size) }}</span>
    </p>
    <div class="inline-actions">
      <button
        v-if="canOta"
        type="button"
        class="button button-primary"
        :disabled="otaPending"
        data-od-id="project-ios-ota-install"
        @click="installOta"
      >
        <Smartphone :size="16" /> {{ otaPending ? '正在准备无线安装…' : '在 iPhone 上安装' }}
      </button>
      <a
        v-if="download"
        class="button"
        :class="canOta ? 'button-secondary' : 'button-primary'"
        :href="download"
        download
        ><Download :size="16" /> 下载 {{ format }}</a
      >
      <button
        v-if="isIos && !link?.trusted_cert && !user.preview"
        type="button"
        class="text-button"
        aria-haspopup="dialog"
        @click="certificate?.open($event)"
      >
        <ShieldCheck :size="14" /> 局域网根证书
      </button>
    </div>
    <p v-if="otaError" class="inline-error small" role="alert">{{ otaError }}</p>
    <p v-if="isIos" class="quiet small">
      无线安装请用 iPhone Safari 打开局域网 HTTPS 地址。Development / Ad Hoc 包仅限已登记 UDID
      的设备。
    </p>
    <QrFigure
      v-if="link?.qr_data_url || pkg.qr_url"
      :url="link?.qr_data_url || pkg.qr_url || ''"
      :caption="link ? '局域网免登直装' : '登录后查看安装包'"
      :alt="`${format} 安装二维码`"
      :filename="`${format}安装二维码-${runId}.png`"
      :title="`${format} 安装二维码`"
      :hint="
        link
          ? '请在同一 Wi-Fi 内扫码，链接 30 分钟有效。'
          : isIos
            ? '请用 iPhone 相机或 Safari 扫码。'
            : '请用系统相机或手机浏览器扫码。'
      "
      unavailable-text="二维码暂不可用，请稍后重试。"
    >
      <template #subject>{{ platformLabel(entry) }}</template>
    </QrFigure>
    <div v-if="hadDirectLink" class="inline-actions">
      <button v-if="link" type="button" class="text-button" @click="copyLink">
        <Copy :size="14" /> {{ copied ? '已复制链接' : '复制直装链接' }}
      </button>
      <button type="button" class="text-button" :disabled="pending" @click="loadInstallLink">
        <RefreshCw :size="14" /> {{ pending ? '正在更新…' : '换新直装码' }}
      </button>
    </div>
    <LanCertDialog v-if="isIos && !user.preview" ref="certificate" />
  </div>
</template>
