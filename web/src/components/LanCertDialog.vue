<script setup lang="ts">
import { Copy, Download, ExternalLink, ShieldCheck } from 'lucide-vue-next'
import { inject, nextTick, shallowRef, useId, useTemplateRef } from 'vue'
import { routerKey } from 'vue-router'
import { api, checked, errorText } from '../api'
import type { LanCertInfo } from '../api'
import { copyText } from '../presentation'
import QrFigure from './QrFigure.vue'

const titleId = useId()
const dialog = useTemplateRef<HTMLDialogElement>('dialog')
const router = inject(routerKey, null)
const opened = shallowRef(false)
const loading = shallowRef(false)
const loadError = shallowRef('')
const info = shallowRef<LanCertInfo | null>(null)
const copiedUrl = shallowRef(false)
const copiedFp = shallowRef(false)
let restoreFocus: HTMLElement | null = null

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    info.value = await checked(
      api.GET('/api/lan-cert', {
        signal: AbortSignal.timeout(10_000),
      }),
    )
  } catch (err) {
    loadError.value = errorText(err)
  } finally {
    loading.value = false
  }
}

async function open(event?: Event) {
  restoreFocus = event?.currentTarget instanceof HTMLElement ? event.currentTarget : null
  copiedUrl.value = false
  copiedFp.value = false
  opened.value = true
  if (!info.value) {
    void load()
  }
  await nextTick()
  if (dialog.value && !dialog.value.open) {
    dialog.value.showModal()
  }
}

function close() {
  if (dialog.value?.open) {
    dialog.value.close()
  } else {
    opened.value = false
  }
}

function onClose() {
  opened.value = false
  restoreFocus?.focus()
  restoreFocus = null
}

function goSettings(event: MouseEvent) {
  if (!router) {
    close()
    return
  }
  event.preventDefault()
  close()
  void router.push({ name: 'settings-cert' })
}

async function copySetupUrl() {
  if (!info.value?.setup_url) return
  copiedUrl.value = await copyText(info.value.setup_url)
}

async function copyFingerprint() {
  if (!info.value?.fingerprint) return
  copiedFp.value = await copyText(info.value.fingerprint)
}

defineExpose({ open, close })
</script>

