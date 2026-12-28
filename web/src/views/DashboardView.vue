<script setup lang="ts">
import { Activity, ArrowRight, RefreshCw } from 'lucide-vue-next'
import { computed, onMounted, onScopeDispose } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { api, checked } from '../api'
import type { Bug } from '../api'
import AsyncState from '../components/AsyncState.vue'
import FlowRail from '../components/FlowRail.vue'
import ProjectDirectory from '../components/ProjectDirectory.vue'
import ToastMessage from '../components/ToastMessage.vue'
import { useQuery } from '../composables/useQuery'
import { useToast } from '../composables/useToast'
import { useVisibleRefresh } from '../composables/useVisibleRefresh'
import {
  dateText,
  runStageLabel,
  runStatus,
  runTarget,
  statusLabels,
  sumCounts,
} from '../presentation'
import { useWorkspace } from '../stores/workspace'

const workspace = useWorkspace()
const router = useRouter()
const { message, show } = useToast()
const runs = useQuery(null, (_, signal) => checked(api.GET('/api/runs', { signal })))
const latest = computed(() => [...(runs.data.value ?? [])].sort((a, b) => b.id - a.id).slice(0, 4))
const runningCount = computed(
  () => runs.data.value?.filter((run) => run.result === 'running').length ?? 0,
)
function refreshProjects(silent = false) {
  if (!workspace.projectsFetching) void workspace.loadProjects({ silent })
}
function refresh() {
  refreshProjects(false)
  if (!runs.pending.value) runs.reload()
}
function silentRefresh() {
  refreshProjects(true)
  if (!runs.pending.value) runs.reloadSilent()
}
onMounted(() => refreshProjects(workspace.projectsLoaded))
useVisibleRefresh(15_000, silentRefresh)

let statusCheck = 0
onScopeDispose(() => statusCheck++)
async function checkEmpty(status: Bug['status']) {
  const check = ++statusCheck
  const projects = await workspace.loadProjects({ reusePending: true })
  if (check !== statusCheck || !projects) return
  if (sumCounts(projects, status)) await router.push({ name: 'issues', query: { status } })
  else show(`没有${statusLabels[status]}的问题。`)
}
</script>

<template>
  <div class="page">
    <header class="page-head">
      <div>
        <p class="section-caption">工作区 / 总览</p>
        <h1>工作台</h1>
        <p class="quiet">查看项目缺陷、复测进度与 Agent 的处理记录。</p>
      </div>
      <button
        class="button button-secondary"
        type="button"
        :disabled="workspace.projectsLoading || runs.reloading.value"
        @click="refresh"
      >
        <RefreshCw :size="15" /> 刷新
      </button>
    </header>
    <div class="dashboard-grid">
      <div class="dashboard-primary">
        <div v-if="!workspace.projectsLoaded || workspace.projectsError" class="panel">
          <AsyncState
            :pending="workspace.projectsLoading"
            :error="workspace.projectsError"
            label="正在加载项目…"
            @retry="refreshProjects"
          />
        </div>
        <template v-if="workspace.projectsLoaded && !workspace.projectsError">
          <FlowRail
            v-if="workspace.projects.length"
            :projects="workspace.projects"
            @check-empty="checkEmpty"
          />
          <ProjectDirectory
            :projects="workspace.projects"
            :admin="Boolean(workspace.user?.admin)"
            @refresh="refresh"
          />
        </template>
      </div>
      <section class="panel agent-panel" aria-labelledby="agent-title" data-od-id="agent-summary">
        <div class="panel-head agent-head">
          <div class="agent-heading">
            <span class="icon-tile"><Activity :size="17" /></span>
            <div>
              <h2 id="agent-title">最近运行</h2>
              <p class="small quiet">自动修复与项目预览</p>
            </div>
          </div>
          <span v-if="runningCount" class="badge badge-fixing">{{ runningCount }} 项运行中</span>
        </div>
        <AsyncState
          :pending="runs.pending.value && !runs.data.value"
          :error="runs.error.value"
          label="正在加载运行记录…"
          @retry="runs.reload"
        />
        <template v-if="runs.data.value && !runs.error.value">
          <ul v-if="latest.length" class="recent-runs">
            <li v-for="run in latest" :key="run.id">
              <RouterLink :to="runTarget(run)" class="recent-run">
                <span
                  ><strong v-if="run.number == null">项目预览</strong>
                  <strong v-else class="mono">#{{ run.number }}</strong>
                  {{
                    workspace.projects.find((project) => project.id === run.project_id)?.name ??
                    run.project_id
                  }}</span
                >
                <span class="small quiet">{{ runStageLabel(run) }} · {{ runStatus(run) }}</span>
                <time class="small quiet mono" :datetime="run.started_at">{{
                  dateText(run.started_at)
                }}</time>
              </RouterLink>
            </li>
          </ul>
          <div v-else class="agent-empty">
            <h3>暂无运行记录</h3>
            <p class="quiet small">待处理的问题被 Agent 接手后，记录会出现在这里。</p>
          </div>
        </template>
        <div class="agent-foot">
          <RouterLink class="button button-minimal" :to="{ name: 'runs' }"
            >查看运行记录 <ArrowRight :size="15"
          /></RouterLink>
        </div>
      </section>
    </div>
    <ToastMessage :message="message" />
  </div>
</template>

<style scoped>
.dashboard-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(240px, 300px);
  align-items: start;
  gap: 16px;
}
.dashboard-primary {
  display: grid;
  gap: 16px;
  min-width: 0;
}
.agent-heading {
  display: flex;
  align-items: center;
  gap: 9px;
}
.agent-heading .icon-tile {
  width: 32px;
  height: 32px;
}
.agent-head h2 {
  font-size: 16px;
}
.agent-empty {
  display: grid;
  gap: 5px;
  padding: 21px 18px;
}
.recent-runs {
  list-style: none;
  margin: 0;
  padding: 0;
}
.recent-runs li + li {
  border-top: 1px solid var(--border);
}
.recent-run {
  display: grid;
  gap: 4px;
  padding: 11px 17px;
  overflow-wrap: anywhere;
}
.recent-run:hover {
  background: var(--subtle);
}
.agent-foot {
  padding: 4px 12px;
  border-top: 1px solid var(--border);
}
@media (max-width: 1060px) {
  .dashboard-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
