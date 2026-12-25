<script setup lang="ts">
import { Bell, RefreshCw, Send } from 'lucide-vue-next'
import { computed, shallowRef, watch } from 'vue'
import { api, checked, errorText } from '../api'
import type { Project, WecomSession } from '../api'
import { useMutation } from '../composables/useMutation'
import { useQuery } from '../composables/useQuery'
import AsyncState from './AsyncState.vue'

const props = defineProps<{ project: Project }>()
const emit = defineEmits<{ projectUpdated: [project: Project] }>()

const notifyStatus = useQuery(
  () => props.project.id,
  (_pid, signal) => checked(api.GET('/api/notify/status', { signal })),
)
const saveProject = useMutation()
const sessionsPending = shallowRef(false)
const sessionsError = shallowRef('')
const groupSessions = shallowRef<WecomSession[]>([])

const testMessage = shallowRef('')
const testError = shallowRef('')
const testPending = shallowRef(false)

const allEventCodes = computed(() => (notifyStatus.data.value?.events ?? []).map((e) => e.code))
const selectedEvents = shallowRef<string[]>([])
const chatId = shallowRef(props.project.wecom_chatid ?? '')
const chatName = shallowRef(props.project.wecom_chat_name ?? '')
const projectSaved = shallowRef(false)

function syncFromProps() {
  chatId.value = props.project.wecom_chatid ?? ''
  chatName.value = props.project.wecom_chat_name ?? ''
  selectedEvents.value =
    props.project.notify_events !== undefined && props.project.notify_events !== null
      ? [...props.project.notify_events]
      : [...allEventCodes.value]
}

watch(
  [() => props.project, allEventCodes],
  () => {
    syncFromProps()
  },
  { immediate: true },
)

const projectDirty = computed(() => {
  const curId = props.project.wecom_chatid ?? ''
  const curName = props.project.wecom_chat_name ?? ''
  if (chatId.value !== curId || chatName.value !== curName) return true
  const base =
    props.project.notify_events !== undefined && props.project.notify_events !== null
      ? props.project.notify_events
      : allEventCodes.value
  if (selectedEvents.value.length !== base.length) return true
  const baseSet = new Set(base)
  return selectedEvents.value.some((code) => !baseSet.has(code))
})

