import { shallowRef } from 'vue'
import { errorText } from '../api'

export function useMutation() {
  const pending = shallowRef(false)
  const error = shallowRef('')

  async function run(job: () => Promise<void>) {
    if (pending.value) return
    pending.value = true
    error.value = ''
    try {
      await job()
    } catch (cause) {
      error.value = errorText(cause)
    } finally {
      pending.value = false
    }
  }

  return { pending, error, run }
}
