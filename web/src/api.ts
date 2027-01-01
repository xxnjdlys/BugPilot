import createClient from 'openapi-fetch'
import type { components, paths } from './schema'

export type User = components['schemas']['User']
export type Project = components['schemas']['Project']
export type Repo = components['schemas']['Repo']
export type Bug = components['schemas']['Bug']
export type BugListItem = components['schemas']['BugListItem']
export type PreviewHint = components['schemas']['PreviewHint']
export type BugEvent = components['schemas']['Event']
export type Run = components['schemas']['Run']
export type Submission = components['schemas']['Submission']
export type DescriptionDraft = components['schemas']['DescriptionDraft']
export type Settings = components['schemas']['Settings']
export type AgentSettings = components['schemas']['AgentSettings']
export type AgentOption = components['schemas']['AgentOption']
export type AgentUpdate = components['schemas']['AgentUpdate']
export type ThinkingLevel = NonNullable<AgentSettings['thinking_level']>
export type Transition = components['schemas']['Transition']
export type MergeConflict = components['schemas']['MergeConflict']
export type RepairRisk = components['schemas']['RepairRisk']
export type Preview = components['schemas']['Preview']
export type BuildPreview = components['schemas']['BuildPreview']
export type ProjectPreview = components['schemas']['ProjectPreview']
export type ProjectBuildPreview = components['schemas']['ProjectBuildPreview']
export type ProjectPreviewAction = components['schemas']['ProjectPreviewAction']
export type AndroidPreview = components['schemas']['AndroidPreview']
export type ApkUpload = components['schemas']['ApkUpload']
export type IosPreview = components['schemas']['IosPreview']
export type IosProject = components['schemas']['IosProject']
export type IpaUpload = components['schemas']['IpaUpload']
export type IpaOtaLink = components['schemas']['IpaOtaLink']
export type InstallLink = components['schemas']['InstallLink']
export type InstallLinkRequest = components['schemas']['InstallLinkRequest']
export type LanCertInfo = components['schemas']['LanCertInfo']
export type AgentPluginInfo = components['schemas']['AgentPluginInfo']
export type IosExportMethod = NonNullable<IosPreview['export_method']>
export type WechatPreview = components['schemas']['WechatPreview']
export type WechatProject = components['schemas']['WechatProject']
export type WechatTarget = NonNullable<Transition['target']>
export type NotifyStatus = components['schemas']['NotifyStatus']
export type NotifyEventOption = components['schemas']['NotifyEventOption']
export type WecomUser = components['schemas']['WecomUser']
export type WecomSession = components['schemas']['WecomSession']
export type MeWecomStatus = components['schemas']['MeWecomStatus']
export type WecomBindStart = components['schemas']['WecomBindStart']
export type WecomBindPoll = components['schemas']['WecomBindPoll']
export type WecomBindResult = components['schemas']['WecomBindResult']
export type TeamMember = components['schemas']['TeamMember']

export const api = createClient<paths>({
  baseUrl: window.location.origin,
  credentials: 'same-origin',
})
export const sessionEvents = new EventTarget()

api.use({
  onResponse({ request, response }) {
    const endpoint = new URL(request.url).pathname
    if (response.status === 401 && endpoint !== '/api/login' && endpoint !== '/api/me') {
      sessionEvents.dispatchEvent(new Event('expired'))
    }
  },
})

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

/** 身份或资源已失效，此时不能继续展示上次请求的数据。 */
export function accessLost(cause: unknown) {
  return (
    (cause instanceof ApiError || cause instanceof Response) &&
    [401, 403, 404].includes(cause.status)
  )
}

function detailMessage(error: unknown) {
  if (!error || typeof error !== 'object' || !('detail' in error)) return ''
  if (typeof error.detail === 'string') return error.detail
  if (Array.isArray(error.detail)) return '提交内容不符合要求，请检查字段格式和字数。'
  return ''
}

/** 把失败的响应转成带状态码的错误：优先用服务端给的原因，没有时按状态码说明。 */
export function responseError(status: number, error: unknown): ApiError {
  const fallback =
    status === 403
      ? '你没有权限执行这项操作。'
      : status === 404
        ? '找不到这条记录，或者它已不可访问。'
        : status >= 500
          ? '服务暂时不可用，请稍后重试。'
          : '请求未完成，请检查输入后重试。'
  return new ApiError(status, detailMessage(error) || fallback)
}

export async function checked<T>(
  request: Promise<{ data?: T; error?: unknown; response: Response }>,
): Promise<T> {
  const { data, error, response } = await request
  if (!response.ok) throw responseError(response.status, error)
  if (data === undefined) throw new ApiError(response.status, '服务未返回预期的数据。')
  return data
}

export function errorText(error: unknown) {
  if (error instanceof ApiError) return error.message
  if (error instanceof Error && ['AbortError', 'TimeoutError'].includes(error.name))
    return '请求超时，请检查网络后重试。'
  return '无法连接 BugPilot，请检查网络后重试。'
}

export function attachmentUrl(id: number) {
  return `/api/attachments/${encodeURIComponent(id)}`
}
