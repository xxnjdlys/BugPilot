<script setup lang="ts">
import { AlertTriangle, CheckCircle2, QrCode, Send } from 'lucide-vue-next'
import { onBeforeUnmount, shallowRef } from 'vue'
import { api, checked, errorText } from '../api'
import AsyncState from '../components/AsyncState.vue'
import { useQuery } from '../composables/useQuery'
import { useWorkspace } from '../stores/workspace'

const workspace = useWorkspace()

const meWecom = useQuery(
  () => workspace.user?.id ?? 0,
  (uid, signal) => (uid ? checked(api.GET('/api/me/wecom', { signal })) : Promise.resolve(null)),
)

const bindId = shallowRef('')
const bindPhase = shallowRef<'idle' | 'waiting' | 'code_sent' | 'expired'>('idle')
const candidateName = shallowRef('')
const bindHint = shallowRef('')
const bindError = shallowRef('')
const bindSuccess = shallowRef('')
const verifyCode = shallowRef('')
const bindPending = shallowRef(false)
const testPending = shallowRef(false)
const testMessage = shallowRef('')
const testError = shallowRef('')
// 管理员更换机器人二维码后，新打开的页面要拿到新图。
const botQrUrl = `/api/me/wecom/bot-qr?v=${Date.now()}`
let pollTimer: number | undefined
let pollInFlight = false
let unmounted = false

function stopPolling() {
  if (pollTimer !== undefined) {
    window.clearTimeout(pollTimer)
    pollTimer = undefined
  }
}

function scheduleNextPoll() {
  stopPolling()
  if (unmounted || !bindId.value || bindPhase.value !== 'waiting') return
  pollTimer = window.setTimeout(() => {
    pollTimer = undefined
    void pollOnce()
  }, 3000)
}

onBeforeUnmount(() => {
  unmounted = true
  stopPolling()
})

function cancelBind() {
  stopPolling()
  bindId.value = ''
  bindPhase.value = 'idle'
  candidateName.value = ''
  bindHint.value = ''
  bindError.value = ''
  verifyCode.value = ''
}

async function pollOnce() {
  const id = bindId.value
  if (!id || bindPhase.value !== 'waiting' || pollInFlight) return
  stopPolling()
  pollInFlight = true
  try {
    const res = await checked(
      api.POST('/api/me/wecom/bind/{bind_id}/poll', {
        params: { path: { bind_id: id } },
        signal: AbortSignal.timeout(15_000),
      }),
    )
    if (unmounted || bindId.value !== id) return
    if (res.status === 'code_sent') {
      stopPolling()
      bindPhase.value = 'code_sent'
      candidateName.value = res.candidate_name ?? ''
      bindHint.value = res.detail ?? '已向你的企业微信发送 6 位验证码，请输入确认。'
    } else if (res.status === 'verified') {
      stopPolling()
      bindPhase.value = 'idle'
      bindSuccess.value = '企业微信绑定成功。'
      meWecom.reload()
    } else if (res.status === 'expired') {
      stopPolling()
      bindPhase.value = 'expired'
      bindError.value = res.detail ?? '绑定会话已超时，请重新发起。'
    }
  } catch (err) {
    if (!unmounted && bindId.value === id) {
      bindError.value = errorText(err)
    }
  } finally {
    pollInFlight = false
    if (!unmounted && bindId.value === id && bindPhase.value === 'waiting') {
      scheduleNextPoll()
    }
  }
}

async function startScanBind() {
  if (bindPending.value) return
  stopPolling()
  bindPending.value = true
  bindError.value = ''
  bindSuccess.value = ''
  testMessage.value = ''
  testError.value = ''
  verifyCode.value = ''
  try {
    const started = await checked(
      api.POST('/api/me/wecom/bind/start', {
        signal: AbortSignal.timeout(20_000),
      }),
    )
    bindId.value = started.bind_id
    bindPhase.value = 'waiting'
    bindHint.value = started.bot_qr_ready
      ? '请用企业微信扫描下方二维码，进入机器人聊天并发送任意一条消息（如“1”）。'
      : '请在企业微信中找到 BugPilot 智能机器人，向它发送任意一条消息（如“1”）。'
    scheduleNextPoll()
  } catch (err) {
    bindError.value = errorText(err)
  } finally {
    bindPending.value = false
  }
}

