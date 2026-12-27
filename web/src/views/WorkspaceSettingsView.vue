<script setup lang="ts">
import { Bell, Bot, QrCode, ShieldCheck, User, Users } from 'lucide-vue-next'
import { computed, watch } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import { useAgents } from '../stores/agents'
import { useWorkspace } from '../stores/workspace'

const route = useRoute()
const workspace = useWorkspace()
const agents = useAgents()
const admin = computed(() => Boolean(workspace.user?.admin))

// 管理员进入设置中心（默认落在个人账号等子页）时提前静默刷新模型列表，
// 切到 Agents 分类即可直接看到最新结果；直达 Agents 时由该页自行加载。
watch(
  [admin, () => route.name],
  ([isAdmin, name]) => {
    if (isAdmin && name !== 'settings-agents') {
      void agents.prefetch()
    }
  },
  { immediate: true },
)
</script>

<template>
  <div class="page">
    <header class="page-head">
      <div>
        <p class="section-caption">工作区 / 设置</p>
        <h1>设置</h1>
        <p class="quiet">
          {{ admin ? '账号、团队与全局配置集中在这里。' : '账号与通知集中在这里。' }}
        </p>
      </div>
    </header>
    <div class="settings-layout">
      <nav class="settings-nav" aria-label="设置分类">
        <div class="settings-group">
          <p class="section-caption settings-caption">个人</p>
          <RouterLink
            :to="{ name: 'settings-account' }"
            class="settings-link"
            exact-active-class="is-active"
            ><User :size="16" /> 个人账号</RouterLink
          >
          <RouterLink
            :to="{ name: 'settings-notify' }"
            class="settings-link"
            exact-active-class="is-active"
            ><QrCode :size="16" /> 企业微信通知</RouterLink
          >
          <RouterLink
            :to="{ name: 'settings-cert' }"
            class="settings-link"
            exact-active-class="is-active"
            ><ShieldCheck :size="16" /> 局域网证书</RouterLink
          >
        </div>
        <div v-if="admin" class="settings-group">
          <p class="section-caption settings-caption">团队</p>
          <RouterLink
            :to="{ name: 'settings-team' }"
            class="settings-link"
            exact-active-class="is-active"
            ><Users :size="16" /> 团队成员</RouterLink
          >
        </div>
        <div v-if="admin" class="settings-group">
          <p class="section-caption settings-caption">管理员</p>
          <RouterLink
            :to="{ name: 'settings-global' }"
            class="settings-link"
            exact-active-class="is-active"
            ><Bell :size="16" /> 全局通知</RouterLink
          >
          <RouterLink
            :to="{ name: 'settings-agents' }"
            class="settings-link"
            exact-active-class="is-active"
            ><Bot :size="16" /> Agents</RouterLink
          >
        </div>
      </nav>
      <div class="settings-content"><RouterView /></div>
    </div>
  </div>
</template>

<style scoped lang="scss">
.settings-layout {
  display: grid;
  grid-template-columns: 196px minmax(0, 1fr);
  gap: 24px;
  align-items: start;
}
.settings-nav {
  position: sticky;
  top: 72px;
  display: grid;
  gap: 2px;
}
.settings-group {
  display: grid;
  gap: 2px;
}
.settings-caption {
  margin: 6px 0;
  padding: 0 10px;
}
.settings-link {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 40px;
  padding: 0 10px;
  border: 2px solid transparent;
  border-radius: var(--r);
  color: var(--ink-2);
  transition:
    background-color var(--motion),
    color var(--motion);
}
.settings-link:hover {
  background: var(--yellow-soft);
  color: var(--ink);
}
.settings-link.is-active {
  color: var(--ink);
  background: var(--yellow);
  border-color: var(--ink);
  font-weight: 700;
}
.settings-content {
  display: grid;
  gap: 16px;
  max-width: 880px;
  min-width: 0;
}
@media (max-width: 720px) {
  .settings-layout {
    grid-template-columns: minmax(0, 1fr);
    gap: 16px;
  }
  /* 按组换行而不滚动：整组放不下才换到下一行，标签不会被截断。 */
  .settings-nav {
    position: static;
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .settings-group {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .settings-caption {
    flex: none;
    align-self: center;
    margin: 0;
    padding: 0 4px;
  }
  .settings-caption:first-child {
    padding-left: 0;
  }
  .settings-link {
    flex: none;
    min-height: 44px;
    padding-inline: 12px;
  }
}
</style>
