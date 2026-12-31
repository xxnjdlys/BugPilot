import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../src/App.vue'
import { api, ApiError } from '../src/api'
import type { AgentSettings, User } from '../src/api'
import AgentSettingsForm from '../src/components/AgentSettingsForm.vue'
import { router } from '../src/router'
import AgentsView from '../src/views/AgentsView.vue'
import { admin, reporter } from './fixtures'

const glm = 'pi/zai-coding-cn/glm-5.4'
const glmNoImages = 'pi/zai-coding-cn/glm-5.3'
const flash = 'pi/deepseek/deepseek-flash'
const legacy = 'pi/openai/gpt-6-sol'
const settings: AgentSettings = {
  active: glm,
  description_model: flash,
  favorites: [flash],
  interval_minutes: 30,
  next_scan_at: '2026-12-17T08:30:00Z',
  options: [
    { id: glm, cli: 'Pi', provider: 'zai-coding-cn', model: 'glm-5.4', images: true, ready: true },
    {
      id: glmNoImages,
      cli: 'Pi',
      provider: 'zai-coding-cn',
      model: 'glm-5.3',
      images: false,
      ready: true,
    },
    {
      id: flash,
      cli: 'Pi',
      provider: 'deepseek',
      model: 'deepseek-flash',
      images: true,
      ready: true,
    },
    {
      id: legacy,
      cli: 'Pi',
      provider: 'openai',
      model: 'gpt-6-sol',
      images: true,
      ready: false,
    },
  ],
}
function response<T>(data: T) {
  return { data, response: new Response() }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => {
    resolve = done
  })
  return { promise, resolve }
}

enableAutoUnmount(afterEach)
beforeEach(() => {
  setActivePinia(createPinia())
})
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function openDuringRestore() {
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  // App 带顶栏，顶栏按屏幕宽度决定是否放扫描倒计时；jsdom 没有 matchMedia。
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: false,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }))
  // 旧地址 /agents 现在跳到设置中心的 Agents 分类。
  await router.push('/agents')
  const session = deferred<ReturnType<typeof response<User | null>>>()
  const requests: string[] = []
  vi.spyOn(api, 'GET').mockImplementation((path) => {
    requests.push(path)
    if (path === '/api/me') return session.promise
    return Promise.resolve(response(path === '/api/agents' ? settings : []))
  })
  const view = mount(App, { global: { plugins: [createPinia(), router] } })
  return { view, requests, restore: (user: User | null) => session.resolve(response(user)) }
}

