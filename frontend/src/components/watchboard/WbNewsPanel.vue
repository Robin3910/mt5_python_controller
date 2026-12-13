<script setup lang="ts">
// 看板 · 新闻日历面板：只读状态 + 事件列表（设置仍在财经日历独立页）。
import { computed } from 'vue'
import NewsCalendarPanel from '@/components/NewsCalendarPanel.vue'
import { useNewsStore } from '@/stores/news'

const news = useNewsStore()
const badge = computed(() =>
  news.state === 'ok' ? '开单正常' : news.state === 'paused' ? '已停止做单' : '黑名单中',
)
const badgeTone = computed(() => (news.state === 'blocked' ? 'danger' : news.state === 'paused' ? 'warn' : 'ok'))

defineExpose({ badge, badgeTone })
</script>

<template>
  <NewsCalendarPanel />
</template>
