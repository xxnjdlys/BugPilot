import { RouterLinkStub, enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { api } from '../src/api'
import type { BugListItem, Project } from '../src/api'
import FlowRail from '../src/components/FlowRail.vue'
import IssueList from '../src/components/IssueList.vue'
import { buildPageItems, paginationQuery, parsePage, parsePageSize } from '../src/pagination'
import { useWorkspace } from '../src/stores/workspace'
import IssuesView from '../src/views/IssuesView.vue'
import { admin, bug, project, reporter } from './fixtures'

const otherProject = { ...project, id: 'service', name: '消息服务' }

function page(bugs: BugListItem[]) {
  return {
    bugs,
    available: bugs.length,
    total: bugs.length,
    reporters: Object.fromEntries(bugs.map(({ reporter_id, reporter }) => [reporter_id, reporter])),
    next_cursor: '',
  }
}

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
  it('首次刷新也只闪烁状态变化的行，逐字盖章时保留完整读屏文本', async () => {
    vi.useFakeTimers()
    const other = { ...bug, project_id: otherProject.id }
    const list = mount(IssueList, {
      props: { issues: [bug, other] },
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    expect(list.find('.is-flash, .stamp-chars').exists()).toBe(false)

    const changed = { ...bug, status: 'retest' as const }
    await list.setProps({ issues: [other, changed] })
    expect(list.findAll('.is-flash')).toHaveLength(1)
    const row = list.get('.is-flash')
    expect(row.get('[role="status"]').attributes('aria-label')).toBe('待复测')
    expect(row.get('.stamp-chars').attributes('aria-hidden')).toBe('true')
    expect(row.findAll('.stamp-chars b').map((char) => char.text())).toEqual(['待', '复', '测'])

    await vi.advanceTimersByTimeAsync(900)
    expect(list.find('.is-flash, .stamp-chars').exists()).toBe(false)
    await list.setProps({ issues: [changed, other] })
    expect(list.find('.is-flash, .stamp-chars').exists()).toBe(false)
  })

  it('仅在已关闭问题的提报人后显示合入提示，模块仍可搜索', async () => {
    const closed = { ...bug, status: 'closed' as const, module: '订单' }
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: page([
        { ...closed, merge_hint: 'manual' },
        { ...closed, number: 13, merge_hint: 'waiting' },
        { ...closed, number: 14 },
        { ...bug, number: 15, merge_hint: 'manual' },
      ]),
    })
    const { mountList } = await listContext(`/p/${project.id}`)
    const view = mountList(project)
    await flushPromises()
    expect(view.findAll('.issue-meta').map((meta) => meta.text())).toEqual([
      reporter.name + '未自动合入',
      reporter.name + '等待合入',
      reporter.name,
      reporter.name,
    ])
    expect(view.findAll('.issue-reporter + .issue-merge svg')).toHaveLength(2)
    expect(view.findAll('.badge-closed')).toHaveLength(3)
    await view.get('[aria-label="搜索问题"]').setValue('订单')
    expect(view.findAll('.issue-row')).toHaveLength(3)
  })

  it('仅在已修改问题的提报人后显示预览与构建提示，保留主状态徽章', async () => {
    const modified = { ...bug, status: 'modified' as const }
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: page([
        { ...modified, number: 21, preview_hint: { state: 'failed', channel: 'wechat', count: 1 } },
        {
          ...modified,
          number: 22,
          preview_hint: { state: 'building', channel: 'android', count: 1 },
        },
        { ...modified, number: 23, preview_hint: { state: 'queued', channel: 'ios', count: 1 } },
        {
          ...modified,
          number: 24,
          preview_hint: { state: 'failed', channel: 'multi', count: 2 },
        },
        { ...modified, number: 25 },
        {
          ...bug,
          status: 'retest',
          number: 26,
          preview_hint: { state: 'failed', channel: 'preview', count: 1 },
        },
      ]),
    })
    const { mountList } = await listContext(`/p/${project.id}`)
    const view = mountList(project)
    await flushPromises()
    expect(view.findAll('.issue-meta').map((meta) => meta.text())).toEqual([
      reporter.name + '微信预览失败',
      reporter.name + 'Android 构建中',
      reporter.name + 'iOS 排队构建',
      reporter.name + '2 端预览失败',
      reporter.name,
      reporter.name,
    ])
    expect(view.findAll('.issue-reporter + .issue-preview-hint svg')).toHaveLength(4)
    expect(view.findAll('.issue-preview-hint.is-building')).toHaveLength(1)
    expect(view.findAll('.issue-preview-hint.is-queued')).toHaveLength(1)
    expect(view.findAll('.badge-modified')).toHaveLength(5)
  })

  it('同时按编号、状态、优先级与成员筛选，并能重置', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: page([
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
      ]),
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
      data: page([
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
      ]),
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
      Promise.resolve({ response: new Response(), data: page([]) }),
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
      .mockResolvedValueOnce({ response: new Response(), data: page([]) })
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
    const get = vi.spyOn(api, 'GET').mockResolvedValueOnce({
      response: new Response(),
      data: page([
        { ...bug, status: 'closed' },
        { ...bug, number: bug.number + 1 },
        { ...bug, project_id: otherProject.id, status: 'closed' },
      ]),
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
    expect(get).toHaveBeenCalledTimes(1)
    expect(get).toHaveBeenCalledWith(
      '/api/bugs',
      expect.objectContaining({ params: { query: { limit: 10 } } }),
    )
  })

  it('跨项目列表支持 /issues?status=open 初始筛选及空态文案', async () => {
    const { workspace, mountList } = await listContext('/issues?status=open')
    workspace.projects = [project]
    workspace.projectsLoaded = true
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: page([{ ...bug, status: 'closed' }]),
    })
    const view = mountList()
    await flushPromises()
    expect(view.get<HTMLSelectElement>('[aria-label="状态"]').element.value).toBe('open')
    expect(view.get('.empty-state').text()).toContain('没有未关闭的问题')
    expect(view.get('.empty-state').text()).toContain('当前可见项目里没有未关闭的问题。')
  })

  it('跨项目请求失败时显示错误，重试后仍保持 URL 筛选', async () => {
    const { workspace, mountList } = await listContext('/issues?status=closed')
    workspace.user = admin
    workspace.projects = [project, otherProject]
    workspace.projectsLoaded = true
    const data = [{ ...bug, status: 'closed' as const }]
    const get = vi
      .spyOn(api, 'GET')
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ response: new Response(), data: page(data) })
    const view = mountList()
    await flushPromises()
    expect(view.get('[role=alert]').text()).toContain('无法连接')
    expect(view.find('.empty-state').exists()).toBe(false)
    await view.get('[role=alert] button').trigger('click')
    await flushPromises()
    expect(view.get<HTMLSelectElement>('[aria-label="状态"]').element.value).toBe('closed')
    expect(view.findAll('.issue-row')).toHaveLength(1)
    expect(get).toHaveBeenCalledTimes(2)
  })
})

