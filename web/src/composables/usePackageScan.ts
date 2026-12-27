import { inject, toValue, watch } from 'vue'
import type { MaybeRefOrGetter } from 'vue'
import { routerKey, useRoute } from 'vue-router'
import type { BuildPreview } from '../api'
import { safePackageDownloadUrl } from '../installLink'

/** 登录后在原扫码地址继续：APK 自动下载，IPA 显示无线安装入口。 */
export function usePackageScan<T extends BuildPreview>(
  scope: MaybeRefOrGetter<string | number>,
  platforms: () => T[] | undefined,
  onMatch: (entry: T) => void,
) {
  const router = inject(routerKey, null)
  const route = useRoute()
  for (const [key, platform] of [
    ['apk', 'android'],
    ['ipa', 'ios'],
  ] as const) {
    let handled = false
    watch(
      () => toValue(scope),
      () => (handled = false),
      { flush: 'sync' },
    )
    watch(
      [() => route.query?.[key], platforms],
      ([value, entries]) => {
        if (typeof value !== 'string' || !/^\d+$/.test(value)) {
          handled = false
          return
        }
        if (handled) return
        const entry = entries?.find(
          (item) =>
            item.platform === platform && item.status === 'ready' && item.run_id === Number(value),
        )
        if (!entry) return
        if (key === 'apk') {
          const url = safePackageDownloadUrl(entry.android?.download_url)
          if (!url) return
          const anchor = document.createElement('a')
          anchor.href = url
          anchor.download = ''
          document.body.append(anchor)
          anchor.click()
          anchor.remove()
        }
        handled = true
        onMatch(entry)
        void router?.replace({ query: { ...route.query, [key]: undefined } })
      },
      { immediate: true },
    )
  }
}
