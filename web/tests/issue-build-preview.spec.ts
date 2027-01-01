import { RouterLinkStub, enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { routeLocationKey } from 'vue-router'
import { api } from '../src/api'
import type { Bug, BuildPreview, Preview, Project, Run, User, WechatPreview } from '../src/api'
import IssueBuildPreview from '../src/components/IssueBuildPreview.vue'
import RunRecord from '../src/components/RunRecord.vue'
import { useWorkspace } from '../src/stores/workspace'
import IssueView from '../src/views/IssueView.vue'
import { admin, bug, project, reporter } from './fixtures'

type BuildStatus = NonNullable<BuildPreview['status']>
type Card = ReturnType<typeof mountCard>
const commit = 'a7c91f2c9d41b6e0f3a5d7c9b1e3f5a7c9d1b3e5'
const qrUrl = '/api/projects/client/bugs/38/previews/22/qr'
const generatedAt = '2026-12-23T14:30:00+08:00'
const wechatInfo: WechatPreview = {
  target: 'test',
  targets: ['test'],
  origin: 'auto',
  appid: 'wx7d39a2c6b0845e1f',
  robot: 3,
  qr_url: qrUrl,
  qr_generated_at: generatedAt,
  qr_count: 1,
  can_refresh: true,
  placeholder: false,
}

const wechat = (status: BuildStatus, extra: Partial<BuildPreview> = {}): BuildPreview => ({
  platform: 'wechat',
  enabled: true,
  auto: true,
  status,
  run_id: 22,
  error: '',
  wechat: wechatInfo,
  ...extra,
})
const android = (status: BuildStatus, extra: Partial<BuildPreview> = {}): BuildPreview => ({
  platform: 'android',
  enabled: true,
  auto: true,
  status,
  run_id: 15,
  error: '',
  android: { step: 'pack' },
  ...extra,
})
const ios: BuildPreview = {
  platform: 'ios',
  enabled: true,
  status: 'idle',
  reserved: true,
  run_id: null,
  error: '',
}
const previewOf = (platforms: BuildPreview[], extra: Partial<Preview> = {}): Preview => ({
  enabled: false,
  status: 'idle',
  commit,
  branch: 'bugpilot/bug-client-3',
  target_branch: 'develop',
  acceptance_run_id: 22,
  acceptance_platform: 'wechat',
  merge_on_close: true,
  platforms,
  ...extra,
})
const issue = (status: Bug['status'], extra: Partial<Bug> = {}): Bug => ({
  ...bug,
  number: 38,
  status,
  description: '日程提醒在 Android 14 上不弹出',
  test_version: '',
  ...extra,
})
const buildRun = (id: number, platform: string, result = 'running'): Run => ({
  id,
  project_id: project.id,
  number: 38,
  stage: 'build',
  result,
  platform,
  branch: 'bugpilot/bug-client-3',
  error: '',
  analysis: '',
  summary: '',
  commits: [],
  tests: [],
  started_at: '2026-12-23T14:32:00+08:00',
  finished_at: '',
})
const runs: Run[] = [buildRun(22, 'wechat', 'ready'), buildRun(15, 'android')]

function mountCard(options: {
  bug: Bug
  user?: User
  preview: Preview
  runList?: Run[]
  // 项目是否已登记 Android 构建命令；没写时按已登记
  buildReady?: boolean
}) {
  return mount(IssueBuildPreview, {
    props: {
      number: 38,
      pid: project.id,
      bug: options.bug,
      user: options.user ?? admin,
      preview: options.preview,
      runs: options.runList ?? runs,
      buildReady: options.buildReady ?? true,
    },
    // 挂到文档里才能断言焦点落在哪个标签上。
    attachTo: document.body,
  })
}
const texts = (view: Card, selector: string) => view.findAll(selector).map((item) => item.text())
const tab = (view: Card, index: number) => view.findAll('[role="tab"]')[index]
const selectedTab = (view: Card) => view.find('[role="tab"][aria-selected="true"]')
const compact = (value: string) => value.replace(/\s+/g, '')
const press = async (view: Card, index: number, key: string) => {
  await tab(view, index)?.trigger('keydown', { key })
  await flushPromises()
}
const logPath = '/api/projects/{pid}/runs/{run_id}/log'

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
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('端切换', () => {
  const preview = previewOf([wechat('ready'), android('building'), ios])

  it('默认选中就绪且运行编号最大的端，标签带状态与预留标记', () => {
    const view = mountCard({ bug: issue('retest'), preview })
    const tabs = view.findAll('[role="tab"]')
    expect(view.get('[role="tablist"]').attributes('aria-label')).toBe('选择要查看的端')
    expect(tabs.map((item) => compact(item.text()))).toEqual([
      '微信小程序，可复测',
      'Android，构建中',
      'iOS预留，未构建',
    ])
    expect(tabs.map((item) => item.attributes('aria-selected'))).toEqual(['true', 'false', 'false'])
    expect(tabs.map((item) => item.attributes('tabindex'))).toEqual(['0', '-1', '-1'])
    // 就绪黄、构建中青、未构建白。
    expect(tabs.map((item) => item.get('.lamp').classes())).toEqual([
      ['lamp', 'y'],
      ['lamp', 'c'],
      ['lamp'],
    ])
    const panel = view.get('[role="tabpanel"]')
    expect(panel.attributes('aria-labelledby')).toBe(tabs[0]?.attributes('id'))
    expect(tabs.every((item) => item.attributes('aria-controls') === panel.attributes('id'))).toBe(
      true,
    )
    expect(panel.text()).toContain('微信预览 #22')
  })

  it('点选或方向键切换后保持所选端，焦点跟着移动，首尾循环', async () => {
    const view = mountCard({ bug: issue('retest'), preview })
    await tab(view, 1)?.trigger('click')
    expect(view.get('[role="tabpanel"]').text()).toContain('正在打包签名')
    await press(view, 1, 'ArrowRight')
    expect(compact(selectedTab(view).text())).toBe('iOS预留，未构建')
    expect(document.activeElement).toBe(tab(view, 2)?.element)
    expect(view.get('[role="tabpanel"]').text()).toContain('还没有安装包')
    await press(view, 2, 'ArrowRight')
    expect(compact(selectedTab(view).text())).toBe('微信小程序，可复测')
    expect(document.activeElement).toBe(tab(view, 0)?.element)
    await press(view, 0, 'ArrowLeft')
    expect(document.activeElement).toBe(tab(view, 2)?.element)
    await press(view, 2, 'Home')
    expect(document.activeElement).toBe(tab(view, 0)?.element)
    await press(view, 0, 'End')
    expect(document.activeElement).toBe(tab(view, 2)?.element)
    // 其他键不切换，焦点留在原地。
    await press(view, 2, 'ArrowDown')
    expect(document.activeElement).toBe(tab(view, 2)?.element)
    // 手动选过的端不会因为别的端后来就绪而跳走。
    await tab(view, 1)?.trigger('click')
    await view.setProps({ preview: previewOf([wechat('ready'), android('ready', { run_id: 99 })]) })
    expect(compact(selectedTab(view).text())).toBe('Android，可复测')
  })

  it('所选端消失后按默认规则重算；没有就绪的端时选最后一项', async () => {
    const view = mountCard({ bug: issue('retest'), preview })
    await tab(view, 1)?.trigger('click')
    await view.setProps({ preview: previewOf([wechat('building'), ios]) })
    expect(compact(selectedTab(view).text())).toBe('iOS预留，未构建')
    await view.setProps({
      preview: previewOf([wechat('failed', { error: 'CI 机器人不可用' })]),
    })
    // 只剩一个端时不再有端切换，状态回到卡头的徽章上。
    expect(view.find('[role="tablist"]').exists()).toBe(false)
    expect(view.get('.panel-head .badge').text()).toBe('生成失败')
    expect(view.get('.panel-head .badge').classes()).toContain('badge-negative')
    expect(view.get('.body').text()).toContain('生成失败')
  })
})

describe('单端 Android', () => {
  it('没有端切换，卡头是标题、说明与状态徽章', () => {
    const view = mountCard({ bug: issue('modified'), preview: previewOf([android('building')]) })
    expect(view.find('[role="tablist"]').exists()).toBe(false)
    expect(view.find('[role="tabpanel"]').exists()).toBe(false)
    expect(view.get('h2').text()).toBe('Android 安装包')
    expect(view.get('.panel-head p').text()).toBe('先看这一包走到哪一步，再下载或等待。')
    expect(view.get('.panel-head .badge').text()).toBe('构建中')
    expect(view.get('.panel-head .badge').classes()).toContain('badge-fixing')
    expect(texts(view, '.body .button')).toEqual(['停止构建'])
    expect(view.get('.body').text()).toContain('构建在隔离目录里进行')
  })
})

describe('阶段条', () => {
  const cells = (view: Card) => view.findAll('.phase-strip li')
  const labels = (view: Card) => cells(view).map((cell) => cell.get('.step-full').text())
  const current = (view: Card) =>
    cells(view).find((cell) => cell.attributes('aria-current') === 'step')
  const currentLabel = (view: Card) => current(view)?.get('.step-full').text()

  it('Android 五格：构建中按执行器的阶段高亮，前面的打勾', () => {
    const view = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('building', { android: { step: 'compile' } })]),
    })
    expect(view.get('.phase-strip').attributes('aria-label')).toBe('Android阶段')
    expect(labels(view)).toEqual(['排队', '安装依赖', '编译资源', '打包签名', '就绪'])
    expect(cells(view).map((cell) => cell.get('.step-short').text())).toEqual([
      '排队',
      '依赖',
      '编译',
      '打包',
      '就绪',
    ])
    expect(currentLabel(view)).toBe('编译资源')
    expect(cells(view).map((cell) => cell.classes('step-done'))).toEqual([
      true,
      true,
      false,
      false,
      false,
    ])
    expect(view.get('.phase-label').text()).toContain('正在编译资源')
    expect(view.text()).toContain('第 3 步 / 共 5 步')
  })

  it('失败停在出错的那一格并标出叉号；没有阶段信息时退回设计稿的默认格', async () => {
    const view = mountCard({
      bug: issue('modified'),
      preview: previewOf([
        android('failed', { error: 'Gradle 打包失败（exit 1）', android: { step: 'install' } }),
      ]),
    })
    expect(currentLabel(view)).toBe('安装依赖')
    expect(current(view)?.classes('step-failed')).toBe(true)
    expect(current(view)?.find('svg.lucide-x').exists()).toBe(true)
    expect(cells(view).map((cell) => cell.classes('step-done'))).toEqual([
      true,
      false,
      false,
      false,
      false,
    ])
    expect(view.get('.danger-note').text()).toContain(
      'Gradle 打包失败（exit 1），本轮没有产出安装包，问题仍为「已修改」。',
    )
    await view.setProps({
      preview: previewOf([
        android('failed', { error: '找不到唯一的修复提交', android: { step: '' } }),
      ]),
    })
    expect(currentLabel(view)).toBe('打包签名')
    expect(current(view)?.classes('step-failed')).toBe(true)
  })

  it('排队、就绪、未构建与微信四格各停在对应的格', async () => {
    const view = mountCard({
      bug: issue('modified'),
      preview: previewOf([wechat('queued'), android('ready')]),
    })
    // 默认选中的是已就绪的那一端。
    expect(labels(view)).toEqual(['排队', '安装依赖', '编译资源', '打包签名', '就绪'])
    expect(cells(view).map((cell) => cell.classes('step-done'))).toEqual([
      true,
      true,
      true,
      true,
      false,
    ])
    expect(currentLabel(view)).toBe('就绪')
    expect(current(view)?.classes()).toContain('step-running')
    // 就绪的安装包不再是第一步的占位：这份夹具不带包信息，只有来源标签与提交一行。
    expect(view.get('.package-layout .source-badge').text()).toBe('BugPilot 构建')
    expect(compact(view.get('.package-layout .version-meta').text())).toBe('提交a7c91f2c')
    await tab(view, 0)?.trigger('click')
    expect(labels(view)).toEqual(['排队', '构建', '出码', '就绪'])
    expect(currentLabel(view)).toBe('排队')
    expect(view.get('.phase-label').text()).toContain('排队中')
    await view.setProps({ preview: previewOf([wechat('idle'), android('stopped')]) })
    expect(view.findAll('[aria-current="step"]')).toHaveLength(0)
    expect(view.findAll('.step-done')).toHaveLength(0)
    expect(view.get('.pending').text()).toContain('尚未生成二维码')
    await tab(view, 1)?.trigger('click')
    expect(view.get('.pending').text()).toContain('安装包已移除')
    expect(view.get('.pending').text()).toContain('问题回到「已修改」')
  })
})

