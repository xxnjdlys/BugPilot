import { shallowRef, toValue, watch } from 'vue'
import type { MaybeRefOrGetter } from 'vue'
import { accessLost, errorText } from '../api'

export function useQuery<K, T>(
  key: MaybeRefOrGetter<K>,
  fetcher: (key: K, signal: AbortSignal) => Promise<T>,
) {
  const data = shallowRef<T>()
  const pending = shallowRef(true)
  // 仅在首次加载、切换查询键或手动 reload() 时为 true；后台静默轮询保持 false，避免刷新按钮闪烁。
  const reloading = shallowRef(true)
  const error = shallowRef('')
  const refresh = shallowRef(0)
  let nextSilent = false
  watch(
    [() => toValue(key), refresh],
    async ([value], old, cleanup) => {
      const keyChanged = !old || value !== old[0]
      const silent = !keyChanged && nextSilent
      nextSilent = false
      const controller = new AbortController()
      const timer = window.setTimeout(() => controller.abort(), 25_000)
      let current = true
      cleanup(() => {
        current = false
        controller.abort()
        window.clearTimeout(timer)
      })
      if (keyChanged) data.value = undefined
      pending.value = true
      reloading.value = !silent
      error.value = ''
      try {
        const result = await fetcher(value, controller.signal)
        if (current) data.value = result
      } catch (cause) {
        if (current) {
          // 重试会先清空错误。身份或资源已失效时，不能让上一轮的数据重新出现。
          if (accessLost(cause)) data.value = undefined
          error.value = errorText(cause)
        }
      } finally {
        window.clearTimeout(timer)
        if (current) {
          pending.value = false
          reloading.value = false
        }
      }
    },
    { immediate: true },
  )
  return {
    data,
    pending,
    reloading,
    error,
    reload: () => {
      nextSilent = false
      refresh.value++
    },
    reloadSilent: () => {
      nextSilent = true
      refresh.value++
    },
  }
}
