import { RouterLinkStub, enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { api } from '../src/api'
import type { Project } from '../src/api'
import FlowRail from '../src/components/FlowRail.vue'
import { useWorkspace } from '../src/stores/workspace'
import IssuesView from '../src/views/IssuesView.vue'
import { admin, bug, project, reporter } from './fixtures'

const otherProject = { ...project, id: 'service', name: '消息服务' }

async function listContext(path: string) {
  const pinia = createPinia()
  const workspace = useWorkspace(pinia)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/issues', name: 'issues', component: IssuesView },
      { path: '/p/:pid', name: 'project', component: IssuesView },
    ],
  })
  await router.push(path)
  return {
    router,
    workspace,
    mountList: (scope?: Project) =>
      mount(IssuesView, {
        props: scope ? { project: scope } : {},
        global: { plugins: [pinia, router], stubs: { RouterLink: RouterLinkStub } },
      }),
  }
}

enableAutoUnmount(afterEach)
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('问题列表', () => {
  it('同时按编号、状态、优先级与成员筛选，并能重置', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: [
        { ...bug, reporter_id: admin.id, reporter: admin.name, module: '设置' },
        {
          ...bug,
          number: 53,
          status: 'pending',
          priority: 0,
          reporter_id: reporter.id,
          reporter: reporter.name,
          module: '登录',
          description: '加载失败',
        },
      ],
    })
    const { mountList } = await listContext(`/p/${project.id}`)
    const view = mountList(project)
    expect(view.text()).toContain('正在加载问题')
    await flushPromises()
    expect(view.findAll('.issue-row')).toHaveLength(2)
    await view.get('[aria-label="搜索问题"]').setValue('#53')
    await view.get('[aria-label="状态"]').setValue('pending')
    await view.get('[aria-label="优先级"]').setValue('0')
    await view.get('[aria-label="成员"]').setValue(String(reporter.id))
    expect(view.findAll('.issue-row')).toHaveLength(1)
    expect(view.get('.issue-row').text()).toContain('加载失败')
    await view.get('[aria-label="成员"]').setValue(String(admin.id))
    expect(view.text()).toContain('没有匹配的问题')
    await view.get('.filter-clear').trigger('click')
    expect(view.findAll('.issue-row')).toHaveLength(2)
    view.unmount()
  })

  it('状态选择「未关闭」排除已关闭问题，并与成员筛选组合生效', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: [
        {
          ...bug,
          number: 1,
          status: 'pending',
          reporter_id: admin.id,
          reporter: admin.name,
          description: '待处理问题',
        },
        {
          ...bug,
          number: 2,
          status: 'closed',
          reporter_id: admin.id,
          reporter: admin.name,
          description: '已关闭问题',
        },
        {
          ...bug,
          number: 3,
          status: 'manual',
          reporter_id: reporter.id,
          reporter: reporter.name,
          description: '人工确认问题',
        },
      ],
    })
    const { workspace, mountList } = await listContext(`/p/${project.id}`)
    workspace.user = admin
    const view = mountList(project)
    await flushPromises()
    const statusSelect = view.get<HTMLSelectElement>('[aria-label="状态"]')
    expect(
      statusSelect
        .findAll('option')
        .slice(0, 3)
        .map((option) => option.text()),
    ).toEqual(['所有状态', '未关闭', '待处理'])
    await statusSelect.setValue('open')
    expect(view.findAll('.issue-row')).toHaveLength(2)
    expect(view.text()).toContain('待处理问题')
    expect(view.text()).toContain('人工确认问题')
    expect(view.text()).not.toContain('已关闭问题')
    await view.get('[aria-label="成员"]').setValue(String(admin.id))
    expect(view.findAll('.issue-row')).toHaveLength(1)
    expect(view.get('.issue-row').text()).toContain('待处理问题')
    await view.get('.filter-clear').trigger('click')
    expect(statusSelect.element.value).toBe('')
    expect(view.findAll('.issue-row')).toHaveLength(3)
  })

  it('只在正式管理员的无问题空状态提供预览入口', async () => {
    vi.spyOn(api, 'GET').mockImplementation(() =>
      Promise.resolve({ response: new Response(), data: [] }),
    )
    const { mountList, workspace } = await listContext(`/p/${project.id}`)
    workspace.user = admin
    const view = mountList(project)
    await flushPromises()
    const link = () =>
      view.findAllComponents(RouterLinkStub).find((link) => link.text().includes('预览项目'))
    expect(link()?.props('to')).toEqual({ name: 'project-preview', params: { pid: project.id } })
    await view.get('[aria-label="搜索问题"]').setValue('无匹配')
    expect(link()).toBeUndefined()
    await view.get('[aria-label="搜索问题"]').setValue('')
    workspace.user = { ...admin, preview: true }
    await flushPromises()
    expect(link()).toBeUndefined()
  })

  it('错误不是空列表，重试成功后才显示初始空态', async () => {
    vi.spyOn(api, 'GET')
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ response: new Response(), data: [] })
    const { mountList } = await listContext(`/p/${project.id}`)
    const view = mountList(project)
    await flushPromises()
    expect(view.get('[role=alert]').text()).toContain('无法连接')
    expect(view.text()).not.toContain('这个项目还没有问题')
    await view.get('[role=alert] button').trigger('click')
    await flushPromises()
    expect(view.text()).toContain('这个项目还没有问题')
    view.unmount()
  })
})

