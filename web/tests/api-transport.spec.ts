// @vitest-environment node
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api, checked, sessionEvents } from '../src/api'
import { uploadAttachment } from '../src/uploads'

const { transport } = vi.hoisted(() => {
  const transport = vi.fn<(request: Request) => Promise<Response>>()
  vi.stubGlobal('window', { location: { origin: 'https://bugpilot.local:8443' } })
  vi.stubGlobal('fetch', transport)
  return { transport }
})

beforeEach(() => transport.mockReset())

describe('OpenAPI 请求传输', () => {
  it('同源发送邀请码 JSON，不把邀请码写到 URL', async () => {
    transport.mockResolvedValueOnce(Response.json({ id: 1, name: '成员', email: '', admin: false }))
    await expect(
      checked(api.POST('/api/login', { body: { code: 'private-code' } })),
    ).resolves.toMatchObject({ id: 1 })
    const request = transport.mock.calls[0]?.[0]
    expect(request?.url).toBe('https://bugpilot.local:8443/api/login')
    expect(request?.credentials).toBe('same-origin')
    expect(await request?.json()).toEqual({ code: 'private-code' })
  })

  it('以 multipart 单独发送一张截图，标记图片边界', async () => {
    transport.mockResolvedValueOnce(Response.json({ id: 18 }))
    const file = new File(['image bytes'], 'screen.png', { type: 'image/png' })
    await expect(uploadAttachment('client', 12, file)).resolves.toEqual({ id: 18 })
    const request = transport.mock.calls[0]?.[0]
    expect(request?.url).toBe('https://bugpilot.local:8443/api/projects/client/bugs/12/attachments')
    expect(request?.headers.get('content-type')).toMatch(/^multipart\/form-data; boundary=/)
    const form = await request?.formData()
    const uploaded = form?.get('file')
    expect(uploaded).toBeInstanceOf(File)
    expect(uploaded instanceof File && uploaded.name).toBe('screen.png')
    expect(uploaded instanceof File && (await uploaded.text())).toBe('image bytes')
    expect(Array.from(form?.keys() ?? [])).toEqual(['file'])
  })

  it('会话过期时广播并保留服务端错误，登录失败不触发过期广播', async () => {
    const expire = vi.fn()
    sessionEvents.addEventListener('expired', expire)
    try {
      transport.mockResolvedValueOnce(Response.json({ detail: '请登录' }, { status: 401 }))
      await expect(checked(api.GET('/api/projects'))).rejects.toMatchObject({
        status: 401,
        message: '请登录',
      })
      expect(expire).toHaveBeenCalledTimes(1)
      transport.mockResolvedValueOnce(Response.json({ detail: '邀请码不正确' }, { status: 401 }))
      await expect(
        checked(api.POST('/api/login', { body: { code: 'bad' } })),
      ).rejects.toMatchObject({ status: 401, message: '邀请码不正确' })
      expect(expire).toHaveBeenCalledTimes(1)
    } finally {
      sessionEvents.removeEventListener('expired', expire)
    }
  })
})
