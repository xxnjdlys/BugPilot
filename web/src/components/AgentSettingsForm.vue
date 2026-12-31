<script setup lang="ts">
import { computed, shallowRef, watch } from 'vue'
import { api, checked } from '../api'
import type { AgentOption, AgentSettings, AgentUpdate, ThinkingLevel } from '../api'
import { useMutation } from '../composables/useMutation'
import { dateText } from '../presentation'
import AgentPicker from './AgentPicker.vue'

const ALL_THINKING_LEVELS: readonly ThinkingLevel[] = [
  'off',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
]
const THINKING_LABELS: Record<ThinkingLevel, string> = {
  off: '关闭 (off)',
  minimal: '极简 (minimal)',
  low: '轻量 (low)',
  medium: '标准 (medium)',
  high: '深度 (high)',
  xhigh: '超深 (xhigh)',
  max: '最大 (max)',
}

function resolveModelThinking(
  supported: readonly ThinkingLevel[],
  requested: ThinkingLevel,
): ThinkingLevel {
  const valid = ALL_THINKING_LEVELS.filter((lvl) => supported.includes(lvl))
  if (!valid.length) return 'off'
  if (valid.includes(requested)) return requested
  if (valid.length === 1 && valid[0] === 'off') return 'off'
  if (requested === 'off') return valid[0] ?? 'off'
  const idx = ALL_THINKING_LEVELS.indexOf(requested)
  // 优先向更轻快的非 off 档位降级（如 medium 缺失时优先落到 low -> minimal，避免升档变慢）
  for (let i = idx - 1; i >= 1; i--) {
    const cand = ALL_THINKING_LEVELS[i]
    if (cand && valid.includes(cand)) return cand
  }
  for (let i = idx + 1; i < ALL_THINKING_LEVELS.length; i++) {
    const cand = ALL_THINKING_LEVELS[i]
    if (cand && valid.includes(cand)) return cand
  }
  return valid[0] ?? 'off'
}

const props = defineProps<{ settings: AgentSettings }>()
const emit = defineEmits<{ updated: [settings: AgentSettings] }>()
const current = shallowRef(props.settings)
const selection = shallowRef(current.value.active)
const descriptionModel = shallowRef(current.value.description_model)
const descriptionOptions = computed(() => current.value.options.filter((item) => item.ready))
const favorites = shallowRef(current.value.favorites)
const interval = shallowRef<number | string>(current.value.interval_minutes)
const thinkingLevel = shallowRef<ThinkingLevel>(current.value.thinking_level ?? 'medium')
const timeoutMinutes = shallowRef<number | string>(current.value.timeout_minutes ?? 15)
const autoAdjustedHint = shallowRef('')
const saved = shallowRef(false)
const save = useMutation()
const presets = [5, 15, 30, 60]
const timeoutPresets = [10, 15, 20, 30]

function sameList(a: string[], b: string[]) {
  return a.length === b.length && a.every((id) => b.includes(id))
}

function optionOf(
  id: string,
  list: AgentOption[] = current.value.options,
): AgentOption | undefined {
  return list.find((item) => item.id === id)
}

const selectedOption = computed(() => optionOf(selection.value))
const selectedThinkingLevels = computed<ThinkingLevel[]>(() => {
  const opt = selectedOption.value
  if (opt?.thinking_levels && opt.thinking_levels.length > 0) {
    return ALL_THINKING_LEVELS.filter((lvl) => opt.thinking_levels!.includes(lvl))
  }
  if (opt?.thinking === false) return ['off']
  return ['off', 'minimal', 'low', 'medium', 'high']
})
const supportsConfigurableThinking = computed(() =>
  selectedThinkingLevels.value.some((lvl) => lvl !== 'off'),
)

