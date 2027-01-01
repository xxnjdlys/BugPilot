<script setup lang="ts">
import { Copy, Download, ExternalLink, ShieldCheck } from 'lucide-vue-next'
import { computed, onMounted, shallowRef } from 'vue'
import { api, checked, errorText } from '../api'
import type { LanCertInfo } from '../api'
import { copyText } from '../presentation'
import AsyncState from '../components/AsyncState.vue'
import QrFigure from '../components/QrFigure.vue'

type PlatformTab = 'ios' | 'android' | 'macos' | 'windows' | 'linux'

const loading = shallowRef(true)
const error = shallowRef('')
const info = shallowRef<LanCertInfo | null>(null)
const tab = shallowRef<PlatformTab>(detectDefaultTab())
const copiedKey = shallowRef('')

const tabs: ReadonlyArray<{ key: PlatformTab; label: string }> = [
  { key: 'ios', label: 'iPhone / iPad' },
  { key: 'android', label: 'Android / 鸿蒙' },
  { key: 'macos', label: 'macOS' },
  { key: 'windows', label: 'Windows' },
  { key: 'linux', label: 'Linux' },
]

function detectDefaultTab(): PlatformTab {
  const ua = typeof navigator === 'undefined' ? '' : navigator.userAgent
  const maxTouch = typeof navigator === 'undefined' ? 0 : navigator.maxTouchPoints
  if (/iPhone|iPad|iPod/i.test(ua) || (/Macintosh/i.test(ua) && maxTouch > 1)) return 'ios'
  if (/Android|HarmonyOS/i.test(ua)) return 'android'
  if (/Windows/i.test(ua)) return 'windows'
  if (/Macintosh|Mac OS X/i.test(ua)) return 'macos'
  if (/Linux/i.test(ua)) return 'linux'
  return 'ios'
}

const validity = computed(() => {
  if (!info.value?.not_before || !info.value?.not_after) return '长期有效'
  return `${info.value.not_before} 至 ${info.value.not_after}`
})

async function load() {
  loading.value = true
  error.value = ''
  try {
    info.value = await checked(
      api.GET('/api/lan-cert', {
        signal: AbortSignal.timeout(10_000),
      }),
    )
  } catch (err) {
    error.value = errorText(err)
  } finally {
    loading.value = false
  }
}

async function copyField(key: string, value: string | undefined) {
  if (!value) return
  const ok = await copyText(value)
  if (ok) {
    copiedKey.value = key
    window.setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = ''
    }, 2000)
  }
}

onMounted(() => {
  void load()
})
</script>

