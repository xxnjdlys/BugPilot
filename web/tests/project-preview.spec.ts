import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { api, ApiError } from '../src/api'
import type { ProjectBuildPreview, ProjectPreview, User } from '../src/api'
import { useProjectPreviewStore } from '../src/stores/projectPreview'
import { useWorkspace } from '../src/stores/workspace'
import ProjectPreviewView from '../src/views/ProjectPreviewView.vue'
import { admin, project, reporter } from './fixtures'

const commit = 'abcde01'.padEnd(40, 'a')
const olderCommit = 'abcde02'.padEnd(40, 'b')
const path = `/p/${project.id}/preview`
const wechatQr = `/api/projects/${project.id}/preview/12/qr`
const apk = `/api/projects/${project.id}/runs/13/apk`
const ipa = `/api/projects/${project.id}/runs/14/ipa`

function platform(
  platform: ProjectBuildPreview['platform'],
  options: Partial<ProjectBuildPreview> = {},
): ProjectBuildPreview {
  return {
    platform,
    configured: true,
    build_ready: true,
    enabled: true,
    status: 'idle',
    branch: 'develop',
    commit,
    ...options,
  }
}
const wechat = platform('wechat', {
  status: 'ready',
  run_id: 12,
  wechat: { can_refresh: true, qr_url: wechatQr, target: 'test' },
})
const android = platform('android', {
  status: 'ready',
  run_id: 13,
  android: { download_url: apk, qr_url: `${apk}/qr` },
})
const ios = platform('ios', {
  status: 'ready',
  run_id: 14,
  ios: { download_url: ipa, qr_url: `${ipa}/qr` },
})
function preview(...platforms: ProjectBuildPreview[]): ProjectPreview {
  return { platforms, branch: 'develop', commit, error: '' }
}
function ok<T>(data: T) {
  return { response: new Response(), data }
}
async function setup(user: User = admin, query = '') {
  const pinia = createPinia()
  useWorkspace(pinia).user = user
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/p/:pid/preview', name: 'project-preview', component: ProjectPreviewView },
      { path: '/p/:pid/settings', name: 'settings', component: ProjectPreviewView },
    ],
  })
  await router.push(path + query)
  const view = mount(ProjectPreviewView, {
    props: { project },
    global: { plugins: [pinia, router] },
  })
  await flushPromises()
  return { view, router }
}
function visibility(state: 'hidden' | 'visible') {
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue(state)
  document.dispatchEvent(new Event('visibilitychange'))
}
enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(null, { status: 409 })))
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true
  })
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false
    this.dispatchEvent(new Event('close'))
  })
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).showModal
  delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).close
})

