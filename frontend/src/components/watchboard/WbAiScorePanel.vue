<script setup lang="ts">
// 看板 · AI 评分：双画像（剥头皮/波段）因子注册制评分，仅展示、不参与开仓。
// 每 5 分钟刷新一次（与后端 60s 缓存错开），离开页面自动停止轮询。
import { computed, onBeforeUnmount, ref } from 'vue'
import { usePageActivity } from '@/composables/usePageActivity'
import { useHubStore } from '@/stores/hub'
import { usePrimaryQuotesStore } from '@/stores/primaryQuotes'
import type { AiScoreData, AiScoreProfile, AiScoreProfileId } from '@/api/types'

const hub = useHubStore()
const quotes = usePrimaryQuotesStore()
const SYMBOL = 'XAUUSD'
const REFRESH_MS = 5 * 60 * 1000

const data = ref<AiScoreData | null>(null)
const loading = ref(false)
const error = ref('')
const profileId = ref<AiScoreProfileId>('scalp')
const showAll = ref(false)
let timer: ReturnType<typeof setInterval> | undefined

const PROFILE_META: Record<AiScoreProfileId, { label: string; hint: string }> = {
  scalp: { label: '剥头皮', hint: '15–60 分钟 · M5/M15/H1' },
  swing: { label: '波段', hint: '1–4 小时 · D1/H4/H1/M15' },
}
const profile = computed<AiScoreProfile | null>(() => data.value?.profiles?.[profileId.value] ?? null)
const LABELS: Record<string, string> = { bullish: '偏多', bearish: '偏空', neutral: '中性' }
const RISK_LABELS: Record<string, string> = { low: '低风险', medium: '中等风险', high: '高风险' }
const FACTOR_LABELS: Record<string, string> = {
  mtf_trend: '多周期趋势', ema_momentum: 'EMA 动量', rsi_momentum: 'RSI 动量',
  macd_momentum: 'MACD 动量', structure: '市场结构', smc_position: 'SMC 位置',
  volatility: '波动状态', exhaustion: '衰竭风险',
}
const factorLabel = (id: string) => FACTOR_LABELS[id] ?? id
const factorName = (id: string) => data.value?.profiles?.[profileId.value]?.factors.find((f) => f.id === id)
const fmtScore = (v: number) => (v > 0 ? `+${v.toFixed(0)}` : v.toFixed(0))
const barLeft = (v: number) => `${50 + Math.max(-50, Math.min(50, v / 2))}%`
const shownFactors = computed(() => {
  const rows = profile.value?.factors ?? []
  return showAll.value ? rows : rows.slice(0, 5)
})
const updatedText = computed(() => {
  if (!data.value) return ''
  return new Date(data.value.updated_at * 1000).toLocaleTimeString('zh-CN', { hour12: false })
})

async function pickNode(): Promise<string> {
  const primary = quotes.primaryNode?.node_id
  if (primary) return primary
  const online = hub.nodes.find((n) => (hub.statuses[n.node_id] ?? n.status) === 'online')
  if (online) return online.node_id
  if (hub.nodes[0]) return hub.nodes[0].node_id
  // 无自有节点：借用公开行情源中第一个在线节点（仅取行情）
  const sources = await hub.fetchMarketSources().catch(() => [])
  return sources.find((s) => s.status === 'online')?.node_id ?? sources[0]?.node_id ?? ''
}

async function load(): Promise<void> {
  if (loading.value) return
  const nodeId = await pickNode()
  if (!nodeId) { error.value = '暂无可用行情源，请稍后再试'; return }
  loading.value = true
  try {
    data.value = await hub.fetchNodeAiScore(nodeId, SYMBOL)
    error.value = ''
  } catch (e) {
    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
    error.value = detail || 'AI 评分加载失败'
  } finally { loading.value = false }
}

const active = usePageActivity(async () => {
  await hub.fetchNodes().catch(() => {})
  await load()
  timer = setInterval(() => { void load() }, REFRESH_MS)
}, () => { if (timer) clearInterval(timer) })
onBeforeUnmount(() => { if (timer) clearInterval(timer) })
void active
</script>

