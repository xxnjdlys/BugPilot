import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { api } from '../src/api'
import type { User } from '../src/api'
import ScanCountdown from '../src/components/ScanCountdown.vue'
import WorkspaceShell from '../src/components/WorkspaceShell.vue'
import { admin, reporter } from './fixtures'

const start = Date.parse('2026-12-21T08:00:00Z')

function scanAt(seconds: number, options: { running?: boolean; serverOffsetSec?: number } = {}) {
  const { running = false, serverOffsetSec = 0 } = options
  return {
    data: {
      next_scan_at: new Date(start + seconds * 1000).toISOString(),
      server_time: new Date(Date.now() + serverOffsetSec * 1000).toISOString(),
      running,
    },
    response: new Response(),
  }
}

function visibility(state: 'visible' | 'hidden') {
  Object.defineProperty(document, 'visibilityState', { value: state, configurable: true })
  document.dispatchEvent(new Event('visibilitychange'))
}

// jsdom 没有 matchMedia；顶栏只用 matches 与 change 事件。
function matchMedia(matches: boolean) {
  return (query: string) => ({
    matches,
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  })
}

async function mountShell(user: User, path = '/', phone = false) {
  vi.stubGlobal('matchMedia', matchMedia(phone))
  const component = { template: '<div />' }
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', name: 'dashboard', component },
      { path: '/runs', name: 'runs', component },
      { path: '/settings/agents', name: 'settings-agents', component },
      {
        path: '/p/:pid',
        component,
        children: [
          { path: '', name: 'project', component },
          { path: 'runs', name: 'project-runs', component },
          { path: 'settings', name: 'settings', component },
        ],
      },
    ],
  })
  await router.push(path)
  return {
    view: mount(WorkspaceShell, { props: { user }, global: { plugins: [createPinia(), router] } }),
    router,
  }
}

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(start)
  visibility('visible')
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('工作台自动扫描倒计时', () => {
  it('每秒在本地更新，到期时先按 3 秒短轮询，拿到新一轮后恢复倒计时', async () => {
    const get = vi
      .spyOn(api, 'GET')
      .mockImplementationOnce(async () => scanAt(2))
      .mockImplementationOnce(async () => scanAt(2))
      .mockImplementation(async () => scanAt(60))
    const view = mount(ScanCountdown)
    expect(view.get('[role="timer"]').attributes('aria-label')).toContain('读取中')
    await flushPromises()
    expect(view.get('.scan-face').text()).toBe('00:02')
    expect(get).toHaveBeenCalledWith(
      '/api/scan-schedule',
      expect.objectContaining({ cache: 'no-store' }),
    )
    await vi.advanceTimersByTimeAsync(1000)
    expect(view.get('.scan-face').text()).toBe('00:01')
    expect(get).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1000)
    expect(view.get('.scan-face').text()).toBe('等待扫描')
    expect(get).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(3_000)
    expect(view.get('.scan-face').text()).toBe('00:55')
    expect(get).toHaveBeenCalledTimes(3)
  })

  it('后台执行中且已到期时显示执行中，30 秒后退避为 15 秒轮询', async () => {
    const get = vi.spyOn(api, 'GET').mockImplementation(async () => scanAt(0, { running: true }))
    const view = mount(ScanCountdown)
    await flushPromises()
    expect(view.get('.scan-face').text()).toBe('执行中')
    expect(view.get('[role="timer"]').attributes('aria-label')).toContain('执行中')
    expect(get).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(3_000)
    expect(get).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(27_000)
    const callsAt30s = get.mock.calls.length
    await vi.advanceTimersByTimeAsync(12_000)
    expect(get).toHaveBeenCalledTimes(callsAt30s)
    await vi.advanceTimersByTimeAsync(3_000)
    expect(get).toHaveBeenCalledTimes(callsAt30s + 1)
  })

  it('按服务端时间校准本地时钟偏差，避免提前归零', async () => {
    // 本地时钟比服务端快 10 秒：due 距离本地还有 5 秒，但距离服务端还有 15 秒。
    vi.spyOn(api, 'GET').mockResolvedValue(scanAt(5, { serverOffsetSec: -10 }))
    const view = mount(ScanCountdown)
    await flushPromises()
    expect(view.get('.scan-face').text()).toBe('00:15')
  })

  it('读取失败显示时间未获取，隐藏时不轮询，返回页面后恢复', async () => {
    const get = vi
      .spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(null, { status: 500 }) })
      .mockImplementation(async () => scanAt(7200))
    const view = mount(ScanCountdown)
    await flushPromises()
    expect(view.get('.scan-face').text()).toBe('时间未获取')
    visibility('hidden')
    await vi.advanceTimersByTimeAsync(60_000)
    expect(get).toHaveBeenCalledTimes(1)
    visibility('visible')
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)
    expect(view.get('.scan-face').text()).toBe('01:59:00')
    expect(view.get('[role="timer"]').attributes('aria-label')).toContain('1 小时 59 分 0 秒')
  })

  it.each([admin, reporter])('$name 在工作台看到站牌，离开后停止轮询', async (user) => {
    const get = vi.spyOn(api, 'GET').mockResolvedValue(scanAt(1800))
    const { view, router } = await mountShell(user)
    await flushPromises()
    const timer = view.get('.topbar [role="timer"]')
    expect(timer.get('.scan-face').text()).toBe('30:00')
    expect(timer.element.nextElementSibling?.textContent).toBe('提报 · Agent 修复 · 复测')
    expect(get).toHaveBeenCalledWith('/api/scan-schedule', expect.anything())
    await router.push('/runs')
    expect(view.find('[role="timer"]').exists()).toBe(false)
    await vi.advanceTimersByTimeAsync(60_000)
    expect(get).toHaveBeenCalledTimes(1)
  })

  it('项目内各页在同一位置看到站牌，回到全局页面后停止轮询', async () => {
    const get = vi.spyOn(api, 'GET').mockResolvedValue(scanAt(1800))
    const { view, router } = await mountShell(admin, '/p/P0001')
    await flushPromises()
    const timer = view.get('.topbar [role="timer"]')
    expect(timer.get('.scan-face').text()).toBe('30:00')
    expect(timer.element.nextElementSibling?.textContent).toBe('提报 · Agent 修复 · 复测')
    expect(view.get('.topbar').classes()).toContain('topbar-with-countdown')
    for (const path of ['/p/P0001/runs', '/p/P0001/settings', '/p/P0002']) {
      await router.push(path)
      expect(view.find('.topbar [role="timer"]').exists()).toBe(true)
    }
    for (const path of ['/runs', '/settings/agents']) {
      await router.push(path)
      expect(view.find('[role="timer"]').exists()).toBe(false)
    }
    await vi.advanceTimersByTimeAsync(60_000)
    expect(get).toHaveBeenCalledTimes(1)
  })

  it('手机宽度的项目内各页不放站牌也不请求，工作台照常显示', async () => {
    const get = vi.spyOn(api, 'GET').mockResolvedValue(scanAt(1800))
    const { view, router } = await mountShell(admin, '/p/P0001', true)
    await flushPromises()
    expect(view.find('[role="timer"]').exists()).toBe(false)
    expect(view.get('.topbar').classes()).not.toContain('topbar-with-countdown')
    expect(get).not.toHaveBeenCalled()
    await router.push('/')
    await flushPromises()
    expect(view.get('.topbar [role="timer"] .scan-face').text()).toBe('30:00')
    expect(get).toHaveBeenCalledTimes(1)
  })

  it('隔离预览不加载扫描时间', async () => {
    const get = vi.spyOn(api, 'GET')
    const { view, router } = await mountShell({ ...admin, preview: true })
    expect(view.find('[role="timer"]').exists()).toBe(false)
    await router.push('/p/P0001')
    expect(view.find('[role="timer"]').exists()).toBe(false)
    expect(get).not.toHaveBeenCalled()
  })
})