describe('项目预览', () => {
  it('显示管理员各端的登记状态和设置引导，不允许未就绪配置构建', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue(
      ok(
        preview(
          platform('wechat', { configured: false, enabled: false }),
          platform('android', { build_ready: false }),
          platform('ios', { enabled: false }),
        ),
      ),
    )
    const { view } = await setup()
    expect(view.get('[data-platform="wechat"]').text()).toContain('尚未登记')
    expect(view.get('[data-platform="android"]').text()).toContain('仅支持上传')
    expect(view.get('[data-platform="ios"]').text()).toContain('未启用')
    expect(view.findAll('.preview-controls button')).toHaveLength(0)
    expect(view.get('[data-platform="ios"] a').attributes('href')).toBe(
      `/p/${project.id}/settings#preview-settings`,
    )
  })

  it('成员只看就绪的端和各自产物来源，不显示项目级写入口或日志', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue(
      ok({
        ...preview(
          android,
          platform('wechat'),
          platform('ios', { status: 'building', run_id: 14 }),
        ),
        branch: '',
        commit: '',
      }),
    )
    const post = vi.spyOn(api, 'POST')
    const { view } = await setup(reporter)
    expect(view.findAll('.preview-row')).toHaveLength(1)
    expect(view.get('.preview-row').text()).toContain('产物来源：develop · abcde01')
    expect(view.find('.preview-source').exists()).toBe(false)
    expect(view.text()).not.toContain('预览设置')
    await view.get('.preview-controls button').trigger('click')
    expect(view.get('.preview-dialog').text()).toContain('运行 #13')
    expect(view.get('.preview-dialog a[download]').attributes('href')).toBe(apk)
    expect(view.text()).not.toMatch(/查看日志|停止并移除|重新构建/)
    expect(post).not.toHaveBeenCalled()
  })

  it.each([401, 403, 404])('预览刷新返回 %i 时关闭详情并清空该项目缓存', async (status) => {
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce(ok(preview(android)))
      .mockRejectedValueOnce(new ApiError(status, '当前不可访问'))
    const { view } = await setup(reporter)
    await view.get('.preview-controls button').trigger('click')
    expect(view.get('.preview-dialog a[download]').attributes('href')).toBe(apk)
    const cache = useProjectPreviewStore()
    cache.set('another', preview(ios))
    visibility('visible')
    await flushPromises()
    expect(view.text()).toContain('当前不可访问')
    expect(view.find('.preview-row').exists()).toBe(false)
    expect(view.find('.preview-dialog').exists()).toBe(false)
    expect(cache.get(project.id)).toBeUndefined()
    expect(cache.get('another')).toEqual(preview(ios))
  })

  it('退出登录后旧预取不能写回缓存或覆盖新请求', async () => {
    const cache = useProjectPreviewStore(createPinia())
    let finish!: (value: ReturnType<typeof ok<ProjectPreview>>) => void
    const stale = new Promise<ReturnType<typeof ok<ProjectPreview>>>((resolve) => {
      finish = resolve
    })
    vi.spyOn(api, 'GET')
      .mockReturnValueOnce(stale)
      .mockResolvedValueOnce(ok(preview(ios)))
      .mockRejectedValueOnce(new ApiError(403, '无权限'))
    const first = cache.prefetch(project.id)
    cache.clear()
    await cache.prefetch(project.id)
    finish(ok(preview(android)))
    await first
    expect(cache.get(project.id)).toEqual(preview(ios))
    await cache.prefetch(project.id, 0)
    expect(cache.get(project.id)).toBeUndefined()
  })

  it('隔离副本没有构建、设置或签发安装令牌的入口', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue(ok(preview(android, platform('wechat'))))
    const post = vi.spyOn(api, 'POST')
    const { view } = await setup({ ...admin, preview: true })
    expect(view.find('[data-platform="wechat"]').exists()).toBe(false)
    expect(view.find('.preview-foot').exists()).toBe(false)
    await view.get('.preview-controls button').trigger('click')
    expect(view.get('.preview-dialog a[download]').attributes('href')).toBe(apk)
    expect(view.text()).not.toMatch(/查看日志|停止并移除|重新构建/)
    expect(post).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('仅当确认外发不可撤回后才提交微信测试出码，并在构建复用顶层提交', async () => {
    let state = preview(platform('wechat'), android)
    vi.spyOn(api, 'GET').mockImplementation(() => Promise.resolve(ok(state)))
    const post = vi.spyOn(api, 'POST').mockImplementation(() => {
      state = preview(platform('wechat', { status: 'queued', run_id: 12 }), android)
      return Promise.resolve(ok(state))
    })
    const { view } = await setup()
    await view.get('[data-platform="wechat"] button').trigger('click')
    expect(view.get('.confirm-dialog').text()).toContain('仅生成测试构建')
    expect(view.get('.confirm-dialog').text()).toContain('发送后无法撤回')
    expect(post).not.toHaveBeenCalled()
    await view.get('.confirm-dialog button[type="button"]').trigger('click')
    expect(post).not.toHaveBeenCalled()
    await view.get('[data-platform="wechat"] button').trigger('click')
    await view.get('.confirm-dialog form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      '/api/projects/{pid}/preview',
      expect.objectContaining({
        body: {
          action: 'start',
          platform: 'wechat',
          expected_run_id: null,
          expected_commit: commit,
        },
      }),
    )
    expect(view.get('[data-platform="wechat"]').text()).toContain('排队中')
  })

  it('显示旧产物的真实分支和提交；微信刷码及停止提交当前运行编号而非顶层提交', async () => {
    let state = preview({ ...wechat, branch: 'main', commit: olderCommit }, android)
    vi.spyOn(api, 'GET').mockImplementation((endpoint) =>
      Promise.resolve(
        endpoint === '/api/projects/{pid}/runs/{run_id}/log' ? ok({ text: '已脱敏' }) : ok(state),
      ),
    )
    const post = vi.spyOn(api, 'POST').mockImplementation(() => Promise.resolve(ok(state)))
    const { view } = await setup()
    expect(view.get('.preview-source').text()).toContain('developabcde01')
    const row = view.get('[data-platform="wechat"]')
    expect(row.text()).toContain('产物来源：main · abcde02')
    expect(row.text()).toContain('不是当前提交')
    await row.get('.button-primary').trigger('click')
    expect(view.get('.preview-dialog').text()).toContain('main · abcde02')
    expect(view.get('.preview-dialog img').attributes('src')).toContain(wechatQr)
    expect(view.get('.preview-dialog').text()).toContain('重新生成预览码')
    await view.get('.preview-dialog').get('.button-icon').trigger('click')
    expect(row.find('[aria-label="微信小程序：重新出码"]').exists()).toBe(false)
    state = preview(wechat, android)
    visibility('visible')
    await flushPromises()
    await row.get('[aria-label="微信小程序：重新出码"]').trigger('click')
    expect(view.get('.confirm-dialog').text()).toContain('发送后无法撤回')
    await view.get('.confirm-dialog form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenLastCalledWith(
      '/api/projects/{pid}/preview',
      expect.objectContaining({
        body: { action: 'refresh_qr', platform: 'wechat', expected_run_id: 12 },
      }),
    )
    await row.get('.button-primary').trigger('click')
    const stop = view
      .findAll('.result-controls button')
      .find((button) => button.text().includes('停止并移除'))
    await stop?.trigger('click')
    expect(view.get('.confirm-dialog').text()).toContain('将移除产物')
    state = preview(platform('wechat', { status: 'stopped', run_id: 12 }), android)
    await view.get('.confirm-dialog form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenLastCalledWith(
      '/api/projects/{pid}/preview',
      expect.objectContaining({
        body: { action: 'stop', platform: 'wechat', expected_run_id: 12 },
      }),
    )
    expect(row.text()).toContain('已停止')
    await row.get('.text-button').trigger('click')
    await flushPromises()
    expect(view.get('.preview-dialog pre').text()).toContain('已脱敏')
  })

  it('主分支变更时拒绝已打开的旧确认，409 也重新读取状态', async () => {
    let state = preview(android)
    const get = vi.spyOn(api, 'GET').mockImplementation(() => Promise.resolve(ok(state)))
    const post = vi.spyOn(api, 'POST').mockResolvedValue({
      response: new Response(null, { status: 409 }),
      error: { detail: '预览运行已变化，请刷新后重试' },
    })
    const { view } = await setup()
    await view.get('[aria-label="Android：重新构建"]').trigger('click')
    state = { ...state, branch: 'main', commit: olderCommit }
    visibility('visible')
    await flushPromises()
    expect(view.get('.confirm-dialog').text()).toContain('主分支提交已更新')
    await view.get('.confirm-dialog form').trigger('submit')
    expect(post).not.toHaveBeenCalled()
    await view.get('[aria-label="Android：重新构建"]').trigger('click')
    await view.get('.confirm-dialog form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      '/api/projects/{pid}/preview',
      expect.objectContaining({
        body: {
          action: 'start',
          platform: 'android',
          expected_run_id: 13,
          expected_commit: olderCommit,
        },
      }),
    )
    expect(view.text()).toContain('预览运行已变化，请刷新后重试')
    expect(get).toHaveBeenCalledTimes(3)
  })

  it('运行中自动刷新，失败后可带运行编号重试；隐藏页面不轮询', async () => {
    vi.useFakeTimers()
    let state = preview(platform('android', { status: 'queued', run_id: 7 }))
    const get = vi.spyOn(api, 'GET').mockImplementation(() => Promise.resolve(ok(state)))
    const post = vi.spyOn(api, 'POST').mockImplementation(() => Promise.resolve(ok(state)))
    const { view } = await setup()
    expect(view.text()).toContain('排队中')
    visibility('hidden')
    await vi.advanceTimersByTimeAsync(5000)
    expect(get).toHaveBeenCalledTimes(1)
    state = preview(
      platform('android', { status: 'building', run_id: 7, android: { step: 'compile' } }),
    )
    visibility('visible')
    await flushPromises()
    expect(view.text()).toContain('编译资源')
    state = preview(platform('android', { status: 'failed', run_id: 7, error: '签名未就绪' }))
    await vi.advanceTimersByTimeAsync(2500)
    expect(view.text()).toContain('签名未就绪')
    const retry = view
      .findAll('.preview-controls button')
      .find((button) => button.text().includes('重试'))
    await retry?.trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      '/api/projects/{pid}/preview',
      expect.objectContaining({
        body: { action: 'start', platform: 'android', expected_run_id: 7, expected_commit: commit },
      }),
    )
  })

  it('登录后 APK 扫码只下载匹配的运行一次，iOS 扫码打开该运行的安装卡', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue(ok(preview(android, ios)))
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
    const { view, router } = await setup(reporter, '?apk=999')
    expect(click).not.toHaveBeenCalled()
    expect(view.find('.preview-dialog').exists()).toBe(false)
    await router.replace(`${path}?apk=13&other=keep`)
    await flushPromises()
    expect(click).toHaveBeenCalledTimes(1)
    expect((click.mock.contexts[0] as HTMLAnchorElement).getAttribute('href')).toBe(apk)
    expect(router.currentRoute.value.query).toEqual({ other: 'keep' })
    await router.replace(`${path}?ipa=14`)
    await flushPromises()
    expect(view.get('.preview-dialog').text()).toContain('运行 #14')
    expect(view.get('.preview-dialog a[download]').attributes('href')).toBe(ipa)
    expect(click).toHaveBeenCalledTimes(1)
    expect(router.currentRoute.value.query).toEqual({})
  })

  it('局域网 HTTPS 为匹配的 IPA 请求无线安装令牌，外网只提供下载', async () => {
    const assign = vi.fn()
    vi.stubGlobal('location', {
      origin: 'https://lan.local:8443',
      protocol: 'https:',
      hostname: 'lan.local',
      assign,
    })
    const installUrl =
      'itms-services://?action=download-manifest&url=https%3A%2F%2Flan.local%2Fmanifest.plist'
    const post = vi.spyOn(api, 'POST').mockResolvedValue(
      ok({
        install_url: installUrl,
        manifest_url: 'https://lan.local/manifest.plist',
        expires_at: '',
      }),
    )
    vi.spyOn(api, 'GET').mockResolvedValue(ok(preview(ios)))
    const lan = await setup({ ...reporter, entry: 'lan' }, '?ipa=14')
    await lan.view.get('[data-od-id="project-ios-ota-install"]').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      '/api/projects/{pid}/runs/{run_id}/ipa/ota-token',
      expect.objectContaining({
        params: { path: { pid: project.id, run_id: 14 } },
      }),
    )
    expect(assign).toHaveBeenCalledWith(installUrl)
    lan.view.unmount()
    const external = await setup({ ...reporter, entry: 'external' }, '?ipa=14')
    expect(external.view.find('[data-od-id="project-ios-ota-install"]').exists()).toBe(false)
    expect(external.view.get('.preview-dialog a[download]').attributes('href')).toBe(ipa)
  })

  it('独立查看安装包时领取该运行的免登直装码，不撤销其他链接', async () => {
    const qr = 'data:image/png;base64,aGVsbG8='
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        Response.json({
          install_url: 'https://lan/install/token',
          qr_data_url: qr,
          expires_at: new Date(Date.now() + 60_000).toISOString(),
        }),
      ),
    )
    vi.spyOn(api, 'GET').mockResolvedValue(ok(preview(android)))
    const { view } = await setup(reporter)
    await view.get('.preview-controls button').trigger('click')
    await flushPromises()
    expect(fetch).toHaveBeenCalledWith(
      `/api/projects/${project.id}/runs/13/install-link`,
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ platform: 'android', revoke_previous: false }),
      }),
    )
    expect(view.get('.preview-dialog img').attributes('src')).toBe(qr)
    expect(view.get('.preview-dialog').text()).toContain('局域网免登直装')
    vi.mocked(fetch).mockResolvedValueOnce(new Response(null, { status: 403 }))
    useWorkspace().user = admin
    await flushPromises()
    expect(view.get('.preview-dialog img').attributes('src')).not.toBe(qr)
  })

  it('查看日志与重新构建固定排在主按钮左侧，避免操作切换导致按钮位置跳动', async () => {
    vi.spyOn(api, 'GET').mockResolvedValue(
      ok(
        preview(
          platform('android', { status: 'building', run_id: 21, android: { step: 'compile' } }),
          ios,
        ),
      ),
    )
    const { view } = await setup()
    expect(view.get('.preview-list').classes()).toContain('is-admin')
    const androidControls = view.findAll('[data-platform="android"] .preview-controls button')
    expect(androidControls.map((item) => item.text().trim())).toEqual(['查看日志', '停止'])
    expect(androidControls[0]?.classes()).toContain('preview-aux-control')
    expect(androidControls[1]?.classes()).toContain('preview-main-control')
    const iosControls = view.findAll('[data-platform="ios"] .preview-controls button')
    expect(iosControls.map((item) => item.attributes('aria-label') || item.text().trim())).toEqual([
      'iOS：重新构建',
      '查看安装包',
    ])
    expect(iosControls[0]?.classes()).toContain('preview-aux-control')
    expect(iosControls[1]?.classes()).toContain('preview-main-control')
  })

  it('构建日志弹窗支持复制日志、失败降级提示，以及刷新时保留已有日志', async () => {
    vi.useFakeTimers()
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    let logText: string | null = null
    const pendingRefresh: { resolve?: (value: ReturnType<typeof ok<{ text: string }>>) => void } =
      {}
    vi.spyOn(api, 'GET').mockImplementation((endpoint) => {
      if (endpoint === '/api/projects/{pid}/runs/{run_id}/log') {
        if (logText === '__pending__') {
          return new Promise((resolve) => {
            pendingRefresh.resolve = resolve
          })
        }
        return Promise.resolve(ok({ text: logText }))
      }
      return Promise.resolve(ok(preview(platform('android', { status: 'building', run_id: 22 }))))
    })
    const { view } = await setup()
    await view.get('[data-platform="android"] .text-button').trigger('click')
    await flushPromises()
    const copyButton = () =>
      view.findAll('.log-action-button').find((button) => /复制日志|已复制/.test(button.text()))
    const refreshButton = () =>
      view.findAll('.log-action-button').find((button) => /刷新/.test(button.text()))
    expect(copyButton()?.attributes('disabled')).toBeDefined()
    logText = 'line 1\nline 2'
    await refreshButton()?.trigger('click')
    await flushPromises()
    expect(view.get('.preview-dialog pre.build-log').text()).toBe('line 1\nline 2')
    expect(copyButton()?.attributes('disabled')).toBeUndefined()
    await copyButton()?.trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('line 1\nline 2')
    expect(copyButton()?.text()).toContain('已复制')
    await vi.advanceTimersByTimeAsync(2000)
    expect(copyButton()?.text()).toContain('复制日志')
    logText = '__pending__'
    await refreshButton()?.trigger('click')
    expect(view.get('.preview-dialog pre.build-log').text()).toBe('line 1\nline 2')
    expect(refreshButton()?.attributes('disabled')).toBeDefined()
    expect(refreshButton()?.text()).toContain('刷新中…')
    pendingRefresh.resolve?.(ok({ text: 'line 1\nline 2\nline 3' }))
    await flushPromises()
    expect(view.get('.preview-dialog pre.build-log').text()).toBe('line 1\nline 2\nline 3')
    writeText.mockRejectedValueOnce(new Error('denied'))
    await copyButton()?.trigger('click')
    await flushPromises()
    expect(view.get('.preview-dialog').text()).toContain('无法访问剪贴板，请手动复制。')
    vi.mocked(api.GET).mockRejectedValueOnce(new ApiError(403, '日志权限已收回'))
    await refreshButton()?.trigger('click')
    await flushPromises()
    expect(view.get('.preview-dialog').text()).toContain('日志权限已收回')
    expect(view.find('.preview-dialog pre.build-log').exists()).toBe(false)
    expect(copyButton()).toBeUndefined()
  })

  it('支持网页静态预览主分支展示、打开链接、扫码二维码以及缓存秒开', async () => {
    const staticEntry = platform('static', {
      status: 'ready',
      run_id: 31,
      static: {
        mode: 'script',
        dist: 'dist/sites',
        access: 'lan',
        url: 'https://bugpilotlan.example.com:19443',
        qr_url: `/api/projects/${project.id}/runs/31/preview/qr.png`,
        trusted_cert: false,
      },
    })
    const cached = preview(staticEntry)
    const pinia = createPinia()
    useWorkspace(pinia).user = admin
    useProjectPreviewStore(pinia).set(project.id, cached)
    const pendingRefresh: { resolve?: (value: ReturnType<typeof ok<ProjectPreview>>) => void } = {}
    vi.spyOn(api, 'GET').mockImplementation(
      () =>
        new Promise((resolve) => {
          pendingRefresh.resolve = resolve
        }),
    )
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/p/:pid/preview', name: 'project-preview', component: ProjectPreviewView },
        { path: '/p/:pid/settings', name: 'settings', component: ProjectPreviewView },
      ],
    })
    await router.push(path)
    const view = mount(ProjectPreviewView, {
      props: { project },
      global: { plugins: [pinia, router] },
    })
    // 命中 SWR 缓存时无需等待 GET 返回，立即渲染列表且不显示加载转圈。
    expect(view.text()).not.toContain('正在加载预览')
    expect(view.get('[data-platform="static"]').text()).toContain('网页静态预览')
    expect(view.get('[data-platform="static"]').text()).toContain('预览已就绪')
    await view.get('[data-platform="static"] .button-primary').trigger('click')
    expect(view.get('[data-od-id="project-static-open"]').attributes('href')).toBe(
      'https://bugpilotlan.example.com:19443',
    )
    expect(view.get('.preview-dialog img').attributes('src')).toBe(
      `/api/projects/${project.id}/runs/31/preview/qr.png`,
    )
    expect(view.get('.preview-dialog').text()).toContain('局域网根证书')
    expect(view.get('.result-controls').text()).toContain('停止预览')
    pendingRefresh.resolve?.(ok(cached))
    await flushPromises()
  })
})