<template>
  <div class="wb-ai">
    <div class="tabs" role="tablist" aria-label="评分画像">
      <button v-for="id in (['scalp', 'swing'] as AiScoreProfileId[])" :key="id" type="button"
        class="tab" :class="{ on: profileId === id }" role="tab" :aria-selected="profileId === id"
        @click="profileId = id; showAll = false">
        {{ PROFILE_META[id].label }}<span class="tab-hint">{{ PROFILE_META[id].hint }}</span>
      </button>
      <span class="spacer"></span>
      <button type="button" class="pf-btn pf-btn-mini" :disabled="loading" @click="load">{{ loading ? '计算中…' : '刷新' }}</button>
    </div>

    <p v-if="error && !data" class="wb-ai-error">{{ error }}</p>
    <p v-else-if="!profile" class="wb-hint">正在加载 AI 评分…</p>

    <template v-else>
      <div class="score-row">
        <div class="score-main">
          <span class="score-num" :class="profile.label">{{ fmtScore(profile.score) }}</span>
          <span class="score-label" :class="profile.label">{{ LABELS[profile.label] ?? profile.label }}</span>
        </div>
        <div class="score-meta">
          <span>置信度 <b>{{ profile.confidence.toFixed(0) }}%</b></span>
          <span class="risk" :class="profile.risk_level">{{ RISK_LABELS[profile.risk_level] ?? profile.risk_level }}</span>
        </div>
      </div>

      <div v-if="Object.keys(profile.timeframe_scores).length" class="tf-heat" aria-label="各周期得分">
        <div v-for="(v, tf) in profile.timeframe_scores" :key="tf" class="tf-cell">
          <span class="tf-name">{{ tf }}</span>
          <span class="tf-track"><span class="tf-zero"></span><span class="tf-fill" :class="v >= 0 ? 'up' : 'down'" :style="{ left: v >= 0 ? '50%' : barLeft(v), width: `${Math.min(50, Math.abs(v) / 2)}%` }"></span></span>
          <span class="tf-val" :class="v >= 0 ? 'up' : 'down'">{{ fmtScore(v) }}</span>
        </div>
      </div>

      <ul class="factors">
        <li v-for="f in shownFactors" :key="f.id">
          <span class="f-name">{{ factorLabel(f.id) }}<span v-if="f.category" class="f-cat">{{ f.category }}</span></span>
          <span class="f-detail" :title="f.detail">{{ f.detail || '—' }}</span>
          <span class="f-score" :class="(f.contribution ?? 0) >= 0 ? 'up' : 'down'">{{ f.score == null ? '不可用' : fmtScore(f.contribution) }}</span>
        </li>
        <li v-if="!shownFactors.length" class="wb-hint">暂无因子明细</li>
      </ul>
      <button v-if="profile.factors.length > 5" type="button" class="wb-link" @click="showAll = !showAll">
        {{ showAll ? '收起因子明细' : `展开全部因子（${profile.factors.length}）` }}
      </button>

      <p v-if="data?.news_blocked" class="news-note">新闻窗口内：置信度已下调<template v-if="data.news_reason"> · {{ data.news_reason }}</template></p>
      <p class="wb-foot">
        计算于 {{ updatedText }} · 每 5 分钟更新 · 权重版本 {{ data?.version }}
        <span v-if="factorName(profile.top_positive[0] ?? '')" class="contrib">主要正贡献：{{ factorLabel(profile.top_positive[0]) }}</span>
        <span v-if="factorName(profile.top_negative[0] ?? '')" class="contrib">主要负贡献：{{ factorLabel(profile.top_negative[0]) }}</span>
      </p>
    </template>
    <p class="disclaimer">{{ data?.disclaimer ?? '仅供看板观察，不构成交易建议' }}</p>
  </div>
</template>

