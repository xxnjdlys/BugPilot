import { enableAutoUnmount, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it } from 'vitest'
import ToastMessage from '../src/components/ToastMessage.vue'

const region = () => document.body.querySelector<HTMLElement>('.toast-region')
const toast = () => document.body.querySelector<HTMLElement>('.toast-region .toast')

enableAutoUnmount(afterEach)

describe('浮层提示', () => {
  it('传送到 body 的常驻播报区：空时不显示，有内容时按灯色显示', async () => {
    const view = mount(ToastMessage, { props: { message: '' } })
    expect(region()?.getAttribute('role')).toBe('status')
    expect(region()?.getAttribute('aria-live')).toBe('polite')
    expect(toast()).toBeNull()
    await view.setProps({ message: '已复制详情文字（截图未包含）。' })
    expect(toast()?.textContent).toBe('已复制详情文字（截图未包含）。')
    expect(toast()?.classList).toContain('toast-info')
    await view.setProps({ message: '无法访问剪贴板，请手动复制。', tone: 'error' })
    expect(toast()?.textContent).toBe('无法访问剪贴板，请手动复制。')
    expect(toast()?.classList).toContain('toast-error')
    await view.setProps({ message: '' })
    expect(toast()).toBeNull()
    expect(region()).not.toBeNull()
    view.unmount()
    expect(region()).toBeNull()
  })
})
