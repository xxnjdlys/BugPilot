<script setup lang="ts">
import { Bell, Mail, Send, Trash2, Upload } from 'lucide-vue-next'
import { computed, shallowRef } from 'vue'
import { api, checked, errorText } from '../api'
import type { NotifyStatus } from '../api'
import AsyncState from '../components/AsyncState.vue'
import { useMutation } from '../composables/useMutation'
import { useQuery } from '../composables/useQuery'
import { useWorkspace } from '../stores/workspace'

const workspace = useWorkspace()
const admin = computed(() => Boolean(workspace.user?.admin))

const adminNotify = useQuery(admin, (isAdmin, signal) =>
  isAdmin ? checked(api.GET('/api/notify/status', { signal })) : Promise.resolve(null),
)

const updateGlobal = useMutation()
const qrVersion = shallowRef(Date.now())
const qrUploading = shallowRef(false)
const qrError = shallowRef('')

const updateMail = useMutation()
const mailTestPending = shallowRef(false)
const mailMessage = shallowRef('')
const mailTestError = shallowRef('')

const botQrUrl = computed(() => `/api/me/wecom/bot-qr?v=${qrVersion.value}`)

// 普通重试可能只相隔 30 秒，显示到秒以区分连续尝试。
const timestamp = new Intl.DateTimeFormat('zh-CN', {
  dateStyle: 'short',
  timeStyle: 'medium',
  hour12: false,
})
function localTime(value: string) {
  const time = Date.parse(value)
  return Number.isNaN(time) ? '—' : timestamp.format(time)
}

function deliveryRows(prefix: '' | 'mail_') {
  return computed(() => {
    const status = adminNotify.data.value
    if (!status) return []
    return [
      { label: '最近尝试', at: status[`${prefix}last_attempt_at`] },
      { label: '最近成功', at: status[`${prefix}last_success_at`] },
      {
        label: '最近失败',
        at: status[`${prefix}last_failure_at`],
        detail: status[`${prefix}last_error`],
      },
      {
        label: '下次可尝试',
        at: status[`${prefix}next_retry_at`],
        detail: status[`${prefix}cooldown_reason`],
      },
    ]
  })
}
const messageRows = deliveryRows('')
const mailRows = deliveryRows('mail_')

// 仅同步本渠道的开关和队列，保留 GET 探测的授权信息，避免重新加载名片。
function patchStatus(changes: Partial<NotifyStatus>) {
  const current = adminNotify.data.value
  if (current) adminNotify.data.value = { ...current, ...changes }
}

function toggleGlobalEnabled(event: Event) {
  const target = event.target as HTMLInputElement
  const enabled = target.checked
  target.checked = Boolean(adminNotify.data.value?.enabled)
  void updateGlobal.run(async () => {
    const status = await checked(
      api.PATCH('/api/notify', {
        body: { enabled },
        signal: AbortSignal.timeout(20_000),
      }),
    )
    patchStatus({
      enabled: status.enabled,
      queued: status.queued ?? 0,
      sent_24h: status.sent_24h ?? 0,
      failed_24h: status.failed_24h ?? 0,
      last_attempt_at: status.last_attempt_at ?? '',
      last_success_at: status.last_success_at ?? '',
      last_failure_at: status.last_failure_at ?? '',
      last_error: status.last_error ?? '',
      next_retry_at: status.next_retry_at ?? '',
      cooldown_reason: status.cooldown_reason ?? '',
      group_warning: status.group_warning ?? '',
    })
  })
}

function toggleMailEnabled(event: Event) {
  const target = event.target as HTMLInputElement
  const enabled = target.checked
  target.checked = Boolean(adminNotify.data.value?.mail_enabled)
  void updateMail.run(async () => {
    const status = await checked(
      api.PATCH('/api/notify', {
        body: { mail_enabled: enabled },
        signal: AbortSignal.timeout(20_000),
      }),
    )
    patchStatus({
      mail_enabled: status.mail_enabled ?? false,
      mail_queued: status.mail_queued ?? 0,
      mail_sent_24h: status.mail_sent_24h ?? 0,
      mail_failed_24h: status.mail_failed_24h ?? 0,
      mail_last_attempt_at: status.mail_last_attempt_at ?? '',
      mail_last_success_at: status.mail_last_success_at ?? '',
      mail_last_failure_at: status.mail_last_failure_at ?? '',
      mail_last_error: status.mail_last_error ?? '',
      mail_next_retry_at: status.mail_next_retry_at ?? '',
      mail_cooldown_reason: status.mail_cooldown_reason ?? '',
    })
  })
}

