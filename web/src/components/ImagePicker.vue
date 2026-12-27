<script setup lang="ts">
import { ImagePlus, X } from 'lucide-vue-next'
import { computed, onMounted, onUnmounted, shallowRef, useTemplateRef, watch } from 'vue'
import { fileError, IMAGE_TYPES, validateDimensions } from '../uploads'

const props = defineProps<{ limit: number; disabled: boolean }>()
const emit = defineEmits<{ checking: [value: boolean] }>()
const files = defineModel<File[]>({ required: true })
const input = useTemplateRef<HTMLInputElement>('input')
const message = shallowRef('')
const checking = shallowRef(false)
const urls = new Map<File, string>()
let mounted = true
const items = computed(() => files.value.map((file) => ({ file, url: urls.get(file) })))
const locked = computed(() => props.disabled || checking.value || files.value.length >= props.limit)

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

async function add(incoming: File[]) {
  if (locked.value || !incoming.length) return
  checking.value = true
  emit('checking', true)
  const failures: string[] = []
  const next = [...files.value]
  try {
    for (const file of incoming) {
      if (next.length >= props.limit) {
        failures.push(`最多可选择 ${props.limit} 张图片。`)
        break
      }
      const invalid = fileError(file)
      if (invalid) {
        failures.push(`${file.name}：${invalid}`)
        continue
      }
      const url = URL.createObjectURL(file)
      urls.set(file, url)
      const dimensions = await validateDimensions(url)
      if (!mounted) return
      if (dimensions) {
        failures.push(`${file.name}：${dimensions}`)
        URL.revokeObjectURL(url)
        urls.delete(file)
      } else next.push(file)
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

function pick(event: Event) {
  const field = event.currentTarget
  if (!(field instanceof HTMLInputElement)) return
  void add(Array.from(field.files ?? []))
  field.value = ''
}
function paste(event: ClipboardEvent) {
  const pasted = Array.from(event.clipboardData?.files ?? []).filter((file) =>
    file.type.startsWith('image/'),
  )
  if (!pasted.length || locked.value) return
  event.preventDefault()
  void add(pasted)
}
function remove(file: File) {
  files.value = files.value.filter((item) => item !== file)
  message.value = ''
}
onMounted(() => window.addEventListener('paste', paste))
onUnmounted(() => {
  mounted = false
  window.removeEventListener('paste', paste)
  for (const url of urls.values()) URL.revokeObjectURL(url)
})
</script>

<template>
  <div class="picker stack">
    <input ref="input" type="file" :accept="IMAGE_TYPES.join(',')" multiple hidden @change="pick" />
    <div class="picker-top">
      <div>
        <strong>截图</strong>
        <p class="quiet small">
          支持粘贴、从相册或文件选取。PNG、JPEG、WebP，最多 {{ limit }} 张，每张 10 MiB 以内。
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
        <img v-if="item.url" :src="item.url" alt="" />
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
}
.picker-top {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  justify-content: space-between;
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
