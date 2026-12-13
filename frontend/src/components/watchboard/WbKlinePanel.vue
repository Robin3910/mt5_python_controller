<script setup lang="ts">
// 看板 · K 线图面板：工具栏（品种/周期/刷新）+ K 线/EMA/RSI + SMC 开关（复用 TrendPanel 的 chart 视图）。
// 与趋势面板共用 symbol-storage-prefix，保证两张卡片默认品种一致。
import HubTrendEmbed from '@/components/HubTrendEmbed.vue'
</script>

<template>
  <div class="wb-kline">
    <HubTrendEmbed view="chart" symbol-storage-prefix="trend:watchboard:symbol" />
  </div>
</template>

<style scoped>
.wb-kline { min-width: 0; }
.wb-kline :deep(.trend-chart) { height: 460px; }
@media (max-width: 640px) { .wb-kline :deep(.trend-chart) { height: 340px; } }
@media (prefers-reduced-motion: reduce) { .wb-kline * { transition: none !important; } }
</style>
