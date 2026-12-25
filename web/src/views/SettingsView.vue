<script setup lang="ts">
import {
  AlertTriangle,
  Bot,
  Check,
  ChevronRight,
  Copy,
  LockKeyhole,
  Settings2,
} from 'lucide-vue-next'
import { computed, shallowRef, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { api, checked } from '../api'
import type { Project, Settings } from '../api'
import AsyncState from '../components/AsyncState.vue'
import MemberManager from '../components/MemberManager.vue'
import NotifySettingsPanel from '../components/NotifySettingsPanel.vue'
import ProjectLinks from '../components/ProjectLinks.vue'
import RepoPicker from '../components/RepoPicker.vue'
import { useMutation } from '../composables/useMutation'
import { useQuery } from '../composables/useQuery'
import { useWorkspace } from '../stores/workspace'

const props = defineProps<{ project: Project }>()
const emit = defineEmits<{ projectUpdated: [project: Project] }>()
const workspace = useWorkspace()
const admin = computed(() => Boolean(workspace.user?.admin))
const repos = useQuery(admin, (isAdmin, signal) =>
  isAdmin ? checked(api.GET('/api/repos', { signal })) : Promise.resolve([]),
)
// 候选主分支来自主仓库的本机 Git；切换项目时重新读取。
const branches = useQuery(
  () => (admin.value ? props.project.id : ''),
  (pid, signal) =>
    pid
      ? checked(
          api.GET('/api/projects/{pid}/branches', {
            params: { path: { pid } },
            signal,
          }),
        )
      : Promise.resolve(null),
)
const save = useMutation()
const access = shallowRef(props.project.access)
const enabled = shallowRef(props.project.enabled)
const autoMerge = shallowRef(props.project.auto_merge ?? false)
const mainBranch = shallowRef(props.project.main_branch ?? '')
const wechatEnabled = shallowRef(props.project.wechat?.enabled ?? false)
const wechatAuto = shallowRef(props.project.wechat?.auto_preview ?? false)
const androidEnabled = shallowRef(props.project.android?.enabled ?? false)
const androidAuto = shallowRef(props.project.android?.auto_build ?? false)
// 已用命令行登记构建命令：没有它只能附上上传的安装包，没有可自动构建的内容。
const buildReady = computed(() => props.project.android?.build_ready === true)
const selected = shallowRef(props.project.repos.map((item) => item.path))
const saved = shallowRef(false)
const validation = shallowRef('')
const copiedCmd = shallowRef('')
let copyTimer: ReturnType<typeof setTimeout> | undefined
const singleRepo = computed(() => props.project.repos.length === 1)
const showUnconfiguredPreviews = computed(
  () =>
    singleRepo.value && (!props.project.wechat?.configured || !props.project.android?.configured),
)
const wechatSummary = computed(() => {
  const cfg = props.project.wechat
  if (!cfg?.configured) return []
  const items: string[] = [`测试构建：${cfg.test_script} → ${cfg.test_dist}`]
  if (cfg.project_dir) items.push(`工程目录：${cfg.project_dir}`)
  if (cfg.build_network && cfg.build_network !== 'none')
    items.push(`编译网络：${cfg.build_network}`)
  if (cfg.restore?.length) items.push(`挂回路径：${cfg.restore.join('、')}`)
  if (cfg.watch?.length) items.push(`监听路径：${cfg.watch.join('、')}`)
  return items
})
const androidSummary = computed(() => {
  const cfg = props.project.android
  if (!cfg?.configured) return []
  const items: string[] = []
  if (cfg.package_name) items.push(`包名：${cfg.package_name}`)
  if (cfg.restore?.length) items.push(`挂回路径：${cfg.restore.join('、')}`)
  if (cfg.watch?.length) items.push(`监听路径：${cfg.watch.join('、')}`)
  return items
})
const wechatCliCommand = computed(() => `bugpilot wechat set --project ${props.project.id}`)
const androidCliCommand = computed(() => `bugpilot android set --project ${props.project.id}`)
async function copyCli(key: string, command: string) {
  try {
    await navigator.clipboard?.writeText(command)
    copiedCmd.value = key
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => {
      if (copiedCmd.value === key) copiedCmd.value = ''
    }, 2000)
  } catch {
    copiedCmd.value = ''
  }
}
const primary = computed(() => props.project.repos[0]?.path)
// 已选分支被删掉时仍把它列出来，管理员才看得出当前选择。
const mainBranchOptions = computed(() => {
  const names: string[] = branches.data.value?.branches ?? []
  return mainBranch.value && !names.includes(mainBranch.value)
    ? [mainBranch.value, ...names]
    : names
})
const registered = computed(() => [
  ...new Map(
    [...props.project.repos, ...(repos.data.value ?? [])].map((repo) => [repo.path, repo]),
  ).values(),
])
// Another project's repository can only be shared while both projects stay on the LAN.
const shared = computed(() => {
  const own = new Set(props.project.repos.map((repo) => repo.path))
  return registered.value
    .filter((repo) => !own.has(repo.path))
    .map((repo) => ({
      repo,
      owners: workspace.projects.filter((item) => item.repos.some((r) => r.path === repo.path)),
    }))
    .filter(
      ({ owners }) =>
        owners.length &&
        access.value !== 'both' &&
        owners.every((owner) => owner.access !== 'both'),
    )
})
const choices = computed(() => [...props.project.repos, ...shared.value.map((item) => item.repo)])
watch(choices, (available) => {
  const allowed = new Set(available.map((repo) => repo.path))
  if (selected.value.some((path) => !allowed.has(path))) {
    selected.value = selected.value.filter((path) => allowed.has(path))
  }
})
let syncingProjects = false
watch(
  () => repos.data.value,
  async (list) => {
    if (!list?.length || syncingProjects) return
    const known = new Set(workspace.projects.flatMap((item) => item.repos.map((r) => r.path)))
    if (list.some((repo) => !known.has(repo.path))) {
      syncingProjects = true
      try {
        await workspace.loadProjects()
      } finally {
        syncingProjects = false
      }
    }
  },
)
function reloadRepos() {
  void workspace.loadProjects()
  repos.reload()
}
const origins = computed(() =>
  Object.fromEntries(
    shared.value.map(({ repo, owners }) => [
      repo.path,
      owners
        .map((owner) => owner.id + ' · ' + owner.name + (owner.enabled ? '' : '（暂停或受阻）'))
        .join('、'),
    ]),
  ),
)
const additions = computed(() =>
  shared.value.filter(({ repo }) => selected.value.includes(repo.path)),
)
const multiple = computed(() => selected.value.length > 1)
const allowModel = shallowRef(false)
const allowSharing = shallowRef(false)
watch([additions, () => props.project.id], () => {
  allowModel.value = false
  allowSharing.value = false
  validation.value = ''
})
const changes = computed(() => {
  const settings: Settings = {}
  if (access.value !== props.project.access) settings.access = access.value
  if (enabled.value !== props.project.enabled) settings.enabled = enabled.value
  if (!multiple.value && autoMerge.value !== (props.project.auto_merge ?? false))
    settings.auto_merge = autoMerge.value
  if (mainBranch.value !== (props.project.main_branch ?? ''))
    settings.main_branch = mainBranch.value
  const wechat = props.project.wechat
  if (wechat && wechatEnabled.value !== wechat.enabled)
    settings.wechat_enabled = wechatEnabled.value
  if (wechat && wechatAuto.value !== wechat.auto_preview)
    settings.wechat_auto_preview = wechatAuto.value
  const android = props.project.android
  // 包名与签名证书只能在常驻 Mac 上登记；没登记过就不提交 Android 的开关。
  if (android?.configured && androidEnabled.value !== android.enabled)
    settings.android_enabled = androidEnabled.value
  if (android?.configured && androidAuto.value !== android.auto_build)
    settings.android_auto_build = androidAuto.value
  const existing = new Set(props.project.repos.map((repo) => repo.path))
  if (selected.value.length !== existing.size || selected.value.some((path) => !existing.has(path)))
    settings.repo_paths = selected.value
  return settings
})
const dirty = computed(() => Object.keys(changes.value).length > 0)
watch(
  () => props.project,
  (project) => {
    access.value = project.access
    enabled.value = project.enabled
    autoMerge.value = project.auto_merge ?? false
    mainBranch.value = project.main_branch ?? ''
    wechatEnabled.value = project.wechat?.enabled ?? false
    wechatAuto.value = project.wechat?.auto_preview ?? false
    androidEnabled.value = project.android?.enabled ?? false
    androidAuto.value = project.android?.auto_build ?? false
    selected.value = project.repos.map((item) => item.path)
  },
)
watch(dirty, (value) => {
  if (value) {
    saved.value = false
    validation.value = ''
  }
})

