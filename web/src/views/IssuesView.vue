<script setup lang="ts">
import { Eye, Inbox, Plus, RefreshCw, SearchX } from 'lucide-vue-next'
import { computed, shallowRef } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { api, checked } from '../api'
import type { Project } from '../api'
import AsyncState from '../components/AsyncState.vue'
import IssueFilters from '../components/IssueFilters.vue'
import IssueList from '../components/IssueList.vue'
import { useQuery } from '../composables/useQuery'
import { useVisibleRefresh } from '../composables/useVisibleRefresh'
import {
  OPEN_STATUS_FILTER,
  isStatusFilter,
  memberFilterOptions,
  statusFilterLabel,
} from '../presentation'
import { useWorkspace } from '../stores/workspace'

const props = defineProps<{ project?: Project }>()
const workspace = useWorkspace()
const route = useRoute()
const router = useRouter()
const projectIds = computed((previous: string[] | null | undefined) => {
  if (!props.project && !workspace.projectsLoaded) return null
  const ids = props.project ? [props.project.id] : workspace.projects.map(({ id }) => id)
  // 计数更新但项目范围没变时，保留当前列表，不中断正在进行的请求。
  return previous?.length === ids.length && ids.every((id, i) => id === previous[i])
    ? previous
    : ids
})
const projectNames = computed(() =>
  props.project ? undefined : new Map(workspace.projects.map(({ id, name }) => [id, name])),
)
const issues = useQuery(projectIds, async (ids, signal) => {
  if (!ids) return
  const lists = await Promise.all(
    ids.map((pid) =>
      checked(api.GET('/api/projects/{pid}/bugs', { params: { path: { pid } }, signal })),
    ),
  )
  return lists.flat()
})
const pending = computed(
  () => (!props.project && workspace.projectsFetching) || issues.pending.value,
)
const reloading = computed(
  () => (!props.project && workspace.projectsLoading) || issues.reloading.value,
)
const error = computed(() => (!props.project && workspace.projectsError) || issues.error.value)
function refresh() {
  if (pending.value) return
  if (!props.project && workspace.projectsError) void workspace.loadProjects()
  if (projectIds.value) issues.reload()
}
function silentRefresh() {
  if (pending.value) return
  if (!props.project && workspace.projectsError) void workspace.loadProjects({ silent: true })
  if (projectIds.value) issues.reloadSilent()
}
useVisibleRefresh(15_000, silentRefresh)

const search = shallowRef('')
const projectStatus = shallowRef('')
const status = computed({
  get() {
    if (props.project) return projectStatus.value
    const value = route.query.status
    return isStatusFilter(value) ? value : ''
  },
  set(value: string) {
    if (props.project) projectStatus.value = value
    else void router.replace({ query: { ...route.query, status: value || undefined } })
  },
})
const priority = shallowRef('')
const memberFilter = shallowRef('')
const detailQuery = computed(() =>
  props.project ? undefined : { from: 'issues', status: status.value || undefined },
)
const query = computed(() => search.value.trim().toLocaleLowerCase())
const active = computed(() =>
  Boolean(query.value || status.value || priority.value || memberFilter.value),
)
const members = computed(() => memberFilterOptions(issues.data.value ?? [], workspace.user))
const filtered = computed(() =>
  [...(issues.data.value ?? [])]
    .filter((bug) => {
      const contents = [
        `#${bug.number}`,
        bug.description,
        bug.reporter,
        bug.module,
        bug.version,
        projectNames.value?.get(bug.project_id),
      ]
        .join(' ')
        .toLocaleLowerCase()
      const matchesStatus =
        !status.value ||
        (status.value === OPEN_STATUS_FILTER
          ? bug.status !== 'closed'
          : bug.status === status.value)
      return (
        (!query.value || contents.includes(query.value)) &&
        matchesStatus &&
        (!priority.value || String(bug.priority) === priority.value) &&
        (!memberFilter.value || String(bug.reporter_id) === memberFilter.value)
      )
    })
    .sort((a, b) => b.updated_at.localeCompare(a.updated_at) || b.number - a.number),
)
const emptyStatus = computed(() => {
  const value = status.value
  return !props.project &&
    !query.value &&
    !priority.value &&
    !memberFilter.value &&
    isStatusFilter(value)
    ? statusFilterLabel(value)
    : ''
})
const previewEmpty = computed(
  () =>
    Boolean(props.project && workspace.user?.admin && !workspace.user.preview) &&
    issues.data.value?.length === 0 &&
    !active.value,
)
const emptyTitle = computed(() => {
  if (emptyStatus.value) return `没有${emptyStatus.value}的问题`
  if (active.value) return '没有匹配的问题'
  return props.project ? '这个项目还没有问题' : '还没有问题'
})
function reset() {
  search.value = ''
  status.value = ''
  priority.value = ''
  memberFilter.value = ''
}
</script>

