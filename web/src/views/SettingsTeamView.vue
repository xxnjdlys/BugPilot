<script setup lang="ts">
import { Copy, UserPlus, Users, X } from 'lucide-vue-next'
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  shallowRef,
  useTemplateRef,
  watch,
} from 'vue'
import { api, checked, errorText } from '../api'
import type { Project, TeamMember } from '../api'
import type { components } from '../schema'
import AsyncState from '../components/AsyncState.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import ToastMessage from '../components/ToastMessage.vue'
import { useMutation } from '../composables/useMutation'
import { useQuery } from '../composables/useQuery'
import { useToast } from '../composables/useToast'
import { copyText } from '../presentation'
import { useWorkspace } from '../stores/workspace'

const workspace = useWorkspace()
const toast = useToast()
const admin = computed(() => Boolean(workspace.user?.admin))
// 授权弹窗与邀请抽屉都从工作区已加载的项目清单里勾选。
if (!workspace.projectsLoaded) void workspace.loadProjects({ reusePending: true })

const members = useQuery(admin, (isAdmin, signal) =>
  isAdmin ? checked(api.GET('/api/team/members', { signal })) : Promise.resolve<TeamMember[]>([]),
)
const myWecom = useQuery(admin, (isAdmin, signal) =>
  isAdmin ? checked(api.GET('/api/me/wecom', { signal })) : Promise.resolve(null),
)

const keyword = ref('')
const filterPid = ref('')
const word = computed(() => keyword.value.trim().toLowerCase())
// 管理员默认可访问全部项目：不参与项目筛选，只按姓名参与搜索。
const adminShown = computed(
  () => Boolean(workspace.user) && (workspace.user?.name ?? '').toLowerCase().includes(word.value),
)
const shown = computed(() =>
  (members.data.value ?? []).filter(
    (member) =>
      (!word.value ||
        member.name.toLowerCase().includes(word.value) ||
        member.email.includes(word.value)) &&
      (!filterPid.value || member.projects.includes(filterPid.value)),
  ),
)

function projectName(pid: string) {
  return workspace.projects.find((project) => project.id === pid)?.name ?? pid
}
function accessLabel(project: Project) {
  return project.access === 'both' ? '局域网及外网' : '仅局域网'
}
// 每个项目当前有多少位成员可访问（不含管理员）。
function countFor(pid: string) {
  return (members.data.value ?? []).filter((member) => member.projects.includes(pid)).length
}
function wecomText(userid: string | undefined, name: string | undefined) {
  return userid ? `已绑定（${name || userid}）` : '未绑定'
}
const myWecomText = computed(() => {
  const status = myWecom.data.value
  return status ? wecomText(status.bound ? 'me' : '', status.wecom_name) : ''
})
function hintAdminCode() {
  toast.show('请在本机终端运行 "$HOME/.local/bin/bugpilot" admin 查看管理员码。')
}