async function submitVerify() {
  const id = bindId.value
  const code = verifyCode.value.trim()
  if (!id || !/^\d{6}$/.test(code) || bindPending.value) {
    bindError.value = '请输入企业微信收到的 6 位数字验证码。'
    return
  }
  bindPending.value = true
  bindError.value = ''
  try {
    const res = await checked(
      api.POST('/api/me/wecom/bind/{bind_id}/verify', {
        params: { path: { bind_id: id } },
        body: { code },
        signal: AbortSignal.timeout(20_000),
      }),
    )
    cancelBind()
    bindSuccess.value = `已绑定企业微信：${res.wecom_name || '成功'}`
    meWecom.reload()
  } catch (err) {
    bindError.value = errorText(err)
  } finally {
    bindPending.value = false
  }
}

async function sendSelfTest() {
  if (testPending.value) return
  testPending.value = true
  testMessage.value = ''
  testError.value = ''
  try {
    const res = await checked(
      api.POST('/api/me/wecom/test', {
        signal: AbortSignal.timeout(25_000),
      }),
    )
    if (res.ok) testMessage.value = res.detail || '测试消息已发送，请查看企业微信。'
    else testError.value = res.detail || '测试消息发送失败。'
  } catch (err) {
    testError.value = errorText(err)
  } finally {
    testPending.value = false
  }
}

async function unbindSelf() {
  if (bindPending.value) return
  bindPending.value = true
  bindError.value = ''
  bindSuccess.value = ''
  try {
    await checked(
      api.DELETE('/api/me/wecom', {
        signal: AbortSignal.timeout(20_000),
      }),
    )
    bindSuccess.value = '已解除企业微信绑定。'
    meWecom.reload()
  } catch (err) {
    bindError.value = errorText(err)
  } finally {
    bindPending.value = false
  }
}
</script>

