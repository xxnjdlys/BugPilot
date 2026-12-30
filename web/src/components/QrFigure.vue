<script setup lang="ts">
import { Download, Maximize } from 'lucide-vue-next'
import { computed, shallowRef, useId, useTemplateRef, watch } from 'vue'

// 二维码图：缩略图、放大弹窗与保存，文案由使用方给出。只加载同源的 /api/projects/ 图片。
const props = defineProps<{
  url: string
  /** 拼在地址后的缓存标记，换图后重新加载；不需要时留空 */
  stamp?: string
  caption: string
  alt: string
  filename: string
  /** 放大弹窗的标题；标题下的说明由 subject 插槽给出 */
  title: string
  /** 放大后二维码下方的提示 */
  hint?: string
  unavailableText?: string | undefined
  retryable?: boolean
}>()
const dialogId = useId()
const dialog = useTemplateRef<HTMLDialogElement>('dialog')
const failed = shallowRef(false)
const opened = shallowRef(false)
const allowedQrPrefix = (path: string) =>
  path.startsWith('/api/projects/') || path.startsWith('/api/lan-cert/')
const inlinePngRe = /^data:image\/png;base64,[A-Za-z0-9+/=]+$/

const src = computed(() => {
  if (inlinePngRe.test(props.url)) return props.url
  if (!allowedQrPrefix(props.url)) return ''
  const url = new URL(props.url, window.location.origin)
  if (url.origin !== window.location.origin || !allowedQrPrefix(url.pathname)) return ''
  if (props.stamp !== undefined) url.searchParams.set('t', props.stamp)
  return url.pathname + url.search
})

watch(src, () => {
  failed.value = false
})

function openQr() {
  if (!src.value || failed.value || !dialog.value) return
  dialog.value.showModal()
  opened.value = true
}
</script>

<template>
  <div class="qr-preview">
    <figure v-if="src && !failed" class="qr-figure">
      <img
        :key="src"
        class="qr-image"
        :src="src"
        width="154"
        height="154"
        :alt="alt"
        @error="failed = true"
      />
      <figcaption class="quiet small">{{ caption }}</figcaption>
      <div class="inline-actions qr-actions">
        <button class="button qr-link" type="button" aria-haspopup="dialog" @click="openQr">
          <Maximize :size="14" aria-hidden="true" /> 放大
        </button>
        <a class="button qr-link" :href="src" :download="filename">
          <Download :size="14" aria-hidden="true" /> 保存
        </a>
      </div>
    </figure>
    <p v-else class="inline-error qr-unavailable small" role="status">
      {{ unavailableText ?? '二维码暂不可用，请刷新问题详情。' }}
      <button
        v-if="retryable && failed && src"
        type="button"
        class="button qr-link"
        @click="failed = false"
      >
        重新加载图片
      </button>
    </p>
    <dialog
      ref="dialog"
      class="panel qr-dialog"
      :aria-labelledby="dialogId"
      @close="opened = false"
    >
      <header class="panel-head">
        <div>
          <h2 :id="dialogId">{{ title }}</h2>
          <p v-if="$slots.subject" class="quiet small"><slot name="subject" /></p>
        </div>
      </header>
      <div v-if="opened" class="inset qr-figure">
        <img
          v-if="src && !failed"
          :key="src"
          class="qr-image"
          :src="src"
          width="264"
          height="264"
          :alt="`放大的${alt}`"
        />
        <p v-else class="inline-error" role="status">二维码暂不可用。</p>
        <p v-if="hint" class="quiet small qr-hint">{{ hint }}</p>
      </div>
      <form method="dialog" class="form-actions qr-dialog-actions">
        <button class="button button-secondary" type="submit" autofocus>返回</button>
        <a v-if="src && !failed" class="button button-primary" :href="src" :download="filename">
          <Download :size="15" aria-hidden="true" /> 保存二维码
        </a>
      </form>
    </dialog>
  </div>
</template>

<style scoped lang="scss">
.qr-figure {
  display: grid;
  justify-items: center;
  gap: 6px;
}
// 缩略图的大小由使用方通过 --qr-size 给出，默认与线上的微信预览码一致。
.qr-image {
  display: block;
  width: var(--qr-size, 154px);
  max-width: 100%;
  height: auto;
  aspect-ratio: 1;
  object-fit: contain;
  border: 2px solid var(--ink);
  border-radius: var(--r);
  background: var(--surface);
  box-shadow: var(--sh-s);
}
.qr-hint {
  justify-self: stretch;
  margin-top: 6px;
}
.qr-actions {
  justify-content: center;
  gap: 12px;
}
.qr-link {
  min-height: 28px;
  padding: 0 3px;
  background: transparent;
  border-color: transparent;
  box-shadow: none;
  color: var(--blue-ink);
  font-size: 13px;
  text-decoration: underline;
  text-underline-offset: 3px;
}
.qr-link:hover:not(:disabled),
.qr-link:active:not(:disabled) {
  transform: none;
  box-shadow: none;
  color: var(--ink);
}
.qr-unavailable {
  padding: 10px;
  border: 1px solid var(--line-soft);
  border-radius: var(--r);
}
.qr-dialog {
  // 放大后的图固定为 264px，不跟随卡内缩略图的大小。
  --qr-size: 264px;

  width: min(390px, calc(100% - 32px));
  max-height: calc(100dvh - 26px);
  margin: auto;
  padding: 0;
  box-shadow: var(--sh-l);
}
.qr-dialog::backdrop {
  background: rgb(17 17 17 / 55%);
}
.qr-dialog-actions {
  padding: 12px 18px 15px;
  border-top: 1px solid var(--line-soft);
  background: var(--bg);
}
@media (max-width: 720px) {
  .qr-link {
    min-height: 44px;
    padding-inline: 8px;
  }
}
</style>