<template>
  <AsyncState :pending="loading" :error="error" label="正在读取局域网根证书信息…" @retry="load">
    <section class="panel" aria-labelledby="lan-cert-title" data-od-id="settings-cert">
      <div class="panel-head">
        <div>
          <h2 id="lan-cert-title">局域网根证书</h2>
          <p class="quiet small">
            安装一次后，手机与局域网电脑可免告警访问 BugPilot 主站、静态网页预览及 iOS 无线安装。
          </p>
        </div>
        <ShieldCheck :size="19" class="quiet" aria-hidden="true" />
      </div>

      <div v-if="info?.available" class="inset stack">
        <div class="cert-overview">
          <div class="stack cert-info-col">
            <div v-if="info.loopback_only" class="notice small">
              <p>
                当前服务仅绑定本机回环（127.0.0.1），暂未开放局域网。可在运行 BugPilot
                服务的宿主机终端升级时指定 <code class="mono">--lan-ip</code> 开放局域网访问。
              </p>
            </div>
            <div
              v-else-if="info.trusted_domain"
              class="notice notice-good small trusted-domain-notice"
            >
              <ShieldCheck :size="17" aria-hidden="true" />
              <div class="notice-body">
                <div class="trusted-domain-head">
                  <strong>已启用公共受信任证书</strong>
                  <code class="trusted-domain-chip mono">{{ info.trusted_domain }}</code>
                </div>
                <p>
                  通过该自有域名访问 BugPilot
                  与手机直装页时，所有设备<strong>无需安装根证书</strong>；下方自签根证书仅供纯局域网
                  IP 访问或本机隔离预览端口备用。
                </p>
              </div>
            </div>
            <div v-else class="notice small">
              <p>
                <strong>首次扫码跳过一次提示</strong
                >：用手机系统相机或默认浏览器扫码（微信内请点右上角「···」选在默认浏览器打开）。首次进入遇浏览器安全警告时，iPhone
                Safari 点「显示详细信息 → 访问此网站」，Android/Chrome 点「高级 → 继续前往」。
              </p>
            </div>

            <dl class="cert-meta small">
              <dt>核对码</dt>
              <dd>
                <span class="cert-code mono">{{ info.short_code }}</span>
              </dd>
              <dt>SHA-256</dt>
              <dd class="mono">{{ info.fingerprint }}</dd>
              <dt>证书主体</dt>
              <dd>{{ info.subject }}</dd>
              <dt>有效期</dt>
              <dd>{{ validity }}</dd>
              <dt>引导页</dt>
              <dd class="mono">{{ info.setup_url }}</dd>
            </dl>

            <div class="inline-actions">
              <button
                type="button"
                class="button button-primary"
                @click="copyField('url', info.setup_url)"
              >
                <Copy :size="14" aria-hidden="true" />
                {{ copiedKey === 'url' ? '已复制链接' : '复制引导页链接' }}
              </button>
              <button
                type="button"
                class="button button-secondary"
                @click="copyField('fp', info.fingerprint)"
              >
                <Copy :size="14" aria-hidden="true" />
                {{ copiedKey === 'fp' ? '已复制指纹' : '复制 SHA-256 指纹' }}
              </button>
              <a
                class="button button-secondary"
                :href="info.setup_url"
                target="_blank"
                rel="noopener noreferrer"
              >
                打开独立引导页 <ExternalLink :size="14" aria-hidden="true" />
              </a>
            </div>
          </div>

          <QrFigure
            v-if="info.qr_url && !info.loopback_only"
            :url="info.qr_url"
            caption="手机扫码进入安装引导页"
            alt="局域网根证书安装引导页二维码"
            filename="bugpilot-lan-cert-qr.png"
            title="局域网根证书引导二维码"
            hint="请用系统相机或 Safari / 默认浏览器扫码，核对码应与页面一致；首次打开需临时跳过一次浏览器安全提示。"
          >
            <template #subject>核对码 {{ info.short_code }}</template>
          </QrFigure>
        </div>
      </div>

      <div v-else class="inset">
        <div class="notice small">
          <p v-if="info && !info.setup_url">
            当前正通过外网入口访问，浏览器已使用公网受信任证书，无需安装局域网根证书；如需给局域网设备装证书，请通过局域网地址访问本页，或在宿主机终端运行
            <code class="mono">bugpilot cert</code>。
          </p>
          <p v-else-if="info?.trusted_domain">
            当前局域网已启用公共受信任证书（<code class="mono">{{ info.trusted_domain }}</code
            >），访问该域名无需安装根证书。
          </p>
          <p v-else>
            尚未检测到局域网根证书。请先在运行 BugPilot 服务的宿主机上启动服务并运行
            <code class="mono">bugpilot doctor</code> 确认 Caddy 已生成根证书。
          </p>
        </div>
      </div>
    </section>

    <section v-if="info?.available" class="panel" aria-labelledby="lan-cert-steps-title">
      <div class="panel-head">
        <div>
          <h2 id="lan-cert-steps-title">按设备安装步骤</h2>
          <p class="quiet small">仅包含公开 CA 证书，不含私钥。装完后请完全重启浏览器以生效。</p>
        </div>
      </div>
      <div class="inset stack">
        <div class="platform-tabs" role="tablist" aria-label="选择设备平台">
          <button
            v-for="item in tabs"
            :key="item.key"
            type="button"
            role="tab"
            class="tab-btn"
            :class="{ 'is-active': tab === item.key }"
            :aria-selected="tab === item.key"
            @click="tab = item.key"
          >
            {{ item.label }}
          </button>
        </div>

        <div v-if="tab === 'ios'" class="stack">
          <div class="inline-actions">
            <a class="button button-primary" :href="info.mobileconfig_url">
              <Download :size="15" aria-hidden="true" /> 下载 Apple 描述文件 (.mobileconfig)
            </a>
            <a class="button button-secondary" :href="info.cer_url">
              <Download :size="15" aria-hidden="true" /> 备选：下载 .cer
            </a>
          </div>
          <ol class="guide-steps">
            <li>在 iPhone / iPad 的 <strong>Safari</strong> 中下载描述文件并点「允许」。</li>
            <li>
              打开系统<strong>「设置 → 已下载描述文件」</strong>（或 通用 → VPN
              与设备管理），点「安装」并核对核对码 <code class="mono">{{ info.short_code }}</code>。
            </li>
            <li>
              <strong>关键一步</strong>：打开<strong
                >「设置 → 通用 → 关于本机 → 证书信任设置」</strong
              >，打开 <strong>BugPilot 局域网根证书</strong> 开关并点「继续」。
            </li>
          </ol>
        </div>

        <div v-else-if="tab === 'android'" class="stack">
          <div class="inline-actions">
            <a class="button button-primary" :href="info.crt_url">
              <Download :size="15" aria-hidden="true" /> 下载根证书 (.crt)
            </a>
            <a class="button button-secondary" :href="info.cer_url">
              <Download :size="15" aria-hidden="true" /> 备选：下载 .cer
            </a>
          </div>
          <ol class="guide-steps">
            <li>点击下载 <code class="mono">bugpilot-root-ca.crt</code> 到手机「下载」目录。</li>
            <li>
              打开系统<strong>「设置」</strong>，在顶部搜索框直接搜索<strong>「CA 证书」</strong
              >（通常位于 安全/隐私 → 更多安全设置 → 加密与凭据 → 安装证书 → CA 证书）。
            </li>
            <li>提示风险时点<strong>「仍然安装」</strong>，选中刚下载的文件即可生效。</li>
          </ol>
        </div>

        <div v-else-if="tab === 'macos'" class="stack">
          <p class="quiet small">
            <strong>方式 1（推荐，一行命令免 sudo）</strong>：内置 SHA-256
            指纹强制比对，验证通过后仅信任当前用户登录钥匙串的 SSL，并在末尾严格验通 HTTPS。
          </p>
          <pre class="cmd-pre mono small">{{ info.mac_command }}</pre>
          <div class="inline-actions">
            <button
              type="button"
              class="button button-primary"
              @click="copyField('mac', info.mac_command)"
            >
              <Copy :size="14" aria-hidden="true" />
              {{ copiedKey === 'mac' ? '已复制命令' : '复制 macOS 安装命令' }}
            </button>
            <a class="button button-secondary" :href="info.crt_url">
              <Download :size="15" aria-hidden="true" /> 方式 2：下载 .crt 手动导入
            </a>
          </div>
          <p class="quiet small">
            本机 Mac 也可直接在终端运行
            <code class="mono">bugpilot cert trust-mac</code> 按提示确认添加信任；如需通过 AirDrop
            或企业微信离线发送文件，可运行 <code class="mono">bugpilot cert export</code>。
          </p>
        </div>

        <div v-else-if="tab === 'windows'" class="stack">
          <p class="quiet small">
            <strong>方式 1（推荐，PowerShell 一行命令免管理员）</strong>：内置 SHA-256
            指纹强制比对，装入当前用户的「受信任的根证书颁发机构」。
          </p>
          <pre class="cmd-pre mono small">{{ info.windows_command }}</pre>
          <div class="inline-actions">
            <button
              type="button"
              class="button button-primary"
              @click="copyField('win', info.windows_command)"
            >
              <Copy :size="14" aria-hidden="true" />
              {{ copiedKey === 'win' ? '已复制命令' : '复制 PowerShell 命令' }}
            </button>
            <a class="button button-secondary" :href="info.cer_url">
              <Download :size="15" aria-hidden="true" /> 方式 2：下载 .cer 双击安装
            </a>
          </div>
          <ol class="guide-steps">
            <li>
              若用方式 2：双击 <code class="mono">bugpilot-root-ca.cer</code> → 点「安装证书」→
              选「当前用户」→「将所有的证书都放入下列存储」→
              选<strong>「受信任的根证书颁发机构」</strong>→ 确认并重启浏览器。
            </li>
          </ol>
        </div>

        <div v-else class="stack">
          <p class="quiet small">
            <strong>方式 1（推荐，一行命令免 sudo）</strong>：内置 SHA-256
            指纹强制比对，自动导入当前用户 Chromium/Chrome NSS 证书库（如已安装
            <code class="mono">libnss3-tools</code>）并验证 HTTPS。
          </p>
          <pre class="cmd-pre mono small">{{ info.linux_command }}</pre>
          <div class="inline-actions">
            <button
              type="button"
              class="button button-primary"
              @click="copyField('linux', info.linux_command)"
            >
              <Copy :size="14" aria-hidden="true" />
              {{ copiedKey === 'linux' ? '已复制命令' : '复制 Linux 安装命令' }}
            </button>
            <a class="button button-secondary" :href="info.crt_url">
              <Download :size="15" aria-hidden="true" /> 方式 2：下载 .crt 证书
            </a>
          </div>
          <ol class="guide-steps">
            <li>
              Firefox 可在「设置 → 隐私与安全 → 证书 → 查看证书 → 证书颁发机构 → 导入」中选择
              <code class="mono">bugpilot-root-ca.crt</code> 并勾选信任标识网站。
            </li>
            <li>
              如需全局系统信任（Debian / Ubuntu），核对指纹后可将
              <code class="mono">.crt</code> 放入
              <code class="mono">/usr/local/share/ca-certificates/</code> 并执行
              <code class="mono">update-ca-certificates</code>。
            </li>
          </ol>
        </div>
      </div>
    </section>
  </AsyncState>