<template>
  <section class="panel" aria-labelledby="wecom-bind-title" data-od-id="me-wecom-bind">
    <div class="panel-head">
      <div>
        <h2 id="wecom-bind-title">企业微信通知</h2>
        <p class="quiet small">
          绑定后，Bug 提报、修复进展、微信小程序预览二维码与关闭状态将自动推送到你的企业微信。
        </p>
      </div>
      <QrCode :size="19" class="quiet" />
    </div>
    <div class="inset stack">
      <AsyncState
        :pending="meWecom.pending.value"
        :error="meWecom.error.value"
        label="正在读取企业微信绑定状态…"
        @retry="meWecom.reload"
      >
        <template v-if="meWecom.data.value">
          <div v-if="meWecom.data.value.bound && bindPhase === 'idle'" class="bound-card stack">
            <div class="bound-row">
              <CheckCircle2 :size="18" class="bound-icon" aria-hidden="true" />
              <div>
                <strong>已绑定企业微信：{{ meWecom.data.value.wecom_name }}</strong>
                <p class="quiet small">
                  {{
                    meWecom.data.value.notify_enabled
                      ? '全局通知已开启，相关事件会自动推送给你。'
                      : '全局通知当前未开启，开启后将自动推送给你。'
                  }}
                </p>
              </div>
            </div>
            <div class="inline-actions">
              <button
                class="button button-primary"
                type="button"
                :disabled="testPending"
                @click="sendSelfTest"
              >
                <Send :size="15" aria-hidden="true" />
                {{ testPending ? '发送中…' : '发送测试消息' }}
              </button>
              <button
                class="button button-secondary"
                type="button"
                :disabled="bindPending"
                @click="startScanBind"
              >
                重新扫码绑定
              </button>
              <button
                class="button button-secondary"
                type="button"
                :disabled="bindPending"
                @click="unbindSelf"
              >
                解除绑定
              </button>
            </div>
          </div>

          <div v-else-if="bindPhase === 'idle'" class="stack">
            <div v-if="!meWecom.data.value.cli_ready" class="notice notice-warn" role="status">
              <AlertTriangle :size="16" />
              <div>
                <strong>暂时无法扫码绑定</strong>
                <p>服务端尚未检测到本机 wecom-cli，请联系管理员完成配置后刷新本页。</p>
              </div>
            </div>
            <p v-else class="small">
              当前尚未绑定企业微信。用企业微信扫码给机器人发一句任意消息，再输入收到的 6
              位验证码即可完成绑定。
            </p>
            <div class="inline-actions">
              <button
                class="button button-primary"
                type="button"
                :disabled="bindPending || !meWecom.data.value.cli_ready"
                @click="startScanBind"
              >
                <QrCode :size="16" aria-hidden="true" />
                {{ bindPending ? '正在准备…' : '扫码绑定企业微信' }}
              </button>
            </div>
          </div>

          <div v-else-if="bindPhase === 'waiting'" class="scan-box stack">
            <strong>第 1 步：扫码并在企业微信给机器人发任意一条消息</strong>
            <p class="quiet small">{{ bindHint }}</p>
            <div v-if="meWecom.data.value.bot_qr_ready" class="qr-frame">
              <img :src="botQrUrl" alt="企业微信智能机器人二维码" class="bot-qr-img" />
            </div>
            <p class="quiet small" role="status">正在自动检测你发送的消息（每 3 秒自动检测）…</p>
            <div class="inline-actions">
              <button class="button button-secondary" type="button" @click="pollOnce">
                我已发送，立即检测
              </button>
              <button class="button button-secondary" type="button" @click="cancelBind">
                取消
              </button>
            </div>
          </div>

          <form
            v-else-if="bindPhase === 'code_sent'"
            class="scan-box stack"
            @submit.prevent="submitVerify"
          >
            <strong>第 2 步：输入企业微信收到的 6 位验证码</strong>
            <p class="quiet small">
              已检测到企业微信账号 <strong>{{ candidateName || '新会话' }}</strong>，{{ bindHint }}
            </p>
            <div class="verify-row">
              <input
                v-model="verifyCode"
                class="input mono verify-input"
                inputmode="numeric"
                autocomplete="one-time-code"
                maxlength="6"
                placeholder="6 位数字验证码"
                :disabled="bindPending"
              />
              <button class="button button-primary" type="submit" :disabled="bindPending">
                {{ bindPending ? '核验中…' : '确认绑定' }}
              </button>
              <button class="button button-secondary" type="button" @click="cancelBind">
                取消
              </button>
            </div>
          </form>

          <div v-else-if="bindPhase === 'expired'" class="stack">
            <div class="inline-actions">
              <button class="button button-primary" type="button" @click="startScanBind">
                重新发起扫码绑定
              </button>
              <button class="button button-secondary" type="button" @click="cancelBind">
                返回
              </button>
            </div>
          </div>

          <p v-if="bindSuccess" class="inline-success" role="status">{{ bindSuccess }}</p>
          <p v-if="bindError" class="inline-error" role="alert">{{ bindError }}</p>
          <p v-if="testMessage" class="inline-success" role="status">{{ testMessage }}</p>
          <p v-if="testError" class="inline-error" role="alert">{{ testError }}</p>
        </template>
      </AsyncState>
    </div>
  </section>
</template>

<style scoped lang="scss">
.bound-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}
.bound-icon {
  color: var(--ok, #16a34a);
  flex-shrink: 0;
  margin-top: 2px;
}
.scan-box {
  padding: 14px;
  border: 1px solid var(--border);
  border-radius: var(--r-c);
  background: var(--subtle);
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
.verify-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}
.verify-input {
  width: 180px;
  letter-spacing: 0.15em;
}
</style>
