<script setup lang="ts">
// 看板 · 趋势面板：只展示 EMA/RSI 多空得分与当前价（复用 TrendPanel 的 score 视图）。
import HubTrendEmbed from '@/components/HubTrendEmbed.vue'
</script>

<template>
  <div class="wb-trend">
    <HubTrendEmbed view="score" symbol-storage-prefix="trend:watchboard:symbol" />
    <div class="wb-trend-foot">
      <RouterLink class="wb-link" to="/trend">前往完整趋势面板 →</RouterLink>
      <RouterLink class="wb-link muted-link" to="/news-calendar">财经日历设置 →</RouterLink>
    </div>
  </div>
</template>

<style scoped>
.wb-trend { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.wb-trend-foot { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; padding: 0 2px; }
.wb-link { font-size: 11px; color: var(--primary, #2563eb); text-decoration: none; transition: color .15s; }
.wb-link:hover { text-decoration: underline; }
.wb-link:focus-visible { outline: 2px solid var(--primary, #2563eb); outline-offset: 2px; border-radius: 4px; }
.muted-link { color: var(--muted, #7b8ba8); }
</style>
