import { defineStore } from 'pinia'
import { shallowRef } from 'vue'
import { accessLost, api, checked } from '../api'
import type { ProjectPreview } from '../api'

interface CacheEntry {
  data: ProjectPreview
  fetchedAt: number
}

const DEFAULT_PREFETCH_TTL = 15_000

/** 项目预览快照缓存（SWR）：切回页签立即可见上次结果，后台静默刷新，退出登录清空。 */
export const useProjectPreviewStore = defineStore('projectPreview', () => {
  const entries = shallowRef<Record<string, CacheEntry>>({})
  const inflight = new Map<string, Promise<void>>()

  function get(pid: string): ProjectPreview | undefined {
    return entries.value[pid]?.data
  }

  function set(pid: string, data: ProjectPreview) {
    inflight.delete(pid)
    entries.value = {
      ...entries.value,
      [pid]: { data, fetchedAt: Date.now() },
    }
  }

  function invalidate(pid: string) {
    inflight.delete(pid)
    const remaining = { ...entries.value }
    delete remaining[pid]
    entries.value = remaining
  }

  function prefetch(pid: string, maxAgeMs = DEFAULT_PREFETCH_TTL): Promise<void> {
    if (!pid) return Promise.resolve()
    const cached = entries.value[pid]
    if (cached && Date.now() - cached.fetchedAt < maxAgeMs) return Promise.resolve()
    const existing = inflight.get(pid)
    if (existing) return existing
    const task = checked(
      api.GET('/api/projects/{pid}/preview', {
        params: { path: { pid }, query: { include_progress: true } },
        signal: AbortSignal.timeout(15_000),
      }),
    )
      .then((data) => {
        if (inflight.get(pid) === task) set(pid, data)
      })
      .catch((cause) => {
        if (inflight.get(pid) === task && accessLost(cause)) invalidate(pid)
      })
      .finally(() => {
        if (inflight.get(pid) === task) inflight.delete(pid)
      })
    inflight.set(pid, task)
    return task
  }

  function clear() {
    entries.value = {}
    inflight.clear()
  }

  return { get, set, prefetch, invalidate, clear }
})
