import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../src/api'
import type { Project, Repo } from '../src/api'
import { useWorkspace } from '../src/stores/workspace'
import SettingsView from '../src/views/SettingsView.vue'
import { admin, project } from './fixtures'

const repo = (name: string): Repo => ({
  path: `/work/${name}`,
  name,
  stack: 'python',
  branch: 'develop',
  checks: [],
  blockers: [],
  managers: [],
  guides: [],
})
const entry = (
  id: string,
  name: string,
  access: Project['access'],
  blockers: string[] = [],
): Project => ({
  ...project,
  id,
  name,
  access,
  repos: [repo(name)],
  blockers,
  enabled: !blockers.length,
  url: `https://bugpilot.local:8443/p/${id}`,
})

function mountSettings(current: Project, ...others: Project[]) {
  setActivePinia(createPinia())
  const workspace = useWorkspace()
  workspace.user = admin
  workspace.projects = [current, ...others]
  vi.spyOn(api, 'GET')
    // 设置页先请求已登记仓库和主分支候选，子组件再请求成员列表。
    .mockResolvedValueOnce({
      response: new Response(),
      data: [current, ...others].flatMap((item) => item.repos),
    })
    .mockResolvedValueOnce({
      response: new Response(),
      data: { branches: ['develop', 'master'], default: 'develop' },
    })
    .mockResolvedValue({ response: new Response(), data: [] })
  return mount(SettingsView, { props: { project: current } })
}

afterEach(() => vi.restoreAllMocks())

