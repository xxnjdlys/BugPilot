<script setup lang="ts">
import { AlertTriangle, Bot, LockKeyhole, Settings2 } from 'lucide-vue-next'
import { computed, shallowRef, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { api, checked } from '../api'
import type { Project, Settings } from '../api'
import AsyncState from '../components/AsyncState.vue'
import MemberManager from '../components/MemberManager.vue'
import NotifySettingsPanel from '../components/NotifySettingsPanel.vue'
import ProjectLinks from '../components/ProjectLinks.vue'
import RepoPicker from '../components/RepoPicker.vue'
import UnconfiguredPreviewsSection from '../components/UnconfiguredPreviewsSection.vue'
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
const projectName = shallowRef(props.project.name)
const defaultRepoName = computed(() => props.project.repos[0]?.name ?? '')
const access = shallowRef(props.project.access)
const enabled = shallowRef(props.project.enabled)
const autoMerge = shallowRef(props.project.auto_merge ?? false)
const mainBranch = shallowRef(props.project.main_branch ?? '')
const wechatEnabled = shallowRef(props.project.wechat?.enabled ?? false)
const wechatAuto = shallowRef(props.project.wechat?.auto_preview ?? false)
const androidEnabled = shallowRef(props.project.android?.enabled ?? false)
const androidAuto = shallowRef(props.project.android?.auto_build ?? false)
const iosEnabled = shallowRef(props.project.ios?.enabled ?? false)
const iosAuto = shallowRef(props.project.ios?.auto_build ?? false)
const staticEnabled = shallowRef(props.project.static_preview?.enabled ?? false)
const staticAuto = shallowRef(props.project.static_preview?.auto_preview ?? false)
// 已用命令行登记构建命令：没有它只能附上上传的安装包，没有可自动构建的内容。
const buildReady = computed(() => props.project.android?.build_ready === true)
const iosBuildReady = computed(() => props.project.ios?.build_ready === true)
const selected = shallowRef(props.project.repos.map((item) => item.path))
const saved = shallowRef(false)
const validation = shallowRef('')
const singleRepo = computed(() => props.project.repos.length === 1)
const showUnconfiguredPreviews = computed(
  () =>
    singleRepo.value &&
    (!props.project.wechat?.configured ||
      !props.project.android?.configured ||
      !props.project.ios?.configured ||
      !props.project.static_preview?.configured),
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
const iosSummary = computed(() => {
  const cfg = props.project.ios
  if (!cfg?.configured) return []
  const items: string[] = []
  if (cfg.bundle_id) items.push(`Bundle ID：${cfg.bundle_id}`)
  if (cfg.restore?.length) items.push(`挂回路径：${cfg.restore.join('、')}`)
  if (cfg.watch?.length) items.push(`监听路径：${cfg.watch.join('、')}`)
  return items
})
const staticSummary = computed(() => {
  const cfg = props.project.static_preview
  if (!cfg?.configured) return []
  const modeLabels: Record<string, string> = {
    direct: '纯静态直出',
    script: '本地脚本',
    node: 'Node 构建',
  }
  const items: string[] = []
  if (cfg.mode) items.push(`模式：${modeLabels[cfg.mode] ?? cfg.mode}`)
  if (cfg.dir && cfg.dir !== '.') items.push(`工程目录：${cfg.dir}`)
  if (cfg.script) {
    items.push(`脚本：${cfg.mode === 'node' ? `npm run ${cfg.script}` : cfg.script}`)
  }
  if (cfg.dist) items.push(`产物：${cfg.dist}`)
  items.push(cfg.access === 'lan' ? '访问：局域网 HTTPS' : '访问：仅本机 127.0.0.1')
  if (cfg.watch?.length) items.push(`监听路径：${cfg.watch.join('、')}`)
  return items
})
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
  const normalizedName = projectName.value.trim()
  const effectiveName = normalizedName || defaultRepoName.value
  if (effectiveName && effectiveName !== props.project.name) {
    settings.name = normalizedName
  }
  if (access.value !== props.project.access) settings.access = access.value
  if (enabled.value !== props.project.enabled) settings.enabled = enabled.value
  if (!multiple.value && autoMerge.value !== (props.project.auto_merge ?? false))
    settings.auto_merge = autoMerge.value
  if (mainBranch.value !== (props.project.main_branch ?? ''))
    settings.main_branch = mainBranch.value
  const wechat = props.project.wechat
  if (wechat && wechatEnabled.value !== wechat.enabled)
    settings.wechat_enabled = wechatEnabled.value
  if (wechat && wechatAuto.value !== wechat.auto_preview) {
    settings.wechat_auto_preview = wechatAuto.value
    if (wechatAuto.value) settings.wechat_expected_placeholder = Boolean(wechat.placeholder)
  }
  const android = props.project.android
  // 包名与签名证书只能在常驻 Mac 上登记；没登记过就不提交 Android 的开关。
  if (android?.configured && androidEnabled.value !== android.enabled)
    settings.android_enabled = androidEnabled.value
  if (android?.configured && androidAuto.value !== android.auto_build)
    settings.android_auto_build = androidAuto.value
  const ios = props.project.ios
  if (ios?.configured && iosEnabled.value !== ios.enabled) settings.ios_enabled = iosEnabled.value
  if (ios?.configured && iosAuto.value !== ios.auto_build) settings.ios_auto_build = iosAuto.value
  const staticCfg = props.project.static_preview
  if (staticCfg?.configured && staticEnabled.value !== staticCfg.enabled)
    settings.static_preview_enabled = staticEnabled.value
  if (staticCfg?.configured && staticAuto.value !== staticCfg.auto_preview)
    settings.static_preview_auto_preview = staticAuto.value
  const existing = new Set(props.project.repos.map((repo) => repo.path))
  if (selected.value.length !== existing.size || selected.value.some((path) => !existing.has(path)))
    settings.repo_paths = selected.value
  return settings
})
const dirty = computed(() => Object.keys(changes.value).length > 0)
watch(
  () => props.project,
  (project) => {
    projectName.value = project.name
    access.value = project.access
    enabled.value = project.enabled
    autoMerge.value = project.auto_merge ?? false
    mainBranch.value = project.main_branch ?? ''
    wechatEnabled.value = project.wechat?.enabled ?? false
    wechatAuto.value = project.wechat?.auto_preview ?? false
    androidEnabled.value = project.android?.enabled ?? false
    androidAuto.value = project.android?.auto_build ?? false
    iosEnabled.value = project.ios?.enabled ?? false
    iosAuto.value = project.ios?.auto_build ?? false
    staticEnabled.value = project.static_preview?.enabled ?? false
    staticAuto.value = project.static_preview?.auto_preview ?? false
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
  if (body.name && body.name.length > 100) {
    validation.value = '项目别名最多 100 个字符。'
    return
  }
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
            ><span>项目名称 / 别名</span
            ><input
              v-model="projectName"
              class="input"
              type="text"
              maxlength="100"
              :placeholder="defaultRepoName ? `留空恢复默认：${defaultRepoName}` : '输入项目简称'"
            /><small
              >用于工作台、手机顶栏、邀请文案和通知展示；留空保存可恢复为主仓库目录名{{
                defaultRepoName ? `（${defaultRepoName}）` : ''
              }}。建议简短命名，避免在手机端换行。</small
            ></label
          >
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
                  : '暂停后仍可提报、评论和复测，并由管理员手动点击「立即请求修复」；待处理问题不会被定时自动领取。'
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
                : '修复从这条分支开始。满足合入条件后，修复会合入这条本地分支。默认依次选 develop、master、main，都没有时取第一个本地分支；候选来自本机 Git。'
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
                  : `提报人确认关闭后，将已验收的唯一修复提交合入本地 ${mainBranch || branches.data.value?.default || project.repos[0]?.branch || '基线分支'}。管理员关闭时需另选合入。不推送、不部署。`
              }}</small></span
            ></label
          >
          <h3 id="preview-settings" class="section-caption">预览设置</h3>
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
                :disabled="
                  !wechatEnabled && !project.wechat.enabled && !project.wechat.auto_preview
                "
              /><span
                ><strong>修复后自动生成预览码</strong
                ><small class="quiet"
                  >修复完成后自动生成微信测试预览码。关闭只取消尚未就绪的自动任务。与「确认后自动合入」分别授权。</small
                ></span
              ></label
            >
            <div v-if="project.wechat.placeholder" class="notice notice-warn">
              <AlertTriangle :size="16" />
              <div>
                <strong>占位二维码：未上传微信，不可扫码</strong>
                <p>
                  退出占位模式前，请先关闭自动生成预览码。切换到真实出码后，重新开启会把测试包发往微信。
                </p>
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
          <div v-if="project.ios?.configured" class="setting-section stack">
            <h3>iOS 安装包</h3>
            <label class="setting-toggle"
              ><input v-model="iosEnabled" type="checkbox" /><span
                ><strong>启用 iOS 预览</strong
                ><small class="quiet"
                  >停用会取消尚未就绪的构建；已就绪的安装包仍可无线安装、下载和复测。</small
                ><small v-if="project.ios.reasons?.length" class="inline-error" role="alert">{{
                  project.ios.reasons.join('；')
                }}</small></span
              ></label
            >
            <label class="setting-toggle"
              ><input
                v-model="iosAuto"
                type="checkbox"
                :disabled="!iosBuildReady || (!iosEnabled && !project.ios.enabled)"
              /><span
                ><strong>修复后自动构建</strong
                ><small class="quiet">{{
                  iosBuildReady
                    ? '从修复提交构建 IPA 安装包，就绪后进入待复测。关闭后由管理员手动构建。'
                    : '没有构建命令就没有可自动构建的内容，登记构建命令后可以打开。'
                }}</small></span
              >
            </label>
            <p v-if="!iosBuildReady" class="quiet small">
              尚未登记构建命令，目前只能在发布复测时附上上传的 IPA 安装包。在本机终端运行
              <code class="mono">bugpilot ios set --project {{ project.id }}</code>
              按向导补齐构建配方即可。
            </p>
            <p v-if="iosSummary.length" class="quiet small mono preview-meta">
              {{ iosSummary.join(' · ') }}
            </p>
            <p class="quiet small">
              Bundle ID 与签名证书指纹只能在常驻 Mac 上用命令行登记；iOS 无线直装需使用局域网
              HTTPS。
            </p>
          </div>
          <div
            v-if="project.static_preview?.configured"
            class="setting-section stack"
            data-od-id="settings-static-preview"
          >
            <h3>网页静态预览</h3>
            <label class="setting-toggle"
              ><input v-model="staticEnabled" type="checkbox" /><span
                ><strong>启用网页静态预览</strong
                ><small class="quiet">{{
                  project.static_preview.access === 'lan'
                    ? '在隔离沙箱内构建静态网页并通过局域网 HTTPS 托管，支持电脑与手机扫码复测。'
                    : '在隔离沙箱内构建静态网页并在本机 127.0.0.1 托管，仅当前 Mac 管理员可打开。'
                }}</small
                ><small
                  v-if="project.static_preview.reasons?.length"
                  class="inline-error"
                  role="alert"
                  >{{ project.static_preview.reasons.join('；') }}</small
                ></span
              ></label
            >
            <label class="setting-toggle"
              ><input
                v-model="staticAuto"
                type="checkbox"
                :disabled="!staticEnabled && !project.static_preview.enabled"
              /><span
                ><strong>修复后自动构建并启动预览</strong
                ><small class="quiet"
                  >修复完成且 Web
                  预览槽空闲时自动构建并进入待复测；若已有其他预览占用槽位则记入时间线，由管理员手动启动。</small
                ></span
              ></label
            >
            <p v-if="staticSummary.length" class="quiet small mono preview-meta">
              {{ staticSummary.join(' · ') }}
            </p>
            <p class="quiet small">
              构建模式、脚本、产物目录与访问范围只能在常驻 Mac 上通过
              <code class="mono">bugpilot static-preview set --project {{ project.id }}</code>
              修改。
            </p>
          </div>
          <UnconfiguredPreviewsSection v-if="showUnconfiguredPreviews" :project="project" />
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
