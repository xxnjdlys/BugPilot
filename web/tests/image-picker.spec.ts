import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ImagePicker from '../src/components/ImagePicker.vue'
import { fileError, IMAGE_BYTES } from '../src/uploads'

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
})
