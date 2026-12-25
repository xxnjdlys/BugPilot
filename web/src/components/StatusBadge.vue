<script setup lang="ts">
import { computed, onUnmounted, shallowRef, watch } from 'vue'
import type { Bug } from '../api'
import { statusLabels } from '../presentation'

const props = defineProps<{ status: Bug['status'] }>()
const label = computed(() => statusLabels[props.status])
const chars = computed(() => [...label.value])
const stamping = shallowRef(false)
let timer: ReturnType<typeof setTimeout> | undefined
watch(
  () => props.status,
  () => {
    stamping.value = true
    if (timer) clearTimeout(timer)
    timer = setTimeout(
      () => {
        stamping.value = false
      },
      chars.value.length * 70 + 240,
    )
  },
)
onUnmounted(() => {
  if (timer) clearTimeout(timer)
})
</script>

<template>
  <span class="badge" :class="`badge-${status}`" role="status" :aria-label="label"
    ><span class="badge-dot" aria-hidden="true"></span
    ><span v-if="stamping" class="stamp-chars" aria-hidden="true"
      ><b v-for="(char, index) in chars" :key="index" :style="`--i:${index}`">{{ char }}</b></span
    ><span v-else aria-hidden="true">{{ label }}</span></span
  >
</template>
