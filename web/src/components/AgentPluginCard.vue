<script setup lang="ts">
import { Blocks, Copy, Download } from 'lucide-vue-next'
import { computed, shallowRef } from 'vue'
import { RouterLink } from 'vue-router'
import { api, checked } from '../api'
import type { AgentPluginInfo, User } from '../api'
import { copyText } from '../presentation'

type OsTab = 'unix' | 'windows'

const props = defineProps<{ user: User }>()

const osTab = shallowRef<OsTab>(detectOsTab())
const copiedKey = shallowRef('')
const showHttp = shallowRef(false)
const pluginMeta = shallowRef<AgentPluginInfo | null>(null)
const loadingMeta = shallowRef(false)

const osTabs: ReadonlyArray<{ key: OsTab; label: string }> = [
  { key: 'unix', label: 'macOS / Linux' },
  { key: 'windows', label: 'Windows' },
]

function detectOsTab(): OsTab {
  const ua = typeof navigator === 'undefined' ? '' : navigator.userAgent
  return /Windows/i.test(ua) ? 'windows' : 'unix'
}

const installCommand = computed(() =>
  osTab.value === 'windows' ? 'py bin\\install_plugin.py' : 'python3 bin/install_plugin.py',
)

const hostConnectCommand = 'bugpilot connect'

const effectiveMcpUrl = computed(() => {
  if (pluginMeta.value?.mcp_url) return pluginMeta.value.mcp_url
  const origin = typeof window === 'undefined' ? '' : window.location.origin
  return `${origin}/api/mcp`
})

const authHeaderSnippet = 'Authorization: Bearer <你的个人邀请码>'

const showCertHint = computed(() => {
  if (props.user.entry === 'external') return false
  if (pluginMeta.value) return pluginMeta.value.ca_available && !pluginMeta.value.trusted_cert
  return true
})

async function handleCopy(key: string, value: string) {
  if (!value) return
  const ok = await copyText(value)
  if (ok) {
    copiedKey.value = key
    window.setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = ''
    }, 2000)
  }
}

async function toggleHttpDetails() {
  const next = !showHttp.value
  showHttp.value = next
  if (next && !pluginMeta.value && !loadingMeta.value) {
    loadingMeta.value = true
    try {
      pluginMeta.value = await checked(
        api.GET('/api/agent-plugin', { signal: AbortSignal.timeout(8_000) }),
      )
    } catch {
      // 拉取元数据失败时静默回退到当前访问源的 /api/mcp 地址。
    } finally {
      loadingMeta.value = false
    }
  }
}
</script>

