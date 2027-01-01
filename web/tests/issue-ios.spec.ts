import { RouterLinkStub, enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { routerKey, routeLocationKey } from 'vue-router'
import { api } from '../src/api'
import * as installLinkMod from '../src/installLink'
import type {
  ApkUpload,
  Bug,
  BuildPreview,
  IosPreview,
  IpaUpload,
  Preview,
  Project,
} from '../src/api'
import IssueActions from '../src/components/IssueActions.vue'
import IssueBuildPreview from '../src/components/IssueBuildPreview.vue'
import SettingsView from '../src/views/SettingsView.vue'
import IssueView from '../src/views/IssueView.vue'
import { useWorkspace } from '../src/stores/workspace'
import { admin, bug, project, reporter } from './fixtures'

type BuildStatus = NonNullable<BuildPreview['status']>

const commit = 'a7c91f2c9d41b6e0f3a5d7c9b1e3f5a7c9d1b3e5'
const sha256 = '8f3c27a1e5d0b8e41c6a7b2d9e0f3a5d7c1b8e46092ad3f5c7e1b4a6d8f0c2e3'
const cert = 'cd'.repeat(32)

const builtIosInfo: IosPreview = {
  step: 'ready',
  origin: 'auto',
  source: 'build',
  label: '示例应用 iOS',
  version_name: '1.2.0',
  build_number: '42',
  size: 52_428_800,
  sha256,
  bundle_id: 'com.sample.iosapp',
  team_id: 'TEAM123456',
  cert_sha256: cert,
  export_method: 'development',
  device_count: 8,
  profile_expires_at: '2027-07-08T00:00:00+00:00',
  ready_at: '2026-12-26T02:00:00+08:00',
  download_url: '/api/projects/client/runs/41/ipa',
  qr_url: '/api/projects/client/runs/41/ipa/qr.png',
}

const iosEntry = (
  status: BuildStatus,
  info: IosPreview = builtIosInfo,
  runId: number | null = 41,
  extra: Partial<BuildPreview> = {},
): BuildPreview => ({
  platform: 'ios',
  enabled: true,
  auto: true,
  status,
  run_id: runId,
  error: '',
  ios: info,
  ...extra,
})

const androidEntry = (status: BuildStatus, runId: number | null = 15): BuildPreview => ({
  platform: 'android',
  enabled: true,
  auto: true,
  status,
  run_id: runId,
  error: '',
  android: { step: 'pack' },
})

const previewOf = (platforms: BuildPreview[], extra: Partial<Preview> = {}): Preview => ({
  enabled: false,
  status: 'idle',
  commit,
  branch: 'bugpilot/bug-client-3',
  target_branch: 'develop',
  platforms,
  ...extra,
})

const issue = (status: Bug['status'], extra: Partial<Bug> = {}): Bug => ({
  ...bug,
  number: 38,
  status,
  description: 'iOS 播放页切换卡顿',
  ...extra,
})

class FakeXhr extends EventTarget {
  static requests: FakeXhr[] = []
  upload = new EventTarget()
  response: unknown = null
  responseType = ''
  status = 0
  method = ''
  url = ''
  body: unknown = null
  headers: Record<string, string> = {}
  abort = vi.fn(() => this.dispatchEvent(new Event('abort')))
  open(method: string, url: string) {
    this.method = method
    this.url = url
  }
  setRequestHeader(name: string, value: string) {
    this.headers[name] = value
  }
  send(body: unknown) {
    this.body = body
    FakeXhr.requests.push(this)
  }
  reply(status: number, body: unknown) {
    this.status = status
    this.response = body
    this.dispatchEvent(new Event('load'))
  }
}

enableAutoUnmount(afterEach)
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
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('iOS 安装包预览卡片与无线 OTA', () => {
  it('展示五格阶段条、Bundle ID、构建号、设备数，以及 4 步安装指引和校验弹窗', async () => {
    const view = mount(IssueBuildPreview, {
      props: {
        number: 38,
        pid: project.id,
        bug: issue('retest', { test_version: 'iOS 预览 #41' }),
        user: admin,
        preview: previewOf([iosEntry('ready')]),
        runs: [],
        buildReady: { android: false, ios: true },
      },
      attachTo: document.body,
    })

    const labels = view.findAll('.phase-strip li .step-full').map((el) => el.text())
    expect(labels).toEqual(['排队', '安装依赖', '编译签名', '导出安装包', '就绪'])
    expect(view.get('.package-title').text()).toContain('示例应用 iOS')
    expect(view.get('.package-title').text()).toContain('1.2.0')
    expect(view.get('.package-title').text()).toContain('(42)')
    expect(view.get('.method-badge').text()).toBe('Development')
    expect(view.text()).toContain('com.sample.iosapp')
    expect(view.text()).toContain('已登记 8 台设备')

    const [stepsBtn, verifyBtn] = view.findAll('.package-actions .text-button')
    await stepsBtn?.trigger('click')
    await flushPromises()
    const stepsDialog = view.get('dialog.sheet-dialog')
    expect(stepsDialog.get('.panel-head p').text()).toBe('在 iPhone / iPad 上安装 示例应用 iOS')
    expect(stepsDialog.findAll('.steps-list > li')).toHaveLength(4)
    expect(stepsDialog.text()).toContain('证书信任设置')
    expect(stepsDialog.find('.log-copy-button').exists()).toBe(false)
    await stepsDialog.trigger('cancel')
    await flushPromises()

    await verifyBtn?.trigger('click')
    await flushPromises()
    const verifyDialog = view.get('dialog.sheet-dialog')
    expect(verifyDialog.text()).toContain('TEAM123456')
    expect(verifyDialog.text()).toContain('com.sample.iosapp')
    expect(verifyDialog.text()).toContain(sha256)
  })

  it('局域网 HTTPS 下点击「在 iPhone 上安装」请求短期 OTA 令牌，失败时展示明确提示并保留下载链接', async () => {
    const assign = vi.fn()
    vi.stubGlobal('navigator', {
      ...navigator,
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15',
      maxTouchPoints: 5,
    })
    vi.stubGlobal('location', {
      origin: 'https://192.168.9.6:8443',
      protocol: 'https:',
      hostname: '192.168.9.6',
      assign,
    })
    const post = vi.spyOn(api, 'POST').mockResolvedValueOnce({
      response: new Response(),
      data: {
        install_url:
          'itms-services://?action=download-manifest&url=https%3A%2F%2F192.168.9.6%3A8443%2Fapi%2Fprojects%2Fclient%2Fruns%2F41%2Fipa%2Fmanifest.plist%3Ftoken%3Dtok',
        manifest_url:
          'https://192.168.9.6:8443/api/projects/client/runs/41/ipa/manifest.plist?token=tok',
        expires_at: '2026-12-26T02:05:00Z',
      },
    })

    const view = mount(IssueBuildPreview, {
      props: {
        number: 38,
        pid: project.id,
        bug: issue('retest'),
        user: reporter,
        preview: previewOf([iosEntry('ready')]),
        runs: [],
        buildReady: false,
      },
    })

    const otaBtn = view.get('[data-od-id="ios-ota-install"]')
    expect(otaBtn.text()).toContain('在 iPhone 上安装')
    await otaBtn.trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      '/api/projects/{pid}/runs/{run_id}/ipa/ota-token',
      expect.objectContaining({ params: { path: { pid: project.id, run_id: 41 } } }),
    )
    expect(assign).toHaveBeenCalledWith(expect.stringMatching(/^itms-services:\/\//))

    post.mockResolvedValueOnce({
      response: new Response(null, { status: 409 }),
      error: { detail: '外网 Access 入口不支持 iOS 无线直装' },
    })
    await otaBtn.trigger('click')
    await flushPromises()
    expect(view.get('[role="alert"]').text()).toContain('外网 Access 入口不支持 iOS 无线直装')
  })

  it('自定义外网域名（非 .workers.dev）依据 user.entry 禁用无线 OTA 并展示外网扫码提示', async () => {
    vi.stubGlobal('navigator', {
      ...navigator,
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15',
      maxTouchPoints: 5,
    })
    vi.stubGlobal('location', {
      origin: 'https://bugs.company.example',
      protocol: 'https:',
      hostname: 'bugs.company.example',
    })
    vi.spyOn(installLinkMod, 'requestInstallLink').mockResolvedValue({
      install_url: 'https://192.168.9.6:8443/install/tok-ext-1',
      qr_data_url: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB',
      expires_at: new Date(Date.now() + 30 * 60_000).toISOString(),
      platform: 'ios',
      run_id: 41,
      trusted_cert: false,
    })
    const extView = mount(IssueBuildPreview, {
      props: {
        number: 38,
        pid: project.id,
        bug: issue('retest'),
        user: { ...reporter, entry: 'external' },
        preview: previewOf([iosEntry('ready')]),
        runs: [],
        buildReady: false,
      },
    })
    await flushPromises()
    expect(extView.find('[data-od-id="ios-ota-install"]').exists()).toBe(false)
    expect(extView.text()).toContain('仅限同局域网 Wi-Fi 设备扫码直装')
    extView.unmount()

    // 自有局域网域名（HTTPS 且 user.entry='lan'）照常显示无线 OTA 按钮。
    vi.stubGlobal('location', {
      origin: 'https://lan.company.example:8443',
      protocol: 'https:',
      hostname: 'lan.company.example',
    })
    const lanView = mount(IssueBuildPreview, {
      props: {
        number: 38,
        pid: project.id,
        bug: issue('retest'),
        user: { ...reporter, entry: 'lan' },
        preview: previewOf([iosEntry('ready')]),
        runs: [],
        buildReady: false,
      },
    })
    await flushPromises()
    expect(lanView.find('[data-od-id="ios-ota-install"]').exists()).toBe(true)
    expect(lanView.text()).not.toContain('仅限同局域网 Wi-Fi 设备扫码直装')
  })

  it('带 ?ipa=<run_id> 打开问题详情时自动切换到 iOS 标签页并清理地址参数', async () => {
    setActivePinia(createPinia())
    const replace = vi.fn()
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: {
        bug: issue('retest'),
        events: [],
        runs: [],
        // Android run_id=99 比 iOS run_id=41 更大，验证 ?ipa=41 会主动聚焦到 iOS 标签
        preview: previewOf([androidEntry('ready', 99), iosEntry('ready', builtIosInfo, 41)]),
      },
    })
    vi.spyOn(useWorkspace(), 'loadProjects').mockResolvedValue(undefined)
    useWorkspace().user = reporter

    const view = mount(IssueView, {
      props: { project },
      global: {
        provide: {
          [routeLocationKey]: {
            name: 'issue',
            path: `/p/${project.id}/bugs/38`,
            params: { number: '38' },
            query: { ipa: '41' },
          },
          [routerKey]: { replace },
        },
        stubs: { RouterLink: RouterLinkStub },
      },
    })
    await flushPromises()

    const selected = view.get('[role="tab"][aria-selected="true"]')
    expect(selected.text()).toContain('iOS')
    expect(replace).toHaveBeenCalledWith({ query: { ipa: undefined } })
  })
})

