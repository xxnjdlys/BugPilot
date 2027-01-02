import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { RouterView } from 'vue-router'
import { api } from '../src/api'
import type { User } from '../src/api'
import { router } from '../src/router'
import { useWorkspace } from '../src/stores/workspace'
import SettingsGlobalNotifyView from '../src/views/SettingsGlobalNotifyView.vue'
import SettingsNotifyView from '../src/views/SettingsNotifyView.vue'
import { admin, reporter } from './fixtures'

enableAutoUnmount(afterEach)
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

function response<T>(data: T) {
  return { data, response: new Response() }
}

function signIn(user: User) {
  setActivePinia(createPinia())
  useWorkspace().user = user
}

// 直接挂 RouterView，设置中心里的分类视图才有正确的嵌套深度。
function mountSettings(path: string) {
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  return router.push(path).then(() => mount(RouterView, { global: { plugins: [router] } }))
}

describe('首次登录', () => {
  it('读取会话的首次安装提示，登录后清除', async () => {
    setActivePinia(createPinia())
    const workspace = useWorkspace()
    vi.spyOn(api, 'GET')
      .mockResolvedValueOnce({
        data: null,
        response: new Response(null, { headers: { 'X-BugPilot-First-Run': '1' } }),
      })
      .mockResolvedValue(response([]))
    vi.spyOn(api, 'POST').mockResolvedValue(response(admin))
    await workspace.restore()
    expect(workspace.firstRun).toBe(true)
    await workspace.login('fixture')
    expect(workspace.firstRun).toBe(false)
  })
})

