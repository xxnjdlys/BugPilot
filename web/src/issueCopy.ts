import type { Bug, BugEvent } from './api'
import { attachmentUrl } from './api'
import { copyText, priorityLabels } from './presentation'

export type CopyOutcome = 'rich' | 'plain' | 'failed'

function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (char) => {
    const entities: Record<string, string> = {
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }
    return entities[char] ?? char
  })
}

async function imageDataUrl(id: number): Promise<string | null> {
  try {
    const response = await fetch(attachmentUrl(id), { credentials: 'same-origin' })
    if (!response.ok) return null
    const blob = await response.blob()
    if (!blob.type.startsWith('image/')) return null
    return await new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () => resolve(String(reader.result))
      reader.onerror = () => reject(reader.error)
      reader.readAsDataURL(blob)
    })
  } catch {
    return null
  }
}

/** Copy one issue as rich text with inline screenshots; fall back to plain text. */
export async function copyIssueDetail(bug: Bug, events: BugEvent[]): Promise<CopyOutcome> {
  const ids = events.flatMap((event) => (event.attachment_id != null ? [event.attachment_id] : []))
  const text = `描述：${bug.description}\n优先级：P${bug.priority} · ${priorityLabels[bug.priority]}`
  if (ids.length && typeof ClipboardItem !== 'undefined' && navigator.clipboard?.write) {
    const images = (await Promise.all(ids.map(imageDataUrl))).filter(
      (image): image is string => image !== null,
    )
    if (images.length) {
      const html = [
        ...text.split('\n').map((line) => `<p>${escapeHtml(line) || '<br>'}</p>`),
        ...images.map((image) => `<p><img src="${image}"></p>`),
      ].join('')
      try {
        await navigator.clipboard.write([
          new ClipboardItem({
            'text/plain': new Blob([text], { type: 'text/plain' }),
            'text/html': new Blob([html], { type: 'text/html' }),
          }),
        ])
        return 'rich'
      } catch {
        // Permission or format rejected: still deliver the text below.
      }
    }
  }
  return (await copyText(text)) ? 'plain' : 'failed'
}
