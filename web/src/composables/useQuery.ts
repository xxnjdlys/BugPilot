import { readonly, shallowRef, toValue, watch } from 'vue'
import type { MaybeRefOrGetter } from 'vue'
import { accessLost, errorText } from '../api'

export interface UseQueryOptions<K> {
  /** 切换查询键时是否保留上一轮数据，避免分页或筛选切换时界面塌缩跳动。 */
  keepPreviousData?: boolean | ((nextKey: K, previousKey: K) => boolean)
}

export function useQuery<K, T>(
  key: MaybeRefOrGetter<K>,
  fetcher: (key: K, signal: AbortSignal) => Promise<T>,
  options?: UseQueryOptions<K>,
) {
  const data = shallowRef<T>()
  const pending = shallowRef(true)
  // 仅在首次加载、切换查询键或手动 reload() 时为 true；后台静默轮询保持 false，避免刷新按钮闪烁。
  const reloading = shallowRef(true)
  // 切换查询键并暂留上一轮数据时为 true，新数据到达或请求报错后归零。
  const stale = shallowRef(false)
  const error = shallowRef('')
  const refresh = shallowRef(0)
  let nextSilent = false
  let hasLoadedKey = false
  let loadedKey: K

  function shouldKeepPrevious(nextKey: K, previousKey: K): boolean {
    const policy = options?.keepPreviousData
    if (!policy) return false
    return typeof policy === 'function' ? policy(nextKey, previousKey) : policy
  }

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
      if (keyChanged) {
        const keep =
          data.value !== undefined && hasLoadedKey && shouldKeepPrevious(value, loadedKey)
        if (keep) {
          stale.value = !Object.is(value, loadedKey)
        } else {
          data.value = undefined
          hasLoadedKey = false
          stale.value = false
        }
      }
      pending.value = true
      reloading.value = !silent
      error.value = ''
      try {
        const result = await fetcher(value, controller.signal)
        if (current) {
          data.value = result
          loadedKey = value
          hasLoadedKey = result !== undefined
          stale.value = false
        }
      } catch (cause) {
        if (current) {
          // 重试会先清空错误。身份或资源已失效，或当前仅持有上一查询键的过渡数据时，不能让旧数据重新出现。
          if (accessLost(cause) || stale.value) {
            data.value = undefined
            hasLoadedKey = false
            stale.value = false
          }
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
    stale: readonly(stale),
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
