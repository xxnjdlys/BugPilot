<script setup lang="ts">
import { ChevronLeft, ChevronRight } from 'lucide-vue-next'
import { useTemplateRef } from 'vue'
import { scrollPanelIfOutOfView } from '../pagination'

defineProps<{ page: number; hasNext: boolean; pending: boolean }>()
const emit = defineEmits<{ previous: []; next: [] }>()
const controls = useTemplateRef('controls')
function turn(forward: boolean) {
  scrollPanelIfOutOfView(controls.value)
  if (forward) emit('next')
  else emit('previous')
}
</script>

<template>
  <nav v-if="page > 1 || hasNext" ref="controls" class="pager" aria-label="列表分页">
    <button
      type="button"
      class="button button-secondary"
      :disabled="pending || page === 1"
      @click="turn(false)"
    >
      <ChevronLeft :size="15" /> 上一页
    </button>
    <span class="small quiet" role="status">第 {{ page }} 页</span>
    <button
      type="button"
      class="button button-secondary"
      :disabled="pending || !hasNext"
      @click="turn(true)"
    >
      下一页 <ChevronRight :size="15" />
    </button>
  </nav>
</template>

<style scoped>
.pager {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 12px;
  border-top: 1px solid var(--border);
}
</style>
