import { createRouter, createWebHistory } from 'vue-router'

export const router = createRouter({
  history: createWebHistory(),
  scrollBehavior: (to, from, saved) =>
    saved ??
    (to.name === 'settings' && to.hash === '#preview-settings'
      ? { el: '#preview-settings', top: 72 }
      : to.path !== from.path
        ? { top: 0 }
        : undefined),
  routes: [
    { path: '/', name: 'dashboard', component: () => import('./views/DashboardView.vue') },
    { path: '/issues', name: 'issues', component: () => import('./views/IssuesView.vue') },
    { path: '/runs', name: 'runs', component: () => import('./views/RunsView.vue') },
    {
      path: '/settings',
      component: () => import('./views/WorkspaceSettingsView.vue'),
      redirect: { name: 'settings-account' },
      children: [
        {
          path: 'account',
          name: 'settings-account',
          component: () => import('./views/SettingsAccountView.vue'),
        },
        {
          path: 'notify',
          name: 'settings-notify',
          component: () => import('./views/SettingsNotifyView.vue'),
        },
        {
          path: 'cert',
          name: 'settings-cert',
          component: () => import('./views/SettingsCertView.vue'),
        },
        {
          path: 'team',
          name: 'settings-team',
          meta: { admin: true },
          component: () => import('./views/SettingsTeamView.vue'),
        },
        {
          path: 'global',
          name: 'settings-global',
          meta: { admin: true },
          component: () => import('./views/SettingsGlobalNotifyView.vue'),
        },
        {
          path: 'agents',
          name: 'settings-agents',
          meta: { admin: true },
          component: () => import('./views/AgentsView.vue'),
        },
      ],
    },
    // Agents 并入设置中心前的地址。
    { path: '/agents', redirect: { name: 'settings-agents' } },
    {
      path: '/p/:pid',
      component: () => import('./views/ProjectLayout.vue'),
      props: true,
      children: [
        { path: '', name: 'project', component: () => import('./views/IssuesView.vue') },
        {
          path: 'preview',
          name: 'project-preview',
          component: () => import('./views/ProjectPreviewView.vue'),
        },
        { path: 'new', name: 'report', component: () => import('./views/ReportView.vue') },
        {
          path: 'bugs/:number(\\d+)',
          name: 'issue',
          component: () => import('./views/IssueView.vue'),
        },
        { path: 'runs', name: 'project-runs', component: () => import('./views/RunsView.vue') },
        { path: 'settings', name: 'settings', component: () => import('./views/SettingsView.vue') },
      ],
    },
    {
      path: '/:unknown(.*)*',
      name: 'not-found',
      component: () => import('./views/NotFoundView.vue'),
    },
  ],
})
