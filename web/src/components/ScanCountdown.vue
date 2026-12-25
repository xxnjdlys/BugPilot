<script setup lang="ts">
import { computed } from 'vue'
import { useScanCountdown } from '../composables/useScanCountdown'

const { remaining, running } = useScanCountdown()
const status = computed(() => {
  if (remaining.value === undefined) return '读取中…'
  if (remaining.value === null) return '时间未获取'
  return running.value ? '执行中' : '等待扫描'
})
const countdown = computed(() => {
  const seconds = remaining.value
  if (!seconds) return null
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor(seconds / 60) % 60
  const rest = seconds % 60
  const units = hours ? [hours, minutes, rest] : [minutes, rest]
  return {
    digits: units.map((unit) => String(unit).padStart(2, '0')).join(':'),
    label: `${hours ? `${hours} 小时 ` : ''}${minutes} 分 ${rest} 秒`,
  }
})
</script>

<template>
  <div
    class="scan-countdown"
    role="timer"
    :aria-label="`下次自动扫描：${countdown?.label ?? status}`"
  >
    <span class="scan-label" aria-hidden="true">
      <span class="scan-label-full">下次自动扫描</span>
      <span class="scan-label-short">下次扫描</span>
    </span>
    <span class="scan-face" aria-hidden="true">
      <template v-if="countdown">
        <span
          v-for="(digit, index) in countdown.digits"
          :key="index"
          class="scan-digit"
          :class="{ 'scan-colon': digit === ':' }"
          >{{ digit }}</span
        >
      </template>
      <span v-else class="scan-status">{{ status }}</span>
    </span>
  </div>
</template>

<style scoped lang="scss">
.scan-countdown {
  display: flex;
  align-items: center;
  overflow: hidden;
  border: 2px solid var(--ink);
  border-radius: var(--r);
  background: var(--surface);
  white-space: nowrap;
}
.scan-label {
  padding-inline: 8px;
  font-size: 12px;
  font-weight: 700;
}
.scan-label-short {
  display: none;
}
.scan-face {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 2px;
  min-width: 84px;
  height: 28px;
  padding: 2px 3px;
  background: var(--ink);
  color: #ffbf55;
}
.scan-digit {
  position: relative;
  isolation: isolate;
  display: grid;
  place-items: center;
  width: 17px;
  height: 24px;
  border-radius: 2px;
  background: #272522;
  font: 700 17px/1 var(--font-mono);
}
.scan-digit::before {
  position: absolute;
  z-index: -1;
  inset: 50% 0 auto;
  height: 1px;
  background: #5d594f;
  content: '';
}
.scan-colon {
  width: 8px;
  background: none;
  font-size: 12px;
}
.scan-colon::before {
  display: none;
}
.scan-status {
  padding-inline: 4px;
  font-size: 12px;
  font-weight: 700;
}
@media (max-width: 720px) {
  .scan-label-full {
    display: none;
  }
  .scan-label-short {
    display: inline;
  }
}
@media (max-width: 360px) {
  .scan-label {
    padding-inline: 4px;
  }
  .scan-face {
    gap: 1px;
    padding-inline: 2px;
  }
  .scan-digit {
    width: 13px;
    font-size: 15px;
  }
  .scan-colon {
    width: 6px;
    font-size: 10px;
  }
}
</style>
