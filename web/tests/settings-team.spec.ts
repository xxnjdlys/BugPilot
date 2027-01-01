import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import type { DOMWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { RouterView } from 'vue-router'
import { api } from '../src/api'
import type { Project, TeamMember, User } from '../src/api'
import male from '../src/assets/admin-male.webp'
import { router } from '../src/router'
import { useWorkspace } from '../src/stores/workspace'
import SettingsTeamView from '../src/views/SettingsTeamView.vue'
import { admin, project, reporter } from './fixtures'

const server: Project = {
  ...project,
  id: 'server',
  name: '服务端',
  access: 'both',
  url: 'https://bugpilot.example.org/p/server',
  lan_url: 'https://bugpilot.local:8443/p/server',
}
const tester: TeamMember = {
  id: 5,
  name: '周明',
  email: 'tester@example.org',
  admin: false,
  wecom_userid: 'wm_tester',
  wecom_name: 'tester',
  projects: ['client'],
}
const lin: TeamMember = {
  id: 6,
  name: '林岚',
  email: '',
  admin: false,
  projects: ['client', 'server'],
}

enableAutoUnmount(afterEach)
beforeEach(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true
  })
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false
  })
})
afterEach(() => {
  delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).showModal
  delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).close
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

function response<T>(data: T) {
  return { data, response: new Response() }
}

function signIn(user: User) {
  setActivePinia(createPinia())
  const workspace = useWorkspace()
  workspace.user = user
  workspace.projects = [project, server]
  workspace.projectsLoaded = true
}

const team = (members: TeamMember[]) =>
  vi.spyOn(api, 'GET').mockImplementation((path) =>
    // 每次读取给一份新数组：名单重新加载后视图才会刷新。
    Promise.resolve(response(path === '/api/team/members' ? [...members] : null)),
  )
const toast = () => document.body.querySelector('.toast-region .toast')?.textContent
type Scope = { findAll: (selector: string) => DOMWrapper<Element>[] }
const row = (view: Scope, index: number) => view.findAll('.team-row')[index]!
const button = (scope: Scope, text: string) =>
  scope.findAll('button').find((item) => item.text() === text)!
const actions = (scope: Scope) => scope.findAll('button').map((item) => item.text())

