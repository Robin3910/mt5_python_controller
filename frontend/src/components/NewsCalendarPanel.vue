<script setup lang="ts">
// 财经日历看板面板：状态条 + 近期事件（按日分组）。
// 设置仍在财经日历独立页维护，这里只读展示，含「只看我的黑名单」切换与刷新。
import { computed, onActivated, onDeactivated, ref } from 'vue'
import { ElMessage } from 'element-plus'
import 'element-plus/es/components/message/style/css'
import { useNewsStore } from '@/stores/news'
import type { NewsEvent } from '@/api/news'

const news = useNewsStore()
const nowTick = ref(Date.now())
let tickTimer: number | undefined

const remainingSec = computed(() => {
  void nowTick.value
  if (!news.blocked || !news.until) return 0
  const serverNow = Date.now() + news.serverSkew
  return Math.max(0, Math.floor((news.until * 1000 - serverNow) / 1000))
})
const remainingText = computed(() => {
  const total = remainingSec.value
  if (total <= 0) return ''
  if (total >= 3600) return `${Math.floor(total / 3600)} 小时 ${Math.floor((total % 3600) / 60)} 分`
  const m = Math.floor(total / 60)
  const s = total % 60
  return m > 0 ? `${m} 分 ${s} 秒` : `${s} 秒`
})

const newsEventGroups = computed(() => {
  const groups = new Map<string, NewsEvent[]>()
  for (const ev of news.events) {
    const day = ev.event_time_text.slice(0, 10)
    if (!groups.has(day)) groups.set(day, [])
    groups.get(day)!.push(ev)
  }
  return Array.from(groups.entries()).map(([day, list]) => ({ day, list }))
})

const onlyMyBlackout = ref(true)
const visibleNewsGroups = computed(() => {
  if (!onlyMyBlackout.value) return newsEventGroups.value
  return newsEventGroups.value
    .map((g) => ({ day: g.day, list: g.list.filter((e) => e.in_blackout) }))
    .filter((g) => g.list.length > 0)
})

const IMPACT_LABELS: Record<string, string> = { high: '高影响', medium: '中影响', low: '低影响', holiday: '休市' }
const impactLabel = (impact: string) => IMPACT_LABELS[impact] || impact

async function refreshCalendar(): Promise<void> {
  ElMessage.success(await news.refresh())
}

onActivated(() => {
  nowTick.value = Date.now()
  void news.fetch()
  tickTimer = window.setInterval(() => { nowTick.value = Date.now() }, 1000)
})
onDeactivated(() => { if (tickTimer) window.clearInterval(tickTimer) })
</script>

<template>
  <div class="wb-news">
    <div class="news-banner" :class="news.state">
      <span class="news-banner-dot" aria-hidden="true"></span>
      <div class="news-banner-body">
        <p class="news-banner-title">
          <template v-if="news.state === 'paused'">已手动停止做单</template>
          <template v-else-if="news.state === 'blocked'">数据公布时段，已停止新开仓<template v-if="remainingText"> · 预计还有 {{ remainingText }} 恢复</template></template>
          <template v-else>开单正常<template v-if="news.status?.reason"> · {{ news.status.reason }}</template></template>
        </p>
      </div>
      <span class="news-state-badge" :class="news.state">{{ news.state === 'ok' ? '正常' : news.state === 'paused' ? '已停单' : '黑名单中' }}</span>
    </div>
    <p class="news-hint">只影响<strong>新开仓</strong>：已有持仓的止损止盈照常执行。</p>

    <div class="news-head">
      <p class="news-head-title">近期事件 <span class="news-tz">（{{ news.calendar.timezone }}）</span></p>
      <div class="news-actions">
        <button type="button" class="pf-btn pf-btn-mini" :class="{ 'pf-btn-danger': onlyMyBlackout }" :aria-pressed="onlyMyBlackout" @click="onlyMyBlackout = !onlyMyBlackout">
          {{ onlyMyBlackout ? '只看我的黑名单' : '看全部' }}
        </button>
        <button type="button" class="pf-btn pf-btn-mini" :disabled="news.saving" @click="refreshCalendar">刷新</button>
      </div>
    </div>

    <p v-if="news.loading" class="news-hint2">加载中…</p>
    <p v-else-if="!visibleNewsGroups.length" class="news-hint2">{{ onlyMyBlackout ? '近期没有落入你黑名单的事件' : '近期暂无事件' }}</p>
    <div v-else class="news-days">
      <div v-for="group in visibleNewsGroups" :key="group.day" class="news-day">
        <p class="news-day-title">{{ group.day }}</p>
        <ul class="pf-list news-list">
          <li v-for="ev in group.list" :key="ev.event_id" class="news-event">
            <div class="news-event-main">
              <p class="news-event-title">
                <span :title="ev.original_title">{{ ev.title }}</span>
                <span class="news-impact" :class="ev.impact">{{ impactLabel(ev.impact) }}</span>
                <span v-if="ev.in_blackout" class="news-flag">黑名单</span>
              </p>
              <p class="news-event-meta">
                {{ ev.event_time_text.slice(11) }} · {{ ev.country }}<template v-if="ev.forecast"> · 预期 {{ ev.forecast }}</template><template v-if="ev.previous"> · 前值 {{ ev.previous }}</template>
              </p>
              <p v-if="ev.block_reason" class="news-event-why">{{ ev.block_reason }}</p>
            </div>
          </li>
        </ul>
      </div>
    </div>

    <p class="news-fresh">
      <template v-if="news.calendar.fetched_at">日历数据更新于 {{ news.calendar.fetched_at_text }}</template>
      <template v-else>尚未获取到日历数据</template>
      <template v-if="news.calendar.stale">，更新可能已失败，当前展示的是上次数据（黑名单可能不完整）</template>
    </p>
    <p v-if="news.error" class="pf-error">{{ news.error }}</p>
  </div>
