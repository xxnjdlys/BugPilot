import { RouterLinkStub, enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { routeLocationKey } from 'vue-router'
import { api } from '../src/api'
import type {
  Bug,
  BugEvent,
  BugListItem,
  BuildPreview,
  Preview,
  Run,
  WechatPreview,
} from '../src/api'
import { useWorkspace } from '../src/stores/workspace'
import IssueView from '../src/views/IssueView.vue'
import { admin, bug, project, reporter } from './fixtures'

type BuildStatus = NonNullable<BuildPreview['status']>

function screenshot(id: number): BugEvent {
  return {
    id,
    actor: '提报者',
    attachment_id: id,
    created_at: '2026-01-10T04:00:00Z',
    kind: 'attachment',
    text: '',
  }
}

function openIssue(
  events: BugEvent[] = [],
  runs: Run[] = [],
  current: {
    bug: Bug
    preview?: Preview
    merge_hint?: BugListItem['merge_hint']
    conflict_run_id?: number
    conflict_progress?: { branch: string; merge_id: number | null; written: boolean }
  } = { bug },
) {
  setActivePinia(createPinia())
  vi.spyOn(api, 'GET').mockResolvedValue({
    response: new Response(),
    data: { ...current, events, runs },
  })
  return mount(IssueView, {
    props: { project },
    global: {
      provide: {
        [routeLocationKey]: {
          name: 'issue',
          path: `/p/${project.id}/bugs/${bug.number}`,
          params: { number: String(bug.number) },
        },
      },
      stubs: { RouterLink: RouterLinkStub },
    },
  })
}

function mergeRun(result: string, error = ''): Run {
  return {
    id: 7,
    project_id: project.id,
    number: bug.number,
    stage: 'merge',
    result,
    branch: 'bugpilot/bug-client-1',
    error,
    analysis: '',
    summary: '',
    commits: [],
    tests: [],
    started_at: bug.created_at,
    finished_at: result === 'waiting' ? '' : bug.created_at,
  }
}

function toast() {
  return document.body.querySelector<HTMLElement>('.toast-region .toast')
}

async function copyDetail(view: ReturnType<typeof openIssue>) {
  const button = view.get('.toolbar-actions .button')
  expect(button.text()).toContain('复制详情')
  await button.trigger('click')
  await flushPromises()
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
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it('时间线紧跟右栏的修复运行，运行默认只列出最近五条，可展开全部再收回', async () => {
  const runs = [4, 1, 7, 3, 6, 2, 5].map((id) => ({ ...mergeRun('merged'), id }))
  const view = openIssue([], runs)
  await flushPromises()
  const panel = view.get('.detail-aside [data-od-id="issue-runs"]')
  expect(panel.element.nextElementSibling).toBe(view.get('[data-od-id="issue-timeline"]').element)
  const titles = () => panel.findAll('.run-title strong').map((title) => title.text())
  const recent = ['运行 #7', '运行 #6', '运行 #5', '运行 #4', '运行 #3']
  expect(titles()).toEqual(recent)
  expect(panel.get('.badge').text()).toBe('7')
  const toggle = panel.get('button[aria-expanded]')
  await toggle.trigger('click')
  expect(titles()).toEqual([...recent, '运行 #2', '运行 #1'])
  expect(toggle.attributes('aria-expanded')).toBe('true')
  await toggle.trigger('click')
  expect(titles()).toEqual(recent)
})

it('恰好五条运行时可以折叠整块，无需展开更多，时间线保持可见', async () => {
  const view = openIssue(
    [],
    [1, 2, 3, 4, 5].map((id) => ({ ...mergeRun('merged'), id })),
  )
  await flushPromises()
  const panel = view.get('[data-od-id="issue-runs"]')
  expect(panel.findAll('.run-record')).toHaveLength(5)
  expect(panel.find('button[aria-expanded]').exists()).toBe(false)
  const summary = panel.get('summary')
  expect(panel.element.hasAttribute('open')).toBe(true)
  await summary.trigger('click')
  expect(panel.element.hasAttribute('open')).toBe(false)
  expect(view.get('[data-od-id="issue-timeline"]').isVisible()).toBe(true)
  await summary.trigger('click')
  expect(panel.element.hasAttribute('open')).toBe(true)
})
it('详情自动跟进待处理、修复中和已修改，随后停止轮询', async () => {
  vi.useFakeTimers()
  const view = openIssue([], [], { bug: { ...bug, status: 'pending' } })
  await flushPromises()
  const badge = view.get('[data-od-id="issue-details"] .badge')
  expect(badge.text()).toBe('待处理')

  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: { bug: { ...bug, status: 'fixing' }, events: [], runs: [] },
  })
  await vi.advanceTimersByTimeAsync(10_000)
  expect(badge.text()).toBe('修复中')

  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: { bug: { ...bug, status: 'modified' }, events: [], runs: [] },
  })
  await vi.advanceTimersByTimeAsync(5_000)
  expect(badge.text()).toBe('已修改')
  await vi.advanceTimersByTimeAsync(30_000)
  expect(api.GET).toHaveBeenCalledTimes(3)
})

it('等待合入不是失败，详情会重新读取合入状态', async () => {
  vi.useFakeTimers()
  const error = '仓库 client：未提交改动暂时挡住合入'
  const run = mergeRun('waiting', error)
  const view = openIssue([], [run])
  await flushPromises()
  expect(view.get('.notice[role="status"]').text()).toBe('等待合入：处理本地改动后会自动重试。')
  expect(view.text().split(error)).toHaveLength(2)
  expect(view.get('.run-record h3').text()).toBe('等待原因')
  expect(view.text()).not.toContain('修复未自动合入')
  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: { bug, events: [], runs: [{ ...run, result: 'merged', error: '' }] },
  })
  await vi.advanceTimersByTimeAsync(10000)
  expect(view.get('.notice[role="status"]').text()).toBe('修复已合入本地基线分支；未推送、未部署。')
})

