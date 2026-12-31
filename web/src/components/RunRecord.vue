<script setup lang="ts">
import { ChevronDown, GitBranch, Terminal } from 'lucide-vue-next'
import { RouterLink } from 'vue-router'
import type { Run } from '../api'
import { dateText, runStageLabel, runStatus, runTarget } from '../presentation'

defineProps<{ run: Run; projectName?: string; issueLink?: boolean; manuallyMerged?: boolean }>()
const tones: Record<string, string> = {
  queued: 'badge-more',
  running: 'badge-fixing',
  starting: 'badge-fixing',
  building: 'badge-fixing',
  uploading: 'badge-fixing',
  ready: 'badge-positive',
  modified: 'badge-positive',
  waiting: 'badge-more',
  merged: 'badge-positive',
  failed: 'badge-negative',
  stopped: 'badge-manual',
  more: 'badge-more',
  manual: 'badge-manual',
  interrupted: 'badge-negative',
}
function errorTitle(run: Run) {
  if (run.result === 'waiting') return '等待原因'
  if (run.stage === 'merge' && run.result !== 'merged') return '未自动合入原因'
  return '失败原因'
}
</script>

<template>
  <article class="run-record">
    <div v-if="issueLink" class="run-link-area">
      <RouterLink class="text-link" :to="runTarget(run)"
        >{{ projectName ?? run.project_id }} ·
        {{ run.number == null ? '项目预览' : `问题 #${run.number}` }}</RouterLink
      >
    </div>
    <details>
      <summary class="run-summary">
        <span class="run-title"
          ><Terminal :size="17" /><span
            ><strong class="mono">运行 #{{ run.id }}</strong>
            <!-- 发布复测时附了安装包：在阶段名后标出来。 -->
            <small class="quiet">{{
              (run.apk || run.ipa) && run.stage === 'release'
                ? `${runStageLabel(run)} · 附安装包`
                : runStageLabel(run)
            }}</small></span
          ></span
        >
        <time class="mono quiet small run-date" :datetime="run.started_at">{{
          dateText(run.started_at, true)
        }}</time>
        <span class="badge" :class="manuallyMerged ? 'badge-positive' : tones[run.result]"
          ><span class="badge-dot" aria-hidden="true"></span
          >{{ manuallyMerged ? '已手动合入' : runStatus(run) }}</span
        >
        <ChevronDown class="run-chevron quiet" :size="16" />
      </summary>
      <div class="run-details stack">
        <div class="run-meta small quiet">
          <span v-if="run.branch" class="mono"><GitBranch :size="14" /> {{ run.branch }}</span
          ><span v-if="run.finished_at"
            >结束于
            <time class="mono" :datetime="run.finished_at">{{
              dateText(run.finished_at, true)
            }}</time></span
          >
        </div>
        <section v-if="run.summary">
          <h3>
            {{
              run.stage === 'preview' || run.stage === 'wechat' || run.stage === 'build'
                ? '预览信息'
                : run.stage === 'merge'
                  ? '合并结果'
                  : run.stage === 'release'
                    ? '测试版本'
                    : '修复摘要'
            }}
          </h3>
          <p class="pre-wrap">{{ run.summary }}</p>
        </section>
        <section v-if="run.analysis">
          <h3>分析</h3>
          <p class="pre-wrap">{{ run.analysis }}</p>
        </section>
        <section v-if="run.tests.length">
          <h3>验证记录</h3>
          <ul>
            <li v-for="(item, index) in run.tests" :key="index" class="pre-wrap mono">
              {{ item }}
            </li>
          </ul>
        </section>
        <section v-if="run.commits.length">
          <h3>本地提交</h3>
          <ul>
            <li v-for="(item, index) in run.commits" :key="index" class="pre-wrap mono">
              {{ item }}
            </li>
          </ul>
        </section>
        <section
          v-if="run.error"
          :class="{ 'inline-error': run.result !== 'waiting' && !manuallyMerged }"
        >
          <h3>{{ manuallyMerged ? '此前未自动合入的原因' : errorTitle(run) }}</h3>
          <p class="pre-wrap">{{ run.error }}</p>
        </section>
        <slot />
        <p
          v-if="
            !run.summary && !run.analysis && !run.error && !run.tests.length && !run.commits.length
          "
          class="quiet small"
        >
          这次运行尚未提供进一步结果。
        </p>
      </div>
    </details>
  </article>
</template>

<style scoped lang="scss">
.run-record + .run-record {
  border-top: 1px solid var(--border);
}
.run-link-area {
  padding: 11px 16px 0;
  font-size: 13px;
  overflow-wrap: anywhere;
}
.run-summary {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto auto;
  align-items: center;
  gap: 12px;
  min-height: 58px;
  padding: 9px 16px;
  cursor: pointer;
  list-style: none;
}
.run-summary::-webkit-details-marker {
  display: none;
}
.run-summary:hover {
  background: var(--subtle);
}
.run-title {
  display: flex;
  gap: 9px;
  align-items: center;
}
.run-title span {
  display: grid;
}
.run-title svg {
  color: var(--muted);
}
.run-title small {
  font-size: 12px;
}
details[open] .run-chevron {
  transform: rotate(180deg);
}
.run-details {
  padding: 12px 16px 17px;
  background: var(--bg);
  border-top: 2px solid var(--ink);
  overflow-wrap: anywhere;
}
.run-details h3 {
  margin-bottom: 3px;
}
.run-details ul {
  padding-left: 18px;
  margin: 0;
}
.run-meta {
  display: flex;
  gap: 13px;
  flex-wrap: wrap;
}
@media (max-width: 520px) {
  .run-summary {
    gap: 6px 8px;
    grid-template-columns: minmax(0, 1fr) auto auto;
  }
  .run-date {
    grid-row: 2;
    grid-column: 1 / -1;
  }
}
</style>
