<script setup lang="ts">
import { Activity, Image, MessageSquare } from 'lucide-vue-next'
import { computed, shallowRef } from 'vue'
import { attachmentUrl } from '../api'
import type { BugEvent } from '../api'
import { dateText } from '../presentation'

const props = defineProps<{ events: BugEvent[] }>()
const ordered = computed(() => [...props.events].sort((a, b) => a.id - b.id))
const broken = shallowRef<number[]>([])
const eventLabels: Record<string, string> = {
  created: '提交了问题',
  comment: '添加了评论',
  attachment: '上传了截图',
  release: '发布了复测',
  more: '请求补充',
  manual: '转人工确认',
  close: '关闭了问题',
  reopen: '打回并重开',
  retry: '重新排队',
  start_preview: '启动了隔离预览',
  stop_preview: '停止了隔离预览',
  preview: '更新了预览状态',
  wechat: '更新了微信预览',
  merge: '更新了合并状态',
  resolve_conflict: '发起了冲突修复',
  agent: '更新了修复进度',
}
</script>

<template>
  <section class="panel" aria-labelledby="timeline-title" data-od-id="issue-timeline">
    <div class="panel-head">
      <div>
        <h2 id="timeline-title">时间线</h2>
        <p class="quiet small">状态变化、评论与截图</p>
      </div>
    </div>
    <ol v-if="ordered.length" class="timeline">
      <li v-for="event in ordered" :key="event.id" class="timeline-item">
        <span class="timeline-icon"
          ><MessageSquare v-if="event.kind === 'comment'" :size="14" /><Image
            v-else-if="event.attachment_id != null"
            :size="14" /><Activity v-else :size="14"
        /></span>
        <div class="timeline-content">
          <div class="timeline-head">
            <strong>{{ event.actor || '系统' }}</strong>
            <span
              v-if="!event.text || ['created', 'attachment', 'comment'].includes(event.kind)"
              class="quiet small"
              >{{ eventLabels[event.kind] ?? event.kind }}</span
            >
            <time class="quiet small mono" :datetime="event.created_at">{{
              dateText(event.created_at, true)
            }}</time>
          </div>
          <p v-if="event.text && !['created', 'attachment'].includes(event.kind)" class="pre-wrap">
            {{ event.text }}
          </p>
          <a
            v-if="event.attachment_id != null"
            class="timeline-image text-link"
            :href="attachmentUrl(event.attachment_id)"
            target="_blank"
            rel="noopener noreferrer"
          >
            <img
              v-if="!broken.includes(event.id)"
              :src="attachmentUrl(event.attachment_id)"
              :alt="event.text || `截图 ${event.attachment_id}`"
              loading="lazy"
              @error="broken = [...broken, event.id]"
            />
            <span>{{
              broken.includes(event.id) ? '无法预览，尝试打开截图' : '在新标签打开截图'
            }}</span>
          </a>
        </div>
      </li>
    </ol>
    <div v-else class="inset quiet">暂无活动记录。</div>
  </section>
</template>

<style scoped lang="scss">
.timeline {
  list-style: none;
  padding: 17px;
  margin: 0;
}
.timeline-item {
  position: relative;
  display: grid;
  grid-template-columns: 29px minmax(0, 1fr);
  gap: 10px;
  padding-bottom: 15px;
}
.timeline-item:last-child {
  padding-bottom: 0;
}
.timeline-item:not(:last-child)::after {
  content: '';
  position: absolute;
  left: 14px;
  top: 30px;
  bottom: 0;
  width: 1px;
  background: var(--border);
}
.timeline-icon {
  place-items: center;
  display: grid;
  width: 28px;
  height: 28px;
  background: var(--surface);
  border: 2px solid var(--ink);
  border-radius: 3px;
  color: var(--ink-2);
}
.timeline-content {
  min-width: 0;
  padding-top: 3px;
  display: grid;
  gap: 5px;
}
.timeline-head {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 8px;
  overflow-wrap: anywhere;
}
.timeline-head time {
  margin-inline-start: auto;
}
.timeline-image {
  display: grid;
  justify-items: start;
  gap: 4px;
  width: fit-content;
  max-width: 100%;
  font-size: 12px;
}
.timeline-image img {
  display: block;
  width: min(100%, 280px);
  max-height: 190px;
  object-fit: contain;
  border: 2px solid var(--ink);
  border-radius: var(--r-c);
  box-shadow: var(--sh-s);
  background: #fff;
}
@media (max-width: 490px) {
  .timeline-head time {
    margin-inline-start: 0;
    flex-basis: 100%;
  }
}
</style>
