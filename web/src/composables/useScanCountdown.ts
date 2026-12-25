import { computed, shallowRef, watch } from 'vue'
import { api, checked } from '../api'
import { useQuery } from './useQuery'
import { useVisibleRefresh } from './useVisibleRefresh'

interface ScanState {
  due: number
  offset: number
  running: boolean
}

export function useScanCountdown() {
  const now = shallowRef(Date.now())
  const zeroSince = shallowRef<number | null>(null)
  const schedule = useQuery<null, ScanState | null>(null, async (_, signal) => {
    try {
      const { next_scan_at, server_time, running } = await checked(
        api.GET('/api/scan-schedule', { cache: 'no-store', signal }),
      )
      const due = Date.parse(next_scan_at)
      if (!Number.isFinite(due)) return null
      const serverMs = Date.parse(server_time)
      const offset = Number.isFinite(serverMs) ? serverMs - Date.now() : 0
      return { due, offset, running: Boolean(running) }
    } catch {
      return null
    }
  })
  const remaining = computed(() => {
    const state = schedule.data.value
    if (state === undefined) return undefined
    if (state === null) return null
    return Math.max(0, Math.ceil((state.due - (now.value + state.offset)) / 1000))
  })
  const running = computed(() => Boolean(schedule.data.value?.running))

  function reload() {
    if (!schedule.pending.value) schedule.reload()
  }

  useVisibleRefresh(1000, () => {
    now.value = Date.now()
  })
  const pollInterval = computed(() => {
    if (remaining.value !== 0) return 60_000
    const since = zeroSince.value
    return since !== null && now.value - since < 30_000 ? 3_000 : 15_000
  })
  useVisibleRefresh(pollInterval, reload)
  watch(
    remaining,
    (seconds, previous) => {
      if (seconds === 0) {
        if (zeroSince.value === null) zeroSince.value = now.value
        if (previous && document.visibilityState === 'visible') reload()
      } else {
        zeroSince.value = null
      }
    },
    { immediate: true },
  )

  return { remaining, running }
}
