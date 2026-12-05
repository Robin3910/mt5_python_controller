import { fileURLToPath, URL } from 'node:url'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  build: {
    // 压缩用 terser，不用 esbuild 的内置压缩。
    //
    // esbuild 是 Go 程序，压缩时用**递归**遍历 AST 打印表达式
    // （internal/js_printer.printExpr）。Go 的 goroutine 栈上限是 1GB，
    // 一旦整包 AST 深到那个量级就会 `fatal error: stack overflow`，
    // 表现为构建随机失败：
    //   [vite:esbuild-transpile] The service was stopped
    //   runtime: goroutine stack exceeds 1000000000-byte limit
    //
    // 本项目 chunk 多（70+）、单包 AST 大，踩中了这个阈值。
    // 这是 Go 运行时的硬限制，**升级 esbuild 版本也修不掉**
    // （实测 0.21.5 / 0.25.12 / 0.28.2 在同样深度下同样崩）。
    //
    // terser 是纯 JS 实现，没有这个栈上限问题。
    // esbuild 仍负责 transform（TS/JSX 降级），那部分不受影响。
    minify: 'terser',
    terserOptions: {
      // compress.passes=3 让 terser 多跑几轮，能再压掉一点体积。
      // compress.drop_console 保持关闭 —— 生产环境可能需要保留错误日志。
      compress: { passes: 3 },
      format: { comments: false },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': 'http://localhost:8000',
      '/webhook': 'http://localhost:8000',
      '/health': 'http://localhost:8000',
      '/ws': { target: 'ws://localhost:8000', ws: true },
    },
  },
})