describe('设置中心', () => {
  it('「设置」默认进入个人账号，管理员提前预取 Agents，分类各自有地址并可切换', async () => {
    signIn(admin)
    const agentsSettings = {
      active: 'pi/zai-coding-cn/glm-5.4',
      favorites: [],
      interval_minutes: 30,
      next_scan_at: '2026-12-17T08:30:00Z',
      options: [
        {
          id: 'pi/zai-coding-cn/glm-5.4',
          cli: 'Pi',
          provider: 'zai-coding-cn',
          model: 'glm-5.4',
          images: true,
          ready: true,
        },
      ],
    }
    const get = vi
      .spyOn(api, 'GET')
      .mockImplementation((path) =>
        Promise.resolve(response(path === '/api/agents' ? agentsSettings : null)),
      )
    const view = await mountSettings('/settings')
    expect(router.currentRoute.value.path).toBe('/settings/account')
    await vi.waitFor(() => expect(view.get('h2').text()).toBe('个人账号'))
    expect(view.get('h1').text()).toBe('设置')
    expect(view.get('.profile-list').text()).toContain(admin.name)
    expect(view.get('.profile-list').text()).toContain('管理员')
    // 管理员进入设置中心时后台静默预取最新 Agents 模型列表。
    expect(get).toHaveBeenCalledExactlyOnceWith(
      '/api/agents',
      expect.objectContaining({ params: { query: { refresh: 1 } } }),
    )

    // 切到 Agents 分类直接呈现预取结果，不再重复请求。
    await view.get('nav[aria-label="设置分类"] a[href="/settings/agents"]').trigger('click')
    await vi.waitFor(() => expect(view.get('h2').text()).toBe('Agent 设置'))
    expect(view.text()).toContain('zai-coding-cn · glm-5.4')
    expect(get).toHaveBeenCalledTimes(1)

    await view.get('nav[aria-label="设置分类"] a[href="/settings/global"]').trigger('click')
    await vi.waitFor(() => expect(view.get('h2').text()).toBe('企业微信通知全局设置'))
    expect(get).toHaveBeenLastCalledWith('/api/notify/status', expect.anything())
    expect(
      view.get('nav[aria-label="设置分类"] a[href="/settings/global"]').attributes('aria-current'),
    ).toBe('page')

    await view.get('nav[aria-label="设置分类"] a[href="/settings/notify"]').trigger('click')
    await vi.waitFor(() => expect(view.get('h2').text()).toBe('企业微信通知'))
    expect(get).toHaveBeenLastCalledWith('/api/me/wecom', expect.anything())
    expect(router.currentRoute.value.path).toBe('/settings/notify')
  })

  it('成员只有个人分类，不请求全局通知状态，并可查看局域网证书指引', async () => {
    signIn(reporter)
    const certPayload = {
      available: true,
      loopback_only: false,
      subject: 'Caddy Local Authority',
      not_before: '2026-12-16',
      not_after: '2036-10-24',
      sha256: 'a'.repeat(64),
      fingerprint: 'AA:AA',
      short_code: 'AAAA·AAAA',
      setup_url: 'https://192.168.1.20:8443/cert',
      qr_url: '/api/lan-cert/qr.png',
      mobileconfig_url: '/cert/bugpilot-root-ca.mobileconfig',
      crt_url: '/cert/bugpilot-root-ca.crt',
      cer_url: '/cert/bugpilot-root-ca.cer',
      mac_command: 'security add-trusted-cert',
      windows_command: 'certutil -user -addstore Root',
    }
    const get = vi
      .spyOn(api, 'GET')
      .mockImplementation((path) =>
        Promise.resolve(response(path === '/api/lan-cert' ? certPayload : null)),
      )
    const view = await mountSettings('/settings/notify')
    await vi.waitFor(() => expect(view.get('h2').text()).toBe('企业微信通知'))
    expect(view.findAll('nav[aria-label="设置分类"] a').map((link) => link.text())).toEqual([
      '个人账号',
      '企业微信通知',
      '局域网证书',
    ])
    expect(get).toHaveBeenCalledExactlyOnceWith('/api/me/wecom', expect.anything())

    await view.get('nav[aria-label="设置分类"] a[href="/settings/cert"]').trigger('click')
    await vi.waitFor(() => expect(view.get('h2').text()).toBe('局域网根证书'))
    expect(view.text()).toContain('AAAA·AAAA')
    expect(view.text()).toContain('https://192.168.1.20:8443/cert')
    await view
      .findAll('[role="tab"]')
      .find((btn) => btn.text() === 'iPhone / iPad')!
      .trigger('click')
    expect(view.get('a[href="/cert/bugpilot-root-ca.mobileconfig"]').text()).toContain(
      '.mobileconfig',
    )
    await view
      .findAll('[role="tab"]')
      .find((btn) => btn.text() === 'macOS')!
      .trigger('click')
    expect(view.text()).toContain('security add-trusted-cert')
  })

  it('个人账号页向所有成员提供跨平台 AI 助手插件下载与按需 HTTP MCP 参数查看', async () => {
    signIn(reporter)
    const pluginPayload = {
      entry: 'lan' as const,
      mcp_url: 'https://192.168.1.20:8443/api/mcp',
      base_url: 'https://192.168.1.20:8443',
      download_url: '/api/agent-plugin.zip',
      loopback_only: false,
      trusted_cert: false,
      ca_available: true,
      ca_setup_url: 'https://192.168.1.20:8443/cert',
    }
    const get = vi
      .spyOn(api, 'GET')
      .mockImplementation((path) =>
        Promise.resolve(response(path === '/api/agent-plugin' ? pluginPayload : null)),
      )
    const view = await mountSettings('/settings/account')
    const card = view.get('[data-od-id="settings-agent-plugin"]')
    expect(card.text()).toContain('AI 助手插件')
    // 普通成员不展示宿主机管理员命令 bugpilot connect，首屏不产生额外接口请求。
    expect(card.text()).not.toContain('bugpilot connect')
    expect(get).not.toHaveBeenCalled()
    expect(card.get('a[href="/api/agent-plugin.zip"]').text()).toContain('下载跨平台插件包')
    expect(card.text()).toContain('python3 bin/install_plugin.py')

    await card
      .findAll('[role="tab"]')
      .find((btn) => btn.text() === 'Windows')!
      .trigger('click')
    expect(card.text()).toContain('py bin\\install_plugin.py')

    await card
      .findAll('button')
      .find((btn) => btn.text().includes('查看远程 HTTP MCP 直连参数'))!
      .trigger('click')
    await flushPromises()
    expect(get).toHaveBeenCalledExactlyOnceWith('/api/agent-plugin', expect.anything())
    expect(card.text()).toContain('https://192.168.1.20:8443/api/mcp')
    expect(card.text()).toContain('Authorization: Bearer <你的个人邀请码>')
  })
})

