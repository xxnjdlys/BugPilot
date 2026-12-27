import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ProjectLinks from '../src/components/ProjectLinks.vue'
import { api } from '../src/api'
import MemberManager from '../src/components/MemberManager.vue'
import { project } from './fixtures'

const dual = {
  ...project,
  access: 'both' as const,
  url: 'https://bugs.example.org/p/client',
  lan_url: 'https://192.168.1.8:8443/p/client',
}

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('分享与邀请', () => {
  it('局域网和外网地址独立显示、独立复制，切回局域网不展示外网', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    const view = mount(ProjectLinks, { props: { project: dual } })
    expect(view.findAll('a').map((a) => a.attributes('href'))).toEqual([dual.lan_url, dual.url])
    for (const [label, url] of [
      ['局域网', dual.lan_url],
      ['外网', dual.url],
    ]) {
      await view.get(`[aria-label="复制${label}链接"]`).trigger('click')
      await flushPromises()
      expect(writeText).toHaveBeenLastCalledWith(url)
      expect(view.get('[role=status]').text()).toContain(`已复制${label}链接`)
    }
    await view.setProps({ project })
    expect(view.findAll('a')).toHaveLength(1)
    expect(view.text()).not.toContain(dual.url)
    view.unmount()
  })

  it.each(['synced', 'failed', 'manual'] as const)(
    '邀请反馈 %s 并保留邀请码',
    async (access_sync) => {
      vi.spyOn(api, 'GET').mockResolvedValue({ response: new Response(), data: [] })
      vi.spyOn(api, 'POST').mockResolvedValue({
        response: new Response(),
        data: { code: 'fixture', access_sync },
      })
      const writeText = vi.fn().mockResolvedValue(undefined)
      vi.stubGlobal('navigator', { clipboard: { writeText } })
      const view = mount(MemberManager, { props: { project: dual } })
      await view.get('form input').setValue('测试成员')
      await view.get('input[type=email]').setValue('tester@example.org')
      await view.get('form').trigger('submit')
      await flushPromises()
      expect(view.get('.invite-code').text()).toContain(
        { synced: '已确认邮箱', failed: '同步失败', manual: '手动管理' }[access_sync],
      )
      await view.get('.invite-code .button-primary').trigger('click')
      expect(writeText).toHaveBeenCalledWith(
        `${dual.name}\n局域网链接：${dual.lan_url}\n外网链接：${dual.url}\n邀请码：fixture`,
      )
      if (access_sync === 'failed')
        expect(view.get('[role=alert]').text()).toContain('邀请码仍有效')
      view.unmount()
    },
  )
})
