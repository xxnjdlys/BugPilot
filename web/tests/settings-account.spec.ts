import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../src/api'
import type { User } from '../src/api'
import { useWorkspace } from '../src/stores/workspace'
import SettingsAccountView from '../src/views/SettingsAccountView.vue'
import { admin, reporter } from './fixtures'

enableAutoUnmount(afterEach)
afterEach(() => {
  vi.restoreAllMocks()
})

function response<T>(data: T) {
  return { data, response: new Response() }
}

function signIn(user: User) {
  setActivePinia(createPinia())
  const workspace = useWorkspace()
  workspace.user = { ...user }
  return workspace
}

const toast = () => document.body.querySelector('.toast-region .toast')?.textContent

describe('设置中心 › 个人账号别名', () => {
  it('管理员可以修改个人别名，头像首字母与状态同步更新', async () => {
    const workspace = signIn(admin)
    vi.spyOn(api, 'GET').mockResolvedValue(response(null))
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue(response({ ...admin, name: 'Tester' }))

    const view = mount(SettingsAccountView, {
      global: { stubs: { AgentPluginCard: true } },
    })

    expect(view.get('.profile-avatar').text()).toBe('管')
    await view.get('.name-edit-btn').trigger('click')
    const input = view.get('input[aria-label="个人别名"]')
    expect((input.element as HTMLInputElement).value).toBe('管理员')

    await input.setValue('  Tester  ')
    await view.get('form.name-form').trigger('submit')
    await flushPromises()

    expect(patch).toHaveBeenCalledExactlyOnceWith(
      '/api/me',
      expect.objectContaining({ body: { name: 'Tester' } }),
    )
    expect(workspace.user?.name).toBe('Tester')
    expect(view.get('.profile-avatar').text()).toBe('T')
    expect(view.find('form.name-form').exists()).toBe(false)
    expect(toast()).toBe('个人别名已更新。')
  })

  it('受邀成员同样可修改别名，空白会被拦截，未改动直接退出编辑', async () => {
    const workspace = signIn(reporter)
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue(response({ ...reporter, name: '阿林' }))

    const view = mount(SettingsAccountView, {
      global: { stubs: { AgentPluginCard: true } },
    })

    await view.get('.name-edit-btn').trigger('click')
    await view.get('input[aria-label="个人别名"]').setValue('   ')
    await view.get('form.name-form').trigger('submit')
    expect(view.get('[role="alert"]').text()).toBe('请输入别名（1–64 个字符）。')
    expect(patch).not.toHaveBeenCalled()

    await view.get('input[aria-label="个人别名"]').setValue(reporter.name)
    await view.get('form.name-form').trigger('submit')
    expect(patch).not.toHaveBeenCalled()
    expect(view.find('form.name-form').exists()).toBe(false)

    await view.get('.name-edit-btn').trigger('click')
    await view.get('input[aria-label="个人别名"]').setValue('阿林')
    await view.get('form.name-form').trigger('submit')
    await flushPromises()
    expect(workspace.user?.name).toBe('阿林')
  })
})