describe('卡身按所选端的状态', () => {
  it('构建中显示步骤、已用时、运行与提交；管理员可以展开日志和停止，成员只看到说明', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-23T14:38:24+08:00'))
    const view = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('building')]),
      runList: [{ ...buildRun(15, 'android'), started_at: '2026-12-23T14:35:12+08:00' }],
    })
    expect(view.text()).toContain('正在打包签名')
    expect(view.text()).toContain('第 4 步 / 共 5 步 · 已用时 3 分 12 秒')
    expect(view.text()).toContain('Android 构建 #15 · 管理员手动')
    expect(view.text()).toContain('构建在隔离目录里进行，单轮最长 35 分钟；完成后自动进入待复测。')
    expect(texts(view, '.body .button')).toEqual(['停止构建'])
    expect(view.get('details').attributes('open')).toBeUndefined()
    const log = vi
      .spyOn(api, 'GET')
      .mockResolvedValue({ response: new Response(), data: { text: null } })
    ;(view.get('details').element as HTMLDetailsElement).open = true
    await view.get('details').trigger('toggle')
    await flushPromises()
    expect(log).toHaveBeenCalledWith(
      logPath,
      expect.objectContaining({ params: { path: { pid: project.id, run_id: 15 } } }),
    )
    expect(view.get('details').text()).toContain('执行器还没有写入日志。')
    view.unmount()

    const queued = mountCard({
      bug: issue('modified'),
      preview: previewOf([wechat('queued')]),
      runList: [{ ...buildRun(22, 'wechat'), started_at: '2026-12-23T14:37:44+08:00' }],
    })
    expect(queued.get('.phase-label').text()).toContain('排队中')
    expect(queued.text()).toContain('第 1 步 / 共 4 步 · 已等待 40 秒')
    expect(queued.text()).toContain('等待执行器开始构建')
    expect(queued.text()).toContain('微信构建 #22 · 自动出码')
    expect(queued.text()).not.toContain('正在从本轮修复提交构建小程序。')
    queued.unmount()

    const member = mountCard({
      bug: issue('modified'),
      user: reporter,
      preview: previewOf([android('queued')]),
    })
    expect(member.get('.phase-label').text()).toContain('排队等待执行器')
    expect(member.text()).toContain('仅管理员可以停止构建或查看日志。')
    expect(member.find('details').exists()).toBe(false)
    expect(member.findAll('.body button')).toHaveLength(0)
  })

  it('失败时说明本轮没有产出、其他端的情况；管理员可以重试和查看日志', async () => {
    const view = mountCard({
      bug: issue('retest'),
      preview: previewOf([wechat('ready'), android('failed', { error: 'Gradle 打包失败' })]),
    })
    await tab(view, 1)?.trigger('click')
    expect(view.get('.danger-note').text()).toContain('构建失败')
    expect(view.get('.danger-note').text()).toContain(
      'Gradle 打包失败，本轮没有产出安装包，其他端已就绪，仍可继续复测。',
    )
    // 待复测时失败的那一端也可以重试：服务端对手动生成接受待复测，设计稿在这个状态给出重试。
    expect(texts(view, '.body button')).toEqual(['重试 Android 构建', '查看日志'])
    expect(view.text()).toContain('Android 构建 #15')
    view.unmount()

    const retryable = mountCard({
      bug: issue('modified'),
      preview: previewOf([wechat('building'), android('failed', { error: 'gradlew 缺失' })]),
    })
    await tab(retryable, 1)?.trigger('click')
    expect(retryable.get('.danger-note').text()).toContain('其他端仍在构建，不受影响。')
    expect(texts(retryable, '.body button')).toEqual(['重试 Android 构建', '查看日志'])
    await retryable.get('.body .button').trigger('click')
    expect(retryable.emitted('action')?.[0]?.[0]).toMatchObject({
      action: 'start_preview',
      platform: 'android',
    })
    retryable.unmount()

    const member = mountCard({
      bug: issue('modified'),
      user: reporter,
      preview: previewOf([android('failed', { error: 'gradlew 缺失' })]),
    })
    expect(compact(member.get('.danger-note').text())).toBe(
      '构建失败gradlew缺失，本轮没有产出安装包，问题仍为「已修改」。',
    )
    expect(member.text()).toContain('已通知管理员处理，请等待新的复测版本。')
    expect(member.findAll('button')).toHaveLength(0)
  })

  it('日志弹窗在打开时请求，执行器还没写入时如实说明', async () => {
    const view = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('failed', { error: 'gradlew 缺失' })]),
    })
    const log = vi
      .spyOn(api, 'GET')
      .mockResolvedValue({ response: new Response(), data: { text: null } })
    await view.get('.text-button').trigger('click')
    await flushPromises()
    expect(log).toHaveBeenCalledWith(
      logPath,
      expect.objectContaining({ params: { path: { pid: project.id, run_id: 15 } } }),
    )
    const dialog = view.get('dialog.log-dialog')
    expect(dialog.attributes('open')).toBeDefined()
    expect(dialog.get('h2').text()).toBe('构建日志')
    expect(dialog.text()).toContain('Android 构建 #15')
    expect(dialog.text()).toContain('a7c91f2')
    expect(dialog.get('.log-viewport').text()).toContain('执行器还没有写入日志。')
    expect(dialog.text()).toContain('日志已脱敏，完整内容在常驻 Mac 上用 bugpilot log 15 查看。')
    expect(dialog.get('.log-copy-button').attributes('disabled')).toBeDefined()
    await dialog.trigger('cancel')
    await flushPromises()
    expect(view.find('dialog.log-dialog').exists()).toBe(false)
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    log.mockResolvedValue({ response: new Response(), data: { text: '== 安装依赖 ==' } })
    await view.get('.text-button').trigger('click')
    await flushPromises()
    expect(view.get('dialog.log-dialog .log-viewport pre.build-log').text()).toBe('== 安装依赖 ==')
    const copyButton = view.get('dialog.log-dialog .log-copy-button')
    expect(copyButton.attributes('disabled')).toBeUndefined()
    await copyButton.trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('== 安装依赖 ==')
    expect(copyButton.text()).toContain('已复制')
    // 关闭后焦点回到打开它的按钮。
    await view.get('dialog.log-dialog').trigger('cancel')
    expect(document.activeElement).toBe(view.get('.text-button').element)
  })

  it('未构建与已停止时说明下一步；管理员得到生成与发布复测，成员等待管理员', async () => {
    const view = mountCard({
      bug: issue('modified'),
      preview: previewOf([wechat('idle'), android('stopped')]),
    })
    // 没有就绪的端时默认看最后一项。
    expect(view.get('.pending').text()).toContain('安装包已移除')
    expect(view.get('.pending').text()).toContain('问题回到「已修改」。')
    expect(texts(view, '.body .button')).toEqual(['构建 Android 安装包', '发布复测…'])
    expect(view.get('.body .button').classes()).not.toContain('button-primary')
    await tab(view, 0)?.trigger('click')
    expect(view.get('.pending').text()).toContain('尚未生成二维码')
    expect(view.get('.pending').text()).toContain(
      '可由管理员生成预览码，或使用「发布复测」提供测试版本。',
    )
    expect(texts(view, '.body .button')).toEqual(['生成微信预览码', '发布复测…'])
    view.unmount()

    const stopped = mountCard({
      bug: issue('retest'),
      preview: previewOf([wechat('ready'), android('stopped')]),
    })
    await tab(stopped, 1)?.trigger('click')
    expect(stopped.get('.pending').text()).toContain('安装包已移除')
    expect(stopped.get('.pending').text()).toContain('其他已就绪的端不受影响，仍可继续复测。')
    expect(stopped.get('.pending').text()).not.toContain('问题回到「已修改」')
    // 另一端已就绪时问题保持待复测，已停止的这一端仍可以重新构建。
    expect(texts(stopped, '.body button')).toEqual(['构建 Android 安装包'])
    stopped.unmount()

    const single = mountCard({ bug: issue('modified'), preview: previewOf([android('idle')]) })
    expect(single.get('.pending h3').text()).toBe('还没有安装包')
    expect(compact(single.get('.pending > p').text())).toBe(
      '修复提交a7c91f2c尚未构建。安装包就绪后，问题自动进入待复测。',
    )
    expect(texts(single, '.body .button')).toEqual(['构建安装包', '发布复测…'])
    expect(single.get('.body .button').classes()).toContain('button-primary')
    single.unmount()

    const member = mountCard({
      bug: issue('modified'),
      user: reporter,
      preview: previewOf([android('idle')]),
    })
    expect(member.text()).toContain('等待管理员构建或发布复测。')
    expect(member.findAll('button')).toHaveLength(0)
    member.unmount()

    // 还没有修复提交的新问题不提「修复提交」，也不能生成。
    const fresh = mountCard({
      bug: issue('pending'),
      preview: previewOf([android('idle')], { commit: '' }),
    })
    expect(compact(fresh.get('.pending').text())).toBe(
      '还没有安装包安装包就绪后，问题自动进入待复测。',
    )
    expect(fresh.findAll('.body button')).toHaveLength(0)
  })

  it('停用的端失败后不能重试，管理员只能查看日志', () => {
    const disabled = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('failed', { error: 'gradlew 缺失', enabled: false })]),
    })
    expect(texts(disabled, '.body button')).toEqual(['查看日志'])
  })
})