describe('工作台状态筛选', () => {
  it('只链接有条目的状态，零计数点击发出重新核对事件', async () => {
    const view = mount(FlowRail, {
      props: {
        projects: [
          { ...project, counts: { closed: 1 } },
          { ...otherProject, counts: { more: 1 } },
        ],
      },
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    const links = view.findAllComponents(RouterLinkStub)
    expect(links.map((link) => link.props('to'))).toEqual([
      { name: 'issues', query: { status: 'closed' } },
      { name: 'issues', query: { status: 'more' } },
    ])
    expect(view.findAll('button')).toHaveLength(5)
    const retest = view.get('button[aria-label="待复测，0 条问题"]')
    expect(retest.find('.flow-arrow').exists()).toBe(false)
    await retest.trigger('click')
    await view.get('button[aria-label="待人工确认，0 条问题"]').trigger('click')
    expect(view.emitted('checkEmpty')).toEqual([['retest'], ['manual']])
  })

  it('等待可见项目加载，跨项目筛选同号问题并保留正确的详情地址', async () => {
    const { router, workspace, mountList } = await listContext('/issues?status=closed')
    workspace.projectsLoading = true
    workspace.projectsLoaded = false
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({
        response: new Response(),
        data: [
          { ...bug, status: 'closed' },
          { ...bug, number: bug.number + 1 },
        ],
      })
      .mockResolvedValueOnce({
        response: new Response(),
        data: [{ ...bug, project_id: otherProject.id, status: 'closed' }],
      })
    const view = mountList()
    expect(view.text()).toContain('正在加载问题')
    expect(get).not.toHaveBeenCalled()
    workspace.projects = [project, otherProject]
    workspace.projectsLoaded = true
    workspace.projectsLoading = false
    await flushPromises()
    const status = view.get<HTMLSelectElement>('[aria-label="状态"]')
    expect(status.element.value).toBe('closed')
    const rows = view.findAllComponents(RouterLinkStub).filter((link) => link.classes('issue-row'))
    expect(rows.map((row) => row.props('to'))).toEqual(
      [project, otherProject].map(({ id }) => ({
        name: 'issue',
        params: { pid: id, number: bug.number },
        query: { from: 'issues', status: 'closed' },
      })),
    )
    expect(rows.map((row) => row.get('.issue-project').text())).toEqual([
      project.name,
      otherProject.name,
    ])
    expect(rows[0]?.text()).toContain(reporter.name)

    await status.setValue('open')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ status: 'open' })
    const openRows = view
      .findAllComponents(RouterLinkStub)
      .filter((link) => link.classes('issue-row'))
    expect(openRows).toHaveLength(1)
    expect(openRows[0]?.props('to')).toEqual({
      name: 'issue',
      params: { pid: project.id, number: bug.number + 1 },
      query: { from: 'issues', status: 'open' },
    })

    await status.setValue('retest')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ status: 'retest' })
    expect(view.get('.empty-state').text()).toContain('没有待复测的问题')
    await view.get('.filter-clear').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({})
    expect(view.findAll('.issue-row')).toHaveLength(3)
    expect(get).toHaveBeenCalledTimes(2)
  })

  it('跨项目列表支持 /issues?status=open 初始筛选及空态文案', async () => {
    const { workspace, mountList } = await listContext('/issues?status=open')
    workspace.projects = [project]
    workspace.projectsLoaded = true
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: [{ ...bug, status: 'closed' }],
    })
    const view = mountList()
    await flushPromises()
    expect(view.get<HTMLSelectElement>('[aria-label="状态"]').element.value).toBe('open')
    expect(view.get('.empty-state').text()).toContain('没有未关闭的问题')
    expect(view.get('.empty-state').text()).toContain('当前可见项目里没有未关闭的问题。')
  })

  it('单个项目请求失败时显示错误，重试后仍保持 URL 筛选', async () => {
    const { workspace, mountList } = await listContext('/issues?status=closed')
    workspace.user = admin
    workspace.projects = [project, otherProject]
    workspace.projectsLoaded = true
    const data = [{ ...bug, status: 'closed' as const }]
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data })
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ response: new Response(), data })
      .mockResolvedValueOnce({ response: new Response(), data: [] })
    const view = mountList()
    await flushPromises()
    expect(view.get('[role=alert]').text()).toContain('无法连接')
    expect(view.find('.empty-state').exists()).toBe(false)
    await view.get('[role=alert] button').trigger('click')
    await flushPromises()
    expect(view.get<HTMLSelectElement>('[aria-label="状态"]').element.value).toBe('closed')
    expect(view.findAll('.issue-row')).toHaveLength(1)
    expect(get).toHaveBeenCalledTimes(4)
  })
})

