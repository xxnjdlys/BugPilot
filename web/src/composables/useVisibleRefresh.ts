import { onScopeDispose, toValue, watch } from 'vue'
import type { MaybeRefOrGetter } from 'vue'

export function useVisibleRefresh(interval: MaybeRefOrGetter<number>, reload: () => void) {
  function refresh() {
    if (document.visibilityState === 'visible') reload()
  }

  watch(
    () => toValue(interval),
    (ms, _, cleanup) => {
      if (!ms) return
      const timer = window.setInterval(refresh, ms)
      cleanup(() => window.clearInterval(timer))
    },
    { immediate: true },
  )
  document.addEventListener('visibilitychange', refresh)
  onScopeDispose(() => document.removeEventListener('visibilitychange', refresh))
}