/* 复制邀请码：一步复制到剪贴板，不先展开显示 */
const copying = shallowRef(false)
let generation = 0
const manualCopy = shallowRef<{ id: number; code: string }>()
function hideCode() {
  generation++
  manualCopy.value = undefined
  copying.value = false
  code.value = ''
}
function hideWhenInactive() {
  if (document.hidden) hideCode()
}
onMounted(() => document.addEventListener('visibilitychange', hideWhenInactive))
onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', hideWhenInactive)
  hideCode()
})
watch([admin, keyword, filterPid], hideCode)
async function copyCode(member: TeamMember) {
  if (copying.value) return
  manualCopy.value = undefined
  const request = generation
  copying.value = true
  try {
    const data = await checked(
      api.GET('/api/team/members/{uid}/code', {
        params: { path: { uid: member.id } },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    if (request !== generation) return
    if (!data.code) {
      toast.show(`${member.name} 的邀请码需重置后才能复制。`, 'error')
      return
    }
    const ok = await copyText(data.code)
    if (request !== generation) return
    if (!ok) manualCopy.value = { id: member.id, code: data.code }
    toast.show(
      ok ? `已复制 ${member.name} 的邀请码。` : '无法访问剪贴板，请在该成员下方手动复制邀请码。',
      ok ? 'info' : 'error',
    )
  } catch (err) {
    if (request === generation) toast.show(errorText(err), 'error')
  } finally {
    if (request === generation) copying.value = false
  }
}

/* 移除与重置：先确认再执行 */
const revoke = useMutation()
const reset = useMutation()
const selection = shallowRef<TeamMember>()
const resetting = shallowRef<TeamMember>()
let dialogTrigger: HTMLButtonElement | undefined

function askRemove(member: TeamMember, event: MouseEvent) {
  hideCode()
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
      api.DELETE('/api/team/members/{uid}', {
        params: { path: { uid: member.id } },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    dismissConfirm()
    members.reload()
    toast.show(`已移除 ${member.name}。`)
  })
}
function askReset(member: TeamMember, event: MouseEvent) {
  hideCode()
  selection.value = undefined
  reset.error.value = ''
  dialogTrigger = event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : undefined
  resetting.value = member
}
function resetMember() {
  const member = resetting.value
  if (!member) return
  void reset.run(async () => {
    await checked(
      api.POST('/api/team/members/{uid}/code', {
        params: { path: { uid: member.id } },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    dismissConfirm()
    toast.show(`已为 ${member.name} 重置邀请码，旧码立即失效。`)
  })
}

/* 添加授权：弹窗里勾选项目，只有项目列表滚动 */
const grant = useMutation()
const granting = shallowRef<TeamMember>()
const grantPicked = ref<string[]>([])

function openGrants(member: TeamMember) {
  hideCode()
  grant.error.value = ''
  granting.value = member
  grantPicked.value = [...member.projects]
}
function closeGrants() {
  granting.value = undefined
  grant.error.value = ''
}
function saveGrants() {
  const member = granting.value
  if (!member) return
  const next = [...grantPicked.value].sort()
  void grant.run(async () => {
    await checked(
      api.PUT('/api/team/members/{uid}/projects', {
        params: { path: { uid: member.id } },
        body: { projects: next },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    closeGrants()
    members.reload()
    if (!next.length) toast.show(`已取消 ${member.name} 的全部项目授权。`)
    else if (next.join() !== [...member.projects].sort().join())
      toast.show(`已更新 ${member.name} 的可访问项目：${next.map(projectName).join('、')}。`)
  })
}

/* 添加成员：右侧抽屉里填信息、勾项目，生成邀请码后原地换成结果卡 */
const invite = useMutation()
const inviting = shallowRef(false)
const drawer = useTemplateRef<HTMLDialogElement>('drawer')
const nameInput = useTemplateRef<HTMLInputElement>('nameInput')
const inviteName = ref('')
const inviteEmail = ref('')
const picked = ref<string[]>([])
const validation = ref('')
const code = ref('')
const codeOwner = ref('')
const codeProjects = ref<string[]>([])
const accessSync = shallowRef<components['schemas']['InviteResult']['access_sync']>()
const hasEmail = shallowRef(false)
const emailPattern = /^[^\s@]+@[^\s@]+\.[^\s@]+$/

function openInvite(event: MouseEvent) {
  hideCode()
  dialogTrigger = event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : undefined
  invite.error.value = ''
  validation.value = ''
  inviteName.value = ''
  inviteEmail.value = ''
  picked.value = []
  inviting.value = true
}
watch(inviting, async (open) => {
  if (!open) return
  await nextTick()
  drawer.value?.showModal()
  nameInput.value?.focus()
})
function closeInvite() {
  if (invite.pending.value) return
  code.value = ''
  drawer.value?.close()
  inviting.value = false
  dialogTrigger?.focus()
  dialogTrigger = undefined
}
function createInvite() {
  const who = inviteName.value.trim()
  const address = inviteEmail.value.trim()
  validation.value =
    !who || who.length > 64
      ? '请输入成员姓名（最多 64 字符）。'
      : address && (address.length > 254 || !emailPattern.test(address))
        ? '请输入有效邮箱地址。'
        : !picked.value.length
          ? '请至少选择一个可访问的项目。'
          : ''
  if (validation.value) return
  const request = generation
  void invite.run(async () => {
    const data = await checked(
      api.POST('/api/team/members', {
        body: { name: who, email: address, projects: picked.value },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    if (request !== generation) {
      members.reload()
      toast.show('成员已添加，请在成员列表中复制邀请码。')
      return
    }
    code.value = data.code
    accessSync.value = data.access_sync
    codeOwner.value = who
    codeProjects.value = [...picked.value]
    hasEmail.value = Boolean(address)
    members.reload()
    toast.show(`已邀请 ${who}，邀请码已生成。`)
  })
}
async function copyInvite() {
  const ok = await copyText(
    [
      'BugPilot 邀请',
      `成员：${codeOwner.value}`,
      `可访问项目：${codeProjects.value.map(projectName).join('、')}`,
      `邀请码：${code.value}`,
    ].join('\n'),
  )
  toast.show(ok ? '已复制邀请信息。' : '无法访问剪贴板，请手动复制邀请码。')
}
</script>

<template>
  <section class="panel" aria-labelledby="team-title">
    <div class="panel-head">
      <div>
        <h2 id="team-title">团队成员</h2>
        <p class="quiet small">
          添加成员并分配可访问的项目；邀请码可随时复制，泄露后可重置，旧码立即失效。
        </p>
      </div>
      <Users :size="19" class="quiet" />
    </div>
    <AsyncState
      :pending="members.pending.value"
      :error="members.error.value"
      label="正在加载团队…"
      @retry="members.reload"
    >
      <div v-if="members.data.value?.length" class="team-list">
        <div class="team-toolbar">
          <input
            v-model="keyword"
            class="input"
            type="search"
            placeholder="搜索姓名或邮箱"
            aria-label="搜索姓名或邮箱"
          />
          <select v-model="filterPid" class="input" aria-label="按项目筛选">
            <option value="">全部项目</option>
            <option v-for="project in workspace.projects" :key="project.id" :value="project.id">
              {{ project.name }}
            </option>
          </select>
          <button class="button button-primary" type="button" @click="openInvite">
            <UserPlus :size="16" /> 添加成员
          </button>
          <span class="team-count" aria-live="polite">
            {{ shown.length + (adminShown ? 1 : 0) }} 人
          </span>
        </div>
        <div class="team-head" aria-hidden="true"><span>成员</span><span>操作</span></div>
        <ul class="team-rows">
          <li v-if="workspace.user && adminShown" class="team-row">
            <div class="team-who">
              <span class="avatar avatar-admin" aria-hidden="true">
                <img src="/bugpilot-app-icon.png" alt="" />
              </span>
              <div class="team-name">
                <strong>{{ workspace.user.name }}</strong>
                <span class="quiet small">管理员账号</span>
                <span v-if="myWecom.data.value" class="quiet small">
                  企业微信：{{ myWecomText }}
                </span>
              </div>
            </div>
            <div class="team-bar">
              <span class="grant-fixed">全部项目</span>
              <button class="button button-minimal" type="button" @click="hintAdminCode">
                管理员码
              </button>
              <span class="grant-fixed is-quiet">不可移除</span>
            </div>
          </li>
          <li v-for="member in shown" :key="member.id" class="team-row">
            <div class="team-who">
              <span class="avatar" aria-hidden="true">{{
                member.name.slice(0, 1).toUpperCase()
              }}</span>
              <div class="team-name">
                <strong>{{ member.name }}</strong>
                <span class="quiet small">{{ member.email || '仅局域网邀请码' }}</span>
                <span class="quiet small">
                  企业微信：{{ wecomText(member.wecom_userid, member.wecom_name) }}
                </span>
              </div>
            </div>
            <div class="team-bar">
              <button
                class="button button-minimal"
                type="button"
                aria-haspopup="dialog"
                :aria-label="`为 ${member.name} 添加授权`"
                @click="openGrants(member)"
              >
                添加授权
              </button>
              <button
                class="button button-minimal"
                type="button"
                :aria-label="`复制 ${member.name} 的邀请码`"
                :disabled="copying"
                @click="copyCode(member)"
              >
                复制邀请码
              </button>
              <button
                class="button button-minimal"
                type="button"
                aria-haspopup="dialog"
                :aria-label="`重置 ${member.name} 的邀请码`"
                :disabled="reset.pending.value"
                @click="askReset(member, $event)"
              >
                重置邀请码
              </button>
              <button
                class="button button-minimal"
                type="button"
                aria-haspopup="dialog"
                :aria-label="`移除 ${member.name}`"
                :disabled="revoke.pending.value"
                @click="askRemove(member, $event)"
              >
                移除
              </button>
            </div>
            <div v-if="manualCopy?.id === member.id" class="inline-actions manual-copy">
              <input
                class="input mono"
                readonly
                :aria-label="`${member.name} 的邀请码`"
                :value="manualCopy.code"
              />
              <button type="button" class="button button-minimal" @click="hideCode">
                隐藏邀请码
              </button>
            </div>
          </li>
        </ul>
        <p v-if="!shown.length && !adminShown" class="team-empty">没有匹配的成员。</p>
      </div>
      <div v-else class="empty-state">
        <span class="icon-tile"><Users :size="21" /></span>
        <h3>还没有团队成员</h3>
        <p>邀请第一位成员，并选择他可以访问的项目。生成邀请码后，把邀请信息私下发给对方。</p>
        <button class="button button-primary" type="button" @click="openInvite">
          <UserPlus :size="16" /> 添加成员
        </button>
      </div>
    </AsyncState>
  </section>

  <ConfirmDialog
    :open="Boolean(granting)"
    title="添加授权"
    :subject="granting?.name"
    confirm-label="保存授权"
    pending-label="正在保存…"
    :pending="grant.pending.value"
    :error="grant.error.value"
    @confirm="saveGrants"
    @dismiss="closeGrants"
  >
    <div class="grant-toolbar">
      <span class="grant-count" aria-live="polite">
        已选 {{ grantPicked.length }} / {{ workspace.projects.length }} 项
      </span>
      <div class="inline-actions">
        <button
          class="button button-minimal"
          type="button"
          @click="grantPicked = workspace.projects.map((project) => project.id)"
        >
          全选
        </button>
        <button class="button button-minimal" type="button" @click="grantPicked = []">
          取消全选
        </button>
      </div>
    </div>
    <div class="grant-scroll">
      <div class="grant-cards">
        <label v-for="project in workspace.projects" :key="project.id" class="grant-card">
          <input v-model="grantPicked" type="checkbox" :value="project.id" />
          <span>
            <strong>{{ project.name }}</strong>
            <small class="quiet">
              {{ accessLabel(project) }} · {{ countFor(project.id) }} 人可访问
            </small>
          </span>
        </label>
      </div>
    </div>
    <p class="quiet small">
      勾选可访问的项目；取消勾选会收回对应项目的访问权，全部取消则移出团队。
    </p>
  </ConfirmDialog>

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
        移除
        <strong>{{ selection.name }}</strong>
        ？对方将无法再访问任何项目；历史记录保留。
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

  <dialog
    v-if="inviting"
    ref="drawer"
    class="team-drawer"
    aria-labelledby="team-invite-title"
    @cancel.prevent="closeInvite"
  >
    <header class="panel-head">
      <div>
        <h2 id="team-invite-title">添加成员</h2>
        <p class="quiet small">填写成员信息并选择可访问项目，生成邀请码。</p>
      </div>
      <button class="button button-icon" type="button" aria-label="关闭" @click="closeInvite">
        <X :size="18" />
      </button>
    </header>
    <div class="drawer-body">
      <div v-if="code" class="invite-code form-stack">
        <strong>邀请码已生成</strong>
        <p class="small">
          发给 {{ codeOwner }}，可访问项目：{{ codeProjects.map(projectName).join('、') }}。
        </p>
        <label class="field"
          ><span>邀请码</span><input class="input mono" readonly :value="code"
        /></label>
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
        <p v-else-if="!hasEmail" class="quiet small" role="status">未填邮箱：仅限局域网登录。</p>
        <div class="inline-actions">
          <button class="button button-primary" type="button" @click="copyInvite">
            <Copy :size="16" /> 复制邀请信息
          </button>
          <button class="button button-secondary" type="button" @click="closeInvite">完成</button>
        </div>
      </div>
      <form v-else class="form-stack" @submit.prevent="createInvite">
        <fieldset class="form-stack" :disabled="invite.pending.value">
          <label class="field">
            <span>成员姓名</span>
            <input
              ref="nameInput"
              v-model="inviteName"
              class="input"
              aria-required="true"
              maxlength="64"
              autocomplete="off"
              @input="validation = ''"
            />
          </label>
          <label class="field">
            <span>邮箱 <span class="quiet small">选填</span></span>
            <input
              v-model="inviteEmail"
              class="input"
              type="email"
              maxlength="254"
              autocomplete="off"
              @input="validation = ''"
            />
          </label>
          <fieldset class="field">
            <legend>可访问项目 <span class="quiet small">至少一个</span></legend>
            <div class="grant-cards">
              <label v-for="project in workspace.projects" :key="project.id" class="grant-card">
                <input v-model="picked" type="checkbox" :value="project.id" />
                <span>
                  <strong>{{ project.name }}</strong>
                  <small class="quiet">
                    {{ accessLabel(project) }} · {{ countFor(project.id) }} 人可访问
                  </small>
                </span>
              </label>
            </div>
          </fieldset>
        </fieldset>
        <p
          v-if="workspace.projects.some((project) => project.access === 'both')"
          class="quiet small"
        >
          填写邮箱后，生成邀请码时会尝试将该邮箱加入 Cloudflare Access
          白名单。不填则仅限局域网登录。
        </p>
        <p v-if="validation || invite.error.value" class="inline-error" role="alert">
          {{ validation || invite.error.value }}
        </p>
        <div class="form-actions">
          <button
            class="button button-secondary"
            type="button"
            :disabled="invite.pending.value"
            @click="closeInvite"
          >
            取消
          </button>
          <button class="button button-primary" type="submit" :disabled="invite.pending.value">
            <UserPlus :size="16" /> {{ invite.pending.value ? '正在生成…' : '生成邀请码' }}
          </button>
        </div>
      </form>
    </div>
  </dialog>
  <ToastMessage :message="toast.message.value" :tone="toast.tone.value" />
</template>

<style scoped lang="scss">
/* 面板再宽也可能被右栏挤窄：行内布局按面板宽度而非视口切换 */
.team-list {
  border-top: 1px solid var(--line-soft);
  container-type: inline-size;
}
.team-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  padding: 14px 18px;
  border-bottom: 2px solid var(--ink);
}
.team-toolbar .input {
  flex: 0 1 240px;
  width: auto;
}
.team-count {
  margin-left: auto;
  color: var(--dim);
  font-size: 13px;
}
.team-head,
.team-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 16px;
  padding: 10px 18px;
}
.team-head {
  padding-block: 8px;
  color: var(--dim);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.08em;
  border-bottom: 1px solid var(--line-soft);
}
.team-head :last-child {
  text-align: right;
}
.team-row + .team-row {
  border-top: 1px solid var(--line-soft);
}
.team-who {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.team-who .avatar {
  width: 42px;
  height: 42px;
  font-size: 16px;
  border-color: var(--ink);
}
.team-who .avatar-admin {
  padding: 0;
  overflow: hidden;
  background: var(--surface);
}
.avatar-admin img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.team-name {
  display: grid;
  gap: 1px;
  min-width: 0;
  line-height: 1.4;
  overflow-wrap: anywhere;
}
.team-name .small {
  font-size: 12px;
  line-height: 1.4;
}
/* 一条操作线：全部动作在同一水平中线 */
.team-bar {
  display: flex;
  flex-wrap: nowrap;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
}
.grant-fixed {
  display: inline-flex;
  align-items: center;
  min-height: 36px;
  font-size: 14px;
  font-weight: 700;
  white-space: nowrap;
}
.grant-fixed.is-quiet {
  color: var(--dim);
  font-size: 13px;
}
.team-empty {
  margin: 0;
  padding: 14px 18px;
  color: var(--dim);
  font-size: 13px;
}

/* 项目勾选卡：授权弹窗与邀请抽屉共用 */
.grant-cards {
  display: grid;
  gap: 8px;
}
.grant-card {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 12px;
  border: 2px solid var(--ink);
  border-radius: var(--r);
  background: var(--surface);
  cursor: pointer;
}
.grant-card:has(input:checked) {
  background: var(--yellow-soft);
  box-shadow: var(--sh-s);
}
.grant-card input {
  margin-top: 2px;
}
.grant-card > span {
  display: grid;
  gap: 1px;
  min-width: 0;
}
.grant-card strong {
  overflow-wrap: anywhere;
}
.grant-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-height: 32px;
}
.grant-toolbar .inline-actions {
  gap: 14px;
}
.grant-toolbar .button-minimal {
  padding-inline: 0;
}
.grant-count {
  color: var(--dim);
  font-size: 13px;
}
/* 只有项目列表滚动：标题、全选栏、说明与底部按钮保持固定 */
.grant-scroll {
  max-height: min(50vh, 400px);
  margin: -2px -8px -6px -2px;
  padding: 2px 8px 6px 2px;
  overflow-y: auto;
}

/* 添加成员：右侧抽屉 */
.team-drawer[open] {
  position: fixed;
  inset: 0 0 0 auto;
  display: flex;
  flex-direction: column;
  width: min(440px, 100vw);
  max-width: 100vw;
  height: 100%;
  max-height: 100%;
  margin: 0;
  padding: 0;
  color: var(--ink);
  background: var(--bg);
  border: 0;
  border-left: 3px solid var(--ink);
  animation: drawer-in 200ms var(--motion) both;
}
.team-drawer::backdrop {
  background: rgba(17, 17, 17, 0.55);
}
.drawer-body {
  display: grid;
  align-content: start;
  gap: 16px;
  padding: 18px;
  overflow-y: auto;
}
/* 项目多时，邀请表单里的项目列表限高滚动，避免把表单拉得很长 */
.drawer-body .grant-cards {
  max-height: min(38vh, 320px);
  margin: -2px -8px -6px -8px;
  padding: 2px 8px 6px 8px;
  overflow-y: auto;
}
.manual-copy {
  grid-column: 1 / -1;
}
.manual-copy .input {
  flex: 1;
  min-width: 0;
}
.invite-code {
  padding: 16px;
  color: var(--ink);
  background: var(--yellow);
  border: 3px solid var(--ink);
  border-radius: var(--r-c);
  box-shadow: var(--sh-s);
}
.invite-code .input {
  background: var(--surface);
}
@keyframes drawer-in {
  from {
    transform: translateX(100%);
  }
}
/* 窄内容区：成员行改为上下堆叠，操作线靠左换行 */
@container (max-width: 720px) {
  .team-head {
    display: none;
  }
  .team-row {
    grid-template-columns: minmax(0, 1fr);
    gap: 8px;
  }
  .team-bar {
    flex-wrap: wrap;
    justify-content: flex-start;
  }
  .team-toolbar .input {
    flex: 1 1 180px;
  }
  .team-count {
    margin-left: 0;
  }
}
</style>