describe('未登记构建命令', () => {
  // 能发布复测时顺带说可以附上传的安装包；待复测等不能发布的状态只说不能构建。
  const note = '尚未登记构建命令，暂不能构建；可在发布复测时附上安装包。'
  const shortNote = '尚未登记构建命令，暂不能构建。'
  const pendingNotes = (view: Card) => texts(view, '.pending > p')
  // 管理员上传的那一包：来源是上传，没有构建运行。
  const uploaded = (status: BuildStatus): BuildPreview =>
    android(status, { android: { step: 'pack', source: 'upload' } })

  it('未构建与已移除：管理员只得到发布复测和说明，说明里不再提重新构建', async () => {
    const idle = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('idle')]),
      buildReady: false,
    })
    expect(idle.get('.pending h3').text()).toBe('还没有安装包')
    expect(texts(idle, '.body .button')).toEqual(['发布复测…'])
    expect(pendingNotes(idle).at(-1)).toBe(note)
    expect(idle.text()).not.toContain('构建安装包')
    idle.unmount()

    const removed = mountCard({
      bug: issue('modified'),
      preview: previewOf([uploaded('stopped')]),
      buildReady: false,
    })
    expect(pendingNotes(removed)).toEqual([
      '问题回到「已修改」。可以在发布复测时上传新的安装包。',
      note,
    ])
    expect(texts(removed, '.body .button')).toEqual(['发布复测…'])
    removed.unmount()

    // 另一端已就绪时问题在待复测：这一端没有可做的操作，也不能发布复测，只剩说明。
    const other = mountCard({
      bug: issue('retest'),
      preview: previewOf([wechat('ready'), android('idle')]),
      buildReady: false,
    })
    await tab(other, 1)?.trigger('click')
    expect(other.findAll('.body button')).toHaveLength(0)
    expect(pendingNotes(other).at(-1)).toBe(shortNote)
  })

  it('多端时只影响 Android：失败与就绪的 Android 不再提供重试或重新构建，微信照常生成', async () => {
    const both = mountCard({
      bug: issue('modified'),
      preview: previewOf([wechat('idle'), android('idle')]),
      buildReady: false,
    })
    expect(texts(both, '.body .button')).toEqual(['发布复测…'])
    expect(both.get('.pending').text()).toContain(note)
    await tab(both, 0)?.trigger('click')
    expect(texts(both, '.body .button')).toEqual(['生成微信预览码', '发布复测…'])
    expect(both.get('.pending').text()).not.toContain(note)
    both.unmount()

    const failed = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('failed', { error: 'gradlew 缺失' })]),
      buildReady: false,
    })
    expect(texts(failed, '.body button')).toEqual(['查看日志'])
    expect(failed.get('.pending').text()).toContain(note)
    failed.unmount()

    // 构建过又被清掉构建命令的项目：就绪的安装包仍可管理，页脚不再提供重新构建。
    const ready = mountCard({
      bug: issue('retest'),
      preview: previewOf([android('ready')]),
      buildReady: false,
    })
    expect(texts(ready, 'footer > .inline-actions > button')).toEqual([])
    expect(ready.get('footer > p').text()).toBe(shortNote)
    expect(texts(ready, '.menu-items [role="menuitem"]')).toEqual(['查看构建日志', '停止并移除…'])
  })

  it('管理员上传的安装包照旧可以替换；构建中与已停用的端不变', () => {
    const replace = mountCard({
      bug: issue('retest'),
      preview: previewOf([uploaded('ready')]),
      buildReady: false,
    })
    expect(texts(replace, 'footer > .inline-actions > button')).toEqual(['替换安装包…'])
    expect(replace.get('footer > p').text()).toBe(
      '替换后旧安装包会被移除，复测版本以新上传的为准。',
    )
    expect(replace.text()).not.toContain('尚未登记构建命令')
    replace.unmount()

    const building = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('building')]),
      buildReady: false,
    })
    expect(texts(building, '.body .button')).toEqual(['停止构建'])
    expect(building.text()).not.toContain('尚未登记构建命令')
    building.unmount()

    const disabled = mountCard({
      bug: issue('modified'),
      preview: previewOf([android('idle', { enabled: false })]),
      buildReady: false,
    })
    expect(texts(disabled, '.body .button')).toEqual(['发布复测…'])
    expect(disabled.text()).not.toContain('尚未登记构建命令')
  })

  it('成员看不到说明，也没有构建按钮', () => {
    const idle = mountCard({
      bug: issue('modified'),
      user: reporter,
      preview: previewOf([android('idle')]),
      buildReady: false,
    })
    expect(idle.text()).toContain('等待管理员构建或发布复测。')
    expect(idle.text()).not.toContain('尚未登记构建命令')
    expect(idle.findAll('button')).toHaveLength(0)
    idle.unmount()

    const failed = mountCard({
      bug: issue('modified'),
      user: reporter,
      preview: previewOf([android('failed', { error: 'gradlew 缺失' })]),
      buildReady: false,
    })
    expect(failed.text()).toContain('已通知管理员处理，请等待新的复测版本。')
    expect(failed.text()).not.toContain('尚未登记构建命令')
    expect(failed.findAll('button')).toHaveLength(0)
  })
})

