import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../src/api'
import ManualRunButton from '../src/components/ManualRunButton.vue'
import { router } from '../src/router'
import { useWorkspace } from '../src/stores/workspace'
import ProjectLayout from '../src/views/ProjectLayout.vue'
import { admin, project, reporter } from './fixtures'

afterEach(() => vi.restoreAllMocks())

function toast() {
  return document.body.querySelector<HTMLElement>('.toast-region .toast')
}

describe('立即请求修复', () => {
  it('项目存在阻塞项时置灰并用错误色 toast 说明原因，仅暂停自动修复时仍允许手动点击', async () => {
    const post = vi.spyOn(api, 'POST').mockResolvedValue({
      response: new Response(null, { status: 202 }),
      data: { queued: true },
    })
    const paused = mount(ManualRunButton, { props: { project: { ...project, enabled: false } } })
    const pausedButton = paused.get('button')
    expect(pausedButton.attributes('disabled')).toBeUndefined()
    expect(pausedButton.attributes('aria-disabled')).toBeUndefined()
    expect(pausedButton.attributes('title')).toBeUndefined()
    await pausedButton.trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledWith('/api/projects/{pid}/run', {
      params: { path: { pid: project.id } },
    })
    expect(toast()?.textContent).toBe('修复请求已排队，请等待执行。')
    expect(toast()?.classList).toContain('toast-info')
    paused.unmount()

    post.mockClear()
    const blocked = mount(ManualRunButton, {
      props: { project: { ...project, enabled: false, blockers: ['依赖无法隔离'] } },
    })
    const blockedButton = blocked.get('button')
    expect(blockedButton.attributes('disabled')).toBeUndefined()
    expect(blockedButton.attributes('aria-disabled')).toBe('true')
    expect(blockedButton.attributes('title')).toBe('处理预检阻塞项后才能运行。')
    expect(blocked.text()).not.toContain('处理预检阻塞项后才能运行')
    await blockedButton.trigger('click')
    expect(post).not.toHaveBeenCalled()
    expect(toast()?.textContent).toBe('处理预检阻塞项后才能运行。')
    expect(toast()?.classList).toContain('toast-error')
    blocked.unmount()
  })

  it('提交期间阻止重复点击，成功后用 toast 显示队列反馈', async () => {
    vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
    await router.push('/p/client')
    const post = vi.spyOn(api, 'POST').mockResolvedValue({
      response: new Response(null, { status: 202 }),
      data: { queued: true },
    })
    const view = mount(ManualRunButton, {
      props: { project },
      global: { plugins: [router] },
    })
    const button = view.get('button')
    expect(button.text()).toContain('立即请求修复')
    expect(button.attributes('aria-disabled')).toBeUndefined()
    void button.trigger('click')
    void button.trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledWith('/api/projects/{pid}/run', {
      params: { path: { pid: project.id } },
    })
    expect(toast()?.textContent).toBe('修复请求已排队，请等待执行。')
    expect(toast()?.classList).toContain('toast-info')
    expect(document.body.querySelector('.toast-region')?.getAttribute('aria-live')).toBe('polite')
    expect(view.element.textContent).not.toContain('修复请求已排队，请等待执行')
    expect(view.get('button').attributes('disabled')).toBeUndefined()
    view.unmount()
  })

  it('服务端拒绝时用错误色 toast 显示原因，不声称已经排队', async () => {
    vi.spyOn(api, 'POST').mockResolvedValue({
      response: new Response(JSON.stringify({ detail: '没有待处理的 Bug，无需运行' }), {
        status: 409,
        headers: { 'Content-Type': 'application/json' },
      }),
      error: { detail: '没有待处理的 Bug，无需运行' },
    })
    const view = mount(ManualRunButton, { props: { project } })
    await view.get('button').trigger('click')
    await flushPromises()
    expect(toast()?.textContent).toContain('没有待处理的 Bug')
    expect(toast()?.classList).toContain('toast-error')
    expect(view.element.textContent).not.toContain('没有待处理的 Bug')
    expect(view.text()).not.toContain('修复请求已排队，请等待执行')
    view.unmount()
  })

  it('只在项目页头向管理员显示入口', async () => {
    vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
    vi.spyOn(api, 'GET').mockResolvedValue({ response: new Response(), data: project })
    await router.push('/p/client')
    for (const [user, expected] of [
      [admin, true],
      [reporter, false],
    ] as const) {
      const pinia = createPinia()
      setActivePinia(pinia)
      useWorkspace().user = user
      const view = mount(ProjectLayout, {
        props: { pid: 'client' },
        global: { plugins: [pinia, router], stubs: { RouterView: true } },
      })
      await flushPromises()
      expect(view.findAll('button').some((button) => button.text().includes('立即请求修复'))).toBe(
        expected,
      )
      view.unmount()
    }
  })
})
