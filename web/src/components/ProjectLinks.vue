<script setup lang="ts">
import { Copy } from 'lucide-vue-next'
import { computed, shallowRef } from 'vue'
import type { Project } from '../api'
import { copyText, projectLinks } from '../presentation'

const props = defineProps<{ project: Project }>()
const links = computed(() => projectLinks(props.project))
const status = shallowRef('')

async function copy(label: string, url: string) {
  status.value = (await copyText(url)) ? `已复制${label}。` : `无法访问剪贴板，请手动复制${label}。`
}
</script>

<template>
  <section class="project-links inset stack" aria-label="分享项目链接">
    <h3>项目链接</h3>
    <div v-for="link in links" :key="link.url" class="share-row">
      <div class="share-address">
        <strong>{{ link.label }}</strong>
        <a class="mono" :href="link.url" target="_blank" rel="noreferrer">{{ link.url }}</a>
      </div>
      <button
        type="button"
        class="button button-secondary"
        :aria-label="`复制${link.label}`"
        @click="copy(link.label, link.url)"
      >
        <Copy :size="15" aria-hidden="true" /> 复制
      </button>
    </div>
    <p v-if="status" class="quiet small" role="status">{{ status }}</p>
  </section>
</template>

<style scoped lang="scss">
.project-links {
  border-top: 1px solid var(--border);
}
h3 {
  font-size: 15px;
}
.share-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 12px;
  align-items: center;
}
.share-address {
  display: grid;
  gap: 4px;
  font-size: 13px;
}
.share-address a {
  color: var(--accent);
  overflow-wrap: anywhere;
  user-select: all;
}
.share-address a:hover {
  text-decoration: underline;
}
</style>
