<script setup lang="ts">
import { Check } from 'lucide-vue-next'
import { computed } from 'vue'

const stages = [
  ['queued', '排队'],
  ['building', '构建'],
  ['uploading', '出码'],
  ['ready', '就绪'],
] as const
const props = defineProps<{ stage: Exclude<(typeof stages)[number][0], 'ready'> }>()
const stageIndex = computed(() => stages.findIndex(([stage]) => stage === props.stage))
</script>

<template>
  <ol class="preview-progress" aria-label="微信预览阶段">
    <li
      v-for="([step, label], index) in stages"
      :key="step"
      class="preview-step"
      :class="{ 'step-completed': index < stageIndex, 'step-running': step === props.stage }"
      :aria-current="step === props.stage ? 'step' : undefined"
    >
      <span class="step-mark" aria-hidden="true"
        ><Check v-if="index < stageIndex" :size="10"
      /></span>
      {{ label }}
    </li>
  </ol>
</template>

<style scoped lang="scss">
.preview-progress {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  overflow: hidden;
  border: 2px solid var(--ink);
  border-radius: var(--r);
  background: var(--bg);
}
.preview-step {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 8px 3px;
  color: var(--ink-2);
  font-size: 13px;
  font-weight: 650;
}
.preview-step + .preview-step {
  border-left: 1px solid var(--ink);
}
.step-running {
  background: var(--cyan);
  color: var(--ink);
}
.step-running:first-child {
  background: var(--surface);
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
.step-running .step-mark {
  background: var(--yellow);
}
.step-completed .step-mark {
  color: var(--surface);
  background: var(--ink);
}
</style>
