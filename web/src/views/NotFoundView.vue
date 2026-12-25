<script setup lang="ts">
import { ArrowLeft } from 'lucide-vue-next'
import { RouterLink } from 'vue-router'
</script>

<template>
  <div class="page page-narrow">
    <section class="panel nf" aria-labelledby="nf-title">
      <span class="nf-code" aria-hidden="true">404</span>
      <h1 id="nf-title">找不到这个页面</h1>
      <p class="quiet">链接可能已失效。返回工作台可以查看你有权访问的项目。</p>
      <RouterLink :to="{ name: 'dashboard' }" class="button button-primary"
        ><ArrowLeft :size="16" /> 返回工作台</RouterLink
      >
    </section>
  </div>
</template>

<style scoped>
.nf {
  display: grid;
  gap: 12px;
  justify-items: start;
  max-width: 60ch;
  padding: 28px 20px 32px;
}
.nf-code {
  font:
    800 clamp(96px, 12vw, 132px) / 0.95 var(--font-black),
    sans-serif;
  letter-spacing: -0.03em;
  color: var(--ink);
}
</style>
