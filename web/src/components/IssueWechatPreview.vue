<script setup lang="ts">
import { AlertTriangle, QrCode } from 'lucide-vue-next'
import { computed, useId } from 'vue'
import type { BuildPreview } from '../api'
import { dateText } from '../presentation'
import WechatPreviewProgress from './WechatPreviewProgress.vue'
import WechatPreviewQr from './WechatPreviewQr.vue'

// 只登记微信的项目沿用这张卡：传入的是 platforms 里的微信条目，提交取自问题的修复提交。
const props = defineProps<{
  number: number
  platform: BuildPreview
  commit: string
  admin: boolean
}>()
const titleId = useId()
const statusLabels: Record<string, string> = {
  idle: '未生成',
  queued: '排队中',
  building: '构建中',
  uploading: '出码中',
  ready: '可复测',
  failed: '生成失败',
  stopped: '已停止',
}
const phaseHelp: Record<string, string> = {
  queued: '等待执行器开始构建。',
  building: '正在从本轮修复提交构建小程序。',
  uploading: '正在请求微信生成临时预览码。',
}
const status = computed(() => props.platform.status ?? 'idle')
const wechat = computed(() => props.platform.wechat)
// 占位出码是受管标记的只读呈现：全体成员都看得到，不依赖按钮或角色。
const placeholder = computed(() => wechat.value?.placeholder === true)
const disabled = computed(() => props.platform.enabled === false)
const runId = computed(() => props.platform.run_id ?? null)
const shortCommit = computed(() => props.commit.slice(0, 8))
const target = computed(() => wechat.value?.target ?? 'test')
const targetLabel = computed(() => (target.value === 'prod' ? '正式构建' : '测试构建'))
const robot = computed(() => {
  const value = wechat.value?.robot ?? 0
  return value > 0 ? value : null
})
const activeStatus = computed(() =>
  (['queued', 'building', 'uploading'] as const).find((value) => value === status.value),
)
const tone = computed(() => {
  switch (status.value) {
    case 'ready':
      return 'badge-positive'
    case 'building':
    case 'uploading':
      return 'badge-fixing'
    case 'failed':
      return 'badge-negative'
    default:
      return 'badge-pending'
  }
})
const help = computed(() =>
  placeholder.value && status.value === 'uploading'
    ? '正在生成占位二维码，不上传微信。'
    : (phaseHelp[status.value] ?? ''),
)
</script>

