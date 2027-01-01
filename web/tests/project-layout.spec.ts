import { RouterLinkStub, flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { routeLocationKey } from 'vue-router'
import { api } from '../src/api'
import type { Project } from '../src/api'
import { useWorkspace } from '../src/stores/workspace'
import ProjectLayout from '../src/views/ProjectLayout.vue'
import { admin, project, reporter } from './fixtures'

const reason = 'sample-web: 没有识别到可直接执行的 JavaScript 验证脚本'

function mountLayout(
  current: Project,
  user = admin,
  route: { name: string; path: string } = { name: 'project', path: `/p/${current.id}` },
) {
  setActivePinia(createPinia())
  useWorkspace().user = user
  vi.spyOn(api, 'GET').mockResolvedValue({ response: new Response(), data: current })
  return mount(ProjectLayout, {
    props: { pid: current.id },
    global: {
      provide: { [routeLocationKey]: route },
      stubs: { RouterLink: RouterLinkStub, RouterView: true, ManualRunButton: true },
    },
  })
}

afterEach(() => vi.restoreAllMocks())

describe('项目页提示', () => {
  it('项目预览紧随问题列表，保留管理员立即请求修复入口', async () => {
    const view = mountLayout(project)
    await flushPromises()
    expect(
      view
        .findAllComponents(RouterLinkStub)
        .filter((link) => link.element.closest('.project-tabs'))
        .map((link) => link.props('to')),
    ).toEqual(
      ['project', 'project-preview', 'project-runs', 'settings'].map((name) => ({
        name,
        params: { pid: project.id },
      })),
    )
    expect(view.find('manual-run-button-stub').exists()).toBe(true)
    view.unmount()
  })
  it('由 Agent 自行验证的项目显示普通提示和原因，不再是暂停警告', async () => {
    const view = mountLayout({ ...project, unverified: [reason] })
    await flushPromises()
    expect(view.text()).toContain('自动修复由 Agent 执行')
    expect(view.text()).toContain('此项目的修复由 Agent 自行验证')
    expect(view.text()).toContain(reason)
    expect(view.text()).not.toContain('自动修复暂不可用')
    expect(view.get('.project-notice').classes()).not.toContain('notice-warn')
    view.unmount()
  })

  it('有阻塞项的项目仍显示暂停警告，管理员可见本机恢复命令，成员不可见', async () => {
    const blocked = mountLayout({
      ...project,
      enabled: false,
      blockers: ['没有带提交的本地基线分支'],
    })
    await flushPromises()
    expect(blocked.text()).toContain('自动修复暂不可用')
    expect(blocked.get('.project-notice').classes()).toContain('notice-warn')
    expect(blocked.get('.project-notice code').text()).toBe(
      `bugpilot resume --project ${project.id}`,
    )
    blocked.unmount()
    const memberBlocked = mountLayout(
      {
        ...project,
        enabled: false,
        blockers: ['自动修复需管理员检查'],
      },
      reporter,
    )
    await flushPromises()
    expect(memberBlocked.text()).toContain('自动修复需管理员检查')
    expect(memberBlocked.find('.project-notice code').exists()).toBe(false)
    memberBlocked.unmount()
    const verified = mountLayout({ ...project, unverified: [] })
    await flushPromises()
    expect(verified.text()).toContain('自动修复已启用')
    expect(verified.find('.project-notice').exists()).toBe(false)
    verified.unmount()
  })

  it('默认 Agent 仓库未列原因时仍显示 Agent 提示而不显示旧警告', async () => {
    const agent = mountLayout({
      ...project,
      unverified: [],
      repos: [
        {
          path: '/work/client',
          name: 'client',
          stack: 'python',
          branch: 'main',
          checks: [],
          blockers: [],
          managers: [],
          guides: [],
          verify: 'agent',
          unverified: [],
        },
      ],
    })
    await flushPromises()
    expect(agent.text()).toContain('自动修复由 Agent 执行')
    expect(agent.text()).toContain('此项目的修复由 Agent 自行验证')
    expect(agent.find('.project-notice').exists()).toBe(true)
    expect(agent.get('.project-notice').classes()).not.toContain('notice-warn')
    expect(agent.findAll('.project-notice li')).toHaveLength(0)
    agent.unmount()
  })

  it('项目名与只读属性归入左侧，右侧仅保留操作按钮', async () => {
    const view = mountLayout({ ...project, access: 'both', unverified: [reason] })
    await flushPromises()
    expect(view.get('.project-identity h1').text()).toBe(project.name)
    expect(view.find('.project-identity .section-caption').exists()).toBe(false)
    const metaTexts = view
      .findAll('.project-identity .project-meta-item > span:last-child')
      .map((node) => node.text())
    expect(metaTexts).toEqual(['局域网及外网', '自动修复由 Agent 执行'])
    expect(view.find('.project-identity .project-meta-item.is-agent .meta-lamp').exists()).toBe(
      true,
    )
    expect(view.find('.project-header .badge').exists()).toBe(false)
    expect(view.find('.header-actions manual-run-button-stub').exists()).toBe(true)
    expect(
      view
        .findAllComponents(RouterLinkStub)
        .some(
          (link) => link.element.closest('.header-actions') && link.text().includes('提交问题'),
        ),
    ).toBe(true)
    view.unmount()

    const paused = mountLayout({ ...project, enabled: false })
    await flushPromises()
    expect(
      paused
        .findAll('.project-identity .project-meta-item > span:last-child')
        .map((node) => node.text()),
    ).toEqual(['仅局域网', '自动修复已暂停'])
    expect(paused.find('.project-identity .project-meta-item.is-paused .meta-lamp').exists()).toBe(
      true,
    )
    paused.unmount()
  })

  it('在提交问题子路由区分问题列表父态，并隐藏普通成员的空操作槽', async () => {
    const reportRoute = { name: 'report', path: `/p/${project.id}/new` }
    const memberView = mountLayout(project, reporter, reportRoute)
    await flushPromises()
    expect(memberView.find('.header-actions').exists()).toBe(false)
    const issuesTab = memberView
      .findAllComponents(RouterLinkStub)
      .find((link) => link.element.closest('.project-tabs') && link.text().trim() === '问题列表')
    expect(issuesTab?.classes()).toContain('is-subroute')
    expect(issuesTab?.classes()).not.toContain('is-active')
    memberView.unmount()

    const adminView = mountLayout(project, admin, reportRoute)
    await flushPromises()
    expect(adminView.find('.header-actions').exists()).toBe(true)
    expect(adminView.find('.header-actions manual-run-button-stub').exists()).toBe(true)
    expect(
      adminView
        .findAllComponents(RouterLinkStub)
        .some((link) => link.element.closest('.header-actions')),
    ).toBe(false)
    adminView.unmount()
  })
})