// 切换模型时：若新模型声明了具体 thinking_levels 且不包含当前档位，按向下优先规则自动匹配最接近档位。
watch(selection, (nextId) => {
  autoAdjustedHint.value = ''
  const opt = optionOf(nextId)
  if (!opt?.thinking || !opt.thinking_levels?.length) return
  if (!opt.thinking_levels.includes(thinkingLevel.value)) {
    const mapped = resolveModelThinking(opt.thinking_levels, thinkingLevel.value)
    if (mapped !== thinkingLevel.value) {
      thinkingLevel.value = mapped
      autoAdjustedHint.value = `所选模型不支持原思考档位，已自动匹配为接近的「${THINKING_LABELS[mapped]}」。`
    }
  }
})

// 后台预取或手动刷新返回最新模型列表时平滑同步服务端快照，不覆盖用户未保存的草稿。
watch(
  () => props.settings,
  (next) => {
    const previous = current.value
    current.value = next
    if (selection.value === previous.active) selection.value = next.active
    if (descriptionModel.value === previous.description_model)
      descriptionModel.value = next.description_model
    if (sameList(favorites.value, previous.favorites)) favorites.value = next.favorites
    if (interval.value === previous.interval_minutes) interval.value = next.interval_minutes
    if (thinkingLevel.value === (previous.thinking_level ?? 'medium'))
      thinkingLevel.value = next.thinking_level ?? 'medium'
    if (timeoutMinutes.value === (previous.timeout_minutes ?? 15))
      timeoutMinutes.value = next.timeout_minutes ?? 15
  },
)
const intervalValid = computed(
  () =>
    typeof interval.value === 'number' &&
    Number.isInteger(interval.value) &&
    interval.value >= 1 &&
    interval.value <= 1440,
)
const timeoutValid = computed(
  () =>
    typeof timeoutMinutes.value === 'number' &&
    Number.isInteger(timeoutMinutes.value) &&
    timeoutMinutes.value >= 5 &&
    timeoutMinutes.value <= 30,
)
const changes = computed(() => {
  const body: AgentUpdate = {}
  const { active, favorites: previous, interval_minutes, options } = current.value
  const savedThinking = current.value.thinking_level ?? 'medium'
  const savedTimeout = current.value.timeout_minutes ?? 15
  if (selection.value !== active) {
    const selected = options.find((item) => item.id === selection.value)
    // A provider Pi does not report as ready is never made active from here.
    if (selected?.ready) body.active = selected.id
  }
  if (
    descriptionModel.value !== current.value.description_model &&
    optionOf(descriptionModel.value)?.ready
  )
    body.description_model = descriptionModel.value
  if (
    favorites.value.length !== previous.length ||
    favorites.value.some((id) => !previous.includes(id))
  )
    body.favorites = favorites.value
  if (intervalValid.value && Number(interval.value) !== interval_minutes)
    body.interval_minutes = Number(interval.value)
  if (thinkingLevel.value !== savedThinking) body.thinking_level = thinkingLevel.value
  if (timeoutValid.value && Number(timeoutMinutes.value) !== savedTimeout)
    body.timeout_minutes = Number(timeoutMinutes.value)
  return body
})
const dirty = computed(() => Object.keys(changes.value).length > 0)
watch(
  [selection, descriptionModel, favorites, interval, thinkingLevel, timeoutMinutes],
  () => {
    saved.value = false
  },
  { flush: 'sync' },
)

function chooseThinking(level: ThinkingLevel) {
  autoAdjustedHint.value = ''
  thinkingLevel.value = level
}

