import { afterEach, describe, expect, it, vi } from 'vitest'
import type { BugEvent } from '../src/api'
import { copyIssueDetail } from '../src/issueCopy'
import { bug } from './fixtures'

const expectedText = '描述：页面未更新\n优先级：P2 · 普通'

function screenshot(id: number): BugEvent {
  return {
    id,
    actor: '提报者',
    attachment_id: id,
    created_at: '2026-01-10T04:00:00Z',
    kind: 'attachment',
    text: '',
  }
}

function pngResponse() {
  // jsdom's FileReader only accepts its own Blob, not the undici Blob from Response.
  return {
    ok: true,
    blob: () =>
      Promise.resolve(new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' })),
  }
}

interface ItemRecord {
  items: Record<string, Blob>
}

function stubClipboard(write?: ReturnType<typeof vi.fn>) {
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText, write } })
  vi.stubGlobal(
    'ClipboardItem',
    class {
      items: Record<string, Blob>
      constructor(items: Record<string, Blob>) {
        this.items = items
      }
    },
  )
  return writeText
}

function blobText(blob: Blob): Promise<string> {
  // jsdom Blob has no .text(); read it back through FileReader like the app does.
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(blob)
  })
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('复制问题详情', () => {
  it('无截图时只复制描述和优先级，即使其他属性已填写', async () => {
    const writeText = stubClipboard()
    const full = {
      ...bug,
      steps: '打开页面',
      expected: '应当刷新',
      module: '详情页',
      version: '1.2.0',
      device: '桌面浏览器',
    }
    const outcome = await copyIssueDetail(full, [])
    expect(outcome).toBe('plain')
    expect(writeText.mock.calls).toEqual([[expectedText]])
  })

  it('有截图时写入图文剪贴板：HTML 内嵌成功获取的图片，失败的跳过', async () => {
    const write = vi.fn().mockResolvedValue(undefined)
    const writeText = stubClipboard(write)
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => Promise.resolve(url.endsWith('/7') ? pngResponse() : { ok: false })),
    )
    const outcome = await copyIssueDetail(bug, [screenshot(7), screenshot(8)])
    expect(outcome).toBe('rich')
    expect(writeText).not.toHaveBeenCalled()
    const item = write.mock.calls[0]?.[0][0] as ItemRecord
    const html = await blobText(item.items['text/html'] as Blob)
    expect(html).toBe(
      '<p>描述：页面未更新</p><p>优先级：P2 · 普通</p><p><img src="data:image/png;base64,iVBORw=="></p>',
    )
    expect(await blobText(item.items['text/plain'] as Blob)).toBe(expectedText)
  })

  it('详情文字经 HTML 转义，不会注入标签', async () => {
    const write = vi.fn().mockResolvedValue(undefined)
    stubClipboard(write)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(pngResponse()))
    const hostile = { ...bug, description: '<img src=x onerror=alert(1)>' }
    await copyIssueDetail(hostile, [screenshot(7)])
    const item = write.mock.calls[0]?.[0][0] as ItemRecord
    const html = await blobText(item.items['text/html'] as Blob)
    expect(html).toContain('&lt;img src=x onerror=alert(1)&gt;')
    expect(html).not.toContain('<img src=x')
  })

  it('图文写入被拒绝时回退纯文本', async () => {
    const write = vi.fn().mockRejectedValue(new Error('denied'))
    const writeText = stubClipboard(write)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(pngResponse()))
    const outcome = await copyIssueDetail(bug, [screenshot(7)])
    expect(outcome).toBe('plain')
    expect(writeText.mock.calls).toEqual([[expectedText]])
  })

  it('浏览器不支持图文写入时直接复制文字', async () => {
    const writeText = stubClipboard(undefined)
    vi.stubGlobal('fetch', vi.fn())
    const outcome = await copyIssueDetail(bug, [screenshot(7)])
    expect(outcome).toBe('plain')
    expect(writeText.mock.calls).toEqual([[expectedText]])
    expect(fetch).not.toHaveBeenCalled()
  })

  it('剪贴板完全不可用时返回失败', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('denied'))
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    const outcome = await copyIssueDetail(bug, [])
    expect(outcome).toBe('failed')
  })
})