describe('企业微信通知绑定', () => {
  it('未绑定时可扫码绑定：无效验证码被拒，有效验证码后显示已绑定，并能发测试消息与解绑', async () => {
    signIn(reporter)
    let bound = false
    vi.spyOn(api, 'GET').mockImplementation((path) =>
      Promise.resolve(
        response(
          path === '/api/me/wecom'
            ? {
                bound,
                wecom_name: bound ? '林岚' : '',
                notify_enabled: true,
                cli_ready: true,
                bot_qr_ready: true,
              }
            : null,
        ),
      ),
    )
    const post = vi.spyOn(api, 'POST').mockImplementation((path: string) => {
      if (path.includes('/verify')) bound = true
      return Promise.resolve(
        response(
          path.includes('/poll')
            ? { status: 'code_sent', candidate_name: '林岚' }
            : path.includes('/verify')
              ? { wecom_name: '林岚' }
              : path === '/api/me/wecom/test'
                ? { ok: true }
                : { bind_id: 'b1', bot_qr_ready: true },
        ),
      )
    })
    const remove = vi.spyOn(api, 'DELETE').mockImplementation(() => {
      bound = false
      return Promise.resolve(response(null))
    })
    const view = mount(SettingsNotifyView)
    await flushPromises()
    expect(view.text()).toContain('当前尚未绑定企业微信')

    await view.get('.button-primary').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledExactlyOnceWith('/api/me/wecom/bind/start', expect.anything())
    expect(view.text()).toContain('第 1 步')
    expect(view.get('img').attributes('src')).toContain('/api/me/wecom/bot-qr')

    await view
      .findAll('button')
      .find((button) => button.text() === '我已发送，立即检测')!
      .trigger('click')
    await flushPromises()
    expect(view.text()).toContain('已检测到企业微信账号 林岚')
    await view.get('form').trigger('submit')
    expect(view.get('[role=alert]').text()).toBe('请输入企业微信收到的 6 位数字验证码。')
    expect(post).toHaveBeenCalledTimes(2)

    await view.get('input').setValue('123456')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenLastCalledWith(
      '/api/me/wecom/bind/{bind_id}/verify',
      expect.objectContaining({ body: { code: '123456' } }),
    )
    expect(view.text()).toContain('已绑定企业微信：林岚')
    expect(view.find('[role=alert]').exists()).toBe(false)

    await view
      .findAll('button')
      .find((button) => button.text() === '发送测试消息')!
      .trigger('click')
    await flushPromises()
    expect(view.text()).toContain('测试消息已发送，请查看企业微信。')

    await view
      .findAll('button')
      .find((button) => button.text() === '解除绑定')!
      .trigger('click')
    await flushPromises()
    expect(remove).toHaveBeenCalledWith('/api/me/wecom', expect.anything())
    expect(view.text()).toContain('已解除企业微信绑定。')
    expect(view.text()).toContain('当前尚未绑定企业微信')
  })

  it('服务端未就绪时不能发起绑定', async () => {
    signIn(reporter)
    vi.spyOn(api, 'GET').mockResolvedValue(
      response({
        bound: false,
        wecom_name: '',
        notify_enabled: false,
        cli_ready: false,
        bot_qr_ready: false,
      }),
    )
    const view = mount(SettingsNotifyView)
    await flushPromises()
    expect(view.get<HTMLButtonElement>('.button-primary').element.disabled).toBe(true)
    expect(view.text()).toContain('服务端尚未检测到本机 wecom-cli')
    expect(view.text()).not.toContain('点击下方按钮')
  })
})

