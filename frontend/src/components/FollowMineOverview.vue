<script setup lang="ts">
import type { FollowLeaderSummary } from '@/api/types'

interface LeaderCard {
  leader: FollowLeaderSummary
  name: string
  symbols: string
  modeCount: number
  groups: number
  nodes: number
  running: number
  profit: number | null
  sync: string
}

defineProps<{ cards: LeaderCard[]; groups: number; nodes: number; running: number; profit?: number | null; loading: boolean }>()
defineEmits<{ all: []; view: [leader: FollowLeaderSummary]; manage: [leaderId: number] }>()

function profitText(value: number | null | undefined): string {
  if (value == null) return '—'
  return value.toLocaleString('zh-CN', { signDisplay: 'always', minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' U'
}
</script>

<template>
  <section class="mine-preview" aria-labelledby="follow-overview-title">
    <div class="overview">
      <header>
        <h2 id="follow-overview-title"><span class="swap"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="m7 11-4 4 4 4v-3h7v-2H7zm10-6v3h-7v2h7v3l4-4z"/></svg></span>我的跟单 <small>跟单 {{ cards.length }} 人</small></h2>
        <button type="button" @click="$emit('all')">全部跟单 <span class="arrow" aria-hidden="true">›</span></button>
      </header>
      <dl>
        <div :class="{ gain: profit != null && profit >= 0, loss: profit != null && profit < 0 }">
          <dt><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="m2 17 7-7 4 4 6-7h-4V5h7v7h-2V9l-7 8-4-4-6 6z"/></svg>累计收益</dt>
          <dd>{{ profitText(profit) }}</dd>
        </div>
        <div><dt>跟单带单员</dt><dd>{{ cards.length }} 人</dd></div>
        <div><dt>运行中</dt><dd class="positive">{{ running }}/{{ nodes }} 个节点</dd></div>
      </dl>
    </div>

    <div v-if="cards.length" class="leaders">
      <article v-for="c in cards" :key="c.leader.leader_user_id">
        <header>
          <span class="avatar"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zm0 2c-3 0-8 1.5-8 4v2h16v-2c0-2.5-5-4-8-4z"/></svg></span>
          <div class="identity">
            <h3><span>{{ c.name }}</span><svg v-if="c.leader.marketable" viewBox="0 0 24 24" aria-label="已认证"><path fill="currentColor" d="m12 2 2.4 2.2 3.2-.6.8 3.1 2.9 1.5-1.1 3 1.1 3-2.9 1.5-.8 3.1-3.2-.6L12 22l-2.4-2.2-3.2.6-.8-3.1-2.9-1.5 1.1-3-1.1-3 2.9-1.5.8-3.1 3.2.6z"/><path fill="none" stroke="#101828" stroke-width="2" d="m8 12 3 3 5-6"/></svg></h3>
            <p>{{ c.symbols || '—' }} · {{ c.modeCount ? '跟单 ' + c.modeCount + ' 种方式' : c.groups + ' 个分组' }}</p>
          </div>
          <b class="status" :class="{ paused: !c.running }"><i/>{{ c.running }}/{{ c.nodes }} 个节点跟单中</b>
        </header>
        <div class="earnings">
          <div><p>我的跟单收益</p><strong :class="{ positive: c.profit != null && c.profit >= 0, negative: c.profit != null && c.profit < 0 }">{{ profitText(c.profit) }}</strong></div>
          <p>同步 {{ c.sync }}</p>
        </div>
        <footer>
          <button type="button" :disabled="!c.leader.primary_node" @click="$emit('view', c.leader)">查看带单员 <span class="arrow" aria-hidden="true">›</span></button>
          <button type="button" class="manage" @click="$emit('manage', c.leader.leader_user_id)"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M3 6h10V3h2v3h6v2h-6v3h-2V8H3zm0 10h4v-3h2v3h12v2H9v3H7v-3H3z"/></svg>管理</button>
        </footer>
      </article>
      <button type="button" class="all-groups" @click="$emit('all')"><span aria-hidden="true">⇄</span> 查看全部 {{ groups }} 条跟单 <span aria-hidden="true">›</span></button>
    </div>
    <p v-else class="empty">{{ loading ? '加载中…' : '还没有跟随的带单员' }}</p>
  </section>
</template>

<style scoped>
.mine-preview { min-width: 0; color: #e6ebf4; font-family: -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif; line-height: 1.5; }
.overview, article { border: 1px solid #1c2740; border-radius: 12px; background: #101828; box-shadow: 0 2px 12px #0006; padding: 12px; }
.overview { background: linear-gradient(135deg,#101828,#11203a,#101828); }
header, h2, h3, dt, button, footer, .earnings, .status { display: flex; align-items: center; }
header, .earnings { justify-content: space-between; gap: 8px; }
h2, h3, p, dl, dd { margin: 0; }
h2, h3 { gap: 6px; min-width: 0; font-size: 12px; line-height: 16px; }
h2 { font-weight: 600; }
.swap, .avatar { flex-shrink: 0; display: grid; place-items: center; border-radius: 8px; }
.swap { width: 20px; height: 20px; color: #22c55e; background: #22c55e26; }
.swap svg, .arrow { width: 12px; height: 12px; }
.arrow { font-size: 14px; line-height: 11px; }
h2 small, button { border: 1px solid #22304a; background: #0c1220; }
h2 small { padding: 1px 6px; border-radius: 99px; font-size: 9px; color: #8494ac; white-space: nowrap; }
button { justify-content: center; gap: 3px; padding: 4px 8px; border-radius: 8px; color: #8b96a8; font-family: inherit; font-size: 10px; line-height: 15px; cursor: pointer; }
button:hover { color: #e6ebf4; }
button:disabled { opacity: .5; cursor: not-allowed; }
dl { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 6px; margin-top: 10px; }
dl > div { display: flex; flex-direction: column; justify-content: center; padding: 8px 10px; border-radius: 12px; border: 1px solid #22304a; background: #0a101e; }
dt, .earnings p { color: #5b6b85; font-size: 9px; }
dt { gap: 2px; }
dt svg, footer svg { width: 12px; height: 12px; }
dd { font-size: 13px; }
dd, .earnings strong { display: block; margin-top: 2px; font-weight: 700; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
dl > div:first-child dd, .earnings strong { font-size: 16px; }
.gain { border-color: #22c55e4d; background: #22c55e12; }
.loss { border-color: #f6465d4d; background: #f6465d12; }
.positive, .gain dd, .gain svg { color: #22c55e; }
.negative, .loss dd, .loss svg { color: #f6465d; }
.leaders { display: flex; flex-direction: column; gap: 10px; margin-top: 8px; }
article { min-width: 0; }
article header { gap: 10px; }
.avatar { width: 36px; height: 36px; background: #7c3aed26; color: #a78bfa; }
.avatar svg { width: 18px; height: 18px; }
.identity { min-width: 0; flex: 1; }
.identity p, h3 span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.identity p { margin-top: 2px; font-size: 10px; color: #5b6b85; }
h3 { gap: 4px; }
h3 svg { width: 12px; height: 12px; flex-shrink: 0; color: #f59e0b; }
.status { flex-shrink: 0; gap: 4px; padding: 2px 8px; border-radius: 99px; font-size: 10px; color: #22c55e; background: #22c55e26; }
.status.paused { color: #f59e0b; background: #f59e0b1a; }
.status i { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.earnings { margin-top: 8px; padding: 8px 10px; border: 1px solid #22304a; border-radius: 8px; background: #0c1220; }
footer { gap: 6px; margin-top: 10px; }
footer button { flex: 1; padding: 6px 8px; }
footer .manage { background: #22c55e; color: white; border-color: transparent; font-weight: 700; }
.all-groups { margin-top: -2px; border: 1px dashed #22c55e66; background: #22c55e0d; color: #22c55e; border-radius: 12px; padding: 10px 12px; font-size: 11px; line-height: 1.5; font-weight: 600; }
.empty { margin-top: 8px; text-align: center; padding: 10px; color: #8b96a8; font-size: 11px; }
@media (min-width: 1024px) {
  .leaders { flex-direction: row; overflow-x: auto; scroll-snap-type: x proximity; padding-bottom: 4px; }
  article { flex: 0 0 264px; scroll-snap-align: start; }
  .all-groups { margin: 0; flex: 0 0 120px; flex-direction: column; background: #0c122099; border-color: #22304a; }
}
</style>
