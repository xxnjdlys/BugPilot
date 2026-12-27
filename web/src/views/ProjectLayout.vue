<script setup lang="ts">
import {
  AlertTriangle,
  Boxes,
  Bot,
  Eye,
  History,
  ListChecks,
  Plus,
  Settings,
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
          <div>
            <p class="section-caption">项目</p>
            <h1>{{ project.name }}</h1>
          </div>
        </div>
        <div class="inline-actions">
          <span class="badge">{{ project.access === 'both' ? '局域网及外网' : '仅局域网' }}</span>
          <span class="badge" :class="!project.enabled ? 'badge-more' : ''">{{
            !project.enabled
              ? '自动修复已暂停'
              : agentMode
                ? '自动修复由 Agent 执行'
                : '自动修复已启用'
          }}</span>
          <ManualRunButton v-if="workspace.user?.admin" :project="project" />
          <RouterLink
            v-if="route.name !== 'report'"
            class="button button-primary"
            :to="{ name: 'report', params: { pid } }"
            ><Plus :size="16" /> 提交问题</RouterLink
          >
        </div>
      </header>
      <nav class="project-tabs" aria-label="项目导航">
        <RouterLink
          :to="{ name: 'project', params: { pid } }"
          :class="{ 'is-active': ['project', 'issue', 'report'].includes(String(route.name)) }"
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
  margin-bottom: 15px;
}
.project-identity {
  display: flex;
  align-items: center;
  gap: 12px;
}
.project-identity > div {
  min-width: 0;
}
.project-identity .icon-tile {
  width: 46px;
  height: 46px;
}
.project-identity .section-caption {
  margin-bottom: 2px;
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
    gap: 12px;
  }
  .project-identity h1 {
    font-size: clamp(20px, 5.5vw, 26px);
    line-height: 1.25;
  }
  .project-header .inline-actions {
    gap: 12px 10px;
  }
  .project-header .inline-actions :deep(.button) {
    min-height: 44px;
    flex: 1 0 calc(50% - 5px);
  }
  .project-header .inline-actions :deep(.manual-run-message) {
    order: 1;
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
