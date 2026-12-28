<script setup lang="ts">
import { shallowRef, watch } from 'vue'
import { ChevronRight } from 'lucide-vue-next'
import { RouterLink } from 'vue-router'
import type { LocationQueryRaw } from 'vue-router'
import type { Bug } from '../api'
import { dateText, issueTitle, priorityLabels } from '../presentation'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<{
  issues: Bug[]
  projectNames?: ReadonlyMap<string, string> | undefined
  detailQuery?: LocationQueryRaw | undefined
}>()

function issueKey(issue: Bug) {
  return `${issue.project_id}:${issue.number}`
}

function issueMeta(issue: Bug) {
  return [issue.module, issue.reporter].filter(Boolean).join(' · ')
}

const flashing = shallowRef<ReadonlySet<string>>(new Set())
const prevStatus = new Map<string, Bug['status']>()
let flashTimer: ReturnType<typeof setTimeout> | undefined
watch(
  () => props.issues,
  (issues) => {
    const changed = new Set<string>()
    for (const issue of issues) {
      const key = issueKey(issue)
      const before = prevStatus.get(key)
      prevStatus.set(key, issue.status)
      if (before !== undefined && before !== issue.status) changed.add(key)
    }
    if (!changed.size) return
    flashing.value = changed
    if (flashTimer) clearTimeout(flashTimer)
    flashTimer = setTimeout(() => {
      flashing.value = new Set()
    }, 900)
  },
)
</script>

<template>
  <div class="issue-list">
    <div class="issue-grid issue-labels" aria-hidden="true">
      <span>编号</span><span>问题</span><span>状态</span><span>优先级</span><span>更新时间</span>
    </div>
    <ul class="issue-items" aria-label="问题列表">
      <li v-for="issue in issues" :key="issueKey(issue)">
        <RouterLink
          :to="{
            name: 'issue',
            params: { pid: issue.project_id, number: issue.number },
            query: detailQuery ?? {},
          }"
          class="issue-grid issue-row"
          :class="{ 'is-flash': flashing.has(issueKey(issue)) }"
        >
          <span class="mono issue-id">#{{ issue.number }}</span>
          <div class="issue-main">
            <strong>{{ issueTitle(issue.description) }}</strong>
            <span v-if="projectNames" class="quiet small">
              <b class="issue-project">{{ projectNames.get(issue.project_id) }}</b>
              {{ issueMeta(issue) ? ` · ${issueMeta(issue)}` : '' }}
            </span>
            <span v-else class="quiet small">{{ issueMeta(issue) }}</span>
          </div>
          <StatusBadge :status="issue.status" />
          <span
            class="priority"
            :class="`priority-${issue.priority}`"
            :title="priorityLabels[issue.priority]"
            :aria-label="`优先级 P${issue.priority}，${priorityLabels[issue.priority]}`"
            >P{{ issue.priority }}</span
          >
          <time class="small quiet mono issue-time" :datetime="issue.updated_at">{{
            dateText(issue.updated_at)
          }}</time>
          <ChevronRight class="quiet issue-chevron" :size="15" />
        </RouterLink>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.issue-items {
  list-style: none;
  margin: 0;
  padding: 0;
}
.issue-grid {
  display: grid;
  grid-template-columns: 62px minmax(0, 1fr) 94px 60px 106px 16px;
  align-items: center;
  padding-inline: 16px;
  gap: 12px;
}
.issue-labels {
  color: var(--dim);
  background: var(--surface);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.08em;
  min-height: 36px;
}
.issue-row {
  border-top: 1.5px solid var(--ink);
  padding-block: 10px;
  min-height: 56px;
}
.issue-items li:first-child .issue-row {
  border-top: 0;
}
.issue-row:hover {
  background: var(--yellow-soft);
}
.issue-id {
  color: var(--dim);
  font-weight: 800;
}
.issue-main {
  min-width: 0;
  display: grid;
}
.issue-main strong,
.issue-main span {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.issue-project {
  color: var(--ink);
}
@media (max-width: 920px) {
  .issue-grid {
    grid-template-columns: 48px minmax(0, 1fr) 91px 38px 93px 13px;
    gap: 8px;
  }
}
@media (max-width: 580px) {
  .issue-labels {
    display: none;
  }
  .issue-row {
    grid-template-columns: minmax(0, 1fr) auto auto auto;
    gap: 5px 9px;
    padding: 10px 12px;
  }
  .issue-main {
    grid-column: 1 / 4;
    grid-row: 1;
  }
  .issue-main strong {
    display: -webkit-box;
    white-space: normal;
    overflow-wrap: anywhere;
    -webkit-box-orient: vertical;
    -webkit-line-clamp: 2;
  }
  .issue-id {
    grid-column: 1;
    grid-row: 2;
  }
  .issue-chevron {
    grid-column: 4;
    grid-row: 1;
  }
  .issue-time {
    grid-column: 4;
    grid-row: 2;
    font-size: 10px;
  }
  .issue-list li:first-child .issue-row {
    border-top: 0;
  }
}
</style>
