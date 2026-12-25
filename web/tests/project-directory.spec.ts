import { RouterLinkStub, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../src/api'
import ProjectDirectory from '../src/components/ProjectDirectory.vue'
import { project } from './fixtures'

const service = { ...project, id: 'service', name: '消息服务', counts: { retest: 2 } }
const list = (admin: boolean, first: typeof project = project) =>
  mount(ProjectDirectory, {
    props: { projects: [first, service], admin },
    global: { stubs: { RouterLink: RouterLinkStub } },
  })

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
})

describe('工作台项目列表', () => {
  it('空工作台给管理员完整的登记命令，成员只看到联系和刷新指引', async () => {
    const view = list(true)
    await view.setProps({ projects: [] })
    expect(view.get('code').text()).toBe('"$HOME/.local/bin/bugpilot" init')
    await view.get('.projects-empty button').trigger('click')
    expect(view.emitted('refresh')).toHaveLength(1)
    await view.setProps({ admin: false })
    expect(view.text()).not.toContain('bugpilot')
    expect(view.text()).toContain('联系项目管理员')
    view.unmount()
  })

  it('仅管理员看到删除按钮，确认后才删除并刷新', async () => {
    const member = list(false)
    expect(member.find('[aria-label^="删除项目"]').exists()).toBe(false)
    member.unmount()

    const remove = vi
      .spyOn(api, 'DELETE')
      .mockResolvedValue({ response: new Response(), data: null })
    const view = list(true, { ...project, counts: { pending: 3, closed: 1 } })
    await view.get(`[aria-label="删除项目 ${project.name}"]`).trigger('click')
    await flushPromises()
    const dialog = view.get('dialog')
    expect(dialog.text()).toContain('4 条问题')
    expect(dialog.text()).toContain('修复分支和工作树不会自动清理')
    expect(dialog.text()).not.toContain('Cloudflare 外网白名单')
    expect(remove).not.toHaveBeenCalled()
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(remove).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ params: { path: { pid: project.id } } }),
    )
    expect(view.find('dialog').exists()).toBe(false)
    expect(view.emitted('refresh')).toHaveLength(1)
    view.unmount()
  })

  it('取消不发送请求，外网项目提示白名单不会自动移除', async () => {
    const remove = vi.spyOn(api, 'DELETE')
    const view = list(true, { ...project, access: 'both', counts: {} })
    await view.get(`[aria-label="删除项目 ${project.name}"]`).trigger('click')
    await flushPromises()
    const dialog = view.get('dialog')
    expect(dialog.text()).toContain('？截图、评论和运行记录')
    expect(dialog.text()).toContain('Cloudflare 外网白名单')
    await dialog
      .findAll('button')
      .find((button) => button.text() === '取消')
      ?.trigger('click')
    await flushPromises()
    expect(view.find('dialog').exists()).toBe(false)
    expect(remove).not.toHaveBeenCalled()
    view.unmount()
  })

  it('服务端拒绝时保留确认面板并显示原因', async () => {
    const detail = '项目有运行中的任务，请结束后再删除项目'
    // FastAPI only declares 422 in the schema; HTTPException text is not typed.
    const rejected = {
      response: new Response(null, { status: 409 }),
      data: undefined,
      error: { detail },
    } as unknown as Awaited<ReturnType<typeof api.DELETE>>
    vi.spyOn(api, 'DELETE').mockResolvedValue(rejected)
    const view = list(true)
    await view.get(`[aria-label="删除项目 ${project.name}"]`).trigger('click')
    await flushPromises()
    const dialog = view.get('dialog')
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(dialog.get('[role=alert]').text()).toBe(detail)
    expect(dialog.get('.button-danger').text()).toBe('确认删除')
    expect(view.emitted('refresh')).toBeUndefined()
    view.unmount()
  })
})
