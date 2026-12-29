import { computed, shallowRef, watch } from 'vue'
import type { WatchSource } from 'vue'

/** 只记经过的游标，返回上一页也由服务端按当前权限重新读取。 */
export function useCursor<T extends string | number>(key: WatchSource) {
  const history = shallowRef<T[]>([])
  const cursor = computed(() => history.value.at(-1))
  const page = computed(() => history.value.length + 1)
  function first() {
    history.value = []
  }
  watch(key, first, { flush: 'sync' })
  function previous() {
    history.value = history.value.slice(0, -1)
  }
  function next(value: T | null | undefined) {
    if (value) history.value = [...history.value, value]
  }
  return { cursor, page, first, previous, next }
}
