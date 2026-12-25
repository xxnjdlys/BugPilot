<script setup lang="ts">
import { Check, X } from 'lucide-vue-next'
import type { BuildPhase } from '../buildPlatforms'

// 端切换与阶段条同一套语法：一个外框、格与格之间一竖线。
defineProps<{
  phases: BuildPhase[]
  /** 当前高亮的下标；没有进行中的阶段时为空 */
  current: number | null
  failed: boolean
  label: string
}>()
</script>

<template>
  <ol class="phase-strip" :aria-label="label">
    <li
      v-for="(phase, index) in phases"
      :key="phase.key"
      class="phase-step"
      :class="{
        'step-done': current != null && index < current,
        'step-running': index === current && !failed,
        'step-failed': index === current && failed,
        'step-first': index === 0,
        'step-last': index === phases.length - 1,
      }"
      :aria-current="index === current ? 'step' : undefined"
    >
      <span class="step-mark" aria-hidden="true">
        <X v-if="index === current && failed" :size="10" />
        <Check v-else-if="current != null && index < current" :size="10" />
      </span>
      <span class="step-full">{{ phase.full }}</span>
      <span v-if="phase.short" class="step-short">{{ phase.short }}</span>
    </li>
  </ol>
</template>

<style scoped lang="scss">
.phase-strip {
  display: grid;
  grid-auto-flow: column;
  grid-auto-columns: minmax(0, 1fr);
  overflow: hidden;
  border: 2px solid var(--ink);
  border-radius: var(--r);
  background: var(--bg);
}
.phase-step {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 37px;
  padding: 4px 3px;
  color: var(--ink-2);
  font-size: 13px;
  font-weight: 650;
  white-space: nowrap;
}
.phase-step + .phase-step {
  border-left: 1px solid var(--ink);
}
.step-mark {
  display: grid;
  place-items: center;
  width: 13px;
  height: 13px;
  flex: none;
  border: 1px solid var(--ink);
  border-radius: 2px;
  background: var(--surface);
}
.step-running {
  background: var(--cyan);
  color: var(--ink);
}
.step-running .step-mark {
  background: var(--yellow);
}
.step-running.step-first {
  background: var(--surface);
}
// 就绪停在最后一格：黄底，格子里是实心方块。
.step-running.step-last {
  background: var(--yellow);
}
.step-running.step-last .step-mark {
  color: var(--surface);
  background: var(--ink);
}
.step-done .step-mark {
  color: var(--surface);
  background: var(--ink);
}
// 失败停在出错的那一格：红字，格子里是粉底叉号。
.step-failed {
  background: var(--surface);
  color: var(--red-ink);
}
.step-failed .step-mark {
  color: var(--ink);
  background: var(--pink);
}
.step-short {
  display: none;
}
@media (max-width: 720px) {
  .phase-step {
    gap: 4px;
    padding-inline: 4px;
    font-size: 12px;
  }
}
@media (max-width: 540px) {
  .phase-step:has(.step-short) .step-full {
    display: none;
  }
  .step-short {
    display: inline;
  }
}
</style>