describe('问题列表自动刷新', () => {
  it('暂停项目的已关闭问题从未自动合入刷新为已手动合入', async () => {
    vi.useFakeTimers()
    const closed = { ...bug, status: 'closed' as const }
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({
        response: new Response(),
        data: page([{ ...closed, merge_hint: 'manual' }]),
      })
      .mockResolvedValueOnce({
        response: new Response(),
        data: page([{ ...closed, merge_hint: 'manually_merged' }]),
      })
    const { mountList } = await listContext(`/p/${project.id}`)
    const view = mountList({ ...project, enabled: false })
    await flushPromises()
    expect(view.get('.issue-merge').text()).toBe('未自动合入')
    await vi.advanceTimersByTimeAsync(15_000)
    expect(view.get('.issue-merge.is-merged').text()).toBe('已手动合入')
    expect(view.get('.badge-closed').text()).toBe('已关闭')
  })

  it('跨项目同号问题等待合入后，自动刷新分别清除提示和转为未自动合入', async () => {
    vi.useFakeTimers()
    const { workspace, mountList } = await listContext('/issues')
    workspace.projects = [project, otherProject]
    workspace.projectsLoaded = true
    const first = { ...bug, status: 'closed' as const }
    const second = { ...first, project_id: otherProject.id }
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({
        response: new Response(),
        data: page([
          { ...first, merge_hint: 'waiting' },
          { ...second, merge_hint: 'waiting' },
        ]),
      })
      .mockResolvedValueOnce({
        response: new Response(),
        data: page([first, { ...second, merge_hint: 'manual' }]),
      })
    const view = mountList()
    await flushPromises()
    expect(view.findAll('.issue-merge').map((hint) => hint.text())).toEqual([
      '等待合入',
      '等待合入',
    ])
    await vi.advanceTimersByTimeAsync(15_000)
    await flushPromises()
    const rows = view.findAll('.issue-meta')
    expect(rows[0]?.find('.issue-merge').exists()).toBe(false)
    expect(rows[0]?.get('.issue-project').text()).toBe(project.name)
    expect(rows[1]?.get('.issue-reporter + .issue-merge').text()).toBe('未自动合入')
    expect(rows[1]?.get('.issue-merge + .issue-project').text()).toBe(otherProject.name)
    expect(get).toHaveBeenCalledTimes(2)
    expect(get).toHaveBeenNthCalledWith(2, '/api/bugs', expect.anything())
  })

  it('项目内列表每 15 秒刷新并保留筛选', async () => {
    vi.useFakeTimers()
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({
        response: new Response(),
        data: page([{ ...bug, description: '页面未更新' }]),
      })
      .mockResolvedValueOnce({
        response: new Response(),
        data: page([{ ...bug, description: '页面已刷新' }]),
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
    vi.spyOn(api, 'GET').mockImplementation((path) => {
      if (path === '/api/projects') {
        projectRequests.push(path)
        return Promise.resolve({ response: new Response(), data: [project, otherProject] })
      }
      listRequests.push(path)
      return Promise.resolve({
        response: new Response(),
        data: page(
          [project, otherProject].map(({ id }) => ({
            ...bug,
            project_id: id,
            status: 'closed' as const,
            description: listRequests.length === 1 ? '页面未更新' : '页面已刷新',
          })),
        ),
      })
    })
    const view = mountList()
    await flushPromises()
    await view.get('[aria-label="搜索问题"]').setValue('#12')
    await view.get('[aria-label="优先级"]').setValue('2')
    expect(listRequests).toEqual(Array(1).fill('/api/bugs'))
    expect(view.findAll('.issue-row')).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(14_000)
    expect(listRequests).toEqual(Array(1).fill('/api/bugs'))
    await vi.advanceTimersByTimeAsync(1_000)
    await flushPromises()
    expect(listRequests).toEqual(Array(2).fill('/api/bugs'))
    expect(router.currentRoute.value.query).toEqual({ status: 'closed' })
    expect(view.get<HTMLInputElement>('[aria-label="搜索问题"]').element.value).toBe('#12')
    expect(view.get<HTMLSelectElement>('[aria-label="优先级"]').element.value).toBe('2')
    expect(view.text()).toContain('页面已刷新')
    const refresh = view.findAll('button').find((button) => button.text().trim() === '刷新')
    if (!refresh) throw new Error('缺少刷新按钮')
    await refresh.trigger('click')
    await flushPromises()
    expect(listRequests).toEqual(Array(3).fill('/api/bugs'))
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
      data: page([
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
      ]),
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

describe('分页纯函数与页码折叠', () => {
  it('按固定最多 7 槽位生成页码与首尾省略号，安全解析路由分页参数', () => {
    expect(buildPageItems(1, 1)).toEqual([1])
    expect(buildPageItems(3, 7)).toEqual([1, 2, 3, 4, 5, 6, 7])
    expect(buildPageItems(1, 20)).toEqual([1, 2, 3, 4, 5, 'ellipsis-end', 20])
    expect(buildPageItems(4, 20)).toEqual([1, 2, 3, 4, 5, 'ellipsis-end', 20])
    expect(buildPageItems(5, 20)).toEqual([1, 'ellipsis-start', 4, 5, 6, 'ellipsis-end', 20])
    expect(buildPageItems(16, 20)).toEqual([1, 'ellipsis-start', 15, 16, 17, 'ellipsis-end', 20])
    expect(buildPageItems(17, 20)).toEqual([1, 'ellipsis-start', 16, 17, 18, 19, 20])
    expect(buildPageItems(20, 20)).toEqual([1, 'ellipsis-start', 16, 17, 18, 19, 20])

    expect(parsePage(undefined)).toBe(1)
    expect(parsePage('0')).toBe(1)
    expect(parsePage('-3')).toBe(1)
    expect(parsePage('10001')).toBe(1)
    expect(parsePage('abc')).toBe(1)
    expect(parsePage(['3', '4'])).toBe(3)

    expect(parsePageSize(undefined)).toBe(10)
    expect(parsePageSize('20')).toBe(10)
    expect(parsePageSize('50')).toBe(50)
    expect(parsePageSize('100')).toBe(100)
    expect(paginationQuery(1, 10)).toEqual({})
    expect(paginationQuery(3, 50)).toEqual({ page: '3', size: '50' })
  })
})

describe('分页查询', () => {
  const tenBugs = Array.from({ length: 10 }, (_, index) => ({
    ...bug,
    number: 100 - index,
    description: `首屏问题 ${index + 1}`,
  }))
  const first = {
    ...page(tenBugs),
    reporters: { [admin.id]: admin.name, [reporter.id]: reporter.name },
    total: 51,
    available: 53,
    next_cursor: 'page-two',
  }
  const second = {
    ...first,
    bugs: Array.from({ length: 10 }, (_, index) => ({
      ...bug,
      number: 90 - index,
      description: `次页问题 ${index + 1}`,
    })),
    next_cursor: 'page-three',
  }
  const last = {
    ...first,
    bugs: [{ ...bug, number: 1, description: '较早的问题' }],
    next_cursor: '',
  }
  it.each([401, 403, 404])('刷新返回 %i 后重试等待期间不能重新显示旧问题', async (status) => {
    const { mountList } = await listContext(`/p/${project.id}`)
    let finish!: (result: { response: Response; data: typeof last }) => void
    const retry = new Promise<{ response: Response; data: typeof last }>((resolve) => {
      finish = resolve
    })
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: first })
      .mockResolvedValueOnce({ response: new Response(null, { status }), error: {} })
      .mockReturnValueOnce(retry)
    const view = mountList(project)
    await flushPromises()
    expect(view.get('.issue-row').text()).toContain('首屏问题 1')
    await view.get('.panel-head button').trigger('click')
    await flushPromises()
    await view.get('[role=alert] button').trigger('click')
    await flushPromises()
    expect(view.find('.issue-row').exists()).toBe(false)
    expect(view.text()).not.toContain('53 条')
    finish({ response: new Response(), data: last })
    await flushPromises()
    expect(view.get('.issue-row').text()).toContain('较早的问题')
  })

  it('默认每页 10 条，支持上一页、下一页、页码直跳及 10/50/100 切换，筛选自动重置页码', async () => {
    const { router, workspace, mountList } = await listContext('/issues?status=open')
    workspace.projects = [{ ...project, counts: { modified: 51 } }, otherProject]
    workspace.projectsLoaded = true
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: first })
      .mockResolvedValueOnce({ response: new Response(), data: second })
      .mockResolvedValueOnce({ response: new Response(), data: last })
      .mockResolvedValueOnce({ response: new Response(), data: first })
      .mockResolvedValueOnce({
        response: new Response(),
        data: { ...first, bugs: tenBugs, total: 51, available: 53 },
      })
      .mockResolvedValueOnce({
        response: new Response(),
        data: { ...first, bugs: tenBugs, total: 51, available: 53 },
      })
      .mockResolvedValueOnce({ response: new Response(), data: first })
      .mockResolvedValueOnce({ response: new Response(), data: second })
      .mockResolvedValue({ response: new Response(), data: { ...last, total: 1 } })
    const view = mountList()
    await flushPromises()
    expect(view.text()).toContain('51 条问题')
    const query = { status: 'open', limit: 10, q: '' }
    const expectPage = (params: object) =>
      expect(get).toHaveBeenLastCalledWith(
        '/api/bugs',
        expect.objectContaining({ params: { query: params } }),
      )
    expectPage(query)
    expect(view.get('[aria-label="成员"]').text()).toContain(admin.name)
    const pager = () => view.get('.issue-pager')
    expect(pager().text()).toContain('第 1–10 条，共 51 条')
    expect(pager().get('button[aria-current="page"]').text()).toBe('1')
    expect(pager().get('.pager-step:first-child').attributes('disabled')).toBeDefined()

    // 下一页 → 第 2 页
    await pager().get('.pager-step:last-child').trigger('click')
    await flushPromises()
    expectPage({ ...query, page: 2 })
    expect(router.currentRoute.value.query).toEqual({ status: 'open', page: '2' })
    expect(pager().text()).toContain('第 11–20 条，共 51 条')
    expect(pager().get('button[aria-current="page"]').text()).toBe('2')

    // 按页码按钮直接跳到第 6 页（末页）
    await pager().get('button[aria-label="第 6 页"]').trigger('click')
    await flushPromises()
    expectPage({ ...query, page: 6 })
    expect(router.currentRoute.value.query).toEqual({ status: 'open', page: '6' })
    expect(pager().text()).toContain('第 51–51 条，共 51 条')
    expect(pager().get('.pager-step:last-child').attributes('disabled')).toBeDefined()
    expect(view.get('.issue-row').text()).toContain('较早的问题')
    const detailLink = view
      .findAllComponents(RouterLinkStub)
      .find((link) => link.classes('issue-row'))
    expect(detailLink?.props('to')).toEqual({
      name: 'issue',
      params: { pid: project.id, number: 1 },
      query: { from: 'issues', status: 'open', page: '6' },
    })

    // 按页码跳回第 1 页，URL 移除默认 page
    await pager().get('button[aria-label="第 1 页"]').trigger('click')
    await flushPromises()
    expectPage(query)
    expect(router.currentRoute.value.query).toEqual({ status: 'open' })

    // 切换每页条数为 50，再切换为 100（只剩 1 页时底部分页栏仍保留，可随时切回）
    const sizeSelect = () => pager().get<HTMLSelectElement>('select[aria-label="每页显示条数"]')
    expect(
      sizeSelect()
        .findAll('option')
        .map((o) => o.text()),
    ).toEqual(['10 条 / 页', '50 条 / 页', '100 条 / 页'])
    await sizeSelect().setValue('50')
    await flushPromises()
    expectPage({ status: 'open', limit: 50, q: '' })
    expect(router.currentRoute.value.query).toEqual({ status: 'open', size: '50' })

    await sizeSelect().setValue('100')
    await flushPromises()
    expect(get).toHaveBeenLastCalledWith(
      '/api/bugs',
      expect.objectContaining({ params: { query: { limit: 100 } } }),
    )
    expect(router.currentRoute.value.query).toEqual({ status: 'open', size: '100' })
    expect(view.find('.issue-pager').exists()).toBe(true)

    // 切回 10 条/页后翻到第 2 页，再修改筛选条件自动重置到第 1 页
    await sizeSelect().setValue('10')
    await flushPromises()
    await pager().get('.pager-step:last-child').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ status: 'open', page: '2' })
    await view.get('[aria-label="成员"]').setValue(String(admin.id))
    await flushPromises()
    expectPage({ ...query, reporter_id: admin.id })
    expect(router.currentRoute.value.query).toEqual({ status: 'open' })
  })

  it('直接打开带 page 与 size 查询参数的链接时保持初始分页状态，空列表隐藏分页栏', async () => {
    const { workspace, mountList } = await listContext('/issues?status=closed&page=2&size=50')
    workspace.projects = [{ ...project, counts: { closed: 80 } }]
    workspace.projectsLoaded = true
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({
        response: new Response(),
        data: { ...last, total: 80, available: 80 },
      })
      .mockResolvedValueOnce({
        response: new Response(),
        data: { ...page([]), total: 0, available: 80 },
      })
    const view = mountList()
    await flushPromises()
    expect(get).toHaveBeenCalledWith(
      '/api/bugs',
      expect.objectContaining({
        params: { query: { status: 'closed', q: '', limit: 50, page: 2 } },
      }),
    )
    expect(view.get('.issue-pager').text()).toContain('第 51–80 条，共 80 条')
    await view.get('[aria-label="优先级"]').setValue('0')
    await flushPromises()
    expect(view.find('.issue-pager').exists()).toBe(false)
  })

  it('项目内搜索合并连续输入，过期响应不能覆盖新筛选或重建旧成员选项', async () => {
    vi.useFakeTimers()
    const { mountList } = await listContext(`/p/${project.id}`)
    let finish!: (result: { response: Response; data: typeof first }) => void
    const outdated = new Promise<{ response: Response; data: typeof first }>((resolve) => {
      finish = resolve
    })
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: first })
      .mockReturnValueOnce(outdated)
      .mockResolvedValueOnce({
        response: new Response(),
        data: { ...last, total: 1, reporters: { [reporter.id]: reporter.name } },
      })
    const view = mountList(project)
    await flushPromises()
    const search = view.get('[aria-label="搜索问题"]')
    await search.setValue('C')
    await search.setValue('C++')
    await vi.advanceTimersByTimeAsync(249)
    expect(get).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(get).toHaveBeenCalledTimes(2)
    expect(view.get('[aria-label="搜索问题"]').element).toBe(search.element)
    await view.get('[aria-label="状态"]').setValue('modified')
    await flushPromises()
    expect(get).toHaveBeenLastCalledWith(
      '/api/bugs',
      expect.objectContaining({
        params: {
          query: {
            project_id: project.id,
            status: 'modified',
            q: 'c++',
            limit: 10,
          },
        },
      }),
    )
    finish({ response: new Response(), data: first })
    await flushPromises()
    expect(view.get('.issue-row').text()).toContain('较早的问题')
    expect(view.get('[aria-label="成员"]').text()).not.toContain(admin.name)
    expect(view.text()).toContain('匹配 1 / 53 条')
  })

  it('服务端筛选失败后隐藏旧问题和成员，仍能清空条件重新读取', async () => {
    const { mountList } = await listContext(`/p/${project.id}`)
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: first })
      .mockResolvedValueOnce({
        response: new Response(null, { status: 404 }),
        error: { detail: '项目不存在或未获邀请' },
      })
      .mockResolvedValueOnce({ response: new Response(), data: page([bug]) })
    const view = mountList(project)
    await flushPromises()
    await view.get('[aria-label="成员"]').setValue(String(admin.id))
    await flushPromises()
    expect(view.get('[role=alert]').text()).toContain('未获邀请')
    expect(view.find('.issue-row').exists()).toBe(false)
    expect(view.get('[aria-label="成员"]').text()).not.toContain(admin.name)
    expect(view.get('[aria-label="搜索问题"]').attributes('maxlength')).toBe('12000')
    await view.get('.filter-clear').trigger('click')
    await flushPromises()
    expect(get).toHaveBeenLastCalledWith(
      '/api/bugs',
      expect.objectContaining({ params: { query: { project_id: project.id, limit: 10 } } }),
    )
    expect(view.get('.issue-row').text()).toContain(bug.description)
  })

  it('深页轮询后若总条数缩水越界，自动回退至有效末页重新读取', async () => {
    vi.useFakeTimers()
    const { mountList } = await listContext(`/p/${project.id}`)
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: first })
      .mockResolvedValueOnce({ response: new Response(), data: last })
      .mockResolvedValueOnce({
        response: new Response(),
        data: { ...page([]), available: 15, total: 15 },
      })
      .mockResolvedValueOnce({
        response: new Response(),
        data: { ...second, bugs: second.bugs.slice(0, 5), available: 15, total: 15 },
      })
    const view = mountList(project)
    await flushPromises()
    await view.get('.issue-pager button[aria-label="第 6 页"]').trigger('click')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(15_000)
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(4)
    expect(get).toHaveBeenNthCalledWith(
      3,
      '/api/bugs',
      expect.objectContaining({
        params: { query: { project_id: project.id, limit: 10, page: 6 } },
      }),
    )
    expect(get).toHaveBeenLastCalledWith(
      '/api/bugs',
      expect.objectContaining({
        params: { query: { project_id: project.id, limit: 10, page: 2 } },
      }),
    )
    expect(view.get('.issue-pager button[aria-current="page"]').text()).toBe('2')
    expect(view.get('.issue-pager').text()).toContain('第 11–15 条，共 15 条')
  })

  it('切换分页与手动刷新期间保留当前列表、计数与分页栏，不闪回加载占位框', async () => {
    const { mountList } = await listContext(`/p/${project.id}`)
    let finishSecond!: (result: { response: Response; data: typeof second }) => void
    const pendingSecond = new Promise<{ response: Response; data: typeof second }>((resolve) => {
      finishSecond = resolve
    })
    let finishRefresh!: (result: { response: Response; data: typeof second }) => void
    const pendingRefresh = new Promise<{ response: Response; data: typeof second }>((resolve) => {
      finishRefresh = resolve
    })
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: first })
      .mockReturnValueOnce(pendingSecond)
      .mockReturnValueOnce(pendingRefresh)

    const view = mountList(project)
    await flushPromises()
    expect(view.findAll('.issue-row')).toHaveLength(10)
    expect(view.text()).toContain('共 53 条')

    // 切换到第 2 页：请求未完成期间列表行、标题计数与分页栏均保持挂载，高度不塌缩
    await view.get('.issue-pager button[aria-label="第 2 页"]').trigger('click')
    await flushPromises()
    expect(view.text()).not.toContain('正在加载问题')
    expect(view.text()).toContain('共 53 条')
    expect(view.findAll('.issue-row')).toHaveLength(10)
    expect(view.get('.issue-results').classes()).toContain('is-stale')
    expect(view.get('.issue-results').attributes('aria-busy')).toBe('true')
    expect(view.get('.issue-pager button[aria-current="page"]').text()).toBe('2')
    expect(
      view.get('.issue-pager button[aria-label="第 3 页"]').attributes('disabled'),
    ).toBeUndefined()

    finishSecond({ response: new Response(), data: second })
    await flushPromises()
    expect(view.get('.issue-results').classes()).not.toContain('is-stale')
    expect(view.get('.issue-results').attributes('aria-busy')).toBeUndefined()
    expect(view.get('.issue-row').text()).toContain('次页问题 1')

    // 同页点击「刷新」：保留当前第 2 页列表与分页栏，不标记跨页 stale
    await view.get('.panel-head button').trigger('click')
    await flushPromises()
    expect(view.text()).not.toContain('正在加载问题')
    expect(view.findAll('.issue-row')).toHaveLength(10)
    expect(view.get('.issue-results').classes()).not.toContain('is-stale')
    expect(view.get('.issue-results').attributes('aria-busy')).toBe('true')

    finishRefresh({ response: new Response(), data: second })
    await flushPromises()
    expect(view.get('.issue-results').attributes('aria-busy')).toBeUndefined()
  })

  it('跨页请求失败后清除上一页过渡数据，重试等待期间不回显旧页', async () => {
    const { mountList } = await listContext(`/p/${project.id}`)
    let finishRetry!: (result: { response: Response; data: typeof second }) => void
    const retry = new Promise<{ response: Response; data: typeof second }>((resolve) => {
      finishRetry = resolve
    })
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: first })
      .mockRejectedValueOnce(new Error('offline'))
      .mockReturnValueOnce(retry)

    const view = mountList(project)
    await flushPromises()
    await view.get('.issue-pager button[aria-label="第 2 页"]').trigger('click')
    await flushPromises()
    expect(view.get('[role=alert]').text()).toContain('无法连接')
    expect(view.find('.issue-row').exists()).toBe(false)

    await view.get('[role=alert] button').trigger('click')
    await flushPromises()
    expect(view.find('.issue-row').exists()).toBe(false)
    expect(view.text()).toContain('正在加载问题')

    finishRetry({ response: new Response(), data: second })
    await flushPromises()
    expect(view.get('.issue-row').text()).toContain('次页问题 1')
  })

  it('首条问题在吸顶栏下方可见时翻页不强制滚动，滚出吸顶栏上方后才回滚面板顶部', async () => {
    const topbar = document.createElement('header')
    topbar.className = 'topbar'
    topbar.getBoundingClientRect = () => ({ bottom: 56 }) as DOMRect
    document.body.appendChild(topbar)
    try {
      const { mountList } = await listContext(`/p/${project.id}`)
      vi.spyOn(api, 'GET')
        .mockResolvedValueOnce({ response: new Response(), data: first })
        .mockResolvedValueOnce({ response: new Response(), data: second })
        .mockResolvedValueOnce({ response: new Response(), data: first })

      const view = mountList(project)
      await flushPromises()
      const panel = view.get('.panel').element as HTMLElement
      const scrollSpy = vi.fn()
      panel.scrollIntoView = scrollSpy

      let firstRowBottom = 120
      const firstRow = () => view.get('.issue-row').element as HTMLElement
      firstRow().getBoundingClientRect = () => ({ bottom: firstRowBottom }) as DOMRect

      await view.get('.issue-pager button[aria-label="第 2 页"]').trigger('click')
      await flushPromises()
      expect(scrollSpy).not.toHaveBeenCalled()

      firstRowBottom = 40
      firstRow().getBoundingClientRect = () => ({ bottom: firstRowBottom }) as DOMRect
      await view.get('.issue-pager button[aria-label="第 1 页"]').trigger('click')
      await flushPromises()
      expect(scrollSpy).toHaveBeenCalledTimes(1)
      expect(scrollSpy).toHaveBeenCalledWith({ block: 'start' })
    } finally {
      topbar.remove()
    }
  })
})
