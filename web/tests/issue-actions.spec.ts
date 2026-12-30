import { flushPromises, mount } from '@vue/test-utils'
import type { DOMWrapper, VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Bug, BuildPreview, Preview, Transition, User } from '../src/api'
import IssueActions from '../src/components/IssueActions.vue'
import { type IssueAction, issueActions, issueTitle } from '../src/presentation'
import { admin, bug, preview, reporter } from './fixtures'

type BuildStatus = NonNullable<BuildPreview['status']>

const showModal = vi.fn(function (this: HTMLDialogElement) {
  this.open = true
})
const closeDialog = vi.fn(function (this: HTMLDialogElement) {
  this.open = false
  this.dispatchEvent(new Event('close'))
})

beforeEach(() => {
  HTMLDialogElement.prototype.showModal = showModal
  HTMLDialogElement.prototype.close = closeDialog
})

afterEach(() => {
  delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).showModal
  delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).close
  showModal.mockClear()
  closeDialog.mockClear()
})

function findButton<T extends { text(): string }>(
  root: { findAll(selector: string): T[] },
  text: string,
) {
  return root.findAll('button').find((button) => button.text().trim() === text)
}

async function openActionDialog(view: VueWrapper, triggerText: string) {
  const trigger = findButton(view, triggerText)
  expect(trigger).toBeDefined()
  await trigger?.trigger('click')
  await flushPromises()
  const dialog = view.find('dialog')
  expect(dialog.exists()).toBe(true)
  return dialog
}

async function openCloseDialog(view: VueWrapper) {
  return openActionDialog(view, '关闭')
}

async function cancelActionDialog(view: VueWrapper) {
  const cancel = findButton(view.get('dialog'), '取消')
  expect(cancel).toBeDefined()
  await cancel?.trigger('click')
  await flushPromises()
}

async function cancelCloseDialog(view: VueWrapper) {
  return cancelActionDialog(view)
}

function dialogLabel(view: VueWrapper, dialog: DOMWrapper<Element>) {
  const ids = dialog.attributes('aria-labelledby')
  if (ids) {
    const text = ids
      .split(/\s+/)
      .map((id) => {
        const title = view.find(`#${id}`)
        return title.exists() ? title.text() : ''
      })
      .join(' ')
      .trim()
    if (text) return text
  }
  return dialog.attributes('aria-label') ?? ''
}

