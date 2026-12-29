<script setup lang="ts">
import { Copy, Send, UserPlus, Users } from 'lucide-vue-next'
import { computed, onBeforeUnmount, onMounted, shallowRef, watch } from 'vue'
import { api, checked, errorText } from '../api'
import type { Project, User } from '../api'
import { useMutation } from '../composables/useMutation'
import { useQuery } from '../composables/useQuery'
import { copyText, projectLinks } from '../presentation'
import type { components } from '../schema'
import AsyncState from './AsyncState.vue'
import ConfirmDialog from './ConfirmDialog.vue'

const props = defineProps<{ project: Project }>()
const members = useQuery(
  () => props.project.id,
  (pid, signal) =>
    checked(api.GET('/api/projects/{pid}/members', { params: { path: { pid } }, signal })),
)
const invite = useMutation()
const revoke = useMutation()
const reset = useMutation()
const bindWecom = useMutation()
const name = shallowRef('')
const email = shallowRef('')
const wecomStatus = shallowRef('')
const wecomError = shallowRef('')
const testingWecomId = shallowRef<number>()
const code = shallowRef('')
const codeOwner = shallowRef('')
const accessSync = shallowRef<components['schemas']['InviteResult']['access_sync']>()
const hasEmail = shallowRef(false)
const codeTitle = computed(() =>
  codeOwner.value ? `已为 ${codeOwner.value} 重置邀请码` : '邀请码已生成',
)
const status = shallowRef('')
const validation = shallowRef('')
const selection = shallowRef<User>()
const resetting = shallowRef<User>()
let dialogTrigger: HTMLButtonElement | undefined
const revealed = shallowRef<{ id: number; code: string }>()
let generation = 0
const revealError = shallowRef('')
const copied = shallowRef<number>()
const emailPattern = /^[^\s@]+@[^\s@]+\.[^\s@]+$/

