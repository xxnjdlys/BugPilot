<script setup lang="ts">
import { AlertCircle, LoaderCircle } from 'lucide-vue-next'

defineProps<{ pending?: boolean; error?: string; label?: string }>()
defineEmits<{ retry: [] }>()
</script>

<template>
  <div v-if="pending" class="async-state" role="status">
    <LoaderCircle class="spinner" :size="19" /> {{ label ?? '正在加载…' }}
  </div>
  <div v-else-if="error" class="async-state async-error" role="alert">
    <AlertCircle :size="18" />
    <div>{{ error }}</div>
    <button class="button button-secondary" type="button" @click="$emit('retry')">重试</button>
  </div>
  <slot v-else />
</template>