async function sendTest(targetChatId: string, label: string) {
  if (!targetChatId || testPending.value) return
  testPending.value = true
  testMessage.value = ''
  testError.value = ''
  try {
    const res = await checked(
      api.POST('/api/notify/wecom/test', {
        body: { chat_id: targetChatId, label },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    if (res.ok) {
      testMessage.value = `${label || targetChatId}：${res.detail || '测试消息已发送'}`
    } else {
      testError.value = res.detail || '测试消息发送失败。'
    }
  } catch (err) {
    testError.value = errorText(err)
  } finally {
    testPending.value = false
  }
}

async function loadGroups() {
  if (sessionsPending.value) return
  sessionsPending.value = true
  sessionsError.value = ''
  try {
    const list = await checked(
      api.GET('/api/notify/wecom/sessions', {
        signal: AbortSignal.timeout(20_000),
      }),
    )
    groupSessions.value = list.filter((item) => item.chat_type === 'group')
    if (!groupSessions.value.length) {
      sessionsError.value = '暂无最近群聊。请先将企业微信智能机器人拉入项目群并在群里发一条消息。'
    }
  } catch (err) {
    sessionsError.value = errorText(err)
  } finally {
    sessionsPending.value = false
  }
}

function pickGroup(session: WecomSession) {
  chatId.value = session.chat_id
  chatName.value = session.chat_name
  projectSaved.value = false
}

function clearGroup() {
  chatId.value = ''
  chatName.value = ''
  projectSaved.value = false
}

function toggleEvent(code: string) {
  const next = new Set(selectedEvents.value)
  if (next.has(code)) next.delete(code)
  else next.add(code)
  selectedEvents.value = allEventCodes.value.filter((c) => next.has(c))
  projectSaved.value = false
}

function saveProjectNotify() {
  if (!projectDirty.value) return
  projectSaved.value = false
  void saveProject.run(async () => {
    const project = await checked(
      api.PATCH('/api/projects/{pid}', {
        params: { path: { pid: props.project.id } },
        body: {
          wecom_chatid: chatId.value,
          wecom_chat_name: chatName.value,
          notify_events: selectedEvents.value,
        },
        signal: AbortSignal.timeout(25_000),
      }),
    )
    emit('projectUpdated', project)
    projectSaved.value = true
  })
}
</script>

<template>
  <section class="panel" aria-labelledby="notify-settings-title" data-od-id="project-notify">
    <div class="panel-head">
      <div>
        <h2 id="notify-settings-title">项目企业微信通知</h2>
        <p class="quiet small">
          配置本项目的可选群聊抄送与通知时机；全局开关、机器人二维码及个人扫码绑定在工作区「设置」中管理。
        </p>
      </div>
      <Bell :size="19" class="quiet" />
    </div>
    <div class="inset stack">
      <AsyncState
        :pending="notifyStatus.pending.value"
        :error="notifyStatus.error.value"
        label="正在读取企业微信通知配置…"
        @retry="notifyStatus.reload"
      >
        <template v-if="notifyStatus.data.value">
          <div class="inline-actions">
            <span class="quiet small">
              全局通知：{{ notifyStatus.data.value.enabled ? '已开启' : '未开启' }} ·
              机器人二维码：{{ notifyStatus.data.value.bot_qr_ready ? '已上传' : '未上传' }}
            </span>
            <a href="/settings/global" class="button button-secondary"> 前往全局通知设置 </a>
          </div>

          <div class="setting-section stack">
            <h3>项目群抄送 <span class="quiet small">选填</span></h3>
            <div class="inline-actions">
              <span class="small">
                {{
                  chatId ? `已选择群聊：${chatName || chatId}` : '未绑定项目群（仅单聊通知责任人）'
                }}
              </span>
              <button
                class="button button-secondary"
                type="button"
                :disabled="sessionsPending"
                @click="loadGroups"
              >
                <RefreshCw :size="14" aria-hidden="true" />
                {{ sessionsPending ? '拉取中…' : '拉取最近群聊' }}
              </button>
              <button
                v-if="chatId"
                class="button button-secondary"
                type="button"
                :disabled="testPending"
                @click="sendTest(chatId, chatName || '项目群')"
              >
                <Send :size="14" aria-hidden="true" /> 测试
              </button>
              <button
                v-if="chatId"
                class="button button-secondary"
                type="button"
                @click="clearGroup"
              >
                清除
              </button>
            </div>
            <p v-if="sessionsError" class="inline-error" role="alert">{{ sessionsError }}</p>
            <ul v-if="groupSessions.length" class="group-list">
              <li v-for="group in groupSessions" :key="group.chat_id" class="group-row">
                <div>
                  <strong>{{ group.chat_name }}</strong>
                  <span v-if="group.last_msg_time" class="quiet small">
                    · {{ group.last_msg_time }}
                  </span>
                </div>
                <button class="button button-secondary" type="button" @click="pickGroup(group)">
                  选择
                </button>
              </li>
            </ul>
          </div>

          <div class="setting-section stack">
            <h3>本项目通知时机</h3>
            <div class="event-grid">
              <label
                v-for="item in notifyStatus.data.value.events"
                :key="item.code"
                class="event-option"
              >
                <input
                  type="checkbox"
                  :checked="selectedEvents.includes(item.code)"
                  :disabled="saveProject.pending.value"
                  @change="toggleEvent(item.code)"
                />
                <span>
                  <strong>{{ item.label }}</strong>
                  <small class="quiet">默认：{{ item.default_target }}</small>
                </span>
              </label>
            </div>
          </div>

          <p v-if="testMessage" class="inline-success" role="status">{{ testMessage }}</p>
          <p v-if="testError" class="inline-error" role="alert">{{ testError }}</p>
          <p v-if="saveProject.error.value" class="inline-error" role="alert">
            {{ saveProject.error.value }}
          </p>
          <p v-if="projectSaved" class="inline-success" role="status">已保存项目通知设置。</p>
          <div class="form-actions">
            <button
              class="button button-primary"
              type="button"
              :disabled="!projectDirty || saveProject.pending.value"
              @click="saveProjectNotify"
            >
              {{ saveProject.pending.value ? '正在保存…' : '保存通知设置' }}
            </button>
          </div>
        </template>
      </AsyncState>
    </div>
  </section>
</template>

<style scoped lang="scss">
.group-list {
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--border);
  border-radius: var(--r-c);
  overflow: hidden;
}
.group-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px;
}
.group-row + .group-row {
  border-top: 1px solid var(--border);
}
.event-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 8px;
}
.event-option {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: var(--r-c);
  cursor: pointer;
}
.event-option span {
  display: grid;
  gap: 2px;
  font-size: 0.9rem;
}
</style>
