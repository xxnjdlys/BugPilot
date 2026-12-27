<script setup lang="ts">
import { Upload } from 'lucide-vue-next'
import { computed, onUnmounted, shallowRef, useTemplateRef, watch } from 'vue'
import { errorText } from '../api'
import type { ApkUpload, IpaUpload } from '../api'
import { iosExportMethodLabels } from '../buildPlatforms'
import { formatSize } from '../presentation'
import {
  APK_TYPES,
  IPA_TYPES,
  apkFileError,
  forgetApk,
  forgetIpa,
  ipaFileError,
  uploadApk,
  uploadIpa,
} from '../uploads'

const props = defineProps<{
  pid: string
  kind: 'apk' | 'ipa'
  pending: boolean
  submitted: boolean
  waiting: boolean
}>()
const emit = defineEmits<{
  'update:token': [token: string]
  'update:uploading': [uploading: boolean]
  clearWaiting: []
}>()

type StagedResult = { kind: 'apk'; info: ApkUpload } | { kind: 'ipa'; info: IpaUpload }

type StagedPackage =
  | { state: 'uploading'; name: string; percent: number }
  | { state: 'ok'; name: string; result: StagedResult }
  | { state: 'failed'; name: string; message: string }

const staged = shallowRef<StagedPackage | null>(null)
const busy = shallowRef(false)
const error = shallowRef('')
const dragging = shallowRef(false)
const fileInput = useTemplateRef<HTMLInputElement>('fileInput')
let activeRequest: AbortController | undefined

const isIpa = computed(() => props.kind === 'ipa')
const hintId = computed(() => (isIpa.value ? 'action-dialog-ipa-hint' : 'action-dialog-apk-hint'))
const acceptTypes = computed(() => (isIpa.value ? IPA_TYPES : APK_TYPES))
const fieldTitle = computed(() => (isIpa.value ? '安装包（IPA）' : '安装包（APK）'))
const pickTitle = computed(() =>
  isIpa.value ? '拖入 IPA，或点此选择文件' : '拖入 APK，或点此选择文件',
)
const upload = computed(() => (staged.value?.state === 'uploading' ? staged.value : null))
const locked = computed(() => props.pending || upload.value != null || busy.value)

watch(
  staged,
  (val) => {
    emit('update:token', val?.state === 'ok' ? val.result.info.token : '')
    emit('update:uploading', val?.state === 'uploading')
  },
  { immediate: true },
)

function forgetToken(token: string) {
  const fn = isIpa.value ? forgetIpa : forgetApk
  void fn(props.pid, token).catch(() => undefined)
}

function reset() {
  const previous = staged.value
  activeRequest?.abort()
  activeRequest = undefined
  if (!props.submitted && previous?.state === 'ok') {
    forgetToken(previous.result.info.token)
  }
  staged.value = null
  busy.value = false
  error.value = ''
  dragging.value = false
}

async function stageFile(file: File | undefined) {
  const previous = staged.value
  if (!file || locked.value) return
  error.value = ''
  emit('clearWaiting')
  const invalid = isIpa.value ? ipaFileError(file) : apkFileError(file)
  if (invalid) {
    if (previous?.state === 'ok') forgetToken(previous.result.info.token)
    staged.value = { state: 'failed', name: file.name, message: invalid }
    return
  }
  staged.value = { state: 'uploading', name: file.name, percent: 0 }
  if (previous?.state === 'ok') forgetToken(previous.result.info.token)
  const controller = new AbortController()
  activeRequest = controller
  const isCurrent = () => activeRequest === controller
  try {
    if (isIpa.value) {
      const info = await uploadIpa(
        props.pid,
        file,
        (percent) => {
          if (isCurrent()) staged.value = { state: 'uploading', name: file.name, percent }
        },
        controller.signal,
      )
      if (isCurrent())
        staged.value = { state: 'ok', name: file.name, result: { kind: 'ipa', info } }
    } else {
      const info = await uploadApk(
        props.pid,
        file,
        (percent) => {
          if (isCurrent()) staged.value = { state: 'uploading', name: file.name, percent }
        },
        controller.signal,
      )
      if (isCurrent())
        staged.value = { state: 'ok', name: file.name, result: { kind: 'apk', info } }
    }
  } catch (cause) {
    if (isCurrent()) staged.value = { state: 'failed', name: file.name, message: errorText(cause) }
  } finally {
    if (isCurrent()) {
      activeRequest = undefined
      emit('clearWaiting')
    }
  }
}

function onPicked(event: Event) {
  const field = event.currentTarget
  if (!(field instanceof HTMLInputElement)) return
  void stageFile(field.files?.[0])
  field.value = ''
}

function onDrop(event: DragEvent) {
  dragging.value = false
  void stageFile(event.dataTransfer?.files[0])
}

function onDragLeave(event: DragEvent) {
  const target = event.currentTarget
  if (
    target instanceof HTMLElement &&
    event.relatedTarget instanceof Node &&
    target.contains(event.relatedTarget)
  )
    return
  dragging.value = false
}

async function removeFile() {
  const current = staged.value
  if (!current || busy.value) return
  error.value = ''
  if (current.state !== 'ok') {
    staged.value = null
    return
  }
  busy.value = true
  try {
    if (isIpa.value) {
      await forgetIpa(props.pid, current.result.info.token)
    } else {
      await forgetApk(props.pid, current.result.info.token)
    }
    staged.value = null
  } catch (cause) {
    error.value = errorText(cause)
  } finally {
    busy.value = false
  }
}

