import { RouterLinkStub, enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { api } from '../src/api'
import type { Project, Run } from '../src/api'
import RunRecord from '../src/components/RunRecord.vue'
import { useWorkspace } from '../src/stores/workspace'
import DashboardView from '../src/views/DashboardView.vue'
import RunsView from '../src/views/RunsView.vue'
import { admin, project } from './fixtures'

function response<T>(data: T) {
  return { response: new Response(), data }
}

function historyPage(runs: Run[] = []) {
  return { runs, total: runs.length, running_count: 0, next_before: null }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => {
    resolve = done
  })
  return { promise, resolve }
}

function visibility(state: 'visible' | 'hidden') {
  Object.defineProperty(document, 'visibilityState', { value: state, configurable: true })
}

function count(requests: string[], path: string) {
  return requests.filter((request) => request === path).length
}

async function dashboardContext(projects: Project[] = [project]) {
  const pinia = createPinia()
  const workspace = useWorkspace(pinia)
  workspace.user = admin
  workspace.projects = projects
  workspace.projectsLoaded = true
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', name: 'dashboard', component: DashboardView },
      { path: '/issues', name: 'issues', component: DashboardView },
    ],
  })
  await router.push('/')
  await router.isReady()
  return { pinia, workspace, router }
}

function mountDashboard(context: Awaited<ReturnType<typeof dashboardContext>>) {
  return mount(DashboardView, {
    global: {
      plugins: [context.pinia, context.router],
      stubs: { RouterLink: RouterLinkStub },
    },
  })
}

enableAutoUnmount(afterEach)
afterEach(() => {
  visibility('visible')
  vi.useRealTimers()
  vi.restoreAllMocks()
})

const run: Run = {
  id: 8,
  project_id: project.id,
  number: null,
  platform: 'android',
  stage: 'build',
  result: 'ready',
  branch: 'develop',
  started_at: '2026-12-27T01:00:00Z',
  finished_at: '',
  analysis: '',
  commits: [],
  error: '',
  summary: '',
  tests: [],
}

it('无问题编号的运行在工作台和运行记录中链接到项目预览', async () => {
  vi.spyOn(api, 'GET').mockImplementation((endpoint) =>
    Promise.resolve(
      response(
        endpoint === '/api/runs/page'
          ? { ...historyPage([run]), total: 8, running_count: 2 }
          : [project],
      ),
    ),
  )
  const dashboard = mountDashboard(await dashboardContext())
  const history = mount(RunRecord, {
    props: { run, issueLink: true },
    global: { stubs: { RouterLink: RouterLinkStub } },
  })
  await flushPromises()
  expect(api.GET).toHaveBeenCalledWith(
    '/api/runs/page',
    expect.objectContaining({ params: { query: { limit: 4 } } }),
  )
  expect(dashboard.text()).toContain('2 项运行中')
  const recent = dashboard
    .findAllComponents(RouterLinkStub)
    .find((link) => link.classes().includes('recent-run'))
  const target = { name: 'project-preview', params: { pid: project.id } }
  expect(recent?.props('to')).toEqual(target)
  expect(history.getComponent(RouterLinkStub).props('to')).toEqual(target)
  expect(recent?.text()).toContain('项目预览')
  expect(history.text()).toContain('Android · 主分支预览')
  expect(history.text()).not.toContain('问题 #')
})

