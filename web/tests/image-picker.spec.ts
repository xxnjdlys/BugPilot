import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ImagePicker from '../src/components/ImagePicker.vue'
import IssueReply from '../src/components/IssueReply.vue'
import { effectiveImageType, fileError, IMAGE_BYTES } from '../src/uploads'

vi.mock('../src/uploads', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/uploads')>()),
  validateDimensions: vi.fn(() => Promise.resolve('')),
}))

afterEach(() => vi.unstubAllGlobals())

describe('截图选择', () => {
  it('接受粘贴截图，拦截超过张数上限，卸载时释放预览', async () => {
    const create = vi.fn(() => 'blob:preview')
    const revoke = vi.fn()
    class PreviewUrl extends URL {
      static createObjectURL = create
      static revokeObjectURL = revoke
    }
    vi.stubGlobal('URL', PreviewUrl)
    const view = mount(ImagePicker, { props: { modelValue: [], limit: 1, disabled: false } })
    const file = new File(['pixels'], 'screen.png', { type: 'image/png' })
    const clipboard = new Event('paste', { cancelable: true })
    Object.defineProperty(clipboard, 'clipboardData', { value: { files: [file, file] } })
    window.dispatchEvent(clipboard)
    await flushPromises()
    expect(clipboard.defaultPrevented).toBe(true)
    expect(view.emitted('update:modelValue')).toEqual([[[file]]])
    expect(view.get('[role=alert]').text()).toContain('最多可选择 1 张')
    expect(create).toHaveBeenCalledTimes(1)
    view.unmount()
    expect(revoke).toHaveBeenCalledWith('blob:preview')
  })
  it('拒绝不支持、空和超大图片', () => {
    expect(fileError(new File(['x'], 'screen.gif', { type: 'image/gif' }))).toContain('只支持')
    expect(fileError(new File([], 'screen.png', { type: 'image/png' }))).toContain('不可为空')
    expect(
      fileError(new File([new Uint8Array(IMAGE_BYTES + 1)], 'big.png', { type: 'image/png' })),
    ).toContain('10 MiB')
  })

  it('支持 clipboardData.items 多图连续粘贴并对匿名 image.png 自动编号', async () => {
    vi.stubGlobal(
      'URL',
      class extends URL {
        static createObjectURL = vi.fn(() => 'blob:item')
        static revokeObjectURL = vi.fn()
      },
    )
    const files: File[] = []
    const view = mount(ImagePicker, {
      props: {
        modelValue: files,
        'onUpdate:modelValue': (next: File[]) => {
          files.splice(0, files.length, ...next)
          void view.setProps({ modelValue: [...files] })
        },
        limit: 4,
        disabled: false,
      },
    })
    const first = new File(['a'], 'image.png', { type: 'image/png' })
    const second = new File(['b'], 'image.png', { type: 'image/png' })
    const pasteEvent = new Event('paste', { cancelable: true })
    Object.defineProperty(pasteEvent, 'clipboardData', {
      value: {
        files: [],
        items: [
          { kind: 'string', type: 'text/plain', getAsFile: () => null },
          { kind: 'file', type: 'image/png', getAsFile: () => first },
          { kind: 'file', type: 'image/png', getAsFile: () => second },
        ],
      },
    })
    window.dispatchEvent(pasteEvent)
    await flushPromises()
    expect(files.map((item) => item.name)).toEqual(['image.png', '粘贴截图-2.png'])
    view.unmount()
  })

  it('支持拖入单张与多张图片，拖过时高亮并防止内部子元素闪烁', async () => {
    let seq = 0
    vi.stubGlobal(
      'URL',
      class extends URL {
        static createObjectURL = vi.fn(() => `blob:drop-${++seq}`)
        static revokeObjectURL = vi.fn()
      },
    )
    const files: File[] = []
    const view = mount(ImagePicker, {
      props: {
        modelValue: files,
        'onUpdate:modelValue': (next: File[]) => {
          files.splice(0, files.length, ...next)
          void view.setProps({ modelValue: [...files] })
        },
        limit: 4,
        disabled: false,
      },
    })
    const zone = view.get('.picker')

    const enter = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(enter, 'dataTransfer', { value: { types: ['Files'] } })
    zone.element.dispatchEvent(enter)
    await flushPromises()
    expect(enter.defaultPrevented).toBe(true)
    expect(zone.classes()).toContain('drag')
    expect(zone.text()).toContain('松开即可添加')

    // 指针移向虚线框内部子元素时不应取消高亮。
    const innerLeave = new Event('dragleave', { bubbles: true })
    Object.defineProperty(innerLeave, 'relatedTarget', { value: view.get('.picker-top').element })
    zone.element.dispatchEvent(innerLeave)
    await flushPromises()
    expect(zone.classes()).toContain('drag')

    // 指针离开虚线框后取消高亮。
    const outerLeave = new Event('dragleave', { bubbles: true })
    Object.defineProperty(outerLeave, 'relatedTarget', { value: document.body })
    zone.element.dispatchEvent(outerLeave)
    await flushPromises()
    expect(zone.classes()).not.toContain('drag')

    // dragover 恢复高亮并声明复制光标。
    const overTransfer = { types: ['Files'], dropEffect: 'none' }
    const over = new Event('dragover', { bubbles: true, cancelable: true })
    Object.defineProperty(over, 'dataTransfer', { value: overTransfer })
    zone.element.dispatchEvent(over)
    await flushPromises()
    expect(over.defaultPrevented).toBe(true)
    expect(overTransfer.dropEffect).toBe('copy')
    expect(zone.classes()).toContain('drag')

    // 放下多张图片。
    const first = new File(['a'], 'drop-1.png', { type: 'image/png' })
    const second = new File(['b'], 'drop-2.webp', { type: 'image/webp' })
    const drop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(drop, 'dataTransfer', {
      value: { types: ['Files'], files: [first, second] },
    })
    zone.element.dispatchEvent(drop)
    await flushPromises()
    expect(drop.defaultPrevented).toBe(true)
    expect(zone.classes()).not.toContain('drag')
    expect(files.map((item) => item.name)).toEqual(['drop-1.png', 'drop-2.webp'])
    view.unmount()
  })

  it('拖入混合文件时保留合法图片并提示不支持格式，忽略非文件拖拽', async () => {
    vi.stubGlobal(
      'URL',
      class extends URL {
        static createObjectURL = vi.fn(() => 'blob:mixed')
        static revokeObjectURL = vi.fn()
      },
    )
    const files: File[] = []
    const view = mount(ImagePicker, {
      props: {
        modelValue: files,
        'onUpdate:modelValue': (next: File[]) => {
          files.splice(0, files.length, ...next)
          void view.setProps({ modelValue: [...files] })
        },
        limit: 4,
        disabled: false,
      },
    })
    const zone = view.get('.picker')

    // 拖拽纯文本不激活高亮也不拦截。
    const textDrag = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(textDrag, 'dataTransfer', { value: { types: ['text/plain'] } })
    zone.element.dispatchEvent(textDrag)
    await flushPromises()
    expect(textDrag.defaultPrevented).toBe(false)
    expect(zone.classes()).not.toContain('drag')

    // 混合拖入合法图片与非图片文件。
    const ok = new File(['ok'], 'valid.jpg', { type: 'image/jpeg' })
    const bad = new File(['pdf'], 'spec.pdf', { type: 'application/pdf' })
    const drop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(drop, 'dataTransfer', {
      value: { types: ['Files'], files: [ok, bad] },
    })
    zone.element.dispatchEvent(drop)
    await flushPromises()
    expect(files.map((item) => item.name)).toEqual(['valid.jpg'])
    expect(view.get('[role=alert]').text()).toContain('spec.pdf：只支持')
    view.unmount()
  })

  it('已达上限或禁用时拖入不高亮且阻止浏览器跳转，满额时提示上限', async () => {
    const existing = new File(['a'], 'one.png', { type: 'image/png' })
    const fullView = mount(ImagePicker, {
      props: { modelValue: [existing], limit: 1, disabled: false },
    })
    const fullZone = fullView.get('.picker')

    const overTransfer = { types: ['Files'], dropEffect: 'none' }
    const over = new Event('dragover', { bubbles: true, cancelable: true })
    Object.defineProperty(over, 'dataTransfer', { value: overTransfer })
    fullZone.element.dispatchEvent(over)
    await flushPromises()
    expect(over.defaultPrevented).toBe(true)
    expect(overTransfer.dropEffect).toBe('copy')
    expect(fullZone.classes()).not.toContain('drag')

    const extra = new File(['b'], 'two.png', { type: 'image/png' })
    const drop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(drop, 'dataTransfer', {
      value: { types: ['Files'], files: [extra] },
    })
    fullZone.element.dispatchEvent(drop)
    await flushPromises()
    expect(drop.defaultPrevented).toBe(true)
    expect(fullView.emitted('update:modelValue')).toBeUndefined()
    expect(fullView.get('[role=alert]').text()).toContain('最多可选择 1 张')
    fullView.unmount()

    const zeroLimitView = mount(ImagePicker, {
      props: { modelValue: [], limit: 0, disabled: false },
    })
    const zeroOverTransfer = { types: ['Files'], dropEffect: 'copy' }
    const zeroOver = new Event('dragover', { bubbles: true, cancelable: true })
    Object.defineProperty(zeroOver, 'dataTransfer', { value: zeroOverTransfer })
    zeroLimitView.get('.picker').element.dispatchEvent(zeroOver)
    await flushPromises()
    expect(zeroOver.defaultPrevented).toBe(true)
    expect(zeroOverTransfer.dropEffect).toBe('none')
    zeroLimitView.unmount()

    const disabledView = mount(ImagePicker, {
      props: { modelValue: [], limit: 4, disabled: true },
    })
    const disabledZone = disabledView.get('.picker')
    const disabledOverTransfer = { types: ['Files'], dropEffect: 'copy' }
    const disabledOver = new Event('dragover', { bubbles: true, cancelable: true })
    Object.defineProperty(disabledOver, 'dataTransfer', { value: disabledOverTransfer })
    disabledZone.element.dispatchEvent(disabledOver)
    await flushPromises()
    expect(disabledOver.defaultPrevented).toBe(true)
    expect(disabledOverTransfer.dropEffect).toBe('none')

    const disabledDrop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(disabledDrop, 'dataTransfer', {
      value: { types: ['Files'], files: [extra] },
    })
    disabledZone.element.dispatchEvent(disabledDrop)
    await flushPromises()
    expect(disabledDrop.defaultPrevented).toBe(true)
    expect(disabledView.emitted('update:modelValue')).toBeUndefined()
    expect(disabledView.find('[role=alert]').exists()).toBe(false)
    disabledView.unmount()
  })

  it('兼容 Safari 无 relatedTarget 的 dragleave 计数、容器外直接复位、通用二进制/别名 MIME 与 items 兜底', async () => {
    let seq = 0
    vi.stubGlobal(
      'URL',
      class extends URL {
        static createObjectURL = vi.fn(() => `blob:compat-${++seq}`)
        static revokeObjectURL = vi.fn()
      },
    )
    expect(fileError(new File(['webp'], 'shot.webp', { type: '' }))).toBe('')
    expect(fileError(new File(['webp'], 'shot.webp', { type: 'application/octet-stream' }))).toBe(
      '',
    )
    expect(effectiveImageType(new File(['jpg'], 'photo.jpg', { type: 'image/jpg' }))).toBe(
      'image/jpeg',
    )
    expect(fileError(new File(['jpg'], 'photo.jpg', { type: 'image/jpg' }))).toBe('')
    expect(fileError(new File(['bin'], 'notes.txt', { type: '' }))).toContain('只支持')
    expect(
      fileError(new File(['bin'], 'notes.txt', { type: 'application/octet-stream' })),
    ).toContain('只支持')

    const files: File[] = []
    const view = mount(ImagePicker, {
      props: {
        modelValue: files,
        'onUpdate:modelValue': (next: File[]) => {
          files.splice(0, files.length, ...next)
          void view.setProps({ modelValue: [...files] })
        },
        limit: 4,
        disabled: false,
      },
    })
    const zone = view.get('.picker')
    const child = view.get('.picker-top')

    // 模拟 Safari：进入根元素后进入子元素，再触发 relatedTarget 为 null 的 dragleave，不应闪烁取消高亮。
    const enterRoot = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(enterRoot, 'dataTransfer', { value: { types: ['Files'] } })
    zone.element.dispatchEvent(enterRoot)
    const enterChild = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(enterChild, 'dataTransfer', { value: { types: ['Files'] } })
    child.element.dispatchEvent(enterChild)
    const leaveNull = new Event('dragleave', { bubbles: true })
    Object.defineProperty(leaveNull, 'dataTransfer', { value: { types: ['Files'] } })
    Object.defineProperty(leaveNull, 'relatedTarget', { value: null })
    zone.element.dispatchEvent(leaveNull)
    await flushPromises()
    expect(zone.classes()).toContain('drag')

    // 离开最外层容器（第二次 dragleave，计数归零）后取消高亮。
    const leaveOuter = new Event('dragleave', { bubbles: true })
    Object.defineProperty(leaveOuter, 'dataTransfer', { value: { types: ['Files'] } })
    Object.defineProperty(leaveOuter, 'relatedTarget', { value: null })
    zone.element.dispatchEvent(leaveOuter)
    await flushPromises()
    expect(zone.classes()).not.toContain('drag')

    // 计数大于 1 时，只要 relatedTarget 明确落在容器外部即直接复位，避免高亮卡死。
    const enterA = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(enterA, 'dataTransfer', { value: { types: ['Files'] } })
    zone.element.dispatchEvent(enterA)
    const enterB = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(enterB, 'dataTransfer', { value: { types: ['Files'] } })
    child.element.dispatchEvent(enterB)
    const leaveOutside = new Event('dragleave', { bubbles: true })
    Object.defineProperty(leaveOutside, 'dataTransfer', { value: { types: ['Files'] } })
    Object.defineProperty(leaveOutside, 'relatedTarget', { value: document.body })
    zone.element.dispatchEvent(leaveOutside)
    await flushPromises()
    expect(zone.classes()).not.toContain('drag')

    // window blur / dragend 均会复位拖拽态。
    const enterBlur = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(enterBlur, 'dataTransfer', { value: { types: ['Files'] } })
    zone.element.dispatchEvent(enterBlur)
    await flushPromises()
    expect(zone.classes()).toContain('drag')
    window.dispatchEvent(new Event('blur'))
    await flushPromises()
    expect(zone.classes()).not.toContain('drag')

    const enterEnd = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(enterEnd, 'dataTransfer', { value: { types: ['Files'] } })
    zone.element.dispatchEvent(enterEnd)
    await flushPromises()
    expect(zone.classes()).toContain('drag')
    window.dispatchEvent(new Event('dragend'))
    await flushPromises()
    expect(zone.classes()).not.toContain('drag')

    // 拖入 File.type 为空的 .webp 文件应按扩展名放行。
    const webp = new File(['webp'], 'desktop.webp', { type: '' })
    const drop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(drop, 'dataTransfer', { value: { types: ['Files'], files: [webp] } })
    zone.element.dispatchEvent(drop)
    await flushPromises()
    expect(files.map((item) => item.name)).toEqual(['desktop.webp'])

    // dataTransfer.files 为空时走 items 兜底提取（含 application/octet-stream）。
    const itemFile = new File(['png'], 'from-items.png', { type: 'application/octet-stream' })
    const itemsDrop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(itemsDrop, 'dataTransfer', {
      value: {
        types: ['Files'],
        files: [],
        items: [{ kind: 'file', type: 'application/octet-stream', getAsFile: () => itemFile }],
      },
    })
    zone.element.dispatchEvent(itemsDrop)
    await flushPromises()
    expect(files.map((item) => item.name)).toEqual(['desktop.webp', 'from-items.png'])

    // 剪贴板粘贴同样复用 effectiveImageType 放行空 MIME .webp。
    const pastedWebp = new File(['webp'], 'pasted.webp', { type: '' })
    const pasteEvent = new Event('paste', { cancelable: true })
    Object.defineProperty(pasteEvent, 'clipboardData', { value: { files: [pastedWebp] } })
    window.dispatchEvent(pasteEvent)
    await flushPromises()
    expect(files.map((item) => item.name)).toEqual([
      'desktop.webp',
      'from-items.png',
      'pasted.webp',
    ])
    view.unmount()
  })

  it('在评论输入框直接拖入图片可添加到待上传列表，且不拦截纯文本拖拽、不重复入队并清除空评论报错', async () => {
    let seq = 0
    vi.stubGlobal(
      'URL',
      class extends URL {
        static createObjectURL = vi.fn(() => `blob:reply-${++seq}`)
        static revokeObjectURL = vi.fn()
      },
    )
    const view = mount(IssueReply, {
      props: { pid: 'P0001', number: 1, attachmentCount: 0 },
    })
    const form = view.get('form')
    const textarea = view.get('textarea')
    const pickerZone = view.get('.picker')

    // 空评论提交报错后，拖入图片应自动清除报错提示。
    await form.trigger('submit')
    await flushPromises()
    expect(view.get('[role=alert]').text()).toContain('请填写评论内容或添加要上传的截图')

    const textDrag = new Event('dragover', { bubbles: true, cancelable: true })
    Object.defineProperty(textDrag, 'dataTransfer', { value: { types: ['text/plain'] } })
    textarea.element.dispatchEvent(textDrag)
    await flushPromises()
    expect(textDrag.defaultPrevented).toBe(false)

    // 表单 dragenter -> dragleave 到容器外 / window blur 应复位 reply-drop。
    const formEnter = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(formEnter, 'dataTransfer', { value: { types: ['Files'] } })
    textarea.element.dispatchEvent(formEnter)
    await flushPromises()
    expect(form.classes()).toContain('reply-drop')

    const formLeave = new Event('dragleave', { bubbles: true })
    Object.defineProperty(formLeave, 'dataTransfer', { value: { types: ['Files'] } })
    Object.defineProperty(formLeave, 'relatedTarget', { value: document.body })
    form.element.dispatchEvent(formLeave)
    await flushPromises()
    expect(form.classes()).not.toContain('reply-drop')

    const file = new File(['img'], 'reply-shot.png', { type: 'image/png' })
    const overTransfer = { types: ['Files'], dropEffect: 'none' }
    const over = new Event('dragover', { bubbles: true, cancelable: true })
    Object.defineProperty(over, 'dataTransfer', { value: overTransfer })
    textarea.element.dispatchEvent(over)
    await flushPromises()
    expect(over.defaultPrevented).toBe(true)
    expect(overTransfer.dropEffect).toBe('copy')
    expect(form.classes()).toContain('reply-drop')

    const drop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(drop, 'dataTransfer', { value: { types: ['Files'], files: [file] } })
    textarea.element.dispatchEvent(drop)
    await flushPromises()
    expect(drop.defaultPrevented).toBe(true)
    expect(form.classes()).not.toContain('reply-drop')
    expect(view.text()).toContain('reply-shot.png')
    expect(view.find('[role=alert]').exists()).toBe(false)

    // 在 IssueReply 内直接拖放到 .picker 上，只添加一次且两侧拖拽态均复位。
    const pickerEnter = new Event('dragenter', { bubbles: true, cancelable: true })
    Object.defineProperty(pickerEnter, 'dataTransfer', { value: { types: ['Files'] } })
    pickerZone.element.dispatchEvent(pickerEnter)
    await flushPromises()
    expect(pickerZone.classes()).toContain('drag')
    expect(form.classes()).toContain('reply-drop')

    const directFile = new File(['img2'], 'direct-picker.png', { type: 'image/png' })
    const pickerDrop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(pickerDrop, 'dataTransfer', {
      value: { types: ['Files'], files: [directFile] },
    })
    pickerZone.element.dispatchEvent(pickerDrop)
    await flushPromises()
    expect(pickerDrop.defaultPrevented).toBe(true)
    expect(pickerZone.classes()).not.toContain('drag')
    expect(form.classes()).not.toContain('reply-drop')
    expect(view.findAll('.image-list li')).toHaveLength(2)

    // 表单在已达上限（attachmentCount=7 且已选 1 张）时不高亮但保持 copy 以触发满额提示。
    const fullReply = mount(IssueReply, {
      props: { pid: 'P0001', number: 2, attachmentCount: 7 },
    })
    const firstDrop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(firstDrop, 'dataTransfer', {
      value: { types: ['Files'], files: [new File(['1'], 'a.png', { type: 'image/png' })] },
    })
    fullReply.get('textarea').element.dispatchEvent(firstDrop)
    await flushPromises()

    const fullOverTransfer = { types: ['Files'], dropEffect: 'none' }
    const fullOver = new Event('dragover', { bubbles: true, cancelable: true })
    Object.defineProperty(fullOver, 'dataTransfer', { value: fullOverTransfer })
    fullReply.get('textarea').element.dispatchEvent(fullOver)
    await flushPromises()
    expect(fullOver.defaultPrevented).toBe(true)
    expect(fullOverTransfer.dropEffect).toBe('copy')
    expect(fullReply.get('form').classes()).not.toContain('reply-drop')

    fullReply.unmount()
    view.unmount()
  })
})
