<script setup lang="ts">
import { RefreshCw, Settings2 } from 'lucide-vue-next'
import { computed } from 'vue'
import AgentSettingsForm from '../components/AgentSettingsForm.vue'
import AsyncState from '../components/AsyncState.vue'
import { useAgents } from '../stores/agents'

const agents = useAgents()
const busy = computed(() => agents.loading || agents.refreshing)

if (agents.data) {
  void agents.prefetch()
} else {
  void agents.load({ refresh: false })
}
</script>

<template>
  <section class="panel" aria-labelledby="agent-settings-title">
    <div class="panel-head">
      <div>
        <h2 id="agent-settings-title">Agent 设置</h2>
        <p class="quiet small">为所有项目选择自动修复使用的 Agent，并设置队列扫描间隔。</p>
        <p class="quiet small">
          修复由 Pi 执行；同一时间仅启用一个服务商与模型组合。模型列表来自本机
          <code>pi --list-models</code>。
        </p>
      </div>
      <div class="toolbar">
        <button
          type="button"
          class="button button-secondary"
          :disabled="busy"
          @click="agents.load({ refresh: true })"
        >
          <RefreshCw :size="15" aria-hidden="true" />
          {{ agents.refreshing && agents.data ? '正在刷新…' : '刷新模型列表' }}
        </button>
        <Settings2 :size="19" class="quiet" />
      </div>
    </div>
    <p v-if="agents.data && agents.error" class="inline-error" role="alert">
      {{ agents.error }}
    </p>
    <AsyncState
      :pending="agents.loading && !agents.data"
      :error="!agents.data ? agents.error : ''"
      label="正在加载 Agent 设置…"
      @retry="agents.load({ refresh: false })"
    >
      <AgentSettingsForm v-if="agents.data" :settings="agents.data" @updated="agents.apply" />
    </AsyncState>
  </section>
</template>
