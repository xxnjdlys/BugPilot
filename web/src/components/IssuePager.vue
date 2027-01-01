<script setup lang="ts">
import { ChevronLeft, ChevronRight } from 'lucide-vue-next'
import { computed, useTemplateRef } from 'vue'
import { PAGE_SIZES, type PageSize, buildPageItems, isPageSize } from '../pagination'

const { page, pageSize, total, pending } = defineProps<{
  page: number
  pageSize: PageSize
  total: number
  pending: boolean
}>()
const emit = defineEmits<{
  'update:page': [page: number]
  'update:pageSize': [size: PageSize]
}>()
const controls = useTemplateRef('controls')

const totalPages = computed(() => Math.max(1, Math.ceil(total / pageSize)))
const safePage = computed(() => Math.min(Math.max(1, page), totalPages.value))
const rangeStart = computed(() => (safePage.value - 1) * pageSize + 1)
const rangeEnd = computed(() => Math.min(safePage.value * pageSize, total))
const items = computed(() => buildPageItems(safePage.value, totalPages.value))

function scrollPanelTop() {
  controls.value?.closest('.panel')?.scrollIntoView?.({ block: 'start' })
}

function goTo(target: number) {
  if (pending || target < 1 || target > totalPages.value || target === safePage.value) return
  scrollPanelTop()
  emit('update:page', target)
}

function changeSize(event: Event) {
  const target = event.target
  if (!(target instanceof HTMLSelectElement)) return
  const nextSize = Number(target.value)
  if (!isPageSize(nextSize) || nextSize === pageSize) return
  scrollPanelTop()
  emit('update:pageSize', nextSize)
}
</script>

<template>
  <nav v-if="total > 0" ref="controls" class="issue-pager" aria-label="问题列表分页">
    <div class="pager-meta">
      <span class="small quiet mono pager-range" role="status">
        第 {{ rangeStart }}–{{ rangeEnd }} 条，共 {{ total }} 条
      </span>
      <label class="pager-size">
        <select
          class="input pager-size-select"
          aria-label="每页显示条数"
          :value="String(pageSize)"
          :disabled="pending"
          @change="changeSize"
        >
          <option v-for="option in PAGE_SIZES" :key="option" :value="String(option)">
            {{ option }} 条 / 页
          </option>
        </select>
      </label>
    </div>
    <div class="pager-nav">
      <button
        type="button"
        class="button button-secondary pager-step"
        :disabled="pending || safePage <= 1"
        @click="goTo(safePage - 1)"
      >
        <ChevronLeft :size="15" /> 上一页
      </button>
      <div class="pager-pages">
        <template v-for="item in items" :key="item">
          <span v-if="typeof item !== 'number'" class="pager-ellipsis mono" aria-hidden="true">
            …
          </span>
          <button
            v-else
            type="button"
            class="button button-secondary mono pager-page"
            :class="{ 'is-current': item === safePage }"
            :disabled="pending && item !== safePage"
            :aria-label="`第 ${item} 页`"
            :aria-current="item === safePage ? 'page' : undefined"
            @click="goTo(item)"
          >
            {{ item }}
          </button>
        </template>
      </div>
      <span class="small quiet mono pager-mobile-status" aria-hidden="true">
        第 {{ safePage }} / {{ totalPages }} 页
      </span>
      <button
        type="button"
        class="button button-secondary pager-step"
        :disabled="pending || safePage >= totalPages"
        @click="goTo(safePage + 1)"
      >
        下一页 <ChevronRight :size="15" />
      </button>
    </div>
  </nav>
</template>

<style scoped>
.issue-pager {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px 16px;
  padding: 12px 16px;
  border-top: 2px solid var(--ink);
}
.pager-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
}
.pager-size {
  display: inline-flex;
  align-items: center;
}
.pager-size-select {
  width: auto;
  min-height: 36px;
  padding: 5px 34px 5px 11px;
  font-size: 14px;
  font-weight: 700;
}
.pager-nav {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.pager-pages {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.pager-page {
  min-width: 36px;
  padding-inline: 10px;
}
.pager-page.is-current,
.pager-page.is-current:hover:not(:disabled):not([aria-disabled='true']),
.pager-page.is-current:active:not(:disabled):not([aria-disabled='true']) {
  background: var(--yellow);
  border-color: var(--ink);
  color: var(--ink);
  font-weight: 800;
  box-shadow: 2px 2px 0 #111;
  transform: none;
  cursor: default;
}
.pager-ellipsis {
  display: inline-grid;
  place-items: center;
  min-width: 24px;
  color: var(--dim);
  font-weight: 700;
  user-select: none;
}
.pager-mobile-status {
  display: none;
  font-weight: 700;
}
@media (max-width: 640px) {
  .issue-pager {
    flex-direction: column-reverse;
    align-items: stretch;
    gap: 10px;
    padding: 12px;
  }
  .pager-nav {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: center;
    gap: 8px;
  }
  .pager-pages {
    display: none;
  }
  .pager-mobile-status {
    display: block;
    text-align: center;
  }
  .pager-meta {
    justify-content: space-between;
  }
  .pager-size-select {
    min-height: 44px;
    font-size: 14px;
  }
}
</style>