<style scoped>
.wb-ai { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.tabs { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.tab { display: inline-flex; align-items: baseline; gap: 6px; height: 28px; padding: 0 10px; border-radius: 8px; border: 1px solid var(--border, rgba(100,130,200,.22)); background: rgba(255,255,255,.03); color: var(--muted, #7b8ba8); font-size: 12px; cursor: pointer; transition: all .15s ease; }
.tab:hover { color: var(--text); border-color: var(--border-bright); }
.tab.on { background: var(--primary, #2563ea); border-color: transparent; color: #fff; font-weight: 600; }
.tab-hint { font-size: 9px; opacity: .75; font-weight: 400; }
.spacer { flex: 1; }
.score-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.score-main { display: flex; align-items: baseline; gap: 10px; }
.score-num { font-size: 40px; font-weight: 700; line-height: 1; font-variant-numeric: tabular-nums; color: var(--muted, #7b8ba8); }
.score-num.bullish { color: #22c55e; } .score-num.bearish { color: #ef4444; }
.score-label { font-size: 13px; font-weight: 600; color: var(--muted, #7b8ba8); }
.score-label.bullish { color: #22c55e; } .score-label.bearish { color: #ef4444; }
.score-meta { display: flex; align-items: center; gap: 8px; font-size: 11px; color: var(--muted, #7b8ba8); }
.score-meta b { color: var(--text); font-variant-numeric: tabular-nums; }
.risk { padding: 2px 8px; border-radius: 999px; font-size: 10px; font-weight: 600; border: 1px solid var(--border); }
.risk.low { color: #22c55e; border-color: rgba(34,197,94,.35); background: rgba(34,197,94,.12); }
.risk.medium { color: #fbbf24; border-color: rgba(245,158,11,.35); background: rgba(245,158,11,.12); }
.risk.high { color: #f87171; border-color: rgba(239,68,68,.4); background: rgba(239,68,68,.12); }
.tf-heat { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 6px; }
.tf-cell { display: flex; align-items: center; gap: 6px; padding: 6px 8px; border-radius: 8px; border: 1px solid rgba(100,130,200,.14); background: rgba(12,18,32,.5); min-width: 0; }
.tf-name { font-size: 10px; font-weight: 600; color: var(--muted); width: 28px; flex-shrink: 0; }
.tf-track { position: relative; flex: 1; height: 6px; border-radius: 3px; background: rgba(255,255,255,.06); overflow: hidden; }
.tf-zero { position: absolute; left: 50%; top: 0; bottom: 0; width: 1px; background: rgba(255,255,255,.25); }
.tf-fill { position: absolute; top: 0; bottom: 0; border-radius: 3px; }
.tf-fill.up { background: #22c55e; } .tf-fill.down { background: #ef4444; }
.tf-val { font-size: 11px; font-weight: 600; font-variant-numeric: tabular-nums; width: 36px; text-align: right; flex-shrink: 0; }
.tf-val.up { color: #22c55e; } .tf-val.down { color: #ef4444; }
.factors { margin: 0; padding: 0; list-style: none; }
.factors li { display: flex; align-items: center; gap: 10px; padding: 8px 2px; border-bottom: 1px solid rgba(100,130,200,.12); min-width: 0; }
.factors li:last-child { border-bottom: none; }
.f-name { font-size: 12px; font-weight: 600; color: var(--text); white-space: nowrap; display: inline-flex; align-items: center; gap: 6px; }
.f-cat { font-size: 9px; font-weight: 400; color: var(--muted); padding: 1px 5px; border-radius: 999px; border: 1px solid rgba(100,130,200,.2); }
.f-detail { flex: 1; min-width: 0; font-size: 10px; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.f-score { font-size: 12px; font-weight: 600; font-variant-numeric: tabular-nums; flex-shrink: 0; }
.f-score.up { color: #22c55e; } .f-score.down { color: #ef4444; }
.wb-link { align-self: flex-start; background: none; border: none; padding: 0; font-size: 11px; color: var(--primary, #2563ea); cursor: pointer; }
.wb-link:hover { text-decoration: underline; }
.wb-link:focus-visible, .tab:focus-visible { outline: 2px solid var(--primary, #2563ea); outline-offset: 2px; }
.news-note { margin: 0; padding: 8px 10px; border-radius: 8px; font-size: 10px; line-height: 1.6; color: #fbbf24; border: 1px solid rgba(245,158,11,.35); background: rgba(245,158,11,.1); }
.wb-foot { margin: 0; font-size: 10px; line-height: 1.7; color: var(--muted); display: flex; flex-wrap: wrap; gap: 4px 12px; }
.wb-hint { margin: 0; font-size: 11px; color: var(--muted); }
.wb-ai-error { margin: 0; font-size: 12px; color: #f87171; }
.disclaimer { margin: 0; font-size: 10px; color: var(--muted); opacity: .8; }
@media (prefers-reduced-motion: reduce) { .wb-ai * { transition: none !important; } }
</style>