onUnmounted(reset)
</script>

<template>
  <div class="field" :data-od-id="`upload-${kind}`">
    <span>
      <strong>{{ fieldTitle }}</strong> <span class="quiet small">选填</span>
    </span>
    <div
      class="dropzone"
      :class="{ drag: dragging }"
      @dragenter.prevent="dragging = true"
      @dragover.prevent="dragging = true"
      @dragleave="onDragLeave"
      @drop.prevent="onDrop"
    >
      <input
        ref="fileInput"
        type="file"
        :accept="acceptTypes"
        hidden
        :disabled="locked"
        :aria-describedby="hintId"
        @change="onPicked"
      />
      <button type="button" class="dropzone-pick" :disabled="locked" @click="fileInput?.click()">
        <Upload :size="24" aria-hidden="true" />
        <strong>{{ pickTitle }}</strong>
      </button>
      <p :id="hintId">不超过 512 MiB。外网入口单次上传上限 100 MB，更大的包请在局域网入口上传。</p>
    </div>
    <div v-if="upload" class="upload-track">
      <div class="small upload-line">
        <span>
          {{ upload.percent === 100 ? '上传完毕，正在校验' : '正在上传' }}
          <code class="mono">{{ upload.name }}</code>
        </span>
        <span class="mono">{{ upload.percent }}%</span>
      </div>
      <div
        class="progress"
        role="progressbar"
        aria-label="上传进度"
        aria-valuemin="0"
        aria-valuemax="100"
        :aria-valuenow="upload.percent"
      >
        <i :style="{ width: `${upload.percent}%` }"></i>
      </div>
    </div>
    <div v-else-if="staged?.state === 'ok'" class="upload-result" role="status">
      <strong>校验通过</strong>
      <dl v-if="staged.result.kind === 'apk'" class="small upload-facts">
        <dt>包名</dt>
        <dd>
          <code class="mono">{{ staged.result.info.package_name }}</code>
        </dd>
        <dt>版本</dt>
        <dd>
          {{ staged.result.info.version_name }}（版本号 {{ staged.result.info.version_code }}）
        </dd>
        <dt>大小</dt>
        <dd>{{ formatSize(staged.result.info.size) }}</dd>
        <dt>签名</dt>
        <dd>与登记一致</dd>
      </dl>
      <dl v-else class="small upload-facts">
        <dt>Bundle ID</dt>
        <dd>
          <code class="mono">{{ staged.result.info.bundle_id }}</code>
        </dd>
        <dt>版本</dt>
        <dd>
          {{ staged.result.info.version_name }}（构建号 {{ staged.result.info.build_number }}）
        </dd>
        <dt>分发方式</dt>
        <dd>
          {{ iosExportMethodLabels[staged.result.info.export_method]
          }}<template v-if="staged.result.info.device_count">
            · {{ staged.result.info.device_count }} 台设备</template
          >
        </dd>
        <dt>大小</dt>
        <dd>{{ formatSize(staged.result.info.size) }}</dd>
        <dt>签名</dt>
        <dd>与登记一致</dd>
      </dl>
      <div class="inline-actions">
        <button type="button" class="text-button" :disabled="busy" @click="removeFile">
          移除安装包
        </button>
      </div>
    </div>
    <div v-else-if="staged?.state === 'failed'" class="upload-result bad" role="status">
      <strong>校验未通过</strong>
      <br />
      {{ staged.message }}
      <div class="inline-actions">
        <button type="button" class="text-button" :disabled="busy" @click="removeFile">
          移除文件
        </button>
      </div>
    </div>
    <p v-if="error || waiting" class="inline-error" role="alert">
      {{ error || '安装包还在上传，请稍候。' }}
    </p>
  </div>
</template>

<style scoped lang="scss">
.dropzone {
  display: grid;
  justify-items: center;
  gap: 4px;
  padding: 16px 12px;
  border: 1.5px dashed var(--ink);
  border-radius: var(--r);
  background: var(--bg);
  text-align: center;
}
.dropzone.drag,
.dropzone:has(.dropzone-pick:hover) {
  background: var(--yellow-soft);
  border-style: solid;
}
.dropzone-pick {
  display: grid;
  justify-items: center;
  gap: 1px;
  color: var(--ink);
}
.dropzone-pick strong {
  font-size: 14px;
}
.dropzone p {
  max-width: 40ch;
  color: var(--dim);
  font-size: 12px;
}
.upload-track {
  display: grid;
  gap: 7px;
}
.upload-line {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  overflow-wrap: anywhere;
}
.progress {
  height: 9px;
  overflow: hidden;
  border: 1.5px solid var(--ink);
  border-radius: 2px;
  background: var(--surface);
}
.progress i {
  display: block;
  height: 100%;
  background: var(--cyan);
}
.upload-result {
  padding: 9px 11px;
  border: 1.5px solid var(--ink);
  border-radius: var(--r);
  background: var(--yellow-soft);
  font-size: 13px;
}
.upload-result.bad {
  border: 2px solid var(--red-ink);
  background: var(--surface);
  color: var(--red-ink);
}
.upload-facts {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 3px 11px;
  margin: 7px 0 0;
}
.upload-facts dt {
  color: var(--dim);
}
.upload-facts dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.upload-result .inline-actions {
  margin-top: 8px;
}
.text-button {
  color: var(--blue-ink);
  font-weight: 700;
  text-decoration: underline;
  text-underline-offset: 3px;
}
.text-button:hover:not(:disabled) {
  color: var(--ink);
}
</style>
