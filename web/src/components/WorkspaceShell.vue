<script setup lang="ts">
import {
  Boxes,
  ChevronRight,
  History,
  LayoutDashboard,
  LogOut,
  Menu,
  Settings,
  X,
} from 'lucide-vue-next'
import { computed, onBeforeUnmount, shallowRef, useTemplateRef, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import type { User } from '../api'
import { useWorkspace } from '../stores/workspace'
import BrandMark from './BrandMark.vue'
import ScanCountdown from './ScanCountdown.vue'

const props = defineProps<{ user: User }>()
const workspace = useWorkspace()
const route = useRoute()
// 工作台与项目内各页共用同一处顶栏位置；全局列表、运行记录与 Agents 页不放。
// 手机顶栏（与 styles.scss 的 720px 断点一致）放不下项目名和站牌：项目内各页只留面包屑。
const phone = window.matchMedia('(max-width: 720px)')
const narrow = shallowRef(phone.matches)
const syncNarrow = (event: MediaQueryListEvent) => {
  narrow.value = event.matches
}
phone.addEventListener('change', syncNarrow)
onBeforeUnmount(() => phone.removeEventListener('change', syncNarrow))
const showCountdown = computed(
  () =>
    !props.user.preview &&
    (route.name === 'dashboard' || (Boolean(route.params.pid) && !narrow.value)),
)
const menuOpen = shallowRef(false)
const menuToggle = useTemplateRef<HTMLButtonElement>('menuToggle')
const activeProject = computed(() =>
  workspace.projects.find((item) => item.id === route.params.pid),
)
const pageNames: Record<string, string> = {
  dashboard: '工作台',
  issues: '问题列表',
  runs: '运行记录',
  'settings-account': '设置',
  'settings-notify': '设置',
  'settings-cert': '设置',
  'settings-team': '设置',
  'settings-global': '设置',
  'settings-agents': '设置',
  project: '问题列表',
  'project-preview': '项目预览',
  report: '提交问题',
  issue: '问题详情',
  'project-runs': '运行记录',
  settings: '项目设置',
  'not-found': '页面未找到',
}
const pageName = computed(() => pageNames[String(route.name)] ?? '工作台')
watch(
  () => route.fullPath,
  () => {
    menuOpen.value = false
  },
)
watch(menuOpen, (open) => {
  if (typeof document === 'undefined') return
  document.body.style.overflow = open && narrow.value ? 'hidden' : ''
})
onBeforeUnmount(() => {
  if (typeof document !== 'undefined') document.body.style.overflow = ''
})

function closeMenu() {
  if (!menuOpen.value) return
  menuOpen.value = false
  menuToggle.value?.focus()
}
</script>

<template>
  <div class="workspace" :class="{ 'drawer-open': menuOpen }" @keydown.esc="closeMenu">
    <a class="skip-link" href="#main-content">跳到主要内容</a>
    <aside
      class="sidebar"
      :class="{ 'sidebar-expanded': menuOpen }"
      :inert="narrow && !menuOpen ? true : undefined"
      data-od-id="workspace-nav"
    >
      <div class="sidebar-brand">
        <RouterLink :to="{ name: 'dashboard' }" aria-label="BugPilot 工作台"
          ><BrandMark
        /></RouterLink>
        <button
          class="button button-icon menu-toggle"
          type="button"
          aria-label="关闭导航"
          @click="closeMenu"
        >
          <X :size="21" />
        </button>
      </div>
      <div id="workspace-nav" class="sidebar-content">
        <nav aria-label="工作区导航">
          <div class="nav-group">
            <p class="section-caption nav-caption">工作区</p>
            <RouterLink :to="{ name: 'dashboard' }" class="nav-link" exact-active-class="is-active"
              ><LayoutDashboard :size="16" /> 工作台</RouterLink
            >
            <RouterLink :to="{ name: 'runs' }" class="nav-link" exact-active-class="is-active"
              ><History :size="16" /> 运行记录</RouterLink
            >
            <!-- 设置的各分类是子路由，都算当前页，所以不用 exact。 -->
            <RouterLink to="/settings" class="nav-link" active-class="is-active"
              ><Settings :size="16" /> 设置</RouterLink
            >
          </div>
          <div class="nav-group">
            <p class="section-caption nav-caption">
              项目
              <span v-if="workspace.projects.length" class="mono">{{
                workspace.projects.length
              }}</span>
            </p>
            <p
              v-if="workspace.projectsLoading && !workspace.projects.length"
              class="nav-hint"
              role="status"
            >
              正在加载项目…
            </p>
            <p v-else-if="workspace.projectsError && !workspace.projects.length" class="nav-hint">
              无法加载项目
            </p>
            <p v-else-if="!workspace.projects.length" class="nav-hint">暂无项目</p>
            <RouterLink
              v-for="project in workspace.projects"
              :key="project.id"
              :to="{ name: 'project', params: { pid: project.id } }"
              class="nav-link"
              :class="{ 'is-active': project.id === route.params.pid }"
            >
              <Boxes :size="16" /><span class="nav-project-name" :title="project.name">{{
                project.name
              }}</span>
            </RouterLink>
          </div>
        </nav>
        <div class="sidebar-account">
          <p v-if="workspace.logoutError" class="inline-error" role="alert">
            {{ workspace.logoutError }}
          </p>
          <div class="account-row">
            <span class="avatar" aria-hidden="true">{{ user.name.slice(0, 1).toUpperCase() }}</span>
            <div class="account-meta">
              <strong :title="user.name">{{ user.name }}</strong>
              <small v-if="user.name !== (user.admin ? '管理员' : '项目成员')">{{
                user.admin ? '管理员' : '项目成员'
              }}</small>
            </div>
            <button
              class="button button-icon"
              type="button"
              aria-label="退出登录"
              title="退出登录"
              :disabled="workspace.signingOut"
              @click="workspace.logout"
            >
              <LogOut :size="16" />
            </button>
          </div>
        </div>
      </div>
    </aside>
    <div class="workspace-main">
      <header class="topbar" :class="{ 'topbar-with-countdown': showCountdown }">
        <div class="topbar-left">
          <button
            ref="menuToggle"
            class="button button-icon menu-toggle menu-open"
            type="button"
            :aria-expanded="menuOpen"
            aria-controls="workspace-nav"
            aria-label="打开导航"
            @click="menuOpen = true"
          >
            <Menu :size="21" />
          </button>
          <nav class="crumbs" aria-label="当前位置">
            <RouterLink v-if="route.name !== 'dashboard'" :to="{ name: 'dashboard' }"
              >工作台</RouterLink
            >
            <ChevronRight v-if="route.name !== 'dashboard'" :size="13" />
            <template v-if="activeProject">
              <RouterLink
                :to="{ name: 'project', params: { pid: activeProject.id } }"
                class="crumb-project"
                >{{ activeProject.name }}</RouterLink><ChevronRight :size="13" />
            </template>
            <span aria-current="page">{{ pageName }}</span>
          </nav>
        </div>
        <div class="topbar-right">
          <ScanCountdown v-if="showCountdown" />
          <span class="topbar-label">提报 · Agent 修复 · 复测</span>
        </div>
      </header>
      <div v-if="user.preview" class="preview-banner" role="status">
        隔离预览环境：此处操作仅修改预览数据，请回到正式环境的问题详情页确认验收和合并。
      </div>
      <main id="main-content" class="main-area" tabindex="-1"><slot /></main>
    </div>
    <button
      v-if="menuOpen"
      class="scrim"
      type="button"
      tabindex="-1"
      aria-label="关闭导航"
      @click="closeMenu"
    ></button>
  </div>
</template>

<style scoped lang="scss">
.topbar-right {
  display: flex;
  flex-shrink: 0;
  align-items: center;
  gap: 16px;
}
@media (min-width: 721px) and (max-width: 900px) {
  .topbar-with-countdown .topbar-label {
    display: none;
  }
}
@media (max-width: 360px) {
  .topbar-with-countdown {
    padding-inline: 10px;
  }
}
.preview-banner {
  padding: 10px 24px;
  border-bottom: 2px solid var(--ink);
  background: var(--subtle);
  color: var(--ink);
  font-size: 13px;
  text-align: center;
}
</style>