it('项目暂停时也跟进手动合入，只更新最新合入提示并保留冲突历史', async () => {
  vi.useFakeTimers()
  const run = mergeRun('manual', '合并冲突')
  const closed = { ...bug, status: 'closed' as const }
  const runs = [run, { ...run, id: 5 }]
  const view = openIssue([], runs, { bug: closed, conflict_run_id: run.id, merge_hint: 'manual' })
  useWorkspace().user = admin
  await flushPromises()
  expect(view.text()).toContain('AI 隔离解决冲突')
  await view.setProps({ project: { ...project, enabled: false } })
  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: { bug: closed, events: [], runs, merge_hint: 'manually_merged' },
  })
  await vi.advanceTimersByTimeAsync(15_000)
  expect(view.get('.notice-good[role="status"]').text()).toContain('已手动合入')
  expect(view.text()).not.toContain('AI 隔离解决冲突')
  const records = view.findAll('.run-record')
  expect(records[0]?.get('.badge-positive').text()).toBe('已手动合入')
  expect(records[0]?.text()).toContain('合并冲突')
  expect(records[1]?.get('.badge').text()).toBe('待人工确认')
})

it('没有自动合入运行时也能显示手动合入，保持关闭状态', async () => {
  const view = openIssue([], [], {
    bug: { ...bug, status: 'closed' },
    merge_hint: 'manually_merged',
  })
  await flushPromises()
  expect(view.get('.notice-good strong').text()).toBe('已手动合入')
  expect(view.get('.badge-closed').text()).toBe('已关闭')
  expect(view.find('.run-record').exists()).toBe(false)
})

it('等待合入只有管理员能确认取消，并携带所见的运行编号', async () => {
  const run = mergeRun('waiting')
  const closed = { ...bug, status: 'closed' as const }
  const view = openIssue([], [run], { bug: closed })
  const workspace = useWorkspace()
  workspace.user = reporter
  vi.spyOn(workspace, 'loadProjects').mockResolvedValue(undefined)
  const post = vi
    .spyOn(api, 'POST')
    .mockResolvedValueOnce({ response: new Response(), data: closed })
  await flushPromises()
  const cancel = () => view.findAll('button').find((el) => el.text() === '取消等待合入')
  expect(cancel()).toBeUndefined()
  workspace.user = admin
  await flushPromises()
  await cancel()?.trigger('click')
  await flushPromises()
  expect(view.get('dialog').text()).toContain('不再自动重试')
  expect(post).not.toHaveBeenCalled()
  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: { bug: closed, events: [], runs: [{ ...run, result: 'manual' }] },
  })
  await view.get('dialog form').trigger('submit')
  await flushPromises()
  expect(post).toHaveBeenCalledWith(
    '/api/projects/{pid}/bugs/{number}/transition',
    expect.objectContaining({ body: { action: 'cancel_merge', expected_run_id: run.id } }),
  )
  expect(cancel()).toBeUndefined()
})

it('仅正式管理员能预检最新冲突，确认时只提交原运行和预检版本', async () => {
  const run = mergeRun('manual', '合并冲突')
  const closed = { ...bug, status: 'closed' as const }
  const view = openIssue([], [run, { ...run, id: 5 }], { bug: closed, conflict_run_id: run.id })
  const workspace = useWorkspace()
  workspace.user = reporter
  vi.spyOn(workspace, 'loadProjects').mockResolvedValue(undefined)
  const post = vi
    .spyOn(api, 'POST')
    .mockResolvedValueOnce({ response: new Response(), data: { ...bug, status: 'pending' } })
  await flushPromises()
  const buttons = () => view.findAll('button').filter((el) => el.text() === 'AI 隔离解决冲突')
  expect(buttons()).toHaveLength(0)
  workspace.user = { ...admin, preview: true }
  await flushPromises()
  expect(buttons()).toHaveLength(0)
  workspace.user = admin
  await flushPromises()
  expect(buttons()).toHaveLength(1)
  const plan = {
    run_id: run.id,
    revision: 'a'.repeat(64),
    branch: run.branch,
    target: 'develop',
    files: ['LetterPaperFlip.vue'],
  }
  vi.mocked(api.GET).mockResolvedValueOnce({ response: new Response(), data: plan })
  await buttons()[0]?.trigger('click')
  await flushPromises()
  expect(view.get('dialog').text()).toContain('LetterPaperFlip.vue')
  expect(view.get('dialog').text()).toContain('原提报人')
  expect(post).not.toHaveBeenCalled()
  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: {
      bug: { ...bug, status: 'pending' },
      events: [],
      runs: [run],
      conflict_progress: { branch: run.branch, merge_id: null, written: false },
    },
  })
  await view.get('dialog form').trigger('submit')
  await flushPromises()
  expect(post).toHaveBeenCalledExactlyOnceWith(
    '/api/projects/{pid}/bugs/{number}/transition',
    expect.objectContaining({
      body: {
        action: 'resolve_conflict',
        expected_run_id: run.id,
        expected_revision: plan.revision,
      },
    }),
  )
  expect(buttons()).toHaveLength(0)
  expect(view.text()).not.toContain('修复未自动合入')
  expect(view.text()).toContain('新版本须由原提报人')
})