describe('Agents 管理权限', () => {
  it('整理模型仅列出 Pi 已就绪的组合，独立保存并在刷新时保留未保存的选择', async () => {
    const patch = vi
      .spyOn(api, 'PATCH')
      .mockResolvedValue(response({ ...settings, description_model: glmNoImages }))
    const view = mount(AgentSettingsForm, { props: { settings } })
    const picker = view.get<HTMLSelectElement>('select[name=description_model]')
    expect(picker.element.value).toBe(flash)
    expect(Array.from(picker.element.options, (option) => option.value)).toEqual([
      glm,
      glmNoImages,
      flash,
    ])
    await picker.setValue(glmNoImages)
    await view.setProps({ settings: { ...settings, description_model: glm } })
    expect(picker.element.value).toBe(glmNoImages)
    expect(view.get<HTMLSelectElement>('select[name=combination]').element.value).toBe(glm)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/agents',
      expect.objectContaining({ body: { description_model: glmNoImages } }),
    )
    expect(view.get<HTMLButtonElement>('button[type=submit]').element.disabled).toBe(true)
  })

  it('等待管理员会话恢复，保留深链接，「设置」紧跟运行记录并列出管理员分类', async () => {
    const { view, requests, restore } = await openDuringRestore()
    expect(view.text()).toContain('正在检查登录状态')
    expect(requests).toEqual(['/api/me'])
    restore(admin)
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/settings/agents')
    expect(view.get('h1').text()).toBe('设置')
    expect(view.get('h2').text()).toBe('Agent 设置')
    expect(requests.filter((path) => path === '/api/agents')).toHaveLength(1)
    const menu = view.get<HTMLButtonElement>('button[aria-label="打开导航"]')
    await menu.trigger('click')
    expect(menu.attributes('aria-expanded')).toBe('true')
    const links = view.findAll('nav[aria-label="工作区导航"] .nav-group:first-child a')
    expect(links.map((link) => link.text())).toEqual(['工作台', '运行记录', '设置'])
    expect(links.at(-1)?.attributes('href')).toBe('/settings')
    expect(links.at(-1)?.classes()).toContain('is-active')
    const categories = view.findAll('nav[aria-label="设置分类"] a')
    expect(categories.map((link) => link.text())).toEqual([
      '个人账号',
      '企业微信通知',
      '局域网证书',
      '团队成员',
      '全局通知',
      'Agents',
    ])
    expect(categories.at(-1)?.attributes('aria-current')).toBe('page')
    expect(view.find('a[href="/me/settings"]').exists()).toBe(false)
  })

  it('成员直接打开时恢复会话后退回工作台，「设置」里没有管理员分类，也不请求 Agent 数据', async () => {
    const { view, requests, restore } = await openDuringRestore()
    restore(reporter)
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/'))
    await flushPromises()
    await view.get('button[aria-label="打开导航"]').trigger('click')
    expect(view.get('nav[aria-label="工作区导航"] a[href="/settings"]').text()).toBe('设置')
    expect(view.find('nav[aria-label="设置分类"]').exists()).toBe(false)
    await view.get('nav[aria-label="工作区导航"] a[href="/settings"]').trigger('click')
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/settings/account'))
    expect(view.findAll('nav[aria-label="设置分类"] a').map((link) => link.text())).toEqual([
      '个人账号',
      '企业微信通知',
      '局域网证书',
    ])
    expect(requests).not.toContain('/api/agents')
  })

  it('匿名深链接保留至登录，成员登录后同样退回工作台', async () => {
    const login = vi.spyOn(api, 'POST').mockResolvedValue(response(reporter))
    const { view, requests, restore } = await openDuringRestore()
    restore(null)
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/settings/agents')
    await view.get('input').setValue('invite-code')
    await view.get('form').trigger('submit')
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/'))
    expect(login).toHaveBeenCalledOnce()
    expect(requests).not.toContain('/api/agents')
  })
})

