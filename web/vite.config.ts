import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [vue()],
  build: {
    emptyOutDir: true,
    manifest: 'manifest.json',
    license: { fileName: 'licenses/THIRD-PARTY.md' },
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules/lucide-vue-next/')) {
            return 'icons'
          }
        },
      },
    },
  },
  server: {
    // 显式绑 IPv4 回环：localhost 在本机先解析为 ::1，vite 只绑 ::1 时
    // 127.0.0.1 连不上。后端防护对 127.0.0.1 与 localhost 同等放行。
    host: '127.0.0.1',
    proxy: {
      // 保留浏览器 Host：后端按 Origin/Host 同源校验跨站写入，
      // 改写 Host 会让本机预览的登录被判为跨站（security.guard）。
      '/api': {
        target: process.env.BUGPILOT_API_URL ?? 'http://127.0.0.1:18761',
        changeOrigin: false,
      },
    },
  },
  test: { environment: 'jsdom' },
})