describe('整条问题的状态', () => {
  it('已关闭：整卡显示已确认关闭，列出各端与历史验收版本', () => {
    const view = mountCard({
      bug: issue('closed', { test_version: 'Android 预览 #15' }),
      preview: previewOf([wechat('stopped'), android('stopped')], {
        acceptance_platform: null,
      }),
      runList: [{ ...buildRun(31, ''), stage: 'merge', result: 'queued' }],
    })
    expect(view.get('[role="tabpanel"]').text()).toBe(
      '已确认关闭微信小程序、Android 的预览已清理，本地合入已排队。历史验收版本：Android 预览 #15。',
    )
    expect(view.find('.phase-strip').exists()).toBe(false)
    // 已关闭后各端的灯回到白色。
    expect(view.findAll('[role="tab"] .lamp').map((lamp) => lamp.classes())).toEqual([
      ['lamp'],
      ['lamp'],
    ])
    expect(view.find('footer').exists()).toBe(false)
    expect(view.findAll('button').map((button) => button.attributes('role'))).toEqual([
      'tab',
      'tab',
    ])
    view.unmount()

    const single = mountCard({
      bug: issue('closed', { test_version: 'Android 预览 #15' }),
      preview: previewOf([android('stopped')], { acceptance_platform: null }),
    })
    expect(single.get('.body').text()).toBe(
      '已确认关闭安装包已清理。历史验收版本：Android 预览 #15。',
    )
    expect(single.get('.panel-head .badge').text()).toBe('已清理')
    expect(single.findAll('button')).toHaveLength(0)
  })

  it('仅文字测试版本：整卡显示没有附安装包，不出阶段条', () => {
    const released = {
      acceptance_platform: 'release' as const,
      acceptance_run_id: 30,
    }
    const view = mountCard({
      bug: issue('retest', { test_version: '0.1.0-debug 构建 3' }),
      preview: previewOf([wechat('stopped'), android('idle')], released),
    })
    expect(view.get('[role="tabpanel"] h3').text()).toBe('没有附安装包')
    expect(texts(view, '[role="tabpanel"] p span')).toEqual([
      '管理员发布了文字测试版本',
      '，请按管理员说明的方式安装复测。',
    ])
    expect(view.get('[role="tabpanel"] strong.release-version').text()).toBe('0.1.0-debug 构建 3')
    expect(view.find('.phase-strip').exists()).toBe(false)
    expect(view.findAll('button')).toHaveLength(2)
    view.unmount()
    const single = mountCard({
      bug: issue('retest', { test_version: '0.1.0-debug 构建 3' }),
      preview: previewOf([android('idle')], released),
    })
    expect(single.get('.body').text()).toContain('没有附安装包')
    expect(single.get('.panel-head .badge').text()).toBe('无安装包')
    expect(single.findAll('button')).toHaveLength(0)
  })

  it('已打回：各端预览已移除，等新的修复提交后重新构建', () => {
    const view = mountCard({
      bug: issue('pending'),
      preview: previewOf([wechat('stopped'), android('stopped')]),
    })
    expect(view.get('[role="tabpanel"]').text()).toBe(
      '问题已打回本轮各端的预览已移除。新的修复提交完成后会重新构建。',
    )
    view.unmount()
    const single = mountCard({ bug: issue('fixing'), preview: previewOf([android('stopped')]) })
    expect(single.get('.body').text()).toBe(
      '问题已打回本轮安装包已移除。新的修复提交完成后会重新构建。',
    )
  })
})