it('非提报管理员不能代替复测，原分支已更新时单独说明基线受阻', async () => {
  const run = mergeRun('manual', '基线不能快进')
  const view = openIssue([], [run], {
    bug: { ...bug, status: 'retest' },
    conflict_progress: { branch: run.branch, merge_id: null, written: false },
  })
  const workspace = useWorkspace()
  workspace.user = admin
  await flushPromises()
  expect(view.text()).not.toContain('关闭问题')
  expect(view.text()).not.toContain('打回')
  workspace.user = reporter
  await flushPromises()
  expect(view.text()).toContain('关闭')
  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: {
      bug: { ...bug, status: 'closed' },
      events: [],
      runs: [run],
      conflict_progress: { branch: run.branch, merge_id: run.id, written: true },
    },
  })
  await view
    .findAll('button')
    .find((el) => el.text() === '刷新')
    ?.trigger('click')
  await flushPromises()
  expect(view.text()).toContain('基线合入受阻')
  expect(view.text()).not.toContain('修复已合入')
})

it('合入冲突详情只在运行记录展示一次，并标明未自动合入', async () => {
  const error = '仓库 client：合并冲突：src/a.ts, src/b.ts'
  const view = openIssue([], [mergeRun('manual', error)])
  await flushPromises()
  const notice = view.get('.notice[role="status"]')
  expect(notice.text()).toBe('修复未自动合入，请按运行记录人工处理。')
  expect(notice.text()).not.toContain(error)
  const record = view.get('.run-record')
  expect(record.findAll('h3').map((heading) => heading.text())).toEqual(['未自动合入原因'])
  expect(record.get('p').text()).toBe(error)
  expect(view.text().split(error)).toHaveLength(2)
})

it('其他未自动合入和空原因都提示人工处理，不按文字猜测原因', async () => {
  const error = '仓库 client：当前基线不是领取时基线的后代，拒绝自动合并'
  const view = openIssue([], [mergeRun('manual', error)])
  await flushPromises()
  expect(view.get('.notice[role="status"]').text()).toBe('修复未自动合入，请按运行记录人工处理。')
  const record = view.get('.run-record')
  expect(record.findAll('h3').map((heading) => heading.text())).toEqual(['未自动合入原因'])
  expect(record.get('p').text()).toBe(error)
  view.unmount()

  const empty = openIssue([], [mergeRun('manual')])
  await flushPromises()
  expect(empty.get('.notice[role="status"]').text()).toBe('修复未自动合入，请按运行记录人工处理。')
  expect(empty.get('.run-record').findAll('h3')).toHaveLength(0)
  expect(empty.get('.run-record').text()).toContain('这次运行尚未提供进一步结果。')
})

it('已合入只说明本地基线未推送部署，普通失败仍使用失败原因', async () => {
  const merged = openIssue([], [mergeRun('merged')])
  await flushPromises()
  expect(merged.get('.notice[role="status"]').text()).toBe(
    '修复已合入本地基线分支；未推送、未部署。',
  )
  expect(merged.get('.notice').classes()).not.toContain('notice-warn')
  expect(merged.get('.run-record').text()).not.toContain('未自动合入')
  merged.unmount()

  const failed = openIssue([], [{ ...mergeRun('failed', '检查未通过'), stage: 'validate' }])
  await flushPromises()
  expect(failed.get('.run-record h3').text()).toBe('失败原因')
})

it('微信预览的运行记录用中文标出阶段和结果，摘要保留占位标记', async () => {
  const run: Run = {
    id: 101,
    project_id: project.id,
    number: bug.number,
    stage: 'wechat',
    result: 'building',
    branch: 'bugpilot/bug-P0001-1',
    error: '',
    analysis: '',
    summary: '',
    commits: [],
    tests: [],
    started_at: bug.created_at,
    finished_at: '',
  }
  const view = openIssue([], [run])
  await flushPromises()
  const record = view.get('.run-record')
  expect(record.get('.run-title').text()).toContain('微信预览')
  expect(record.get('.badge').text()).toContain('构建中')
  expect(record.text()).not.toMatch(/wechat|building|uploading/)
  view.unmount()
  const ready: Run = {
    ...run,
    result: 'ready',
    summary: '测试构建 · 提交 a7c91f2c · 占位二维码：未上传微信，不可扫码',
    finished_at: bug.created_at,
  }
  const done = openIssue([], [ready])
  await flushPromises()
  const summary = done.get('.run-record section')
  expect(done.get('.run-record .badge').text()).toContain('可复测')
  expect(summary.get('h3').text()).toBe('预览信息')
  expect(summary.get('p').text()).toContain('占位二维码：未上传微信，不可扫码')
})

it('微信项目补充评论后仍待补充，确认重新排队才刷新待处理队列', async () => {
  const more = { ...bug, status: 'more' as const }
  const pending = { ...bug, status: 'pending' as const }
  // 只登记微信的项目：微信是 platforms 里的唯一一项。
  const preview: Preview = {
    enabled: false,
    status: 'idle',
    platforms: [{ platform: 'wechat', enabled: true, status: 'idle' }],
  }
  const view = openIssue([], [], { bug: more, preview })
  const workspace = useWorkspace()
  workspace.user = admin
  const loadProjects = vi.spyOn(workspace, 'loadProjects').mockResolvedValue(undefined)
  const post = vi
    .spyOn(api, 'POST')
    .mockResolvedValueOnce({ response: new Response(), data: null })
    .mockResolvedValueOnce({ response: new Response(), data: pending })
  await flushPromises()

  const comment = {
    ...screenshot(1),
    kind: 'comment',
    attachment_id: null,
    text: '版本改成 v1.0.2',
  }
  const reply = view.get('[data-od-id="issue-reply"]')
  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: { bug: more, events: [comment], runs: [], preview },
  })
  await reply.get('textarea').setValue(comment.text)
  await reply.get('form').trigger('submit')
  await flushPromises()
  expect(view.get('[data-od-id="issue-details"]').text()).toContain('待补充')
  expect(view.text()).toContain(comment.text)
  expect(post).toHaveBeenCalledOnce()
  expect(post).toHaveBeenCalledWith(
    '/api/projects/{pid}/bugs/{number}/comments',
    expect.objectContaining({ body: { text: comment.text } }),
  )
  expect(loadProjects).not.toHaveBeenCalled()

  const actions = view.get('[data-od-id="issue-actions"]')
  await actions.get('button').trigger('click')
  await flushPromises()
  expect(actions.find('form').exists()).toBe(false)
  const dialog = view.get('dialog')
  expect(dialog.text()).toContain('补充信息会保留')
  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: { bug: pending, events: [comment], runs: [], preview },
  })
  await dialog.get('form').trigger('submit')
  await flushPromises()
  expect(post).toHaveBeenCalledTimes(2)
  expect(post).toHaveBeenLastCalledWith(
    '/api/projects/{pid}/bugs/{number}/transition',
    expect.objectContaining({ body: { action: 'retry' } }),
  )
  expect(view.find('dialog').exists()).toBe(false)
  expect(view.get('[data-od-id="issue-details"]').text()).toContain('待处理')
  expect(view.text()).toContain(comment.text)
  expect(loadProjects).toHaveBeenCalledOnce()
})

