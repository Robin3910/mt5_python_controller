<script setup lang="ts">
// 首页：左侧趋势/K 线 + 右侧按归属分组的节点总览。平仓与删挂单仍走原确认流程。
import { computed, onDeactivated, onActivated, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import HubTrendEmbed from '@/components/HubTrendEmbed.vue'
import { useHubStore } from '@/stores/hub'
import type { AccountSnapshot, CancelPendingResult, NodeOut, PendingOrder, Position } from '@/api/types'
import { setNodePrimary } from '@/utils/nodePrimary'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '@/api/client'
import { useAuthStore } from '@/stores/auth'

const hub = useHubStore()
const auth = useAuthStore()
const router = useRouter()
const route = useRoute()
const trendConfigOpen = computed(() => route.query.config === 'trend')

onActivated(async () => {
  await hub.fetchNodes()
})

/**
 * 首页可见节点列表。
 *
 * 口径：管理员与普通用户一致，都是「我能看到的全部节点」。
 * - 管理员：后端 /api/nodes 返回全量节点（超级管理员可见全部数据），
 *   首页不再按 owner 收窄，与「总览」页口径一致。
 * - 普通用户：后端已按 owner_user_id 过滤，前端直接用全集。
 *
 * 已提交删除（pending / deleted）的节点不再展示：删除要等账户清空核验才落库，
 * 期间后端列表里仍会有它，不在这里过滤的话，首页会一直显示一个「已经删了」的节点。
 */
const homeVisibleNodes = computed<NodeOut[]>(() => {
  const hidden = hub.hiddenNodeIds
  return hidden.size ? hub.nodes.filter((n) => !hidden.has(n.node_id)) : hub.nodes
})

// 「卡片操作菜单」目前展开的节点 ID。null = 全部折叠；一次只能打开一个菜单，
// 再次点击同一节点则关闭；点击其它节点切换展开目标；点击页面空白处收起。
const openMenuNodeId = ref<string | null>(null)
function toggleNodeMenu(n: NodeOut): void {
  sortOpen.value = false
  openMenuNodeId.value = openMenuNodeId.value === n.node_id ? null : n.node_id
}
function closeNodeMenu(): void {
  openMenuNodeId.value = null
}
const sortOpen = ref(false)
function onDocClick(ev: MouseEvent): void {
  const target = ev.target as HTMLElement | null
  if (openMenuNodeId.value && !target?.closest('.home-node-menu')) closeNodeMenu()
  if (sortOpen.value && !target?.closest('.home-sort')) sortOpen.value = false
}
function onDocKey(ev: KeyboardEvent): void {
  if (ev.key === 'Escape') {
    closeNodeMenu()
    sortOpen.value = false
  }
}
function toggleSort(): void {
  closeNodeMenu()
  sortOpen.value = !sortOpen.value
}
onActivated(() => {
  document.addEventListener('click', onDocClick)
  document.addEventListener('keydown', onDocKey)
})
onDeactivated(() => {
  document.removeEventListener('click', onDocClick)
  document.removeEventListener('keydown', onDocKey)
})

/** 拉取某节点当前 in-flight 子任务精简列表；空 = 放行。 */
async function fetchActiveTasks(nodeId: string): Promise<{
  count: number
  items: Array<{
    dispatch_id: number
    task_id: number
    signal_id: string
    group_id: string
    symbol: string | null
    magic: number | null
    status: string
  }>
  node_name: string
}> {
  const { data } = await api.get(`/api/nodes/${nodeId}/active-tasks`)
  return data
}

/** 卡片菜单与节点主页共用同一套主节点切换。客户不能取消主节点。 */
async function togglePrimary(n: NodeOut): Promise<void> {
  closeNodeMenu()
  await setNodePrimary({
    node: n,
    nodes: hub.nodes,
    isAdmin: auth.isAdmin,
    apply: (id, next) => hub.setNodePrimary(id, next),
  })
}

type StatusFilter = 'all' | 'holding' | 'profit' | 'loss' | 'online' | 'offline'
type SortBy = 'equity_desc' | 'equity_asc' | 'name'
const SORT_OPTIONS: { value: SortBy; label: string }[] = [
  { value: 'equity_desc', label: '按净值降序' },
  { value: 'equity_asc', label: '按净值升序' },
  { value: 'name', label: '按名称' },
]
const FILTERS: { value: StatusFilter; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'holding', label: '持仓' },
  { value: 'profit', label: '浮盈' },
  { value: 'loss', label: '浮亏' },
  { value: 'online', label: '在线' },
  { value: 'offline', label: '离线' },
]

