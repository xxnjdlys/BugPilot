<script setup lang="ts">
import { Copy, ExternalLink } from 'lucide-vue-next'
import { computed, shallowRef } from 'vue'
import type { Preview } from '../api'
import { copyText } from '../presentation'

const props = withDefaults(defineProps<{ preview?: Preview | undefined }>(), {
  preview: () => ({ enabled: false, status: 'idle' }),
})
const copied = shallowRef(false)
// 静态预览走固定配方，只在本机 127.0.0.1 查看，不提供邀请码或局域网提示。
const isStatic = computed(() => props.preview.kind === 'static')
const labels: Record<string, string> = {
  idle: '未启动',
  starting: '正在构建',
  ready: '可复测',
  failed: '启动失败',
  stopped: '已停止',
}

async function copyCode() {
  if (!props.preview.login_code) return
  copied.value = await copyText(props.preview.login_code)
}
</script>

<template>
  <section class="panel" aria-labelledby="preview-title" data-od-id="issue-preview">
    <div class="panel-head">
      <div>
        <h2 id="preview-title">{{ isStatic ? '静态预览' : '隔离预览' }}</h2>
        <p class="quiet small">
          {{ isStatic ? '固定配方，仅此 Mac，127.0.0.1' : '独立源码、数据与登录会话' }}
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
            ? '静态预览不会自动启动；修复完成后，由管理员在“处理问题”中手动启动。'
            : '修复完成后会自动启动隔离预览；如需重试，可由管理员在“处理问题”中手动启动。'
        }}
      </p>
      <p v-else-if="preview.status === 'starting'" class="quiet" role="status">
        {{
          isStatic
            ? '正在按固定配方构建静态预览，请稍候…'
            : '正在构建并启动局域网 HTTPS 预览，请稍候…'
        }}
      </p>
      <template v-else-if="preview.status === 'ready'">
        <div v-if="isStatic" class="notice">仅此 Mac，127.0.0.1</div>
        <div v-else class="notice">
          请在新窗口完成复测，再回到本页确认。预览内的操作不影响正式数据。
        </div>
        <a
          v-if="preview.url"
          class="button button-primary preview-link"
          :href="preview.url"
          target="_blank"
          rel="noopener noreferrer"
          >打开预览 <ExternalLink :size="16"
        /></a>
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
  </section>
</template>

<style scoped lang="scss">
.preview-link {
  width: fit-content;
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