describe('双端 APK + IPA 发布上传与项目设置', () => {
  it('双端已登记时发布复测弹窗可同时上传 APK 与 IPA 并随 release 一并提交', async () => {
    FakeXhr.requests = []
    vi.stubGlobal('XMLHttpRequest', FakeXhr)

    const view = mount(IssueActions, {
      props: {
        bug: issue('modified'),
        user: admin,
        preview: previewOf([
          androidEntry('idle', null),
          iosEntry('idle', { step: '' }, null, { reserved: false }),
        ]),
        pending: false,
        error: '',
      },
      attachTo: document.body,
    })

    const releaseBtn = view.findAll('button').find((b) => b.text() === '发布复测')
    await releaseBtn?.trigger('click')
    await flushPromises()

    const dialog = view.get('dialog')
    expect(dialog.text()).toContain('Android（APK）或 iOS（IPA）')
    const inputs = dialog.findAll('input[type="file"]')
    expect(inputs).toHaveLength(2)

    const apkFile = new File(['apk'], 'app.apk')
    Object.defineProperty(inputs[0]!.element, 'files', { value: [apkFile], configurable: true })
    await inputs[0]!.trigger('change')
    const stagedApk: ApkUpload = {
      token: 'tok-apk-1',
      package_name: 'com.sample.app',
      version_name: '1.2.0',
      version_code: 42,
      label: '示例应用',
      size: 1024,
      sha256,
    }
    FakeXhr.requests[0]!.reply(200, stagedApk)
    await flushPromises()

    const ipaFile = new File(['ipa'], 'app.ipa')
    Object.defineProperty(inputs[1]!.element, 'files', { value: [ipaFile], configurable: true })
    await inputs[1]!.trigger('change')
    const stagedIpa: IpaUpload = {
      token: 'tok-ipa-1',
      bundle_id: 'com.sample.iosapp',
      version_name: '1.2.0',
      build_number: '42',
      label: '示例应用 iOS',
      team_id: 'TEAM123456',
      export_method: 'development',
      device_count: 8,
      profile_expires_at: '2027-07-08T00:00:00+00:00',
      size: 2048,
      sha256,
    }
    FakeXhr.requests[1]!.reply(200, stagedIpa)
    await flushPromises()

    await dialog.get('input:not([type="file"])').setValue('1.2.0-rc.1')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'release', version: '1.2.0-rc.1', apk: 'tok-apk-1', ipa: 'tok-ipa-1' }],
    ])
  })

  it('项目设置展示已登记的 iOS 预览开关与未登记时的 CLI 向导提示', async () => {
    setActivePinia(createPinia())
    const current: Project = {
      ...project,
      id: 'P0009',
      repos: [
        {
          path: '/work/flutter_app',
          name: 'flutter_app',
          stack: 'flutter',
          branch: 'develop',
          checks: [],
          blockers: [],
          managers: ['fvm'],
          guides: [],
        },
      ],
      ios: {
        configured: true,
        enabled: true,
        auto_build: false,
        bundle_id: 'com.sample.iosapp',
        build_ready: true,
        restore: [],
        watch: [],
        single_repo: true,
        reasons: [],
      },
    }
    useWorkspace().user = admin
    useWorkspace().projects = [current]
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({ response: new Response(), data: current.repos })
      .mockResolvedValueOnce({
        response: new Response(),
        data: { branches: ['develop'], default: 'develop' },
      })
      .mockResolvedValue({ response: new Response(), data: [] })
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: current,
    })

    const view = mount(SettingsView, { props: { project: current } })
    await flushPromises()
    expect(view.text()).toContain('启用 iOS 预览')
    expect(view.text()).toContain('Bundle ID：com.sample.iosapp')
    expect(view.get('[data-od-id="unconfigured-android"]').text()).toContain(
      'bugpilot android set --project P0009',
    )
    expect(view.find('[data-od-id="unconfigured-ios"]').exists()).toBe(false)

    const iosSection = view
      .findAll('.setting-section')
      .find((s) => s.find('h3').exists() && s.get('h3').text() === 'iOS 安装包')
    const toggles = iosSection?.findAll('input[type=checkbox]') ?? []
    await toggles[1]?.setValue(true)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { ios_auto_build: true } }),
    )
  })
})
