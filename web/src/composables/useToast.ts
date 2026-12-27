import { onUnmounted, shallowRef } from 'vue'

export type ToastTone = 'info' | 'error'

/** 与原型 V3 的 toast 一致：短暂停留后自动消失。 */
const DURATION = 2800

/** 浮层提示：贴在视口底部、不占文档流，页面布局不会跳动；再次触发时重新计时。 */
export function useToast() {
  const message = shallowRef('')
  const tone = shallowRef<ToastTone>('info')
  let timer: number | undefined

  function show(text: string, kind: ToastTone = 'info') {
    message.value = text
    tone.value = kind
    window.clearTimeout(timer)
    timer = window.setTimeout(() => {
      message.value = ''
    }, DURATION)
  }

  onUnmounted(() => window.clearTimeout(timer))

  return { message, tone, show }
}
