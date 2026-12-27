<script setup lang="ts">
import { GitBranch, GitFork } from 'lucide-vue-next'
import { computed } from 'vue'
import type { Repo } from '../api'

defineProps<{
  repos: Repo[]
  added?: string[]
  primary?: string | undefined
  origins?: Record<string, string | undefined> | undefined
  disabled: boolean
}>()
const selected = defineModel<string[]>({ required: true })
const allowSharing = defineModel<boolean>('allowSharing')
const allowModel = defineModel<boolean>('allowModel')
const selectedSet = computed(() => new Set(selected.value))
function toggle(path: string) {
  selected.value = selectedSet.value.has(path)
    ? selected.value.filter((item) => item !== path)
    : [...selected.value, path]
}
</script>

<template>
  <div class="stack">
    <p class="quiet small">只能关联已在本机登记的 Git 仓库。主仓库不可取消，最多关联 20 个。</p>
    <ul v-if="repos.length" class="repos">
      <li v-for="repo in repos" :key="repo.path" class="repo-item">
        <label class="repo-check">
          <input
            type="checkbox"
            :checked="selectedSet.has(repo.path)"
            :disabled="
              disabled ||
              repo.path === primary ||
              (!selectedSet.has(repo.path) && selected.length >= 20)
            "
            @change="toggle(repo.path)"
          />
          <span class="repo-summary"
            ><strong>{{ repo.name }}</strong
            ><small class="mono quiet">{{ repo.path }}</small>
            <small v-if="origins?.[repo.path]" class="quiet"
              >来自项目 {{ origins[repo.path] }}</small
            >
            <small v-if="repo.verify === 'agent'" class="quiet">Agent 自行验证</small>
          </span>
          <span v-if="repo.path === primary" class="badge">主仓库</span>
        </label>
        <details v-if="selectedSet.has(repo.path)" class="repo-info">
          <summary><GitFork :size="14" /> 查看仓库检测</summary>
          <div class="repo-details stack">
            <p>
              <span v-if="repo.stack">{{ repo.stack }} · </span><GitBranch :size="14" />
              <code class="mono">{{ repo.branch }}</code>
            </p>
            <div v-if="repo.managers.length">
              <strong>工具链</strong>
              <ul>
                <li v-for="name in repo.managers" :key="name" class="pre-wrap mono">{{ name }}</li>
              </ul>
            </div>
            <div v-if="repo.guides.length">
              <strong>项目约定</strong>
              <ul>
                <li v-for="name in repo.guides" :key="name" class="pre-wrap mono">{{ name }}</li>
              </ul>
            </div>
            <div v-if="repo.checks.length">
              <strong>验证命令</strong>
              <ul>
                <li v-for="name in repo.checks" :key="name" class="pre-wrap mono">{{ name }}</li>
              </ul>
            </div>
            <div v-if="repo.verify === 'agent'">
              <strong>验证</strong>
              <p class="quiet">由 Agent 自行执行，BugPilot 不做独立验证。</p>
              <ul v-if="repo.unverified?.length">
                <li v-for="name in repo.unverified" :key="name" class="pre-wrap">
                  {{ name }}
                </li>
              </ul>
            </div>
            <div v-if="repo.blockers.length" class="inline-error">
              <strong>阻塞项</strong>
              <ul>
                <li v-for="name in repo.blockers" :key="name" class="pre-wrap">{{ name }}</li>
              </ul>
            </div>
          </div>
        </details>
      </li>
    </ul>
    <p v-else class="quiet">
      没有已登记仓库。请在本机 Git 仓库运行 <code class="mono">bugpilot init</code>。
    </p>
    <div v-if="added?.length" class="stack repo-consent">
      <strong>确认新增仓库</strong>
      <ul>
        <li v-for="path in added" :key="path" class="mono pre-wrap">
          {{ path }} · {{ origins?.[path] }}
        </li>
      </ul>
      <label class="setting-toggle"
        ><input v-model="allowSharing" type="checkbox" /><span
          >允许以上仓库由多个项目独立使用。原项目暂停不会阻止本项目修复。</span
        ></label
      >
      <label class="setting-toggle"
        ><input v-model="allowModel" type="checkbox" /><span
          >允许自动修复向所选模型服务商发送以上仓库的源码片段、规范、问题、评论和截图，可能产生费用。</span
        ></label
      >
    </div>
  </div>
</template>

<style scoped lang="scss">
.repos {
  list-style: none;
  padding: 0;
  margin: 0;
  border: 2px solid var(--ink);
  border-radius: var(--r-c);
  background: var(--surface);
}
.repo-item {
  padding: 10px 12px;
}
.repo-item + .repo-item {
  border-top: 1px solid var(--border);
}
.repo-check {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  gap: 8px;
  align-items: center;
  min-height: 37px;
}
.repo-consent {
  overflow-wrap: anywhere;
}
.repo-consent label {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 9px;
}
.repo-consent input,
.repo-check input {
  width: 18px;
  height: 18px;
  accent-color: var(--accent);
}
.repo-summary {
  display: grid;
  overflow-wrap: anywhere;
}
.repo-info {
  margin: 5px 0 2px 27px;
  color: var(--muted);
  font-size: 13px;
}
.repo-info summary {
  cursor: pointer;
  min-height: 25px;
}
.repo-details {
  margin-top: 5px;
  gap: 6px;
  overflow-wrap: anywhere;
}
.repo-details ul {
  margin: 0;
  padding-left: 17px;
}
</style>