it('旧复测操作返回 409 时提示并加载当前版本，不自动重试操作', async () => {
  const retest = { ...bug, status: 'retest' as const, test_version: '体验版 1.2.0' }
  const view = openIssue([], [], { bug: retest, preview: { acceptance_run_id: 41 } })
  useWorkspace().user = reporter
  const post = vi.spyOn(api, 'POST').mockResolvedValue({
    response: new Response(null, { status: 409 }),
    error: { detail: '复测版本已变化，请重新核对问题详情' },
  })
  await flushPromises()
  vi.mocked(api.GET).mockResolvedValueOnce({
    response: new Response(),
    data: { bug: retest, events: [], runs: [], preview: { acceptance_run_id: 42 } },
  })
  const actions = view.get('[data-od-id="issue-actions"]')
  await actions
    .findAll('button')
    .find((button) => button.text() === '打回重开')
    ?.trigger('click')
  await flushPromises()
  const dialog = view.get('dialog')
  await dialog.get('form').trigger('submit')
  await flushPromises()
  expect(post).toHaveBeenCalledOnce()
  expect(post).toHaveBeenCalledWith(
    '/api/projects/{pid}/bugs/{number}/transition',
    expect.objectContaining({ body: { action: 'reopen', expected_run_id: 41 } }),
  )
  expect(api.GET).toHaveBeenCalledTimes(2)
  expect(actions.find('form').exists()).toBe(false)
  expect(toast()?.textContent).toContain('复测版本已变化')
  expect(dialog.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
  expect(view.text()).toContain('待复测')
})

it('历史描述自动区分首行标题、修改范围和带正文的验收标准', async () => {
  const description = [
    '【入口布局优化】',
    '保留原有状态。',
    '1. 调整入口位置',
    '严格限制修改范围：',
    '- 保留顶部插图',
    '验收标准：点击 **预约** 能打开详情。',
  ].join('\r\n')
  const view = openIssue([], [], { bug: { ...bug, description } })
  await flushPromises()

  const detail = view.get('[data-od-id="issue-details"]')
  expect(detail.get('h4').text()).toBe('入口布局优化')
  expect(detail.get('h5').text()).toBe('严格限制修改范围：')
  expect(detail.get('ol li').text()).toBe('调整入口位置')
  expect(detail.get('ul li').text()).toBe('保留顶部插图')
  expect(detail.findAll('strong').map((item) => item.text())).toEqual(['验收标准：', '预约'])
  expect(detail.text()).toContain('验收标准：点击 预约 能打开详情。')
})

it('历史描述不把正文中的括号、任意冒号和代码识别成标题', async () => {
  const description = [
    '【提醒】点击后没有响应',
    '【重试】',
    '日志地址：',
    '```',
    '修改范围：',
    '验收标准：保留原文',
    '```',
  ].join('\n')
  const view = openIssue([], [], { bug: { ...bug, description } })
  await flushPromises()

  const detail = view.get('[data-od-id="issue-details"]')
  expect(detail.find('h4, h5, strong').exists()).toBe(false)
  expect(detail.text()).toContain('【提醒】点击后没有响应\n【重试】\n日志地址：')
  expect(detail.get('pre code').text()).toBe('修改范围：\n验收标准：保留原文')
})

it('描述按 Markdown 展示标题、强调、列表和代码', async () => {
  const description = [
    '## 保存失败',
    '',
    '点击 **保存** 后返回 `500`',
    '1. 打开设置',
    '2. 点击保存',
    '检查结果：',
    '- 表单_未清空_',
    '验收标准：提示可重试。',
    '> 参考[说明](https://example.invalid/help)',
    '',
    '```',
    'retry(false)',
    '```',
  ].join('\n')
  const view = openIssue([], [], { bug: { ...bug, description } })
  await flushPromises()

  const detail = view.get('[data-od-id="issue-details"]')
  expect(detail.findAll('h1,h2,h3,h4,h5,h6').map((heading) => heading.text())).toContain('保存失败')
  expect(detail.get('strong').text()).toBe('保存')
  expect(detail.findAll('ol li').map((item) => item.text())).toEqual(['打开设置', '点击保存'])
  expect(detail.get('ul li').text()).toBe('表单未清空')
  expect(detail.get('ul em').text()).toBe('未清空')
  expect(detail.get('blockquote a').attributes('href')).toBe('https://example.invalid/help')
  expect(detail.get('code').text()).toBe('500')
  expect(detail.get('pre code').text()).toBe('retry(false)')
})

it('描述保留普通换行和 HTML 原文，不加载 Markdown 图片', async () => {
  const description = [
    '首次保存\n再次保存',
    'order_item_id = 2 * 3 * 4',
    '<b>提示</b>',
    '![截图](https://example.invalid/shot.png)',
    '[路径](file:///tmp/demo)',
  ].join('\n\n')
  const view = openIssue([], [], { bug: { ...bug, description } })
  await flushPromises()

  const detail = view.get('[data-od-id="issue-details"]')
  expect(detail.element.innerHTML).toMatch(/首次保存(?:\n|<br>\s*)再次保存/)
  expect(detail.text()).toContain('order_item_id = 2 * 3 * 4')
  expect(detail.text()).toContain('<b>提示</b>')
  expect(detail.find('img, a').exists()).toBe(false)
})

describe('问题详情的复制反馈', () => {
  it('复制结果用浮层 toast 显示，工具栏下方不再插入提示行', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    const description = '## 保存失败\n\n点击 **保存**'
    const view = openIssue([], [], { bug: { ...bug, description } })
    await flushPromises()
    await copyDetail(view)
    expect(writeText).toHaveBeenCalledOnce()
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining(description))
    const region = document.body.querySelector('.toast-region')
    expect(region?.getAttribute('role')).toBe('status')
    expect(region?.getAttribute('aria-live')).toBe('polite')
    expect(toast()?.textContent).toBe('已复制详情。')
    expect(toast()?.classList).not.toContain('toast-error')
    // 提示浮在 body 下的独立图层里，页面结构不变：工具栏后紧跟内容区。
    expect(view.element.textContent).not.toContain('已复制详情。')
    expect(view.get('.issue-detail-toolbar').element.nextElementSibling?.classList).toContain(
      'detail-grid',
    )
  })

  it('有截图时提示可直接粘贴图文', async () => {
    const write = vi.fn().mockResolvedValue(undefined)
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText, write } })
    vi.stubGlobal(
      'ClipboardItem',
      class {
        items: Record<string, Blob>
        constructor(items: Record<string, Blob>) {
          this.items = items
        }
      },
    )
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        blob: () =>
          Promise.resolve(new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' })),
      }),
    )
    const view = openIssue([screenshot(7)])
    await flushPromises()
    await copyDetail(view)
    // 读取截图要经过 fetch、Blob 和 FileReader，比纯文本复制多几轮事件循环。
    await vi.waitFor(() => expect(write).toHaveBeenCalledOnce())
    expect(toast()?.textContent).toBe('已复制详情和截图。')
    expect(toast()?.classList).not.toContain('toast-error')
  })

  it('有截图但只能复制文字时，提示不包含截图', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    const view = openIssue([screenshot(7)])
    await flushPromises()
    await copyDetail(view)
    expect(writeText).toHaveBeenCalledOnce()
    expect(toast()?.textContent).toBe('已复制详情文字（截图未包含）。')
  })

  it('剪贴板不可用时以错误灯色提示', async () => {
    vi.stubGlobal('navigator', {
      clipboard: { writeText: vi.fn().mockRejectedValue(new Error('denied')) },
    })
    const view = openIssue()
    await flushPromises()
    await copyDetail(view)
    expect(toast()?.classList).toContain('toast-error')
    expect(toast()?.textContent).toContain('无法访问剪贴板，请手动复制。')
  })

  it('toast 2.8 秒后自动消失，再次复制时重新计时', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    vi.stubGlobal('navigator', {
      clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
    })
    const view = openIssue()
    await flushPromises()
    await copyDetail(view)
    expect(toast()).not.toBeNull()
    await vi.advanceTimersByTimeAsync(2000)
    expect(toast()).not.toBeNull()
    await copyDetail(view)
    await vi.advanceTimersByTimeAsync(2000)
    expect(toast()).not.toBeNull()
    await vi.advanceTimersByTimeAsync(1000)
    expect(toast()).toBeNull()
  })

  it('离开问题页后浮层一并移除', async () => {
    vi.stubGlobal('navigator', {
      clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
    })
    const view = openIssue()
    await flushPromises()
    await copyDetail(view)
    expect(toast()).not.toBeNull()
    view.unmount()
    expect(document.body.querySelector('.toast-region')).toBeNull()
  })
})

