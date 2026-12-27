<script setup lang="ts">
import type { ToastTone } from '../composables/useToast'

// 播报容器常驻、只切换内容：随内容一起插入的 live region 不保证被读屏器播报。
withDefaults(defineProps<{ message: string; tone?: ToastTone }>(), { tone: 'info' })
</script>

<template>
  <Teleport to="body">
    <div class="toast-region" role="status" aria-live="polite">
      <Transition name="toast">
        <div v-if="message" class="toast" :class="`toast-${tone}`">
          <span class="toast-lamp" aria-hidden="true" />
          <span>{{ message }}</span>
        </div>
      </Transition>
    </div>
  </Teleport>
</template>

<style scoped lang="scss">
/* 浮层提示：固定在视口底部居中，不占文档流，也不拦截点击 */
.toast-region {
  position: fixed;
  inset: auto 0 24px;
  z-index: 50;
  display: grid;
  justify-items: center;
  padding: 0 16px;
  pointer-events: none;
}
.toast {
  display: flex;
  align-items: center;
  gap: 10px;
  max-width: min(92vw, 560px);
  padding: 12px 16px;
  background: var(--yellow);
  color: var(--ink);
  border: 3px solid var(--ink);
  border-radius: var(--r-c);
  box-shadow: var(--sh-m);
  font-size: 14px;
  font-weight: 700;
  overflow-wrap: anywhere;
}
.toast-lamp {
  flex: none;
  width: 14px;
  height: 14px;
  border: 2px solid var(--ink);
  border-radius: 3px;
  background: var(--surface);
}
.toast-error .toast-lamp {
  background: var(--pink);
}
.toast-enter-active,
.toast-leave-active {
  transition:
    opacity var(--motion),
    transform var(--motion);
}
.toast-enter-from,
.toast-leave-to {
  opacity: 0;
  transform: translateY(8px);
}
</style>
