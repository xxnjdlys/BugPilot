import { shallowRef, toValue, watch } from 'vue'
import type { MaybeRefOrGetter } from 'vue'
import { errorText } from '../api'

export function useQuery<K, T>(
  key: MaybeRefOrGetter<K>,
  fetcher: (key: K, signal: AbortSignal) => Promise<T>,
) {
  const data = shallowRef<T>()
  const pending = shallowRef(true)
  const error = shallowRef('')
  const refresh = shallowRef(0)
  watch(
    [() => toValue(key), refresh],
    async ([value], old, cleanup) => {
      const controller = new AbortController()
      const timer = window.setTimeout(() => controller.abort(), 25_000)
      let current = true
      cleanup(() => {
        current = false
        controller.abort()
        window.clearTimeout(timer)
      })
      if (!old || value !== old[0]) data.value = undefined
      pending.value = true
      error.value = ''
      try {
        const result = await fetcher(value, controller.signal)
        if (current) data.value = result
      } catch (cause) {
        if (current) error.value = errorText(cause)
      } finally {
        window.clearTimeout(timer)
        if (current) pending.value = false
      }
    },
    { immediate: true },
  )
  return { data, pending, error, reload: () => refresh.value++ }
}
