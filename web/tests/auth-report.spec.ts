import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import ReportForm from '../src/components/ReportForm.vue'
import LoginView from '../src/views/LoginView.vue'

describe('邀请码登录', () => {
  it('仅首次本机安装展示管理员创建指引，普通登录保留成员指引', async () => {
    const view = mount(LoginView, { props: { pending: false, error: '', firstRun: true } })
    expect(view.get('code').text()).toBe('"$HOME/.local/bin/bugpilot" admin-code')
    expect(view.text()).not.toContain('请联系项目管理员')
    await view.setProps({ firstRun: false })
    expect(view.text()).not.toContain('admin-code')
    expect(view.text()).toContain('请联系项目管理员')
    view.unmount()
  })

  it('拒绝空白邀请码，提交时清除首尾空格', async () => {
    const view = mount(LoginView, { props: { pending: false, error: '' } })
    await view.get('input').setValue('   ')
    await view.get('form').trigger('submit')
    expect(view.get('[role=alert]').text()).toContain('有效的邀请码')
    expect(view.emitted('login')).toBeUndefined()
    await view.get('input').setValue('  abc-24  ')
    await view.get('form').trigger('submit')
    expect(view.emitted('login')).toEqual([['abc-24']])
    view.unmount()
  })

  it('显示服务端错误且不清空重试内容，加载中不重复提交', async () => {
    const view = mount(LoginView, { props: { pending: false, error: '' } })
    await view.get('input').setValue('code-x')
    await view.setProps({ error: '邀请码无效' })
    expect(view.get('[role=alert]').text()).toBe('邀请码无效')
    expect(view.get('input').element.value).toBe('code-x')
    await view.setProps({ pending: true })
    await view.get('form').trigger('submit')
    expect(view.emitted('login')).toBeUndefined()
    view.unmount()
  })
})

describe('提报表单', () => {
  const props = { modelValue: [], pending: false, created: false, error: '', progress: '' }
  it('只要求描述，空白不提交，提交默认优先级', async () => {
    const view = mount(ReportForm, { props })
    await view.get('textarea[name=description]').setValue('   ')
    await view.get('form').trigger('submit')
    expect(view.emitted('submit')).toBeUndefined()
    expect(view.get('[role=alert]').text()).toContain('请填写问题描述')
    await view.get('textarea[name=description]').setValue(' 页面未刷新 ')
    await view.get('form').trigger('submit')
    expect(view.emitted('submit')?.[0]?.[0]).toMatchObject({
      description: '页面未刷新',
      priority: 2,
    })
    view.unmount()
  })

  it('截图重试不会重新创建问题', async () => {
    const view = mount(ReportForm, {
      props: {
        ...props,
        created: true,
        error: '截图失败',
        modelValue: [new File(['x'], 'x.png', { type: 'image/png' })],
      },
    })
    expect(view.get('button[type=submit]').text()).toBe('继续上传')
    await view.get('form').trigger('submit')
    expect(view.emitted('retry')).toHaveLength(1)
    expect(view.emitted('submit')).toBeUndefined()
    view.unmount()
  })
})
