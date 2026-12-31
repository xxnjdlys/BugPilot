import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { routerKey, type Router } from 'vue-router'
import { api } from '../src/api'
import ReportForm from '../src/components/ReportForm.vue'
import LoginView from '../src/views/LoginView.vue'
import ReportView from '../src/views/ReportView.vue'
import { useWorkspace } from '../src/stores/workspace'
import { bug, project } from './fixtures'

describe('邀请码登录', () => {
  it('仅首次本机安装展示管理员创建指引，普通登录保留成员指引', async () => {
    const view = mount(LoginView, { props: { pending: false, error: '', firstRun: true } })
    expect(view.get('code').text()).toBe('"$HOME/.local/bin/bugpilot" admin-code')
    expect(view.text()).not.toContain('请联系项目管理员')
    await view.setProps({ firstRun: false })
    expect(view.text()).not.toContain('admin-code')
    expect(view.text()).toContain('请联系项目管理员')
    view.unmount()
  })

  it('拒绝空白邀请码，提交时清除首尾空格', async () => {
    const view = mount(LoginView, { props: { pending: false, error: '' } })
    await view.get('input').setValue('   ')
    await view.get('form').trigger('submit')
    expect(view.get('[role=alert]').text()).toContain('有效的邀请码')
    expect(view.emitted('login')).toBeUndefined()
    await view.get('input').setValue('  abc-24  ')
    await view.get('form').trigger('submit')
    expect(view.emitted('login')).toEqual([['abc-24']])
    view.unmount()
  })

  it('显示服务端错误且不清空重试内容，加载中不重复提交', async () => {
    const view = mount(LoginView, { props: { pending: false, error: '' } })
    await view.get('input').setValue('code-x')
    await view.setProps({ error: '邀请码无效' })
    expect(view.get('[role=alert]').text()).toBe('邀请码无效')
    expect(view.get('input').element.value).toBe('code-x')
    await view.setProps({ pending: true })
    await view.get('form').trigger('submit')
    expect(view.emitted('login')).toBeUndefined()
    view.unmount()
  })
})

