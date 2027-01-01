<script setup lang="ts">
import { Eye, Inbox, Plus, RefreshCw, SearchX } from 'lucide-vue-next'
import { computed, shallowRef, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { api, checked } from '../api'
import type { Project } from '../api'
import AsyncState from '../components/AsyncState.vue'
import IssueFilters from '../components/IssueFilters.vue'
import IssueList from '../components/IssueList.vue'
import IssuePager from '../components/IssuePager.vue'
import { useQuery } from '../composables/useQuery'
import { useVisibleRefresh } from '../composables/useVisibleRefresh'
import { type PageSize, paginationQuery, parsePage, parsePageSize } from '../pagination'
import {
  OPEN_STATUS_FILTER,
  type StatusFilter,
  isStatusFilter,
  memberFilterOptions,
  statusFilterLabel,
} from '../presentation'
import { useWorkspace } from '../stores/workspace'

interface IssueQueryFilters {
  q: string
  status: StatusFilter
  priority?: number
  reporter_id?: number
}

interface IssueRequestKey {
  ids: string[] | null
  pid: string | undefined
  limit: PageSize
  page: number
  filters: IssueQueryFilters | undefined
}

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

const currentPage = shallowRef(parsePage(route.query.page))
const currentPageSize = shallowRef<PageSize>(parsePageSize(route.query.size))

function syncRouteQuery(extraStatus?: StatusFilter) {
  const nextQuery = { ...route.query }
  delete nextQuery.page
  delete nextQuery.size
  if (!props.project && extraStatus !== undefined) {
    if (extraStatus) nextQuery.status = extraStatus
    else delete nextQuery.status
  }
  const paging = paginationQuery(currentPage.value, currentPageSize.value)
  Object.assign(nextQuery, paging)
  const currentPageQuery = Array.isArray(route.query.page) ? route.query.page[0] : route.query.page
  const currentSizeQuery = Array.isArray(route.query.size) ? route.query.size[0] : route.query.size
  const currentStatusQuery = Array.isArray(route.query.status)
    ? route.query.status[0]
    : route.query.status
  if (
    (currentPageQuery ?? undefined) === paging.page &&
    (currentSizeQuery ?? undefined) === paging.size &&
    (props.project || extraStatus === undefined || (currentStatusQuery ?? '') === extraStatus)
  ) {
    return
  }
  void router.replace({ query: nextQuery })
}

watch(
  () => [route.query.page, route.query.size] as const,
  ([queryPage, querySize]) => {
    const nextPage = parsePage(queryPage)
    const nextSize = parsePageSize(querySize)
    if (currentPage.value !== nextPage) currentPage.value = nextPage
    if (currentPageSize.value !== nextSize) currentPageSize.value = nextSize
  },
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
    const normalized: StatusFilter = isStatusFilter(value) ? value : ''
    if (props.project) {
      projectStatus.value = normalized
      return
    }
    currentPage.value = 1
    syncRouteQuery(normalized)
  },
})
const priority = shallowRef('')
const memberFilter = shallowRef('')
const detailQuery = computed(() => {
  const paging = paginationQuery(currentPage.value, currentPageSize.value)
  const base = props.project
    ? paging
    : { from: 'issues', ...(status.value && { status: status.value }), ...paging }
  return Object.keys(base).length ? base : undefined
})
const query = computed(() => search.value.trim().toLowerCase())
const active = computed(() =>
  Boolean(query.value || status.value || priority.value || memberFilter.value),
)
// 一页能装下且位于首页时保留即时筛选。目录计数只用于预判，读完列表以服务端范围为准。
const knownAvailable = shallowRef<number | null>(null)
const reporters = shallowRef<Record<string, string>>({})
watch(
  projectIds,
  () => {
    reporters.value = {}
    knownAvailable.value = null
  },
  { flush: 'sync' },
)
const estimatedAvailable = computed(() => {
  const projects = props.project ? [props.project] : workspace.projects
  return projects.flatMap((item) => Object.values(item.counts)).reduce((sum, n) => sum + n, 0)
})
const large = computed(
  () => (knownAvailable.value ?? estimatedAvailable.value) > currentPageSize.value,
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
const filters = computed<IssueQueryFilters | undefined>(() => {
  if (!large.value || !(delayedQuery.value || status.value || priority.value || memberFilter.value))
    return undefined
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
  limit: currentPageSize.value,
  filters: filters.value,
}))
watch(
  scope,
  (nextScope, prevScope) => {
    if (
      prevScope.ids === null &&
      prevScope.limit === nextScope.limit &&
      prevScope.filters === nextScope.filters
    ) {
      return
    }
    if (currentPage.value !== 1) {
      currentPage.value = 1
      syncRouteQuery()
    }
  },
  { flush: 'sync' },
)