describe('设置中心 › 团队', () => {
  it('「团队」是管理员的独立分类，团队成员有自己的地址', async () => {
    signIn(admin)
    team([])
    vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
    await router.push('/settings/team')
    const view = mount(RouterView, { global: { plugins: [router] } })
    await vi.waitFor(() => expect(view.get('h2').text()).toBe('团队成员'))
    expect(router.currentRoute.value.path).toBe('/settings/team')
    expect(view.get('nav[aria-label="设置分类"] a[href="/settings/team"]').text()).toBe('团队成员')
    await vi.waitFor(() => expect(view.text()).toContain('还没有团队成员'))
    view.unmount()

    signIn(reporter)
    await router.push('/settings/account')
    const member = mount(RouterView, { global: { plugins: [router] } })
    await vi.waitFor(() => expect(member.get('h2').text()).toBe('个人账号'))
    expect(member.find('nav[aria-label="设置分类"] a[href="/settings/team"]').exists()).toBe(false)
  })

  it('管理员行与成员行各是一条操作线，搜索与项目筛选同步人数', async () => {
    signIn(admin)
    vi.spyOn(api, 'GET').mockImplementation((path) =>
      Promise.resolve(
        response(
          path === '/api/team/members'
            ? [tester, lin]
            : path === '/api/me/wecom'
              ? { bound: true, wecom_name: '管理员甲', notify_enabled: true }
              : null,
        ),
      ),
    )
    const view = mount(SettingsTeamView)
    await flushPromises()
    expect(view.findAll('.team-row')).toHaveLength(3)
    expect(row(view, 0).text()).toContain('管理员账号')
    expect(row(view, 0).get('.avatar-admin img').attributes('src')).toBe(male)
    expect(row(view, 0).text()).toContain('企业微信：已绑定（管理员甲）')
    expect(actions(row(view, 0).get('.team-bar'))).toEqual(['管理员码'])
    expect(row(view, 0).get('.team-bar').text()).toContain('全部项目')
    expect(row(view, 0).get('.team-bar').text()).toContain('不可移除')
    expect(actions(row(view, 1).get('.team-bar'))).toEqual([
      '添加授权',
      '复制邀请码',
      '重置邀请码',
      '移除',
    ])
    expect(row(view, 1).text()).toContain('tester@example.org')
    expect(row(view, 1).text()).toContain('企业微信：已绑定（tester）')
    expect(row(view, 2).text()).toContain('仅局域网邀请码')
    expect(row(view, 2).text()).toContain('企业微信：未绑定')
    expect(view.get('.team-head').text()).toBe('成员操作')
    expect(view.get('.team-count').text()).toBe('3 人')

    await view.get('input[type=search]').setValue('林')
    expect(view.findAll('.team-row')).toHaveLength(1)
    expect(view.get('.team-count').text()).toBe('1 人')
    await view.get('input[type=search]').setValue('TESTER@')
    expect(row(view, 0).text()).toContain('周明')
    await view.get('input[type=search]').setValue('')
    // 项目筛选只作用于成员：管理员默认可访问全部项目，始终保留在名单里。
    await view.get('select').setValue('server')
    expect(view.findAll('.team-row')).toHaveLength(2)
    expect(row(view, 0).text()).toContain('管理员账号')
    expect(row(view, 1).text()).toContain('林岚')
    expect(view.get('.team-count').text()).toBe('2 人')
    await view.get('input[type=search]').setValue('没有这个人')
    expect(view.find('.team-row').exists()).toBe(false)
    expect(view.get('.team-empty').text()).toBe('没有匹配的成员。')
  })

  it('管理员码不经过网页下发，点击只提示到本机终端获取', async () => {
    signIn(admin)
    team([lin])
    const view = mount(SettingsTeamView)
    await flushPromises()
    await row(view, 0).get('.team-bar button').trigger('click')
    expect(toast()).toBe('请在本机终端运行 "$HOME/.local/bin/bugpilot" admin 查看管理员码。')
  })
})

