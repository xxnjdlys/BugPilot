<script setup lang="ts">
import { ImagePlus, X } from 'lucide-vue-next'
import { computed, onMounted, onUnmounted, shallowRef, useTemplateRef, watch } from 'vue'
import {
  CLIENT_NORMALIZE_BYTES,
  effectiveImageType,
  fileError,
  IMAGE_TYPES,
  normalizeImageForUpload,
  validateDimensions,
} from '../uploads'

const props = defineProps<{ limit: number; disabled: boolean }>()
const emit = defineEmits<{ checking: [value: boolean] }>()
const files = defineModel<File[]>({ required: true })
const root = useTemplateRef<HTMLDivElement>('root')
const input = useTemplateRef<HTMLInputElement>('input')
const message = shallowRef('')
const checking = shallowRef(false)
const dragging = shallowRef(false)
const urls = new Map<File, string>()
let mounted = true
let pasteSeq = 0
let dragDepth = 0
const items = computed(() => files.value.map((file) => ({ file, url: urls.get(file) })))
const locked = computed(() => props.disabled || checking.value || files.value.length >= props.limit)
const acceptsDrop = computed(() => !props.disabled && !checking.value && props.limit > 0)

function resetDrag() {
  dragDepth = 0
  dragging.value = false
}

watch(locked, (isLocked) => {
  if (isLocked) resetDrag()
})

watch(
  files,
  (current) => {
    for (const [file, url] of urls) {
      if (!current.includes(file) && !checking.value) {
        URL.revokeObjectURL(url)
        urls.delete(file)
      }
    }
  },
  { flush: 'post' },
)

function distinctClipboardFile(file: File, existing: File[]): File {
  const generic = /^(?:image)?\.(png|jpe?g|webp)$/i.exec(file.name.trim())
  if (!generic) return file
  const hasSameName = existing.some((item) => item.name === file.name)
  if (!hasSameName && pasteSeq === 0) {
    pasteSeq += 1
    return file
  }
  pasteSeq += 1
  const ext = generic[1]?.toLowerCase() ?? 'png'
  return new File([file], `粘贴截图-${pasteSeq}.${ext}`, {
    type: file.type,
    lastModified: file.lastModified,
  })
}

async function add(incoming: File[], fromClipboard = false) {
  if (locked.value || !incoming.length) return
  checking.value = true
  emit('checking', true)
  const failures: string[] = []
  const next = [...files.value]
  try {
    for (const rawFile of incoming) {
      if (next.length >= props.limit) {
        failures.push(`最多可选择 ${props.limit} 张图片。`)
        break
      }
      const named = fromClipboard ? distinctClipboardFile(rawFile, next) : rawFile
      const candidate =
        named.size > CLIENT_NORMALIZE_BYTES && IMAGE_TYPES.includes(effectiveImageType(named))
          ? await normalizeImageForUpload(named)
          : named
      if (!mounted) return
      const invalid = fileError(candidate)
      if (invalid) {
        failures.push(`${rawFile.name || candidate.name}：${invalid}`)
        continue
      }
      const url = URL.createObjectURL(candidate)
      urls.set(candidate, url)
      const dimensions = await validateDimensions(url)
      if (!mounted) return
      if (dimensions) {
        failures.push(`${rawFile.name || candidate.name}：${dimensions}`)
        URL.revokeObjectURL(url)
        urls.delete(candidate)
      } else next.push(candidate)
    }
    if (mounted) {
      files.value = next
      message.value = failures.join(' ')
    }
  } finally {
    if (mounted) {
      checking.value = false
      emit('checking', false)
    }
  }
}

function extractClipboardImages(data: DataTransfer | null | undefined): File[] {
  if (!data) return []
  const direct = Array.from(data.files ?? []).filter((file) =>
    effectiveImageType(file).startsWith('image/'),
  )
  if (direct.length) return direct
  const fromItems: File[] = []
  for (const item of Array.from(data.items ?? [])) {
    if (item.kind !== 'file') continue
    const blob = item.getAsFile()
    if (
      blob &&
      (item.type.trim().toLowerCase().startsWith('image/') ||
        effectiveImageType(blob).startsWith('image/'))
    ) {
      fromItems.push(blob)
    }
  }
  return fromItems
}

function hasDraggedFiles(data: DataTransfer | null | undefined): boolean {
  if (!data) return true
  const types = Array.from(data.types ?? [])
  if (!types.length) return true
  return types.includes('Files')
}

function extractDroppedFiles(data: DataTransfer | null | undefined): File[] {
  if (!data) return []
  const direct = Array.from(data.files ?? [])
  if (direct.length) return direct
  const fromItems: File[] = []
  for (const item of Array.from(data.items ?? [])) {
    if (item.kind === 'file') {
      const file = item.getAsFile()
      if (file) fromItems.push(file)
    }
  }
  return fromItems
}

