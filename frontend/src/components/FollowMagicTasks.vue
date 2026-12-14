<script setup lang="ts">
import { computed } from 'vue'
import type { Position } from '@/api/types'

type TaskRow = Position & { nodeId: string; groupId: string }
const props = defineProps<{ rows: TaskRow[]; busy: boolean }>()
const emit = defineEmits<{ close: [rows: TaskRow[]] }>()

const tasks = computed(() => {
  const grouped = new Map<string, TaskRow[]>()
  for (const row of props.rows) {
    const key = `${row.nodeId}:${row.groupId}:${row.magic}`
    const orders = grouped.get(key)
    if (orders) orders.push(row)
    else grouped.set(key, [row])
  }
  return Array.from(grouped, ([key, rows]) => ({
    key, magic: rows[0].magic, rows,
    volume: rows.reduce((sum, row) => sum + (row.volume || 0), 0),
    profit: rows.reduce((sum, row) => sum + (row.profit || 0), 0),
    symbols: [...new Set(rows.map(row => row.symbol))].join(' / '),
  }))
})
const profitFormat = new Intl.NumberFormat('zh-CN', { signDisplay: 'always', minimumFractionDigits: 2, maximumFractionDigits: 2 })
</script>

<template>
  <div v-if="tasks.length" class="fd-magic-tasks">
    <div v-for="task in tasks" :key="task.key" class="fd-magic-task">
      <div>
        <div class="fd-magic-line">
          <strong>魔术号 {{ task.magic }}</strong>
          <span :class="task.profit >= 0 ? 'up' : 'down'" title="浮动盈亏">{{ profitFormat.format(task.profit) }}</span>
        </div>
        <span>{{ task.symbols }} · {{ task.rows.length }} 笔 · {{ task.volume.toFixed(2) }} 手</span>
      </div>
      <button type="button" :disabled="busy" :aria-label="`魔术号 ${task.magic} 任务平仓`" @click="emit('close', task.rows)">任务平仓</button>
    </div>
  </div>
</template>

<style scoped>
.fd-magic-tasks { margin-top: 8px; padding: 0 10px; border: 1px solid #1e2b47; border-radius: 8px; background: #0a101e; }
.fd-magic-task { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 12px; padding: 9px 0; font-size: 11px; color: #9dadc6; overflow-wrap: anywhere; }
.fd-magic-task + .fd-magic-task { border-top: 1px solid #1e2b47; }
.fd-magic-line { display: flex; flex-wrap: wrap; gap: 3px 10px; align-items: center; margin-bottom: 4px; font-size: 12px; font-weight: 600; font-variant-numeric: tabular-nums; }
.fd-magic-line strong { color: #93baff; font-weight: 600; }
.up { color: #22c55e; }
.down { color: #f6465d; }
.fd-magic-task button { min-height: 30px; padding: 5px 9px; white-space: nowrap; cursor: pointer; color: #f6465d; background: #f6465d19; border: 1px solid #f6465d66; border-radius: 8px; font-size: 11px; font-weight: 650; }
.fd-magic-task button:hover:enabled { background: #f6465d33; }
.fd-magic-task button:disabled { opacity: .4; cursor: not-allowed; }
</style>