describe('团队成员授权与邀请码', () => {
  it('添加授权：弹窗里勾选，全选与取消全选同步计数，保存后按变更提示', async () => {
    signIn(admin)
    const members: TeamMember[] = [lin]
    team(members)
    // 服务端保存后的授权，由测试在提交前给出。
    let saved = lin
    const put = vi.spyOn(api, 'PUT').mockImplementation(() => {
      members[0] = saved
      return Promise.resolve(response(saved))
    })
    const view = mount(SettingsTeamView)
    await flushPromises()
    await view.get('[aria-label="为 林岚 添加授权"]').trigger('click')
    await flushPromises()
    const dialog = view.get('dialog')
    expect(dialog.text()).toContain('添加授权')
    expect(dialog.get('.grant-count').text()).toBe('已选 2 / 2 项')
    expect(dialog.get('.grant-scroll').text()).toContain('局域网及外网 · 1 人可访问')
    expect(dialog.get('.grant-scroll').text()).toContain('仅局域网 · 1 人可访问')
    expect(dialog.text()).toContain('全部取消则移出团队')
    // 勾选框与全选按钮都不提交表单
    expect(put).not.toHaveBeenCalled()
    await dialog.findAll('.grant-card input')[1]!.setValue(false)
    expect(dialog.get('.grant-count').text()).toBe('已选 1 / 2 项')
    await button(dialog, '取消全选').trigger('click')
    expect(dialog.get('.grant-count').text()).toBe('已选 0 / 2 项')
    await button(dialog, '全选').trigger('click')
    expect(dialog.get('.grant-count').text()).toBe('已选 2 / 2 项')
    await dialog.findAll('.grant-card input')[1]!.setValue(false)

    saved = { ...lin, projects: ['client'] }
    await dialog.get('form').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenCalledWith(
      '/api/team/members/{uid}/projects',
      expect.objectContaining({
        params: { path: { uid: lin.id } },
        body: { projects: ['client'] },
      }),
    )
    expect(view.find('dialog').exists()).toBe(false)
    expect(toast()).toBe('已更新 林岚 的可访问项目：客户端。')

    await view.get('[aria-label="为 林岚 添加授权"]').trigger('click')
    await flushPromises()
    const again = view.get('dialog')
    expect(again.get('.grant-count').text()).toBe('已选 1 / 2 项')
    await button(again, '取消全选').trigger('click')
    await again.get('form').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith(
      '/api/team/members/{uid}/projects',
      expect.objectContaining({ body: { projects: [] } }),
    )
    expect(toast()).toBe('已取消 林岚 的全部项目授权。')
  })

  it('复制邀请码一步写入剪贴板，不先展开显示', async () => {
    signIn(admin)
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    const get = team([lin])
    const view = mount(SettingsTeamView)
    await flushPromises()
    get.mockResolvedValueOnce(response({ code: 'invite-6' }))
    await view.get('[aria-label="复制 林岚 的邀请码"]').trigger('click')
    await flushPromises()
    expect(get).toHaveBeenLastCalledWith(
      '/api/team/members/{uid}/code',
      expect.objectContaining({ params: { path: { uid: lin.id } } }),
    )
    expect(writeText).toHaveBeenCalledExactlyOnceWith('invite-6')
    expect(toast()).toBe('已复制 林岚 的邀请码。')
    expect(view.find('input[readonly]').exists()).toBe(false)

    vi.stubGlobal('navigator', {})
    get.mockResolvedValueOnce(response({ code: 'invite-6' }))
    await view.get('[aria-label="复制 林岚 的邀请码"]').trigger('click')
    await flushPromises()
    expect(toast()).toBe('无法访问剪贴板，请在该成员下方手动复制邀请码。')
    expect(toast()).not.toContain('invite-6')
    expect(view.get<HTMLInputElement>('input[readonly]').element.value).toBe('invite-6')
    await view.get('.manual-copy button').trigger('click')
    expect(view.find('input[readonly]').exists()).toBe(false)

    get.mockResolvedValueOnce(response({ code: '' }))
    await view.get('[aria-label="复制 林岚 的邀请码"]').trigger('click')
    await flushPromises()
    expect(toast()).toBe('林岚 的邀请码需重置后才能复制。')
  })

  it('重置邀请码与移除成员都要先确认', async () => {
    signIn(admin)
    team([lin])
    const post = vi.spyOn(api, 'POST').mockResolvedValue(response({ code: 'fresh' }))
    const remove = vi.spyOn(api, 'DELETE').mockResolvedValue(response(null))
    const view = mount(SettingsTeamView)
    await flushPromises()

    await view.get('[aria-label="重置 林岚 的邀请码"]').trigger('click')
    await flushPromises()
    const reset = view.get('dialog')
    expect(reset.text()).toContain('旧邀请码立即失效')
    expect(post).not.toHaveBeenCalled()
    await reset.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledExactlyOnceWith(
      '/api/team/members/{uid}/code',
      expect.objectContaining({ params: { path: { uid: lin.id } } }),
    )
    expect(toast()).toBe('已为 林岚 重置邀请码，旧码立即失效。')
    expect(view.find('dialog').exists()).toBe(false)
    expect(view.find('[aria-label="移除 林岚"]').exists()).toBe(true)

    await view.get('[aria-label="移除 林岚"]').trigger('click')
    await flushPromises()
    const confirm = view.get('dialog')
    expect(confirm.text()).toContain('对方将无法再访问任何项目；历史记录保留')
    expect(remove).not.toHaveBeenCalled()
    await confirm.get('form').trigger('submit')
    await flushPromises()
    expect(remove).toHaveBeenCalledExactlyOnceWith(
      '/api/team/members/{uid}',
      expect.objectContaining({ params: { path: { uid: lin.id } } }),
    )
    expect(toast()).toBe('已移除 林岚。')
  })
})

