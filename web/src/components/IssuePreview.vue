<script setup lang="ts">
import { Copy, ExternalLink, FileText, ShieldCheck } from 'lucide-vue-next'
import { computed, shallowRef, useTemplateRef, watch } from 'vue'
import { api, checked } from '../api'
import type { Preview } from '../api'
import { copyText } from '../presentation'
import LanCertDialog from './LanCertDialog.vue'

const props = withDefaults(
  defineProps<{ preview?: Preview | undefined; pid?: string; admin?: boolean }>(),
  {
    preview: () => ({ enabled: false, status: 'idle' }),
    pid: '',
    admin: false,
  },
)
const copied = shallowRef(false)
const showLog = shallowRef(false)
const logPending = shallowRef(false)
const logText = shallowRef<string | null>(null)
const logError = shallowRef('')
const certDialog = useTemplateRef<InstanceType<typeof LanCertDialog>>('certDialog')

const isStatic = computed(() => props.preview.kind === 'static')
const isStaticLan = computed(() => isStatic.value && props.preview.access === 'lan')
const canReadLog = computed(() =>
  Boolean(
    props.admin && isStatic.value && props.pid && props.preview.run_id && props.preview.has_log,
  ),
)
const labels: Record<string, string> = {
  idle: '未启动',
  starting: '正在构建',
  ready: '可复测',
  failed: '启动失败',
  stopped: '已停止',
}

watch(
  () => props.preview.run_id,
  () => {
    showLog.value = false
    logText.value = null
    logError.value = ''
  },
)

async function copyCode() {
  if (!props.preview.login_code) return
  copied.value = await copyText(props.preview.login_code)
}

async function toggleLog() {
  if (!canReadLog.value || !props.preview.run_id) return
  if (showLog.value) {
    showLog.value = false
    return
  }
  showLog.value = true
  logPending.value = true
  logError.value = ''
  try {
    const res = await checked(
      api.GET('/api/projects/{pid}/runs/{run_id}/log', {
        params: { path: { pid: props.pid, run_id: props.preview.run_id } },
        signal: AbortSignal.timeout(15_000),
      }),
    )
    logText.value = res.text ?? ''
  } catch (err) {
    logError.value = err instanceof Error ? err.message : '无法读取构建日志'
  } finally {
    logPending.value = false
  }
}
</script>

