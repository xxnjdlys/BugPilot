<script setup lang="ts">
import { History, RefreshCw } from 'lucide-vue-next'
import { computed, shallowRef, watch } from 'vue'
import { api, checked } from '../api'
import type { Project } from '../api'
import AsyncState from '../components/AsyncState.vue'
import ListPager from '../components/ListPager.vue'
import RunRecord from '../components/RunRecord.vue'
import { useCursor } from '../composables/useCursor'
import { useQuery } from '../composables/useQuery'
import { useVisibleRefresh } from '../composables/useVisibleRefresh'
import { useWorkspace } from '../stores/workspace'

const props = defineProps<{ project?: Project }>()
const workspace = useWorkspace()
const filter = shallowRef('')
const projects = computed(
  () => new Map(workspace.projects.map((project) => [project.id, project.name])),
)
const selected = computed(() => props.project?.id || filter.value)
const { cursor, page, first, previous, next } = useCursor<number>(selected)
const runs = useQuery(
  computed(() => ({
    ...(selected.value && { project_id: selected.value }),
    ...(cursor.value && { before: cursor.value }),
  })),
  (query, signal) => checked(api.GET('/api/runs/page', { params: { query }, signal })),
  { keepPreviousData: true },
)
const visible = computed(() => runs.data.value?.runs ?? [])
const hasManualMerge = computed(() =>
  visible.value.some((run) => run.stage === 'merge' && run.result === 'manual'),
)
useVisibleRefresh(
  () => (hasManualMerge.value ? 15_000 : 0),
  () => {
    if (hasManualMerge.value && !runs.pending.value) runs.reloadSilent()
  },
)
watch(runs.data, (result) => {
  if (cursor.value && result && !result.runs.length) first()
})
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
            {{ runs.data.value.total }} 条记录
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
            :disabled="runs.reloading.value"
            @click="runs.reload"
          >
            <RefreshCw :size="15" /> 刷新
          </button>
        </div>
      </div>
      <AsyncState
        :pending="runs.pending.value && !runs.data.value"
        :error="runs.error.value"
        label="正在加载运行记录…"
        @retry="runs.reload"
      >
        <div
          class="run-results"
          :class="{ 'is-stale': runs.stale.value }"
          :aria-busy="runs.reloading.value || undefined"
        >
          <template v-if="visible.length"
            ><RunRecord
              v-for="item in visible"
              :key="item.id"
              :run="item"
              :manually-merged="item.merge_hint === 'manually_merged'"
              :project-name="projectName(item.project_id)"
              issue-link
          /></template>
          <div v-else class="empty-state">
            <span class="icon-tile"><History :size="23" /></span>
            <h3>{{ selected ? '该项目还没有运行记录' : '还没有运行记录' }}</h3>
            <p class="quiet">当 Agent 接手问题，处理阶段和结果会显示在这里。</p>
            <button
              v-if="filter"
              class="button button-secondary"
              type="button"
              @click="filter = ''"
            >
              查看所有项目
            </button>
          </div>
        </div>
        <ListPager
          :page="page"
          :has-next="Boolean(runs.data.value?.next_before)"
          :pending="runs.reloading.value"
          @previous="previous"
          @next="next(runs.data.value?.next_before)"
        />
      </AsyncState>
    </section>
  </div>
</template>

<style scoped lang="scss">
.project-filter {
  width: auto;
  max-width: min(45vw, 220px);
}
.run-results.is-stale {
  pointer-events: none;
  opacity: 0.6;
  transition: opacity 120ms linear 80ms;
}
</style>