describe('详情轮询与测试版本', () => {
  const wechat: WechatPreview = { origin: 'manual', target: 'test', placeholder: true }
  const wechatEntry = (status: BuildStatus, extra: Partial<BuildPreview> = {}): BuildPreview => ({
    platform: 'wechat',
    enabled: true,
    status,
    run_id: 101,
    error: '',
    wechat,
    ...extra,
  })
  const androidEntry = (status: BuildStatus, extra: Partial<BuildPreview> = {}): BuildPreview => ({
    platform: 'android',
    enabled: true,
    status,
    run_id: 15,
    error: '',
    android: { step: 'pack' },
    ...extra,
  })
  const platformPreview = (platforms: BuildPreview[], extra: Partial<Preview> = {}): Preview => ({
    enabled: false,
    status: 'idle',
    acceptance_run_id: null,
    platforms,
    ...extra,
  })
  const building = platformPreview([wechatEntry('building')])
  function visibility(state: 'visible' | 'hidden') {
    Object.defineProperty(document, 'visibilityState', { value: state, configurable: true })
  }
  beforeEach(() => visibility('visible'))
  afterEach(() => visibility('visible'))

  it('微信项目只呈现微信预览卡片；构建中 5 秒一次，不可见时暂停，回到页面立即刷新', async () => {
    vi.useFakeTimers()
    const view = openIssue([], [], { bug, preview: building })
    await flushPromises()
    expect(view.get('[data-od-id="issue-wechat-preview"]').text()).toContain(
      '占位二维码：未上传微信，不可扫码',
    )
    expect(view.get('[data-od-id="issue-wechat-preview"]').text()).toContain('构建中')
    expect(view.find('[data-od-id="issue-preview"]').exists()).toBe(false)
    expect(view.find('[data-od-id="issue-build-preview"]').exists()).toBe(false)
    expect(api.GET).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(4000)
    expect(api.GET).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1000)
    expect(api.GET).toHaveBeenCalledTimes(2)
    visibility('hidden')
    await vi.advanceTimersByTimeAsync(20000)
    expect(api.GET).toHaveBeenCalledTimes(2)
    visibility('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(api.GET).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(5000)
    expect(api.GET).toHaveBeenCalledTimes(4)
    // 就绪且不在刷码：停止轮询。
    vi.mocked(api.GET).mockResolvedValue({
      response: new Response(),
      data: {
        ...{ bug, events: [], runs: [] },
        preview: platformPreview([wechatEntry('ready')], { acceptance_run_id: 101 }),
      },
    })
    await vi.advanceTimersByTimeAsync(5000)
    expect(api.GET).toHaveBeenCalledTimes(5)
    await vi.advanceTimersByTimeAsync(30000)
    expect(api.GET).toHaveBeenCalledTimes(5)
    expect(view.text()).toContain('可复测')
  })

  it('微信排队与刷码中保持 5 秒轮询', async () => {
    vi.useFakeTimers()
    const view = openIssue([], [], { bug, preview: platformPreview([wechatEntry('queued')]) })
    await flushPromises()
    expect(view.text()).toContain('等待执行器开始构建')
    await vi.advanceTimersByTimeAsync(4000)
    expect(api.GET).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1000)
    expect(api.GET).toHaveBeenCalledTimes(2)
    vi.mocked(api.GET).mockResolvedValue({
      response: new Response(),
      data: {
        bug: { ...bug, status: 'retest', test_version: '微信预览 #101' },
        events: [],
        runs: [],
        preview: platformPreview(
          [
            wechatEntry('ready', {
              wechat: { ...wechat, robot: 30, qr_refreshing: true },
            }),
          ],
          { acceptance_run_id: 101 },
        ),
      },
    })
    await vi.advanceTimersByTimeAsync(5000)
    expect(api.GET).toHaveBeenCalledTimes(3)
    expect(view.text()).toContain('正在重新出码')
    await vi.advanceTimersByTimeAsync(5000)
    expect(api.GET).toHaveBeenCalledTimes(4)
    expect(view.text()).toContain('微信预览 #101')
  })

  it('多端项目里任一端在构建就保持 5 秒轮询，全部停下后停止', async () => {
    vi.useFakeTimers()
    const view = openIssue([], [], {
      bug,
      preview: platformPreview([wechatEntry('ready'), androidEntry('building')]),
    })
    useWorkspace().user = admin
    await flushPromises()
    expect(view.find('[data-od-id="issue-wechat-preview"]').exists()).toBe(false)
    // 默认选中的是已就绪的微信，切到构建中的 Android 才看得到进度。
    await view.get('[data-od-id="issue-build-preview"] [role="tab"]:nth-child(2)').trigger('click')
    expect(view.get('[data-od-id="issue-build-preview"]').text()).toContain('正在打包签名')
    await vi.advanceTimersByTimeAsync(5000)
    expect(api.GET).toHaveBeenCalledTimes(2)
    vi.mocked(api.GET).mockResolvedValue({
      response: new Response(),
      data: {
        ...{ bug, events: [], runs: [] },
        preview: platformPreview([
          wechatEntry('ready'),
          androidEntry('failed', { error: '签名证书不存在' }),
        ]),
      },
    })
    await vi.advanceTimersByTimeAsync(5000)
    expect(api.GET).toHaveBeenCalledTimes(3)
    expect(view.get('[data-od-id="issue-build-preview"]').text()).toContain('签名证书不存在')
    await vi.advanceTimersByTimeAsync(30000)
    expect(api.GET).toHaveBeenCalledTimes(3)
  })

  it('「测试版本」列出全部就绪的端，发布复测时沿用问题上的文字', async () => {
    const retest = { ...bug, status: 'retest' as const, test_version: 'Android 预览 #15' }
    const view = openIssue([], [], {
      bug: retest,
      preview: platformPreview([wechatEntry('ready'), androidEntry('ready')], {
        acceptance_run_id: 15,
        acceptance_platform: 'android',
      }),
    })
    await flushPromises()
    expect(
      view.findAll('[data-od-id="issue-details"] .notice code').map((code) => code.text()),
    ).toEqual(['微信预览 #101', 'Android 预览 #15'])
    view.unmount()

    const released = openIssue([], [], {
      bug: { ...retest, test_version: '1.2.0-rc.2' },
      preview: platformPreview([androidEntry('idle')], {
        acceptance_run_id: 30,
        acceptance_platform: 'release',
      }),
    })
    await flushPromises()
    expect(
      released.findAll('[data-od-id="issue-details"] .notice code').map((code) => code.text()),
    ).toEqual(['1.2.0-rc.2'])
  })
})

