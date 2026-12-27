<script setup lang="ts">
import { ArrowRight, KeyRound } from 'lucide-vue-next'
import { shallowRef, useTemplateRef } from 'vue'
import BrandMark from '../components/BrandMark.vue'

const props = defineProps<{ pending: boolean; error: string; firstRun?: boolean }>()
const emit = defineEmits<{ login: [code: string] }>()
const code = shallowRef('')
const invalid = shallowRef(false)
const input = useTemplateRef<HTMLInputElement>('codeInput')

function submit() {
  if (props.pending) return
  const value = code.value.trim()
  invalid.value = !value || value.length > 128
  if (invalid.value) input.value?.focus()
  else emit('login', value)
}
</script>

<template>
  <main class="login-page">
    <section class="login-form-side" data-od-id="login">
      <BrandMark />
      <div class="login-body">
        <span class="icon-tile login-key"><KeyRound :size="21" /></span>
        <h1>登录工作台</h1>
        <p v-if="firstRun" class="quiet">
          首次使用，请在运行 BugPilot 服务的电脑终端执行以下命令，创建管理员邀请码。
        </p>
        <p v-else class="quiet">输入管理员给你的邀请码，进入你有权访问的项目。</p>
        <code v-if="firstRun" class="onboard-command mono"
          >"$HOME/.local/bin/bugpilot" admin-code</code
        >
        <form class="form-stack login-form" novalidate @submit.prevent="submit">
          <label class="field" for="invite-code">
            <span>邀请码</span>
            <input
              id="invite-code"
              ref="codeInput"
              v-model="code"
              class="input mono"
              type="password"
              maxlength="128"
              required
              :disabled="pending"
              :aria-invalid="invalid || Boolean(error)"
              :aria-describedby="invalid ? 'invite-error' : undefined"
              autocomplete="off"
              autocapitalize="none"
              :spellcheck="false"
              placeholder="输入邀请码"
              @input="invalid = false"
            />
          </label>
          <p v-if="invalid" id="invite-error" class="inline-error" role="alert">
            请输入有效的邀请码。
          </p>
          <p v-else-if="error" class="inline-error" role="alert">{{ error }}</p>
          <button class="button button-primary" type="submit" :disabled="pending">
            {{ pending ? '正在登录…' : '进入工作台' }} <ArrowRight v-if="!pending" :size="17" />
          </button>
        </form>
        <p v-if="firstRun" class="login-help">将终端显示的邀请码粘贴到上方。请勿分享管理员码。</p>
        <p v-else class="login-help">没有邀请码？请联系项目管理员。</p>
      </div>
      <span class="login-foot">提报 · 修复 · 复测</span>
    </section>
    <aside class="login-story" data-od-id="login-workflow">
      <div class="login-story-content">
        <span class="login-story-label"><i></i> 缺陷流转</span>
        <p class="login-title">从发现问题，<br />到确认修复。</p>
        <p class="login-story-copy">把现场、修复记录和复测结果留在同一个工作台。</p>
        <div class="login-steps" aria-label="提报、修复、复测">
          <span><i></i>提报</span><span><i></i>修复</span><span><i></i>复测</span>
        </div>
      </div>
    </aside>
  </main>
</template>