const q = ref('')
const statusFilter = ref<StatusFilter>('online')
const sortBy = ref<SortBy>('name')
function pickSort(value: SortBy): void {
  sortBy.value = value
  sortOpen.value = false
}

function statusOf(n: NodeOut): 'online' | 'offline' {
  const s = hub.statuses[n.node_id] || n.status
  return s === 'online' ? 'online' : 'offline'
}
function acct(id: string): AccountSnapshot | undefined {
  return hub.accounts[id]
}
/** MT5 交易账号：优先取实时上报的登录号，其次取节点配置值 */
function mt5Login(n: NodeOut): string {
  const login = acct(n.node_id)?.login ?? n.mt5_login
  return login ? String(login) : '—'
}
function fmtMoney(n: number | undefined): string {
  return (n ?? 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}
function fmtSigned(n: number): string {
  const abs = Math.abs(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return n >= 0 ? `+${abs}` : `-${abs}`
}
function fmtVol(n: number): string {
  return n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}
function nodeVolume(positions: Position[] | undefined): number {
  return (positions || []).reduce((a, p) => a + (p.volume || 0), 0)
}
function nodeProfit(positions: Position[] | undefined): number {
  return (positions || []).reduce((a, p) => a + (p.profit || 0), 0)
}
function goNode(id: string): void {
  router.push({ name: 'home-node', params: { id } })
}

const totalBalance = computed(() =>
  homeVisibleNodes.value.reduce(
    (acc, n) => acc + ((hub.accounts[n.node_id]?.balance) || 0),
    0,
  ),
)
const totalPositions = computed(() =>
  homeVisibleNodes.value.reduce(
    (a, n) => a + ((hub.accounts[n.node_id]?.positions?.length) || 0),
    0,
  ),
)
const totalVolume = computed(() =>
  homeVisibleNodes.value.reduce(
    (a, n) =>
      a + ((hub.accounts[n.node_id]?.positions || []).reduce(
        (x, p) => x + (p.volume || 0),
        0,
      )),
    0,
  ),
)
const totalProfit = computed(() =>
  homeVisibleNodes.value.reduce(
    (a, n) =>
      a + ((hub.accounts[n.node_id]?.positions || []).reduce(
        (x, p) => x + (p.profit || 0),
        0,
      )),
    0,
  ),
)

/** 首页统计：全/在线/离线都基于首页可见的派生列表。 */
const statusCounts = computed(() => {
  let online = 0
  let offline = 0
  for (const n of homeVisibleNodes.value) {
    if (statusOf(n) === 'online') online += 1
    else offline += 1
  }
  return { all: homeVisibleNodes.value.length, online, offline }
})

function primaryFirst(a: NodeOut, b: NodeOut): number {
  return (a.is_primary ? 0 : 1) - (b.is_primary ? 0 : 1)
}

const filteredNodes = computed(() => {
  const query = q.value.trim().toLowerCase()
  let list = homeVisibleNodes.value.filter((n) => {
    const positions = acct(n.node_id)?.positions
    const profit = nodeProfit(positions)
    if (statusFilter.value === 'online' || statusFilter.value === 'offline') {
      if (statusOf(n) !== statusFilter.value) return false
    } else if (statusFilter.value === 'holding') {
      if (!positions?.length) return false
    } else if (statusFilter.value === 'profit') {
      if (profit <= 0) return false
    } else if (statusFilter.value === 'loss') {
      if (profit >= 0) return false
    }
    if (!query) return true
    const a = acct(n.node_id)
    const hay = [
      n.name,
      n.node_id,
      String(a?.login ?? n.mt5_login ?? ''),
      String(a?.server ?? n.mt5_server ?? ''),
    ]
      .join(' ')
      .toLowerCase()
    return hay.includes(query)
  })

  const equityOf = (n: NodeOut) => acct(n.node_id)?.equity ?? 0
  // 是否有持仓（无快照的节点按无仓位处理）
  const hasPositions = (n: NodeOut) => (acct(n.node_id)?.positions?.length || 0) > 0
  list = [...list].sort((a, b) => {
    const posCmp = (hasPositions(b) ? 0 : 1) - (hasPositions(a) ? 0 : 1)
    if (posCmp !== 0) return posCmp
    const primaryCmp = primaryFirst(a, b)
    if (primaryCmp !== 0) return primaryCmp
    if (sortBy.value === 'equity_desc') return equityOf(b) - equityOf(a)
    if (sortBy.value === 'equity_asc') return equityOf(a) - equityOf(b)
    return a.name.localeCompare(b.name, 'zh')
  })
  return list
})

const groupedNodes = computed(() => {
  const map = new Map<string, { name: string; nodes: NodeOut[] }>()
  for (const n of filteredNodes.value) {
    const key = n.owner_user_id == null ? 'none' : String(n.owner_user_id)
    // 普通用户不显示登录名。管理员显示 KYC 姓名，没有姓名时仍用登录名区分归属。
    const name = auth.isAdmin
      ? ((n.owner_real_name || '').trim() || (n.owner_username || '').trim() || '未分配')
      : ''
    const bucket = map.get(key)
    if (bucket) bucket.nodes.push(n)
    else map.set(key, { name, nodes: [n] })
  }
  return [...map.entries()].map(([key, group]) => {
    const nodes = [...group.nodes].sort(primaryFirst)
    return {
      key,
      name: group.name,
      initial: group.name.slice(0, 1),
      nodes,
      online: nodes.filter((n) => statusOf(n) === 'online').length,
      balance: nodes.reduce((sum, n) => sum + (acct(n.node_id)?.balance || 0), 0),
      profit: nodes.reduce((sum, n) => sum + nodeProfit(acct(n.node_id)?.positions), 0),
    }
  }).sort((a, b) => a.name.localeCompare(b.name, 'zh', { sensitivity: 'base' }))
})


// ---- 远程撤挂单（只撤挂单，持仓不动） ----
// 主节点卡片才显示：主节点是唯一接收策略信号、也是挂单唯一堆积的节点
const pendingBusy = ref<Record<string, boolean>>({})

function pendingOf(n: NodeOut): PendingOrder[] | undefined {
  return acct(n.node_id)?.orders
}

/** 挂单按钮的四态禁用原因；返回空串表示可点 */
function pendingDisabledReason(n: NodeOut): string {
  if (n.status !== 'online') return '节点离线，无法操作'
  const orders = pendingOf(n)
  if (orders === undefined) return '等待节点上报挂单数据'
  if (!orders.length) return '无挂单'
  if (pendingBusy.value[n.node_id]) return '正在执行删挂单'
  return ''
}

/** 该节点是否属于开启限价监听的分组（决定撤单提示要不要出现第三行）。 */
function hasLimitWatch(n: NodeOut): boolean {
  return hub.groups.some(
    (g) => g.enabled && g.limit_watch_enabled
      && g.nodes.some((m) => m.node_id === n.node_id && m.limit_watch_report !== false),
  )
}

/** 撤单确认弹窗：列挂单明细 + 三条关键提示（含限价监听提醒） */
async function confirmCancelPending(n: NodeOut): Promise<void> {
  const orders = pendingOf(n) ?? []
  if (!orders.length) return
  const manual = orders.filter((o) => !o.magic).length
  const lines = orders
    .slice(0, 20)
    .map((o) => `• ${o.symbol}  ${o.type}  ${o.volume}手  @${o.price_open}  magic=${o.magic ?? 0}`)
    .join('\n')
  const more = orders.length > 20 ? `\n…（共 ${orders.length} 条）` : ''
  // 策略任务数走既有预查接口；查不到就只说明「会停止在跑策略」，不猜数字
  let strategies = -1
  try {
    strategies = (await fetchActiveTasks(n.node_id)).count
  } catch {
    strategies = -1   // 预查失败不阻塞撤单，也不显示可能错误的数字
  }
  const hints = [
    '· 只删除挂单，已有持仓不受影响。',
    strategies >= 0
      ? `· 将同时停止该节点上 ${strategies} 个在跑策略任务（否则策略会自动补单）。`
      : '· 将同时停止该节点上所有在跑策略任务（否则策略会自动补单）。',
  ]
  if (hasLimitWatch(n)) {
    hints.push('· 该节点属于开启限价监听的分组，删除后这些手工限价单不会再触发策略。')
  }
  try {
    await ElMessageBox.confirm(
      `确认删除「${n.name}」的全部挂单？\n\n` +
        `该节点当前有 ${orders.length} 张挂单（手工单 ${manual} 张 / 策略单 ${orders.length - manual} 张）：\n` +
        `${lines}${more}\n\n${hints.join('\n')}`,
      '删除全部挂单',
      {
        type: 'warning',
        confirmButtonText: `确认删除 ${orders.length} 张挂单`,
        cancelButtonText: '取消',
        customClass: 'cancel-pending-box',
      },
    )
  } catch {
    return   // 用户点了取消
  }

  pendingBusy.value = { ...pendingBusy.value, [n.node_id]: true }
  try {
    const res: CancelPendingResult = await hub.cancelPendingAll(n.node_id, { scope: 'all' })
    reportCancelPending(res)
  } catch (e: unknown) {
    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
    ElMessage.error(detail || '删挂单失败，请稍后重试')
  } finally {
    const next = { ...pendingBusy.value }
    delete next[n.node_id]
    pendingBusy.value = next
  }
}

/** 撤单结果分五种情形反馈，失败明细绝不吞掉 */
function reportCancelPending(res: CancelPendingResult): void {
  if (res.status === 'error') {
    ElMessage.error(res.error || '节点未确认撤单')
    return
  }
  const extra: string[] = []
  if (res.failed?.length) {
    extra.push(
      `失败明细：${res.failed.map((f) => `${f.symbol || '-'}${f.ticket} ${f.error}`).join('；')}`,
    )
  }
  if (res.status === 'regenerated' || (res.remaining ?? 0) > 0) {
    extra.push('撤单后系统又生成了挂单，可能是限价监听自动触发，请检查分组监听开关')
  }
  if (res.strategies?.forced) {
    extra.push(`其中 ${res.strategies.forced} 个任务为强制停止`)
  }
  const tail = extra.length ? `\n${extra.join('\n')}` : ''
  if (res.failed?.length) ElMessage.warning(`删除 ${res.cancelled} 张挂单，${res.failed.length} 张失败${tail}`)
  else ElMessage.success(`已删除 ${res.cancelled} 张挂单${tail}`)
}
</script>

<template>
  <div class="home-board" :class="{ 'is-config': trendConfigOpen }">
    <div class="home-board-main">
      <HubTrendEmbed home />
    </div>

    <aside v-if="!trendConfigOpen" class="home-board-side">
      <section class="home-panel">
        <div class="home-panel-head">
          <p class="home-kicker">节点总览</p>
          <span class="home-online-pill">
            <i></i>{{ statusCounts.online }} / {{ statusCounts.all }} 在线
          </span>
        </div>

        <div class="home-stats">
          <div class="home-stat">
            <span class="k">在线节点</span>
            <span class="v">{{ statusCounts.online }}/{{ statusCounts.all }}</span>
          </div>
          <div class="home-stat">
            <span class="k">合计余额</span>
            <span class="v">{{ fmtMoney(totalBalance) }}</span>
          </div>
          <div class="home-stat">
            <span class="k">合计持仓</span>
            <span class="v">{{ totalPositions }}</span>
          </div>
          <div class="home-stat">
            <span class="k">合计手数</span>
            <span class="v">{{ fmtVol(totalVolume) }}</span>
          </div>
          <div class="home-stat home-stat-pnl" :class="totalProfit >= 0 ? 'is-up' : 'is-down'">
            <span class="k">合计盈亏</span>
            <span class="v">{{ fmtSigned(totalProfit) }}</span>
          </div>
        </div>

        <div class="home-tools">
          <label class="home-search">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
            <input v-model="q" type="search" placeholder="搜索节点编号 / 名称" />
          </label>
          <div class="home-sort">
            <button type="button" class="home-sort-btn" :aria-expanded="sortOpen" @click.stop="toggleSort">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M8 7h11M8 12h8M8 17h5"/><path d="M4 7v10M4 17l-2-2M4 17l2-2"/></svg>
              排序
            </button>
            <div v-if="sortOpen" class="home-menu" role="menu">
              <button
                v-for="opt in SORT_OPTIONS"
                :key="opt.value"
                type="button"
                class="home-menu-item"
                :class="{ active: sortBy === opt.value }"
                role="menuitem"
                @click="pickSort(opt.value)"
              >{{ opt.label }}</button>
            </div>
          </div>
        </div>

        <div class="home-filters" role="group" aria-label="节点筛选">
          <button
            v-for="f in FILTERS"
            :key="f.value"
            type="button"
            class="home-filter"
            :class="{ active: statusFilter === f.value }"
            @click="statusFilter = f.value"
          >{{ f.label }}</button>
        </div>

        <div v-if="groupedNodes.length" class="home-groups">
          <section v-for="g in groupedNodes" :key="g.key" class="home-group">
            <header class="home-group-head">
              <span v-if="g.name" class="home-avatar" aria-hidden="true">{{ g.initial }}</span>
              <div class="home-group-text">
                <strong v-if="g.name">{{ g.name }}</strong>
                <p v-if="auth.isAdmin">{{ g.nodes.length }} 个节点 · {{ g.online }}/{{ g.nodes.length }} 在线 · 余额 {{ fmtMoney(g.balance) }}</p>
              </div>
              <span class="home-group-pnl" :class="g.profit >= 0 ? 'is-up' : 'is-down'">{{ fmtSigned(g.profit) }}</span>
            </header>

            <article
              v-for="n in g.nodes"
              :key="n.node_id"
              class="home-node"
              :class="{ 'is-primary': n.is_primary }"
              @click="goNode(n.node_id)"
            >
              <div class="home-node-top">
                <span class="home-node-line">
                  <span class="home-dot" :class="statusOf(n)"></span>
                  <svg v-if="n.is_primary" class="home-node-premium" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
                    <path d="M12 2 9.2 8.4 2.4 9.2l5 4.6L6.2 21 12 17.6 17.8 21l-1.2-7.2 5-4.6-6.8-.8L12 2z" />
                  </svg>
                  <span class="home-node-title">{{ n.name }}</span>
                  <span v-if="n.is_primary" class="home-node-badge">主节点</span>
                  <span class="home-node-sub">MT5 {{ mt5Login(n) }}</span>
                </span>
                <span class="home-status" :class="statusOf(n)">{{ statusOf(n) === 'online' ? '在线' : '离线' }}</span>
                <div class="home-node-menu" @click.stop>
                  <button
                    type="button"
                    class="home-more"
                    title="更多操作"
                    aria-haspopup="menu"
                    :aria-expanded="openMenuNodeId === n.node_id"
                    @click="toggleNodeMenu(n)"
                  >⋯</button>
                  <div v-if="openMenuNodeId === n.node_id" class="home-menu" role="menu">
                    <button type="button" class="home-menu-item" role="menuitem" @click="closeNodeMenu(); goNode(n.node_id)">查看详情</button>
                    <button
                      v-if="!n.is_primary || auth.isAdmin"
                      type="button"
                      class="home-menu-item"
                      :class="{ active: n.is_primary }"
                      role="menuitem"
                      @click="togglePrimary(n)"
                    >{{ n.is_primary ? '取消主节点' : '设置为主节点' }}</button>
                    
                    <button
                      v-if="n.is_primary"
                      type="button"
                      class="home-menu-item"
                      role="menuitem"
                      :disabled="!!pendingDisabledReason(n)"
                      :title="pendingDisabledReason(n) || '删除该节点全部挂单（不动持仓）'"
                      @click="closeNodeMenu(); confirmCancelPending(n)"
                    >{{ pendingOf(n)?.length ? `删挂单 (${pendingOf(n)!.length})` : '删挂单' }}</button>
                  </div>
                </div>
              </div>
              <div class="home-node-metrics">
                <span class="home-node-metric">
                  余额 <b>{{ fmtMoney(acct(n.node_id)?.balance) }}</b>
                </span>
                <span class="home-node-metric">持仓 {{ acct(n.node_id)?.positions?.length || 0 }} · {{ fmtVol(nodeVolume(acct(n.node_id)?.positions)) }}手</span>
                <strong :class="nodeProfit(acct(n.node_id)?.positions) >= 0 ? 'is-up' : 'is-down'">
                  {{ fmtSigned(nodeProfit(acct(n.node_id)?.positions)) }}
                </strong>
              </div>
            </article>
          </section>
        </div>

        <p v-else-if="homeVisibleNodes.length" class="home-empty">没有匹配的节点</p>
        <p v-else class="home-empty">
          <template v-if="auth.isAdmin">还没有任何节点。请到「节点」页新建节点，或等待客户接入。</template>
          <template v-else>还没有节点，请到「节点」页面创建。</template>
        </p>
        <p
          v-if="filteredNodes.length && !filteredNodes.some((n) => n.is_primary)"
          class="home-empty"
        >尚未设置主节点，「删挂单」入口在设置主节点后可用。</p>
      </section>
    </aside>
  </div>
</template>

<style scoped>
.home-board {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(280px, 1fr);
  gap: 16px;
  align-items: start;
  min-width: 0;
}
.home-board.is-config { display: block; }
.home-board.is-config .home-board-main {
  max-width: 560px;
  margin: 8px auto 0;
}
.home-board-main,
.home-board-side { min-width: 0; }
.home-board-side {
  position: sticky;
  top: 76px;
}
.home-scope {
  margin: 0 0 8px;
  color: #5B6B85;
  font-size: 11px;
  line-height: 1.5;
}
.home-panel {
  border: 1px solid #1C2740;
  background: #101828;
  border-radius: 12px;
  box-shadow: 0 2px 12px rgba(0, 0, 0, 0.35);
  padding: 16px;
}
.home-panel-head,
.home-group-head,
.home-node-top,
.home-node-metrics,
.home-tools {
  display: flex;
  align-items: center;
  gap: 8px;
}
.home-panel-head { justify-content: space-between; }
.home-kicker {
  margin: 0;
  color: #8B96A8;
  font-size: 12px;
  font-weight: 500;
}
.home-online-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border: 1px solid #22304A;
  background: #0C1220;
  color: #8B96A8;
  border-radius: 999px;
  padding: 2px 8px;
  font-size: 10px;
}
.home-online-pill i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #34d399;
}
.home-stats {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 8px;
  margin-top: 12px;
}
.home-stat {
  grid-column: span 2;
  display: block;
  gap: 0;
  min-height: 0;
  overflow: hidden;
  position: static;
  background: #0C1220;
  border: 1px solid #22304A;
  border-radius: 8px;
  padding: 8px 10px;
  min-width: 0;
}
.home-stat::before { content: none; display: none; }
.home-stat:nth-child(4),
.home-stat:nth-child(5) { grid-column: span 3; }
.home-stat .k {
  display: block;
  color: #5B6B85;
  font-size: 11px;
  margin-bottom: 4px;
}
.home-stat .v {
  display: block;
  color: #E6EBF4;
  font-size: 16px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.home-stat-pnl.is-up {
  background: rgba(16, 185, 129, 0.12);
  border-color: rgba(16, 185, 129, 0.35);
}
.home-stat-pnl.is-down {
  background: rgba(239, 68, 68, 0.1);
  border-color: rgba(239, 68, 68, 0.32);
}
.home-stat-pnl.is-up .v { color: #34d399; }
.home-stat-pnl.is-down .v { color: #f87171; }
.home-tools { margin-top: 12px; }
.home-search {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  height: 34px;
  padding: 0 10px;
  border-radius: 8px;
  border: 1px solid #22304A;
  background: #0C1220;
  color: #5B6B85;
}
.home-search svg { width: 14px; height: 14px; flex-shrink: 0; }
.home-search input {
  flex: 1;
  width: auto;
  min-width: 0;
  border: none;
  border-radius: 0;
  background: transparent;
  color: #E6EBF4;
  font: inherit;
  font-size: 12px;
  padding: 0;
  outline: none;
  box-shadow: none;
  backdrop-filter: none;
}
.home-search input:focus {
  border: none;
  box-shadow: none;
}
.home-search input::placeholder { color: #5B6B85; }
.home-sort { position: relative; flex-shrink: 0; }
.home-sort-btn,
.home-filter,
.home-more,
.home-menu-item {
  backdrop-filter: none;
  -webkit-backdrop-filter: none;
}
.home-sort-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 34px;
  padding: 0 10px;
  border-radius: 8px;
  border: 1px solid #22304A;
  background: #0C1220;
  color: #8B96A8;
  font-size: 12px;
}
.home-sort-btn svg { width: 14px; height: 14px; }
.home-sort-btn:hover,
.home-filter:hover,
.home-more:hover { background: #16213A; color: #E6EBF4; }
.home-filters {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 4px;
  margin-top: 8px;
}
.home-filter {
  padding: 6px 0;
  border-radius: 6px;
  border: 1px solid #22304A;
  background: #0C1220;
  color: #8B96A8;
  font-size: 11px;
  font-weight: 500;
  line-height: 1;
}
.home-filter.active,
.home-menu-item.active {
  background: #2563EB;
  border-color: transparent;
  color: #fff;
}
.home-groups { margin-top: 14px; display: flex; flex-direction: column; gap: 14px; }
.home-group-head { align-items: flex-start; }
.home-avatar {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: #162033;
  color: #8B96A8;
  font-size: 12px;
  font-weight: 650;
  flex-shrink: 0;
}
.home-group-text { flex: 1; min-width: 0; }
.home-group-text strong {
  display: block;
  color: #E6EBF4;
  font-size: 13px;
  font-weight: 600;
}
.home-group-text p {
  margin: 2px 0 0;
  color: #5B6B85;
  font-size: 11px;
  line-height: 1.4;
}
.home-group-pnl {
  font-size: 12px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
/* ── 节点卡（对齐 UI/H5.html「首页」node-item：主节点带琥珀渐变底）── */
.home-node {
  display: block;
  width: 100%;
  margin-top: 8px;
  padding: 8px 10px;
  text-align: left;
  border-radius: 8px;
  border: 1px solid #1C2740;
  background: #0C1220;
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s;
}
.home-node:hover { border-color: #2B3A5C; background: #111A2C; }
/* 主节点：琥珀描边 + 从左到右的暖色渐变底 */
.home-node.is-primary {
  border-color: rgba(180, 83, 9, 0.6);
  background: linear-gradient(90deg, rgba(59, 42, 16, 0.5), #0C1220);
}
.home-node.is-primary:hover {
  border-color: #F59E0B;
  background: linear-gradient(90deg, rgba(42, 31, 14, 0.6), #0C1220);
}
.home-node-top { align-items: center; }
/* 首行：状态点 + 主节点星标 + 节点名称 + 主节点徽标 + 编号/MT5 账号 */
.home-node-line {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 1;
}
.home-dot {
  width: 6px;
  height: 6px;
  flex-shrink: 0;
  border-radius: 999px;
  background: #8B96A8;
}
.home-dot.online { background: #22C55E; }
.home-dot.offline { background: #64748B; }
.home-node-premium {
  width: 14px;
  height: 14px;
  flex-shrink: 0;
  color: #F59E0B;
}
.home-node-title {
  flex-shrink: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: #E6EBF4;
  font-size: 12px;
  font-weight: 600;
}
.home-node.is-primary .home-node-title { color: #FBBF24; }
.home-node-badge {
  flex-shrink: 0;
  border-radius: 4px;
  padding: 1px 4px;
  background: rgba(245, 158, 11, 0.15);
  color: #FBBF24;
  font-size: 9px;
  font-weight: 700;
}
.home-node-sub {
  flex-shrink: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: #5B6B85;
  font-size: 10px;
  font-variant-numeric: tabular-nums;
}
.home-status {
  flex-shrink: 0;
  border-radius: 4px;
  padding: 2px 6px;
  font-size: 10px;
  font-weight: 500;
}
.home-status.online { color: #22C55E; background: rgba(34, 197, 94, 0.15); }
.home-status.offline { color: #8B96A8; background: rgba(139, 150, 168, 0.12); }
.home-node-menu { position: relative; flex-shrink: 0; }
.home-more {
  width: 24px;
  height: 24px;
  padding: 0;
  border-radius: 6px;
  background: transparent;
  color: #8B96A8;
  font-size: 16px;
  line-height: 1;
}
.home-menu {
  position: absolute;
  top: calc(100% + 4px);
  right: 0;
  z-index: 8;
  min-width: 148px;
  padding: 4px;
  border-radius: 8px;
  border: 1px solid #22304A;
  background: #0C1220;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
}
.home-menu-item {
  display: block;
  width: 100%;
  text-align: left;
  padding: 8px 10px;
  border-radius: 6px;
  background: transparent;
  color: #E6EBF4;
  font-size: 12px;
}
.home-menu-item:hover:not(:disabled) { background: #16213A; }
.home-node-metrics {
  margin-top: 4px;
  display: flex;
  align-items: center;
  gap: 8px;
  color: #8B96A8;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}
.home-node-metric {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.home-node-metric b {
  color: #C7D2E5;
  font-weight: 600;
}
.home-node-metrics strong {
  margin-left: auto;
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 600;
}
.is-up { color: #34d399; }
.is-down { color: #f87171; }
.home-empty {
  margin: 12px 0 0;
  color: #5B6B85;
  font-size: 12px;
  line-height: 1.5;
}
@media (max-width: 1023px) {
  .home-board { grid-template-columns: 1fr; gap: 12px; }
  .home-board-side { position: static; }
  .home-panel { padding: 12px; }
}
@media (max-width: 420px) {
  .home-node-metrics { flex-wrap: wrap; }
  .home-node-metrics strong { margin-left: 0; }
}
</style>
