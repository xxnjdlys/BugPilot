import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import IssuePreview from '../src/components/IssuePreview.vue'
import { preview } from './fixtures'

describe('隔离预览信息', () => {
  it('显示预览链接、当前用户邀请码和待验收提交', () => {
    const view = mount(IssuePreview, { props: { preview } })
    const link = view.get('a[href]')
    expect(link.attributes('href')).toBe(preview.url)
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toContain('noopener')
    expect(view.text()).toContain('preview-only-code')
    expect(view.text()).toContain('1234567890ab')
    expect(view.text()).toContain('本地 develop')
    expect(view.text()).toContain('预览内的操作不影响正式数据')
  })

  it('构建中没有链接，失败原因直接可见', async () => {
    const view = mount(IssuePreview, { props: { preview: { ...preview, status: 'starting' } } })
    expect(view.find('a[href]').exists()).toBe(false)
    expect(view.text()).toContain('正在构建并启动局域网 HTTPS 预览')
    await view.setProps({ preview: { ...preview, status: 'failed', error: '构建失败' } })
    expect(view.get('[role=alert]').text()).toContain('构建失败')
  })
})