describe('问题处理权限及表单', () => {
  it('发布复测必须填写非空的测试版本', async () => {
    const view = mount(IssueActions, { props: { bug, user: admin, pending: false, error: '' } })
    const dialog = await openActionDialog(view, '发布复测')
    expect(view.find('[data-od-id="issue-actions"] form').exists()).toBe(false)
    expect(dialogLabel(view, dialog)).toBe('发布复测')
    await dialog.get('input').setValue('   ')
    await dialog.get('form').trigger('submit')
    expect(dialog.get('[role=alert]').text()).toBe('请输入测试版本。')
    expect(view.emitted('transition')).toBeUndefined()
    await dialog.get('input').setValue(' 1.2.0-rc.2 ')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([[{ action: 'release', version: '1.2.0-rc.2' }]])
  })

  it('只允许提报人或管理员确认复测，并锁定提交中的操作', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: { ...reporter, id: 77 },
        pending: false,
        error: '',
      },
    })
    expect(view.findAll('button')).toHaveLength(0)
    await view.setProps({ user: reporter, pending: true })
    expect(view.findAll('button').map((button) => button.text())).toEqual(['关闭', '打回重开'])
    expect(view.findAll('button').every((button) => button.element.disabled)).toBe(true)
    await view.setProps({ bug: { ...bug, status: 'more' }, pending: false })
    expect(view.findAll('button').map((button) => button.text())).toEqual(['补充完成，重新排队'])
    await view.setProps({ bug: { ...bug, status: 'manual' } })
    expect(view.findAll('button')).toHaveLength(0)
  })

  it.each([
    ['web', { ...preview, kind: 'web' as const, status: 'idle' as const }],
    [
      'wechat',
      {
        ...preview,
        status: 'idle' as const,
        run_id: null,
        platforms: [{ platform: 'wechat' as const, enabled: true, status: 'idle' as const }],
      },
    ],
  ] satisfies [string, Preview][])('%s 项目复用待补充和待人工的重新排队权限', async (_, shape) => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'more' },
        user: { ...reporter, id: 77 },
        preview: shape,
        pending: false,
        error: '',
      },
    })
    expect(view.findAll('button')).toHaveLength(0)
    for (const user of [reporter, admin]) {
      await view.setProps({ user })
      expect(view.findAll('button').map((button) => button.text())).toEqual(['补充完成，重新排队'])
    }
    const dialog = await openActionDialog(view, '补充完成，重新排队')
    expect(view.find('[data-od-id="issue-actions"] form').exists()).toBe(false)
    expect(findButton(dialog, '确认重新排队')).toBeDefined()
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([[{ action: 'retry' }]])
    await view.setProps({ bug: { ...bug, status: 'manual' } })
    expect(view.findAll('button').map((button) => button.text())).toEqual(['重新排队'])
    await view.setProps({ user: reporter })
    expect(view.findAll('button')).toHaveLength(0)
  })

  it('仅管理员可核对敏感词和原文，单次授权与普通排队分别提交', async () => {
    const repairRisk = {
      revision: 'a'.repeat(64),
      matches: [
        { source: '复测打回', keywords: ['退款'], text: '隐藏“申请纸包退款”按钮及占位' },
        { source: '评论', keywords: ['支付', '权限'], text: '<b>支付权限</b>' },
      ],
    }
    const label = '确认风险，允许 AI 修复'
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'manual' },
        user: reporter,
        preview: { ...preview, revision: 'b'.repeat(64) },
        repairRisk,
        pending: false,
        error: '',
      },
    })
    expect(findButton(view, label)).toBeUndefined()
    await view.setProps({ user: { ...admin, preview: true } })
    expect(findButton(view, label)).toBeUndefined()
    await view.setProps({ user: admin })
    const dialog = await openActionDialog(view, label)
    expect(dialog.text()).toContain('复测打回命中「退款」')
    expect(dialog.text()).toContain('隐藏“申请纸包退款”按钮及占位')
    expect(dialog.text()).toContain('<b>支付权限</b>')
    expect(dialog.find('b').exists()).toBe(false)
    expect(dialog.text()).toContain('仅对当前内容生效一次')
    expect(dialog.find('textarea').exists()).toBe(false)
    await cancelActionDialog(view)
    expect(view.emitted('transition')).toBeUndefined()
    const normal = await openActionDialog(view, '重新排队')
    expect(normal.text()).toContain('仍会检查敏感词')
    await normal.get('form').trigger('submit')
    await cancelActionDialog(view)
    const approval = await openActionDialog(view, label)
    await approval.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'retry' }],
      [{ action: 'approve_repair', expected_revision: repairRisk.revision }],
    ])
    await view.setProps({ repairRisk: { ...repairRisk, revision: 'c'.repeat(64) } })
    expect(approval.get('[role=alert]').text()).toContain('重新核对风险')
    expect(approval.get('button[type=submit]').attributes('disabled')).toBeDefined()
    await approval.get('form').trigger('submit')
    expect(view.emitted('transition')).toHaveLength(2)
    await view.setProps({ repairRisk: null })
    expect(view.find('dialog').exists()).toBe(false)
    expect(findButton(view, label)).toBeUndefined()
  })

  it('重新排队弹窗展示问题信息与提示，确认后携带补充说明提交', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'more' },
        user: reporter,
        preview,
        pending: false,
        error: '',
      },
    })
    const trigger = findButton(view, '补充完成，重新排队')
    expect(trigger?.attributes('aria-haspopup')).toBe('dialog')
    expect(trigger?.attributes('aria-pressed')).toBeUndefined()
    const dialog = await openActionDialog(view, '补充完成，重新排队')
    expect(showModal).toHaveBeenCalledOnce()
    expect(view.emitted('transition')).toBeUndefined()
    expect(view.find('[data-od-id="issue-actions"] form').exists()).toBe(false)
    expect(dialogLabel(view, dialog)).toBe('重新排队')
    const text = dialog.text()
    expect(text).toMatch(new RegExp(`(?:^|\\D)${bug.number}(?!\\d)`))
    expect(text).toContain(issueTitle(bug.description))
    expect(text).toContain('补充信息会保留')
    const label = dialog.findAll('label').find((item) => item.text().includes('补充说明'))
    expect(label?.text().replace(/\s+/g, ' ').trim()).toBe('补充说明 选填')
    expect(findButton(dialog, '确认重新排队')).toBeDefined()
    expect(findButton(dialog, '取消')).toBeDefined()
    await dialog.get('textarea').setValue('  已补齐复现截图  ')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([[{ action: 'retry', text: '已补齐复现截图' }]])
  })

  it('待人工状态重新排队弹窗不提示补充信息，取消不提交且重开清空说明', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'manual' },
        user: admin,
        preview,
        pending: false,
        error: '',
      },
    })
    const dialog = await openActionDialog(view, '重新排队')
    expect(dialogLabel(view, dialog)).toBe('重新排队')
    expect(dialog.text()).not.toContain('补充信息会保留')
    expect(dialog.text()).toContain('确认后问题回到「待处理」')
    await dialog.get('textarea').setValue('临时排查说明')
    await cancelActionDialog(view)
    expect(view.emitted('transition')).toBeUndefined()
    expect(closeDialog).toHaveBeenCalled()
    expect(view.findAll('dialog').some((item) => item.element.hasAttribute('open'))).toBe(false)
    const reopened = await openActionDialog(view, '重新排队')
    expect(reopened.get('textarea').element.value).toBe('')
  })

  it('重新排队提交中显示排队中，失败后保留输入并允许重试', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'more' },
        user: reporter,
        preview,
        pending: false,
        error: '',
      },
    })
    const dialog = await openActionDialog(view, '补充完成，重新排队')
    await dialog.get('textarea').setValue('已补充版本信息')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([[{ action: 'retry', text: '已补充版本信息' }]])
    await view.setProps({ pending: true })
    const pendingConfirm = findButton(view.get('dialog'), '排队中…')
    expect(pendingConfirm).toBeDefined()
    expect(pendingConfirm?.attributes('disabled')).toBeDefined()
    await view.setProps({ pending: false, error: '重新排队失败' })
    const failedDialog = view.get('dialog')
    expect(failedDialog.get('textarea').element.value).toBe('已补充版本信息')
    expect(failedDialog.text()).toContain('重新排队失败')
    expect(findButton(failedDialog, '确认重新排队')).toBeDefined()
    await failedDialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'retry', text: '已补充版本信息' }],
      [{ action: 'retry', text: '已补充版本信息' }],
    ])
  })

  it('启动预览通过弹窗确认，构建中只允许停止', async () => {
    const view = mount(IssueActions, {
      props: {
        bug,
        user: admin,
        preview: { ...preview, status: 'idle' },
        pending: false,
        error: '',
      },
    })
    const dialog = await openActionDialog(view, '启动预览')
    expect(view.find('[data-od-id="issue-actions"] form').exists()).toBe(false)
    expect(dialogLabel(view, dialog)).toBe('启动预览')
    expect(dialog.find('textarea').exists()).toBe(false)
    expect(findButton(dialog, '确认启动预览')).toBeDefined()
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([[{ action: 'start_preview' }]])
    await view.setProps({ preview: { ...preview, status: 'starting' } })
    expect(view.findAll('button').map((button) => button.text())).toEqual(['停止预览'])
    const stopDialog = await openActionDialog(view, '停止预览')
    await view.setProps({ bug: { ...bug }, preview: { ...preview, status: 'starting' } })
    expect(view.find('dialog').exists()).toBe(true)
    expect(stopDialog.text()).toContain('确认停止预览')
    await cancelActionDialog(view)
    await view.setProps({ preview: { ...preview, status: 'ready' } })
    expect(view.findAll('button').map((button) => button.text())).toEqual(['停止预览'])
  })

  it('关闭弹窗展示问题信息，确认后携带补充说明关闭', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: reporter,
        preview,
        pending: false,
        error: '',
      },
    })
    const dialog = await openCloseDialog(view)
    expect(showModal).toHaveBeenCalledOnce()
    expect(view.emitted('transition')).toBeUndefined()
    expect(dialogLabel(view, dialog)).toBe('关闭问题')
    const text = dialog.text()
    expect(text).toMatch(new RegExp(`(?:^|\\D)${bug.number}(?!\\d)`))
    expect(text).toContain(issueTitle(bug.description))
    const label = dialog.findAll('label').find((item) => item.text().includes('补充说明'))
    expect(label?.text().replace(/\s+/g, ' ').trim()).toBe('补充说明 选填')
    expect(findButton(dialog, '确认并关闭')).toBeDefined()
    expect(findButton(dialog, '取消')).toBeDefined()
    await dialog.get('textarea').setValue('  已在测试版本验证  ')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'close', expected_run_id: 15, text: '已在测试版本验证' }],
    ])
  })

  it('取消关闭不提交，重新打开时不带上次说明', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: reporter,
        preview,
        pending: false,
        error: '',
      },
    })
    const dialog = await openCloseDialog(view)
    await dialog.get('textarea').setValue('临时说明')
    await cancelCloseDialog(view)
    expect(view.emitted('transition')).toBeUndefined()
    expect(closeDialog).toHaveBeenCalled()
    expect(view.findAll('dialog').some((item) => item.element.hasAttribute('open'))).toBe(false)
    const reopened = await openCloseDialog(view)
    expect(reopened.get('textarea').element.value).toBe('')
  })

  it('关闭提交中显示关闭中，失败后保留输入', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: reporter,
        preview,
        pending: false,
        error: '',
      },
    })
    const dialog = await openCloseDialog(view)
    await dialog.get('textarea').setValue('已复测通过')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'close', expected_run_id: 15, text: '已复测通过' }],
    ])
    await view.setProps({ pending: true })
    const pendingConfirm = findButton(view.get('dialog'), '关闭中…')
    expect(pendingConfirm).toBeDefined()
    expect(pendingConfirm?.attributes('disabled')).toBeDefined()
    await view.setProps({ pending: false, error: '关闭失败' })
    const failedDialog = view.get('dialog')
    expect(failedDialog.get('textarea').element.value).toBe('已复测通过')
    expect(failedDialog.text()).toContain('关闭失败')
    expect(findButton(failedDialog, '确认并关闭')).toBeDefined()
    await failedDialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'close', expected_run_id: 15, text: '已复测通过' }],
      [{ action: 'close', expected_run_id: 15, text: '已复测通过' }],
    ])
  })

  it('管理员关闭时默认不合入，可切换合入本地主分支且重开恢复默认；普通成员不显示该选项', async () => {
    const mergeablePreview: Preview = {
      ...preview,
      auto_merge: false,
      merge_on_close: false,
      can_merge_on_close: true,
    }
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: admin,
        preview: mergeablePreview,
        pending: false,
        error: '',
      },
    })
    let dialog = await openCloseDialog(view)
    const radios = dialog.findAll<HTMLInputElement>('input[type="radio"][name="close-merge"]')
    expect(radios).toHaveLength(2)
    expect(radios[0]?.element.checked).toBe(true)
    expect(radios[1]?.element.checked).toBe(false)
    expect(dialog.text()).toContain('不合入本地主分支')
    expect(dialog.text()).toContain('关闭只更新问题状态，不会自动合入本地基线分支。')

    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'close', expected_run_id: 15, merge: false }],
    ])

    await radios[1]?.setValue(true)
    expect(dialog.text()).toContain('关闭后将排队合入本地 develop 分支')
    expect(dialog.text()).toContain('develop')
    expect(dialog.text()).toContain('12345678')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')?.[1]).toEqual([
      { action: 'close', expected_run_id: 15, merge: true },
    ])

    await cancelCloseDialog(view)
    dialog = await openCloseDialog(view)
    const reopenedRadios = dialog.findAll<HTMLInputElement>(
      'input[type="radio"][name="close-merge"]',
    )
    expect(reopenedRadios[0]?.element.checked).toBe(true)
    await cancelCloseDialog(view)

    await view.setProps({ user: reporter, preview })
    const memberDialog = await openCloseDialog(view)
    expect(memberDialog.findAll('input[type="radio"][name="close-merge"]')).toHaveLength(0)
    expect(memberDialog.text()).toContain('关闭后将排队自动合入')
    await memberDialog.get('form').trigger('submit')
    expect(view.emitted('transition')?.[2]).toEqual([{ action: 'close', expected_run_id: 15 }])
  })

  it('有效预览的关闭提示包含合并目标', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: reporter,
        preview,
        pending: false,
        error: '',
      },
    })
    const dialog = await openCloseDialog(view)
    expect(dialog.text()).toContain('合入')
    expect(dialog.text()).toContain(preview.target_branch)
    expect(dialog.text()).toContain('12345678')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([[{ action: 'close', expected_run_id: 15 }]])
  })

  it('旧工单的关闭提示不误称自动合并', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: reporter,
        preview: undefined,
        pending: false,
        error: '',
      },
    })
    const dialog = await openCloseDialog(view)
    expect(dialog.text()).toMatch(/不会自动合并|不自动合并|只更新状态/)
  })

  it('开启自动合入的项目：发布复测提示绑定提交，未绑定时关闭提示需手动合并', async () => {
    const manual = { ...preview, enabled: false, status: 'idle' as const, merge_on_close: false }
    const view = mount(IssueActions, {
      props: { bug, user: admin, preview: manual, pending: false, error: '' },
    })
    const releaseDialog = await openActionDialog(view, '发布复测')
    expect(releaseDialog.text()).toContain('测试版本将绑定修复提交')
    expect(releaseDialog.text()).toContain('12345678')
    expect(releaseDialog.text()).toContain('合入本地')
    expect(releaseDialog.get('.notice').element.children).toHaveLength(1)
    await cancelActionDialog(view)
    await view.setProps({ bug: { ...bug, status: 'retest' } })
    let dialog = await openCloseDialog(view)
    expect(dialog.text()).toMatch(/手动合并|没有.*绑定|未绑定/)
    await cancelCloseDialog(view)
    await view.setProps({ preview: { ...manual, auto_merge: false } })
    dialog = await openCloseDialog(view)
    expect(dialog.text()).toMatch(/不会自动合并|不自动合并|只更新状态/)
  })

  it('没有验收编号时也锁定发布时看到的修复与目标', async () => {
    const first = {
      ...preview,
      enabled: false,
      status: 'idle' as const,
      acceptance_run_id: null,
      revision: 'a'.repeat(64),
    }
    const view = mount(IssueActions, {
      props: { bug, user: admin, preview: first, pending: false, error: '' },
    })
    const stale = await openActionDialog(view, '发布复测')
    await stale.get('input').setValue('1.0')
    const second = { ...first, target_branch: 'develop', revision: 'b'.repeat(64) }
    await view.setProps({ preview: second })
    expect(stale.get('[role="alert"]').text()).toContain('合入目标')
    expect(stale.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
    await stale.get('form').trigger('submit')
    expect(view.emitted('transition')).toBeUndefined()
    await cancelActionDialog(view)
    const fresh = await openActionDialog(view, '发布复测')
    await fresh.get('input').setValue('2.0')
    await fresh.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'release', version: '2.0', expected_revision: second.revision }],
    ])
  })

  it('同名测试版本被替换时，旧关闭弹窗不能确认新版本', async () => {
    const acceptance = { ...preview, enabled: false, run_id: null, acceptance_run_id: 30 }
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest', test_version: '1.4.2-beta.1' },
        user: reporter,
        preview: acceptance,
        pending: false,
        error: '',
      },
    })
    const dialog = await openCloseDialog(view)
    await view.setProps({ preview: { ...acceptance, acceptance_run_id: 41 } })
    expect(dialog.get('[role="alert"]').text()).toContain('复测版本已变化')
    expect(dialog.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toBeUndefined()
    await cancelCloseDialog(view)
    const current = await openCloseDialog(view)
    await current.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([[{ action: 'close', expected_run_id: 41 }]])
  })

  it('打回使用验收编号，停止使用预览运行编号', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: admin,
        preview: { ...preview, acceptance_run_id: 42 },
        pending: false,
        error: '',
      },
    })
    const reopenDialog = await openActionDialog(view, '打回重开')
    await reopenDialog.get('form').trigger('submit')
    await cancelActionDialog(view)
    const stopDialog = await openActionDialog(view, '停止预览')
    await stopDialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'reopen', expected_run_id: 42 }],
      [{ action: 'stop_preview', expected_run_id: 15 }],
    ])
  })

  it('预览动作不携带取消前遗留的隐藏备注', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: admin,
        preview,
        pending: false,
        error: '',
      },
    })
    const dialog = await openCloseDialog(view)
    await dialog.get('textarea').setValue('不应带到停止动作')
    await cancelCloseDialog(view)
    const stopDialog = await openActionDialog(view, '停止预览')
    expect(stopDialog.text()).toContain('确认停止预览')
    expect(stopDialog.find('textarea').exists()).toBe(false)
    await stopDialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([[{ action: 'stop_preview', expected_run_id: 15 }]])
  })
})

