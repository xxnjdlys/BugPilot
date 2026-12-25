<script setup lang="ts">
import { computed, shallowRef, watch } from 'vue'
import { api, checked } from '../api'
import type { AgentSettings, AgentUpdate } from '../api'
import { useMutation } from '../composables/useMutation'
import { dateText } from '../presentation'
import AgentPicker from './AgentPicker.vue'

const props = defineProps<{ settings: AgentSettings }>()
const emit = defineEmits<{ updated: [settings: AgentSettings] }>()
const current = shallowRef(props.settings)
const selection = shallowRef(current.value.active)
const favorites = shallowRef(current.value.favorites)
const interval = shallowRef<number | string>(current.value.interval_minutes)
const saved = shallowRef(false)
const save = useMutation()
const presets = [5, 15, 30, 60]

function sameList(a: string[], b: string[]) {
  return a.length === b.length && a.every((id) => b.includes(id))
}

// 后台预取或手动刷新返回最新模型列表时平滑同步服务端快照，不覆盖用户未保存的草稿。
watch(
  () => props.settings,
  (next) => {
    const previous = current.value
    current.value = next
    if (selection.value === previous.active) selection.value = next.active
    if (sameList(favorites.value, previous.favorites)) favorites.value = next.favorites
    if (interval.value === previous.interval_minutes) interval.value = next.interval_minutes
  },
)
const intervalValid = computed(
  () =>
    typeof interval.value === 'number' &&
    Number.isInteger(interval.value) &&
    interval.value >= 1 &&
    interval.value <= 1440,
)
const changes = computed(() => {
  const body: AgentUpdate = {}
  const { active, favorites: previous, interval_minutes, options } = current.value
  if (selection.value !== active) {
    const selected = options.find((item) => item.id === selection.value)
    // A provider Pi does not report as ready is never made active from here.
    if (selected?.ready) body.active = selected.id
  }
  if (
    favorites.value.length !== previous.length ||
    favorites.value.some((id) => !previous.includes(id))
  )
    body.favorites = favorites.value
  if (intervalValid.value && Number(interval.value) !== interval_minutes)
    body.interval_minutes = Number(interval.value)
  return body
})
const dirty = computed(() => Object.keys(changes.value).length > 0)
watch(
  [selection, favorites, interval],
  () => {
    saved.value = false
  },
  { flush: 'sync' },
)

function submit() {
  if (!dirty.value || !intervalValid.value) return
  const body = changes.value
  void save.run(async () => {
    const settings = await checked(
      api.PATCH('/api/agents', { body, signal: AbortSignal.timeout(25_000) }),
    )
    current.value = settings
    favorites.value = settings.favorites
    interval.value = settings.interval_minutes
    if (body.active) selection.value = settings.active
    saved.value = true
    emit('updated', settings)
  })
}
</script>

<template>
  <form class="inset form-stack agent-settings-form" @submit.prevent="submit">
    <fieldset class="form-stack" :disabled="save.pending.value">
      <AgentPicker
        v-model:selection="selection"
        v-model:favorites="favorites"
        :options="current.options"
        :active="current.active"
      />
      <section class="scan-settings form-stack" aria-labelledby="scan-settings-title">
        <h3 id="scan-settings-title">队列扫描</h3>
        <label class="field">
          <span>扫描间隔（分钟）</span>
          <input
            v-model="interval"
            class="input interval-input"
            name="interval_minutes"
            type="number"
            min="1"
            max="1440"
            step="1"
            required
            :aria-invalid="!intervalValid"
            aria-describedby="interval-hint"
          />
          <small v-if="!intervalValid" id="interval-hint" class="inline-error" role="alert">
            请输入 1–1440 之间的整数。
          </small>
          <small v-else id="interval-hint">可设置为 1–1440 分钟。</small>
        </label>
        <div class="toolbar" role="group" aria-label="快速设置扫描间隔">
          <button
            v-for="minutes in presets"
            :key="minutes"
            class="button button-secondary"
            type="button"
            :aria-pressed="interval === minutes"
            @click="interval = minutes"
          >
            {{ minutes }} 分钟
          </button>
        </div>
        <div class="stack">
          <p>
            <strong>预计下次扫描：</strong>
            <time :datetime="current.next_scan_at" class="mono">{{
              dateText(current.next_scan_at, true)
            }}</time>
          </p>
          <p class="quiet small">按已保存的间隔显示；队列为空时不会调用模型。</p>
        </div>
      </section>
    </fieldset>
    <p v-if="save.error.value" class="inline-error" role="alert">{{ save.error.value }}</p>
    <p v-if="saved" class="inline-success" role="status">已保存 Agent 设置。</p>
    <div class="form-actions">
      <button
        class="button button-primary"
        type="submit"
        :disabled="!dirty || !intervalValid || save.pending.value"
      >
        {{ save.pending.value ? '正在保存…' : '保存设置' }}
      </button>
    </div>
  </form>
</template>

<style scoped lang="scss">
.agent-settings-form :deep(.button-secondary[aria-pressed='true']) {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent-deep);
}
.scan-settings {
  border-top: 1px solid var(--border);
  padding-top: 16px;
}
.interval-input {
  max-width: 12rem;
}
</style>
