import { defineStore } from 'pinia'
import { shallowRef } from 'vue'
import { api, checked, errorText } from '../api'
import type { AgentSettings } from '../api'

const PREFETCH_COOLDOWN_MS = 15_000

interface InflightRequest {
  id: number
  refresh: boolean
  promise: Promise<AgentSettings | undefined>
}

export const useAgents = defineStore('agents', () => {
  const data = shallowRef<AgentSettings>()
  const loading = shallowRef(false)
  const refreshing = shallowRef(false)
  const error = shallowRef('')
  const fetchedAt = shallowRef(0)
  const refreshedAt = shallowRef(0)
  let requestId = 0
  let inflight: InflightRequest | undefined

  function clear() {
    requestId++
    inflight = undefined
    data.value = undefined
    loading.value = false
    refreshing.value = false
    error.value = ''
    fetchedAt.value = 0
    refreshedAt.value = 0
  }

  function apply(settings: AgentSettings) {
    data.value = settings
    fetchedAt.value = Date.now()
    error.value = ''
  }

  function load({
    refresh = false,
    background = false,
  }: {
    refresh?: boolean
    background?: boolean
  } = {}): Promise<AgentSettings | undefined> {
    if (inflight && (!refresh || inflight.refresh)) {
      return inflight.promise
    }
    const id = ++requestId
    const hasData = Boolean(data.value)
    if (hasData) {
      refreshing.value = true
      if (!background) error.value = ''
    } else if (!background) {
      loading.value = true
      error.value = ''
    } else {
      refreshing.value = true
    }

    const promise = (async () => {
      try {
        const result = await checked(
          api.GET('/api/agents', {
            params: { query: { refresh: refresh ? 1 : 0 } },
            signal: AbortSignal.timeout(25_000),
          }),
        )
        if (id !== requestId) return undefined
        const now = Date.now()
        data.value = result
        fetchedAt.value = now
        if (refresh) refreshedAt.value = now
        error.value = ''
        return result
      } catch (cause) {
        if (id === requestId && !background) {
          error.value = errorText(cause)
        }
        return undefined
      } finally {
        if (id === requestId) {
          loading.value = false
          refreshing.value = false
        }
        if (inflight?.id === id) {
          inflight = undefined
        }
      }
    })()

    inflight = { id, refresh, promise }
    return promise
  }

  function prefetch(): Promise<AgentSettings | undefined> {
    if (inflight?.refresh) return inflight.promise
    if (refreshedAt.value && Date.now() - refreshedAt.value < PREFETCH_COOLDOWN_MS) {
      return Promise.resolve(data.value)
    }
    return load({ refresh: true, background: true })
  }

  return {
    data,
    loading,
    refreshing,
    error,
    fetchedAt,
    refreshedAt,
    load,
    prefetch,
    apply,
    clear,
  }
})