describe('项目设置', () => {
  it('主分支候选来自 Git，未选择时显示自动解析结果，选择后只提交主分支', async () => {
    const current = entry('P0001', 'intersetllar_messenger', 'lan')
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: current,
    })
    const view = mountSettings(current)
    await flushPromises()
    const select = view.findAll('select')[1]
    const options = select?.findAll('option') ?? []
    expect(options.map((option) => option.attributes('value'))).toEqual(['', 'develop', 'master'])
    expect(options[0]?.text()).toBe('自动（develop）')
    expect(select?.element instanceof HTMLSelectElement && select.element.value).toBe('')
    await select?.setValue('master')
    expect(view.text()).toContain('修复从这条分支开始。满足合入条件后，修复会合入这条本地分支')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { main_branch: 'master' } }),
    )
    view.unmount()
  })

  it('已选择的主分支即使不在候选里也显示出来，改回自动时提交空串', async () => {
    const current: Project = {
      ...entry('P0002', 'legacy', 'lan'),
      main_branch: 'release',
      repos: [{ ...repo('legacy'), branch: 'release' }],
    }
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: current,
    })
    const view = mountSettings(current)
    await flushPromises()
    const select = view.findAll('select')[1]
    expect(select?.findAll('option').map((option) => option.attributes('value'))).toEqual([
      '',
      'release',
      'develop',
      'master',
    ])
    expect(select?.element instanceof HTMLSelectElement && select.element.value).toBe('release')
    expect(view.get('button[type=submit]').attributes('disabled')).toBeDefined()
    await select?.setValue('')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { main_branch: '' } }),
    )
    view.unmount()
  })

  it('新增关联逐项授权，范围改变后清空，并随保存传入路径和项目', async () => {
    const current = { ...entry('P0001', 'app', 'lan'), auto_merge: true }
    const patch = vi
      .spyOn(api, 'PATCH')
      .mockResolvedValue({ response: new Response(), data: current })
    const view = mountSettings(current, entry('P0002', 'api', 'lan'), entry('P0003', 'lib', 'lan'))
    await flushPromises()
    const picks = view.findAll('.repo-item input')
    await picks[1]?.setValue(true)
    expect(view.text()).toContain('保存后自动合入将关闭')
    const consent = () => view.findAll('.repo-consent input')
    await consent()[0]?.setValue(true)
    await view.get('form').trigger('submit')
    expect(patch).not.toHaveBeenCalled()
    await consent()[1]?.setValue(true)
    await picks[2]?.setValue(true)
    expect(consent().every((box) => !(box.element as HTMLInputElement).checked)).toBe(true)
    await picks[2]?.setValue(false)
    for (const box of consent()) await box.setValue(true)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({
        body: {
          repo_paths: ['/work/app', '/work/api'],
          model_data_paths: ['/work/api'],
          shared_repos: { '/work/api': ['P0002'] },
        },
      }),
    )
    view.unmount()
  })

  it('关联仓库不列出不能共享的其他项目仓库，可共享的标明来源项目', async () => {
    const current = entry('P0002', 'bugpilot', 'lan')
    const view = mountSettings(
      current,
      entry('P0001', 'intersetllar_messenger', 'both'),
      entry('P0003', 'api', 'lan'),
    )
    await flushPromises()
    let rows = view.findAll('.repo-item')
    expect(rows).toHaveLength(2)
    expect(view.text()).not.toContain('intersetllar_messenger')
    expect(rows[0]?.text()).not.toContain('来自项目')
    expect(rows[1]?.text()).toContain('来自项目 P0003 · api')
    await view.get('select').setValue('both')
    rows = view.findAll('.repo-item')
    expect(rows).toHaveLength(1)
    expect(rows[0]?.text()).toContain('bugpilot')
    view.unmount()
  })

  it('勾选共享仓库后切换外网会自动剔除不可共享选择，且发现新登记仓库时自动同步项目列表', async () => {
    const current = { ...entry('P0001', 'app', 'lan'), auto_merge: true }
    const sharedPeer = entry('P0002', 'api', 'lan')
    const freshCliProject = entry('P0003', 'cli-new', 'lan')
    setActivePinia(createPinia())
    const workspace = useWorkspace()
    workspace.user = admin
    workspace.projects = [current, sharedPeer]
    vi.spyOn(api, 'GET').mockImplementation((url) => {
      if (url === '/api/repos') {
        return Promise.resolve({
          response: new Response(),
          data: [current, sharedPeer, freshCliProject].flatMap((item) => item.repos),
        })
      }
      if (url === '/api/projects/{pid}/branches') {
        return Promise.resolve({
          response: new Response(),
          data: { branches: ['develop', 'master'], default: 'develop' },
        })
      }
      if (url === '/api/projects') {
        return Promise.resolve({
          response: new Response(),
          data: [current, sharedPeer, freshCliProject],
        })
      }
      return Promise.resolve({ response: new Response(), data: [] })
    })
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: { ...current, access: 'both' },
    })
    const view = mount(SettingsView, { props: { project: current } })
    await flushPromises()
    // 新通过 CLI 登记的 P0003 已自动同步并展示
    expect(view.text()).toContain('来自项目 P0003 · cli-new')
    const picks = view.findAll('.repo-item input')
    await picks[1]?.setValue(true)
    expect(view.findAll('.repo-consent input')).toHaveLength(2)
    // 切换为局域网及外网后，先前勾选的共享仓库自动剔除，可正常保存外网访问范围
    await view.get('select').setValue('both')
    expect(view.findAll('.repo-consent input')).toHaveLength(0)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { access: 'both' } }),
    )
    view.unmount()
  })

  it('有阻塞项时不能启用自动修复，保存访问范围时不带自动修复开关', async () => {
    const current = entry('P0002', 'bugpilot', 'lan', ['检测到 Python 依赖配置：requirements.txt'])
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: { ...current, access: 'both' },
    })
    const view = mountSettings(current)
    await flushPromises()
    const box = view.get('input[type=checkbox]').element
    expect(box instanceof HTMLInputElement && box.disabled).toBe(true)
    await view.get('select').setValue('both')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { access: 'both' } }),
    )
    view.unmount()
  })

  it('由 Agent 自行验证的项目可以启用，并显示原因而不是阻塞警告', async () => {
    const reason = 'package.json 的 lint 脚本不在安全验证命令清单中'
    const current: Project = {
      ...entry('P0002', 'sample-web', 'lan'),
      unverified: [`sample-web: ${reason}`],
      repos: [{ ...repo('sample-web'), verify: 'agent', unverified: [reason] }],
    }
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: current,
    })
    const view = mountSettings(current)
    await flushPromises()
    const box = view.get('input[type=checkbox]').element
    expect(box instanceof HTMLInputElement && box.disabled).toBe(false)
    expect(view.get('.notice').classes()).not.toContain('notice-warn')
    expect(view.text()).toContain('修复由 Agent 自行验证')
    expect(view.text()).toContain(reason)
    expect(view.text()).not.toContain('自动修复有阻塞项')
    await view.get('input[type=checkbox]').setValue(false)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { enabled: false } }),
    )
    view.unmount()
  })

  it('确认后自动合入默认关闭，开启后只提交该开关并说明合入目标', async () => {
    const current = entry('P0004', 'shop', 'lan')
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: { ...current, auto_merge: true },
    })
    const view = mountSettings(current)
    await flushPromises()
    const box = view
      .findAll('label.setting-toggle')
      .find((label) => label.text().includes('确认后自动合入本地基线'))
      ?.find('input[type=checkbox]')
    expect(box?.element instanceof HTMLInputElement && box.element.checked).toBe(false)
    expect(view.text()).toContain('确认后自动合入本地基线')
    expect(view.text()).toContain('合入本地 develop。管理员关闭时需另选合入。不推送、不部署')
    await box?.setValue(true)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { auto_merge: true } }),
    )
    view.unmount()
  })
})