function pick(event: Event) {
  const field = event.currentTarget
  if (!(field instanceof HTMLInputElement)) return
  void add(Array.from(field.files ?? []))
  field.value = ''
}
function onDragEnter(event: DragEvent) {
  if (!hasDraggedFiles(event.dataTransfer)) return
  event.preventDefault()
  dragDepth += 1
  dragging.value = !locked.value
}
function onDragOver(event: DragEvent) {
  if (!hasDraggedFiles(event.dataTransfer)) return
  event.preventDefault()
  if (event.dataTransfer) {
    // 仅因已达上限锁定时保持 copy，避免真实浏览器在 dropEffect='none' 下抑制 drop 导致无法弹出上限提示。
    event.dataTransfer.dropEffect = acceptsDrop.value ? 'copy' : 'none'
  }
  if (dragDepth === 0) dragDepth = 1
  dragging.value = !locked.value
}
function onDragLeave(event: DragEvent) {
  if (!hasDraggedFiles(event.dataTransfer)) return
  const target = event.currentTarget
  if (target instanceof HTMLElement && event.relatedTarget instanceof Node) {
    if (target.contains(event.relatedTarget)) {
      dragDepth = Math.max(1, dragDepth - 1)
    } else {
      resetDrag()
    }
    return
  }
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) dragging.value = false
}
function onDrop(event: DragEvent) {
  resetDrag()
  if (!hasDraggedFiles(event.dataTransfer)) return
  event.preventDefault()
  const dropped = extractDroppedFiles(event.dataTransfer)
  if (!dropped.length) return
  if (locked.value) {
    if (
      !props.disabled &&
      !checking.value &&
      props.limit > 0 &&
      files.value.length >= props.limit
    ) {
      message.value = `最多可选择 ${props.limit} 张图片。`
    }
    return
  }
  void add(dropped, false)
}
defineExpose({
  handleDrop: onDrop,
  hasDraggedFiles,
})
function paste(event: ClipboardEvent) {
  // 顶层确认弹窗打开时，只由弹窗内的 ImagePicker 响应粘贴，避免同时贴进底层详情面板。
  const openDialog = document.querySelector('dialog[open]')
  if (openDialog && root.value && !openDialog.contains(root.value)) return
  const pasted = extractClipboardImages(event.clipboardData)
  if (!pasted.length || locked.value) return
  event.preventDefault()
  void add(pasted, true)
}
function remove(file: File) {
  files.value = files.value.filter((item) => item !== file)
  message.value = ''
}
onMounted(() => {
  window.addEventListener('paste', paste)
  window.addEventListener('dragend', resetDrag)
  window.addEventListener('blur', resetDrag)
})
onUnmounted(() => {
  mounted = false
  window.removeEventListener('paste', paste)
  window.removeEventListener('dragend', resetDrag)
  window.removeEventListener('blur', resetDrag)
  for (const url of urls.values()) URL.revokeObjectURL(url)
})
</script>

<template>
  <div
    ref="root"
    class="picker stack"
    :class="{ drag: dragging && !locked }"
    @dragenter="onDragEnter"
    @dragover="onDragOver"
    @dragleave="onDragLeave"
    @drop="onDrop"
  >
    <input ref="input" type="file" :accept="IMAGE_TYPES.join(',')" multiple hidden @change="pick" />
    <div class="picker-top">
      <div>
        <div class="picker-title">
          <strong>截图</strong>
          <span class="drag-cue-slot" aria-live="polite">
            <span v-if="dragging && !locked" class="drag-cue">松开即可添加</span>
          </span>
        </div>
        <p class="quiet small">
          支持拖入、粘贴，或从相册/文件选取。PNG、JPEG、WebP，最多 {{ limit }} 张，每张 10 MiB
          以内。
        </p>
      </div>
      <button
        class="button button-secondary"
        type="button"
        :disabled="locked"
        @click="input?.click()"
      >
        <ImagePlus :size="16" /> 选择图片
      </button>
    </div>
    <span v-if="checking" class="small quiet" role="status">正在检查图片…</span>
    <p v-if="message" class="inline-error" role="alert">{{ message }}</p>
    <p v-if="limit === 0" class="quiet small">这个问题的截图已达上限。</p>
    <ul v-if="items.length" class="image-list" aria-label="待上传图片">
      <li v-for="(item, index) in items" :key="item.url ?? index">
        <img v-if="item.url" :src="item.url" alt="" draggable="false" />
        <div class="image-meta">
          <span :title="item.file.name">{{ item.file.name }}</span><button
            class="button button-icon"
            type="button"
            :disabled="disabled || checking"
            :aria-label="`移除 ${item.file.name}`"
            @click="remove(item.file)"
          >
            <X :size="16" />
          </button>
        </div>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.picker {
  padding: 13px;
  border: 2px dashed var(--ink);
  border-radius: var(--r-c);
  transition:
    background-color var(--motion),
    box-shadow var(--motion);
}
.picker.drag {
  background: var(--yellow-soft);
  border-style: solid;
  box-shadow: var(--sh-s);
}
.picker-top {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  justify-content: space-between;
}
.picker-title {
  display: flex;
  align-items: center;
  gap: 8px;
}
.drag-cue {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border: 1.5px solid var(--ink);
  border-radius: 3px;
  background: var(--yellow);
  color: var(--ink);
  font-size: 12px;
  font-weight: 700;
  line-height: 1.3;
}
.picker-top p {
  margin-top: 3px;
}
.image-list {
  list-style: none;
  padding: 0;
  margin: 0;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 120px), 1fr));
  gap: 8px;
}
.image-list li {
  min-width: 0;
  border: 2px solid var(--ink);
  border-radius: var(--r-c);
  box-shadow: 2px 2px 0 #111;
  overflow: hidden;
  background: var(--surface);
}
.image-list img {
  width: 100%;
  height: 76px;
  display: block;
  object-fit: cover;
  background: #fff;
}
.image-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-inline-start: 7px;
}
.image-meta span {
  color: var(--muted);
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.image-meta .button {
  flex-shrink: 0;
}
</style>