<template>
  <section class="panel" aria-labelledby="preview-title" data-od-id="issue-preview">
    <div class="panel-head">
      <div>
        <h2 id="preview-title">{{ isStatic ? '静态预览' : '隔离预览' }}</h2>
        <p class="quiet small">
          {{
            isStatic
              ? isStaticLan
                ? '独立静态构建，局域网 HTTPS，支持手机扫码'
                : '固定配方，仅此 Mac，127.0.0.1'
              : '独立源码、数据与登录会话'
          }}
        </p>
      </div>
      <span class="badge" :class="preview.status === 'ready' ? 'badge-positive' : ''">
        <span class="badge-dot" aria-hidden="true"></span>{{ labels[preview.status ?? 'idle'] }}
      </span>
    </div>
    <div class="inset stack">
      <p v-if="preview.status === 'idle'" class="quiet small">
        {{
          isStatic
            ? isStaticLan
              ? '修复完成后可自动构建，也可由管理员在“处理问题”中手动启动静态预览。'
              : '静态预览不会自动启动；修复完成后，由管理员在“处理问题”中手动启动。'
            : '修复完成后会自动启动隔离预览；如需重试，可由管理员在“处理问题”中手动启动。'
        }}
      </p>
      <p v-else-if="preview.status === 'starting'" class="quiet" role="status">
        {{
          isStatic
            ? isStaticLan
              ? '正在构建并启动局域网 HTTPS 静态预览，请稍候…'
              : '正在按固定配方构建静态预览，请稍候…'
            : '正在构建并启动局域网 HTTPS 预览，请稍候…'
        }}
      </p>
      <template v-else-if="preview.status === 'ready'">
        <div v-if="isStatic && !isStaticLan" class="notice">仅此 Mac，127.0.0.1</div>
        <div v-else-if="isStaticLan" class="notice">
          请在新窗口或手机扫码完成复测，再回到本页确认。
        </div>
        <div v-else class="notice">
          请在新窗口完成复测，再回到本页确认。预览内的操作不影响正式数据。
        </div>
        <div v-if="preview.url" class="inline-actions">
          <a
            class="button button-primary preview-link"
            :href="preview.url"
            target="_blank"
            rel="noopener noreferrer"
            >打开预览 <ExternalLink :size="16"
          /></a>
          <button
            v-if="!isStatic || isStaticLan"
            class="button button-secondary"
            type="button"
            aria-haspopup="dialog"
            @click="certDialog?.open($event)"
          >
            <ShieldCheck :size="15" aria-hidden="true" /> 扫码装证书
          </button>
        </div>
        <div v-if="isStaticLan && preview.qr_url" class="preview-qr">
          <img
            :src="preview.qr_url"
            alt="局域网静态预览二维码"
            width="160"
            height="160"
            loading="lazy"
          />
          <p class="quiet small">
            同一局域网手机扫码打开（首次访问若提示不安全，请先点上方「扫码装证书」安装根证书）
          </p>
        </div>
        <div v-if="!isStatic && preview.login_code" class="preview-code">
          <span class="quiet small">你的预览专用邀请码</span>
          <div class="inline-actions">
            <code class="mono">{{ preview.login_code }}</code>
            <button class="button button-secondary" type="button" @click="copyCode">
              <Copy :size="14" /> {{ copied ? '已复制' : '复制' }}
            </button>
          </div>
        </div>
      </template>
      <p v-else-if="preview.status === 'failed'" class="inline-error" role="alert">
        {{
          preview.error ||
          (isStatic
            ? '静态预览启动失败，请查看运行记录或重新启动。'
            : '预览启动失败，请查看运行记录或重新启动。')
        }}
      </p>
      <p v-else class="quiet small">
        {{ isStatic ? '静态预览已停止。' : '预览已停止，预览专用数据和邀请码已失效。' }}
      </p>
      <div v-if="canReadLog" class="stack">
        <button class="button button-secondary preview-log-btn" type="button" @click="toggleLog">
          <FileText :size="14" /> {{ showLog ? '收起构建日志' : '查看构建日志' }}
        </button>
        <div v-if="showLog" class="preview-log-box">
          <p v-if="logPending" class="quiet small">正在加载构建日志…</p>
          <p v-else-if="logError" class="inline-error small" role="alert">{{ logError }}</p>
          <pre v-else class="mono small">{{ logText || '暂无日志输出。' }}</pre>
        </div>
      </div>
      <dl v-if="preview.commit || preview.branch" class="preview-meta small">
        <div v-if="preview.branch">
          <dt>修复分支</dt>
          <dd class="mono">{{ preview.branch }}</dd>
        </div>
        <div v-if="preview.commit">
          <dt>待验收提交</dt>
          <dd class="mono">{{ preview.commit.slice(0, 12) }}</dd>
        </div>
        <div v-if="preview.target_branch">
          <dt>确认后合入</dt>
          <dd class="mono">本地 {{ preview.target_branch }}</dd>
        </div>
      </dl>
    </div>
    <LanCertDialog ref="certDialog" />
  </section>
</template>

<style scoped lang="scss">
.preview-link,
.preview-log-btn {
  width: fit-content;
}
.preview-qr {
  display: grid;
  gap: 6px;
  justify-items: start;
}
.preview-qr img {
  display: block;
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  background: #fff;
}
.preview-log-box {
  border: 1.5px solid var(--border);
  border-radius: var(--r);
  background: var(--paper);
  padding: 10px 12px;
  max-height: 280px;
  overflow: auto;
}
.preview-log-box pre {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.preview-code {
  display: grid;
  gap: 8px;
}
.preview-code code {
  overflow-wrap: anywhere;
}
.preview-meta {
  display: grid;
  gap: 8px;
  margin: 0;
}
.preview-meta > div {
  display: grid;
  grid-template-columns: 90px minmax(0, 1fr);
  gap: 9px;
}
.preview-meta dt {
  color: var(--muted);
}
.preview-meta dd {
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