it('微信预览的两个开关分别提交；占位模式与出码外发对管理员可见', async () => {
  const current: Project = {
    ...entry('P0001', 'mini', 'lan'),
    wechat: {
      configured: true,
      enabled: true,
      auto_preview: false,
      placeholder: true,
      test_script: 'build:mp-weixin:test',
      test_appid: 'wx7d39a2c6b0845e1f',
    },
  }
  const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
    response: new Response(),
    data: current,
  })
  const view = mountSettings(current)
  await flushPromises()
  expect(view.text()).toContain('占位二维码：未上传微信，不可扫码')
  expect(view.text()).toContain('退出占位模式前')
  expect(view.text()).toContain('修复后自动生成预览码')
  const toggles = view.findAll('.setting-toggle input')
  expect(toggles).toHaveLength(4)
  const switches = toggles.map((toggle) => toggle.element as HTMLInputElement)
  expect(switches.map((toggle) => toggle.checked)).toEqual([true, false, true, false])
  expect(switches[3]?.disabled).toBe(false)
  await toggles[3]?.setValue(true)
  await view.get('form').trigger('submit')
  await flushPromises()
  expect(patch).toHaveBeenCalledWith(
    '/api/projects/{pid}',
    expect.objectContaining({
      body: { wechat_auto_preview: true, wechat_expected_placeholder: true },
    }),
  )
  view.unmount()
  patch.mockRestore()
  const plain: Project = {
    ...current,
    auto_merge: false,
    wechat: { ...current.wechat, placeholder: false },
  }
  const outward = mountSettings(plain)
  await flushPromises()
  expect(outward.text()).toContain('发往微信')
  expect(outward.text()).toContain('可能经 COS')
  expect(outward.text()).not.toContain('占位二维码')
  outward.unmount()
  const bare = mountSettings(entry('P0003', 'api', 'lan'))
  await flushPromises()
  // 未登记的单仓项目不显示启用开关，改为紧凑折叠展示本机 CLI 登记指引。
  expect(bare.text()).not.toContain('启用微信预览')
  const guide = bare.get('[data-od-id="unconfigured-wechat"]')
  expect(guide.attributes('open')).toBeUndefined()
  expect(guide.text()).toContain('微信小程序预览')
  expect(guide.text()).toContain('尚未登记')
  expect(guide.text()).toContain('bugpilot wechat set --project P0003')
  bare.unmount()
})