</template>

<style scoped>
.wb-news { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.news-banner { display: flex; align-items: flex-start; gap: 8px; padding: 10px 12px; border-radius: 8px; border: 1px solid rgba(34,197,94,.35); background: rgba(34,197,94,.1); }
.news-banner.paused { border-color: rgba(245,158,11,.4); background: rgba(245,158,11,.1); }
.news-banner.blocked { border-color: rgba(239,68,68,.45); background: rgba(239,68,68,.12); }
.news-banner-dot { width: 7px; height: 7px; margin-top: 5px; flex-shrink: 0; border-radius: 50%; background: #22c55e; }
.news-banner.paused .news-banner-dot { background: #f59e0b; }
.news-banner.blocked .news-banner-dot { background: #ef4444; }
.news-banner-body { flex: 1; min-width: 0; }
.news-banner-title { margin: 0; font-size: 12px; font-weight: 600; color: var(--text, #e6ebf4); }
.news-state-badge { padding: 2px 8px; border-radius: 999px; font-size: 10px; font-weight: 600; white-space: nowrap; border: 1px solid rgba(34,197,94,.3); background: rgba(34,197,94,.15); color: #22c55e; }
.news-state-badge.paused { border-color: rgba(245,158,11,.3); background: rgba(245,158,11,.15); color: #fbbf24; }
.news-state-badge.blocked { border-color: rgba(239,68,68,.35); background: rgba(239,68,68,.15); color: #f87171; }
.news-hint { margin: 0; padding: 8px 10px; border-radius: 8px; background: rgba(37,99,235,.08); border: 1px solid rgba(37,99,235,.28); font-size: 10px; line-height: 1.6; color: var(--muted, #7b8ba8); }
.news-hint strong { color: var(--text, #e6ebf4); }
.news-hint2, .news-fresh { margin: 0; font-size: 10px; line-height: 1.6; color: var(--muted, #7b8ba8); }
.news-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.news-head-title { margin: 0; font-size: 12px; font-weight: 600; color: var(--text, #e6ebf4); }
.news-tz { font-weight: 400; color: var(--muted, #7b8ba8); font-size: 10px; }
.news-actions { display: flex; align-items: center; gap: 6px; }
.news-days { display: grid; grid-template-columns: 1fr; gap: 12px; }
@media (min-width: 900px) { .news-days { grid-template-columns: repeat(2, minmax(0,1fr)); } }
@media (min-width: 1280px) { .news-days { grid-template-columns: repeat(3, minmax(0,1fr)); } }
.news-day-title { margin: 0 0 4px; font-size: 10px; color: var(--muted, #7b8ba8); font-variant-numeric: tabular-nums; }
.news-list { margin-top: 0; }
.news-event { display: block; }
.news-event-main { min-width: 0; }
.news-event-title { margin: 0; font-size: 12px; color: var(--text, #e6ebf4); display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.news-event-meta { margin: 3px 0 0; font-size: 10px; color: var(--muted, #7b8ba8); font-variant-numeric: tabular-nums; }
.news-event-why { margin: 3px 0 0; font-size: 10px; color: #5b6b85; }
.news-impact { padding: 1px 6px; border-radius: 999px; font-size: 9px; font-weight: 600; border: 1px solid transparent; }
.news-impact.high { background: rgba(239,68,68,.16); border-color: rgba(239,68,68,.35); color: #f87171; }
.news-impact.medium { background: rgba(245,158,11,.16); border-color: rgba(245,158,11,.35); color: #fbbf24; }
.news-impact.low { background: rgba(100,116,139,.16); border-color: rgba(100,116,139,.3); color: var(--muted, #7b8ba8); }
.news-impact.holiday { background: rgba(124,58,237,.16); border-color: rgba(124,58,237,.3); color: #a78bfa; }
.news-flag { padding: 1px 6px; border-radius: 999px; font-size: 9px; font-weight: 600; background: rgba(239,68,68,.16); border: 1px solid rgba(239,68,68,.35); color: #f87171; }
</style>