describe('提报表单', () => {
  it('只重传失败截图，截图齐全后只重试重新排队', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue({ response: new Response(), data: null })
    const pinia = createPinia()
    const push = vi.fn()
    const post = vi
      .spyOn(api, 'POST')
      .mockResolvedValueOnce({ response: new Response(), data: { ...bug, status: 'more' } })
      .mockResolvedValueOnce({ response: new Response(), data: { id: 1 } })
      .mockRejectedValueOnce(new Error('上传失败'))
      .mockResolvedValueOnce({ response: new Response(), data: { id: 2 } })
      .mockRejectedValueOnce(new Error('请求失败'))
      .mockResolvedValueOnce({ response: new Response(), data: bug })
    vi.spyOn(useWorkspace(pinia), 'loadProjects').mockResolvedValue(undefined)
    const view = mount(ReportView, {
      props: { project },
      global: {
        plugins: [pinia],
        provide: { [routerKey]: { push } satisfies Partial<Router> },
        stubs: { RouterLink: RouterLinkStub },
      },
    })
    try {
      const form = view.getComponent(ReportForm)
      form.vm.$emit(
        'update:modelValue',
        ['a', 'b'].map((name) => new File([name], name + '.png', { type: 'image/png' })),
      )
      await view.get('textarea[name=description]').setValue('截图上传重试')
      await view.get('form').trigger('submit')
      await flushPromises()
      expect(view.text()).toContain('还有 1 张截图未上传')
      expect(view.get('button[type=submit]').text()).toBe('继续上传')
      await view.get('form').trigger('submit')
      await flushPromises()
      expect(view.text()).toContain('截图已上传，重新排队未成功')
      expect(view.get('button[type=submit]').text()).toBe('重试排队')
      await view.get('form').trigger('submit')
      await flushPromises()
      const routes = [
        'bugs',
        'attachments',
        'attachments',
        'attachments',
        'transition',
        'transition',
      ]
      expect(post).toHaveBeenCalledTimes(routes.length)
      routes.forEach((route, index) => {
        expect(post).toHaveBeenNthCalledWith(
          index + 1,
          expect.stringMatching(`/${route}$`),
          expect.anything(),
        )
      })
      expect(push).toHaveBeenCalledWith({
        name: 'issue',
        params: { pid: project.id, number: bug.number },
      })
    } finally {
      view.unmount()
      vi.restoreAllMocks()
    }
  })
  const props = { modelValue: [], pending: false, created: false, error: '', progress: '' }
  describe('AI 整理', () => {
    const assistant = { pid: project.id, provider: 'deepseek' }
    const data = {
      description: '消息重复\n\n【操作】点击一次发送。',
      question: {
        text: '你这边有几条？',
        choices: [
          { label: '一条', text: '只显示一条。' },
          { label: '两条', text: '显示两条。' },
        ],
      },
    }
    beforeEach(() => {
      HTMLDialogElement.prototype.showModal = function () {
        this.open = true
      }
      HTMLDialogElement.prototype.close = function () {
        this.open = false
      }
    })
    afterEach(() => {
      delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).showModal
      delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).close
      vi.restoreAllMocks()
    })

    it.each([true, false])('自动修复启用=%s 时均可按需整理、编辑、填回和撤销', async (enabled) => {
      const get = vi
        .spyOn(api, 'GET')
        .mockResolvedValue({ response: new Response(), data: assistant.provider })
      const post = vi.spyOn(api, 'POST').mockResolvedValue({ response: new Response(), data })
      const view = mount(ReportView, {
        props: { project: { ...project, enabled } },
        global: {
          plugins: [createPinia()],
          provide: { [routerKey]: { push: vi.fn() } },
          stubs: { RouterLink: RouterLinkStub },
        },
      })
      await flushPromises()
      expect(get).toHaveBeenCalledWith(
        '/api/projects/{pid}/description-assist',
        expect.objectContaining({ params: { path: { pid: project.id } } }),
      )
      expect(view.text()).toContain('deepseek')
      const button = view.get('.assist-button')
      const desc = view.get<HTMLTextAreaElement>('textarea[name=description]')
      await button.trigger('click')
      expect(view.text()).toContain('先随便说一句')
      expect(post).not.toHaveBeenCalled()
      await desc.setValue('只发一次却有两条')
      await view.get('select').setValue('1')
      await view.get('input[placeholder*="settings"]').setValue('/chat')
      await button.trigger('click')
      await flushPromises()
      expect(post).toHaveBeenCalledWith(
        '/api/projects/{pid}/description-assist',
        expect.objectContaining({
          params: { path: { pid: project.id } },
          body: { provider: assistant.provider, description: '只发一次却有两条' },
        }),
      )
      const draft = view.get<HTMLTextAreaElement>('dialog textarea')
      expect(draft.element.value).toBe(data.description)
      const choices = view.findAll('.question button')
      await choices[0]!.trigger('click')
      expect(draft.element.value).toContain('只显示一条。')
      await choices[2]!.trigger('click')
      expect(draft.element.value).toBe(data.description)
      await choices[1]!.trigger('click')
      await draft.setValue('聊天' + draft.element.value)
      expect(desc.element.value).toBe('只发一次却有两条')
      await view.get('dialog .button-primary').trigger('click')
      expect(desc.element.value).toBe('聊天' + data.description + '\n【补充】显示两条。')
      expect(view.get<HTMLSelectElement>('select').element.value).toBe('1')
      expect(view.get<HTMLInputElement>('input[placeholder*="settings"]').element.value).toBe(
        '/chat',
      )
      expect(post).toHaveBeenCalledOnce()
      await view.get('.draft-notice button').trigger('click')
      expect(desc.element.value).toBe('只发一次却有两条')
      view.unmount()
    })

    it('失败可重试，关闭弹窗取消未完成请求且仍可直接提交', async () => {
      const post = vi
        .spyOn(api, 'POST')
        .mockRejectedValueOnce(new Error('offline'))
        .mockReturnValueOnce(new Promise(() => {}))
      const view = mount(ReportForm, { props: { ...props, assistant } })
      await view.get('textarea').setValue('原话')
      await view.get('.assist-button').trigger('click')
      await flushPromises()
      expect(view.get('dialog [role=alert]').text()).toContain('无法连接')
      await view.get('dialog .button-primary').trigger('click')
      expect(post).toHaveBeenCalledTimes(2)
      await view.get('dialog').trigger('cancel')
      expect(post).toHaveBeenNthCalledWith(
        2,
        '/api/projects/{pid}/description-assist',
        expect.objectContaining({ signal: expect.objectContaining({ aborted: true }) }),
      )
      expect(view.find('dialog').exists()).toBe(false)
      await view.get('form').trigger('submit')
      expect(view.emitted('submit')?.[0]?.[0]).toMatchObject({ description: '原话' })
      view.unmount()
    })
  })

  it('只要求描述，空白不提交，提交默认优先级', async () => {
    const view = mount(ReportForm, { props })
    await view.get('textarea[name=description]').setValue('   ')
    await view.get('form').trigger('submit')
    expect(view.emitted('submit')).toBeUndefined()
    expect(view.get('[role=alert]').text()).toContain('请填写问题描述')
    await view.get('textarea[name=description]').setValue(' 页面未刷新 ')
    await view.get('form').trigger('submit')
    expect(view.emitted('submit')?.[0]?.[0]).toMatchObject({
      description: '页面未刷新',
      priority: 2,
    })
    view.unmount()
  })

  it('截图重试不会重新创建问题', async () => {
    const view = mount(ReportForm, {
      props: {
        ...props,
        created: true,
        error: '截图失败',
        modelValue: [new File(['x'], 'x.png', { type: 'image/png' })],
      },
    })
    expect(view.get('button[type=submit]').text()).toBe('继续上传')
    await view.get('form').trigger('submit')
    expect(view.emitted('retry')).toHaveLength(1)
    expect(view.emitted('submit')).toBeUndefined()
    view.unmount()
  })
})