describe('工作台刷新', () => {
  beforeEach(() => visibility('visible'))

  it('挂载时重新获取项目和运行记录，每 15 秒轮询，隐藏时暂停、恢复可见立即刷新', async () => {
    vi.useFakeTimers()
    const requests: string[] = []
    vi.spyOn(api, 'GET').mockImplementation((path) => {
      requests.push(path)
      if (path === '/api/projects') return Promise.resolve(response<Project[]>([project]))
      if (path === '/api/runs/page') return Promise.resolve(response(historyPage()))
      return Promise.reject(new Error(`unexpected GET ${path}`))
    })
    mountDashboard(await dashboardContext())
    await flushPromises()
    expect(count(requests, '/api/projects')).toBe(1)
    expect(count(requests, '/api/runs/page')).toBe(1)

    await vi.advanceTimersByTimeAsync(14_000)
    expect(count(requests, '/api/projects')).toBe(1)
    expect(count(requests, '/api/runs/page')).toBe(1)
    await vi.advanceTimersByTimeAsync(1_000)
    await flushPromises()
    expect(count(requests, '/api/projects')).toBe(2)
    expect(count(requests, '/api/runs/page')).toBe(2)

    visibility('hidden')
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(count(requests, '/api/projects')).toBe(2)
    expect(count(requests, '/api/runs/page')).toBe(2)
    await vi.advanceTimersByTimeAsync(30_000)
    expect(count(requests, '/api/projects')).toBe(2)
    expect(count(requests, '/api/runs/page')).toBe(2)

    visibility('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(count(requests, '/api/projects')).toBe(3)
    expect(count(requests, '/api/runs/page')).toBe(3)
    await vi.advanceTimersByTimeAsync(15_000)
    await flushPromises()
    expect(count(requests, '/api/projects')).toBe(4)
    expect(count(requests, '/api/runs/page')).toBe(4)
  })

  it('上一次轮询请求未完成时不会重复发起', async () => {
    vi.useFakeTimers()
    const projects = deferred<ReturnType<typeof response<Project[]>>>()
    const runs = deferred<ReturnType<typeof response<ReturnType<typeof historyPage>>>>()
    const requests: string[] = []
    vi.spyOn(api, 'GET').mockImplementation((path) => {
      requests.push(path)
      if (path === '/api/projects') return projects.promise
      if (path === '/api/runs/page') return runs.promise
      return Promise.reject(new Error(`unexpected GET ${path}`))
    })
    const view = mountDashboard(await dashboardContext())
    await flushPromises()
    expect(count(requests, '/api/projects')).toBe(1)
    expect(count(requests, '/api/runs/page')).toBe(1)

    await vi.advanceTimersByTimeAsync(30_000)
    expect(count(requests, '/api/projects')).toBe(1)
    expect(count(requests, '/api/runs/page')).toBe(1)

    projects.resolve(response<Project[]>([project]))
    runs.resolve(response(historyPage()))
    await flushPromises()
    expect(view.text()).toContain('缺陷流转')
    await vi.advanceTimersByTimeAsync(15_000)
    await flushPromises()
    expect(count(requests, '/api/projects')).toBe(2)
    expect(count(requests, '/api/runs/page')).toBe(2)
  })
})

describe('工作台空状态核对', () => {
  function mockDashboard(
    projects: Project[],
    onProjects?: (round: number) => Promise<ReturnType<typeof response<Project[]>>>,
  ) {
    const requests: string[] = []
    let rounds = 0
    vi.spyOn(api, 'GET').mockImplementation((path) => {
      requests.push(path)
      if (path === '/api/runs/page') return Promise.resolve(response(historyPage()))
      if (path === '/api/projects') {
        rounds++
        return onProjects?.(rounds) ?? Promise.resolve(response<Project[]>(projects))
      }
      return Promise.reject(new Error(`unexpected GET ${path}`))
    })
    return requests
  }

  it('零计数点击先重新读取项目，确认仍为空才提示', async () => {
    const empty = [{ ...project, counts: { closed: 1 } }]
    const requests = mockDashboard(empty)
    const context = await dashboardContext(empty)
    const view = mountDashboard(context)
    await flushPromises()
    await view.get('button[aria-label="待复测，0 条问题"]').trigger('click')
    await flushPromises()
    expect(count(requests, '/api/projects')).toBe(2)
    expect(document.body.querySelector('.toast-region .toast')?.textContent).toContain(
      '没有待复测的问题',
    )
    expect(context.router.currentRoute.value.name).toBe('dashboard')
  })

  it('刷新中点击零计数会等待在途请求，不丢弃点击或重复发请求', async () => {
    const empty = [{ ...project, counts: { closed: 1 } }]
    const pending = deferred<ReturnType<typeof response<Project[]>>>()
    const requests = mockDashboard(empty, () => pending.promise)
    const context = await dashboardContext(empty)
    const view = mountDashboard(context)
    await flushPromises()
    await view.get('button[aria-label="修复中，0 条问题"]').trigger('click')
    expect(count(requests, '/api/projects')).toBe(1)
    pending.resolve(response<Project[]>([{ ...project, counts: { fixing: 1 } }]))
    await vi.waitFor(() => expect(context.router.currentRoute.value.name).toBe('issues'))
    expect(context.router.currentRoute.value.query).toEqual({ status: 'fixing' })
    expect(count(requests, '/api/projects')).toBe(1)
  })

  it('重新读取后已有问题时跳转到对应状态列表', async () => {
    const empty = [{ ...project, counts: { closed: 1 } }]
    const populated = [{ ...project, counts: { retest: 1 } }]
    mockDashboard(empty, (round) =>
      Promise.resolve(response<Project[]>(round === 1 ? empty : populated)),
    )
    const context = await dashboardContext(empty)
    const view = mountDashboard(context)
    await flushPromises()
    await view.get('button[aria-label="待复测，0 条问题"]').trigger('click')
    await vi.waitFor(() => expect(context.router.currentRoute.value.name).toBe('issues'))
    expect(context.router.currentRoute.value.query).toEqual({ status: 'retest' })
  })

  it('重新读取失败时不给出没有问题的提示', async () => {
    const empty = [{ ...project, counts: { closed: 1 } }]
    const requests = mockDashboard(empty, (round) =>
      round === 1
        ? Promise.resolve(response<Project[]>(empty))
        : Promise.reject(new Error('offline')),
    )
    const context = await dashboardContext(empty)
    const view = mountDashboard(context)
    await flushPromises()
    await view.get('button[aria-label="待复测，0 条问题"]').trigger('click')
    await flushPromises()
    expect(count(requests, '/api/projects')).toBe(2)
    expect(document.body.querySelector('.toast-region .toast')?.textContent ?? '').not.toContain(
      '没有待复测的问题',
    )
    expect(context.router.currentRoute.value.name).toBe('dashboard')
  })
})

it('暂停项目的最新合入记录同步刷新，展开的冲突原因和历史记录保留', async () => {
  vi.useFakeTimers()
  const paused = { ...project, enabled: false }
  const merge = {
    ...run,
    id: 172,
    number: 29,
    stage: 'merge',
    result: 'manual',
    error: '合并冲突：page.vue',
  }
  const older = { ...merge, id: 170 }
  const merged = { ...merge, merge_hint: 'manually_merged' as const }
  let current: Run = merge
  vi.spyOn(api, 'GET').mockImplementation((endpoint) =>
    Promise.resolve(
      response(endpoint === '/api/runs/page' ? historyPage([current, older]) : [paused]),
    ),
  )
  const context = await dashboardContext([paused])
  const global = { plugins: [context.pinia, context.router], stubs: { RouterLink: RouterLinkStub } }
  const all = mount(RunsView, { global })
  const single = mount(RunsView, { global, props: { project: paused } })
  const dashboard = mountDashboard(context)
  await flushPromises()
  const details = single.get<HTMLDetailsElement>('details').element
  details.open = true
  expect(single.get('.badge').text()).toBe('待人工确认')
  current = merged
  await vi.advanceTimersByTimeAsync(15_000)
  await flushPromises()
  for (const view of [single, all]) {
    expect(view.get('.badge-positive').text()).toBe('已手动合入')
    expect(view.get('.run-details').text()).toContain('此前未自动合入的原因')
    expect(view.get('.run-details').text()).toContain(merge.error)
    expect(view.findAll('.badge')[1]?.text()).toBe('待人工确认')
  }
  expect(single.get('details').element).toBe(details)
  expect(details.open).toBe(true)
  expect(dashboard.get('.recent-run').text()).toContain('已手动合入')
})

it('运行记录以 ID 翻页，切换项目清空上一项目游标，查看项目页只查询该项目', async () => {
  const context = await dashboardContext()
  const get = vi
    .spyOn(api, 'GET')
    .mockResolvedValueOnce({
      response: new Response(),
      data: { ...historyPage([{ ...run, id: 90 }]), total: 51, next_before: 90 },
    })
    .mockResolvedValueOnce({ response: new Response(), data: { ...historyPage([run]), total: 51 } })
    .mockResolvedValue({ response: new Response(), data: historyPage() })
  const options = {
    global: { plugins: [context.pinia, context.router], stubs: { RouterLink: RouterLinkStub } },
  }
  const view = mount(RunsView, options)
  await flushPromises()
  expect(view.text()).toContain('51 条记录')
  await view.get('.pager button:last-child').trigger('click')
  await flushPromises()
  expect(get).toHaveBeenNthCalledWith(
    2,
    '/api/runs/page',
    expect.objectContaining({ params: { query: { before: 90 } } }),
  )
  expect(view.get('.pager').text()).toContain('第 2 页')
  expect(view.findAll('.run-record')).toHaveLength(1)
  expect(view.text()).toContain('运行 #8')
  await view.get('[aria-label="按项目筛选"]').setValue(project.id)
  await flushPromises()
  expect(get).toHaveBeenLastCalledWith(
    '/api/runs/page',
    expect.objectContaining({ params: { query: { project_id: project.id } } }),
  )
  expect(view.find('.pager').exists()).toBe(false)
  const single = mount(RunsView, { ...options, props: { project } })
  await flushPromises()
  expect(get).toHaveBeenCalledTimes(4)
  expect(single.find('[aria-label="按项目筛选"]').exists()).toBe(false)
  expect(get).toHaveBeenLastCalledWith(
    '/api/runs/page',
    expect.objectContaining({ params: { query: { project_id: project.id } } }),
  )
})

it('运行记录翻页请求期间保留当前列表不闪回加载框，后台静默刷新不禁用分页按钮', async () => {
  vi.useFakeTimers()
  const context = await dashboardContext()
  const manualMergeRun = { ...run, id: 90, stage: 'merge' as const, result: 'manual' as const }
  const firstPage = {
    ...historyPage([manualMergeRun]),
    total: 51,
    next_before: 90 as number | null,
  }
  const silentPending = deferred<ReturnType<typeof response<typeof firstPage>>>()
  const pageTwoPending = deferred<ReturnType<typeof response<typeof firstPage>>>()
  vi.spyOn(api, 'GET')
    .mockResolvedValueOnce(response(firstPage))
    .mockReturnValueOnce(silentPending.promise)
    .mockReturnValueOnce(pageTwoPending.promise)

  const view = mount(RunsView, {
    global: { plugins: [context.pinia, context.router], stubs: { RouterLink: RouterLinkStub } },
  })
  await flushPromises()
  expect(view.findAll('.run-record')).toHaveLength(1)

  // 后台 15 秒静默轮询进行中：分页「下一页」按钮不被禁用闪烁
  await vi.advanceTimersByTimeAsync(15_000)
  await flushPromises()
  expect(view.get('.pager button:last-child').attributes('disabled')).toBeUndefined()
  silentPending.resolve(response(firstPage))
  await flushPromises()

  // 点击下一页等待响应期间：保留上一页记录与总条数，不退回「正在加载运行记录…」
  await view.get('.pager button:last-child').trigger('click')
  await flushPromises()
  expect(view.text()).not.toContain('正在加载运行记录')
  expect(view.text()).toContain('51 条记录')
  expect(view.findAll('.run-record')).toHaveLength(1)
  expect(view.get('.run-results').classes()).toContain('is-stale')
  expect(view.get('.pager button:last-child').attributes('disabled')).toBeDefined()

  pageTwoPending.resolve(response({ ...historyPage([run]), total: 51 }))
  await flushPromises()
  expect(view.get('.run-results').classes()).not.toContain('is-stale')
  expect(view.text()).toContain('运行 #8')
})
