import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Bug, BuildPreview, InstallLink, Preview } from '../src/api'
import IssueBuildPreview from '../src/components/IssueBuildPreview.vue'
import * as installLinkMod from '../src/installLink'
import { admin, bug, project, reporter } from './fixtures'

enableAutoUnmount(afterEach)
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

const readyIos: BuildPreview = {
  platform: 'ios',
  enabled: true,
  auto: true,
  status: 'ready',
  run_id: 51,
  error: '',
  ios: {
    step: 'ready',
    origin: 'auto',
    source: 'build',
    label: '示例 Flutter App',
    version_name: '1.3.0',
    build_number: '13',
    size: 40_000_000,
    sha256: 'a'.repeat(64),
    bundle_id: 'com.example.flutterapp',
    team_id: 'TEAM123456',
    cert_sha256: 'b'.repeat(64),
    export_method: 'development',
    device_count: 3,
    profile_expires_at: '2027-07-01T00:00:00+00:00',
    ready_at: '2026-12-26T02:00:00+08:00',
    download_url: '/api/projects/client/runs/51/ipa',
    qr_url: '/api/projects/client/runs/51/ipa/qr.png',
  },
}

const preview: Preview = {
  enabled: false,
  status: 'idle',
  commit: '1'.repeat(40),
  branch: 'bugpilot/bug-client-5',
  target_branch: 'develop',
  platforms: [readyIos],
}

const issue: Bug = {
  ...bug,
  number: 51,
  status: 'retest',
  test_version: 'iOS 预览 #51',
}

describe('30 分钟局域网免登直装二维码', () => {
  it('启用真实受信任域名证书时自动加载内嵌 PNG 二维码、隐藏局域网根证书按钮并支持换新码', async () => {
    const first: InstallLink = {
      install_url: 'https://bugpilotlan.example.com:8443/install/tok-first',
      qr_data_url: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB',
      expires_at: new Date(Date.now() + 30 * 60_000).toISOString(),
      platform: 'ios',
      run_id: 51,
      trusted_cert: true,
    }
    const second: InstallLink = {
      ...first,
      install_url: 'https://bugpilotlan.example.com:8443/install/tok-second',
      qr_data_url: 'data:image/png;base64,R0lGODlhAQABAAAAACw=',
    }
    const spy = vi
      .spyOn(installLinkMod, 'requestInstallLink')
      .mockResolvedValueOnce(first)
      .mockResolvedValueOnce(second)
      .mockResolvedValueOnce(null)

    const view = mount(IssueBuildPreview, {
      props: {
        number: 51,
        pid: project.id,
        bug: issue,
        user: admin,
        preview,
        runs: [],
        buildReady: { android: false, ios: true },
      },
    })
    await flushPromises()

    expect(spy).toHaveBeenCalledWith(
      project.id,
      51,
      { platform: 'ios', revoke_previous: false },
      expect.any(AbortSignal),
    )
    expect(view.get('.qr-image').attributes('src')).toBe(first.qr_data_url)
    expect(view.text()).toContain('该安装包的全部旧直装码')
    expect(view.text()).toContain('微信 / 相机扫码免登无线安装')
    expect(view.text()).not.toContain('局域网根证书')

    await view.get('[data-od-id="refresh-install-link"]').trigger('click')
    await flushPromises()
    expect(spy).toHaveBeenLastCalledWith(
      project.id,
      51,
      { platform: 'ios', revoke_previous: true },
      expect.any(AbortSignal),
    )
    expect(view.get('.qr-image').attributes('src')).toBe(second.qr_data_url)
    await view.setProps({ user: reporter })
    expect(view.find('[data-od-id="copy-install-link"]').exists()).toBe(false)
    expect(view.text()).not.toContain('该安装包的全部旧直装码')
  })

  it('同一安装包轮询时不重复签发，切换用户后丢弃旧请求', async () => {
    let finish!: (value: InstallLink | null) => void
    const pending = new Promise<InstallLink | null>((resolve) => {
      finish = resolve
    })
    const spy = vi
      .spyOn(installLinkMod, 'requestInstallLink')
      .mockReturnValueOnce(pending)
      .mockResolvedValue(null)
    const view = mount(IssueBuildPreview, {
      props: {
        number: 51,
        pid: project.id,
        bug: issue,
        user: admin,
        preview,
        runs: [],
        buildReady: { android: false, ios: true },
      },
    })
    await view.setProps({ preview: { ...preview, platforms: [{ ...readyIos }] } })
    expect(spy).toHaveBeenCalledTimes(1)
    await view.setProps({ user: reporter })
    await view.setProps({ user: admin })
    finish({
      install_url: 'https://demo.invalid/install/expired',
      qr_data_url: 'data:image/png;base64,ZXhhbXBsZQ==',
      expires_at: new Date(Date.now() + 30 * 60_000).toISOString(),
      platform: 'ios',
      run_id: 51,
      trusted_cert: false,
    })
    await flushPromises()
    expect(spy).toHaveBeenCalledTimes(3)
    expect(view.find('[data-od-id="copy-install-link"]').exists()).toBe(false)
  })

  it.each(['expired', 'denied'])('直装码不可用时恢复登录二维码 (%s)', async (reason) => {
    vi.useFakeTimers()
    const oneMinute = 60_000
    const link = {
      install_url: 'https://demo.invalid/install/example',
      qr_data_url: 'data:image/png;base64,ZXhhbXBsZQ==',
      expires_at: new Date(Date.now() + oneMinute).toISOString(),
      platform: 'ios',
      run_id: 51,
      trusted_cert: false,
    }
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(Response.json(link))
        .mockResolvedValueOnce(new Response(null, { status: 503 }))
        .mockResolvedValueOnce(new Response(null, { status: 403 })),
    )
    const view = mount(IssueBuildPreview, {
      props: {
        number: 51,
        pid: project.id,
        bug: issue,
        user: reporter,
        preview,
        runs: [],
        buildReady: { android: false, ios: true },
      },
    })
    await flushPromises()
    const refresh = () => view.get('[data-od-id="refresh-install-link"]').trigger('click')
    await refresh()
    await flushPromises()
    expect(view.get('.qr-image').attributes('src')).toBe(link.qr_data_url)
    if (reason === 'expired') await vi.advanceTimersByTimeAsync(oneMinute)
    else await refresh()
    await flushPromises()
    expect(view.find('[data-od-id="copy-install-link"]').exists()).toBe(false)
    expect(view.get('.qr-image').attributes('src')).toBe(readyIos.ios?.qr_url)
  })

  it('普通成员只能换掉自己签发的直装码', async () => {
    vi.spyOn(installLinkMod, 'requestInstallLink').mockResolvedValue({
      install_url: 'https://demo.invalid/install/example',
      qr_data_url: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB',
      expires_at: new Date(Date.now() + 30 * 60_000).toISOString(),
      platform: 'ios',
      run_id: 51,
      trusted_cert: false,
    })
    const view = mount(IssueBuildPreview, {
      props: {
        number: 51,
        pid: project.id,
        bug: issue,
        user: reporter,
        preview,
        runs: [],
        buildReady: { android: false, ios: true },
      },
    })
    await flushPromises()
    expect(view.text()).toContain('只会作废你为该安装包生成的旧直装码')
  })
})