describe('微信预览动作', () => {
  const wechatReady: BuildPreview = {
    platform: 'wechat',
    enabled: true,
    status: 'ready',
    run_id: 101,
    error: '',
    wechat: {
      target: 'test',
      targets: ['test', 'prod'],
      origin: 'manual',
      appid: 'wx7d39a2c6b0845e1f',
      qr_url: '/api/projects/client/bugs/12/previews/101/qr',
      qr_generated_at: '2026-12-20T14:32:00+08:00',
      qr_count: 1,
      can_refresh: true,
      placeholder: true,
    },
  }
  // 只登记微信的项目：微信是 platforms 里的唯一一项，单槽预览本身没有启用。
  const ready: Preview = {
    enabled: false,
    status: 'idle',
    run_id: null,
    acceptance_run_id: 101,
    commit: 'a7c91f2c9d41b6e0f3a5d7c9b1e3f5a7c9d1b3e5',
    branch: 'bugpilot/bug-client-1',
    target_branch: 'develop',
    error: '',
    auto_merge: true,
    merge_on_close: true,
    platforms: [wechatReady],
  }
  const retest = { ...bug, status: 'retest' as const, test_version: '微信预览 #101' }
  const withWechat = (entry: BuildPreview): Preview => ({ ...ready, platforms: [entry] })
  function mountActions(
    user: typeof admin | typeof reporter,
    current: typeof bug,
    preview: Preview,
  ) {
    return mount(IssueActions, {
      props: { bug: current, user, preview, pending: false, error: '' },
    })
  }
  const labels = (view: VueWrapper) => view.findAll('button').map((button) => button.text())
  const last = (view: VueWrapper) => view.emitted('transition')?.at(-1)?.[0]

  it('管理员在就绪态可原目标重建、换目标重建、重新出码和停止，都带当前运行编号', async () => {
    const view = mountActions(admin, retest, ready)
    expect(labels(view)).toEqual(['生成预览码', '停止预览', '重新出码', '关闭', '打回重开'])
    const testDialog = await openActionDialog(view, '生成预览码')
    expect(view.find('[data-od-id="issue-actions"] form').exists()).toBe(false)
    expect(dialogLabel(view, testDialog)).toBe('生成预览码')
    expect(testDialog.find('textarea').exists()).toBe(false)
    // 重建默认沿用当前目标；正式构建被选中时才出现风险提示。
    expect((testDialog.get('select').element as HTMLSelectElement).value).toBe('test')
    expect(testDialog.get('select').text()).toContain('正式构建')
    expect(testDialog.find('[role=alert]').exists()).toBe(false)
    await testDialog.get('form').trigger('submit')
    expect(last(view)).toEqual({ action: 'start_preview', expected_run_id: 101, target: 'test' })
    await cancelActionDialog(view)
    const prodDialog = await openActionDialog(view, '生成预览码')
    await prodDialog.get('select').setValue('prod')
    expect(prodDialog.get('[role=alert]').text()).toContain('可能操作正式服务端数据')
    expect(prodDialog.text()).toContain('将停止当前预览')
    expect(prodDialog.text()).toContain('#101')
    await prodDialog.get('form').trigger('submit')
    expect(last(view)).toEqual({ action: 'start_preview', expected_run_id: 101, target: 'prod' })
    await cancelActionDialog(view)
    const refreshDialog = await openActionDialog(view, '重新出码')
    expect(refreshDialog.text()).toContain('距离上次出码不足 60 秒')
    await refreshDialog.get('form').trigger('submit')
    expect(last(view)).toEqual({ action: 'refresh_qr', expected_run_id: 101 })
    await cancelActionDialog(view)
    const stopDialog = await openActionDialog(view, '停止预览')
    expect(dialogLabel(view, stopDialog)).toBe('停止预览')
    expect(stopDialog.text()).toContain('停止后本轮二维码不再提供')
    await stopDialog.get('form').trigger('submit')
    expect(last(view)).toEqual({ action: 'stop_preview', expected_run_id: 101 })
    view.unmount()
  })

  it('生成预览码弹窗在运行变化时禁用确认，失败后保留所选目标可重试', async () => {
    const view = mountActions(admin, retest, ready)
    const dialog = await openActionDialog(view, '生成预览码')
    await dialog.get('select').setValue('prod')
    await dialog.get('form').trigger('submit')
    expect(last(view)).toEqual({ action: 'start_preview', expected_run_id: 101, target: 'prod' })
    await view.setProps({ pending: true })
    expect(findButton(view.get('dialog'), '生成中…')?.attributes('disabled')).toBeDefined()
    await view.setProps({ pending: false, error: '队列繁忙' })
    expect((view.get('dialog select').element as HTMLSelectElement).value).toBe('prod')
    expect(view.get('dialog').text()).toContain('队列繁忙')
    await view.setProps({ preview: withWechat({ ...wechatReady, run_id: 109 }) })
    expect(view.get('dialog [role="alert"]').text()).toContain('当前预览运行已变化')
    expect(view.get<HTMLButtonElement>('dialog button[type="submit"]').element.disabled).toBe(true)
    await cancelActionDialog(view)
    const reopened = await openActionDialog(view, '生成预览码')
    expect((reopened.get('select').element as HTMLSelectElement).value).toBe('test')
    view.unmount()
  })

  it('提报人只能刷新测试构建；生成与停止始终仅管理员', async () => {
    const view = mountActions(reporter, retest, ready)
    expect(labels(view)).toEqual(['重新出码', '关闭', '打回重开'])
    await view.setProps({
      preview: withWechat({
        ...wechatReady,
        wechat: { ...wechatReady.wechat, target: 'prod', can_refresh: false },
      }),
    })
    expect(labels(view)).toEqual(['关闭', '打回重开'])
    await view.setProps({
      preview: withWechat({
        ...wechatReady,
        wechat: { ...wechatReady.wechat, qr_refreshing: true },
      }),
    })
    expect(labels(view)).toEqual(['关闭', '打回重开'])
    view.unmount()
    const building = withWechat({ ...wechatReady, status: 'building' })
    const member = mountActions(reporter, { ...bug, test_version: '' }, building)
    expect(member.find('[data-od-id="issue-actions"]').exists()).toBe(false)
    member.unmount()
  })

  it('失败或停止后管理员可按原目标重新生成，不带运行编号', async () => {
    const failed = withWechat({ ...wechatReady, status: 'failed', error: '微信侧 IP 白名单拦截' })
    const view = mountActions(admin, { ...bug, test_version: '' }, failed)
    expect(labels(view)).toEqual(['生成预览码', '发布复测', '请求补充', '转人工确认'])
    const dialog = await openActionDialog(view, '生成预览码')
    expect(dialog.text()).not.toContain('将停止当前预览')
    await dialog.get('form').trigger('submit')
    expect(last(view)).toEqual({ action: 'start_preview', target: 'test' })
    view.unmount()
  })

  it('构建中停止提示已发请求无法撤回；未登记正式构建时只有测试构建', async () => {
    const building = withWechat({
      ...wechatReady,
      status: 'uploading',
      wechat: { ...wechatReady.wechat, targets: ['test'] },
    })
    const view = mountActions(admin, { ...bug, test_version: '' }, building)
    expect(labels(view)).toEqual(['停止预览'])
    const stopDialog = await openActionDialog(view, '停止预览')
    expect(dialogLabel(view, stopDialog)).toBe('停止预览')
    expect(stopDialog.text()).toContain('已发送到微信的请求无法撤回')
    expect(stopDialog.text()).toContain('停止后本轮不再继续')
    view.unmount()
  })

  it('关闭弹窗显示微信预览的目标、运行编号、提交与本地基线分支，正式构建另加风险提示', async () => {
    const memberView = mountActions(reporter, retest, ready)
    const memberDialog = await openCloseDialog(memberView)
    for (const expected of [
      '微信预览',
      '#101',
      '测试构建',
      'a7c91f2',
      'develop',
      '关闭后将排队自动合入',
    ])
      expect(memberDialog.text()).toContain(expected)
    expect(memberDialog.findAll('input[type="radio"][name="close-merge"]')).toHaveLength(0)
    memberView.unmount()

    const view = mountActions(admin, retest, ready)
    let dialog = await openCloseDialog(view)
    const text = dialog.text()
    for (const expected of [
      '微信预览',
      '#101',
      '测试构建',
      'a7c91f2',
      'develop',
      '不合入本地主分支',
      '关闭只更新问题状态，不会自动合入本地基线分支。',
    ])
      expect(text).toContain(expected)
    expect(text).not.toContain('可能操作正式服务端数据')
    await cancelCloseDialog(view)
    await view.setProps({
      preview: withWechat({
        ...wechatReady,
        wechat: { ...wechatReady.wechat, target: 'prod', can_refresh: false },
      }),
    })
    dialog = await openCloseDialog(view)
    expect(dialog.text()).toContain('可能操作正式服务端数据')
    expect(dialog.text()).toContain('正式构建')
    expect(findButton(dialog, '确认并关闭')).toBeDefined()
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(last(view)).toEqual({ action: 'close', expected_run_id: 101, merge: false })
    view.unmount()
  })

  it('项目停用后已就绪预览仍可停止、关闭和打回，但不再提供生成或重新出码', async () => {
    const disabled = withWechat({
      ...wechatReady,
      enabled: false,
      wechat: { ...wechatReady.wechat, can_refresh: false },
    })
    const adminView = mountActions(admin, retest, disabled)
    expect(labels(adminView)).toEqual(['停止预览', '关闭', '打回重开'])
    const stopDialog = await openActionDialog(adminView, '停止预览')
    await stopDialog.get('form').trigger('submit')
    expect(last(adminView)).toEqual({ action: 'stop_preview', expected_run_id: 101 })
    adminView.unmount()
    const reporterView = mountActions(reporter, retest, disabled)
    expect(labels(reporterView)).toEqual(['关闭', '打回重开'])
    reporterView.unmount()
  })
})