async function sendMailTest() {
  if (mailTestPending.value) return
  mailTestPending.value = true
  mailMessage.value = ''
  mailTestError.value = ''
  try {
    const res = await checked(
      api.POST('/api/notify/mail/test', {
        signal: AbortSignal.timeout(40_000),
      }),
    )
    if (res.ok) mailMessage.value = res.detail || '测试邮件已发送，请查看企业邮箱。'
    else mailTestError.value = res.detail || '测试邮件发送失败。'
  } catch (err) {
    mailTestError.value = errorText(err)
  } finally {
    mailTestPending.value = false
  }
}

async function onBotQrPicked(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  qrUploading.value = true
  qrError.value = ''
  try {
    const form = new FormData()
    form.append('file', file)
    const response = await fetch('/api/notify/bot-qr', {
      method: 'PUT',
      credentials: 'same-origin',
      body: form,
      signal: AbortSignal.timeout(25_000),
    })
    if (!response.ok) {
      const data = (await response.json().catch(() => null)) as { detail?: string } | null
      throw new Error(data?.detail || '上传机器人二维码失败。')
    }
    qrVersion.value = Date.now()
    adminNotify.reload()
  } catch (err) {
    qrError.value = err instanceof Error ? err.message : errorText(err)
  } finally {
    qrUploading.value = false
  }
}

async function removeBotQr() {
  qrUploading.value = true
  qrError.value = ''
  try {
    await checked(
      api.DELETE('/api/notify/bot-qr', {
        signal: AbortSignal.timeout(20_000),
      }),
    )
    qrVersion.value = Date.now()
    adminNotify.reload()
  } catch (err) {
    qrError.value = errorText(err)
  } finally {
    qrUploading.value = false
  }
}
</script>

