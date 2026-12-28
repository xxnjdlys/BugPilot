<script setup lang="ts">
import { ArrowUpRight, Copy, Star } from 'lucide-vue-next'
import { computed, shallowRef } from 'vue'
import type { AgentOption } from '../api'
import { copyText } from '../presentation'

const props = defineProps<{ options: AgentOption[]; active: string }>()
const selection = defineModel<string>('selection', { required: true })
const favorites = defineModel<string[]>('favorites', { required: true })
const copiedInit = shallowRef(false)
const hostLoginCommand = 'pi auth login && "$HOME/.local/bin/bugpilot" agents refresh'
const hasReadyOption = computed(() => props.options.some((item) => item.ready))

async function copyHostLogin() {
  const ok = await copyText(hostLoginCommand)
  if (ok) {
    copiedInit.value = true
    window.setTimeout(() => {
      copiedInit.value = false
    }, 2000)
  }
}
const activeOption = computed(() => props.options.find((item) => item.id === props.active))
const selected = computed(() => props.options.find((item) => item.id === selection.value))
const favoriteOptions = computed(() =>
  props.options.filter((item) => favorites.value.includes(item.id)),
)
// One group per provider, in catalogue order; the model list is Pi's, not ours.
const providers = computed(() => {
  const groups = new Map<string, AgentOption[]>()
  for (const item of props.options) {
    const group = groups.get(item.provider)
    if (group) group.push(item)
    else groups.set(item.provider, [item])
  }
  return [...groups].map(([provider, items]) => ({ provider, items }))
})
const isFavorite = computed(() => favorites.value.includes(selection.value))

function label(option: AgentOption) {
  return `${option.provider} · ${option.model}`
}

function modelLabel(option: AgentOption) {
  return `${option.model}${option.ready ? '' : '（未就绪）'}${option.images ? '' : '（不支持图片）'}`
}

function toggleFavorite() {
  if (!selected.value) return
  const id = selected.value.id
  favorites.value = isFavorite.value
    ? favorites.value.filter((value) => value !== id)
    : [...favorites.value, id]
}
</script>

<template>
  <section class="form-stack" aria-label="Agent 模型">
    <p class="active-agent">
      <span class="badge badge-positive">当前启用</span>
      {{ activeOption ? label(activeOption) : '—' }}
    </p>
    <div class="stack">
      <h3>常用组合</h3>
      <div v-if="favoriteOptions.length" class="toolbar">
        <button
          v-for="item in favoriteOptions"
          :key="item.id"
          type="button"
          class="button button-secondary favorite-choice"
          :aria-pressed="selection === item.id"
          @click="selection = item.id"
        >
          {{ label(item) }}<template v-if="!item.ready">（未就绪）</template>
        </button>
      </div>
      <p v-else class="quiet small">还没有收藏。收藏后可在这里快速选择模型。</p>
    </div>
    <label v-if="providers.length" class="field">
      <span>服务商与模型</span>
      <select v-model="selection" class="input" name="combination">
        <option value="" disabled>请选择模型</option>
        <optgroup v-for="group in providers" :key="group.provider" :label="group.provider">
          <option
            v-for="item in group.items"
            :key="item.id"
            :value="item.id"
            :class="{ unavailable: !item.ready }"
          >
            {{ modelLabel(item) }}
          </option>
        </optgroup>
      </select>
    </label>
    <p v-else class="quiet">
      Pi 没有列出可用模型。请在运行 BugPilot 服务的宿主机终端执行 <code>pi auth login</code>
      登录服务商后刷新。
    </p>
    <div v-if="!hasReadyOption" class="notice small init-login-box">
      <div class="stack">
        <p>
          <strong>尚未检测到已登录的模型服务商</strong
          >：请在宿主机终端运行下方命令完成登录并刷新目录：
        </p>
        <code class="mono">{{ hostLoginCommand }}</code>
        <div>
          <button type="button" class="button button-secondary" @click="copyHostLogin">
            <Copy :size="14" aria-hidden="true" />
            {{ copiedInit ? '已复制命令' : '复制登录并刷新命令' }}
          </button>
        </div>
      </div>
    </div>
    <div v-if="selected" class="stack">
      <div class="toolbar">
        <span class="badge" :class="selected.ready ? 'badge-positive' : 'badge-negative'">
          {{ selected.ready ? 'Pi 已就绪' : '服务商未就绪' }}
        </span>
        <span class="badge">{{ selected.images ? '支持图片' : '不支持图片' }}</span>
        <span v-if="selected.thinking !== undefined" class="badge">{{
          selected.thinking ? '支持思考档位' : '无思考模式'
        }}</span>
      </div>
      <p class="quiet small">
        就绪状态来自 <code>pi auth check</code>，未实际调用模型。
        <template v-if="!selected.ready">
          请在本机终端执行
          <code>pi auth login --provider {{ selected.provider }}</code>
          后刷新；未就绪的模型仍可收藏。
        </template>
        <template v-else-if="selected.id !== active">保存后将启用此模型。</template>
      </p>
      <button type="button" class="button button-secondary favorite-toggle" @click="toggleFavorite">
        <Star :size="15" aria-hidden="true" /> {{ isFavorite ? '取消收藏' : '收藏此模型' }}
      </button>
    </div>
    <div class="notice small">
      <ArrowUpRight :size="16" aria-hidden="true" />
      <p>
        自动修复可能将问题描述、相关代码片段和受支持的截图发送给所选服务商。仅在获准出站的项目中使用。
      </p>
    </div>
  </section>
</template>

<style scoped lang="scss">
.active-agent,
.favorite-choice {
  overflow-wrap: anywhere;
}
.active-agent .badge {
  margin-inline-end: 5px;
}
.favorite-toggle {
  justify-self: start;
}
.favorite-choice {
  white-space: normal;
  text-align: start;
}
option.unavailable {
  color: var(--muted);
}
.notice svg {
  flex-shrink: 0;
}
</style>
