import { fileURLToPath, URL } from 'node:url'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 本地校验：API 走已发布的 nginx（9527）。勿提交。
export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:9527',
      '/webhook': 'http://127.0.0.1:9527',
      '/health': 'http://127.0.0.1:9527',
      '/ws': { target: 'ws://127.0.0.1:9527', ws: true },
    },
  },
})
