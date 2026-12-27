<script setup lang="ts">
import { nextTick, useId, useTemplateRef, watch } from 'vue'

const props = defineProps<{
  open: boolean
  title: string
  subject?: string | undefined
  confirmLabel: string
  pendingLabel: string
  danger?: boolean
  pending: boolean
  error: string
}>()
const emit = defineEmits<{
  confirm: []
  dismiss: []
}>()

const dialog = useTemplateRef<HTMLDialogElement>('dialog')
const titleId = useId()
const bodyId = useId()

watch(
  () => props.open,
  async (open) => {
    if (!open) {
      if (dialog.value?.open) dialog.value.close()
      return
    }
    await nextTick()
    if (!props.open) return
    dialog.value?.showModal()
  },
  { immediate: true },
)

function dismiss(event?: Event) {
  event?.preventDefault()
  if (event && props.pending) return
  if (dialog.value?.open) dialog.value.close()
  emit('dismiss')
}

function submit() {
  if (props.pending) return
  emit('confirm')
}
</script>

<template>
  <dialog
    v-if="open"
    ref="dialog"
    class="panel confirm-dialog"
    :aria-labelledby="titleId"
    :aria-describedby="bodyId"
    @cancel="dismiss"
  >
    <form @submit.prevent="submit">
      <header class="panel-head">
        <div>
          <h2 :id="titleId">{{ title }}</h2>
          <p v-if="subject" class="confirm-dialog-subject">{{ subject }}</p>
        </div>
      </header>
      <div :id="bodyId" class="form-stack confirm-dialog-content">
        <slot />
        <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
      </div>
      <footer class="form-actions confirm-dialog-footer">
        <button
          class="button button-secondary"
          type="button"
          :disabled="pending"
          autofocus
          @click="dismiss"
        >
          取消
        </button>
        <button
          class="button"
          :class="danger ? 'button-danger' : 'button-primary'"
          type="submit"
          :disabled="pending"
        >
          {{ pending ? pendingLabel : confirmLabel }}
        </button>
      </footer>
    </form>
  </dialog>
</template>

<style scoped lang="scss">
.confirm-dialog {
  width: min(506px, calc(100% - 32px));
  max-height: calc(100dvh - 26px);
  margin: auto;
  padding: 0;
  color: var(--ink);
  overscroll-behavior: contain;
}
.confirm-dialog::backdrop {
  background: rgba(17, 17, 17, 0.55);
}
.confirm-dialog .panel-head,
.confirm-dialog-content,
.confirm-dialog-footer {
  padding-inline: clamp(14px, 4vw, 20px);
}
.confirm-dialog-subject {
  color: var(--ink-2);
  overflow-wrap: anywhere;
}
.confirm-dialog-content {
  padding-block: 16px;
}
.confirm-dialog-content :deep(.notice) {
  padding: 8px 10px;
  box-shadow: none;
}
.confirm-dialog-footer {
  padding-block: 12px 15px;
  border-top: 1px solid var(--line-soft);
  background: var(--bg);
}
</style>
