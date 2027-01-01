<script setup lang="ts">
import {
  AlertTriangle,
  Boxes,
  Bot,
  Eye,
  Globe,
  History,
  ListChecks,
  Plus,
  Settings,
  Wifi,
} from 'lucide-vue-next'
import { computed } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import { api, checked } from '../api'
import type { Project } from '../api'
import AsyncState from '../components/AsyncState.vue'
import ManualRunButton from '../components/ManualRunButton.vue'
import { useQuery } from '../composables/useQuery'
import { useProjectPreviewStore } from '../stores/projectPreview'
import { useWorkspace } from '../stores/workspace'

const props = defineProps<{ pid: string }>()
const route = useRoute()
const workspace = useWorkspace()
const previewStore = useProjectPreviewStore()
function prefetchPreview() {
  if (!workspace.user?.preview) void previewStore.prefetch(props.pid)
}
const {
  data: project,
  pending,
  error,
  reload,
} = useQuery(
  () => props.pid,
  (pid, signal) => checked(api.GET('/api/projects/{pid}', { params: { path: { pid } }, signal })),
)
function updateProject(updated: Project) {
  project.value = updated
  void workspace.loadProjects()
}
const agentMode = computed(
  () =>
    Boolean(project.value?.unverified?.length) ||
    (project.value?.repos.some((repo) => repo.verify === 'agent') ?? false),
)
const repairMetaLabel = computed(() =>
  !project.value?.enabled
    ? '自动修复已暂停'
    : agentMode.value
      ? '自动修复由 Agent 执行'
      : '自动修复已启用',
)
const repairMetaTone = computed(() =>
  !project.value?.enabled ? 'is-paused' : agentMode.value ? 'is-agent' : 'is-enabled',
)
const isReportRoute = computed(() => route.name === 'report')
const isIssuesTabActive = computed(() => route.name === 'project' || route.name === 'issue')
const hasHeaderActions = computed(() => Boolean(workspace.user?.admin) || !isReportRoute.value)
</script>

<template>
  <div class="page project-space">
    <div v-if="pending || error" class="panel">
      <AsyncState :pending="pending" :error="error" label="正在加载项目…" @retry="reload" />
    </div>
    <template v-else-if="project">
      <header class="page-head project-header">
        <div class="project-identity">
          <span class="icon-tile"><Boxes :size="23" /></span>
          <div class="project-heading">
            <p class="section-caption">项目</p>
            <h1>{{ project.name }}</h1>
            <div class="project-meta" aria-label="项目属性">
              <span class="project-meta-item">
                <Globe v-if="project.access === 'both'" :size="14" aria-hidden="true" />
                <Wifi v-else :size="14" aria-hidden="true" />
                <span>{{ project.access === 'both' ? '局域网及外网' : '仅局域网' }}</span>
              </span>
              <span class="project-meta-item" :class="repairMetaTone">
                <span class="meta-lamp" aria-hidden="true"></span>
                <span>{{ repairMetaLabel }}</span>
              </span>
            </div>
          </div>
        </div>
        <div v-if="hasHeaderActions" class="inline-actions header-actions">
          <ManualRunButton v-if="workspace.user?.admin" :project="project" />
          <RouterLink
            v-if="!isReportRoute"
            class="button button-primary"
            :to="{ name: 'report', params: { pid } }"
            ><Plus :size="16" /> 提交问题</RouterLink
          >
        </div>
      </header>
      <nav class="project-tabs" aria-label="项目导航">
        <RouterLink
          :to="{ name: 'project', params: { pid } }"
          :class="{ 'is-active': isIssuesTabActive, 'is-subroute': isReportRoute }"
          exact-active-class="is-active"
          ><ListChecks :size="16" /> 问题列表</RouterLink
        >
        <RouterLink
          :to="{ name: 'project-preview', params: { pid } }"
          exact-active-class="is-active"
          @mouseenter="prefetchPreview"
          @focus="prefetchPreview"
          ><Eye :size="16" /> 项目预览</RouterLink
        >
        <RouterLink :to="{ name: 'project-runs', params: { pid } }" exact-active-class="is-active"
          ><History :size="16" /> 运行记录</RouterLink
        >
        <RouterLink
          v-if="workspace.user?.admin"
          :to="{ name: 'settings', params: { pid } }"
          exact-active-class="is-active"
          ><Settings :size="16" /> 项目设置</RouterLink
        >
      </nav>
      <div
        v-if="project.blockers.length && route.name === 'project'"
        class="notice notice-warn project-notice"
        role="status"
      >
        <AlertTriangle :size="17" />
        <div>
          <strong>自动修复暂不可用，仍可提交问题。</strong>
          <ul>
            <li v-for="blocker in project.blockers" :key="blocker">{{ blocker }}</li>
          </ul>
          <p v-if="workspace.user?.admin" class="quiet small">
            处理完成后，请在本机终端运行
            <code class="mono">bugpilot resume --project {{ project.id }}</code>
            重新检测并恢复自动修复。
          </p>
        </div>
      </div>
      <div
        v-else-if="agentMode && route.name === 'project'"
        class="notice project-notice"
        role="status"
      >
        <Bot :size="17" />
        <div>
          <strong>此项目的修复由 Agent 自行验证，BugPilot 不做独立验证。</strong>
          <ul v-if="project.unverified?.length">
            <li v-for="reason in project.unverified" :key="reason">{{ reason }}</li>
          </ul>
        </div>
      </div>
      <RouterView v-slot="{ Component }"
        ><component
          :is="Component"
          :key="route.path"
          :project="project"
          @project-updated="updateProject"
      /></RouterView>
    </template>
  </div>
