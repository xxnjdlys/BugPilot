import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import type { BuildPreview } from '../src/api'
import IssueWechatPreview from '../src/components/IssueWechatPreview.vue'

const qrUrl = '/api/projects/P0002/bugs/38/previews/101/qr'
const generatedAt = '2026-12-20T14:32:00+08:00'
const commit = 'a7c91f2c9d41b6e0f3a5d7c9b1e3f5a7c9d1b3e5'
// 只登记微信的项目把 platforms 里的微信条目交给这张卡，提交取自问题的修复提交。
const ready: BuildPreview = {
  platform: 'wechat',
  enabled: true,
  status: 'ready',
  run_id: 101,
  error: '',
  wechat: {
    target: 'test',
    targets: ['test', 'prod'],
    origin: 'auto',
    appid: 'wx7d39a2c6b0845e1f',
    robot: 30,
    qr_url: qrUrl,
    qr_generated_at: generatedAt,
    qr_count: 1,
    can_refresh: true,
    placeholder: false,
  },
}
const active: BuildPreview = {
  ...ready,
  status: 'queued',
  wechat: { ...ready.wechat, qr_url: '', qr_generated_at: '', qr_count: 0 },
}

function mountPreview(platform: BuildPreview = ready, admin = false, shortCommit = commit) {
  return mount(IssueWechatPreview, {
    props: { number: 38, platform, commit: shortCommit, admin },
  })
}