function setPage(nextPage: number) {
  if (currentPage.value === nextPage) return
  currentPage.value = nextPage
  syncRouteQuery()
}

function setPageSize(nextSize: PageSize) {
  if (currentPageSize.value === nextSize) return
  currentPageSize.value = nextSize
  currentPage.value = 1
  syncRouteQuery()
}

const requestKey = computed<IssueRequestKey>((previous) => {
  const next: IssueRequestKey = {
    ...scope.value,
    page: currentPage.value,
  }
  if (
    previous &&
    previous.ids === next.ids &&
    previous.pid === next.pid &&
    previous.limit === next.limit &&
    previous.page === next.page &&
    previous.filters === next.filters
  ) {
    return previous
  }
  return next
})

const issues = useQuery(
  requestKey,
  async (request, signal) => {
    if (!request.ids) return
    const params = {
      query: {
        limit: request.limit,
        ...(request.pid && { project_id: request.pid }),
        ...request.filters,
        ...(request.page > 1 && { page: request.page }),
      },
    }
    return checked(api.GET('/api/bugs', { params, signal }))
  },
  {
    keepPreviousData: (next, prev) => Boolean(next.ids && prev.ids && next.pid === prev.pid),
  },
)
watch(issues.data, (result) => {
  if (!result) return
  reporters.value = result.reporters
  knownAvailable.value = result.available
  const maxPage = Math.max(1, Math.ceil(result.total / currentPageSize.value))
  if (currentPage.value > maxPage) {
    currentPage.value = maxPage
    syncRouteQuery()
  }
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
  priority.value = ''
  memberFilter.value = ''
  status.value = ''
  if (currentPage.value !== 1) {
    currentPage.value = 1
    syncRouteQuery(props.project ? undefined : '')
  }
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
            {{
              active
                ? `匹配 ${total} / ${issues.data.value.available} 条`
                : `共 ${issues.data.value.available} 条`
            }}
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
        <div
          class="issue-results"
          :class="{ 'is-stale': issues.stale.value }"
          :aria-busy="reloading || undefined"
        >
          <IssueList
            v-if="filtered.length"
            :issues="filtered"
            :project-names="projectNames"
            :detail-query="detailQuery"
          />
          <div v-else class="empty-state issues-empty">
            <span class="icon-tile"
              ><SearchX v-if="active" :size="22" /><Inbox v-else :size="22"
            /></span>
            <div class="empty-body">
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
              <div v-if="active && project" class="inline-actions empty-actions">
                <button class="button button-secondary" type="button" @click="reset">
                  清空筛选
                </button>
              </div>
              <div v-else-if="project" class="inline-actions empty-actions">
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
          </div>
        </div>
        <IssuePager
          :page="currentPage"
          :page-size="currentPageSize"
          :total="total"
          @update:page="setPage"
          @update:page-size="setPageSize"
        />
      </template>
    </section>
  </div>
</template>

<style scoped>
.issue-results.is-stale {
  pointer-events: none;
  opacity: 0.6;
  transition: opacity 120ms linear 80ms;
}
.issues-empty {
  grid-template-columns: auto minmax(0, 1fr);
  align-items: start;
  gap: 16px;
  padding: 40px 28px 44px;
}
.issues-empty .icon-tile {
  width: 46px;
  height: 46px;
}
.empty-body {
  display: grid;
  justify-items: start;
  gap: 6px;
  min-width: 0;
}
.empty-body h3 {
  font:
    800 18px/1.35 var(--font-black),
    sans-serif;
}
.empty-actions {
  margin-top: 10px;
}
@media (max-width: 580px) {
  .issues-empty {
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
    padding: 28px 18px 32px;
  }
}
</style>
