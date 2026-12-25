import {
  type DOMWrapper,
  type VueWrapper,
  RouterLinkStub,
  enableAutoUnmount,
  flushPromises,
  mount,
} from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { routerKey, routeLocationKey } from 'vue-router'
import { api, sessionEvents } from '../src/api'
import type { AndroidPreview, ApkUpload, Bug, BuildPreview, Preview, Run, User } from '../src/api'
import { testVersionLabels } from '../src/buildPlatforms'
import IssueActions from '../src/components/IssueActions.vue'
import IssueBuildPreview from '../src/components/IssueBuildPreview.vue'
import RunRecord from '../src/components/RunRecord.vue'
import { useWorkspace } from '../src/stores/workspace'
import { APK_OVERSIZE, uploadApk } from '../src/uploads'
import IssueView from '../src/views/IssueView.vue'
import { admin, bug, preview as webPreview, project, reporter } from './fixtures'

// 发布复测附安装包：统一卡里的就绪内容、上传与替换、扫码下载。示例数据取自设计稿。

type BuildStatus = NonNullable<BuildPreview['status']>
type Card = ReturnType<typeof mountCard>
type Actions = ReturnType<typeof mountActions>

const commit = 'a7c91f2c9d41b6e0f3a5d7c9b1e3f5a7c9d1b3e5'
const sha256 = '9f3c27a1e5d0b8e41c6a7b2d9e0f3a5d7c1b8e46092ad3f5c7e1b4a6d8f0c2e3b'
const cert = 'ab'.repeat(32)
const downloadUrl = '/api/projects/client/runs/30/apk'
const qrUrl = '/api/projects/client/runs/30/apk/qr.png'
const releaseVersion = '0.1.0-debug 构建 3'
const scanHint = '用系统相机或浏览器扫码，微信扫一扫不能下载 APK。'
const overwrite = '会覆盖已安装的正式版并保留数据；设备上的版本更高时，需要先卸载。'

const uploadedInfo: AndroidPreview = {
  source: 'upload',
  label: '示例应用（调试）',
  version_name: '0.1.0-debug',
  version_code: 100,
  size: 45_927_629,
  sha256,
  package_name: 'com.example.app',
  cert_sha256: cert,
  ready_at: '2026-12-23T14:36:00+08:00',
  download_url: downloadUrl,
  qr_url: qrUrl,
}
const builtInfo: AndroidPreview = {
  ...uploadedInfo,
  source: 'build',
  origin: 'auto',
  step: 'pack',
  ready_at: '2026-12-23T14:32:00+08:00',
  download_url: '/api/projects/client/runs/15/apk',
  qr_url: '/api/projects/client/runs/15/apk/qr.png',
}
// 被移除的上传安装包：来源与记录还在，只是不再提供下载与二维码。
const removedInfo: AndroidPreview = { ...uploadedInfo, download_url: '', qr_url: '' }
const staged: ApkUpload = {
  token: 'tok-1',
  package_name: 'com.example.app',
  version_name: '0.1.0-debug',
  version_code: 100,
  label: '示例应用（调试）',
  size: 45_927_629,
  sha256,
}

const android = (
  status: BuildStatus,
  info: AndroidPreview,
  runId: number | null,
  extra: Partial<BuildPreview> = {},
): BuildPreview => ({
  platform: 'android',
  enabled: true,
  auto: true,
  status,
  run_id: runId,
  error: '',
  android: info,
  ...extra,
})
const wechat = (status: BuildStatus, extra: Partial<BuildPreview> = {}): BuildPreview => ({
  platform: 'wechat',
  enabled: true,
  auto: true,
  status,
  run_id: 22,
  error: '',
  wechat: { target: 'test', targets: ['test'], origin: 'auto', can_refresh: false },
  ...extra,
})
const previewOf = (platforms: BuildPreview[], extra: Partial<Preview> = {}): Preview => ({
  enabled: false,
  status: 'idle',
  commit,
  target_branch: 'develop',
  platforms,
  ...extra,
})
const issue = (status: Bug['status'], extra: Partial<Bug> = {}): Bug => ({
  ...bug,
  number: 38,
  status,
  description: '日程提醒在 Android 14 上不弹出',
  ...extra,
})
const released = () => issue('retest', { test_version: releaseVersion })
const releaseRun = (id: number, apk: boolean): Run => ({
  id,
  project_id: project.id,
  number: 38,
  stage: 'release',
  result: 'released',
  branch: '',
  error: '',
  analysis: '',
  summary: releaseVersion,
  commits: [],
  tests: [],
  started_at: '2026-12-23T14:44:00+08:00',
  finished_at: '2026-12-23T14:44:00+08:00',
  apk,
})