function createInvite() {
  const who = name.value.trim()
  const address = email.value.trim()
  validation.value =
    !who || who.length > 64
      ? '请输入成员姓名（最多 64 字符）。'
      : address && (address.length > 254 || !emailPattern.test(address))
        ? '请输入有效邮箱地址。'
        : ''
  if (validation.value) return
  closeInvite()
  const request = generation
  void invite.run(async () => {
    const data = await checked(
      api.POST('/api/projects/{pid}/members', {
        params: { path: { pid: props.project.id } },
        body: { name: who, email: address },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    if (request !== generation) {
      members.reload()
      return
    }
    if (!data.code) {
      status.value = '成员已创建，但服务未返回邀请码。'
      members.reload()
      return
    }
    code.value = data.code
    accessSync.value = data.access_sync
    hasEmail.value = Boolean(address)
    codeOwner.value = ''
    name.value = ''
    email.value = ''
    status.value = ''
    members.reload()
  })
}
function askRemove(member: User, event: MouseEvent) {
  closeInvite()
  resetting.value = undefined
  revoke.error.value = ''
  dialogTrigger = event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : undefined
  selection.value = member
}
function dismissConfirm() {
  selection.value = undefined
  resetting.value = undefined
  dialogTrigger?.focus()
  dialogTrigger = undefined
}
function removeMember() {
  const member = selection.value
  if (!member) return
  void revoke.run(async () => {
    await checked(
      api.DELETE('/api/projects/{pid}/members/{uid}', {
        params: { path: { pid: props.project.id, uid: member.id } },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    dismissConfirm()
    members.reload()
  })
}
function askReset(member: User, event: MouseEvent) {
  closeInvite()
  selection.value = undefined
  reset.error.value = ''
  dialogTrigger = event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : undefined
  resetting.value = member
}
function resetMember() {
  const member = resetting.value
  if (!member) return
  const request = generation
  void reset.run(async () => {
    const data = await checked(
      api.POST('/api/projects/{pid}/members/{uid}/code', {
        params: { path: { pid: props.project.id, uid: member.id } },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    if (request !== generation) {
      dismissConfirm()
      return
    }
    if (!data.code) {
      status.value = '邀请码已重置，但服务未返回新邀请码。'
      dismissConfirm()
      return
    }
    code.value = data.code
    accessSync.value = undefined
    hasEmail.value = Boolean(member.email)
    codeOwner.value = member.name
    dismissConfirm()
    status.value = ''
  })
}
function closeInvite() {
  generation++
  revealed.value = undefined
  copied.value = undefined
  revealError.value = ''
  code.value = ''
  codeOwner.value = ''
  status.value = ''
}

function hideWhenInactive() {
  if (document.hidden) closeInvite()
}
watch(
  () => props.project.id,
  () => {
    closeInvite()
    dismissConfirm()
  },
)
onMounted(() => document.addEventListener('visibilitychange', hideWhenInactive))
onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', hideWhenInactive)
  closeInvite()
})

async function toggleCode(person: User) {
  const hide = revealed.value?.id === person.id
  closeInvite()
  if (hide) return
  const request = generation
  try {
    const data = await checked(
      api.GET('/api/projects/{pid}/members/{uid}/code', {
        params: { path: { pid: props.project.id, uid: person.id } },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    if (request === generation) revealed.value = { id: person.id, code: data.code ?? '' }
  } catch {
    if (request === generation) revealError.value = '无法读取邀请码，请重试。'
  }
}

async function copyCode(person: User) {
  const entry = revealed.value
  if (entry?.id !== person.id || !entry.code) return
  const ok = await copyText(entry.code)
  if (revealed.value !== entry) return
  revealError.value = ok ? '' : '无法访问剪贴板，请手动复制邀请码。'
  copied.value = ok ? person.id : undefined
}

function unbindMemberWecom(person: User) {
  wecomError.value = ''
  wecomStatus.value = ''
  void bindWecom.run(async () => {
    await checked(
      api.PATCH('/api/projects/{pid}/members/{uid}', {
        params: { path: { pid: props.project.id, uid: person.id } },
        body: { wecom_userid: '', wecom_name: '' },
        signal: AbortSignal.timeout(20_000),
      }),
    )
    wecomStatus.value = `已解除 ${person.name} 的企业微信绑定。`
    members.reload()
  })
}

async function testMemberWecom(person: User) {
  if (!person.wecom_userid || testingWecomId.value !== undefined) return
  testingWecomId.value = person.id
  wecomError.value = ''
  wecomStatus.value = ''
  try {
    const res = await checked(
      api.POST('/api/notify/wecom/test', {
        body: {
          chat_id: person.wecom_userid,
          label: person.wecom_name || person.name,
        },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    if (res.ok) {
      wecomStatus.value = `已向 ${person.wecom_name || person.name} 发送测试消息。`
    } else {
      wecomError.value = res.detail || '测试消息发送失败。'
    }
  } catch (err) {
    wecomError.value = errorText(err)
  } finally {
    testingWecomId.value = undefined
  }
}

async function copyInvite() {
  const links = projectLinks(props.project)
    .filter((link) => hasEmail.value || link.url === (props.project.lan_url ?? props.project.url))
    .map(({ label, url }) => `${label}：${url}`)
  status.value = (await copyText(
    [props.project.name, ...links, `邀请码：${code.value}`].join('\n'),
  ))
    ? '已复制项目链接和邀请码。'
    : '无法访问剪贴板，请手动复制邀请码和项目链接。'
}
</script>

<template>
  <section class="panel" aria-labelledby="members-title" data-od-id="project-members">
    <div class="panel-head">
      <div>
        <h2 id="members-title">成员与邀请</h2>
        <p class="quiet small">请私下发送邀请码。管理员可再次复制，重置后旧码立即失效。</p>
      </div>
      <Users :size="19" class="quiet" />
    </div>
    <div class="inset stack">
      <div v-if="code" class="invite-code form-stack">
        <strong>{{ codeTitle }}</strong>
        <p v-if="accessSync === 'synced'" class="inline-success" role="status">
          已确认邮箱在外网白名单中。成员打开外网链接后可请求验证码。
        </p>
        <p v-else-if="accessSync === 'failed'" class="inline-error" role="alert">
          外网白名单同步失败，邀请码仍有效。请在 Cloudflare Access
          检查该邮箱及令牌权限，无需重新邀请。
        </p>
        <p v-else-if="accessSync === 'manual'" class="quiet small" role="status">
          此站点需手动管理白名单，请在 Cloudflare Access 中添加该邮箱。
        </p>
        <label class="field"
          ><span>邀请码</span><input class="input mono" readonly :value="code"
        /></label>
        <div class="inline-actions">
          <button class="button button-primary" type="button" @click="copyInvite">
            <Copy :size="16" /> 复制邀请信息</button
          ><button class="button button-secondary" type="button" @click="closeInvite">完成</button>
        </div>
      </div>
      <form v-else class="form-stack" @submit.prevent="createInvite">
        <fieldset class="form-grid" :disabled="invite.pending.value">
          <label class="field"
            ><span>成员姓名</span
            ><input
              v-model="name"
              class="input"
              aria-required="true"
              maxlength="64"
              @input="validation = ''"
          /></label>
          <label class="field"
            ><span>邮箱 <span class="quiet small">选填</span></span
            ><input
              v-model="email"
              class="input"
              type="email"
              maxlength="254"
              @input="validation = ''"
          /></label>
        </fieldset>
        <p v-if="project.access === 'both'" class="quiet small">
          填写邮箱后，生成邀请码时会尝试将该邮箱加入 Cloudflare Access
          白名单。不填则仅限局域网登录。
        </p>
        <p v-if="validation || invite.error.value" class="inline-error" role="alert">
          {{ validation || invite.error.value }}
        </p>
        <div class="form-actions">
          <button class="button button-primary" type="submit" :disabled="invite.pending.value">
            <UserPlus :size="16" /> {{ invite.pending.value ? '正在生成…' : '生成邀请码' }}
          </button>
        </div>
      </form>
      <p v-if="status" class="quiet small" role="status">{{ status }}</p>
    </div>
    <div class="members-list">
      <AsyncState
        :pending="members.pending.value"
        :error="members.error.value"
        label="正在加载成员…"
        @retry="members.reload"
      >
        <ul v-if="members.data.value?.length" class="member-rows">
          <li v-for="person in members.data.value" :key="person.id" class="member-row">
            <span class="avatar" aria-hidden="true">{{
              person.name.slice(0, 1).toUpperCase()
            }}</span>
            <div class="member-name">
              <strong>{{ person.name }}</strong>
              <span class="quiet small">{{ person.email || '仅局域网邀请码' }}</span>
              <span class="quiet small">
                企业微信：{{
                  person.wecom_userid
                    ? `已绑定（${person.wecom_name || person.wecom_userid}）`
                    : '未绑定（成员可在「设置 › 企业微信通知」扫码绑定）'
                }}
              </span>
            </div>
            <div class="inline-actions member-actions">
              <button
                v-if="person.wecom_userid"
                class="button button-secondary"
                type="button"
                :aria-label="`向 ${person.name} 发送企业微信测试消息`"
                :disabled="testingWecomId === person.id"
                @click="testMemberWecom(person)"
              >
                <Send :size="14" aria-hidden="true" /> 测试
              </button>
              <button
                v-if="person.wecom_userid"
                class="button button-secondary"
                type="button"
                :aria-label="`解除 ${person.name} 的企业微信绑定`"
                :disabled="bindWecom.pending.value"
                @click="unbindMemberWecom(person)"
              >
                解绑企微
              </button>
              <button
                class="button button-secondary"
                type="button"
                :aria-label="`${revealed?.id === person.id ? '隐藏' : '显示'} ${person.name} 的邀请码`"
                :disabled="invite.pending.value || reset.pending.value || revoke.pending.value"
                @click="toggleCode(person)"
              >
                {{ revealed?.id === person.id ? '隐藏邀请码' : '显示邀请码' }}
              </button>
              <button
                class="button button-secondary"
                type="button"
                aria-haspopup="dialog"
                :aria-label="`重置 ${person.name} 的邀请码`"
                :disabled="reset.pending.value"
                @click="askReset(person, $event)"
              >
                重置邀请码
              </button>
              <button
                class="button button-secondary"
                type="button"
                aria-haspopup="dialog"
                :aria-label="`移除 ${person.name}`"
                :disabled="revoke.pending.value"
                @click="askRemove(person, $event)"
              >
                移除
              </button>
            </div>
            <div v-if="revealed?.id === person.id" class="member-code">
              <template v-if="revealed.code">
                <input
                  class="input mono"
                  readonly
                  :value="revealed.code"
                  :aria-label="`${person.name} 的邀请码`"
                />
                <button
                  class="button button-secondary"
                  type="button"
                  :aria-label="`${copied === person.id ? '已复制' : '复制'} ${person.name} 的邀请码`"
                  @click="copyCode(person)"
                >
                  <Copy :size="15" aria-hidden="true" />
                  {{ copied === person.id ? '已复制' : '复制' }}
                </button>
              </template>
              <span v-else class="quiet small">邀请码需重置后可见</span>
            </div>
          </li>
        </ul>
        <p v-else class="inset quiet small">还没有受邀成员。你可以在上方创建邀请。</p>
        <p v-if="wecomStatus" class="inset inline-success" role="status">{{ wecomStatus }}</p>
        <p v-if="wecomError || bindWecom.error.value" class="inset inline-error" role="alert">
          {{ wecomError || bindWecom.error.value }}
        </p>
        <p v-if="revealError" class="inline-error" role="alert">{{ revealError }}</p>
      </AsyncState>
    </div>
  </section>
  <ConfirmDialog
    :open="Boolean(selection)"
    title="移除成员"
    :subject="selection?.name"
    confirm-label="确认移除"
    pending-label="正在移除…"
    :danger="true"
    :pending="revoke.pending.value"
    :error="revoke.error.value"
    @confirm="removeMember"
    @dismiss="dismissConfirm"
  >
    <div v-if="selection" class="notice notice-warn">
      <p>
        移除 <strong>{{ selection.name }}</strong>？对方将无法再访问这个项目。
      </p>
    </div>
  </ConfirmDialog>
  <ConfirmDialog
    :open="Boolean(resetting)"
    title="重置邀请码"
    :subject="resetting?.name"
    confirm-label="确认重置"
    pending-label="正在重置…"
    :pending="reset.pending.value"
    :error="reset.error.value"
    @confirm="resetMember"
    @dismiss="dismissConfirm"
  >
    <div v-if="resetting" class="notice notice-warn">
      <p>
        为
        <strong>{{ resetting.name }}</strong>
        重置邀请码？旧邀请码立即失效，对方已登录的会话会退出；成员身份和历史记录保留。
      </p>
    </div>
  </ConfirmDialog>
</template>

<style scoped lang="scss">
.invite-code {
  padding: 16px;
  border: 3px solid var(--ink);
  border-radius: var(--r-c);
  box-shadow: var(--sh-s);
  color: var(--ink);
  background: var(--yellow);
}
/* 成员面板在宽屏上也可能很窄（设置页右栏），行内布局按面板宽度而非视口切换 */
.members-list {
  border-top: 1px solid var(--border);
  container-type: inline-size;
}
.member-rows {
  margin: 0;
  padding: 0;
  list-style: none;
}
.member-row {
  padding: 9px 16px;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 8px;
}
.member-row + .member-row {
  border-top: 1px solid var(--border);
}
.member-name {
  display: grid;
  overflow-wrap: anywhere;
}
/* 已显示的邀请码单独占按钮的下一行：只读输入框 + 复制按钮，类似各平台 API Key 的展示方式 */
.member-code {
  grid-column: 2 / -1;
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.member-code .input {
  flex: 1;
}
.confirm-panel {
  margin: 10px 15px;
}
/* 面板窄到放不下「姓名 + 三个按钮」（含手机）时，按钮独占一行，邀请码再下一行 */
@container (max-width: 560px) {
  .member-row {
    grid-template-columns: auto minmax(0, 1fr);
  }
  .member-actions {
    grid-column: 1 / -1;
  }
  .member-actions .button {
    flex: 1;
  }
  .member-code {
    grid-column: 1 / -1;
  }
}
</style>
