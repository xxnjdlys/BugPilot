<script setup lang="ts">
import { computed, onMounted, onUnmounted, watch } from 'vue'
import { RouterView, useRoute, useRouter } from 'vue-router'
import { sessionEvents } from './api'
import AsyncState from './components/AsyncState.vue'
import LoginView from './views/LoginView.vue'
import WorkspaceShell from './components/WorkspaceShell.vue'
import { useWorkspace } from './stores/workspace'

const workspace = useWorkspace()
const route = useRoute()
const router = useRouter()
const adminOnly = computed(
  () => !workspace.sessionLoading && workspace.user?.admin === false && route.meta.admin === true,
)
watch(
  adminOnly,
  (forbidden) => {
    if (forbidden) void router.replace({ name: 'dashboard' })
  },
  { immediate: true },
)

onMounted(() => {
  sessionEvents.addEventListener('expired', workspace.expire)
  void workspace.restore()
})
onUnmounted(() => sessionEvents.removeEventListener('expired', workspace.expire))
</script>

<template>
  <div v-if="workspace.sessionLoading || workspace.sessionError" class="session-state">
    <AsyncState
      :pending="workspace.sessionLoading"
      :error="workspace.sessionError"
      label="正在检查登录状态…"
      @retry="workspace.restore"
    />
  </div>
  <LoginView
    v-else-if="!workspace.user"
    :first-run="workspace.firstRun"
    :pending="workspace.signingIn"
    :error="workspace.loginError"
    @login="workspace.login"
  />
  <WorkspaceShell v-else-if="!adminOnly" :user="workspace.user">
    <RouterView />
  </WorkspaceShell>
</template>
