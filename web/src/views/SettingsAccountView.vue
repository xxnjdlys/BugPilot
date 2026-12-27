<script setup lang="ts">
import { User } from 'lucide-vue-next'
import AgentPluginCard from '../components/AgentPluginCard.vue'
import { useWorkspace } from '../stores/workspace'

const workspace = useWorkspace()
</script>

<template>
  <div v-if="workspace.user" class="stack">
    <section class="panel" aria-labelledby="account-info-title">
      <div class="panel-head">
        <div>
          <h2 id="account-info-title">个人账号</h2>
          <p class="quiet small">当前登录的身份信息。</p>
        </div>
        <User :size="19" class="quiet" />
      </div>
      <div class="inset profile">
        <span class="avatar profile-avatar" aria-hidden="true">{{
          workspace.user.name.slice(0, 1).toUpperCase()
        }}</span>
        <dl class="profile-list">
          <dt>姓名</dt>
          <dd>{{ workspace.user.name }}</dd>
          <dt>角色</dt>
          <dd>{{ workspace.user.admin ? '管理员' : '项目成员' }}</dd>
          <template v-if="workspace.user.email">
            <dt>邮箱</dt>
            <dd>{{ workspace.user.email }}</dd>
          </template>
        </dl>
      </div>
    </section>

    <AgentPluginCard :user="workspace.user" />
  </div>
</template>

<style scoped lang="scss">
.profile {
  display: flex;
  align-items: flex-start;
  gap: 24px;
}
.profile-avatar {
  width: 72px;
  height: 72px;
  border-color: var(--ink);
  box-shadow: 2px 2px 0 var(--ink);
  font:
    800 30px/1 var(--font-black),
    sans-serif;
}
.profile-list {
  display: grid;
  flex: 1;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 8px 24px;
  align-content: start;
  min-width: 0;
}
.profile-list dt {
  color: var(--dim);
  font-size: 13px;
  font-weight: 700;
  line-height: 1.85;
}
.profile-list dd {
  line-height: 1.6;
  overflow-wrap: anywhere;
}
@media (max-width: 720px) {
  .profile {
    flex-direction: column;
    gap: 16px;
  }
}
</style>