describe('微信小程序预览', () => {
  it('就绪后二维码在版本信息之前，供项目成员查看和保存', async () => {
    const view = mountPreview()
    const image = view.get('figure img')
    const src = `${qrUrl}?t=${encodeURIComponent(generatedAt)}`
    expect(image.attributes('src')).toBe(src)
    expect(view.get('figure a[download]').attributes('href')).toBe(src)
    expect(view.get('figure a[download]').attributes('download')).toBe('微信预览-101.png')
    expect(view.get('figure figcaption').text()).toBe('用微信扫一扫')
    expect(view.find('[aria-current="step"]').exists()).toBe(false)
    expect(view.text()).toContain('测试构建')
    expect(view.text()).toContain('wx7d39a2c6b0845e1f')
    expect(view.text()).toContain('CI 机器人')
    expect(view.text()).toContain('#30')
    expect(view.text()).toContain('在微信备注中核对')
    expect(view.text()).toContain('问题 #38')
    expect(view.text()).toContain('运行 #101')
    expect(view.text()).toContain('提交 a7c91f2')
    expect(view.text()).toContain('二维码有效期以微信为准')
    expect(view.text()).toContain('过期或被覆盖导致扫码失败时可重新出码')
    expect(view.find('[data-od-id="wechat-placeholder"]').exists()).toBe(false)
    const modal = view.get<HTMLDialogElement>('dialog')
    const open = vi.fn()
    Object.defineProperty(modal.element, 'showModal', { value: open })
    await view.get('figure button').trigger('click')
    expect(open).toHaveBeenCalledOnce()
    view.unmount()
  })

  it('刷码时保留旧图，成功后更新地址而不改变运行编号', async () => {
    const view = mountPreview()
    const original = view.get('figure img').attributes('src')
    await view.setProps({
      platform: { ...ready, wechat: { ...ready.wechat, qr_refreshing: true } },
    })
    expect(view.text()).toContain('本轮复测版本不变')
    expect(view.get('figure img').attributes('src')).toBe(original)
    await view.setProps({
      platform: { ...ready, wechat: { ...ready.wechat, qr_error: '产物校验未通过' } },
    })
    expect(view.get('[role="alert"]').text()).toBe('产物校验未通过，旧二维码仍保留。')
    expect(view.get('figure img').attributes('src')).toBe(original)
    await view.setProps({
      platform: {
        ...ready,
        wechat: { ...ready.wechat, qr_generated_at: '2026-12-20T14:39:00+08:00', qr_count: 2 },
      },
    })
    expect(view.get('figure img').attributes('src')).not.toBe(original)
    expect(view.text()).toContain('微信预览 #101')
    view.unmount()
  })

  it('正式构建警示对所有能看码的成员可见，提报人看不到刷码入口文案', async () => {
    const view = mountPreview()
    await view.setProps({
      platform: {
        ...ready,
        wechat: { ...ready.wechat, target: 'prod', can_refresh: false },
      },
    })
    expect(view.text()).toContain('正式构建')
    expect(view.text()).toContain('可能操作正式服务端数据')
    expect(view.find('figure img').exists()).toBe(true)
    expect(view.text()).not.toContain('重新出码')
    view.unmount()
  })

  it('拒绝外站地址，图片加载失败显示恢复提示且可用新码恢复', async () => {
    const view = mountPreview()
    await view.setProps({
      platform: { ...ready, wechat: { ...ready.wechat, qr_url: 'https://example.net/qr' } },
    })
    expect(view.find('figure').exists()).toBe(false)
    expect(view.text()).toContain('请刷新问题详情')
    await view.setProps({ platform: ready })
    await view.get('figure img').trigger('error')
    expect(view.find('figure').exists()).toBe(false)
    await view.setProps({
      platform: {
        ...ready,
        wechat: { ...ready.wechat, qr_generated_at: '2026-12-20T14:40:00+08:00' },
      },
    })
    expect(view.find('figure img').exists()).toBe(true)
    view.unmount()
  })

  it('仅进行中显示阶段条；排队状态不显示错误提示', async () => {
    const view = mountPreview(active, true)
    expect(view.get('[aria-current="step"]').text()).toBe('排队')
    expect(view.text()).toContain('等待执行器开始构建')
    expect(view.text()).toContain('自动出码')
    expect(view.text()).toContain('运行 #101')
    expect(view.find('[role="alert"]').exists()).toBe(false)
    for (const [status, text] of [
      ['building', '构建'],
      ['uploading', '出码'],
    ] as const) {
      await view.setProps({
        platform: { ...active, status, wechat: { ...active.wechat, origin: 'manual' } },
      })
      expect(view.get('[aria-current="step"]').text()).toBe(text)
      expect(view.text()).toContain('管理员手动')
      expect(view.find('figure').exists()).toBe(false)
    }
    await view.setProps({ platform: ready })
    expect(view.find('[aria-current="step"]').exists()).toBe(false)
    await view.setProps({ platform: { ...active, status: 'stopped' } })
    expect(view.find('figure').exists()).toBe(false)
    expect(view.text()).toContain('本轮二维码不再提供')
    view.unmount()
  })

  it('失败原因可见，终端日志命令仅提示管理员', async () => {
    const view = mountPreview({ ...active, status: 'failed', error: '微信侧 IP 白名单拦截' })
    expect(view.get('[role="alert"]').text()).toContain('微信侧 IP 白名单拦截')
    expect(view.find('figure').exists()).toBe(false)
    expect(view.text()).not.toContain('bugpilot log')
    await view.setProps({ admin: true })
    expect(view.text()).toContain('bugpilot log 101')
    view.unmount()
  })

  it('未生成时提示可由管理员生成或改用发布复测', () => {
    const view = mountPreview({ ...active, status: 'idle', run_id: null }, false, '')
    expect(view.text()).toContain('尚未生成二维码')
    expect(view.text()).toContain('「发布复测」')
    expect(view.get('[role="status"]').text()).toContain('未生成')
    view.unmount()
  })

  it('占位出码对全体成员一眼可辨：图注与提示都写明未上传微信、不可扫码', async () => {
    const placeholder = { ...ready.wechat, placeholder: true }
    const view = mountPreview({ ...ready, wechat: placeholder })
    const notice = view.get('[data-od-id="wechat-placeholder"]')
    expect(notice.text()).toContain('占位二维码：未上传微信，不可扫码')
    expect(view.get('figure figcaption').text()).toBe('占位二维码，不可扫码')
    expect(view.get('figure img').attributes('alt')).toBe('占位二维码：未上传微信，不可扫码')
    expect(view.text()).toContain('占位图片仅用于验证流程')
    expect(view.text()).not.toContain('重新出码')
    expect(view.text()).not.toContain('用微信扫一扫')
    await view.setProps({
      platform: { ...active, wechat: { ...placeholder, qr_url: '' } },
    })
    expect(view.get('[data-od-id="wechat-placeholder"]').text()).toContain('不可扫码')
    await view.setProps({
      platform: { ...active, status: 'uploading', wechat: { ...placeholder, qr_url: '' } },
    })
    expect(view.text()).toContain('正在生成占位二维码，不上传微信')
    await view.setProps({
      platform: { ...active, status: 'stopped', wechat: { ...placeholder, qr_url: '' } },
    })
    expect(view.text()).not.toContain('无法撤回')
    view.unmount()
  })

  it('项目停用后已就绪预览仍展示二维码，并说明不能重新生成或刷码', () => {
    const view = mountPreview({
      ...ready,
      enabled: false,
      wechat: { ...ready.wechat, can_refresh: false },
    })
    expect(view.get('[data-od-id="wechat-disabled"]').text()).toContain('项目已停用微信预览')
    expect(view.text()).toContain('仍可查看、停止、关闭或打回')
    expect(view.find('figure img').exists()).toBe(true)
    expect(view.text()).not.toContain('重新出码')
    view.unmount()
  })
})