describe('就绪的微信与页脚', () => {
  it('微信就绪内容与线上微信卡一致，可刷码时在有效期后提供重新出码', async () => {
    const view = mountCard({
      bug: issue('retest', { test_version: '微信预览 #22' }),
      preview: previewOf([wechat('ready'), android('building')]),
    })
    const panel = view.get('[role="tabpanel"]')
    expect(panel.get('figure img').attributes('src')).toBe(
      `${qrUrl}?t=${encodeURIComponent(generatedAt)}`,
    )
    expect(panel.get('figure figcaption').text()).toBe('用微信扫一扫')
    expect(panel.get('.target-badge').text()).toBe('测试构建')
    expect(panel.text()).toContain('微信预览 #22')
    expect(panel.text()).toContain('wx7d39a2c6b0845e1f')
    expect(panel.text()).toContain('CI 机器人')
    expect(panel.text()).toContain('#3')
    expect(panel.text()).toContain('在微信备注中核对')
    expect(panel.text()).toContain('问题 #38')
    expect(panel.text()).toContain('二维码有效期以微信为准')
    expect(panel.text()).toContain('需有开发版权限；无权限请联系管理员改用「发布复测」。')
    expect(texts(view, '.expiry .text-button')).toEqual(['重新出码'])
    await panel.get('.expiry .text-button').trigger('click')
    expect(view.emitted('action')?.[0]?.[0]).toMatchObject({
      action: 'refresh_qr',
      platform: 'wechat',
    })
    await view.setProps({
      preview: previewOf([
        wechat('ready', { wechat: { ...wechatInfo, can_refresh: false } }),
        android('building'),
      ]),
    })
    expect(view.find('.expiry .text-button').exists()).toBe(false)
    expect(view.get('footer').text()).toContain(
      '重新出码只换二维码，本轮复测版本不变；重新生成会更新复测版本编号。',
    )
  })

  it('占位出码与正式构建沿用线上的提示', () => {
    const placeholder = mountCard({
      bug: issue('retest'),
      preview: previewOf([
        wechat('ready', { wechat: { ...wechatInfo, placeholder: true } }),
        android('building'),
      ]),
    })
    expect(placeholder.get('[data-od-id="wechat-placeholder"]').text()).toContain(
      '占位二维码：未上传微信，不可扫码',
    )
    expect(placeholder.get('figure figcaption').text()).toBe('占位二维码，不可扫码')
    expect(placeholder.text()).toContain('占位图片仅用于验证流程，有效期与扫码均不适用。')
    placeholder.unmount()
    const prod = mountCard({
      bug: issue('retest'),
      preview: previewOf([
        wechat('ready', {
          wechat: { ...wechatInfo, target: 'prod', can_refresh: false },
        }),
        android('building'),
      ]),
    })
    expect(prod.text()).toContain('正式构建')
    expect(prod.text()).toContain('可能操作正式服务端数据')
    expect(prod.find('.expiry .text-button').exists()).toBe(false)
  })

  it('页脚只在所选端就绪且是管理员时出现：微信重新出码，Android 重新构建', async () => {
    const view = mountCard({
      bug: issue('retest'),
      preview: previewOf([wechat('ready'), android('ready')]),
    })
    expect(texts(view, 'footer > .inline-actions > button')).toEqual(['重新出码'])
    expect(view.get('footer > p').text()).toBe(
      '重新出码只换二维码，本轮复测版本不变；重新生成会更新复测版本编号。',
    )
    await tab(view, 1)?.trigger('click')
    expect(texts(view, 'footer > .inline-actions > button')).toEqual(['重新构建'])
    expect(view.get('footer > p').text()).toBe(
      '重新构建会替换当前安装包并更新复测版本编号，不影响确认关闭。',
    )
    view.unmount()
    const member = mountCard({
      bug: issue('retest'),
      user: reporter,
      preview: previewOf([wechat('ready'), android('ready')]),
    })
    expect(member.find('footer').exists()).toBe(false)
    const building = mountCard({
      bug: issue('modified'),
      preview: previewOf([wechat('idle'), android('building')]),
    })
    expect(building.find('footer').exists()).toBe(false)
  })

  it('管理菜单：点外面或 Esc 收起，菜单项各自动作到对应的端', async () => {
    const view = mountCard({
      bug: issue('retest'),
      preview: previewOf([wechat('ready'), android('ready')]),
    })
    const menu = view.get('details.context-menu')
    expect(menu.get('summary').text()).toBe('管理')
    expect(menu.attributes('open')).toBeUndefined()
    const open = async () => {
      ;(menu.element as HTMLDetailsElement).open = true
      await flushPromises()
    }
    await open()
    expect(texts(view, '.menu-items button')).toEqual([
      '重新生成预览码',
      '查看构建日志',
      '停止并移除…',
    ])
    expect(view.get('.menu-items .warn-action').text()).toBe('停止并移除…')
    await view.get('.menu-items button:nth-child(2)').trigger('click')
    expect(view.get('dialog.log-dialog').attributes('open')).toBeDefined()
    await view.get('dialog.log-dialog').trigger('cancel')
    await flushPromises()
    await open()
    await view.get('.menu-items .warn-action').trigger('click')
    expect(view.emitted('action')?.at(-1)?.[0]).toMatchObject({
      action: 'stop_preview',
      platform: 'wechat',
    })
    expect((menu.element as HTMLDetailsElement).open).toBe(false)
    await open()
    await view.get('.menu-items button:nth-child(1)').trigger('click')
    expect(view.emitted('action')?.at(-1)?.[0]).toMatchObject({
      action: 'start_preview',
      platform: 'wechat',
    })
    await open()
    document.body.click()
    expect((menu.element as HTMLDetailsElement).open).toBe(false)
    await open()
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    expect((menu.element as HTMLDetailsElement).open).toBe(false)

    await tab(view, 1)?.trigger('click')
    await open()
    expect(texts(view, '.menu-items button')).toEqual(['查看构建日志', '停止并移除…'])
  })
})

