<script setup lang="ts">
import { Pencil, User } from 'lucide-vue-next'
import { nextTick, shallowRef, useTemplateRef, watch } from 'vue'
import { api, checked } from '../api'
import AccountAvatar from '../components/AccountAvatar.vue'
import AgentPluginCard from '../components/AgentPluginCard.vue'
import ToastMessage from '../components/ToastMessage.vue'
import { useMutation } from '../composables/useMutation'
import { useToast } from '../composables/useToast'
import { adminAvatars, useWorkspace } from '../stores/workspace'

const workspace = useWorkspace()
const toast = useToast()
const save = useMutation()
const editing = shallowRef(false)
const draft = shallowRef('')
const validation = shallowRef('')
const nameInput = useTemplateRef<HTMLInputElement>('nameInput')
const editButton = useTemplateRef<HTMLButtonElement>('editButton')

watch(
  () => workspace.user?.id,
  () => {
    editing.value = false
    validation.value = ''
    save.error.value = ''
  },
)

function selectAvatar(avatar: keyof typeof adminAvatars) {
  if (!workspace.selectAvatar(avatar)) {
    toast.show('浏览器无法保存头像选择，刷新后将恢复原头像。', 'error')
  }
}

async function startEdit() {
  if (!workspace.user) return
  draft.value = workspace.user.name
  validation.value = ''
  save.error.value = ''
  editing.value = true
  await nextTick()
  nameInput.value?.focus()
  nameInput.value?.select()
}

async function cancelEdit() {
  if (save.pending.value) return
  editing.value = false
  validation.value = ''
  save.error.value = ''
  await nextTick()
  editButton.value?.focus()
}

function saveName() {
  if (!workspace.user || save.pending.value) return
  const next = draft.value.trim()
  if (!next || next.length > 64) {
    validation.value = '请输入别名（1–64 个字符）。'
    return
  }
  if (next === workspace.user.name) {
    void cancelEdit()
    return
  }
  validation.value = ''
  void save.run(async () => {
    const updated = await checked(
      api.PATCH('/api/me', {
        body: { name: next },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    workspace.user = updated
    editing.value = false
    toast.show('个人别名已更新。')
    await nextTick()
    editButton.value?.focus()
  })
}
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
        <AccountAvatar class="profile-avatar" :user="workspace.user" />
        <dl class="profile-list">
          <dt>姓名</dt>
          <dd>
            <div v-if="!editing" class="name-row">
              <span>{{ workspace.user.name }}</span>
              <button
                ref="editButton"
                class="button button-minimal name-edit-btn"
                type="button"
                @click="startEdit"
              >
                <Pencil :size="14" /> 修改别名
              </button>
            </div>
            <form v-else class="name-form" @submit.prevent="saveName">
              <div class="name-form-row">
                <input
                  ref="nameInput"
                  v-model="draft"
                  class="input name-input"
                  type="text"
                  maxlength="64"
                  autocomplete="nickname"
                  aria-label="个人别名"
                  placeholder="输入个人别名"
                  :disabled="save.pending.value"
                  @input="validation = ''"
                  @keydown.esc="cancelEdit"
                />
                <div class="inline-actions">
                  <button
                    class="button button-primary"
                    type="submit"
                    :disabled="save.pending.value"
                  >
                    {{ save.pending.value ? '正在保存…' : '保存' }}
                  </button>
                  <button
                    class="button button-secondary"
                    type="button"
                    :disabled="save.pending.value"
                    @click="cancelEdit"
                  >
                    取消
                  </button>
                </div>
              </div>
              <p v-if="validation || save.error.value" class="inline-error" role="alert">
                {{ validation || save.error.value }}
              </p>
            </form>
          </dd>
          <dt>角色</dt>
          <dd>{{ workspace.user.admin ? '管理员' : '项目成员' }}</dd>
          <template v-if="workspace.user.email">
            <dt>邮箱</dt>
            <dd>{{ workspace.user.email }}</dd>
          </template>
          <template v-if="workspace.user.admin">
            <dt>头像</dt>
            <dd>
              <div class="inline-actions" role="group" aria-label="管理员头像">
                <button
                  v-for="(avatar, key) in adminAvatars"
                  :key="key"
                  type="button"
                  class="button avatar-choice"
                  :class="{ 'button-primary': workspace.adminAvatar === key }"
                  :aria-label="avatar.label"
                  :aria-pressed="workspace.adminAvatar === key"
                  @click="selectAvatar(key)"
                >
                  <img :src="avatar.src" alt="" width="30" height="30" />
                  {{ avatar.label }}
                </button>
              </div>
              <p class="quiet small avatar-hint">仅保存在当前浏览器</p>
            </dd>
          </template>
        </dl>
      </div>
    </section>

    <AgentPluginCard :user="workspace.user" />
    <ToastMessage :message="toast.message.value" :tone="toast.tone.value" />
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
.avatar-choice {
  min-height: 44px;
  padding: 0 10px 0 5px;
}
.avatar-choice img {
  border-radius: 2px;
}
.avatar-hint {
  margin-top: 8px;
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
.name-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 12px;
}
.name-edit-btn {
  min-height: 28px;
  font-size: 13px;
}
.name-form {
  display: grid;
  gap: 6px;
}
.name-form-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.name-input {
  flex: 1 1 200px;
  max-width: 280px;
  min-height: 36px;
}
@media (max-width: 720px) {
  .profile {
    flex-direction: column;
    gap: 16px;
  }
  .profile-list {
    column-gap: 12px;
  }
  .avatar-choice {
    gap: 5px;
    padding: 0 5px;
  }
}
</style>