describe('企业微信通知全局设置', () => {
  // 第二张白卡是企业邮箱通知，按标题定位。
  function mailPanel(view: ReturnType<typeof mount>) {
    return view.findAll('section').find((panel) => panel.find('#admin-mail-title').exists())!
  }

  it('按渠道显示最近派发与退避，关停后只更新本渠道的待发状态', async () => {
    signIn(admin)
    const status = {
      enabled: true,
      cli_ready: true,
      auth_ready: true,
      queued: 2,
      last_attempt_at: '2026-12-20T01:20:00Z',
      last_success_at: '2026-12-20T01:00:00Z',
      last_failure_at: '2026-12-20T01:20:01Z',
      last_error: '机器人权限已过期（850003）',
      next_retry_at: '2026-12-20T01:35:01Z',
      cooldown_reason: '授权异常，暂停 15 分钟',
      group_warning: '有 1 个项目群拒绝消息（93001），请核对或解除绑定',
      mail_enabled: true,
      mail_queued: 7,
      mail_last_attempt_at: '2026-12-20T01:24:00Z',
      mail_last_success_at: '2026-12-20T01:10:00Z',
      mail_last_failure_at: '2026-12-20T01:24:01Z',
      mail_last_error: '每日配额已用尽（45009）',
      mail_next_retry_at: '2026-12-20T16:30:00Z',
      mail_cooldown_reason: '按日限额退避',
    }
    vi.spyOn(api, 'GET').mockResolvedValue(response(status))
    vi.spyOn(api, 'PATCH').mockResolvedValue(
      response({
        ...status,
        enabled: false,
        queued: 0,
        sent_24h: 4,
        last_success_at: '2026-12-20T01:36:12Z',
        next_retry_at: '',
        cooldown_reason: '',
        mail_queued: 8,
      }),
    )
    const view = mount(SettingsGlobalNotifyView)
    await flushPromises()
    const messages = view.get('section[aria-labelledby="admin-notify-title"]')
    const mail = mailPanel(view)
    expect(messages.text()).toContain(status.group_warning)
    expect(mail.text()).not.toContain(status.group_warning)
    for (const [panel, prefix] of [
      [messages, ''],
      [mail, 'mail_'],
    ] as const) {
      expect(panel.text()).toContain(`待发 ${status[`${prefix}queued`]}`)
      expect(panel.text()).toContain(status[`${prefix}last_error`])
      expect(panel.text()).toContain(status[`${prefix}cooldown_reason`])
      expect(panel.findAll('time').map((item) => item.attributes('datetime'))).toEqual([
        status[`${prefix}last_attempt_at`],
        status[`${prefix}last_success_at`],
        status[`${prefix}last_failure_at`],
        status[`${prefix}next_retry_at`],
      ])
    }
    await messages.get('input[type=checkbox]').setValue(false)
    await flushPromises()
    expect(messages.text()).toContain('待发 0')
    expect(messages.text()).toContain('近 24h 成功 4')
    expect(messages.find('time[datetime="2026-12-20T01:36:12Z"]').exists()).toBe(true)
    expect(messages.text()).not.toContain(status.cooldown_reason)
    expect(mail.text()).toContain(status.mail_cooldown_reason)
    expect(mail.text()).toContain('待发 7')
  })

  it('关停请求失败时，两个渠道都保留已确认的开关和队列状态', async () => {
    signIn(admin)
    vi.spyOn(api, 'GET').mockResolvedValue(
      response({ enabled: true, queued: 2, mail_enabled: true, mail_queued: 3 }),
    )
    vi.spyOn(api, 'PATCH').mockRejectedValue(new Error('offline'))
    const view = mount(SettingsGlobalNotifyView)
    await flushPromises()
    const messages = view.get('section[aria-labelledby="admin-notify-title"]')
    for (const [section, queued] of [
      [messages, 2],
      [mailPanel(view), 3],
    ] as const) {
      const toggle = section.get<HTMLInputElement>('input[type=checkbox]')
      await toggle.setValue(false)
      await flushPromises()
      expect(section.get('[role=alert]').text()).toContain('请检查网络')
      expect(toggle.element.checked).toBe(true)
      expect(section.text()).toContain(`待发 ${queued}`)
    }
  })

  it('读取状态后切换总开关，只提交开关值', async () => {
    signIn(admin)
    const get = vi.spyOn(api, 'GET').mockResolvedValue(
      response({
        enabled: false,
        cli_ready: true,
        cli_version: '1.3.2',
        auth_ready: true,
        auth_detail: '',
        sent_24h: 12,
        failed_24h: 0,
        last_error: '',
        bot_qr_ready: false,
      }),
    )
    const patch = vi
      .spyOn(api, 'PATCH')
      .mockResolvedValue(response({ enabled: true, cli_ready: true }))
    const view = mount(SettingsGlobalNotifyView)
    await flushPromises()
    expect(get).toHaveBeenCalledExactlyOnceWith('/api/notify/status', expect.anything())
    expect(view.text()).toContain('wecom-cli：1.3.2')
    expect(view.text()).toContain('近 24h 成功 12 / 失败 0')
    expect(view.find('img').exists()).toBe(false)
    expect(view.text()).toContain('上传机器人二维码')
    await view.get('input[type=checkbox]').setValue(true)
    await flushPromises()
    expect(patch).toHaveBeenCalledExactlyOnceWith(
      '/api/notify',
      expect.objectContaining({ body: { enabled: true } }),
    )
    // 切换后只同步开关值：不再拉取整份状态，上方面板不回到加载态。
    expect(get).toHaveBeenCalledTimes(1)
    expect(view.text()).not.toContain('正在检查全局通知状态')
    expect(view.text()).toContain('wecom-cli：1.3.2')
    expect(view.get<HTMLInputElement>('input[type=checkbox]').element.checked).toBe(true)
  })

  it('企业邮箱通知：开关只提交 mail_enabled，测试邮件走独立接口', async () => {
    signIn(admin)
    vi.spyOn(api, 'GET').mockResolvedValue(
      response({
        enabled: true,
        admin_wecom_userid: 'wm_admin',
        mail_enabled: false,
        mail_sent_24h: 3,
        mail_failed_24h: 1,
      }),
    )
    const patch = vi
      .spyOn(api, 'PATCH')
      .mockResolvedValue(response({ enabled: true, cli_ready: true, mail_enabled: true }))
    const post = vi
      .spyOn(api, 'POST')
      .mockResolvedValue(response({ ok: true, detail: '测试邮件已发送，请查看企业邮箱' }))
    const view = mount(SettingsGlobalNotifyView)
    await flushPromises()
    const panel = mailPanel(view)
    expect(panel.text()).toContain('项目群不抄送')
    expect(panel.text()).toContain('近 24h 成功 3 / 失败 1')

    const toggle = panel.get<HTMLInputElement>('input[type=checkbox]')
    expect(toggle.element.checked).toBe(false)
    await toggle.setValue(true)
    await flushPromises()
    expect(patch).toHaveBeenCalledExactlyOnceWith(
      '/api/notify',
      expect.objectContaining({ body: { mail_enabled: true } }),
    )

    const button = panel.get<HTMLButtonElement>('button')
    expect(button.element.disabled).toBe(false)
    await button.trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledExactlyOnceWith('/api/notify/mail/test', expect.anything())
    expect(panel.text()).toContain('测试邮件已发送，请查看企业邮箱')
    expect(panel.find('a[href="/settings/notify"]').exists()).toBe(false)
  })

  it('切换邮箱开关只同步开关值：不再拉取整份状态，上方二维码面板保持不动', async () => {
    signIn(admin)
    const get = vi.spyOn(api, 'GET').mockResolvedValue(
      response({
        enabled: true,
        cli_ready: true,
        cli_version: '1.3.2',
        bot_qr_ready: true,
        mail_enabled: false,
      }),
    )
    vi.spyOn(api, 'PATCH').mockResolvedValue(
      response({ enabled: true, cli_ready: true, mail_enabled: true }),
    )
    const view = mount(SettingsGlobalNotifyView)
    await flushPromises()
    const qr = view.get('img')

    const toggle = mailPanel(view).get<HTMLInputElement>('input[type=checkbox]')
    await toggle.setValue(true)
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(view.text()).not.toContain('正在检查全局通知状态')
    // 二维码节点未重建，二维码图片不会重新加载。
    expect(view.get('img').element).toBe(qr.element)
    expect(toggle.element.checked).toBe(true)
  })

  it('管理员未绑定企业微信时不能发测试邮件，并给出扫码绑定入口', async () => {
    signIn(admin)
    vi.spyOn(api, 'GET').mockResolvedValue(
      response({ enabled: true, admin_wecom_userid: '', mail_enabled: false }),
    )
    const view = mount(SettingsGlobalNotifyView)
    await flushPromises()
    const panel = mailPanel(view)
    expect(panel.get<HTMLButtonElement>('button').element.disabled).toBe(true)
    expect(panel.get('a[href="/settings/notify"]').text()).toBe(
      '管理员尚未绑定企业微信，去扫码绑定',
    )
  })
})