describe('iOS 预留与卡内动作', () => {
  it('预留的端只占位：标签带「预留」，卡内没有任何操作', async () => {
    const view = mountCard({
      bug: issue('modified'),
      preview: previewOf([wechat('idle'), android('idle'), ios]),
    })
    expect(tab(view, 2)?.get('.tag').text()).toBe('预留')
    await tab(view, 2)?.trigger('click')
    expect(view.get('[role="tabpanel"]').text()).toContain('还没有安装包')
    expect(texts(view, '[role="tabpanel"] button')).toEqual(['发布复测…'])
    expect(view.find('footer').exists()).toBe(false)
    expect(compact(selectedTab(view).text())).toBe('iOS预留，未构建')
  })

  it('卡内的停止与生成交给同一个确认弹窗，只带所选的端', async () => {
    const view = mountCard({
      bug: issue('retest'),
      preview: previewOf([wechat('ready'), android('building')]),
    })
    await tab(view, 1)?.trigger('click')
    const button = view.get('.body .button')
    expect(button.text()).toBe('停止 Android 构建')
    expect(button.attributes('aria-haspopup')).toBe('dialog')
    await button.trigger('click')
    const [payload] = view.emitted('action')?.[0] ?? []
    expect(payload).toMatchObject({ action: 'stop_preview', platform: 'android' })
    // 触发它的元素随事件交给弹窗；派发结束后浏览器会把 currentTarget 清空。
    expect(payload?.event).toBeInstanceOf(Event)
    expect((payload?.event as Event).type).toBe('click')
    await view.setProps({
      bug: issue('modified'),
      preview: previewOf([wechat('idle'), android('idle')]),
    })
    await tab(view, 1)?.trigger('click')
    // 多端时生成按钮不抢主按钮位置，文案带上端名。
    await view.get('.body .button-secondary').trigger('click')
    expect(view.emitted('action')?.at(-1)?.[0]).toMatchObject({
      action: 'start_preview',
      platform: 'android',
    })
  })
})

