<script setup lang="ts">
import type { User } from '../api'
import { adminAvatars, useWorkspace } from '../stores/workspace'

defineProps<{ user: User }>()
const workspace = useWorkspace()
</script>

<template>
  <span class="avatar" :class="{ 'avatar-admin': user.admin }" aria-hidden="true">
    <img v-if="user.admin" :src="adminAvatars[workspace.adminAvatar].src" alt="" />
    <template v-else>{{ user.name.slice(0, 1).toUpperCase() }}</template>
  </span>
</template>

<style scoped>
.avatar-admin {
  overflow: hidden;
}
.avatar-admin img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}
</style>
