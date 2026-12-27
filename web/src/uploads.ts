import { ApiError, api, checked, responseError, sessionEvents } from './api'
import type { ApkUpload, IpaUpload } from './api'

export const IMAGE_LIMIT = 8
export const IMAGE_BYTES = 10 * 1024 * 1024
export const IMAGE_PIXELS = 24_000_000
export const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp']

/** 安装包的选择器只认 .apk / .ipa。 */
export const APK_TYPES = '.apk,application/vnd.android.package-archive'
export const IPA_TYPES = '.ipa,application/octet-stream'
export const APK_BYTES = 512 * 1024 * 1024
export const IPA_BYTES = 512 * 1024 * 1024
// 外网入口转发时会缓冲整个请求，只收 100 MiB；两处上限在 413 时一并说明。
export const APK_OVERSIZE = '安装包过大：外网入口最多 100 MB，局域网内最多 512 MiB'
export const IPA_OVERSIZE = APK_OVERSIZE

export function apkFileError(file: File) {
  if (!file.size) return '安装包不可为空。'
  if (file.size > APK_BYTES) return APK_OVERSIZE
  return ''
}

export function ipaFileError(file: File) {
  if (!file.size) return '安装包不可为空。'
  if (file.size > IPA_BYTES) return IPA_OVERSIZE
  return ''
}

export function fileError(file: File) {
  if (!IMAGE_TYPES.includes(file.type)) return '只支持 PNG、JPEG 或 WebP 图片。'
  if (!file.size || file.size > IMAGE_BYTES) return '图片不可为空，且每张不得超过 10 MiB。'
  return ''
}

export function validateDimensions(url: string): Promise<string> {
  return new Promise((resolve) => {
    const img = new Image()
    img.onload = () =>
      resolve(
        img.naturalWidth * img.naturalHeight > IMAGE_PIXELS ? '图片不得超过 2400 万像素。' : '',
      )
    img.onerror = () => resolve('无法读取图片，请重新导出后再试。')
    img.src = url
  })
}

export function uploadAttachment(pid: string, number: number, file: File) {
  return checked(
    api.POST('/api/projects/{pid}/bugs/{number}/attachments', {
      params: { path: { pid, number } },
      body: { file },
      bodySerializer: ({ file: entry }) => {
        const data = new FormData()
        data.append('file', entry)
        return data
      },
      signal: AbortSignal.timeout(40_000),
    }),
  )
}

/** 上传一份待随发布复测附上的安装包：请求体是文件原始字节，不是 multipart。用 XMLHttpRequest 是为了拿到上传进度。 */
export function uploadApk(
  pid: string,
  file: File,
  onProgress: (percent: number) => void,
  signal?: AbortSignal,
): Promise<ApkUpload> {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest()
    signal?.addEventListener('abort', () => request.abort(), { once: true })
    request.open('POST', `/api/projects/${encodeURIComponent(pid)}/apk`)
    request.responseType = 'json'
    request.setRequestHeader('Content-Type', 'application/octet-stream')
    request.upload.addEventListener('progress', (event) => {
      if (event.lengthComputable) onProgress(Math.round((event.loaded / event.total) * 100))
    })
    request.addEventListener('load', () => {
      // 与其余请求一致：会话过期时提示重新登录。
      if (request.status === 401) sessionEvents.dispatchEvent(new Event('expired'))
      const data: unknown = request.response
      if (request.status === 200 && data && typeof data === 'object' && 'token' in data) {
        resolve(data as ApkUpload)
        return
      }
      reject(
        request.status === 413
          ? new ApiError(413, APK_OVERSIZE)
          : responseError(request.status, data),
      )
    })
    request.addEventListener('error', () => reject(new TypeError('Network request failed')))
    request.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
    request.send(file)
  })
}

/** 丢弃一份不随发布附上的暂存安装包；已经不在时服务端返回 removed=false。 */
export function forgetApk(pid: string, token: string) {
  return checked(
    api.DELETE('/api/projects/{pid}/apk/{token}', {
      params: { path: { pid, token } },
      signal: AbortSignal.timeout(25_000),
    }),
  )
}

/** 上传一份待随发布复测附上的 iOS 安装包（.ipa 原始字节，支持进度回调）。 */
export function uploadIpa(
  pid: string,
  file: File,
  onProgress: (percent: number) => void,
  signal?: AbortSignal,
): Promise<IpaUpload> {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest()
    signal?.addEventListener('abort', () => request.abort(), { once: true })
    request.open('POST', `/api/projects/${encodeURIComponent(pid)}/ipa`)
    request.responseType = 'json'
    request.setRequestHeader('Content-Type', 'application/octet-stream')
    request.upload.addEventListener('progress', (event) => {
      if (event.lengthComputable) onProgress(Math.round((event.loaded / event.total) * 100))
    })
    request.addEventListener('load', () => {
      if (request.status === 401) sessionEvents.dispatchEvent(new Event('expired'))
      const data: unknown = request.response
      if (request.status === 200 && data && typeof data === 'object' && 'token' in data) {
        resolve(data as IpaUpload)
        return
      }
      reject(
        request.status === 413
          ? new ApiError(413, IPA_OVERSIZE)
          : responseError(request.status, data),
      )
    })
    request.addEventListener('error', () => reject(new TypeError('Network request failed')))
    request.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
    request.send(file)
  })
}

/** 丢弃一份不随发布附上的暂存 iOS 安装包。 */
export function forgetIpa(pid: string, token: string) {
  return checked(
    api.DELETE('/api/projects/{pid}/ipa/{token}', {
      params: { path: { pid, token } },
      signal: AbortSignal.timeout(25_000),
    }),
  )
}
