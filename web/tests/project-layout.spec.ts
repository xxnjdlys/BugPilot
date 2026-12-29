import { RouterLinkStub, flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { routeLocationKey } from 'vue-router'
import { api } from '../src/api'
import type { Project } from '../src/api'
import { useWorkspace } from '../src/stores/workspace'
import ProjectLayout from '../src/views/ProjectLayout.vue'
import { admin, project, reporter } from './fixtures'

const reason = 'arthur.me: 没有识别到可直接执行的 JavaScript 验证脚本'

function mountLayout(current: Project, user = admin) {
  setActivePinia(createPinia())
  useWorkspace().user = user
  vi.spyOn(api, 'GET').mockResolvedValue({ response: new Response(), data: current })
  return mount(ProjectLayout, {
    props: { pid: current.id },
    global: {
      provide: { [routeLocationKey]: { name: 'project', path: `/p/${current.id}` } },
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
})
