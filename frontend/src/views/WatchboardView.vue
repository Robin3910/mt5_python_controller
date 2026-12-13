<script setup lang="ts">
// 独立看板页：K 线图 + 趋势得分 + 新闻日历。
// 页面只负责网格骨架；后续加内容 = 往网格里再插一张 WbCard。
import { computed } from 'vue'
import WbCard from '@/components/watchboard/WbCard.vue'
import WbKlinePanel from '@/components/watchboard/WbKlinePanel.vue'
import WbTrendPanel from '@/components/watchboard/WbTrendPanel.vue'
import WbAiScorePanel from '@/components/watchboard/WbAiScorePanel.vue'
import WbNewsPanel from '@/components/watchboard/WbNewsPanel.vue'
import { useNewsStore } from '@/stores/news'

const news = useNewsStore()
const newsBadge = computed(() =>
  news.state === 'ok' ? '开单正常' : news.state === 'paused' ? '已停止做单' : '黑名单中',
)
const newsBadgeTone = computed<'ok' | 'warn' | 'danger' | 'muted'>(() =>
  news.state === 'blocked' ? 'danger' : news.state === 'paused' ? 'warn' : 'ok',
)
</script>

<template>
  <div class="watchboard">
    <header class="wb-head">
      <div>
        <h1 class="wb-title">看板</h1>
        <p class="wb-subtitle">行情趋势 · K 线结构 · 财经日历</p>
      </div>
      <RouterLink class="wb-head-link" to="/news-calendar">财经日历设置 →</RouterLink>
    </header>

    <div class="wb-grid">
      <WbCard
        class="wb-span-kline"
        title="K 线图"
        subtitle="K 线 + EMA / RSI · SMC：PDZ / OB / FVG / 九转（MT5 服务器时间）"
      >
        <WbKlinePanel />
      </WbCard>

      <WbCard
        class="wb-span-trend"
        title="趋势"
        subtitle="EMA / RSI 多空得分与当前价"
      >
        <WbTrendPanel />
      </WbCard>

      <WbCard
        class="wb-span-ai"
        title="AI 评分"
        subtitle="双画像因子评分 · 每 5 分钟计算 · 仅供看板观察"
      >
        <WbAiScorePanel />
      </WbCard>

      <WbCard
        class="wb-span-news"
        title="新闻日历"
        subtitle="高影响数据黑名单 · 只影响新开仓"
        :badge="newsBadge"
        :badge-tone="newsBadgeTone"
      >
        <template #actions>
          <RouterLink class="wb-card-link" to="/news-calendar">设置 →</RouterLink>
        </template>
        <WbNewsPanel />
      </WbCard>
    </div>
  </div>
</template>

<style scoped>
.watchboard {
  width: 100%;
  max-width: 1440px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
  overflow-x: hidden;
}
.wb-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 0 2px;
}
.wb-title {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
  letter-spacing: .01em;
  color: var(--text, #e8edf5);
}
.wb-subtitle {
  margin: 4px 0 0;
  font-size: 11px;
  color: var(--muted, #7b8ba8);
}
.wb-head-link,
.wb-card-link {
  font-size: 11px;
  color: var(--primary, #2563ea);
  text-decoration: none;
  transition: color .15s ease;
}
.wb-head-link:hover,
.wb-card-link:hover { text-decoration: underline; }
.wb-head-link:focus-visible,
.wb-card-link:focus-visible {
  outline: 2px solid var(--primary, #2563ea);
  outline-offset: 2px;
  border-radius: 4px;
}
.wb-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 12px;
  align-items: start;
}
.wb-card-link { white-space: nowrap; padding: 2px 0; }
@media (min-width: 768px) {
  .wb-grid { grid-template-columns: repeat(12, minmax(0, 1fr)); }
  .wb-span-kline { grid-column: span 12; }
  .wb-span-trend { grid-column: span 12; }
  .wb-span-ai { grid-column: span 12; }
  .wb-span-news { grid-column: span 12; }
}
@media (min-width: 1024px) {
  .wb-grid { grid-template-columns: repeat(12, minmax(0, 1fr)); }
  .wb-span-kline { grid-column: span 7; }
  .wb-span-trend { grid-column: span 5; }
  .wb-span-ai { grid-column: span 12; }
  .wb-span-news { grid-column: span 12; }
}
@media (min-width: 1440px) {
  .wb-span-kline { grid-column: span 8; }
  .wb-span-trend { grid-column: span 4; }
}
@media (prefers-reduced-motion: reduce) {
  .watchboard * { transition: none !important; }
}
</style>
