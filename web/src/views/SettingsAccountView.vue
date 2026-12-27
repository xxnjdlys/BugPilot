<script setup lang="ts">
import { Pencil, User } from 'lucide-vue-next'
import { nextTick, shallowRef, useTemplateRef, watch } from 'vue'
import { api, checked } from '../api'
import AgentPluginCard from '../components/AgentPluginCard.vue'
import ToastMessage from '../components/ToastMessage.vue'
import { useMutation } from '../composables/useMutation'
import { useToast } from '../composables/useToast'
import { useWorkspace } from '../stores/workspace'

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
        <span class="avatar profile-avatar" aria-hidden="true">{{
          workspace.user.name.slice(0, 1).toUpperCase()
        }}</span>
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
}
</style>