function submit() {
  if (!dirty.value || !intervalValid.value || !timeoutValid.value) return
  const body = changes.value
  void save.run(async () => {
    const settings = await checked(
      api.PATCH('/api/agents', { body, signal: AbortSignal.timeout(25_000) }),
    )
    current.value = settings
    descriptionModel.value = settings.description_model
    favorites.value = settings.favorites
    interval.value = settings.interval_minutes
    thinkingLevel.value = settings.thinking_level ?? 'medium'
    timeoutMinutes.value = settings.timeout_minutes ?? 15
    autoAdjustedHint.value = ''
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
      <section class="execution-settings form-stack" aria-labelledby="execution-settings-title">
        <h3 id="execution-settings-title">修复执行策略</h3>
        <div class="stack">
          <span class="field-title">模型思考强度（<code>--thinking</code>）</span>
          <template v-if="supportsConfigurableThinking">
            <div class="toolbar" role="group" aria-label="设置模型思考强度">
              <button
                v-for="level in selectedThinkingLevels"
                :key="level"
                class="button button-secondary"
                type="button"
                :aria-pressed="thinkingLevel === level"
                @click="chooseThinking(level)"
              >
                {{ THINKING_LABELS[level] }}
              </button>
            </div>
            <p v-if="autoAdjustedHint" class="quiet small" role="status">{{ autoAdjustedHint }}</p>
            <p v-else class="quiet small">
              仅列出当前所选模型实际提供的思考档位；默认推荐「标准
              (medium)」，高频样式或文案微调可切至「轻量 (low)」。显式传参后不再受宿主机
              <code>~/.pi</code> 全局高档位影响。
            </p>
          </template>
          <p v-else class="quiet small">
            当前所选模型不提供思考档位，后台修复时固定以无思考模式运行。
          </p>
        </div>
        <label class="field">
          <span>单轮修复时限（分钟）</span>
          <input
            v-model="timeoutMinutes"
            class="input interval-input"
            name="timeout_minutes"
            type="number"
            min="5"
            max="30"
            step="1"
            required
            :aria-invalid="!timeoutValid"
            aria-describedby="timeout-hint"
          />
          <small v-if="!timeoutValid" id="timeout-hint" class="inline-error" role="alert">
            请输入 5–30 之间的整数。
          </small>
          <small v-else id="timeout-hint">
            可设置为 5–30 分钟（默认 15 分钟；单条命令另受 3
            分钟默认超时保护，临近时限前自动提醒收口保留根因报告）。
          </small>
        </label>
        <div class="toolbar" role="group" aria-label="快速设置单轮修复时限">
          <button
            v-for="minutes in timeoutPresets"
            :key="minutes"
            class="button button-secondary"
            type="button"
            :aria-pressed="timeoutMinutes === minutes"
            @click="timeoutMinutes = minutes"
          >
            {{ minutes }} 分钟
          </button>
        </div>
      </section>
      <section class="description-settings form-stack" aria-labelledby="description-settings-title">
        <h3 id="description-settings-title">提交问题时的 AI 整理</h3>
        <label class="field">
          <span>描述整理模型</span>
          <select
            v-model="descriptionModel"
            name="description_model"
            class="input"
            :disabled="!descriptionOptions.length"
            aria-describedby="description-model-hint"
          >
            <option v-if="!descriptionModel" value="" disabled>暂无已就绪的模型</option>
            <option
              v-else-if="!optionOf(descriptionModel)?.ready"
              :value="descriptionModel"
              disabled
            >
              {{ descriptionModel }}（已不可用）
            </option>
            <option v-for="item in descriptionOptions" :key="item.id" :value="item.id">
              {{ item.provider }} · {{ item.model }}
            </option>
          </select>
        </label>
        <p id="description-model-hint" class="quiet small">
          默认优先使用 DeepSeek Flash，否则使用 Pi 列出的第一个已就绪模型。用户点击「AI
          帮我整理」时，仅将问题描述发给该服务商，不影响自动修复模型。
        </p>
      </section>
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
        :disabled="!dirty || !intervalValid || !timeoutValid || save.pending.value"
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
.execution-settings,
.description-settings,
.scan-settings {
  border-top: 1px solid var(--border);
  padding-top: 16px;
}
.field-title {
  font-weight: 700;
}
.interval-input {
  max-width: 12rem;
}
</style>