function mountCard(options: { bug: Bug; user?: User; preview: Preview }) {
  return mount(IssueBuildPreview, {
    props: {
      number: 38,
      pid: project.id,
      bug: options.bug,
      user: options.user ?? admin,
      preview: options.preview,
      runs: [],
      // 这里只看已登记构建命令的项目
      buildReady: true,
    },
    // 挂到文档里才能断言焦点落在哪个元素上。
    attachTo: document.body,
  })
}
function mountActions(current: Bug, preview: Preview | undefined, user: User = admin) {
  return mount(IssueActions, {
    props: { bug: current, user, preview, pending: false, error: '' },
    attachTo: document.body,
  })
}
const texts = (root: { findAll(selector: string): Array<{ text(): string }> }, selector: string) =>
  root.findAll(selector).map((item) => item.text())
const compact = (value: string) => value.replace(/\s+/g, '')
const cells = (view: Card) => view.findAll('.phase-strip li')
const labels = (view: Card) => cells(view).map((cell) => cell.get('.step-full').text())
const findButton = <T extends { text(): string }>(
  root: { findAll(selector: string): T[] },
  text: string,
) => root.findAll('button').find((button) => button.text() === text)
function dialogLabel(view: VueWrapper, dialog: Dialog) {
  const id = dialog.attributes('aria-labelledby')
  const title = id ? view.find(`#${id}`) : undefined
  return title?.exists() ? title.text() : ''
}
// 统一卡里的按钮把触发它的元素放在 currentTarget 上，弹窗关闭后焦点回到那里。
function clickOn(trigger: HTMLElement) {
  const event = new MouseEvent('click')
  Object.defineProperty(event, 'currentTarget', { value: trigger })
  return event
}

// 弹窗内的元素：find 的返回值不带 exists，断言存在与否时直接查元素。
type Dialog = Pick<DOMWrapper<Element>, 'element' | 'text' | 'trigger' | 'attributes'> & {
  get(selector: string): Omit<DOMWrapper<Element>, 'exists'>
  findAll(selector: string): Array<Omit<DOMWrapper<Element>, 'exists'>>
}
const has = (dialog: Dialog, selector: string) => dialog.element.querySelector(selector) != null

