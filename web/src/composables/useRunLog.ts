import { shallowRef, toValue } from 'vue'
import type { MaybeRefOrGetter } from 'vue'
import { accessLost, api, checked, errorText } from '../api'

/** 一次构建的脱敏日志：展开或打开弹窗时才请求，`text` 为空表示执行器还没写。 */
export function useRunLog(pid: MaybeRefOrGetter<string>) {
  const runId = shallowRef<number | null>(null)
  const text = shallowRef<string | null>(null)
  const pending = shallowRef(false)
  const error = shallowRef('')
  let seq = 0

  function clear() {
    seq++
    runId.value = null
    text.value = null
    pending.value = false
    error.value = ''
  }

  async function load(id: number) {
    // 同一次运行再次查看时保留旧内容；换了运行就先清空，不把别的运行的日志留在页面上。
    if (runId.value !== id) text.value = null
    runId.value = id
    const current = ++seq
    pending.value = true
    error.value = ''
    try {
      const data = await checked(
        api.GET('/api/projects/{pid}/runs/{run_id}/log', {
          params: { path: { pid: toValue(pid), run_id: id } },
          signal: AbortSignal.timeout(25_000),
        }),
      )
      if (seq === current && runId.value === id) text.value = data.text ?? ''
    } catch (cause) {
      if (seq === current && runId.value === id) {
        if (accessLost(cause)) text.value = null
        error.value = errorText(cause)
      }
    } finally {
      if (seq === current && runId.value === id) pending.value = false
    }
  }

  return { runId, text, pending, error, load, clear }
}
