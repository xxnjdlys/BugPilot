import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../src/api'
import MemberManager from '../src/components/MemberManager.vue'
import { project, reporter } from './fixtures'

beforeEach(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true
  })
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false
    this.dispatchEvent(new Event('close'))
  })
})

afterEach(() => {
  delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).showModal
  delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).close
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('项目成员管理', () => {
  it('仅显示最近选择的成员，迟到的响应和已切换项目都不能重新显示旧码', async () => {
    const other = { ...reporter, name: '小林', id: 6 }
    type ResponseData = { response: Response; data: { code: string } }
    let resolve!: (data: ResponseData) => void
    const late = new Promise<ResponseData>((done) => {
      resolve = done
    })
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: [reporter, other] })
      .mockReturnValueOnce(late)
      .mockResolvedValueOnce({ response: new Response(), data: { code: 'new-code' } })
      .mockResolvedValueOnce({ response: new Response(), data: [other] })
    const view = mount(MemberManager, { props: { project } })
    await flushPromises()
    await view.get(`[aria-label="显示 ${reporter.name} 的邀请码"]`).trigger('click')
    await view.get('[aria-label="显示 小林 的邀请码"]').trigger('click')
    await flushPromises()
    resolve({ response: new Response(), data: { code: 'stale-code' } })
    await flushPromises()
    expect(view.findAll('input[readonly]')).toHaveLength(1)
    expect(view.get<HTMLInputElement>('input[readonly]').element.value).toBe('new-code')
    await view.setProps({ project: { ...project, id: 'second' } })
    await flushPromises()
    expect(view.find('input[readonly]').exists()).toBe(false)
    view.unmount()
  })

  it('离开标签页后不再展示成员邀请码', async () => {
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: [reporter] })
      .mockResolvedValueOnce({ response: new Response(), data: { code: 'first-code' } })
    const view = mount(MemberManager, { props: { project } })
    await flushPromises()
    await view.get(`[aria-label="显示 ${reporter.name} 的邀请码"]`).trigger('click')
    await flushPromises()
    expect(view.get<HTMLInputElement>('input[readonly]').element.value).toBe('first-code')
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(view.find('input[readonly]').exists()).toBe(false)
    view.unmount()
  })

  it('姓名必填、邮箱可选，成功后仅在确认前展示邀请码', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue({ response: new Response(), data: [] })
    const invite = vi
      .spyOn(api, 'POST')
      .mockResolvedValue({ response: new Response(), data: { code: 'invited-abc' } })
    const view = mount(MemberManager, { props: { project } })
    await view.get('form').trigger('submit')
    expect(view.get('[role=alert]').text()).toContain('请输入成员姓名')
    expect(invite).not.toHaveBeenCalled()
    await view.get('form input').setValue('  王琳  ')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(invite).toHaveBeenCalledWith(
      '/api/projects/{pid}/members',
      expect.objectContaining({ body: { name: '王琳', email: '' } }),
    )
    const code = view.get('input[readonly]').element
    expect(code instanceof HTMLInputElement && code.value).toBe('invited-abc')
    await view
      .findAll('button')
      .find((button) => button.text() === '完成')
      ?.trigger('click')
    expect(view.find('input[readonly]').exists()).toBe(false)
    view.unmount()
  })

  it('移除成员前必须明确确认', async () => {
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: [reporter] })
      .mockResolvedValue({ response: new Response(), data: [] })
    const remove = vi
      .spyOn(api, 'DELETE')
      .mockResolvedValue({ response: new Response(), data: null })
    const view = mount(MemberManager, { props: { project } })
    await flushPromises()
    await view.get(`[aria-label="移除 ${reporter.name}"]`).trigger('click')
    await flushPromises()
    const dialog = view.get('dialog')
    expect(dialog.text()).toContain('对方将无法再访问这个项目')
    expect(remove).not.toHaveBeenCalled()
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(remove).toHaveBeenCalledWith(
      '/api/projects/{pid}/members/{uid}',
      expect.objectContaining({ params: { path: { pid: project.id, uid: reporter.id } } }),
    )
    expect(view.text()).toContain('还没有受邀成员')
    view.unmount()
  })

  it('重置邀请码需确认，成功后保留成员并展示新邀请码', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue({ response: new Response(), data: [reporter] })
    const reset = vi
      .spyOn(api, 'POST')
      .mockResolvedValue({ response: new Response(), data: { code: 'renewed-xyz' } })
    const view = mount(MemberManager, { props: { project } })
    await flushPromises()
    await view.get(`[aria-label="重置 ${reporter.name} 的邀请码"]`).trigger('click')
    await flushPromises()
    const dialog = view.get('dialog')
    expect(dialog.text()).toContain('旧邀请码立即失效')
    expect(reset).not.toHaveBeenCalled()
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(reset).toHaveBeenCalledWith(
      '/api/projects/{pid}/members/{uid}/code',
      expect.objectContaining({ params: { path: { pid: project.id, uid: reporter.id } } }),
    )
    const code = view.get('input[readonly]').element
    expect(code instanceof HTMLInputElement && code.value).toBe('renewed-xyz')
    expect(view.text()).toContain(`已为 ${reporter.name} 重置邀请码`)
    expect(view.find(`[aria-label="移除 ${reporter.name}"]`).exists()).toBe(true)
    view.unmount()
  })

  it('显示邀请码可随时查看并再次隐藏', async () => {
    const get = vi.spyOn(api, 'GET')
    get.mockResolvedValueOnce({ response: new Response(), data: [reporter] })
    const view = mount(MemberManager, { props: { project } })
    await flushPromises()
    get.mockResolvedValueOnce({ response: new Response(), data: { code: 'shown-abc' } })
    await view.get(`[aria-label="显示 ${reporter.name} 的邀请码"]`).trigger('click')
    await flushPromises()
    expect(get).toHaveBeenCalledWith(
      '/api/projects/{pid}/members/{uid}/code',
      expect.objectContaining({ params: { path: { pid: project.id, uid: reporter.id } } }),
    )
    // 邀请码在操作按钮的下一行整行显示，不再挤在姓名和按钮之间
    const shown = view.get('.member-code')
    expect(shown.element.previousElementSibling).toBe(view.get('.member-actions').element)
    const code = view.get('.member-code input[readonly]').element
    expect(code instanceof HTMLInputElement && code.value).toBe('shown-abc')
    expect(view.get('.member-name').text()).not.toContain('shown-abc')
    await view.get(`[aria-label="隐藏 ${reporter.name} 的邀请码"]`).trigger('click')
    expect(view.find('.member-code').exists()).toBe(false)
    expect(view.text()).toContain('显示邀请码')
    view.unmount()
  })

  it('已显示的邀请码后面紧跟复制按钮，隐藏后再显示时复制状态复位', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    const get = vi.spyOn(api, 'GET')
    get.mockResolvedValueOnce({ response: new Response(), data: [reporter] })
    const view = mount(MemberManager, { props: { project } })
    await flushPromises()
    const current = { response: new Response(), data: { code: 'shown-abc' } }
    get.mockResolvedValueOnce(current)
    await view.get(`[aria-label="显示 ${reporter.name} 的邀请码"]`).trigger('click')
    await flushPromises()
    const copy = view.get(`[aria-label="复制 ${reporter.name} 的邀请码"]`)
    expect(copy.element.previousElementSibling).toBe(
      view.get('.member-code input[readonly]').element,
    )
    await copy.trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledExactlyOnceWith('shown-abc')
    expect(view.get(`[aria-label="已复制 ${reporter.name} 的邀请码"]`).text()).toBe('已复制')
    await view.get(`[aria-label="隐藏 ${reporter.name} 的邀请码"]`).trigger('click')
    get.mockResolvedValueOnce(current)
    await view.get(`[aria-label="显示 ${reporter.name} 的邀请码"]`).trigger('click')
    await flushPromises()
    expect(view.get(`[aria-label="复制 ${reporter.name} 的邀请码"]`).text()).toBe('复制')
    view.unmount()
  })

  it('剪贴板不可用时提示手动复制，邀请码仍保留在输入框中', async () => {
    vi.stubGlobal('navigator', {})
    const get = vi.spyOn(api, 'GET')
    get.mockResolvedValueOnce({ response: new Response(), data: [reporter] })
    get.mockResolvedValueOnce({ response: new Response(), data: { code: 'shown-abc' } })
    const view = mount(MemberManager, { props: { project } })
    await flushPromises()
    await view.get(`[aria-label="显示 ${reporter.name} 的邀请码"]`).trigger('click')
    await flushPromises()
    await view.get(`[aria-label="复制 ${reporter.name} 的邀请码"]`).trigger('click')
    await flushPromises()
    expect(view.get('[role=alert]').text()).toBe('无法访问剪贴板，请手动复制邀请码。')
    const code = view.get('.member-code input[readonly]').element
    expect(code instanceof HTMLInputElement && code.value).toBe('shown-abc')
    view.unmount()
  })

  it('旧数据无明文邀请码时提示需要重置', async () => {
    const get = vi.spyOn(api, 'GET')
    get.mockResolvedValueOnce({ response: new Response(), data: [reporter] })
    const view = mount(MemberManager, { props: { project } })
    await flushPromises()
    get.mockResolvedValueOnce({ response: new Response(), data: { code: '' } })
    await view.get(`[aria-label="显示 ${reporter.name} 的邀请码"]`).trigger('click')
    await flushPromises()
    expect(view.get('.member-code').text()).toBe('邀请码需重置后可见')
    expect(view.find('.member-code input').exists()).toBe(false)
    expect(view.find(`[aria-label="复制 ${reporter.name} 的邀请码"]`).exists()).toBe(false)
    view.unmount()
  })
})