it('停用微信预览后仍可单独撤销保留的自动出码授权', async () => {
  const current: Project = {
    ...entry('P0001', 'mini', 'lan'),
    wechat: { configured: true, enabled: false, auto_preview: true, placeholder: true },
  }
  const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
    response: new Response(),
    data: current,
  })
  const view = mountSettings(current)
  await flushPromises()
  const toggle = view.findAll('.setting-toggle input')[3]!
  expect(toggle.attributes('disabled')).toBeUndefined()
  await toggle.setValue(false)
  await view.get('form').trigger('submit')
  await flushPromises()
  expect(patch).toHaveBeenCalledWith(
    '/api/projects/{pid}',
    expect.objectContaining({ body: { wechat_auto_preview: false } }),
  )
})

describe('Android 安装包设置', () => {
  const androidInfo = {
    configured: true,
    enabled: true,
    auto_build: false,
    package_name: 'com.example.app',
    build_ready: true,
    single_repo: true,
    reasons: [],
  }
  const configured: Project = {
    ...entry('P0001', 'calendar', 'lan'),
    wechat: { configured: true, enabled: true, auto_preview: true },
    android: androidInfo,
  }
  const section = (view: ReturnType<typeof mountSettings>) =>
    view
      .findAll('.setting-section')
      .find((item) => item.find('h3').exists() && item.get('h3').text() === 'Android 安装包')

  it('登记后在微信一节下面显示，两个开关分别提交', async () => {
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: configured,
    })
    const view = mountSettings(configured)
    await flushPromises()
    const android = section(view)
    expect(android?.text()).toContain('启用 Android 预览')
    expect(android?.text()).toContain('修复后自动构建')
    expect(android?.text()).toContain(
      '从修复提交构建安装包，就绪后进入待复测。关闭后由管理员手动构建。',
    )
    expect(android?.text()).toContain('包名与签名证书只能在常驻 Mac 上用命令行登记。')
    // 已登记构建命令：没有「尚未登记」的说明与登记命令。
    expect(android?.text()).not.toContain('尚未登记构建命令')
    expect(android?.find('code').exists()).toBe(false)
    const titles = view.findAll('.setting-section h3').map((heading) => heading.text())
    expect(titles.indexOf('Android 安装包')).toBe(titles.indexOf('微信小程序预览') + 1)
    const toggles = android?.findAll('input[type=checkbox]') ?? []
    const switches = toggles.map((toggle) => toggle.element as HTMLInputElement)
    expect(switches.map((toggle) => toggle.checked)).toEqual([true, false])
    expect(switches[1]?.disabled).toBe(false)
    await toggles[1]?.setValue(true)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { android_auto_build: true } }),
    )
    view.unmount()
  })

  it('没登记 Android 时只显示折叠指引；停用时不能打开自动构建', async () => {
    const bare = mountSettings(entry('P0003', 'api', 'lan'))
    await flushPromises()
    expect(section(bare)).toBeUndefined()
    const guide = bare.get('[data-od-id="unconfigured-android"]')
    expect(guide.attributes('open')).toBeUndefined()
    expect(guide.text()).toContain('Android 安装包')
    expect(guide.text()).toContain('尚未登记')
    expect(guide.text()).toContain('bugpilot android set --project P0003')
    bare.unmount()
    const multi = mountSettings({
      ...entry('P0004', 'multi', 'lan'),
      repos: [repo('a'), repo('b')],
    })
    await flushPromises()
    expect(multi.find('[data-od-id="unconfigured-wechat"]').exists()).toBe(false)
    expect(multi.find('[data-od-id="unconfigured-android"]').exists()).toBe(false)
    multi.unmount()
    const off = mountSettings({ ...configured, android: { ...androidInfo, enabled: false } })
    await flushPromises()
    const switches = (section(off)?.findAll('input[type=checkbox]') ?? []).map(
      (toggle) => toggle.element as HTMLInputElement,
    )
    expect(switches.map((toggle) => toggle.disabled)).toEqual([false, true])
    off.unmount()
  })

  // 已登记包名与签名证书，但还没用命令行登记构建命令。
  const unbuilt: Project = {
    ...entry('P0007', 'sample', 'lan'),
    android: { ...androidInfo, build_ready: false },
  }
  const switchesOf = (view: ReturnType<typeof mountSettings>) =>
    (section(view)?.findAll('input[type=checkbox]') ?? []).map(
      (toggle) => toggle.element as HTMLInputElement,
    )

  it('没登记构建命令：说明只能附上传的安装包并给出登记命令，自动构建禁用，启用预览照常保存', async () => {
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: unbuilt,
    })
    const view = mountSettings(unbuilt)
    await flushPromises()
    const android = section(view)
    expect(android?.text()).toContain('启用 Android 预览')
    expect(android?.text()).toContain('尚未登记构建命令，目前只能在发布复测时附上上传的安装包。')
    // 登记命令示例采用交互向导短命令，只带本项目编号。
    expect(android?.get('code').text()).toBe('bugpilot android set --project P0007')
    expect(android?.text()).toContain(
      '没有构建命令就没有可自动构建的内容，登记构建命令后可以打开。',
    )
    const switches = switchesOf(view)
    expect(switches.map((toggle) => toggle.checked)).toEqual([true, false])
    expect(switches.map((toggle) => toggle.disabled)).toEqual([false, true])
    // 启用 Android 预览仍可修改并保存；禁用的自动构建不会进提交。
    await android?.findAll('input[type=checkbox]')[0]?.setValue(false)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledExactlyOnceWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { android_enabled: false } }),
    )
    view.unmount()
  })

  it('登记构建命令后：说明与登记命令消失，自动构建可以打开', async () => {
    const view = mountSettings(unbuilt)
    await flushPromises()
    expect(section(view)?.text()).toContain('尚未登记构建命令')
    await view.setProps({
      project: { ...unbuilt, android: { ...androidInfo, build_ready: true } },
    })
    expect(section(view)?.text()).not.toContain('尚未登记构建命令')
    expect(section(view)?.find('code').exists()).toBe(false)
    expect(switchesOf(view).map((toggle) => toggle.disabled)).toEqual([false, false])
    expect(view.get('button[type=submit]').attributes('disabled')).toBeDefined()
    view.unmount()
  })
})

