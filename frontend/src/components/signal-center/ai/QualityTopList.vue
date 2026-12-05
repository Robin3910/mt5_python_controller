<script setup lang="ts">
// 重点关注 · 质量 TOP 5 —— **原型复刻**（信号质量总览模块的第 4 个子区块）。
//
// 原型一行 5 列：排名 · 信号名(+周期徽章/分类/止盈) · 质量分 · 决策指导 · 箭头。
//
// ⚠️ **一行 = 一个质量桶（类型 × 周期），不是一条信号**。
// 质量分是**桶级**指标 —— 同一个「类型 × 周期」桶里的所有信号分数**完全相同**
// （都查同一张先验表）。后端按单条信号排序时，TOP5 会变成「5 条同分信号」，
// 榜单被一个桶占满。所以后端已按桶聚合，这里只负责展示桶。
//
// **样本量角标**：小样本高胜率（比如 5 战 5 胜）必须让管理员看得见 ——
// 只标角标、**不改排序**（悄悄降权等于偷偷改口径，管理员反而看不出来）。
import type { AiSignalRow } from '@/api/types'
import { LEVEL_TONE, tpLevelLabel } from '@/constants/signalCenter'

defineProps<{
  rows: AiSignalRow[]
  loading?: boolean
}>()

const emit = defineEmits<{ (e: 'select', signalId: string): void }>()

/**
 * 样本量角标文案。
 *
 * `sample_level` 与后端 `signal_quality.sample_level` 一一对应：
 * - `sufficient`（n ≥ 20）：样本充足，不标；
 * - `thin`（5 ≤ n < 20）：「样本少 n=5」；
 * - `insufficient`（1 ≤ n < 5）：「样本极少 n=3」；
 * - `none`：没有可用先验，不标。
 */
function sampleHint(row: AiSignalRow): string {
  const q = row.quality
  if (!q) return ''
  const n = q.n
  if (q.sample_level === 'thin') return `样本少 n=${n}`
  if (q.sample_level === 'insufficient') return `样本极少 n=${n}`
  return ''
}
</script>

<template>
  <div class="ai-q-sub ai-q-top">
    <div class="ai-q-sub-head">
      <p class="ai-q-title">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 3l2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5L12 3Z" />
        </svg>
        重点关注 · 质量 TOP {{ rows.length }}
      </p>
      <span class="ai-q-sub-hint">按「类型 × 周期」聚合 · 点击查看详情</span>
    </div>

    <div v-if="rows.length" class="ai-q-top-list">
      <button
        v-for="(row, i) in rows"
        :key="row.bucket_key || row.signal_id"
        type="button"
        class="ai-q-top-row"
        @click="emit('select', row.signal_id)"
      >
        <span class="ai-q-top-rank" :class="{ top: i < 3 }">{{ i + 1 }}</span>
        <span class="ai-q-top-main">
          <!-- 桶名：类型 + 周期（这才是「一行代表什么」） -->
          <span class="ai-q-top-name">
            {{ row.bucket_label || row.name }}
          </span>
          <span class="ai-q-top-meta">
            <span class="ai-q-top-tf">{{ row.timeframe_label }}</span>
            <span class="ai-q-top-cat">{{ row.type_group }}</span>
            <span v-if="row.tp_level" class="ai-q-top-tp">{{ tpLevelLabel(row.tp_level) }}</span>
            <!-- 桶内信号条数 -->
            <span v-if="row.bucket_count" class="ai-q-top-cnt">
              {{ row.bucket_count }} 条
            </span>
            <!-- 样本量角标：薄样本必须看得见 -->
            <span v-if="sampleHint(row)" class="ai-q-top-thin">{{ sampleHint(row) }}</span>
          </span>
        </span>
        <span class="pf-pill" :class="LEVEL_TONE[row.level]">
          {{ row.score !== null ? row.score.toFixed(1) : '—' }}
        </span>
        <span class="ai-q-top-advice" :class="row.level === 'high' ? 'ai-good' : 'ai-dim'">
          {{ row.advice }}
        </span>
        <svg class="ai-q-top-arrow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M9 6l6 6-6 6" />
        </svg>
      </button>
    </div>
    <p v-else class="pf-empty">当前档位下暂无信号</p>
  </div>
</template>
