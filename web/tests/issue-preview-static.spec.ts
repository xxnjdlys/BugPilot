import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import IssuePreview from '../src/components/IssuePreview.vue'
import { preview } from './fixtures'
import type { Preview } from '../src/api'

const staticPreview: Preview = {
  ...preview,
  kind: 'static',
  url: 'http://127.0.0.1:4173',
  login_code: 'static-should-not-show',
}

describe('静态预览信息', () => {
  it('只呈现本机地址与预览链接，不暴露邀请码和局域网提示', () => {
    const view = mount(IssuePreview, { props: { preview: staticPreview } })
    const link = view.get('a[href]')
    expect(link.attributes('href')).toBe(staticPreview.url)
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toContain('noopener')
    expect(view.text()).toContain('仅此 Mac，127.0.0.1')
    expect(view.text()).toContain('固定配方')
    expect(view.text()).toContain('静态预览')
    expect(view.text()).not.toContain('局域网')
    expect(view.text()).not.toContain('手机')
    expect(view.text()).not.toContain('邀请码')
    expect(view.text()).not.toContain('static-should-not-show')
    expect(view.find('.preview-code').exists()).toBe(false)
  })

  it('未启动时提示由管理员手动启动', () => {
    const view = mount(IssuePreview, { props: { preview: { ...staticPreview, status: 'idle' } } })
    expect(view.text()).toContain('不会自动启动')
    expect(view.text()).toContain('由管理员在“处理问题”中手动启动')
  })

  it('构建中不提示局域网 HTTPS，停止后不提示邀请码', async () => {
    const view = mount(IssuePreview, {
      props: { preview: { ...staticPreview, status: 'starting' } },
    })
    expect(view.text()).toContain('正在按固定配方构建静态预览')
    expect(view.text()).not.toContain('局域网')
    await view.setProps({ preview: { ...staticPreview, status: 'stopped' } })
    expect(view.text()).toContain('静态预览已停止')
    expect(view.text()).not.toContain('邀请码')
  })

  it('局域网 HTTPS 静态预览展示链接与手机扫码二维码', () => {
    const view = mount(IssuePreview, {
      props: {
        preview: {
          ...staticPreview,
          access: 'lan',
          url: 'https://192.168.1.10:19443',
          qr_url: '/api/projects/P0001/runs/12/preview/qr.png',
        },
        pid: 'P0001',
        admin: false,
      },
    })
    expect(view.text()).toContain('局域网 HTTPS')
    expect(view.get('a[href]').attributes('href')).toBe('https://192.168.1.10:19443')
    expect(view.get('img').attributes('src')).toBe('/api/projects/P0001/runs/12/preview/qr.png')
    expect(view.find('.preview-code').exists()).toBe(false)
  })
})
