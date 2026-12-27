import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Bug, BuildPreview, InstallLink, Preview } from '../src/api'
import IssueBuildPreview from '../src/components/IssueBuildPreview.vue'
import * as installLinkMod from '../src/installLink'
import { admin, bug, project } from './fixtures'

enableAutoUnmount(afterEach)
afterEach(() => {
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
  })
})
