import type { Bug, Preview, Project, User } from '../src/api'

export const project: Project = {
  id: 'client',
  name: '客户端',
  access: 'lan',
  enabled: true,
  blockers: [],
  repos: [],
  counts: {},
  url: 'https://bugpilot.local:8443/p/client',
}
export const reporter: User = { id: 5, name: '提报者', email: '', admin: false }
export const admin: User = { id: 1, name: '管理员', email: '', admin: true }
export const preview: Preview = {
  enabled: true,
  status: 'ready',
  run_id: 15,
  repair_run_id: 14,
  acceptance_run_id: 15,
  url: 'https://192.168.1.20:9443',
  branch: 'bugpilot/bug-client-2',
  commit: '1234567890abcdef1234567890abcdef12345678',
  target_branch: 'develop',
  login_code: 'preview-only-code',
  error: '',
  auto_merge: true,
  merge_on_close: true,
}
export const bug: Bug = {
  project_id: project.id,
  number: 12,
  status: 'modified',
  description: '页面未更新',
  reporter: reporter.name,
  reporter_id: reporter.id,
  priority: 2,
  device: '',
  module: '',
  expected: '',
  version: '',
  test_version: '',
  steps: '',
  created_at: '2026-01-10T04:00:00Z',
  updated_at: '2026-01-10T04:00:00Z',
}
