import { accessLost, type InstallLink, type InstallLinkRequest } from './api'

export function safePackageDownloadUrl(url?: string): string {
  if (!url) return ''
  try {
    const parsed = new URL(url, window.location.origin)
    return parsed.origin === window.location.origin && parsed.pathname.startsWith('/api/projects/')
      ? `${parsed.pathname}${parsed.search}`
      : ''
  } catch {
    return ''
  }
}

/**
 * 签发 30 分钟局域网免登直装二维码与链接。
 * 独立使用同源 fetch，避免组件挂载自动预热时干扰针对业务动作（transition / ota-token）的 api.POST 桩。
 */
export async function requestInstallLink(
  pid: string,
  runId: number,
  body: InstallLinkRequest,
  signal?: AbortSignal,
): Promise<InstallLink | 'inaccessible' | null> {
  if (typeof fetch !== 'function') return null
  const url = `/api/projects/${encodeURIComponent(pid)}/runs/${encodeURIComponent(String(runId))}/install-link`
  try {
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: signal ?? null,
    })
    if (!response.ok) return accessLost(response) ? 'inaccessible' : null
    const data: unknown = await response.json()
    if (
      !data ||
      typeof data !== 'object' ||
      typeof (data as InstallLink).install_url !== 'string' ||
      typeof (data as InstallLink).qr_data_url !== 'string'
    ) {
      return null
    }
    return data as InstallLink
  } catch {
    return null
  }
}