function submit() {
  if (!admin.value || !dirty.value) return
  const body = changes.value
  if (
    body.repo_paths &&
    (!primary.value ||
      !body.repo_paths.includes(primary.value) ||
      body.repo_paths.length > 20 ||
      body.repo_paths.some((path) => !choices.value.some((repo) => repo.path === path)))
  ) {
    validation.value = '必须保留主仓库，且只能关联已登记的仓库（最多 20 个）。'
    return
  }
  if (additions.value.length) {
    if (!allowModel.value || !allowSharing.value) {
      validation.value = '请分别确认仓库共享与模型数据授权。'
      return
    }
    body.model_data_paths = additions.value.map(({ repo }) => repo.path)
    body.shared_repos = Object.fromEntries(
      additions.value.map(({ repo, owners }) => [repo.path, owners.map((owner) => owner.id)]),
    )
  }
  validation.value = ''
  void save.run(async () => {
    const project = await checked(
      api.PATCH('/api/projects/{pid}', {
        params: { path: { pid: props.project.id } },
        body,
        signal: AbortSignal.timeout(25_000),
      }),
    )
    emit('projectUpdated', project)
    saved.value = true
  })
}
</script>

<template>
  <div v-if="admin" class="settings-grid">
    <section class="panel" aria-labelledby="project-settings-title" data-od-id="project-settings">
      <div class="panel-head">
        <div>
          <h2 id="project-settings-title">项目设置</h2>
          <p class="quiet small">配置访问范围、自动修复和关联仓库。</p>
        </div>
        <Settings2 :size="19" class="quiet" />
      </div>
      <form class="inset form-stack" @submit.prevent="submit">
        <fieldset class="form-stack" :disabled="save.pending.value">
          <label class="field"
            ><span>访问范围</span
            ><select v-model="access" class="input">
              <option value="lan">仅局域网</option>
              <option value="both">局域网及外网</option></select
            ><small>{{
              access === 'both'
                ? '外网访问须通过 Cloudflare 邮箱验证，再使用 BugPilot 邀请码登录。'
                : '仅同一局域网内的设备可访问。'
            }}</small></label
          >
          <label class="setting-toggle"
            ><input
              v-model="enabled"
              type="checkbox"
              :disabled="project.blockers.length > 0"
            /><span
              ><strong>启用自动修复</strong
              ><small class="quiet">{{
                project.blockers.length
                  ? '存在阻塞项时不能启用自动修复，请先处理下方阻塞项。'
                  : '暂停后仍可提报、评论和复测，待处理问题不会被自动领取。'
              }}</small></span
            ></label
          >
          <label class="field"
            ><span>主分支</span
            ><select v-model="mainBranch" class="input" :disabled="branches.pending.value">
              <option value="">
                {{ branches.data.value ? `自动（${branches.data.value.default}）` : '自动' }}
              </option>
              <option v-for="name in mainBranchOptions" :key="name" :value="name">
                {{ name }}
              </option></select
            ><small v-if="branches.error.value" class="inline-error" role="alert">{{
              branches.error.value
            }}</small
            ><small v-else>{{
              multiple
                ? '指定的主分支须在每个仓库存在。自动模式按仓库分别选择。'
                : '修复从主分支创建，确认关闭后合回主分支。默认依次选 develop、master、main，都没有时取第一个本地分支；候选来自本机 Git。'
            }}</small></label
          >
          <label class="setting-toggle"
            ><input
              :checked="!multiple && autoMerge"
              :disabled="multiple"
              type="checkbox"
              @change="autoMerge = !autoMerge"
            /><span
              ><strong>确认后自动合入本地基线</strong
              ><small class="quiet">{{
                multiple
                  ? '多仓库项目只支持手动合并。保存后自动合入将关闭。'
                  : `复测确认关闭后，把已验收的修复提交合入本地 ${project.repos[0]?.branch ?? '基线分支'}；不推送、不部署。`
              }}</small></span
            ></label
          >
          <div v-if="project.wechat?.configured" class="setting-section stack">
            <h3>微信小程序预览</h3>
            <label class="setting-toggle"
              ><input v-model="wechatEnabled" type="checkbox" /><span
                ><strong>启用微信预览</strong
                ><small class="quiet">{{
                  wechatEnabled
                    ? '已修改的问题可由管理员生成预览码；构建在常驻 Mac 的隔离环境完成，出码会把构建包发往微信。'
                    : '构建脚本、产物目录、AppID 与私钥只能在常驻 Mac 上用 bugpilot wechat set 登记。'
                }}</small
                ><small v-if="project.wechat.reasons?.length" class="inline-error" role="alert">{{
                  project.wechat.reasons.join('；')
                }}</small></span
              ></label
            >
            <label class="setting-toggle"
              ><input
                v-model="wechatAuto"
                type="checkbox"
                :disabled="!wechatEnabled && !project.wechat.enabled"
              /><span
                ><strong>修复后自动生成预览码</strong
                ><small class="quiet"
                  >修复完成即自动构建测试构建并出码；关闭只取消尚未就绪的自动任务。与「确认后自动合入」分别授权。</small
                ></span
              ></label
            >
            <div v-if="project.wechat.placeholder" class="notice notice-warn">
              <AlertTriangle :size="16" />
              <div>
                <strong>占位二维码：未上传微信，不可扫码</strong>
                <p>常驻 Mac 当前为占位出码：不向微信上传任何内容，生成的二维码无法扫码。</p>
              </div>
            </div>
            <p v-else class="quiet small">
              出码经 miniprogram-ci 把构建包发往微信（可能经 COS）；不会上传正式版本、提审或发布。
            </p>
            <p v-if="wechatSummary.length" class="quiet small mono preview-meta">
              {{ wechatSummary.join(' · ') }}
            </p>
          </div>
          <div v-if="project.android?.configured" class="setting-section stack">
            <h3>Android 安装包</h3>
            <label class="setting-toggle"
              ><input v-model="androidEnabled" type="checkbox" /><span
                ><strong>启用 Android 预览</strong
                ><small class="quiet"
                  >停用会取消尚未就绪的构建；已就绪的安装包仍可下载和复测。</small
                ><small v-if="project.android.reasons?.length" class="inline-error" role="alert">{{
                  project.android.reasons.join('；')
                }}</small></span
              ></label
            >
            <label class="setting-toggle"
              ><input
                v-model="androidAuto"
                type="checkbox"
                :disabled="!buildReady || (!androidEnabled && !project.android.enabled)"
              /><span
                ><strong>修复后自动构建</strong
                ><small class="quiet">{{
                  buildReady
                    ? '从修复提交构建安装包，就绪后进入待复测。关闭后由管理员手动构建。'
                    : '没有构建命令就没有可自动构建的内容，登记构建命令后可以打开。'
                }}</small></span
              >
            </label>
            <p v-if="!buildReady" class="quiet small">
              尚未登记构建命令，目前只能在发布复测时附上上传的安装包。在本机终端运行
              <code class="mono">bugpilot android set --project {{ project.id }}</code>
              按向导补齐构建配方即可。
            </p>
            <p v-if="androidSummary.length" class="quiet small mono preview-meta">
              {{ androidSummary.join(' · ') }}
            </p>
            <p class="quiet small">包名与签名证书只能在常驻 Mac 上用命令行登记。</p>
          </div>
          <div v-if="showUnconfiguredPreviews" class="setting-section stack">
            <h3>
              {{
                project.wechat?.configured || project.android?.configured
                  ? '其他构建预览（可选）'
                  : '构建预览（可选）'
              }}
            </h3>
            <p class="quiet small">
              预览构建参数、私钥与签名证书只在本机终端通过交互向导登记，网页不填写。
            </p>
            <details
              v-if="!project.wechat?.configured"
              class="preview-guide"
              data-od-id="unconfigured-wechat"
            >
              <summary>
                <ChevronRight :size="15" class="guide-chevron" aria-hidden="true" />
                <strong>微信小程序预览</strong>
                <span class="badge">尚未登记</span>
              </summary>
              <div class="guide-body stack">
                <p class="quiet small">
                  在本机终端运行下方命令进入交互向导，自动识别构建脚本、产物目录与挂回项，一路选择即可完成登记。
                </p>
                <pre class="cli-hint mono">{{ wechatCliCommand }}</pre>
                <div class="guide-actions">
                  <button
                    type="button"
                    class="button button-secondary button-small"
                    @click="copyCli('wechat', wechatCliCommand)"
                  >
                    <Check v-if="copiedCmd === 'wechat'" :size="14" />
                    <Copy v-else :size="14" />
                    {{ copiedCmd === 'wechat' ? '已复制命令' : '复制命令' }}
                  </button>
                </div>
              </div>
            </details>
            <details
              v-if="!project.android?.configured"
              class="preview-guide"
              data-od-id="unconfigured-android"
            >
              <summary>
                <ChevronRight :size="15" class="guide-chevron" aria-hidden="true" />
                <strong>Android 安装包</strong>
                <span class="badge">尚未登记</span>
              </summary>
              <div class="guide-body stack">
                <p class="quiet small">
                  在本机终端运行下方命令进入交互向导，自动识别包名、签名证书与构建配方，一路选择即可完成登记。
                </p>
                <pre class="cli-hint mono">{{ androidCliCommand }}</pre>
                <div class="guide-actions">
                  <button
                    type="button"
                    class="button button-secondary button-small"
                    @click="copyCli('android', androidCliCommand)"
                  >
                    <Check v-if="copiedCmd === 'android'" :size="14" />
                    <Copy v-else :size="14" />
                    {{ copiedCmd === 'android' ? '已复制命令' : '复制命令' }}
                  </button>
                </div>
              </div>
            </details>
          </div>
          <div v-if="project.blockers.length" class="notice notice-warn">
            <AlertTriangle :size="16" />
            <div>
              <strong>自动修复有阻塞项</strong>
              <ul>
                <li v-for="item in project.blockers" :key="item">{{ item }}</li>
              </ul>
              <p class="quiet small">
                处理完成后，请在本机终端运行
                <code class="mono">bugpilot resume --project {{ project.id }}</code>
                重新检测并恢复自动修复。
              </p>
            </div>
          </div>
          <div v-else-if="project.unverified?.length" class="notice">
            <Bot :size="16" />
            <div>
              <strong>修复由 Agent 自行验证，BugPilot 不做独立验证</strong>
              <ul>
                <li v-for="item in project.unverified" :key="item">{{ item }}</li>
              </ul>
            </div>
          </div>
          <div class="setting-section stack">
            <h3>关联仓库</h3>
            <AsyncState
              :pending="repos.pending.value"
              :error="repos.error.value"
              label="正在加载已登记仓库…"
              @retry="reloadRepos"
              ><RepoPicker
                v-model="selected"
                v-model:allow-model="allowModel"
                v-model:allow-sharing="allowSharing"
                :added="additions.map(({ repo }) => repo.path)"
                :repos="choices"
                :primary="primary"
                :origins="origins"
                :disabled="save.pending.value"
            /></AsyncState>
          </div>
        </fieldset>
        <p v-if="save.error.value || validation" class="inline-error" role="alert">
          {{ validation || save.error.value }}
        </p>
        <p v-if="saved" class="inline-success" role="status">已保存项目设置。</p>
        <div class="form-actions">
          <button
            class="button button-primary"
            type="submit"
            :disabled="
              !dirty ||
              save.pending.value ||
              (additions.length > 0 && (!allowModel || !allowSharing))
            "
          >
            {{ save.pending.value ? '正在保存…' : '保存设置' }}
          </button>
        </div>
      </form>
      <ProjectLinks :key="project.url" :project="project" />
    </section>
    <div class="stack">
      <MemberManager :project="project" />
      <NotifySettingsPanel
        :project="project"
        @project-updated="(updated) => emit('projectUpdated', updated)"
      />
    </div>
  </div>
  <section v-else class="panel empty-state">
    <span class="icon-tile"><LockKeyhole :size="23" /></span>
    <h2>仅管理员可以管理项目设置</h2>
    <p class="quiet">如需调整访问范围或邀请成员，请联系项目管理员。</p>
    <RouterLink
      class="button button-secondary"
      :to="{ name: 'project', params: { pid: project.id } }"
      >返回问题列表</RouterLink
    >
  </section>
