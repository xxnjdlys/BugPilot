<script setup lang="ts">
import { Search, SlidersHorizontal, X } from 'lucide-vue-next'
import { useTemplateRef } from 'vue'
import {
  OPEN_STATUS_FILTER,
  type MemberFilterOption,
  priorities,
  priorityLabels,
  statusLabels,
} from '../presentation'

const props = defineProps<{
  members: MemberFilterOption[]
  active: boolean
  resultCount?: number | undefined
}>()
const emit = defineEmits<{ reset: [] }>()
const search = defineModel<string>('search', { required: true })
const status = defineModel<string>('status', { required: true })
const priority = defineModel<string>('priority', { required: true })
const memberFilter = defineModel<string>('member', { required: true })
const statusPicker = useTemplateRef<HTMLSelectElement>('status-picker')

function clear() {
  if (props.resultCount !== undefined) statusPicker.value?.focus()
  emit('reset')
}
</script>

<template>
  <form
    class="issue-filters"
    :class="{ 'is-workspace': resultCount !== undefined }"
    role="search"
    aria-label="筛选问题"
    @submit.prevent
  >
    <div class="filter-fields">
      <label class="search-field">
        <span v-if="resultCount !== undefined" class="field-label">搜索问题</span>
        <span class="search-control">
          <Search :size="17" /><input
            v-model="search"
            class="input"
            type="search"
            maxlength="12000"
            aria-label="搜索问题"
            :placeholder="
              resultCount === undefined ? '搜索编号、描述或提报人' : '搜索编号、描述、项目或成员'
            "
          />
        </span>
      </label>
      <div class="select-filters">
        <SlidersHorizontal v-if="resultCount === undefined" :size="15" class="quiet filter-icon" />
        <label class="filter-choice">
          <span v-if="resultCount !== undefined" class="field-label">状态</span>
          <select ref="status-picker" v-model="status" class="input" aria-label="状态">
            <option value="">{{ resultCount === undefined ? '所有状态' : '全部' }}</option>
            <option :value="OPEN_STATUS_FILTER">未关闭</option>
            <option v-for="(label, value) in statusLabels" :key="value" :value="value">
              {{ label }}
            </option>
          </select>
        </label>
        <label class="filter-choice">
          <span v-if="resultCount !== undefined" class="field-label">优先级</span>
          <select v-model="priority" class="input" aria-label="优先级">
            <option value="">{{ resultCount === undefined ? '所有优先级' : '全部' }}</option>
            <option v-for="value in priorities" :key="value" :value="String(value)">
              P{{ value }} · {{ priorityLabels[value] }}
            </option>
          </select>
        </label>
        <label class="filter-choice filter-choice-member">
          <span v-if="resultCount !== undefined" class="field-label">成员</span>
          <select v-model="memberFilter" class="input" aria-label="成员">
            <option value="">{{ resultCount === undefined ? '所有成员' : '全部' }}</option>
            <option v-for="item in members" :key="item.value" :value="item.value">
              {{ item.label }}
            </option>
          </select>
        </label>
        <button
          v-if="active && resultCount === undefined"
          class="button button-minimal filter-clear"
          type="button"
          @click="clear"
        >
          <X :size="14" /> 清空筛选
        </button>
      </div>
    </div>
    <div v-if="resultCount !== undefined" class="filter-results">
      <p class="small" role="status">{{ resultCount }} 条问题</p>
      <button v-if="active" class="button button-minimal filter-clear" type="button" @click="clear">
        <X :size="14" /> 清空筛选
      </button>
    </div>
  </form>
</template>

<style scoped>
.issue-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 9px 12px;
  border-bottom: 1px solid var(--border);
  padding: 13px 17px;
}
.filter-fields,
.filter-choice {
  display: contents;
}
.search-field {
  display: block;
  min-width: 210px;
  flex: 1;
}
.search-control {
  position: relative;
  display: block;
}
.search-control svg {
  position: absolute;
  top: 50%;
  left: 9px;
  transform: translateY(-50%);
  color: var(--muted);
  pointer-events: none;
}
.search-control .input {
  padding-inline-start: 33px;
}
.select-filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
}
.select-filters .input {
  width: auto;
  max-width: 160px;
}
.is-workspace {
  display: block;
  border-bottom: 2px solid var(--ink);
}
.is-workspace .filter-fields {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.6fr);
  gap: 12px;
}
.is-workspace .search-field {
  min-width: 0;
}
.is-workspace .select-filters {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}
.is-workspace .filter-choice {
  display: block;
  min-width: 0;
}
.is-workspace .select-filters .input {
  width: 100%;
  max-width: none;
}
.field-label {
  display: block;
  margin-bottom: 4px;
  color: var(--dim);
  font-size: 12px;
  font-weight: 700;
}
.filter-results {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 36px;
  margin-top: 8px;
  font-weight: 700;
}
@media (max-width: 620px) {
  .issue-filters {
    padding: 11px;
  }
  .search-field {
    min-width: 100%;
  }
  .is-workspace .filter-fields {
    grid-template-columns: minmax(0, 1fr);
    gap: 8px;
  }
  .select-filters,
  .is-workspace .select-filters {
    width: 100%;
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 8px;
  }
  .filter-choice {
    display: block;
    min-width: 0;
  }
  .filter-choice-member {
    grid-column: 1 / -1;
  }
  .select-filters .input {
    width: 100%;
    max-width: 100%;
    padding-inline: 10px 28px;
    background-position: right 8px center;
    font-size: 14px;
  }
  .filter-icon {
    display: none;
  }
  .filter-clear {
    grid-column: 1 / -1;
    justify-self: start;
  }
}
</style>
