import { onScopeDispose, readonly, shallowRef } from 'vue'
import { copyText } from '../presentation'

/** 弹窗等顶层容器内的就地复制反馈：固定时长后自动复原，并在作用域销毁或重置时清理定时器。 */
export function useCopyFeedback(resetMs = 2000) {
  const copied = shallowRef(false)
  const failed = shallowRef(false)
  let seq = 0
  let timer: number | undefined

  function clearTimer() {
    if (timer !== undefined) {
      window.clearTimeout(timer)
      timer = undefined
    }
  }

  function reset() {
    seq += 1
    clearTimer()
    copied.value = false
    failed.value = false
  }

  async function copy(text: string): Promise<boolean> {
    const current = ++seq
    clearTimer()
    copied.value = false
    failed.value = false
    const ok = await copyText(text)
    if (seq !== current) return ok
    copied.value = ok
    failed.value = !ok
    if (ok) {
      timer = window.setTimeout(() => {
        if (seq === current) copied.value = false
        timer = undefined
      }, resetMs)
    }
    return ok
  }

  onScopeDispose(clearTimer)

  return {
    copied: readonly(copied),
    failed: readonly(failed),
    copy,
    reset,
  }
}
