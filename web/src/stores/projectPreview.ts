import { defineStore } from 'pinia'
import { shallowRef } from 'vue'
import { api, checked } from '../api'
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
    entries.value = {
      ...entries.value,
      [pid]: { data, fetchedAt: Date.now() },
    }
  }

  function prefetch(pid: string, maxAgeMs = DEFAULT_PREFETCH_TTL): Promise<void> {
    if (!pid) return Promise.resolve()
    const cached = entries.value[pid]
    if (cached && Date.now() - cached.fetchedAt < maxAgeMs) return Promise.resolve()
    const existing = inflight.get(pid)
    if (existing) return existing
    const task = checked(
      api.GET('/api/projects/{pid}/preview', {
        params: { path: { pid } },
        signal: AbortSignal.timeout(15_000),
      }),
    )
      .then((data) => {
        set(pid, data)
      })
      .catch(() => {
        // 预取失败不影响进入页签后的正式加载与错误提示。
      })
      .finally(() => {
        inflight.delete(pid)
      })
    inflight.set(pid, task)
    return task
  }

  function clear() {
    entries.value = {}
    inflight.clear()
  }

  return { get, set, prefetch, clear }
})
