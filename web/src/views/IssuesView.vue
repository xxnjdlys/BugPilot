<script setup lang="ts">
import { Eye, Inbox, Plus, RefreshCw, SearchX } from 'lucide-vue-next'
import { computed, shallowRef, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { api, checked } from '../api'
import type { Project } from '../api'
import AsyncState from '../components/AsyncState.vue'
import IssueFilters from '../components/IssueFilters.vue'
import IssueList from '../components/IssueList.vue'
import ListPager from '../components/ListPager.vue'
import { useCursor } from '../composables/useCursor'
import { useQuery } from '../composables/useQuery'
import { useVisibleRefresh } from '../composables/useVisibleRefresh'
import {
  OPEN_STATUS_FILTER,
  type StatusFilter,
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
const search = shallowRef('')
const projectStatus = shallowRef<StatusFilter>('')
const status = computed({
  get() {
    if (props.project) return projectStatus.value
    const value = route.query.status
    return isStatusFilter(value) ? value : ''
  },
  set(value: string) {
    if (props.project) projectStatus.value = isStatusFilter(value) ? value : ''
    else void router.replace({ query: { ...route.query, status: value || undefined } })
  },
})
const priority = shallowRef('')
const memberFilter = shallowRef('')
const detailQuery = computed(() =>
  props.project ? undefined : { from: 'issues', status: status.value || undefined },
)
const query = computed(() => search.value.trim().toLowerCase())
const active = computed(() =>
  Boolean(query.value || status.value || priority.value || memberFilter.value),
)
// 一页能装下时保留即时筛选。目录计数只用于预判，读完列表以服务端范围为准。
const pageSize = 50
const large = shallowRef(false)
const reporters = shallowRef<Record<string, string>>({})
watch(
  projectIds,
  () => {
    reporters.value = {}
    const projects = props.project ? [props.project] : workspace.projects
    large.value =
      projects.flatMap((item) => Object.values(item.counts)).reduce((sum, n) => sum + n, 0) >
      pageSize
  },
  { immediate: true },
)
const members = computed(() => memberFilterOptions(reporters.value, workspace.user))
const delayedQuery = shallowRef('')
watch(query, (text, _, cleanup) => {
  if (!text || !large.value) {
    delayedQuery.value = text
    return
  }
  const timer = window.setTimeout(() => {
    delayedQuery.value = text
  }, 250)
  cleanup(() => window.clearTimeout(timer))
})
const filters = computed(() => {
  if (!large.value || !(delayedQuery.value || status.value || priority.value || memberFilter.value))
    return
  return {
    q: delayedQuery.value,
    status: status.value,
    ...(priority.value && { priority: Number(priority.value) }),
    ...(memberFilter.value && { reporter_id: Number(memberFilter.value) }),
  }
})
const scope = computed(() => ({
  ids: projectIds.value,
  pid: props.project?.id,
  filters: filters.value,
}))
const { cursor, page, first, previous, next } = useCursor<string>(scope)
const issues = useQuery(
  computed(() => ({ ...scope.value, cursor: cursor.value })),
  async (request, signal) => {
    if (!request.ids) return
    const params = {
      query: {
        limit: pageSize,
        ...(request.pid && { project_id: request.pid }),
        ...request.filters,
        ...(request.cursor && { cursor: request.cursor }),
      },
    }
    return checked(api.GET('/api/bugs', { params, signal }))
  },
)
watch(issues.data, (result) => {
  if (!result) return
  reporters.value = result.reporters
  large.value = result.available > pageSize
  if (cursor.value && !result.bugs.length) first()
})
const pending = computed(
  () => (!props.project && workspace.projectsFetching) || issues.pending.value,
)
const reloading = computed(
  () => (!props.project && workspace.projectsLoading) || issues.reloading.value,
)
const error = computed(() => (!props.project && workspace.projectsError) || issues.error.value)
watch(error, (message) => {
  if (message) reporters.value = {}
})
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

const filtered = computed(() => {
  const bugs = issues.data.value?.bugs ?? []
  if (large.value) return bugs
  return bugs.filter((bug) => {
    const contents = [
      `#${bug.number}`,
      bug.description,
      bug.reporter,
      bug.module,
      bug.version,
      projectNames.value?.get(bug.project_id),
    ]
      .join(' ')
      .toLowerCase()
    const matchesStatus =
      !status.value ||
      (status.value === OPEN_STATUS_FILTER ? bug.status !== 'closed' : bug.status === status.value)
    return (
      (!query.value || contents.includes(query.value)) &&
      matchesStatus &&
      (!priority.value || String(bug.priority) === priority.value) &&
      (!memberFilter.value || String(bug.reporter_id) === memberFilter.value)
    )
  })
})
const total = computed(() =>
  large.value ? (issues.data.value?.total ?? 0) : filtered.value.length,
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
    issues.data.value?.available === 0 &&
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
            显示 {{ total }} / {{ issues.data.value.available }} 条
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
      <IssueFilters
        v-if="error ? large && active : issues.data.value || large"
        v-model:search="search"
        v-model:status="status"
        v-model:priority="priority"
        v-model:member="memberFilter"
        :members="members"
        :active="active"
        :result-count="project ? undefined : total"
        @reset="reset"
      />
      <AsyncState
        :pending="pending && !issues.data.value"
        :error="error"
        label="正在加载问题…"
        @retry="refresh"
      />
      <template v-if="issues.data.value && !error">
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
        <ListPager
          :page="page"
          :has-next="Boolean(issues.data.value.next_cursor)"
          :pending="pending"
          @previous="previous"
          @next="next(issues.data.value?.next_cursor)"
        />
      </template>
    </section>
  </div>
</template>

<style scoped>
.empty-state > .inline-actions {
  margin-top: 6px;
}
</style>