<template>
  <section class="panel" aria-labelledby="agent-plugin-title" data-od-id="settings-agent-plugin">
    <div class="panel-head plugin-head">
      <div class="plugin-head-main">
        <h2 id="agent-plugin-title">AI 助手插件</h2>
        <p class="quiet small">
          支持在 Antigravity、Claude Code、Codex、Cursor、Z Code、Kimi Code、MiniMax Code、Qwen
          Code、Trae、OpenCode、Windsurf
          等助手中直接提报问题、唤醒后台自动修复、查看修复分析并完成复测。
        </p>
      </div>
      <Blocks :size="19" class="quiet plugin-head-icon" aria-hidden="true" />
    </div>

    <div class="inset stack">
      <div v-if="props.user.admin" class="notice small host-notice">
        <p class="host-notice-text">
          <strong>常驻宿主机本机快捷同步</strong>：在运行 BugPilot 服务的电脑终端直接执行
          <code class="inline-code mono">{{ hostConnectCommand }}</code>
          即可按需勾选同步插件（无需在配置文件中填写邀请码）。
        </p>
        <button
          type="button"
          class="button button-secondary host-copy-btn"
          @click="handleCopy('host', hostConnectCommand)"
        >
          <Copy :size="13" aria-hidden="true" />
          {{ copiedKey === 'host' ? '已复制' : '复制命令' }}
        </button>
      </div>

      <div v-if="props.user.entry === 'external'" class="notice small">
        <p class="http-note">
          <strong>外网入口提示</strong>：外网入口受 Cloudflare Access
          邮箱登录保护。跨电脑命令行桥接器或 IDE
          直连推荐优先在同一局域网下使用局域网地址；若异地跨公网调用
          <code class="inline-code mono">/api/mcp</code>，客户端需具备有效的 Cloudflare WARP /
          Access 会话。
        </p>
      </div>

      <div class="stack">
        <p class="small plugin-lead">
          <strong>在其他电脑（Windows / Linux / 另一台 Mac）接入</strong
          >：下载下方脱敏插件包（不含明文邀请码，已预填服务地址与公开局域网证书），解压后进入
          <code class="inline-code mono">bugpilot</code> 目录运行一行命令并输入个人邀请码即可。
        </p>

        <div class="inline-actions">
          <a
            class="button button-primary"
            href="/api/agent-plugin.zip"
            download="bugpilot-agent-plugin.zip"
          >
            <Download :size="15" aria-hidden="true" /> 下载跨平台插件包 (.zip)
          </a>
        </div>

        <div class="platform-tabs" role="tablist" aria-label="选择客户端操作系统">
          <button
            v-for="item in osTabs"
            :key="item.key"
            type="button"
            role="tab"
            class="tab-btn"
            :class="{ 'is-active': osTab === item.key }"
            :aria-selected="osTab === item.key"
            @click="osTab = item.key"
          >
            {{ item.label }}
          </button>
        </div>

        <div class="cmd-row">
          <pre class="cmd-pre mono small">{{ installCommand }}</pre>
          <button
            type="button"
            class="button button-secondary cmd-copy-btn"
            @click="handleCopy('install', installCommand)"
          >
            <Copy :size="14" aria-hidden="true" />
            {{ copiedKey === 'install' ? '已复制命令' : '复制安装命令' }}
          </button>
        </div>
      </div>

      <div class="http-section">
        <button
          type="button"
          class="button button-secondary"
          :aria-expanded="showHttp"
          @click="toggleHttpDetails"
        >
          {{ showHttp ? '收起远程 HTTP MCP 直连参数' : '查看远程 HTTP MCP 直连参数' }}
        </button>

        <div v-if="showHttp" class="stack http-box small">
          <p class="quiet http-note">
            适用于原生支持 Streamable HTTP 与自定义请求头的客户端（无需下载插件包）：
          </p>
          <dl class="mcp-meta">
            <dt class="mcp-term">MCP 端点</dt>
            <dd class="mcp-value mono">{{ effectiveMcpUrl }}</dd>
            <dt class="mcp-term">鉴权请求头</dt>
            <dd class="mcp-value mono">{{ authHeaderSnippet }}</dd>
          </dl>
          <div class="inline-actions">
            <button
              type="button"
              class="button button-secondary"
              @click="handleCopy('mcp-url', effectiveMcpUrl)"
            >
              <Copy :size="14" aria-hidden="true" />
              {{ copiedKey === 'mcp-url' ? '已复制端点' : '复制 MCP 端点' }}
            </button>
            <button
              type="button"
              class="button button-secondary"
              @click="handleCopy('mcp-hdr', authHeaderSnippet)"
            >
              <Copy :size="14" aria-hidden="true" />
              {{ copiedKey === 'mcp-hdr' ? '已复制请求头' : '复制请求头模板' }}
            </button>
          </div>
          <p v-if="pluginMeta?.loopback_only" class="quiet http-note">
            当前服务仅绑定本机回环（127.0.0.1），其他电脑访问请先在宿主机开放局域网
            <code class="inline-code mono">--lan-ip</code>。
          </p>
          <p v-else-if="showCertHint" class="quiet http-note">
            局域网自签 HTTPS 下若不使用插件包内置桥接器而直接连接 HTTP MCP，请先在客户端完成
            <RouterLink :to="{ name: 'settings-cert' }" class="text-link">局域网根证书</RouterLink>
            信任。
          </p>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped lang="scss">
.plugin-head {
  flex-wrap: nowrap;
  align-items: flex-start;
  gap: 16px;
}
.plugin-head-main {
  flex: 1 1 auto;
  min-width: 0;
}
.plugin-head-icon {
  margin-top: 3px;
}
.host-notice {
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
}
.host-notice-text {
  flex: 1 1 320px;
  min-width: 0;
  margin: 0;
  line-height: 1.65;
}
.host-copy-btn {
  flex-shrink: 0;
  min-height: 32px;
  padding: 0 12px;
  font-size: 13px;
}
.host-copy-btn :deep(svg) {
  margin-top: 0;
  color: currentColor;
}
.inline-code {
  display: inline-block;
  padding: 0 6px;
  margin: 0 2px;
  border: 1.5px solid var(--ink);
  border-radius: 3px;
  background: var(--surface);
  color: var(--ink);
  font-size: 12px;
  font-weight: 700;
  line-height: 1.5;
  white-space: nowrap;
}
.plugin-lead {
  margin: 0;
  line-height: 1.65;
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
.cmd-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.cmd-pre {
  flex: 1 1 260px;
  margin: 0;
  padding: 9px 12px;
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  background: var(--bg);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.cmd-copy-btn {
  flex-shrink: 0;
}
.http-section {
  border-top: 1px solid var(--border);
  padding-top: 12px;
  display: grid;
  gap: 12px;
  justify-items: start;
}
.http-box {
  width: 100%;
  padding: 12px;
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  background: var(--bg);
}
.http-note {
  margin: 0;
}
.mcp-meta {
  display: grid;
  grid-template-columns: 84px minmax(0, 1fr);
  gap: 6px 14px;
  margin: 0;
}
.mcp-term {
  color: var(--dim);
  font-weight: 700;
}
.mcp-value {
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