// 上传用 XMLHttpRequest 取进度：这里用一个可以手动推进的替身。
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
  progress(loaded: number, total: number) {
    const event = Object.assign(new Event('progress'), { lengthComputable: true, loaded, total })
    this.upload.dispatchEvent(event)
  }
}
const lastRequest = () => {
  const request = FakeXhr.requests.at(-1)
  expect(request).toBeDefined()
  return request as FakeXhr
}
async function pickApk(dialog: Dialog, name = 'sample-debug.apk') {
  const file = new File(['apk bytes'], name, { type: 'application/vnd.android.package-archive' })
  const input = dialog.get('input[type="file"]')
  Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
  await input.trigger('change')
  await flushPromises()
  return file
}
async function openDialog(view: Actions, label: string) {
  await findButton(view, label)?.trigger('click')
  await flushPromises()
  return view.get('dialog')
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

describe('统一卡里就绪的 Android 安装包', () => {
  it('管理员上传：三格阶段条走到就绪，信息在左、二维码在右', () => {
    const view = mountCard({
      bug: released(),
      preview: previewOf([android('ready', uploadedInfo, 30)], {
        acceptance_run_id: 30,
        acceptance_platform: 'release',
      }),
    })
    expect(labels(view)).toEqual(['上传', '校验', '就绪'])
    expect(cells(view).map((cell) => cell.classes('step-done'))).toEqual([true, true, false])
    expect(
      cells(view)
        .find((cell) => cell.attributes('aria-current') === 'step')
        ?.text(),
    ).toBe('就绪')
    const layout = view.get('.package-layout')
    expect(layout.element.children[0]?.classList).toContain('version-info')
    expect(layout.element.children[1]?.classList).toContain('package-qr')
    expect(layout.get('.source-badge').text()).toBe('管理员上传')
    expect(layout.get('.source-badge').classes()).toContain('upload')
    expect(layout.get('.package-title').text()).toBe('示例应用（调试）0.1.0-debug')
    const download = layout.get('a.install-button')
    expect(download.attributes('href')).toBe(downloadUrl)
    expect(download.attributes('download')).toBe('')
    expect(download.classes()).toContain('button-primary')
    expect(compact(download.text())).toBe('下载安装43.8MiB')
    expect(texts(layout, '.package-actions .text-button')).toEqual(['安装步骤', '校验信息'])
    expect(texts(layout, '.version-meta dt')).toEqual(['包名', '版本号', '提交', '就绪'])
    expect(texts(layout, '.version-meta dd').slice(0, 3)).toEqual([
      'com.example.app',
      '100',
      'a7c91f2c',
    ])
    expect(layout.get('.version-meta time').attributes('datetime')).toBe(uploadedInfo.ready_at)
    expect(compact(layout.get('.overwrite-note').text())).toBe(`安装前知道${overwrite}`)
    const figure = layout.get('figure')
    expect(figure.get('img').attributes('src')).toBe(qrUrl)
    expect(figure.get('img').attributes('alt')).toBe('下载安装包的二维码')
    expect(figure.get('figcaption').text()).toBe('系统相机或浏览器扫码')
    expect(figure.get('a[download]').attributes('download')).toBe('安装包下载二维码-30.png')
  })

  it('BugPilot 构建：沿用五格阶段条，就绪内容与上传的安装包一致，下载与二维码指向构建的运行', () => {
    const view = mountCard({
      bug: released(),
      preview: previewOf([android('ready', builtInfo, 15)]),
    })
    expect(labels(view)).toEqual(['排队', '安装依赖', '编译资源', '打包签名', '就绪'])
    expect(cells(view).filter((cell) => cell.classes('step-done'))).toHaveLength(4)
    const layout = view.get('.package-layout')
    expect(layout.get('.source-badge').text()).toBe('BugPilot 构建')
    expect(layout.get('.source-badge').classes()).not.toContain('upload')
    // 下载安装、安装步骤、校验信息、包名到就绪的信息、「安装前知道」与二维码都在。
    const download = layout.get('a.install-button')
    expect(download.attributes('href')).toBe('/api/projects/client/runs/15/apk')
    expect(download.attributes('download')).toBe('')
    expect(compact(download.text())).toBe('下载安装43.8MiB')
    expect(texts(layout, '.package-actions .text-button')).toEqual(['安装步骤', '校验信息'])
    expect(layout.get('.package-title').text()).toBe('示例应用（调试）0.1.0-debug')
    expect(texts(layout, '.version-meta dt')).toEqual(['包名', '版本号', '提交', '就绪'])
    expect(texts(layout, '.version-meta dd').slice(0, 3)).toEqual([
      'com.example.app',
      '100',
      'a7c91f2c',
    ])
    expect(layout.get('.version-meta time').attributes('datetime')).toBe(builtInfo.ready_at)
    expect(compact(layout.get('.overwrite-note').text())).toBe(`安装前知道${overwrite}`)
    const figure = layout.get('figure')
    expect(figure.get('img').attributes('src')).toBe('/api/projects/client/runs/15/apk/qr.png')
    expect(figure.get('figcaption').text()).toBe('系统相机或浏览器扫码')
    // 管理菜单里构建来源是查看构建日志，不是下载安装包。
    expect(texts(view, '.menu-items [role="menuitem"]')).toEqual(['查看构建日志', '停止并移除…'])
  })

  it('放大二维码：标题下是这一份的测试版本，放大后带扫码提示', async () => {
    const view = mountCard({
      bug: released(),
      preview: previewOf([android('ready', uploadedInfo, 30)]),
    })
    await view.get('figure .qr-link').trigger('click')
    const dialog = view.get('dialog.qr-dialog')
    expect(dialog.attributes('open')).toBeDefined()
    expect(dialog.get('h2').text()).toBe('安装包下载二维码')
    expect(dialog.get('.panel-head p').text()).toBe(releaseVersion)
    expect(dialog.get('.inset img').attributes('alt')).toBe('放大的下载安装包的二维码')
    expect(dialog.get('.qr-hint').text()).toBe(scanHint)
    view.unmount()

    const built = mountCard({
      bug: released(),
      preview: previewOf([android('ready', builtInfo, 15)]),
    })
    await built.get('figure .qr-link').trigger('click')
    expect(built.get('dialog.qr-dialog .panel-head p').text()).toBe('Android 预览 #15')
  })

  it('页脚与管理菜单按来源：上传的可替换，构建的可重新构建', async () => {
    const view = mountCard({
      bug: released(),
      preview: previewOf([android('ready', uploadedInfo, 30)]),
    })
    expect(texts(view, 'footer > .inline-actions > button')).toEqual(['替换安装包…'])
    expect(view.get('footer > p').text()).toBe('替换后旧安装包会被移除，复测版本以新上传的为准。')
    expect(texts(view, '.menu-items [role="menuitem"]')).toEqual(['下载安装包', '停止并移除…'])
    expect(view.get('.menu-items a').attributes('href')).toBe(downloadUrl)
    expect(view.get('.menu-items a').attributes('download')).toBe('')
    // 替换安装包就是再打开发布复测，不带端。
    await view.get('footer > .inline-actions > button').trigger('click')
    expect(view.emitted('action')?.[0]?.[0]).toMatchObject({ action: 'release' })
    expect(view.emitted('action')?.[0]?.[0]?.platform).toBeUndefined()
    view.unmount()

    const built = mountCard({
      bug: released(),
      preview: previewOf([android('ready', builtInfo, 15)]),
    })
    expect(texts(built, 'footer > .inline-actions > button')).toEqual(['重新构建'])
    expect(texts(built, '.menu-items [role="menuitem"]')).toEqual(['查看构建日志', '停止并移除…'])
    built.unmount()

    // 成员看得到安装包，但没有页脚。
    const member = mountCard({
      bug: released(),
      user: reporter,
      preview: previewOf([android('ready', uploadedInfo, 30)]),
    })
    expect(member.get('a.install-button').attributes('href')).toBe(downloadUrl)
    expect(member.find('footer').exists()).toBe(false)
    member.unmount()

    // 另一端还在构建时不能发布：替换让位给重新构建，说明也随之变化；管理菜单里仍可下载。
    const busy = mountCard({
      bug: released(),
      preview: previewOf([wechat('building'), android('ready', uploadedInfo, 30)]),
    })
    expect(texts(busy, 'footer > .inline-actions > button')).toEqual(['重新构建'])
    expect(busy.get('footer > p').text()).toBe(
      '重新构建会替换当前安装包并更新复测版本编号，不影响确认关闭。',
    )
    expect(texts(busy, '.menu-items [role="menuitem"]')).toEqual(['下载安装包', '停止并移除…'])
  })

  it('安装步骤与校验信息是卡内弹窗，关闭后焦点回到按钮', async () => {
    const view = mountCard({
      bug: released(),
      preview: previewOf([android('ready', uploadedInfo, 30)]),
    })
    const [steps, verify] = view.findAll('.package-actions .text-button')
    await steps?.trigger('click')
    await flushPromises()
    const dialog = view.get('dialog.sheet-dialog')
    expect(dialog.attributes('open')).toBeDefined()
    expect(dialog.get('h2').text()).toBe('安装步骤')
    expect(dialog.get('.panel-head p').text()).toBe('在 Android 手机上安装 示例应用（调试）')
    expect(dialog.findAll('.steps-list > li > span').map((item) => item.text())).toEqual([
      '1',
      '2',
      '3',
    ])
    // 下载链接要会话：第一步先登录，再下载并点开。
    const first = compact(dialog.get('.steps-list li').text())
    expect(first).toContain('登录BugPilot')
    expect(first).toContain('下载后点开安装包')
    expect(compact(dialog.get('.overwrite-note').text())).toBe(overwrite)
    await dialog.trigger('cancel')
    await flushPromises()
    expect(view.find('dialog.sheet-dialog').exists()).toBe(false)
    expect(document.activeElement).toBe(steps?.element)

    await verify?.trigger('click')
    await flushPromises()
    const facts = view.get('dialog.sheet-dialog')
    expect(facts.get('h2').text()).toBe('校验信息')
    expect(facts.get('.panel-head p').text()).toBe(releaseVersion)
    expect(texts(facts, 'dt')).toEqual(['包名', '版本号', '大小', 'SHA-256', '签名证书'])
    // 校验值与证书指纹给完整值。
    expect(texts(facts, 'dd')).toEqual([
      'com.example.app',
      '100',
      '43.8 MiB',
      sha256,
      `${cert}与登记一致`,
    ])
  })

  it('上传后被移除：三格都不亮，可以重新构建或在发布复测时再传一个', async () => {
    const view = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('stopped', removedInfo, 30)]),
    })
    expect(labels(view)).toEqual(['上传', '校验', '就绪'])
    expect(view.findAll('.step-done')).toHaveLength(0)
    expect(view.findAll('[aria-current="step"]')).toHaveLength(0)
    expect(view.get('.pending h3').text()).toBe('安装包已移除')
    expect(view.get('.pending > p').text()).toBe(
      '问题回到「已修改」。可以重新构建，或在发布复测时上传新的安装包。',
    )
    expect(texts(view, '.body .button')).toEqual(['构建安装包', '发布复测…'])
    expect(view.find('footer').exists()).toBe(false)
    view.unmount()

    const other = mountCard({
      bug: released(),
      preview: previewOf([wechat('ready'), android('stopped', removedInfo, 30)]),
    })
    await other.get('[role="tab"]:nth-child(2)').trigger('click')
    expect(other.get('.pending > p').text()).toBe('其他已就绪的端不受影响，仍可继续复测。')
  })

  it('进行中与失败的运行信息按来源显示', () => {
    const auto = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('building', { step: 'compile', origin: 'auto' }, 15)]),
    })
    expect(auto.text()).toContain('Android 构建 #15 · 修复后自动构建')
    auto.unmount()
    const manual = mountCard({
      bug: issue('modified'),
      preview: previewOf([
        android('failed', { step: 'compile', origin: 'manual' }, 15, {
          error: 'Gradle 打包失败（exit 1）',
        }),
      ]),
    })
    expect(manual.text()).toContain('Android 构建 #15 · 管理员手动')
  })
})

