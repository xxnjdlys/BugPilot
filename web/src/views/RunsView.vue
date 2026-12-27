<script setup lang="ts">
import { History, RefreshCw } from 'lucide-vue-next'
import { computed, shallowRef } from 'vue'
import { api, checked } from '../api'
import type { Project } from '../api'
import AsyncState from '../components/AsyncState.vue'
import RunRecord from '../components/RunRecord.vue'
import { useQuery } from '../composables/useQuery'
import { useWorkspace } from '../stores/workspace'

const props = defineProps<{ project?: Project }>()
const workspace = useWorkspace()
const filter = shallowRef('')
const runs = useQuery(null, (_, signal) => checked(api.GET('/api/runs', { signal })))
const projects = computed(
  () => new Map(workspace.projects.map((project) => [project.id, project.name])),
)
const selected = computed(() => props.project?.id || filter.value)
const visible = computed(() =>
  [...(runs.data.value ?? [])]
    .filter((run) => !selected.value || run.project_id === selected.value)
    .sort((a, b) => b.id - a.id),
)
function projectName(id: string) {
  return props.project?.id === id ? props.project.name : (projects.value.get(id) ?? id)
}
</script>

<template>
  <div :class="{ page: !project }">
    <header v-if="!project" class="page-head">
      <div>
        <p class="section-caption">工作区 / Agent</p>
        <h1>运行记录</h1>
        <p class="quiet">查看自动修复的阶段、验证和本地提交。</p>
      </div>
    </header>
    <section class="panel" aria-labelledby="run-history-title" data-od-id="run-history">
      <div class="panel-head">
        <div>
          <h2 id="run-history-title">{{ project ? '项目运行记录' : '全部运行' }}</h2>
          <p v-if="runs.data.value" class="quiet small" role="status">
            {{ visible.length }} 条记录
          </p>
        </div>
        <div class="toolbar">
          <select
            v-if="!project && workspace.projects.length"
            v-model="filter"
            class="input project-filter"
            aria-label="按项目筛选"
          >
            <option value="">所有项目</option>
            <option v-for="item in workspace.projects" :key="item.id" :value="item.id">
              {{ item.name }}
            </option>
          </select>
          <button
            class="button button-secondary"
            type="button"
            :disabled="runs.pending.value"
            @click="runs.reload"
          >
            <RefreshCw :size="15" /> 刷新
          </button>
        </div>
      </div>
      <AsyncState
        :pending="runs.pending.value"
        :error="runs.error.value"
        label="正在加载运行记录…"
        @retry="runs.reload"
      >
        <template v-if="visible.length"
          ><RunRecord
            v-for="item in visible"
            :key="item.id"
            :run="item"
            :project-name="projectName(item.project_id)"
            issue-link
        /></template>
        <div v-else class="empty-state">
          <span class="icon-tile"><History :size="23" /></span>
          <h3>{{ selected ? '该项目还没有运行记录' : '还没有运行记录' }}</h3>
          <p class="quiet">当 Agent 接手问题，处理阶段和结果会显示在这里。</p>
          <button v-if="filter" class="button button-secondary" type="button" @click="filter = ''">
            查看所有项目
          </button>
        </div>
      </AsyncState>
    </section>
  </div>
</template>

<style scoped lang="scss">
.project-filter {
  width: auto;
  max-width: min(45vw, 220px);
}
</style>