describe('管理员顶部关闭问题按钮', () => {
  it('在除修复中和已关闭外的状态显示于复制详情左侧，成员不显示', async () => {
    for (const status of ['pending', 'modified', 'retest', 'more', 'manual'] as const) {
      const view = openIssue([], [], { bug: { ...bug, status } })
      useWorkspace().user = admin
      await flushPromises()
      const labels = view.findAll('.toolbar-actions .button').map((item) => item.text().trim())
      expect(labels).toEqual(['关闭问题', '复制详情', '刷新'])
      view.unmount()
    }

    for (const status of ['fixing', 'closed'] as const) {
      const view = openIssue([], [], { bug: { ...bug, status } })
      useWorkspace().user = admin
      await flushPromises()
      const labels = view.findAll('.toolbar-actions .button').map((item) => item.text().trim())
      expect(labels).toEqual(['复制详情', '刷新'])
      view.unmount()
    }

    const memberView = openIssue([], [], { bug: { ...bug, status: 'modified' } })
    useWorkspace().user = reporter
    await flushPromises()
    expect(
      memberView.findAll('.toolbar-actions .button').map((item) => item.text().trim()),
    ).toEqual(['复制详情', '刷新'])
  })

  it('已修改状态下管理员点顶部关闭问题，经统一弹窗直接关闭且不提示自动合入', async () => {
    const modified = { ...bug, status: 'modified' as const }
    const closed = { ...bug, status: 'closed' as const }
    const preview: Preview = {
      enabled: false,
      status: 'idle',
      acceptance_run_id: null,
      auto_merge: true,
      merge_on_close: false,
      commit: 'a7c91f2c90123456',
      target_branch: 'develop',
      platforms: [
        {
          platform: 'android',
          enabled: true,
          status: 'building',
          run_id: 15,
          error: '',
          android: { step: 'pack' },
        },
      ],
    }
    const view = openIssue([], [], { bug: modified, preview })
    const workspace = useWorkspace()
    workspace.user = admin
    const loadProjects = vi.spyOn(workspace, 'loadProjects').mockResolvedValue(undefined)
    const post = vi
      .spyOn(api, 'POST')
      .mockResolvedValueOnce({ response: new Response(), data: closed })
    await flushPromises()

    const closeButton = view
      .findAll('.toolbar-actions .button')
      .find((item) => item.text().includes('关闭问题'))
    expect(closeButton).toBeDefined()
    await closeButton?.trigger('click')
    await flushPromises()

    const dialog = view.get('dialog')
    expect(dialog.text()).toContain('关闭问题')
    expect(dialog.text()).toContain('直接关闭只更新问题状态，不会自动合入本地基线分支。')
    expect(dialog.text()).toContain('Android 还没就绪，关闭会取消这些构建。')
    expect(dialog.text()).not.toContain('关闭后将排队自动合入')

    await dialog.get('textarea').setValue('已在线下修复')
    vi.mocked(api.GET).mockResolvedValueOnce({
      response: new Response(),
      data: { bug: closed, events: [], runs: [], preview: { ...preview, platforms: [] } },
    })
    await dialog.get('form').trigger('submit')
    await flushPromises()

    expect(post).toHaveBeenCalledWith(
      '/api/projects/{pid}/bugs/{number}/transition',
      expect.objectContaining({
        body: { action: 'close', expected_run_id: null, text: '已在线下修复' },
      }),
    )
    expect(view.find('dialog').exists()).toBe(false)
    expect(view.get('[data-od-id="issue-details"]').text()).toContain('已关闭')
    expect(view.findAll('.toolbar-actions .button').map((item) => item.text().trim())).toEqual([
      '复制详情',
      '刷新',
    ])
    expect(loadProjects).toHaveBeenCalledOnce()
  })

  it('已修改状态且存在单仓修复提交时，管理员可选择合入本地主分支（默认不合入）', async () => {
    const modified = { ...bug, status: 'modified' as const }
    const closed = { ...bug, status: 'closed' as const }
    const preview: Preview = {
      enabled: false,
      status: 'idle',
      acceptance_run_id: null,
      auto_merge: false,
      merge_on_close: false,
      can_merge_on_close: true,
      revision: 'c'.repeat(64),
      commit: 'a7c91f2c90123456',
      target_branch: 'develop',
      platforms: [],
    }
    const view = openIssue([], [], { bug: modified, preview })
    const workspace = useWorkspace()
    workspace.user = admin
    vi.spyOn(workspace, 'loadProjects').mockResolvedValue(undefined)
    const post = vi
      .spyOn(api, 'POST')
      .mockResolvedValueOnce({ response: new Response(), data: closed })
    await flushPromises()

    const closeButton = view
      .findAll('.toolbar-actions .button')
      .find((item) => item.text().includes('关闭问题'))
    await closeButton?.trigger('click')
    await flushPromises()

    const dialog = view.get('dialog')
    const radios = dialog.findAll<HTMLInputElement>('input[type="radio"][name="close-merge"]')
    expect(radios).toHaveLength(2)
    expect(radios[0]?.element.checked).toBe(true)
    expect(dialog.text()).toContain('直接关闭只更新问题状态，不会自动合入本地基线分支。')

    await radios[1]?.setValue(true)
    expect(dialog.text()).toContain('关闭后将排队合入本地 develop 分支')
    expect(dialog.text()).toContain('develop')
    expect(dialog.text()).toContain('a7c91f2c')

    vi.mocked(api.GET).mockResolvedValueOnce({
      response: new Response(),
      data: { bug: closed, events: [], runs: [], preview },
    })
    await dialog.get('form').trigger('submit')
    await flushPromises()

    expect(post).toHaveBeenCalledWith(
      '/api/projects/{pid}/bugs/{number}/transition',
      expect.objectContaining({
        body: {
          action: 'close',
          expected_run_id: null,
          merge: true,
          expected_revision: 'c'.repeat(64),
        },
      }),
    )
  })
})

