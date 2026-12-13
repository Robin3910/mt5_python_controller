<script setup lang="ts">
// 看板通用卡片壳：标题 + 可选状态徽章 + 操作区插槽 + 内容插槽。
// 后续往看板加新 widget 时直接套这层壳，布局/间距保持一致。
defineProps<{
  title: string
  subtitle?: string
  badge?: string
  badgeTone?: 'ok' | 'warn' | 'danger' | 'muted'
}>()
</script>

<template>
  <section class="wb-card" :aria-label="title">
    <header class="wb-card-head">
      <div class="wb-card-title-wrap">
        <p class="wb-card-title"><span class="wb-bar"></span>{{ title }}</p>
        <p v-if="subtitle" class="wb-card-sub">{{ subtitle }}</p>
      </div>
      <div class="wb-card-actions">
        <span v-if="badge" class="wb-badge" :class="badgeTone ?? 'muted'">{{ badge }}</span>
        <slot name="actions"></slot>
      </div>
    </header>
    <div class="wb-card-body">
      <slot></slot>
    </div>
  </section>
</template>

<style scoped>
.wb-card {
  border-radius: 12px;
  border: 1px solid rgba(100, 130, 200, 0.18);
  background: rgba(14, 22, 40, 0.72);
  box-shadow: 0 2px 12px rgba(0, 0, 0, 0.35);
  padding: 12px;
  display: flex;
  flex-direction: column;
  min-width: 0;
  overflow: hidden;
}
@media (min-width: 1024px) { .wb-card { padding: 16px; } }
.wb-card-head {
  display: flex; align-items: flex-start; justify-content: space-between;
  gap: 12px; flex-wrap: wrap; padding: 0 2px; margin-bottom: 12px;
}
.wb-card-title-wrap { min-width: 0; }
.wb-card-title {
  display: flex; align-items: center; gap: 6px; margin: 0;
  font-size: 12px; font-weight: 600; color: var(--text, #e6ebf4);
  letter-spacing: .02em;
}
.wb-bar { width: 3px; height: 12px; border-radius: 2px; background: var(--primary, #2563eb); flex-shrink: 0; }
.wb-card-sub { margin: 3px 0 0; font-size: 10px; line-height: 1.5; color: var(--muted, #7b8ba8); }
.wb-card-actions { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
.wb-badge {
  padding: 2px 8px; border-radius: 999px; border: 1px solid rgba(100,130,200,.22);
  background: rgba(255,255,255,.04); color: var(--muted, #7b8ba8);
  font-size: 10px; white-space: nowrap; font-variant-numeric: tabular-nums;
}
.wb-badge.ok { background: rgba(34,197,94,.15); border-color: rgba(34,197,94,.3); color: #22c55e; }
.wb-badge.warn { background: rgba(245,158,11,.15); border-color: rgba(245,158,11,.3); color: #fbbf24; }
.wb-badge.danger { background: rgba(239,68,68,.15); border-color: rgba(239,68,68,.35); color: #f87171; }
.wb-card-body { min-width: 0; flex: 1; }
.wb-card-body :deep(.card) { box-shadow: none; backdrop-filter: none; -webkit-backdrop-filter: none; }
@media (prefers-reduced-motion: reduce) { .wb-card * { transition: none !important; } }
</style>