it('存在阻塞项时显示本机 resume 恢复命令', async () => {
  const blocked: Project = {
    ...entry('P0003', 'softerday', 'lan'),
    enabled: false,
    blockers: ['Git worktree 失败：分支命名与已有本地分支冲突'],
  }
  const view = mountSettings(blocked)
  await flushPromises()
  const notice = view.get('.notice-warn')
  expect(notice.text()).toContain('自动修复有阻塞项')
  expect(notice.text()).toContain('Git worktree 失败：分支命名与已有本地分支冲突')
  expect(notice.get('code').text()).toBe('bugpilot resume --project P0003')
  view.unmount()
})

describe('按技术栈优先推荐未登记的构建预览端', () => {
  it('Flutter 项目优先突出展示 Android 与 iOS 推荐卡片及一站式 init 指引，微信小程序收纳到其他端预览', async () => {
    const flutterProject: Project = {
      ...entry('P0008', 'flutter_shop', 'lan'),
      repos: [{ ...repo('flutter_shop'), stack: 'flutter' }],
      recommended_previews: ['android', 'ios'],
    }
    const view = mountSettings(flutterProject)
    await flushPromises()

    const callout = view.get('[data-od-id="preview-init-callout"]')
    expect(callout.text()).toContain('bugpilot init')
    expect(callout.text()).toContain('一步完成多端绑定')

    const androidGuide = view.get('[data-od-id="unconfigured-android"]')
    const iosGuide = view.get('[data-od-id="unconfigured-ios"]')
    expect(androidGuide.classes()).toContain('is-recommended')
    expect(iosGuide.classes()).toContain('is-recommended')
    expect(androidGuide.text()).toContain('推荐')
    expect(iosGuide.text()).toContain('推荐')

    const otherFold = view.get('[data-od-id="other-unconfigured-previews"]')
    expect(otherFold.attributes('open')).toBeUndefined()
    expect(otherFold.get('summary').text()).toContain('其他端预览（微信小程序预览、网页静态预览）')
    expect(otherFold.find('[data-od-id="unconfigured-wechat"]').exists()).toBe(true)
    expect(otherFold.find('[data-od-id="unconfigured-static"]').exists()).toBe(true)
    expect(otherFold.find('[data-od-id="unconfigured-android"]').exists()).toBe(false)
    view.unmount()
  })

  it('纯静态站点优先推荐网页静态预览，登记后在项目设置中可切换启用与自动构建开关', async () => {
    const staticSite: Project = {
      ...entry('P0009', 'site', 'lan'),
      repos: [{ ...repo('site'), stack: 'static-html' }],
      recommended_previews: ['static'],
    }
    const view = mountSettings(staticSite)
    await flushPromises()
    const staticGuide = view.get('[data-od-id="unconfigured-static"]')
    expect(staticGuide.classes()).toContain('is-recommended')
    expect(staticGuide.text()).toContain('网页静态预览')
    expect(staticGuide.text()).toContain('bugpilot static-preview set --project P0009')
    view.unmount()

    const configured: Project = {
      ...staticSite,
      static_preview: {
        configured: true,
        enabled: true,
        auto_preview: false,
        mode: 'script',
        dir: '.',
        script: 'build.sh',
        dist: 'dist/sites',
        access: 'lan',
        spa: false,
        install_network: 'none',
        build_network: 'none',
        watch: [],
        single_repo: true,
        reasons: [],
      },
    }
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValue({
      response: new Response(),
      data: {
        ...configured,
        static_preview: { ...configured.static_preview!, auto_preview: true },
      },
    })
    const configuredView = mountSettings(configured)
    await flushPromises()
    const section = configuredView.get('[data-od-id="settings-static-preview"]')
    expect(section.text()).toContain('网页静态预览')
    expect(section.text()).toContain('build.sh')
    expect(section.text()).toContain('dist/sites')
    expect(section.text()).toContain('局域网 HTTPS')
    const toggles = section.findAll('input[type=checkbox]')
    expect(toggles).toHaveLength(2)
    await toggles[1]?.setValue(true)
    await configuredView.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { static_preview_auto_preview: true } }),
    )
    configuredView.unmount()
  })
})

describe('项目名称 / 别名设置', () => {
  it('管理员可以修改项目别名，留空保存时提交空串恢复默认目录名', async () => {
    const base: Project = {
      ...entry('P0009', 'very_long_project_folder_name', 'lan'),
      repos: [repo('very_long_project_folder_name')],
    }
    const patch = vi.spyOn(api, 'PATCH').mockResolvedValueOnce({
      response: new Response(),
      data: { ...base, name: '短别名' },
    })
    const view = mountSettings(base)
    await flushPromises()
    const input = view.get('input[type=text]')
    expect((input.element as HTMLInputElement).value).toBe('very_long_project_folder_name')
    await input.setValue('短别名')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { name: '短别名' } }),
    )
    await view.setProps({ project: { ...base, name: '短别名' } })
    patch.mockResolvedValueOnce({
      response: new Response(),
      data: base,
    })
    await input.setValue('')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenLastCalledWith(
      '/api/projects/{pid}',
      expect.objectContaining({ body: { name: '' } }),
    )
    view.unmount()
  })
})
