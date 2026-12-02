<script setup lang="ts">
import type { AiFollowNodesResponse } from '@/api/types'
import RobotIcon from './RobotIcon.vue'

defineProps<{ summary?: AiFollowNodesResponse['summary']; error: string }>()
defineEmits<{ details: [] }>()
</script>

<template>
  <section class="node-overview" aria-labelledby="node-overview-title">
    <header>
      <h2 id="node-overview-title">
        <span class="node-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M22 11V3h-7v3H9V3H2v8h7V8h2v10h4v3h7v-8h-7v3h-2V8h2v3z"/></svg></span>
        子节点跟单 <small>{{ summary?.node_count ?? '—' }} 个节点</small>
      </h2>
      <button type="button" @click="$emit('details')">查看明细<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="m9 18 6-6-6-6 1.4-1.4 7.4 7.4-7.4 7.4z"/></svg></button>
    </header>
    <dl>
      <div>
        <dt><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M5 3h15v18l-3-2-3 2-3-2-3 2-3-2zm3 4v2h9V7zm0 4v2h9v-2zm0 4v2h6v-2z"/></svg>持仓笔数</dt>
        <dd>{{ summary?.position_count == null ? '—' : summary.position_count + ' 笔' }}</dd>
      </div>
      <div>
        <dt><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="m12 2 10 7-10 7L2 9zm-8 11 8 5.6 8-5.6 2 1.4-10 7-10-7z"/></svg>合计手数</dt>
        <dd>{{ summary?.volume == null ? '—' : summary.volume.toFixed(2) + ' 手' }}</dd>
      </div>
      <div>
        <dt><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M18 4V2H6v2H2v3a5 5 0 0 0 5 5h1a6 6 0 0 0 3 3v4H7v2h10v-2h-4v-4a6 6 0 0 0 3-3h1a5 5 0 0 0 5-5V4zM4 7V6h2v4a3 3 0 0 1-2-3zm16 0a3 3 0 0 1-2 3V6h2z"/></svg>盈利节点</dt>
        <dd :class="{ positive: summary?.profitable_node_count != null }">{{ summary?.profitable_node_count ?? '—' }}/{{ summary?.active_node_count ?? '—' }}</dd>
      </div>
      <div :class="{ gain: summary?.floating_profit != null && summary.floating_profit >= 0, loss: summary?.floating_profit != null && summary.floating_profit < 0 }">
        <dt><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="m3 17 6-6 4 4 6-7h-4V6h7v7h-2V9l-7 9-4-4-5 5z"/></svg>浮动盈亏</dt>
        <dd>{{ summary?.floating_profit == null ? '—' : summary.floating_profit.toLocaleString('zh-CN', { signDisplay: 'always', minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' U' }}</dd>
      </div>
    </dl>
    <p><RobotIcon :size="12" variant="material" />{{ error || '跟随机器人的开仓 / 平仓信号自动同步执行，每个子节点独立统计' }}</p>
  </section>
</template>

<style scoped>
.node-overview { padding: 12px; border: 1px solid #7c3aed4d; border-radius: 12px; background: linear-gradient(135deg,#181b33,#0f1424); box-shadow: 0 2px 12px #7c3aed1f; }
header, h2, button, dt, p { display: flex; align-items: center; }
header { justify-content: space-between; gap: 8px; }
h2 { margin: 0; gap: 6px; font-size: 12px; line-height: 16px; }
.node-icon { display: grid; place-items: center; width: 24px; height: 24px; border-radius: 8px; color: #fff; background: linear-gradient(135deg,#7c3aed,#4f46e5); box-shadow: 0 2px 8px #7c3aed66; }
.node-icon svg { width: 13px; height: 13px; }
small, button { color: #c4b5fd; background: #7c3aed26; border: 1px solid #7c3aed66; white-space: nowrap; }
small { padding: 1px 6px; border-radius: 99px; font-size: 9px; font-weight: 600; }
button { gap: 2px; padding: 6px 10px; border-radius: 8px; font: inherit; font-size: 10px; font-weight: 700; cursor: pointer; }
button:hover { background: #7c3aed40; color: #fff; }
button svg { width: 12px; height: 12px; }
dl { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); gap: 8px; margin: 10px 0 0; }
dl > div { min-width: 0; padding: 8px 10px; background: #0a101e; border: 1px solid #22304a; border-radius: 8px; }
dt, p { gap: 4px; color: #5b6b85; font-size: 10px; }
dt svg { width: 11px; height: 11px; }
dd { margin: 4px 0 0; font-size: 14px; line-height: 20px; font-weight: 700; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.positive, .gain { color: #22c55e; }
.gain { border-color: #22c55e4d; background: #22c55e12; }
.loss { color: #f6465d; border-color: #f6465d4d; background: #f6465d12; }
p { margin: 8px 0 0; }
p > :first-child { color: #a78bfa; flex-shrink: 0; }
@media (min-width: 640px) { dl { grid-template-columns: repeat(4,minmax(0,1fr)); } }
</style>