describe('问题列表自动刷新', () => {
  it('项目内列表每 15 秒刷新并保留筛选', async () => {
    vi.useFakeTimers()
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({
        response: new Response(),
        data: [{ ...bug, description: '页面未更新' }],
      })
      .mockResolvedValueOnce({
        response: new Response(),
        data: [{ ...bug, description: '页面已刷新' }],
      })
    const { mountList } = await listContext(`/p/${project.id}`)
    const view = mountList(project)
    await flushPromises()
    await view.get('[aria-label="搜索问题"]').setValue('#12')
    await view.get('[aria-label="状态"]').setValue('modified')
    expect(view.text()).toContain('页面未更新')
    await vi.advanceTimersByTimeAsync(14_000)
    expect(get).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1_000)
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)
    expect(view.get<HTMLInputElement>('[aria-label="搜索问题"]').element.value).toBe('#12')
    expect(view.get<HTMLSelectElement>('[aria-label="状态"]').element.value).toBe('modified')
    expect(view.text()).toContain('页面已刷新')
  })

  it('跨项目列表每 15 秒刷新、保留筛选，并可手动刷新', async () => {
    vi.useFakeTimers()
    const { router, workspace, mountList } = await listContext('/issues?status=closed')
    workspace.user = admin
    workspace.projects = [project, otherProject]
    workspace.projectsLoaded = true
    const projectRequests: string[] = []
    const listRequests: string[] = []
    const rounds = new Map<string, number>()
    vi.spyOn(api, 'GET').mockImplementation((path, options) => {
      if (path === '/api/projects') {
        projectRequests.push(path)
        return Promise.resolve({ response: new Response(), data: [project, otherProject] })
      }
      const pid =
        (options as { params?: { path?: { pid?: string } } } | undefined)?.params?.path?.pid ?? ''
      listRequests.push(pid)
      const round = (rounds.get(pid) ?? 0) + 1
      rounds.set(pid, round)
      return Promise.resolve({
        response: new Response(),
        data: [
          {
            ...bug,
            project_id: pid,
            status: 'closed' as const,
            description: round === 1 ? '页面未更新' : '页面已刷新',
          },
        ],
      })
    })
    const view = mountList()
    await flushPromises()
    await view.get('[aria-label="搜索问题"]').setValue('#12')
    await view.get('[aria-label="优先级"]').setValue('2')
    expect(listRequests).toHaveLength(2)
    expect(view.findAll('.issue-row')).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(14_000)
    expect(listRequests).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(1_000)
    await flushPromises()
    expect(listRequests).toHaveLength(4)
    expect(router.currentRoute.value.query).toEqual({ status: 'closed' })
    expect(view.get<HTMLInputElement>('[aria-label="搜索问题"]').element.value).toBe('#12')
    expect(view.get<HTMLSelectElement>('[aria-label="优先级"]').element.value).toBe('2')
    expect(view.text()).toContain('页面已刷新')
    const refresh = view.findAll('button').find((button) => button.text().trim() === '刷新')
    if (!refresh) throw new Error('缺少刷新按钮')
    await refresh.trigger('click')
    await flushPromises()
    expect(listRequests).toHaveLength(6)
    expect(projectRequests).toEqual([])
    expect(router.currentRoute.value.query).toEqual({ status: 'closed' })
    expect(view.get<HTMLInputElement>('[aria-label="搜索问题"]').element.value).toBe('#12')
    expect(view.findAll('.issue-row')).toHaveLength(2)
  })

  it('成员下拉框独立标记用于手机端占满整行，支持当前用户置顶、别名合并与重名区分', async () => {
    const { workspace, mountList } = await listContext(`/p/${project.id}`)
    workspace.projects = [project]
    workspace.user = { ...admin, name: '张总' }
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: [
        {
          ...bug,
          number: 1,
          reporter_id: admin.id,
          reporter: '旧管理员名',
          updated_at: '2026-01-10T04:00:00Z',
          description: '管理员旧单',
        },
        {
          ...bug,
          number: 2,
          reporter_id: admin.id,
          reporter: '管理员',
          updated_at: '2026-01-11T04:00:00Z',
          description: '管理员新单',
        },
        {
          ...bug,
          number: 3,
          reporter_id: 5,
          reporter: '林岚',
          description: '林岚5提报',
        },
        {
          ...bug,
          number: 4,
          reporter_id: 9,
          reporter: '林岚',
          description: '林岚9提报',
        },
      ],
    })
    const view = mountList(project)
    await flushPromises()
    const memberLabel = view.get('.filter-choice-member')
    const memberSelect = memberLabel.get<HTMLSelectElement>('select[aria-label="成员"]')
    expect(memberSelect.findAll('option').map((option) => option.text())).toEqual([
      '所有成员',
      '张总（我）',
      '林岚 (#5)',
      '林岚 (#9)',
    ])
    await memberSelect.setValue(String(admin.id))
    expect(view.findAll('.issue-row')).toHaveLength(2)
    expect(view.text()).toContain('管理员旧单')
    expect(view.text()).toContain('管理员新单')
    await memberSelect.setValue('9')
    expect(view.findAll('.issue-row')).toHaveLength(1)
    expect(view.text()).toContain('林岚9提报')
    await view.get('.filter-clear').trigger('click')
    expect(memberSelect.element.value).toBe('')
    expect(view.findAll('.issue-row')).toHaveLength(4)
  })
})