describe('Agent 设置表单', () => {
  it('加载失败可重试，按服务商分组列出 Pi 的模型，只在保存时提交一次差异并更新服务端扫描时间', async () => {
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(null, { status: 500 }) })
      .mockResolvedValueOnce(response(settings))
    const pending = deferred<ReturnType<typeof response<AgentSettings>>>()
    const patch = vi.spyOn(api, 'PATCH').mockReturnValue(pending.promise)
    const view = mount(AgentsView)
    expect(view.get('[role=status]').text()).toContain('正在加载')
    await flushPromises()
    const error = view.get('[role=alert]')
    expect(error.text()).toContain('服务暂时不可用')
    await error.get('button').trigger('click')
    await flushPromises()

    const save = view.get<HTMLButtonElement>('button[type=submit]')
    expect(save.element.disabled).toBe(true)
    expect(view.text()).toContain('当前启用 zai-coding-cn · glm-5.4')
    expect(view.text()).toContain('未实际调用模型')
    expect(view.text()).toContain('队列为空时不会调用模型')
    expect(view.text()).toContain('发送给所选服务商')
    const combination = view.get<HTMLSelectElement>('select[name=combination]')
    expect(
      [...combination.element.querySelectorAll('optgroup')].map((group) => group.label),
    ).toEqual(['zai-coding-cn', 'deepseek', 'openai'])
    expect([...combination.element.options].map((option) => option.textContent?.trim())).toEqual([
      '请选择模型',
      'glm-5.4',
      'glm-5.3（不支持图片）',
      'deepseek-flash',
      'gpt-6-sol（未就绪）',
    ])
    expect(combination.element.value).toBe(glm)
    await combination.setValue(glmNoImages)
    expect(view.text()).toContain('Pi 已就绪')
    expect(view.text()).toContain('不支持图片')
    expect(view.text()).toContain('保存后将启用此模型')
    expect(save.element.disabled).toBe(false)
    await view.get('[aria-label="快速设置扫描间隔"] button:first-child').trigger('click')
    expect(view.get('time').attributes('datetime')).toBe(settings.next_scan_at)
    expect(patch).not.toHaveBeenCalled()
    await view.get('form').trigger('submit')
    await view.get('form').trigger('submit')
    expect(patch).toHaveBeenCalledExactlyOnceWith(
      '/api/agents',
      expect.objectContaining({
        body: { active: glmNoImages, interval_minutes: 5 },
      }),
    )
    expect(save.element.disabled).toBe(true)
    pending.resolve(
      response({
        ...settings,
        active: glmNoImages,
        interval_minutes: 5,
        next_scan_at: '2026-12-17T08:05:00Z',
      }),
    )
    await flushPromises()
    expect(view.get('[role=status]').text()).toBe('已保存 Agent 设置。')
    expect(view.get('time').attributes('datetime')).toBe('2026-12-17T08:05:00Z')
    expect(view.text()).toContain('当前启用 zai-coding-cn · glm-5.3')
    expect(save.element.disabled).toBe(true)
  })

  it('未就绪的模型可浏览和收藏，但不会启用；常用组合一键选中', async () => {
    const patch = vi
      .spyOn(api, 'PATCH')
      .mockResolvedValueOnce(response({ ...settings, favorites: [flash, legacy] }))
    const view = mount(AgentSettingsForm, { props: { settings } })
    const combination = view.get<HTMLSelectElement>('select[name=combination]')
    expect(view.text()).toContain('deepseek · deepseek-flash')
    await combination.setValue(legacy)
    expect(view.text()).toContain('服务商未就绪')
    expect(view.text()).toContain('pi auth login --provider openai')
    expect(view.text()).toContain('仍可收藏')
    expect(view.text()).not.toContain('保存后将启用此模型')
    await view.get('form').trigger('submit')
    expect(patch).not.toHaveBeenCalled()
    await view.get('.favorite-toggle').trigger('click')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledExactlyOnceWith(
      '/api/agents',
      expect.objectContaining({ body: { favorites: [flash, legacy] } }),
    )
    const choices = view.findAll('.favorite-choice')
    expect(choices.map((choice) => choice.text())).toEqual([
      'deepseek · deepseek-flash',
      'openai · gpt-6-sol（未就绪）',
    ])
    await choices[1]?.trigger('click')
    expect(combination.element.value).toBe(legacy)
    expect(view.text()).toContain('当前启用 zai-coding-cn · glm-5.4')
  })

  it('「刷新模型列表」以 refresh=1 重新请求并显示新模型', async () => {
    const late = 'pi/kimi-coding/k3.1-pro'
    const requests: { path: string; query: unknown }[] = []
    vi.spyOn(api, 'GET').mockImplementation((path, options) => {
      const query = (options as { params?: { query?: unknown } } | undefined)?.params?.query
      requests.push({ path, query })
      if (path !== '/api/agents') return Promise.resolve(response(null))
      const fresh = query && typeof query === 'object' && 'refresh' in query && query.refresh
      return Promise.resolve(
        response(
          fresh
            ? {
                ...settings,
                options: [
                  ...settings.options,
                  {
                    id: late,
                    cli: 'Pi',
                    provider: 'kimi-coding',
                    model: 'k3.1-pro',
                    images: true,
                    ready: true,
                  },
                ],
              }
            : settings,
        ),
      )
    })
    const view = mount(AgentsView)
    await flushPromises()
    expect(requests).toEqual([{ path: '/api/agents', query: { refresh: 0 } }])
    const combination = view.get<HTMLSelectElement>('select[name=combination]')
    expect(combination.text()).not.toContain('k3.1-pro')
    // 修改但未保存的草稿在刷新后仍保留，同时新模型出现在选项中。
    const interval = view.get<HTMLInputElement>('input[name=interval_minutes]')
    await interval.setValue('45')
    await view
      .findAll('button')
      .find((button) => button.text().includes('刷新模型列表'))!
      .trigger('click')
    await flushPromises()
    expect(requests.at(-1)).toEqual({ path: '/api/agents', query: { refresh: 1 } })
    expect(view.get('select[name=combination]').text()).toContain('k3.1-pro')
    expect(view.get<HTMLInputElement>('input[name=interval_minutes]').element.value).toBe('45')
  })

  it('拒绝空值、小数和越界间隔；提交失败保留草稿并支持重试', async () => {
    const patch = vi
      .spyOn(api, 'PATCH')
      .mockRejectedValueOnce(new ApiError(409, '配置已变更'))
      .mockResolvedValueOnce(response({ ...settings, interval_minutes: 1440 }))
    const view = mount(AgentSettingsForm, { props: { settings } })
    const interval = view.get<HTMLInputElement>('input[name=interval_minutes]')
    for (const value of ['', '0', '1.5', '1441']) {
      await interval.setValue(value)
      await view.get('form').trigger('submit')
      expect(interval.attributes('aria-invalid')).toBe('true')
      expect(view.get('[role=alert]').text()).toContain('1–1440 之间的整数')
    }
    expect(patch).not.toHaveBeenCalled()
    await interval.setValue('1440')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.get('[role=alert]').text()).toBe('配置已变更')
    expect(interval.element.value).toBe('1440')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledTimes(2)
    expect(view.get('[role=status]').text()).toContain('已保存')
  })

  it('按所选模型动态展示真实思考档位，切换不支持 medium 的模型时自动向下匹配到 low，并校验修复时限', async () => {
    const richSettings: AgentSettings = {
      ...settings,
      thinking_level: 'medium',
      timeout_minutes: 15,
      options: [
        {
          id: glm,
          cli: 'Pi',
          provider: 'zai-coding-cn',
          model: 'glm-5.4',
          images: true,
          thinking: true,
          thinking_levels: ['off', 'low', 'medium', 'high'],
          ready: true,
        },
        {
          id: glmNoImages,
          cli: 'Pi',
          provider: 'zai-coding-cn',
          model: 'glm-5.3',
          images: false,
          thinking: true,
          thinking_levels: ['low', 'high', 'max'],
          ready: true,
        },
        {
          id: flash,
          cli: 'Pi',
          provider: 'deepseek',
          model: 'deepseek-flash',
          images: true,
          thinking: false,
          thinking_levels: ['off'],
          ready: true,
        },
      ],
    }
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValueOnce(
      response({
        ...richSettings,
        active: glmNoImages,
        thinking_level: 'low',
        timeout_minutes: 10,
      }),
    )
    const view = mount(AgentSettingsForm, { props: { settings: richSettings } })
    const levelButtons = () =>
      view.findAll('[aria-label="设置模型思考强度"] button').map((b) => b.text())
    expect(levelButtons()).toEqual(['关闭 (off)', '轻量 (low)', '标准 (medium)', '深度 (high)'])

    const combination = view.get<HTMLSelectElement>('select[name=combination]')
    // 切到不支持思考的模型：隐藏档位按钮并显示无思考说明。
    await combination.setValue(flash)
    expect(view.find('[aria-label="设置模型思考强度"]').exists()).toBe(false)
    expect(view.text()).toContain('不提供思考档位')

    // 切回仅支持 low / high / max 的模型：原来的 medium 自动向下匹配为 low（绝不升到 high）。
    await combination.setValue(glmNoImages)
    expect(levelButtons()).toEqual(['轻量 (low)', '深度 (high)', '最大 (max)'])
    expect(
      view
        .findAll('[aria-label="设置模型思考强度"] button')
        .find((b) => b.attributes('aria-pressed') === 'true')
        ?.text(),
    ).toBe('轻量 (low)')
    expect(view.text()).toContain('已自动匹配为接近的「轻量 (low)」')

    const timeout = view.get<HTMLInputElement>('input[name=timeout_minutes]')
    await timeout.setValue('4')
    await view.get('form').trigger('submit')
    expect(timeout.attributes('aria-invalid')).toBe('true')
    expect(patch).not.toHaveBeenCalled()

    await view.get('[aria-label="快速设置单轮修复时限"] button:first-child').trigger('click')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledExactlyOnceWith(
      '/api/agents',
      expect.objectContaining({
        body: { active: glmNoImages, thinking_level: 'low', timeout_minutes: 10 },
      }),
    )
  })
})