it('补充信息支持粘贴截图与评论图文一体一键发送', async () => {
  vi.stubGlobal(
    'URL',
    class extends URL {
      static createObjectURL = vi.fn(() => 'blob:reply')
      static revokeObjectURL = vi.fn()
    },
  )
  vi.spyOn(HTMLImageElement.prototype, 'naturalWidth', 'get').mockReturnValue(200)
  vi.spyOn(HTMLImageElement.prototype, 'naturalHeight', 'get').mockReturnValue(120)
  const origImage = globalThis.Image
  vi.stubGlobal(
    'Image',
    class {
      naturalWidth = 200
      naturalHeight = 120
      onload: (() => void) | null = null
      set src(_val: string) {
        queueMicrotask(() => this.onload?.())
      }
    },
  )

  const view = openIssue([], [], { bug: { ...bug, status: 'more' } })
  const post = vi
    .spyOn(api, 'POST')
    .mockResolvedValueOnce({ response: new Response(), data: { id: 9 } })
    .mockResolvedValueOnce({ response: new Response(), data: null })
  await flushPromises()

  const reply = view.get('[data-od-id="issue-reply"]')
  await reply.get('textarea').setValue('在 /settings 顶栏复现')
  const pasted = new File(['pixels'], 'shot.png', { type: 'image/png' })
  const pasteEvent = new Event('paste', { cancelable: true })
  Object.defineProperty(pasteEvent, 'clipboardData', { value: { files: [pasted] } })
  window.dispatchEvent(pasteEvent)
  await flushPromises()

  expect(reply.get('button[type="submit"]').text()).toBe('发送评论并上传截图')
  await reply.get('form').trigger('submit')
  await flushPromises()

  expect(post).toHaveBeenNthCalledWith(
    1,
    '/api/projects/{pid}/bugs/{number}/attachments',
    expect.anything(),
  )
  expect(post).toHaveBeenNthCalledWith(
    2,
    '/api/projects/{pid}/bugs/{number}/comments',
    expect.objectContaining({ body: { text: '在 /settings 顶栏复现' } }),
  )
  vi.stubGlobal('Image', origImage)
})

