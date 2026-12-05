<script setup lang="ts">
// 重点关注列表：质量 TOP 5 / 止盈档位 TOP 5。
//
// 同一个组件复用于两处 —— 上半屏是「质量 TOP 5」，
// 马丁止盈分布下方是「某档位 · 重点信号 TOP 5」。
//
// ⚠️ **一行 = 一个质量桶（类型 × 周期），不是一条信号** ——
// 质量分是桶级指标（同桶信号分数完全相同），
// 按单条信号排会得到「5 条同分信号」，榜单被一个桶占满。
// 后端已按桶聚合，这里只负责展示。
import type { AiSignalRow } from '@/api/types'
import { LEVEL_TONE, fmtTime, tpLevelLabel } from '@/constants/signalCenter'

defineProps<{
  title: string
  rows: AiSignalRow[]
  /** 副标题（口径说明） */
  hint?: string
  loading?: boolean
}>()

const emit = defineEmits<{ (e: 'select', signalId: string): void }>()

/**
 * 样本量角标文案（与 `QualityTopList` 同一口径）。
 *
 * `sample_level` 与后端 `signal_quality.sample_level` 一一对应：
 * - `sufficient`（n ≥ 20）：样本充足，不标；
 * - `thin`（5 ≤ n < 20）：「样本少 n=5」；
 * - `insufficient`（1 ≤ n < 5）：「样本极少 n=3」。
 */
function sampleHint(row: AiSignalRow): string {
  const q = row.quality
  if (!q) return ''
  if (q.sample_level === 'thin') return `样本少 n=${q.n}`
  if (q.sample_level === 'insufficient') return `样本极少 n=${q.n}`
  return ''
}
</script>

<template>
  <div>
    <div class="pf-section-head" style="margin-bottom: 10px">
      <h3 class="pf-section-title"><span class="pf-bar" />{{ title }}</h3>
      <span v-if="hint" class="pf-count">{{ hint }}</span>
    </div>

    <div v-if="rows.length" class="ai-top-list">
      <button
        v-for="(row, i) in rows"
        :key="row.bucket_key || row.signal_id"
        type="button"
        class="ai-top-item"
        @click="emit('select', row.signal_id)"
      >
        <span class="ai-top-rank">{{ i + 1 }}</span>
        <span class="ai-top-main">
          <!-- 桶名：类型 + 周期 -->
          <span class="ai-top-name">{{ row.bucket_label || row.name }}</span>
          <span class="ai-top-meta">
            {{ row.symbol || '—' }} · {{ row.timeframe_label }} · {{ fmtTime(row.received_at) }}
          </span>
          <span class="ai-top-meta">
            <!-- 桶内信号条数 + 样本量角标 -->
            <span v-if="row.bucket_count">{{ row.bucket_count }} 条</span>
            <span v-if="sampleHint(row)" class="ai-top-thin">{{ sampleHint(row) }}</span>
          </span>
        </span>
        <span v-if="row.tp_level" class="pf-pill blue">{{ tpLevelLabel(row.tp_level) }}</span>
        <span class="pf-pill" :class="LEVEL_TONE[row.level]">{{ row.score?.toFixed(1) ?? '—' }}</span>
      </button>
    </div>
    <p v-else class="pf-empty">暂无数据</p>
  </div>
</template>