<template>
  <section class="panel" :aria-labelledby="titleId" data-od-id="issue-wechat-preview">
    <div class="panel-head">
      <div>
        <h2 :id="titleId" class="preview-title">
          <QrCode :size="21" aria-hidden="true" /> 微信小程序预览
        </h2>
        <p class="quiet small preview-subtitle">用微信真机复测本轮修复。</p>
      </div>
      <span class="badge" :class="tone" role="status">
        <span class="badge-dot" aria-hidden="true"></span>{{ statusLabels[status] }}
      </span>
    </div>
    <div class="inset stack preview-content">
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
      <p v-if="disabled" class="notice small" role="status" data-od-id="wechat-disabled">
        项目已停用微信预览：当前已就绪的预览仍可查看、停止、关闭或打回，不能重新生成或刷码。
      </p>
      <div v-if="target === 'prod'" class="notice production-warning small">
        <AlertTriangle :size="17" aria-hidden="true" />
        <div>
          <strong>可能操作正式服务端数据</strong>
          <p>请用专用测试账号和可重置数据。BugPilot 无法验证此构建实际连接的服务端环境。</p>
        </div>
      </div>
      <template v-if="status === 'ready'">
        <div class="ready-layout">
          <WechatPreviewQr
            :key="runId ?? 0"
            :url="wechat?.qr_url ?? ''"
            :run-id="runId ?? 0"
            :generated-at="wechat?.qr_generated_at ?? ''"
            :placeholder="placeholder"
          />
          <div class="version-info">
            <span class="badge target-badge" :class="`target-${target}`">
              <span class="badge-dot" aria-hidden="true"></span>{{ targetLabel }}
            </span>
            <h3 v-if="runId != null">
              微信预览 <span class="mono">#{{ runId }}</span>
            </h3>
            <dl class="version-meta small">
              <dt>提交</dt>
              <dd>
                <code class="mono">{{ shortCommit }}</code>
              </dd>
              <template v-if="wechat?.qr_generated_at">
                <dt>生成时间</dt>
                <dd>
                  <time class="mono" :datetime="wechat.qr_generated_at">{{
                    dateText(wechat.qr_generated_at)
                  }}</time>
                </dd>
              </template>
              <template v-if="wechat?.appid">
                <dt>AppID</dt>
                <dd>
                  <code class="mono">{{ wechat.appid }}</code>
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
                    >运行 <code class="mono">#{{ runId }}</code></span
                  >
                  <span
                    >提交 <code class="mono">{{ shortCommit }}</code></span
                  >
                </p>
              </div>
            </div>
            <p class="quiet small">
              <template v-if="placeholder">占位图片仅用于验证流程，有效期与扫码均不适用。</template>
              <template v-else
                >二维码有效期以微信为准。<template v-if="wechat?.can_refresh"
                  >过期或被覆盖导致扫码失败时可重新出码。</template
                ></template
              >
            </p>
            <p v-if="!placeholder" class="quiet small album-hint">
              同一部手机可保存图片，再尝试在微信扫一扫中从相册识别。
            </p>
            <p class="quiet small">需有开发版权限；无权限请联系管理员改用「发布复测」。</p>
          </div>
        </div>
        <p v-if="wechat?.qr_refreshing" class="notice small" role="status">
          正在重新出码，暂时保留旧二维码。本轮复测版本不变。
        </p>
        <p v-else-if="wechat?.qr_error" class="notice notice-error small" role="alert">
          {{ wechat.qr_error }} 旧二维码仍保留。
        </p>
      </template>
      <template v-else-if="activeStatus">
        <WechatPreviewProgress :stage="activeStatus" />
        <div class="run-details">
          <span class="badge target-badge" :class="`target-${target}`">
            <span class="badge-dot" aria-hidden="true"></span>{{ targetLabel }}
          </span>
          <p class="quiet small">
            <template v-if="runId != null"
              >运行 <code class="mono">#{{ runId }}</code> ·
            </template>
            {{ wechat?.origin === 'auto' ? '自动出码' : '管理员手动'
            }}<template v-if="shortCommit">
              · 提交 <code class="mono">{{ shortCommit }}</code></template
            >
          </p>
        </div>
        <div role="status">
          <h3>{{ statusLabels[status] }}</h3>
          <p class="quiet small">{{ help }}</p>
        </div>
      </template>
      <template v-else-if="status === 'failed'">
        <p class="notice notice-error small" role="alert">
          {{ platform.error || '生成失败，请查看运行记录。' }}
        </p>
        <p v-if="admin && runId != null" class="quiet small">
          在常驻 Mac 上查看详细日志：<code class="mono">bugpilot log {{ runId }}</code>
        </p>
      </template>
      <p v-else-if="status === 'stopped'" class="quiet small">
        本轮二维码不再提供。<template v-if="!placeholder"
          >已发送到微信的请求和旧二维码无法撤回。</template
        >
      </p>
      <p v-else class="quiet small">
        尚未生成二维码。可由管理员生成预览码，或使用「发布复测」提供测试版本。
      </p>
    </div>
  </section>
</template>

<style scoped lang="scss">
.preview-title {
  display: flex;
  align-items: center;
  gap: 8px;
}
.preview-title svg {
  flex: none;
}
.preview-subtitle {
  margin-left: 29px;
}
.preview-content {
  gap: 12px;
}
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
.version-info h3 .mono {
  font-size: inherit;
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
.version-meta {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 3px 10px;
  margin: 2px 0 4px;
}
.version-meta dt {
  color: var(--muted);
}
.version-meta dd {
  overflow-wrap: anywhere;
}
.verification {
  padding: 7px 10px;
  box-shadow: none;
}
.verification span {
  display: inline-block;
  margin-right: 8px;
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
.run-details {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.album-hint {
  display: none;
}
@media (max-width: 720px) {
  .preview-subtitle {
    margin-left: 0;
  }
  .album-hint {
    display: block;
  }
}
@media (max-width: 540px) {
  .ready-layout {
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
  }
  .version-info {
    padding-top: 10px;
    border-top: 1px solid var(--line-soft);
  }
}
</style>