describe('issueActions 按端出动作', () => {
  const wechat = (status: BuildStatus, extra: Partial<BuildPreview> = {}): BuildPreview => ({
    platform: 'wechat',
    enabled: true,
    status,
    run_id: status === 'idle' ? null : 101,
    error: '',
    wechat: { target: 'test', targets: ['test'], origin: 'manual', can_refresh: true },
    ...extra,
  })
  const android = (status: BuildStatus, extra: Partial<BuildPreview> = {}): BuildPreview => ({
    platform: 'android',
    enabled: true,
    status,
    run_id: status === 'idle' ? null : 15,
    error: '',
    android: { step: 'pack' },
    ...extra,
  })
  const ios: BuildPreview = { platform: 'ios', enabled: true, status: 'idle', reserved: true }
  const of = (
    status: Bug['status'],
    platforms: BuildPreview[],
    user: User = admin,
    extra: Partial<Preview> = {},
  ) =>
    issueActions({ ...bug, status }, user, {
      enabled: false,
      status: 'idle',
      commit: 'a7c91f2',
      target_branch: 'develop',
      platforms,
      ...extra,
    })
  const names = (items: IssueAction[]) => items.map((item) => item.action)
  const owners = (items: IssueAction[], action: IssueAction['action']) =>
    items.filter((item) => item.action === action).map((item) => item.platform)

  // 过去只登记微信的项目由 wechatActions 给出下面这些结果；换成 platforms 之后必须逐项一致。
  it.each([
    {
      status: 'modified',
      entry: wechat('idle'),
      user: admin,
      expected: ['start_preview', 'release', 'more', 'manual'],
    },
    {
      status: 'modified',
      entry: wechat('failed'),
      user: admin,
      expected: ['start_preview', 'release', 'more', 'manual'],
    },
    {
      status: 'modified',
      entry: wechat('stopped'),
      user: admin,
      expected: ['start_preview', 'release', 'more', 'manual'],
    },
    { status: 'modified', entry: wechat('queued'), user: admin, expected: ['stop_preview'] },
    { status: 'modified', entry: wechat('building'), user: admin, expected: ['stop_preview'] },
    { status: 'modified', entry: wechat('uploading'), user: admin, expected: ['stop_preview'] },
    {
      status: 'retest',
      entry: wechat('ready'),
      user: admin,
      expected: ['start_preview', 'stop_preview', 'refresh_qr', 'close', 'reopen'],
    },
    {
      status: 'retest',
      entry: wechat('ready'),
      user: reporter,
      expected: ['refresh_qr', 'close', 'reopen'],
    },
    { status: 'pending', entry: wechat('idle'), user: admin, expected: ['more', 'manual'] },
    { status: 'closed', entry: wechat('ready'), user: admin, expected: [] },
  ] satisfies {
    status: Bug['status']
    entry: BuildPreview
    user: User
    expected: Transition['action'][]
  }[])(
    '单端微信：$status + $entry.status（$user.name）的动作顺序与过去一致',
    ({ status, entry, user, expected }) => {
      expect(names(of(status, [entry], user))).toEqual(expected)
    },
  )

  it('单端微信的条件不变：停用、刷码中、正式构建与运行状态各自限制动作', () => {
    const disabled = wechat('ready', { enabled: false })
    expect(names(of('retest', [disabled]))).toEqual(['stop_preview', 'close', 'reopen'])
    expect(
      names(
        of('retest', [wechat('ready', { wechat: { can_refresh: true, qr_refreshing: true } })]),
      ),
    ).toEqual(['start_preview', 'stop_preview', 'close', 'reopen'])
    const prod = wechat('ready', { wechat: { target: 'prod', can_refresh: true } })
    expect(names(of('retest', [prod], reporter))).toEqual(['close', 'reopen'])
    expect(names(of('retest', [prod]))).toEqual([
      'start_preview',
      'stop_preview',
      'refresh_qr',
      'close',
      'reopen',
    ])
    // 待复测时微信在构建：管理员只能停止，关闭与打回复测照常可用。
    expect(names(of('retest', [wechat('building')]))).toEqual(['stop_preview', 'close', 'reopen'])
    // 已修改时留着一份旧的就绪预览：只能停止它，不能重建。
    expect(names(of('modified', [wechat('ready')]))).toEqual(['stop_preview'])
  })

  it('多端按端出按钮：各端的生成与重建、停止、重新出码，再到发布复测与关闭打回', () => {
    const items = of('retest', [wechat('ready'), android('building')])
    expect(names(items)).toEqual([
      'close',
      'reopen',
      'start_preview',
      'stop_preview',
      'stop_preview',
      'refresh_qr',
    ])
    expect(owners(items, 'start_preview')).toEqual(['wechat'])
    expect(owners(items, 'stop_preview')).toEqual(['wechat', 'android'])
    expect(owners(items, 'refresh_qr')).toEqual(['wechat'])
  })

  it('多端已修改且都没有产出时各端都能生成，同时可以发布复测、请求补充与转人工', () => {
    const items = of('modified', [wechat('idle'), android('failed')])
    expect(names(items)).toEqual(['start_preview', 'start_preview', 'release', 'more', 'manual'])
    expect(owners(items, 'start_preview')).toEqual(['wechat', 'android'])
  })

  it('发布复测要求没有任何端在排队、构建、出码或就绪', () => {
    expect(names(of('modified', [wechat('idle'), android('queued')]))).toEqual([
      'start_preview',
      'stop_preview',
    ])
    expect(names(of('modified', [wechat('building'), android('idle')]))).toEqual([
      'start_preview',
      'stop_preview',
    ])
    expect(names(of('modified', [wechat('idle'), android('idle')]))).toContain('release')
  })

  it('预留或停用的端不能新生成，停用但已就绪的端仍可停止', () => {
    const items = of('modified', [wechat('idle'), ios])
    expect(owners(items, 'start_preview')).toEqual(['wechat'])
    expect(names(of('modified', [android('idle', { enabled: false })]))).toEqual([
      'release',
      'more',
      'manual',
    ])
    expect(names(of('retest', [android('ready', { enabled: false })]))).toEqual([
      'close',
      'reopen',
      'stop_preview',
    ])
  })

  it('没登记构建命令时 Android 不出构建动作，微信照常', () => {
    const unready = (status: Bug['status'], platforms: BuildPreview[]) =>
      issueActions({ ...bug, status }, admin, { enabled: false, status: 'idle', platforms }, false)
    expect(owners(unready('modified', [wechat('idle'), android('idle')]), 'start_preview')).toEqual(
      ['wechat'],
    )
    // 失败或停止后的重试同样是构建；已就绪的仍可停止、关闭与打回。
    expect(names(unready('modified', [android('failed')]))).toEqual(['release', 'more', 'manual'])
    expect(names(unready('retest', [android('ready')]))).toEqual([
      'close',
      'reopen',
      'stop_preview',
    ])
  })

  it('构建预览项目在没有端进行中时提供请求补充与转人工，其他成员只能关闭打回', () => {
    expect(names(of('modified', [android('idle')]))).toContain('more')
    expect(names(of('retest', [android('ready')], reporter))).toEqual(['close', 'reopen'])
    expect(of('retest', [android('ready')], { ...reporter, id: 77 })).toEqual([])
  })

  it('Web/静态单槽与 Android 并存时保留各自的启动和停止动作', () => {
    const idle = of('modified', [android('idle')], admin, {
      enabled: true,
      kind: 'static',
      status: 'idle',
    })
    expect(idle.filter((item) => item.action === 'start_preview')).toHaveLength(2)
    expect(idle).toContainEqual({ action: 'start_preview' })
    expect(idle).toContainEqual({ action: 'start_preview', platform: 'android' })

    const active = of('modified', [android('ready')], admin, {
      enabled: true,
      kind: 'static',
      status: 'ready',
      run_id: 88,
    })
    expect(active).toContainEqual({ action: 'stop_preview' })
    expect(active).toContainEqual({ action: 'stop_preview', platform: 'android' })
  })

  it('单槽预览（没有登记端）的动作与过去一致', () => {
    const idle = { ...preview, status: 'idle' as const }
    expect(names(issueActions(bug, admin, idle))).toEqual([
      'start_preview',
      'release',
      'more',
      'manual',
    ])
    // 单槽预览从启动到就绪都算进行中：只能停止，也不能发布复测或转人工。
    expect(names(issueActions(bug, admin, { ...preview, status: 'starting' }))).toEqual([
      'stop_preview',
    ])
    expect(names(issueActions(bug, admin, preview))).toEqual(['stop_preview'])
    expect(names(issueActions({ ...bug, status: 'retest' }, admin, preview))).toEqual([
      'close',
      'reopen',
      'stop_preview',
    ])
  })
})

