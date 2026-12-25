<script setup lang="ts">
import { ArrowRight } from 'lucide-vue-next'
import { computed } from 'vue'
import { RouterLink } from 'vue-router'
import type { Bug, Project } from '../api'
import { flow, statusLabels, sumCounts } from '../presentation'

const props = defineProps<{ projects: Project[] }>()
const emit = defineEmits<{ checkEmpty: [status: Bug['status']] }>()

function statusItems(statuses: readonly Bug['status'][]) {
  return computed(() =>
    statuses.map((status) => {
      const count = sumCounts(props.projects, status)
      const label = statusLabels[status]
      return {
        status,
        count,
        label,
        props: count
          ? { to: { name: 'issues', query: { status } } }
          : { type: 'button', onClick: () => emit('checkEmpty', status) },
      }
    }),
  )
}

const stages = statusItems(flow)
const exceptions = statusItems(['more', 'manual'])
</script>

<template>
  <section class="flow-panel panel" aria-label="缺陷流转统计" data-od-id="issue-flow">
    <div class="flow-top">
      <div>
        <h2>缺陷流转</h2>
        <p class="quiet small">当前可见项目的各阶段问题数</p>
      </div>
    </div>
    <ol class="flow-rail">
      <li v-for="item in stages" :key="item.status">
        <component
          :is="item.count ? RouterLink : 'button'"
          v-bind="item.props"
          class="flow-link"
          :class="`flow-${item.status}`"
          :aria-label="`${item.label}，${item.count} 条问题`"
        >
          <strong class="flow-count">{{ item.count }}</strong>
          <span class="flow-label">{{ item.label }}</span>
          <ArrowRight v-if="item.count" class="flow-arrow" :size="14" aria-hidden="true" />
        </component>
      </li>
    </ol>
    <div class="flow-exceptions">
      <component
        :is="item.count ? RouterLink : 'button'"
        v-for="item in exceptions"
        :key="item.status"
        v-bind="item.props"
        class="flow-extra"
        :class="`flow-${item.status}`"
        :aria-label="`${item.label}，${item.count} 条问题`"
      >
        {{ item.label }}
        <b class="flow-extra-count">{{ item.count }}</b>
        <ArrowRight v-if="item.count" class="flow-arrow" :size="14" aria-hidden="true" />
      </component>
    </div>
  </section>
</template>

<style scoped>
.flow-panel {
  padding: 22px 23px 18px;
}
.flow-top p {
  margin-top: 4px;
}
.flow-rail {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  list-style: none;
  padding: 0;
  margin: 20px 0 0;
  gap: 10px;
}
.flow-link {
  position: relative;
  display: grid;
  gap: 3px;
  justify-items: center;
  align-content: center;
  width: 100%;
  min-height: 88px;
  padding: 13px 6px 10px;
  background: var(--surface);
  border: 2px solid var(--ink);
  border-radius: var(--r-c);
  box-shadow: 2px 2px 0 var(--ink);
}
.flow-arrow {
  color: var(--dim);
  flex: none;
}
.flow-link .flow-arrow {
  position: absolute;
  top: 6px;
  right: 6px;
}
@media (hover: hover) {
  :is(.flow-link, .flow-extra):hover {
    background: var(--yellow-soft);
  }
  :is(.flow-link, .flow-extra):hover .flow-arrow {
    color: var(--ink);
  }
}
:is(.flow-link, .flow-extra):active {
  background: var(--yellow-soft);
  box-shadow: none;
}
.flow-count {
  font:
    800 clamp(26px, 3.2vw, 38px)/1.1 var(--font-black),
    sans-serif;
}
.flow-modified .flow-count,
.flow-retest .flow-count {
  color: var(--amber-ink);
}
.flow-label {
  color: var(--dim);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.04em;
  white-space: nowrap;
}
.flow-exceptions {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 14px;
}
.flow-extra {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  background: var(--surface);
  border: 2px solid var(--ink);
  border-radius: var(--r);
  box-shadow: 2px 2px 0 var(--ink);
  font-size: 12px;
  font-weight: 700;
  color: var(--ink);
}
.flow-extra-count {
  font:
    800 16px/1 var(--font-black),
    sans-serif;
}
.flow-more .flow-extra-count {
  color: var(--amber-ink);
}
.flow-manual .flow-extra-count {
  color: var(--red-ink);
}
@media (max-width: 600px) {
  .flow-panel {
    padding: 17px 14px 14px;
  }
  .flow-rail {
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px;
  }
  .flow-link {
    min-height: 70px;
  }
  .flow-extra {
    min-height: 44px;
  }
  .flow-count {
    font-size: 26px;
  }
  .flow-label {
    font-size: 10px;
  }
}
</style>