describe('运行记录', () => {
  it('构建运行按端标出阶段，摘要区块叫预览信息', () => {
    const view = mount(RunRecord, {
      props: {
        run: { ...buildRun(15, 'android', 'ready'), summary: 'Android 构建 · 提交 a7c91f2' },
      },
    })
    expect(view.get('.run-title').text()).toContain('Android 预览')
    expect(view.get('section h3').text()).toBe('预览信息')
    view.unmount()
    const unknown = mount(RunRecord, { props: { run: buildRun(3, '') } })
    expect(unknown.get('.run-title').text()).toContain('构建预览')
  })
})

describe('问题详情里的统一卡', () => {
  function openIssue(current: { bug: Bug; preview: Preview }, currentProject: Project = project) {
    setActivePinia(createPinia())
    vi.spyOn(api, 'GET').mockResolvedValue({
      response: new Response(),
      data: { ...current, events: [], runs },
    })
    vi.spyOn(useWorkspace(), 'loadProjects').mockResolvedValue(undefined)
    return mount(IssueView, {
      props: { project: currentProject },
      global: {
        provide: {
          [routeLocationKey]: {
            name: 'issue',
            path: `/p/${project.id}/bugs/38`,
            params: { number: '38' },
          },
        },
        stubs: { RouterLink: RouterLinkStub },
      },
    })
  }
  const card = (view: ReturnType<typeof openIssue>) =>
    view.get('[data-od-id="issue-build-preview"]')
  const cardTexts = (view: ReturnType<typeof openIssue>, selector: string) =>
    card(view)
      .findAll(selector)
      .map((item) => item.text())

  it('登记了多个端时渲染统一卡；卡内停止打开确认弹窗，提交只带所选的端', async () => {
    const post = vi.spyOn(api, 'POST').mockResolvedValue({ response: new Response(), data: bug })
    const view = openIssue({
      bug: issue('retest', { test_version: '微信预览 #22' }),
      preview: previewOf([wechat('ready'), android('building')]),
    })
    useWorkspace().user = admin
    await flushPromises()
    expect(view.find('[data-od-id="issue-wechat-preview"]').exists()).toBe(false)
    expect(card(view).get('h2').text()).toBe('构建预览')
    expect(card(view).get('.panel-head p').text()).toBe('每一端单独构建；任一端就绪即可复测。')
    await card(view).get('[role="tab"]:nth-child(2)').trigger('click')
    await card(view).get('.body .button').trigger('click')
    await flushPromises()
    const dialog = view.get('dialog.action-dialog')
    expect(dialog.get('h2').text()).toBe('停止构建')
    expect(dialog.text()).toContain('将停止 Android 构建，不会产出安装包；其他端不受影响。')
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      '/api/projects/{pid}/bugs/{number}/transition',
      expect.objectContaining({
        body: { action: 'stop_preview', expected_run_id: 15, platform: 'android' },
      }),
    )
  })

  it('只登记 Android 时渲染单端统一卡；只登记微信时仍是线上微信卡', async () => {
    const view = openIssue({ bug: issue('modified'), preview: previewOf([android('idle')]) })
    useWorkspace().user = admin
    await flushPromises()
    expect(card(view).get('h2').text()).toBe('Android 安装包')
    expect(card(view).find('[role="tablist"]').exists()).toBe(false)
    expect(view.find('[data-od-id="issue-wechat-preview"]').exists()).toBe(false)
    view.unmount()

    const wechatOnly = openIssue({ bug: issue('modified'), preview: previewOf([wechat('idle')]) })
    useWorkspace().user = admin
    await flushPromises()
    expect(wechatOnly.find('[data-od-id="issue-build-preview"]').exists()).toBe(false)
    expect(wechatOnly.get('[data-od-id="issue-wechat-preview"]').text()).toContain('尚未生成二维码')
  })

  // 已登记 Android 的项目：是否登记了构建命令决定 Android 端能不能构建。
  const androidProject = (buildReady: boolean): Project => ({
    ...project,
    android: {
      configured: true,
      enabled: true,
      auto_build: false,
      package_name: 'com.example.app',
      build_ready: buildReady,
      single_repo: true,
      reasons: [],
    },
  })
  const note = '尚未登记构建命令，暂不能构建；可在发布复测时附上安装包。'

  it('项目没登记构建命令：管理员在卡内看到说明而没有构建按钮，成员没有说明', async () => {
    const view = openIssue(
      { bug: issue('modified'), preview: previewOf([android('idle')]) },
      androidProject(false),
    )
    useWorkspace().user = admin
    await flushPromises()
    expect(cardTexts(view, '.body .button')).toEqual(['发布复测…'])
    expect(card(view).get('.pending').text()).toContain(note)
    view.unmount()

    const member = openIssue(
      { bug: issue('modified'), preview: previewOf([android('idle')]) },
      androidProject(false),
    )
    useWorkspace().user = reporter
    await flushPromises()
    expect(card(member).text()).toContain('等待管理员构建或发布复测。')
    expect(card(member).text()).not.toContain('尚未登记构建命令')
    expect(card(member).findAll('button')).toHaveLength(0)
  })

  it('构建被服务端拒绝（409）：原因留在确认弹窗里，不自动重试', async () => {
    const detail = '项目未登记构建命令，请先在 Mac 上用 bugpilot android set --build-command 登记'
    const post = vi.spyOn(api, 'POST').mockResolvedValue({
      response: new Response(null, { status: 409 }),
      error: { detail },
    })
    // 页面读到的是已登记，之后命令在 Mac 上被清掉：按钮还在，服务端会拒绝。
    const view = openIssue(
      { bug: issue('modified'), preview: previewOf([android('idle')]) },
      androidProject(true),
    )
    useWorkspace().user = admin
    await flushPromises()
    expect(cardTexts(view, '.body .button')).toEqual(['构建安装包', '发布复测…'])
    await card(view).get('.body .button-primary').trigger('click')
    await flushPromises()
    const dialog = view.get('dialog.action-dialog')
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledExactlyOnceWith(
      '/api/projects/{pid}/bugs/{number}/transition',
      expect.objectContaining({ body: { action: 'start_preview', platform: 'android' } }),
    )
    expect(dialog.get('[role="alert"]').text()).toBe(detail)
  })

  it('就绪后的重新构建被服务端拒绝（409）：提示原因并重新读取详情，不自动重试', async () => {
    const detail = '项目未登记构建命令，请先在 Mac 上用 bugpilot android set --build-command 登记'
    const post = vi.spyOn(api, 'POST').mockResolvedValue({
      response: new Response(null, { status: 409 }),
      error: { detail },
    })
    const view = openIssue(
      { bug: issue('retest'), preview: previewOf([android('ready')]) },
      androidProject(true),
    )
    useWorkspace().user = admin
    await flushPromises()
    await card(view).get('footer > .inline-actions > button').trigger('click')
    await flushPromises()
    const dialog = view.get('dialog.action-dialog')
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledExactlyOnceWith(
      '/api/projects/{pid}/bugs/{number}/transition',
      expect.objectContaining({
        body: { action: 'start_preview', expected_run_id: 15, platform: 'android' },
      }),
    )
    expect(api.GET).toHaveBeenCalledTimes(2)
    expect(document.body.querySelector('.toast-region .toast')?.textContent).toContain(detail)
    expect(dialog.get('[role="alert"]').text()).toBe(detail)
  })
})