it('后台定时静默刷新时不禁用顶部刷新与操作按钮，仅手动刷新时禁用刷新按钮', async () => {
  vi.useFakeTimers()
  const preview: Preview = {
    enabled: false,
    status: 'idle',
    acceptance_run_id: 53,
    platforms: [
      {
        platform: 'wechat',
        enabled: true,
        status: 'ready',
        run_id: 53,
        wechat: {
          appid: 'wx123',
          robot: 26,
          can_refresh: true,
          qr_refreshing: true,
          qr_url: '/api/qr',
          placeholder: false,
        } as WechatPreview,
      },
    ],
  }
  const retestBug: Bug = { ...bug, status: 'retest' }
  const view = openIssue([], [], { bug: retestBug, preview })
  useWorkspace().user = admin
  await flushPromises()

  let resolvePoll: ((value: unknown) => void) | undefined
  vi.mocked(api.GET).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        resolvePoll = resolve
      }) as ReturnType<typeof api.GET>,
  )

  // 触发 5 秒定时静默轮询
  await vi.advanceTimersByTimeAsync(5000)

  const refreshBtn = view
    .findAll<HTMLButtonElement>('.toolbar-actions .button')
    .find((item) => item.text().includes('刷新'))
  const actionButtons = view.findAll<HTMLButtonElement>('[data-od-id="issue-actions"] button')
  expect(refreshBtn?.element.disabled).toBe(false)
  expect(actionButtons.length).toBeGreaterThan(0)
  expect(actionButtons.every((item) => !item.element.disabled)).toBe(true)

  resolvePoll?.({
    response: new Response(),
    data: { bug: retestBug, events: [], runs: [], preview },
  })
  await flushPromises()

  // 用户手动点击刷新：刷新按钮进入禁用态，操作按钮仍保持可用
  let resolveManual: ((value: unknown) => void) | undefined
  vi.mocked(api.GET).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        resolveManual = resolve
      }) as ReturnType<typeof api.GET>,
  )
  await refreshBtn?.trigger('click')
  expect(refreshBtn?.element.disabled).toBe(true)
  expect(actionButtons.every((item) => !item.element.disabled)).toBe(true)

  resolveManual?.({
    response: new Response(),
    data: { bug: retestBug, events: [], runs: [], preview },
  })
  await flushPromises()
  expect(refreshBtn?.element.disabled).toBe(false)
})

it('详情页返回列表链接保留合法的页码与每页条数查询参数', async () => {
  setActivePinia(createPinia())
  vi.spyOn(api, 'GET').mockResolvedValue({
    response: new Response(),
    data: { bug, events: [], runs: [] },
  })
  const projectDetail = mount(IssueView, {
    props: { project },
    global: {
      provide: {
        [routeLocationKey]: {
          name: 'issue',
          path: `/p/${project.id}/bugs/${bug.number}`,
          params: { number: String(bug.number) },
          query: { page: '3', size: '50' },
        },
      },
      stubs: { RouterLink: RouterLinkStub },
    },
  })
  await flushPromises()
  expect(projectDetail.findComponent(RouterLinkStub).props('to')).toEqual({
    name: 'project',
    params: { pid: project.id },
    query: { page: '3', size: '50' },
  })

  const workspaceDetail = mount(IssueView, {
    props: { project },
    global: {
      provide: {
        [routeLocationKey]: {
          name: 'issue',
          path: `/p/${project.id}/bugs/${bug.number}`,
          params: { number: String(bug.number) },
          query: { from: 'issues', status: 'open', page: '2', size: '100' },
        },
      },
      stubs: { RouterLink: RouterLinkStub },
    },
  })
  await flushPromises()
  expect(workspaceDetail.findComponent(RouterLinkStub).props('to')).toEqual({
    name: 'issues',
    query: { status: 'open', page: '2', size: '100' },
  })
})