</template>

<style scoped>
.project-header {
  align-items: flex-end;
  margin-bottom: 16px;
}
.project-identity {
  display: flex;
  align-items: flex-start;
  gap: 12px;
}
.project-heading {
  min-width: 0;
}
.project-identity .icon-tile {
  width: 46px;
  height: 46px;
  margin-top: 2px;
}
.project-identity .section-caption {
  margin-bottom: 2px;
}
.project-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 0;
  margin-top: 6px;
  font-size: 13px;
  line-height: 1.45;
  color: var(--ink-2);
}
.project-meta-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: transparent;
  border: 0;
  box-shadow: none;
  padding: 0;
  white-space: nowrap;
}
.project-meta-item + .project-meta-item::before {
  content: '·';
  margin-inline: 10px 4px;
  color: var(--dim);
  font-weight: 700;
}
.project-meta-item svg {
  color: var(--dim);
}
.meta-lamp {
  width: 9px;
  height: 9px;
  flex-shrink: 0;
  border: 2px solid var(--ink);
  border-radius: 2px;
  background: var(--surface);
}
.project-meta-item.is-enabled .meta-lamp {
  background: var(--lime);
}
.project-meta-item.is-agent .meta-lamp {
  background: var(--cyan);
}
.project-meta-item.is-paused {
  color: var(--amber-ink);
  font-weight: 700;
}
.project-meta-item.is-paused .meta-lamp {
  background: linear-gradient(90deg, var(--yellow) 50%, var(--surface) 50%);
}
.project-tabs {
  display: flex;
  flex-wrap: wrap;
  border-bottom: 3px solid var(--ink);
  margin-bottom: 16px;
}
.project-tabs a {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 44px;
  padding: 0 14px;
  border: 2px solid transparent;
  border-bottom: 0;
  border-radius: var(--r) var(--r) 0 0;
  color: var(--dim);
  font-weight: 700;
  font-size: 14px;
  white-space: nowrap;
  transition:
    color var(--motion),
    background-color var(--motion);
}
.project-tabs a:hover {
  color: var(--ink);
}
.project-tabs a.is-active {
  color: var(--ink);
  background: var(--yellow);
  border-color: var(--ink);
  font-weight: 800;
}
.project-tabs a.is-subroute {
  color: var(--ink);
  background: var(--yellow-soft);
  border-color: var(--ink);
}
.project-tabs a.is-subroute:hover {
  background: var(--yellow);
}
.project-notice {
  margin-bottom: 13px;
}
.project-notice ul {
  margin: 4px 0 0;
  padding-left: 17px;
}
@media (max-width: 600px) {
  .project-header {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
  }
  .project-identity h1 {
    font-size: clamp(20px, 5.5vw, 26px);
    line-height: 1.25;
  }
  .project-meta {
    gap: 4px 12px;
  }
  .project-meta-item + .project-meta-item::before {
    display: none;
  }
  .project-header .header-actions {
    gap: 10px;
  }
  .project-header .header-actions :deep(.button) {
    min-height: 44px;
    flex: 1 0 calc(50% - 5px);
  }
  .project-tabs a {
    flex: 1 0 0;
    justify-content: center;
    padding-inline: 2px;
  }
  .project-tabs a svg {
    display: none;
  }
}
</style>
