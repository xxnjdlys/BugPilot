<script setup lang="ts">
import { ArrowUpRight, Boxes, FolderGit2, RefreshCw, Terminal, Trash2 } from 'lucide-vue-next'
import { computed, shallowRef } from 'vue'
import { RouterLink } from 'vue-router'
import { api, checked } from '../api'
import type { Project } from '../api'
import { useMutation } from '../composables/useMutation'
import { statusCount } from '../presentation'
import ConfirmDialog from './ConfirmDialog.vue'

defineProps<{ projects: Project[]; admin: boolean }>()
const emit = defineEmits<{ refresh: [] }>()
const removing = shallowRef<Project>()
const remove = useMutation()
let trigger: HTMLButtonElement | undefined
const issueCount = computed(() => {
  const current = removing.value
  return current ? Object.values(current.counts).reduce((sum, n) => sum + n, 0) : 0
})

function askRemove(project: Project, event: MouseEvent) {
  remove.error.value = ''
  trigger = event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : undefined
  removing.value = project
}
function dismissRemove() {
  removing.value = undefined
  trigger?.focus()
  trigger = undefined
}
function removeProject() {
  const project = removing.value
  if (!project) return
  void remove.run(async () => {
    await checked(
      api.DELETE('/api/projects/{pid}', {
        params: { path: { pid: project.id } },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    dismissRemove()
    emit('refresh')
  })
}
</script>

<template>
  <section class="panel" aria-labelledby="projects-title" data-od-id="project-directory">
    <div class="panel-head">
      <div>
        <h2 id="projects-title">项目</h2>
        <p class="quiet small">你可以访问的项目</p>
      </div>
      <span class="badge mono">{{ projects.length }} 个</span>
    </div>
    <ul v-if="projects.length" class="directory">
      <li v-for="project in projects" :key="project.id" class="directory-item">
        <RouterLink
          :to="{ name: 'project', params: { pid: project.id } }"
          class="directory-row"
          :class="{ 'has-remove': admin }"
        >
          <span class="icon-tile"><Boxes :size="18" /></span>
          <div class="directory-name">
            <strong>{{ project.name }}</strong><span class="quiet small">{{
              project.access === 'both' ? '局域网及外网' : '仅局域网'
            }}</span>
          </div>
          <div class="directory-counts">
            <span
              ><strong class="mono">{{ statusCount(project, 'pending') }}</strong> 待处理</span
            ><span
              ><strong class="mono">{{ statusCount(project, 'retest') }}</strong> 待复测</span
            >
          </div>
          <span
            class="badge"
            :class="project.blockers.length && project.enabled ? 'badge-more' : ''"
            >{{ !project.enabled ? '已暂停' : project.blockers.length ? '受阻' : '已启用' }}</span
          >
          <ArrowUpRight class="quiet" :size="16" />
        </RouterLink>
        <button
          v-if="admin"
          class="button button-secondary directory-remove"
          type="button"
          aria-haspopup="dialog"
          :aria-label="`删除项目 ${project.name}`"
          :disabled="remove.pending.value"
          @click="askRemove(project, $event)"
        >
          <Trash2 :size="15" /><span class="remove-label">删除</span>
        </button>
      </li>
    </ul>
    <section v-else class="empty-state projects-empty">
      <span class="icon-tile"><FolderGit2 :size="23" /></span>
      <h3>{{ admin ? '还没有登记项目' : '还没有可访问的项目' }}</h3>
      <p class="quiet">
        {{
          admin
            ? '在安装 BugPilot 的 Mac 上，进入项目的 Git 仓库运行下方命令，完成后刷新项目。'
            : '联系项目管理员，把你添加到对应项目。获得访问权限后，再刷新这里。'
        }}
      </p>
      <code v-if="admin" class="onboard-command mono"
        ><Terminal :size="15" /> "$HOME/.local/bin/bugpilot" init</code
      >
      <button class="button button-secondary" type="button" @click="$emit('refresh')">
        <RefreshCw :size="15" /> 刷新项目
      </button>
    </section>
  </section>
  <ConfirmDialog
    :open="Boolean(removing)"
    title="删除项目"
    :subject="removing?.name"
    confirm-label="确认删除"
    pending-label="正在删除…"
    :danger="true"
    :pending="remove.pending.value"
    :error="remove.error.value"
    @confirm="removeProject"
    @dismiss="dismissRemove"
  >
    <div v-if="removing" class="notice notice-warn">
      <div class="stack">
        <p>
          删除项目 <strong>{{ removing.name }}</strong> ？{{
            issueCount ? `其中的 ${issueCount} 条问题、` : ''
          }}截图、评论和运行记录会被永久删除，成员邀请随即失效，无法恢复。
        </p>
        <p class="small">
          业务仓库不受影响，已有的修复分支和工作树不会自动清理。<template
            v-if="removing.access === 'both'"
            >Cloudflare 外网白名单中的邮箱也不会自动移除。</template
          >
        </p>
      </div>
    </div>
  </ConfirmDialog>
</template>

<style scoped>
.directory {
  list-style: none;
  margin: 0;
  padding: 0;
}
.directory li + li {
  border-top: 1px solid var(--border);
}
.directory-item {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
}
.directory-row {
  display: grid;
  min-width: 0;
  grid-template-columns: auto minmax(0, 1fr) auto auto auto;
  align-items: center;
  gap: 13px;
  padding: 13px 17px;
}
.directory-row.has-remove {
  padding-right: 2px;
}
.directory-row:hover {
  background: var(--subtle);
}
.directory-row .icon-tile {
  width: 36px;
  height: 36px;
}
.directory-name {
  display: grid;
  overflow-wrap: anywhere;
}
.directory-counts {
  display: flex;
  gap: 13px;
  color: var(--muted);
  font-size: 12px;
}
.directory-counts strong {
  color: var(--ink);
}
.directory-remove {
  margin: 0 9px 0 4px;
  white-space: nowrap;
}
@media (max-width: 600px) {
  .directory-counts {
    grid-column: 2 / -1;
    grid-row: 2;
  }
  .directory-row {
    grid-template-columns: auto minmax(0, 1fr) auto auto;
    gap: 6px 10px;
    padding: 10px 13px;
  }
  .directory-row.has-remove {
    padding: 10px 0 10px 13px;
  }
  .directory-remove {
    width: 36px;
    padding: 0;
    margin: 0 6px 0 0;
  }
  .remove-label {
    display: none;
  }
}
</style>