<template>
  <dialog
    v-if="opened"
    ref="dialog"
    class="panel cert-dialog"
    :aria-labelledby="titleId"
    @close="onClose"
  >
    <header class="panel-head">
      <div>
        <h2 :id="titleId">安装局域网根证书</h2>
        <p class="quiet small">安装一次，局域网主站、静态网页预览与 iOS 无线安装均可免告警访问。</p>
      </div>
      <ShieldCheck :size="19" class="quiet" aria-hidden="true" />
    </header>
    <div class="inset stack cert-body">
      <p v-if="loading" class="quiet small" role="status">正在读取局域网根证书信息…</p>
      <p v-else-if="loadError" class="inline-error small" role="alert">{{ loadError }}</p>
      <template v-else-if="info?.available">
        <div class="cert-grid">
          <div class="stack cert-meta-col">
            <div class="notice small">
              <p>
                <strong>首次扫码跳过一次提示</strong
                >：用手机系统相机或浏览器扫码；遇“不安全”拦截时，iPhone Safari 点「显示详细信息 →
                访问此网站」，Android/Chrome 点「高级 → 继续前往」，进入引导页按步骤安装即可。
              </p>
            </div>
            <dl class="cert-dl small">
              <dt>核对码</dt>
              <dd>
                <span class="cert-code mono">{{ info.short_code }}</span>
              </dd>
              <dt>SHA-256</dt>
              <dd class="mono">{{ info.fingerprint }}</dd>
              <dt>引导页</dt>
              <dd class="mono">{{ info.setup_url }}</dd>
            </dl>
            <div class="inline-actions">
              <button type="button" class="button button-secondary" @click="copySetupUrl">
                <Copy :size="14" aria-hidden="true" />
                {{ copiedUrl ? '已复制链接' : '复制引导页链接' }}
              </button>
              <button type="button" class="button button-secondary" @click="copyFingerprint">
                <Copy :size="14" aria-hidden="true" />
                {{ copiedFp ? '已复制指纹' : '复制指纹' }}
              </button>
              <a
                class="button button-secondary"
                :href="info.setup_url"
                target="_blank"
                rel="noopener noreferrer"
              >
                打开引导页 <ExternalLink :size="14" aria-hidden="true" />
              </a>
            </div>
          </div>
          <QrFigure
            v-if="info.qr_url && !info.loopback_only"
            class="cert-qr"
            :url="info.qr_url"
            caption="手机扫码打开证书引导页"
            alt="局域网根证书安装引导页二维码"
            filename="bugpilot-lan-cert-qr.png"
            title="局域网根证书引导二维码"
            hint="请用手机系统相机或 Safari / 默认浏览器扫码（微信内请切到默认浏览器打开）。首次进入需临时跳过一次不安全提示。"
          >
            <template #subject>核对码 {{ info.short_code }}</template>
          </QrFigure>
        </div>
        <div class="cert-downloads">
          <span class="quiet small">本机直接下载：</span>
          <div class="inline-actions">
            <a
              v-if="info.mobileconfig_url"
              class="button button-secondary"
              :href="info.mobileconfig_url"
            >
              <Download :size="14" aria-hidden="true" /> iPhone 描述文件 (.mobileconfig)
            </a>
            <a v-if="info.crt_url" class="button button-secondary" :href="info.crt_url">
              <Download :size="14" aria-hidden="true" /> Android / Mac (.crt)
            </a>
            <a v-if="info.cer_url" class="button button-secondary" :href="info.cer_url">
              <Download :size="14" aria-hidden="true" /> Windows (.cer)
            </a>
          </div>
        </div>
      </template>
      <div v-else class="notice small">
        <p v-if="info && !info.setup_url">
          当前正通过外网入口访问，无需安装局域网根证书；局域网内扫码复测时请切回局域网地址获取。
        </p>
        <p v-else>
          尚未检测到局域网根证书。请确认本机 BugPilot Caddy 服务已启动（可运行
          <code class="mono">bugpilot doctor</code> 查看）。
        </p>
      </div>
    </div>
    <footer class="form-actions cert-foot">
      <a class="button button-secondary" href="/settings/cert" @click="goSettings">
        查看各平台完整步骤
      </a>
      <button type="button" class="button button-primary" autofocus @click="close">关闭</button>
    </footer>
  </dialog>
</template>

<style scoped lang="scss">
.cert-dialog {
  width: min(720px, calc(100% - 28px));
  max-height: calc(100dvh - 28px);
  margin: auto;
  padding: 0;
  box-shadow: var(--sh-l);
}
.cert-dialog::backdrop {
  background: rgb(17 17 17 / 55%);
}
.cert-body {
  overflow-y: auto;
  max-height: calc(100dvh - 180px);
}
.cert-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 18px;
  align-items: start;
}
.cert-meta-col {
  min-width: 0;
}
.cert-dl {
  display: grid;
  grid-template-columns: 70px minmax(0, 1fr);
  gap: 6px 10px;
  margin: 0;
}
.cert-dl dt {
  color: var(--muted);
  font-weight: 700;
}
.cert-dl dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.cert-code {
  display: inline-block;
  padding: 2px 8px;
  background: var(--yellow-soft);
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  font-weight: 800;
  letter-spacing: 0.05em;
}
.cert-downloads {
  display: grid;
  gap: 8px;
  padding-top: 10px;
  border-top: 1px solid var(--line-soft);
}
.cert-foot {
  padding: 12px 18px 15px;
  border-top: 1px solid var(--line-soft);
  background: var(--bg);
}
@media (max-width: 680px) {
  .cert-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