describe('发布复测附安装包', () => {
  const tokenPath = '/api/projects/{pid}/apk/{token}'
  const idleAndroid = previewOf([android('idle', { step: '' }, null)])

  beforeEach(() => {
    FakeXhr.requests = []
    vi.stubGlobal('XMLHttpRequest', FakeXhr)
  })

  it('登记了 Android 端时多出可选的安装包；选中文件立即上传并显示进度，上传中不能发布', async () => {
    const view = mountActions(issue('modified'), idleAndroid)
    const dialog = await openDialog(view, '发布复测')
    expect(dialogLabel(view, dialog)).toBe('发布复测')
    expect(dialog.get('.action-dialog-content > p').text()).toBe(
      '由管理员提供已准备好的测试版本，可以附一个 Android 安装包，供项目成员在详情页下载。',
    )
    const input = dialog.get('input[type="file"]')
    expect(input.attributes('accept')).toBe('.apk,application/vnd.android.package-archive')
    expect(dialog.get('.dropzone-pick').text()).toBe('拖入 APK，或点此选择文件')
    expect(dialog.get('#action-dialog-apk-hint').text()).toBe(
      '不超过 512 MiB。外网入口单次上传上限 100 MB，更大的包请在局域网入口上传。',
    )
    // 没选文件就是纯文字发布。
    expect(has(dialog, '[role="progressbar"]')).toBe(false)
    const file = await pickApk(dialog)
    const request = lastRequest()
    // 请求体是文件原始字节，不是 multipart。
    expect(request.method).toBe('POST')
    expect(request.url).toBe('/api/projects/client/apk')
    expect(request.headers['Content-Type']).toBe('application/octet-stream')
    expect(request.body).toBe(file)
    const track = dialog.get('.upload-track')
    expect(compact(track.text())).toBe('正在上传sample-debug.apk0%')
    const bar = track.get('[role="progressbar"]')
    expect(bar.attributes()).toMatchObject({
      'aria-valuenow': '0',
      'aria-valuemin': '0',
      'aria-valuemax': '100',
      'aria-label': '上传进度',
    })
    request.progress(22_963_814, 45_927_629)
    await flushPromises()
    expect(dialog.get('[role="progressbar"]').attributes('aria-valuenow')).toBe('50')
    expect(compact(dialog.get('.upload-line').text())).toBe('正在上传sample-debug.apk50%')
    await dialog.get('input:not([type="file"])').setValue('0.1.0-debug 构建 4')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toBeUndefined()
    expect(dialog.get('[role="alert"]').text()).toBe('安装包还在上传，请稍候。')
  })

  it('拖入文件同样上传，拖过时高亮', async () => {
    const view = mountActions(issue('modified'), idleAndroid)
    const dialog = await openDialog(view, '发布复测')
    const zone = dialog.get('.dropzone')
    await zone.trigger('dragenter')
    expect(zone.classes()).toContain('drag')
    await zone.trigger('dragleave')
    expect(zone.classes()).not.toContain('drag')
    await zone.trigger('dragover')
    expect(zone.classes()).toContain('drag')
    const file = new File(['apk bytes'], 'dropped.apk')
    const drop = new Event('drop', { bubbles: true, cancelable: true })
    Object.defineProperty(drop, 'dataTransfer', { value: { files: [file] } })
    zone.element.dispatchEvent(drop)
    await flushPromises()
    expect(lastRequest().body).toBe(file)
    // 拖放区一直在，进度出现在它下面；上传进行中不能再选文件。
    expect(dialog.get('.upload-track').text()).toContain('dropped.apk')
    expect(dialog.get('.dropzone-pick').attributes('disabled')).toBeDefined()
  })

  it('校验通过：显示包名、版本、大小与签名，发布时请求体带 apk', async () => {
    const view = mountActions(issue('modified'), idleAndroid)
    const dialog = await openDialog(view, '发布复测')
    await pickApk(dialog)
    lastRequest().reply(200, staged)
    await flushPromises()
    const result = dialog.get('.upload-result')
    expect(result.attributes('role')).toBe('status')
    expect(result.text()).toContain('校验通过')
    expect(texts(result, 'dt')).toEqual(['包名', '版本', '大小', '签名'])
    expect(texts(result, 'dd')).toEqual([
      'com.example.app',
      '0.1.0-debug（版本号 100）',
      '43.8 MiB',
      '与登记一致',
    ])
    // 拖放区留在上方，与设计稿一致。
    expect(has(dialog, '.dropzone')).toBe(true)
    expect(has(dialog, '[role="alert"]')).toBe(false)
    await dialog.get('input:not([type="file"])').setValue('0.1.0-debug 构建 4')
    await dialog.get('textarea').setValue('  覆盖安装后复测  ')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [
        {
          action: 'release',
          version: '0.1.0-debug 构建 4',
          text: '覆盖安装后复测',
          apk: 'tok-1',
        },
      ],
    ])
  })

  it('校验未通过：显示服务端的原因；移除文件后回到选择，不附安装包也能发布', async () => {
    const forget = vi.spyOn(api, 'DELETE')
    const view = mountActions(issue('modified'), idleAndroid)
    const dialog = await openDialog(view, '发布复测')
    await pickApk(dialog)
    const reason = '包名不符：安装包是 com.other.app，登记的是 com.example.app'
    lastRequest().reply(422, { detail: reason })
    await flushPromises()
    const bad = dialog.get('.upload-result.bad')
    expect(bad.text()).toContain('校验未通过')
    expect(bad.text()).toContain(reason)
    expect(has(dialog, '.upload-result.bad')).toBe(true)
    expect(dialog.get('.text-button').text()).toBe('移除文件')
    await dialog.get('.text-button').trigger('click')
    await flushPromises()
    // 服务端没有保留这个文件：不用请求移除，结果清掉后可以换一个文件。
    expect(forget).not.toHaveBeenCalled()
    expect(has(dialog, '.upload-result')).toBe(false)
    await dialog.get('input:not([type="file"])').setValue('0.1.0-debug 构建 4')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'release', version: '0.1.0-debug 构建 4' }],
    ])
  })

  it.each([
    ['超过上限', 413, null, APK_OVERSIZE],
    [
      '项目未登记',
      409,
      { detail: '项目未登记 Android 预览，请先在 Mac 上用命令行登记包名与签名证书' },
      '项目未登记 Android 预览，请先在 Mac 上用命令行登记包名与签名证书',
    ],
  ] satisfies [string, number, unknown, string][])(
    '%s：%s 时说明原因',
    async (_, status, body, text) => {
      const view = mountActions(issue('modified'), idleAndroid)
      const dialog = await openDialog(view, '发布复测')
      await pickApk(dialog)
      lastRequest().reply(status, body)
      await flushPromises()
      expect(dialog.get('.upload-result.bad').text()).toContain(text)
    },
  )

  it('连不上服务端时如实说明', async () => {
    const view = mountActions(issue('modified'), idleAndroid)
    const dialog = await openDialog(view, '发布复测')
    await pickApk(dialog)
    lastRequest().dispatchEvent(new Event('error'))
    await flushPromises()
    expect(dialog.get('.upload-result.bad').text()).toContain(
      '无法连接 BugPilot，请检查网络后重试。',
    )
  })

  it('移除安装包：请求服务端丢弃暂存的那一份，失败时保留并说明原因', async () => {
    const forget = vi
      .spyOn(api, 'DELETE')
      .mockResolvedValue({ response: new Response(), data: { removed: true } })
    const view = mountActions(issue('modified'), idleAndroid)
    const dialog = await openDialog(view, '发布复测')
    await pickApk(dialog)
    lastRequest().reply(200, staged)
    await flushPromises()
    expect(dialog.get('.text-button').text()).toBe('移除安装包')
    await dialog.get('.text-button').trigger('click')
    await flushPromises()
    expect(forget).toHaveBeenCalledWith(
      tokenPath,
      expect.objectContaining({ params: { path: { pid: 'client', token: 'tok-1' } } }),
    )
    expect(has(dialog, '.upload-result')).toBe(false)

    await pickApk(dialog)
    lastRequest().reply(200, staged)
    await flushPromises()
    forget.mockResolvedValueOnce({
      response: new Response(null, { status: 503 }),
      error: { detail: '安装包文件不存在' },
      data: undefined,
    })
    await dialog.get('.text-button').trigger('click')
    await flushPromises()
    expect(dialog.get('[role="alert"]').text()).toBe('安装包文件不存在')
    expect(dialog.get('.upload-result').text()).toContain('校验通过')
  })

  it('换一个文件时请服务端丢弃先前暂存的那一份，结果换成新文件的', async () => {
    const forget = vi
      .spyOn(api, 'DELETE')
      .mockResolvedValue({ response: new Response(), data: { removed: true } })
    const view = mountActions(issue('modified'), idleAndroid)
    const dialog = await openDialog(view, '发布复测')
    await pickApk(dialog, 'first.apk')
    lastRequest().reply(200, staged)
    await flushPromises()
    await pickApk(dialog, 'second.apk')
    expect(lastRequest().body).toBeInstanceOf(File)
    expect(forget).toHaveBeenCalledWith(
      tokenPath,
      expect.objectContaining({ params: { path: { pid: 'client', token: 'tok-1' } } }),
    )
    lastRequest().reply(422, { detail: '不是有效的 Android 安装包' })
    await flushPromises()
    expect(dialog.get('.upload-result.bad').text()).toContain('不是有效的 Android 安装包')
  })

  it('关闭弹窗时中断还没传完的上传，重新打开时不带上次的文件', async () => {
    const view = mountActions(issue('modified'), idleAndroid)
    const dialog = await openDialog(view, '发布复测')
    await pickApk(dialog)
    const request = lastRequest()
    await findButton(dialog, '取消')?.trigger('click')
    await flushPromises()
    expect(request.abort).toHaveBeenCalledOnce()
    const reopened = await openDialog(view, '发布复测')
    expect(has(reopened, '.dropzone')).toBe(true)
    expect(has(reopened, '.upload-track')).toBe(false)
  })

  it('上传遇到会话过期时与其余请求一样广播过期', async () => {
    const expired = vi.fn()
    sessionEvents.addEventListener('expired', expired)
    try {
      const pending = uploadApk('P 1', new File(['apk'], 'a.apk'), () => {})
      expect(lastRequest().url).toBe('/api/projects/P%201/apk')
      lastRequest().reply(401, { detail: '请登录' })
      await expect(pending).rejects.toMatchObject({ status: 401, message: '请登录' })
      expect(expired).toHaveBeenCalledOnce()
    } finally {
      sessionEvents.removeEventListener('expired', expired)
    }
  })

  it('待复测时替换管理员上传的安装包：走同一个发布复测弹窗，换了运行编号后关闭', async () => {
    const preview = previewOf([android('ready', uploadedInfo, 30)], {
      acceptance_run_id: 30,
      acceptance_platform: 'release',
    })
    const view = mountActions(released(), preview)
    // 「处理问题」仍只有关闭与打回，替换的入口在卡片里。
    expect(texts(view, '[data-od-id="issue-actions"] button')).toEqual(['关闭', '打回重开'])
    view.vm.choose('release', clickOn(document.createElement('button')))
    await flushPromises()
    const dialog = view.get('dialog')
    expect(dialogLabel(view, dialog)).toBe('替换安装包并发布复测')
    expect(has(dialog, '.dropzone')).toBe(true)
    await dialog.get('input:not([type="file"])').setValue('0.1.0-debug 构建 4')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'release', version: '0.1.0-debug 构建 4' }],
    ])
    // 发布成功后 Android 那一端换了运行编号：问题状态没变，弹窗照样关闭。
    await view.setProps({
      preview: previewOf([android('ready', uploadedInfo, 31)], {
        acceptance_run_id: 31,
        acceptance_platform: 'release',
      }),
    })
    expect(view.find('dialog').exists()).toBe(false)
    view.unmount()

    // 另一端还在构建时不能发布：替换的动作不打开弹窗。
    const busy = mountActions(
      released(),
      previewOf([wechat('building'), android('ready', uploadedInfo, 30)]),
    )
    busy.vm.choose('release', clickOn(document.createElement('button')))
    await flushPromises()
    expect(busy.find('dialog').exists()).toBe(false)
    busy.unmount()

    // 成员不能替换。
    const member = mountActions(released(), preview, reporter)
    member.vm.choose('release', clickOn(document.createElement('button')))
    await flushPromises()
    expect(member.find('dialog').exists()).toBe(false)
  })

  it('关闭弹窗的「本次验收」把上传的安装包写成发布时的测试版本', async () => {
    const view = mountActions(
      released(),
      previewOf([wechat('ready'), android('ready', uploadedInfo, 30)], { acceptance_run_id: 30 }),
    )
    const dialog = await openDialog(view, '关闭')
    expect(compact(dialog.get('.close-acceptance').text())).toBe(
      compact(
        `本次验收：微信预览#22（测试构建，提交 a7c91f2c，本地基线分支 develop）、${releaseVersion}（提交 a7c91f2c，本地基线分支 develop）。`,
      ),
    )
    // 上传的安装包没有运行编号可列。
    expect(dialog.findAll('.close-run')).toHaveLength(1)
  })

  it.each([
    ['只登记微信', previewOf([wechat('idle', { run_id: null })])],
    ['没有登记构建端', { ...webPreview, enabled: false, status: 'idle' as const, run_id: null }],
  ] satisfies [string, Preview | undefined][])(
    '%s 的项目：发布复测弹窗保持原样',
    async (_, shape) => {
      const view = mountActions(issue('modified'), shape)
      const dialog = await openDialog(view, '发布复测')
      expect(dialogLabel(view, dialog)).toBe('发布复测')
      expect(has(dialog, '.dropzone')).toBe(false)
      expect(has(dialog, 'input[type="file"]')).toBe(false)
      expect(dialog.text()).not.toContain('安装包')
      // 测试版本、处理说明与效果提示，和改动前一样是三块。
      expect(dialog.findAll('.action-dialog-content > *')).toHaveLength(3)
      expect(dialog.get('input').attributes('placeholder')).toBe('如：1.4.2-beta.1')
      await dialog.get('input').setValue('1.4.2-beta.1')
      await dialog.get('form').trigger('submit')
      expect(view.emitted('transition')).toEqual([[{ action: 'release', version: '1.4.2-beta.1' }]])
    },
  )
})