describe('按端的动作说明与统一卡入口', () => {
  const androidBuilding: BuildPreview = {
    platform: 'android',
    enabled: true,
    status: 'building',
    run_id: 15,
    error: '',
    android: { step: 'pack' },
  }
  const wechatReady: BuildPreview = {
    platform: 'wechat',
    enabled: true,
    status: 'ready',
    run_id: 22,
    error: '',
    wechat: { target: 'test', targets: ['test'], origin: 'auto', can_refresh: false },
  }
  const multi = (platforms: BuildPreview[]): Preview => ({
    enabled: false,
    status: 'idle',
    acceptance_run_id: 22,
    commit: 'a7c91f2c9d41b6e0f3a5d7c9b1e3f5a7c9d1b3e5',
    target_branch: 'develop',
    merge_on_close: true,
    platforms,
  })

  it('待复测时提示还没就绪的端会被关闭取消；已修改时说明何时进入待复测', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: admin,
        preview: multi([wechatReady, androidBuilding]),
        pending: false,
        error: '',
      },
    })
    expect(view.get('[data-od-id="issue-actions"]').text()).toContain(
      'Android 还没就绪，关闭会取消这些构建。',
    )
    // 各端的重建与停止在卡片里，这里只留关闭与打回。
    expect(view.findAll('button').map((button) => button.text())).toEqual(['关闭', '打回重开'])
    await view.setProps({
      bug: { ...bug, status: 'modified' },
      preview: multi([androidBuilding]),
    })
    expect(view.get('[data-od-id="issue-actions"]').text()).toContain('安装包就绪后才进入待复测。')
    await view.setProps({ preview: multi([androidBuilding, wechatReady]) })
    expect(view.get('[data-od-id="issue-actions"]').text()).toContain('任一端就绪后进入待复测。')
    view.unmount()
  })

  it('没登记构建命令时「处理问题」不出 Android 构建按钮，登记后照常', async () => {
    const idle: BuildPreview = {
      platform: 'android',
      enabled: true,
      status: 'idle',
      run_id: null,
      error: '',
      android: { step: '' },
    }
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'modified' },
        user: admin,
        preview: multi([idle]),
        pending: false,
        error: '',
        buildReady: false,
      },
    })
    const labels = () => view.findAll('button').map((button) => button.text())
    expect(labels()).toContain('发布复测')
    expect(labels().filter((text) => text.includes('构建'))).toEqual([])
    await view.setProps({ buildReady: true })
    expect(labels()).toContain('构建安装包')
    view.unmount()
  })

  it('统一卡通过 choose 打开同一个弹窗：停止只带所选的端和它的运行编号', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: admin,
        preview: multi([wechatReady, androidBuilding]),
        pending: false,
        error: '',
      },
    })
    // 统一卡里的按钮把触发它的元素放在 currentTarget 上，弹窗关闭后焦点回到那里。
    const trigger = document.createElement('button')
    const click = () => {
      const event = new MouseEvent('click')
      Object.defineProperty(event, 'currentTarget', { value: trigger })
      return event
    }
    view.vm.choose('stop_preview', click(), 'android')
    await flushPromises()
    const dialog = view.get('dialog')
    expect(dialogLabel(view, view.find('dialog'))).toBe('停止构建')
    expect(dialog.text()).toContain('将停止 Android 构建，不会产出安装包')
    expect(dialog.text()).toContain('其他端不受影响')
    await dialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'stop_preview', expected_run_id: 15, platform: 'android' }],
    ])
    await cancelActionDialog(view)
    // 当前不可用的动作（例如已有端在构建时发布复测）不会打开弹窗。
    view.vm.choose('release', click())
    await flushPromises()
    expect(view.find('dialog').exists()).toBe(false)
    view.unmount()
  })

  it('就绪态移除与重建的弹窗按端取文案', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: admin,
        preview: multi([wechatReady, { ...androidBuilding, status: 'ready' }]),
        pending: false,
        error: '',
      },
    })
    // 待复测时这些按钮在统一卡里，经 choose 打开同一个弹窗。
    view.vm.choose('stop_preview', new MouseEvent('click'), 'android')
    await flushPromises()
    const stopDialog = view.find('dialog')
    expect(dialogLabel(view, stopDialog)).toBe('停止并移除安装包')
    expect(stopDialog.text()).toContain('将移除当前安装包，成员将不能再使用')
    expect(stopDialog.text()).toContain('其他端不受影响，问题保持待复测')
    expect(findButton(stopDialog, '移除安装包')).toBeDefined()
    await cancelActionDialog(view)
    view.vm.choose('start_preview', new MouseEvent('click'), 'android')
    await flushPromises()
    const rebuildDialog = view.find('dialog')
    expect(dialogLabel(view, rebuildDialog)).toBe('重新构建安装包')
    expect(rebuildDialog.text()).toContain('新安装包就绪后会替换当前的安装包，复测版本编号随之更新')
    expect(rebuildDialog.text()).toContain('问题保持待复测')
    expect(rebuildDialog.text()).toContain('单轮最长 35 分钟')
    await rebuildDialog.get('form').trigger('submit')
    expect(view.emitted('transition')).toEqual([
      [{ action: 'start_preview', expected_run_id: 15, platform: 'android' }],
    ])
    view.unmount()
  })

  it('关闭弹窗列出全部就绪的端，并提示还没就绪的端会被取消', async () => {
    const view = mount(IssueActions, {
      props: {
        bug: { ...bug, status: 'retest' },
        user: admin,
        preview: multi([wechatReady, androidBuilding]),
        pending: false,
        error: '',
      },
    })
    const dialog = await openCloseDialog(view)
    expect(dialog.text()).toContain('本次验收：')
    expect(dialog.findAll('.close-acceptance strong').map((item) => item.text())).toEqual([
      '微信预览',
    ])
    expect(dialog.findAll('.close-facts .close-run').map((item) => item.text())).toEqual(['#22'])
    expect(dialog.text()).toContain('（测试构建，提交 a7c91f2c，本地基线分支 develop）。')
    expect(dialog.text()).toContain('Android 还没就绪，关闭会取消这些构建。')
    await cancelCloseDialog(view)
    await view.setProps({
      preview: multi([wechatReady, { ...androidBuilding, status: 'ready', run_id: 15 }]),
    })
    const both = await openCloseDialog(view)
    expect(both.findAll('.close-acceptance strong').map((item) => item.text())).toEqual([
      '微信预览',
      'Android 预览',
    ])
    expect(both.findAll('.close-facts .close-run').map((item) => item.text())).toEqual([
      '#22',
      '#15',
    ])
    expect(both.text()).toContain('微信预览#22（测试构建，提交 a7c91f2c，本地基线分支 develop）、')
    expect(both.text()).toContain('Android 预览#15（提交 a7c91f2c，本地基线分支 develop）。')
    expect(both.text()).not.toContain('还没就绪')
    view.unmount()
  })
})