<template>
  <section class="panel" aria-labelledby="admin-notify-title">
    <div class="panel-head">
      <div>
        <h2 id="admin-notify-title">企业微信通知全局设置</h2>
        <p class="quiet small">本机授权仅反映登录状态，发送权限和额度以实际派发结果为准。</p>
      </div>
      <Bell :size="19" class="quiet" />
    </div>
    <div class="inset stack">
      <AsyncState
        :pending="adminNotify.pending.value"
        :error="adminNotify.error.value"
        label="正在检查全局通知状态…"
        @retry="adminNotify.reload"
      >
        <template v-if="adminNotify.data.value">
          <label class="notify-toggle">
            <input
              type="checkbox"
              :checked="adminNotify.data.value.enabled"
              :disabled="updateGlobal.pending.value"
              @change="toggleGlobalEnabled"
            />
            <span>
              <strong>开启全局企业微信通知</strong>
              <small class="quiet">
                wecom-cli：{{
                  adminNotify.data.value.cli_ready
                    ? adminNotify.data.value.cli_version || '已就绪'
                    : '未检测到'
                }}
                · 本机授权：{{
                  adminNotify.data.value.auth_ready
                    ? '已授权'
                    : adminNotify.data.value.auth_detail || '未就绪'
                }}
                · 待发 {{ adminNotify.data.value.queued ?? 0 }} · 近 24h 成功
                {{ adminNotify.data.value.sent_24h ?? 0 }} / 失败
                {{ adminNotify.data.value.failed_24h ?? 0 }}
              </small>
            </span>
          </label>
          <p v-if="!adminNotify.data.value.cli_ready" class="quiet small">
            提示：当前内置消息与企业邮箱通知通过宿主机受信任目录下的
            <code class="mono">@wecom/cli</code>
            投递；未安装或不使用企业微信的团队保持关闭即可，不影响问题提报、自动修复与多端预览。
          </p>
          <dl class="delivery small">
            <template v-for="row in messageRows" :key="row.label">
              <dt class="quiet">{{ row.label }}</dt>
              <dd>
                <time v-if="row.at" :datetime="row.at">{{ localTime(row.at) }}</time>
                <span v-else>—</span>
                <span v-if="row.detail"> · {{ row.detail }}</span>
              </dd>
            </template>
          </dl>
          <p v-if="adminNotify.data.value.group_warning" class="inline-error" role="alert">
            {{ adminNotify.data.value.group_warning }}
          </p>
          <p v-if="updateGlobal.error.value" class="inline-error" role="alert">
            {{ updateGlobal.error.value }}
          </p>

          <div class="setting-section stack">
            <h3>智能机器人名片二维码</h3>
            <p class="quiet small">
              在企业微信「工作台 → 智能机器人 →
              分享/名片」保存二维码图片并上传到此处，成员即可直接扫码绑定。
            </p>
            <div v-if="adminNotify.data.value.bot_qr_ready" class="qr-frame">
              <img :src="botQrUrl" alt="已上传的智能机器人二维码" class="bot-qr-img" />
            </div>
            <div class="inline-actions">
              <label class="button button-secondary upload-btn">
                <Upload :size="15" aria-hidden="true" />
                {{
                  qrUploading
                    ? '处理中…'
                    : adminNotify.data.value.bot_qr_ready
                      ? '更换二维码图片'
                      : '上传机器人二维码'
                }}
                <input
                  type="file"
                  accept="image/png,image/jpeg,image/webp"
                  :disabled="qrUploading"
                  hidden
                  @change="onBotQrPicked"
                />
              </label>
              <button
                v-if="adminNotify.data.value.bot_qr_ready"
                class="button button-secondary"
                type="button"
                :disabled="qrUploading"
                @click="removeBotQr"
              >
                <Trash2 :size="15" aria-hidden="true" /> 删除二维码
              </button>
            </div>
            <p v-if="qrError" class="inline-error" role="alert">{{ qrError }}</p>
          </div>
        </template>
      </AsyncState>
    </div>
  </section>

  <section v-if="adminNotify.data.value" class="panel" aria-labelledby="admin-mail-title">
    <div class="panel-head">
      <div>
        <h2 id="admin-mail-title">企业邮箱通知</h2>
        <p class="quiet small">在微信通知的相同时机，向同一批责任人的企业邮箱再发一封邮件。</p>
      </div>
      <Mail :size="19" class="quiet" />
    </div>
    <div class="inset stack">
      <label class="notify-toggle">
        <input
          type="checkbox"
          :checked="adminNotify.data.value.mail_enabled"
          :disabled="updateMail.pending.value"
          @change="toggleMailEnabled"
        />
        <span>
          <strong>开启企业邮箱通知</strong>
          <small class="quiet">
            收件人跟随企业微信（管理员与提报人），项目群不抄送 · 待发
            {{ adminNotify.data.value.mail_queued ?? 0 }} · 近 24h 成功
            {{ adminNotify.data.value.mail_sent_24h ?? 0 }} / 失败
            {{ adminNotify.data.value.mail_failed_24h ?? 0 }}
          </small>
        </span>
      </label>
      <dl class="delivery small">
        <template v-for="row in mailRows" :key="row.label">
          <dt class="quiet">{{ row.label }}</dt>
          <dd>
            <time v-if="row.at" :datetime="row.at">{{ localTime(row.at) }}</time>
            <span v-else>—</span>
            <span v-if="row.detail"> · {{ row.detail }}</span>
          </dd>
        </template>
      </dl>
      <p v-if="updateMail.error.value" class="inline-error" role="alert">
        {{ updateMail.error.value }}
      </p>

      <div class="setting-section stack">
        <h3>发送测试邮件</h3>
        <p class="quiet small">发给管理员自己的企业邮箱，用来确认通道与邮件版式。</p>
        <div class="inline-actions">
          <button
            class="button button-secondary"
            type="button"
            :disabled="mailTestPending || !adminNotify.data.value.admin_wecom_userid"
            @click="sendMailTest"
          >
            <Send :size="15" aria-hidden="true" />
            {{ mailTestPending ? '发送中…' : '发送测试邮件' }}
          </button>
          <a
            v-if="!adminNotify.data.value.admin_wecom_userid"
            href="/settings/notify"
            class="button button-secondary"
          >
            管理员尚未绑定企业微信，去扫码绑定
          </a>
        </div>
        <p v-if="mailMessage" class="inline-success" role="status">{{ mailMessage }}</p>
        <p v-if="mailTestError" class="inline-error" role="alert">{{ mailTestError }}</p>
      </div>
    </div>
  </section>
</template>

<style scoped lang="scss">
.delivery {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 4px 16px;
}
.delivery dd {
  overflow-wrap: anywhere;
}
.setting-section {
  border-top: 1px solid var(--border);
  padding-top: 13px;
}
.setting-section h3 {
  font-size: 15px;
}
.qr-frame {
  width: fit-content;
  padding: 10px;
  background: #fff;
  border: 1px solid var(--border);
  border-radius: var(--r-c);
}
.bot-qr-img {
  display: block;
  width: 180px;
  height: 180px;
  object-fit: contain;
}
.notify-toggle {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  cursor: pointer;
}
.notify-toggle span {
  display: grid;
  gap: 2px;
}
.upload-btn {
  cursor: pointer;
}
</style>