describe('局域网证书 Linux 指引、自有域名联动与外网插件提示', () => {
  it('展示自有域名真证书提示、支持切换到 Linux 选项卡并在桌面 macOS UA 下默认选中 macOS', async () => {
    signIn(reporter)
    vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(
      'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
    )
    const certPayload = {
      available: true,
      loopback_only: false,
      subject: 'BugPilot Local Authority',
      not_before: '2026-01-01',
      not_after: '2036-01-01',
      sha256: 'a'.repeat(64),
      fingerprint: 'AA:AA:AA:AA',
      short_code: 'AAAA·AAAA',
      setup_url: 'https://bugpilotlan.example.com:8443/cert',
      qr_url: '/api/lan-cert/qr.png',
      mobileconfig_url: '/cert/bugpilot-root-ca.mobileconfig',
      crt_url: '/cert/bugpilot-root-ca.crt',
      cer_url: '/cert/bugpilot-root-ca.cer',
      mac_command: 'security add-trusted-cert',
      windows_command: 'certutil -user -addstore Root',
      linux_command: 'certutil -d "sql:$HOME/.pki/nssdb"',
      trusted_domain: 'bugpilotlan.example.com',
    }
    vi.spyOn(api, 'GET').mockImplementation((path) =>
      Promise.resolve(response(path === '/api/lan-cert' ? certPayload : null)),
    )
    const view = await mountSettings('/settings/cert')
    await vi.waitFor(() => expect(view.text()).toContain('已启用公共受信任证书'))
    expect(view.text()).toContain('bugpilotlan.example.com')
    // Desktop macOS UA selects the macOS tab automatically.
    expect(view.text()).toContain('security add-trusted-cert')

    await view
      .findAll('[role="tab"]')
      .find((btn) => btn.text() === 'Linux')!
      .trigger('click')
    expect(view.text()).toContain('sql:$HOME/.pki/nssdb')
  })

  it('外网入口下个人账号插件卡片展示 Cloudflare Access 访问说明', async () => {
    signIn({ ...reporter, entry: 'external' })
    const view = await mountSettings('/settings/account')
    const card = view.get('[data-od-id="settings-agent-plugin"]')
    expect(card.text()).toContain('外网入口提示')
    expect(card.text()).toContain('Cloudflare Access')
  })
})
