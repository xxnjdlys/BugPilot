import { ApiError, api, checked, responseError, sessionEvents } from './api'
import type { ApkUpload, IpaUpload } from './api'

export const IMAGE_LIMIT = 8
export const IMAGE_BYTES = 10 * 1024 * 1024
export const IMAGE_PIXELS = 24_000_000
export const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp']
const IMAGE_EXTENSION_TYPES: Record<string, string> = {
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
}
export const CLIENT_NORMALIZE_BYTES = 2 * 1024 * 1024
export const CLIENT_NORMALIZE_MAX_SIDE = 2560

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

/** 某些桌面环境拖入图片（如 .webp）时 File.type 可能为空或通用二进制，按扩展名兜底推断 MIME。 */
export function effectiveImageType(file: File): string {
  const declared = file.type.trim().toLowerCase()
  if (declared === 'image/jpg') return 'image/jpeg'
  if (declared && declared !== 'application/octet-stream') return declared
  const match = /\.[a-z0-9]+$/i.exec(file.name.trim())
  return match ? (IMAGE_EXTENSION_TYPES[match[0].toLowerCase()] ?? '') : ''
}

export function fileError(file: File) {
  if (!IMAGE_TYPES.includes(effectiveImageType(file))) return '只支持 PNG、JPEG 或 WebP 图片。'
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

/**
 * 浏览器端对超大剪贴板无损截图（>2 MiB，如 4K/5K Retina 全屏截图）预归一化至 <=2560px，
 * 保留人工查看的 2.5K 高清分辨率，同时避免超出 10 MiB 上限并加速多图连续粘贴上传。
 */
export async function normalizeImageForUpload(file: File): Promise<File> {
  const mediaType = effectiveImageType(file)
  if (!IMAGE_TYPES.includes(mediaType) || typeof document === 'undefined') {
    return file
  }
  const url = URL.createObjectURL(file)
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const element = new Image()
      element.onload = () => resolve(element)
      element.onerror = () => reject(new Error('decode-failed'))
      element.src = url
    })
    const origW = img.naturalWidth
    const origH = img.naturalHeight
    if (!origW || !origH) return file
    const overPixels = origW * origH > IMAGE_PIXELS
    if (!overPixels && file.size <= CLIENT_NORMALIZE_BYTES) return file
    const aspect = Math.max(origW, origH) / Math.max(1, Math.min(origW, origH))
    // 手机超长滚动截图放宽长边上限，保护短边文字可读性。
    const maxSide = aspect > 2.5 ? 4096 : CLIENT_NORMALIZE_MAX_SIDE
    const scale = Math.min(
      1,
      maxSide / Math.max(origW, origH),
      Math.sqrt(12_000_000 / (origW * origH)),
    )
    const targetW = Math.max(1, Math.round(origW * scale))
    const targetH = Math.max(1, Math.round(origH * scale))
    const canvas = document.createElement('canvas')
    canvas.width = targetW
    canvas.height = targetH
    const ctx = canvas.getContext('2d')
    if (!ctx) return file
    ctx.drawImage(img, 0, 0, targetW, targetH)
    const preferred = mediaType === 'image/png' ? 'image/webp' : mediaType
    let blob = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob((result) => resolve(result), preferred, 0.9),
    )
    // Safari 对 image/webp 编码可能静默回退 PNG；若体积反而变大则改用 JPEG 兜底。
    if (
      preferred === 'image/webp' &&
      (!blob || (blob.type !== 'image/webp' && blob.size >= file.size))
    ) {
      const jpeg = await new Promise<Blob | null>((resolve) =>
        canvas.toBlob((result) => resolve(result), 'image/jpeg', 0.9),
      )
      if (jpeg && (!blob || jpeg.size < blob.size)) blob = jpeg
    }
    if (!blob || (!overPixels && blob.size >= file.size)) return file
    const ext = blob.type === 'image/webp' ? '.webp' : blob.type === 'image/jpeg' ? '.jpg' : '.png'
    const baseName = file.name.replace(/\.(png|jpe?g|webp)$/i, '') || 'screenshot'
    return new File([blob], `${baseName}${ext}`, {
      type: blob.type || preferred,
      lastModified: file.lastModified,
    })
  } catch {
    return file
  } finally {
    URL.revokeObjectURL(url)
  }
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