<template>
  <div :class="{ page: !project }">
    <header v-if="!project" class="page-head">
      <div>
        <h1 id="workspace-issues-title">问题列表</h1>
        <p class="quiet">所有可见项目</p>
      </div>
      <button class="button button-secondary" type="button" :disabled="reloading" @click="refresh">
        <RefreshCw :size="15" /> 刷新
      </button>
    </header>
    <section
      class="panel"
      :aria-labelledby="project ? 'issues-title' : 'workspace-issues-title'"
      data-od-id="issue-list"
    >
      <div v-if="project" class="panel-head">
        <div>
          <h2 id="issues-title">问题列表</h2>
          <p v-if="issues.data.value" class="quiet small" role="status">
            显示 {{ filtered.length }} / {{ issues.data.value.length }} 条
          </p>
        </div>
        <button
          class="button button-secondary"
          type="button"
          :disabled="reloading"
          @click="refresh"
        >
          <RefreshCw :size="15" /> 刷新
        </button>
      </div>
      <AsyncState
        :pending="pending && !issues.data.value"
        :error="error"
        label="正在加载问题…"
        @retry="refresh"
      />
      <template v-if="issues.data.value && !error">
        <IssueFilters
          v-model:search="search"
          v-model:status="status"
          v-model:priority="priority"
          v-model:member="memberFilter"
          :members="members"
          :active="active"
          :result-count="project ? undefined : filtered.length"
          @reset="reset"
        />
        <IssueList
          v-if="filtered.length"
          :issues="filtered"
          :project-names="projectNames"
          :detail-query="detailQuery"
        />
        <div v-else class="empty-state">
          <span class="icon-tile"
            ><SearchX v-if="active" :size="22" /><Inbox v-else :size="22"
          /></span>
          <h3>{{ emptyTitle }}</h3>
          <p v-if="emptyStatus" class="quiet">
            {{
              status === OPEN_STATUS_FILTER
                ? '当前可见项目里没有未关闭的问题。'
                : '当前可见项目里没有处于这个状态的问题。'
            }}
          </p>
          <p v-else-if="active" class="quiet">试试其他关键词，或清除筛选查看全部问题。</p>
          <p v-else-if="previewEmpty" class="quiet">可以先预览主分支，发现问题后再提交。</p>
          <p v-else-if="project" class="quiet">发现问题时，描述发生了什么，并按需附上截图。</p>
          <p v-else class="quiet">当前可见项目还没有提交的问题。</p>
          <button
            v-if="active && project"
            class="button button-secondary"
            type="button"
            @click="reset"
          >
            清空筛选
          </button>
          <div v-else-if="project" class="inline-actions">
            <RouterLink
              v-if="previewEmpty"
              class="button button-primary"
              :to="{ name: 'project-preview', params: { pid: project.id } }"
              ><Eye :size="15" /> 预览项目</RouterLink
            >
            <RouterLink
              class="button button-secondary"
              :to="{ name: 'report', params: { pid: project.id } }"
              ><Plus :size="15" /> 提交问题</RouterLink
            >
          </div>
        </div>
      </template>
    </section>
  </div>
</template>

<style scoped>
.empty-state > .inline-actions {
  margin-top: 6px;
}
</style>