describe('添加团队成员', () => {
  it('姓名和至少一个项目必填，生成后原地换成结果卡并可复制邀请信息', async () => {
    signIn(admin)
    team([])
    const post = vi
      .spyOn(api, 'POST')
      .mockResolvedValue(response({ code: 'team-code', access_sync: 'synced' }))
    const view = mount(SettingsTeamView)
    await flushPromises()
    await view.get('.empty-state button').trigger('click')
    await flushPromises()
    const drawer = view.get('dialog.team-drawer')
    expect(drawer.text()).toContain('可访问项目')
    const name = drawer.get('input[maxlength="64"]')
    const email = drawer.get('input[type=email]')
    const submit = () => drawer.get('form').trigger('submit')

    await submit()
    expect(drawer.get('[role=alert]').text()).toBe('请输入成员姓名（最多 64 字符）。')
    await name.setValue('王琳')
    await submit()
    expect(drawer.get('[role=alert]').text()).toBe('请至少选择一个可访问的项目。')
    await drawer.findAll('.grant-card input')[0]!.setValue(true)
    await email.setValue('not-an-email')
    await submit()
    expect(drawer.get('[role=alert]').text()).toBe('请输入有效邮箱地址。')
    expect(post).not.toHaveBeenCalled()

    await email.setValue('wanglin@example.org')
    await submit()
    await flushPromises()
    expect(post).toHaveBeenCalledExactlyOnceWith(
      '/api/team/members',
      expect.objectContaining({
        body: { name: '王琳', email: 'wanglin@example.org', projects: ['client'] },
      }),
    )
    expect(drawer.get('strong').text()).toBe('邀请码已生成')
    expect(drawer.text()).toContain('发给 王琳，可访问项目：客户端。')
    expect(drawer.text()).toContain('已确认邮箱在外网白名单中')
    expect(drawer.get('input[readonly]').element).toHaveProperty('value', 'team-code')
    expect(toast()).toBe('已邀请 王琳，邀请码已生成。')

    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    await button(drawer, '复制邀请信息').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledExactlyOnceWith(
      'BugPilot 邀请\n成员：王琳\n可访问项目：客户端\n邀请码：team-code',
    )
    expect(toast()).toBe('已复制邀请信息。')
    await button(drawer, '完成').trigger('click')
    expect(view.find('dialog').exists()).toBe(false)
  })

  it('未填邮箱只限局域网登录；Esc 关闭抽屉；服务端拒绝时留在表单并提示原因', async () => {
    signIn(admin)
    team([lin])
    const post = vi
      .spyOn(api, 'POST')
      .mockResolvedValue({ response: new Response(), data: { code: 'lan-only' } })
    const view = mount(SettingsTeamView)
    await flushPromises()
    await view.get('.team-toolbar .button-primary').trigger('click')
    await flushPromises()
    const drawer = view.get('dialog.team-drawer')
    await drawer.get('input[maxlength="64"]').setValue('周琪')
    await drawer.findAll('.grant-card input')[1]!.setValue(true)
    await drawer.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenLastCalledWith(
      '/api/team/members',
      expect.objectContaining({ body: { name: '周琪', email: '', projects: ['server'] } }),
    )
    expect(drawer.text()).toContain('可访问项目：服务端')
    expect(drawer.text()).toContain('未填邮箱：仅限局域网登录。')
    await drawer.trigger('cancel')
    expect(view.find('dialog').exists()).toBe(false)

    await view.get('.team-toolbar .button-primary').trigger('click')
    await flushPromises()
    const retry = view.get('dialog.team-drawer')
    await retry.get('input[maxlength="64"]').setValue('林岚')
    await retry.findAll('.grant-card input')[0]!.setValue(true)
    vi.spyOn(api, 'POST').mockResolvedValue({
      response: new Response(null, { status: 409 }),
      error: { detail: '该邮箱已是团队成员，请用「添加授权」分配项目' },
    })
    await retry.get('form').trigger('submit')
    await flushPromises()
    expect(retry.get('[role=alert]').text()).toBe('该邮箱已是团队成员，请用「添加授权」分配项目')
    expect(retry.get('input[maxlength="64"]').element).toHaveProperty('value', '林岚')
  })
})