describe('问题详情里的扫码下载与替换', () => {
  function openIssue(current: { bug: Bug; preview: Preview }, query: Record<string, string> = {}) {
    setActivePinia(createPinia())
    const replace = vi.fn()
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: { ...current, events: [], runs: [] },
    })
    vi.spyOn(useWorkspace(), 'loadProjects').mockResolvedValue(undefined)
    useWorkspace().user = admin
    const view = mount(IssueView, {
      props: { project },
      global: {
        provide: {
          [routeLocationKey]: {
            name: 'issue',
            path: `/p/${project.id}/bugs/38`,
            params: { number: '38' },
            query,
          },
          [routerKey]: { replace },
        },
        stubs: { RouterLink: RouterLinkStub },
      },
    })
    return { view, replace }
  }
  // 已发布并附了安装包：Android 那一端就绪，运行编号是发布记录的编号。
  const offered = (runId: number) => {
    const info =
      runId === 30
        ? uploadedInfo
        : {
            ...uploadedInfo,
            download_url: `/api/projects/client/runs/${runId}/apk`,
            qr_url: `/api/projects/client/runs/${runId}/apk/qr.png`,
          }
    return previewOf([android('ready', info, runId)], {
      acceptance_run_id: runId,
      acceptance_platform: 'release',
    })
  }

  it('带 ?apk= 打开且正是当前就绪的安装包时自动下载一次，随后去掉参数', async () => {
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const { view, replace } = openIssue(
      { bug: released(), preview: offered(30) },
      { apk: '30', from: 'issues' },
    )
    await flushPromises()
    expect(click).toHaveBeenCalledOnce()
    const anchor = click.mock.contexts[0] as HTMLAnchorElement | undefined
    expect(anchor?.getAttribute('href')).toBe(downloadUrl)
    expect(anchor?.getAttribute('download')).toBe('')
    expect(document.querySelector('a[download]')).toBeNull()
    expect(replace).toHaveBeenCalledOnce()
    expect(replace).toHaveBeenCalledWith({ query: { from: 'issues', apk: undefined } })
    // 刷新详情不会再下载一次。
    await findButton(view.get('.toolbar-actions'), '刷新')?.trigger('click')
    await flushPromises()
    expect(click).toHaveBeenCalledOnce()
    expect(replace).toHaveBeenCalledOnce()
  })

  it.each([
    ['编号对不上', { apk: '31' }, android('ready', uploadedInfo, 30)],
    ['已没有下载地址', { apk: '30' }, android('ready', removedInfo, 30)],
    ['安装包已被移除', { apk: '30' }, android('stopped', removedInfo, 30)],
    ['参数不是运行编号', { apk: 'latest' }, android('ready', uploadedInfo, 30)],
    ['没有登记 Android', { apk: '30' }, wechat('ready')],
  ] satisfies [string, Record<string, string>, BuildPreview][])(
    '%s 时不下载，也不动地址',
    async (_, query, entry) => {
      const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
      const { replace } = openIssue({ bug: released(), preview: previewOf([entry]) }, query)
      await flushPromises()
      expect(click).not.toHaveBeenCalled()
      expect(replace).not.toHaveBeenCalled()
    },
  )

  it('「测试版本」在上传的安装包处写发布时填的文字；发布记录标出附了安装包', async () => {
    expect(
      testVersionLabels(
        previewOf([wechat('ready'), android('ready', uploadedInfo, 30)], {
          acceptance_platform: 'wechat',
        }),
        releaseVersion,
      ),
    ).toEqual(['微信预览 #22', releaseVersion])
    const { view } = openIssue({ bug: released(), preview: offered(30) })
    await flushPromises()
    expect(
      view.findAll('[data-od-id="issue-details"] .notice code').map((code) => code.text()),
    ).toEqual([releaseVersion])
    view.unmount()

    const record = mount(RunRecord, { props: { run: releaseRun(30, true) } })
    expect(record.get('.run-title').text()).toBe('运行 #30测试版本 · 附安装包')
    record.unmount()
    const plain = mount(RunRecord, { props: { run: releaseRun(29, false) } })
    expect(plain.get('.run-title').text()).toBe('运行 #29测试版本')
  })

  it('卡片里的「替换安装包…」打开发布复测弹窗，提交带 apk，成功后弹窗关闭', async () => {
    FakeXhr.requests = []
    vi.stubGlobal('XMLHttpRequest', FakeXhr)
    const post = vi
      .spyOn(api, 'POST')
      .mockResolvedValue({ response: new Response(), data: released() })
    const { view } = openIssue({ bug: released(), preview: offered(30) })
    await flushPromises()
    const card = view.get('[data-od-id="issue-build-preview"]')
    await card.get('footer > .inline-actions > button').trigger('click')
    await flushPromises()
    const dialog = view.get('dialog.action-dialog')
    expect(dialog.get('h2').text()).toBe('替换安装包并发布复测')
    await dialog.get('input:not([type="file"])').setValue('0.1.0-debug 构建 4')
    await pickApk(dialog)
    lastRequest().reply(200, staged)
    await flushPromises()
    // 发布成功后详情重新读取：Android 那一端换成新的运行编号。
    vi.mocked(api.GET).mockResolvedValue({
      response: new Response(),
      data: { bug: released(), events: [], runs: [], preview: offered(31) },
    })
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      '/api/projects/{pid}/bugs/{number}/transition',
      expect.objectContaining({
        body: { action: 'release', version: '0.1.0-debug 构建 4', apk: 'tok-1' },
      }),
    )
    expect(view.find('dialog.action-dialog').exists()).toBe(false)
    expect(card.get('a.install-button').attributes('href')).toBe('/api/projects/client/runs/31/apk')
  })
})