</template>

<style scoped lang="scss">
.settings-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(310px, 0.85fr);
  align-items: start;
  gap: 15px;
}
.settings-grid :deep(small) {
  font-size: 12px;
}
.setting-toggle {
  display: flex;
  align-items: center;
  gap: 9px;
  min-height: 42px;
}
.setting-toggle input {
  width: 18px;
  height: 18px;
  accent-color: var(--accent);
}
.setting-toggle > span {
  display: grid;
  gap: 3px;
}
.setting-section {
  border-top: 1px solid var(--border);
  padding-top: 13px;
}
.setting-section h3 {
  font-size: 15px;
}
.preview-meta {
  overflow-wrap: anywhere;
}
.preview-guide {
  border: 1.5px solid var(--border);
  border-radius: var(--r);
  background: var(--paper);
}
.preview-guide summary {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 40px;
  padding: 6px 12px;
  cursor: pointer;
  list-style: none;
  font-size: 14px;
}
.preview-guide summary::-webkit-details-marker {
  display: none;
}
.preview-guide summary .badge {
  margin-left: auto;
}
.guide-chevron {
  flex: none;
  transition: transform var(--motion);
}
.preview-guide[open] .guide-chevron {
  transform: rotate(90deg);
}
.guide-body {
  border-top: 1px solid var(--border);
  padding: 10px 12px 12px;
  gap: 9px;
}
.cli-hint {
  margin: 0;
  padding: 8px 10px;
  background: var(--card);
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.guide-actions {
  display: flex;
  align-items: center;
}
.button-small {
  min-height: 32px;
  padding: 3px 10px;
  font-size: 13px;
}
.notice ul {
  margin: 4px 0 0;
  padding-inline-start: 17px;
  overflow-wrap: anywhere;
}
@media (max-width: 1080px) {
  .settings-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