</template>

<style scoped lang="scss">
.cert-overview {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 20px;
  align-items: start;
}
.cert-info-col {
  min-width: 0;
}
.notice-body {
  min-width: 0;
}
.trusted-domain-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
  margin-bottom: 4px;
}
.trusted-domain-chip {
  display: inline-block;
  max-width: 100%;
  padding: 1px 7px;
  background: var(--surface);
  color: var(--ink);
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  font-size: 12.5px;
  font-weight: 700;
  line-height: 1.45;
  overflow-wrap: anywhere;
}
.cert-meta {
  display: grid;
  grid-template-columns: 76px minmax(0, 1fr);
  gap: 8px 14px;
  margin: 0;
}
.cert-meta dt {
  color: var(--dim);
  font-weight: 700;
}
.cert-meta dd {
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
.platform-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.tab-btn {
  appearance: none;
  min-height: 36px;
  padding: 0 14px;
  border: 2px solid var(--ink);
  border-radius: var(--r);
  background: var(--surface);
  color: var(--ink);
  font-weight: 700;
  cursor: pointer;
}
.tab-btn.is-active {
  background: var(--yellow);
  box-shadow: var(--sh-s);
}
.guide-steps {
  margin: 0;
  padding-left: 20px;
  display: grid;
  gap: 8px;
}
.cmd-pre {
  margin: 0;
  padding: 10px 12px;
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  background: var(--bg);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
@media (max-width: 720px) {
  .cert-overview {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
