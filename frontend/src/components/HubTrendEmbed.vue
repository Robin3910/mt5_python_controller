<script setup lang="ts">
// 跨节点趋势观测：趋势页与总览页共用。默认第一个在线节点、品种 XAUUSD。
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import { usePageActivity } from '@/composables/usePageActivity'
import { useHubStore } from '@/stores/hub'
import { usePrimaryQuotesStore } from '@/stores/primaryQuotes'
import type { AccountSnapshot, MarketSource, NodeOut } from '@/api/types'
import { parseNodeDispatchFilters } from '@/utils/filterRules'

const TrendPanel = defineAsyncComponent(() => import('@/components/TrendPanel.vue'))

const DEFAULT_SYMBOL = 'XAUUSD'

const props = defineProps<{
  /** 总览嵌入：精简标题 + 只展示得分条 */
  compact?: boolean
  /** 首页设计稿外观，传给 TrendPanel，不走总览 compact 布局 */
  home?: boolean
  /** 看板拆分：score=只得分；chart=只 K 线；不传=原行为 */
  view?: 'full' | 'score' | 'chart'
  /** 品种本地记忆键前缀（看板两个面板共用同一键，保持默认品种一致） */
  symbolStoragePrefix?: string
}>()

const hub = useHubStore()
const quotes = usePrimaryQuotesStore()
const observedNodeId = ref('')
const selectedNodeId = computed(() => props.home ? quotes.primaryNode?.node_id ?? '' : observedNodeId.value)
const loading = ref(true)
const nodeMenuOpen = ref(false)
/** 公开行情源：用户无自有节点时借用任一在线节点只读取行情（不读其账户数据） */
const marketSources = ref<MarketSource[]>([])

function statusOf(n: NodeOut): 'online' | 'offline' {
  const s = hub.statuses[n.node_id] || n.status
  return s === 'online' ? 'online' : 'offline'
}

/** 默认第一个在线节点；全离线时退回列表首个，便于仍能看配置/离线提示 */
function pickDefaultNodeId(): string {
  const online = hub.nodes.find((n) => statusOf(n) === 'online')
  if (online) return online.node_id
  if (hub.nodes[0]) return hub.nodes[0].node_id
  // 无自有节点：借用公开行情源中第一个在线节点（仅取行情，不读其账户数据）
  const src = marketSources.value.find((s) => s.status === 'online') ?? marketSources.value[0]
  return src?.node_id ?? ''
}

/** 当前是否借用他人节点作行情源（借用时不拉其账户快照） */
const isBorrowedSource = computed(() =>
  !!selectedNodeId.value
  && !hub.nodes.some((n) => n.node_id === selectedNodeId.value)
  && marketSources.value.some((s) => s.node_id === selectedNodeId.value && !s.own),
)

const selectedNode = computed(() => hub.nodes.find((n) => n.node_id === selectedNodeId.value))
const online = computed(() => {
  const n = selectedNode.value
  if (n) return statusOf(n) === 'online'
  const src = marketSources.value.find((s) => s.node_id === selectedNodeId.value)
  return src ? src.status === 'online' : false
})

const acct = computed<AccountSnapshot | undefined>(() =>
  selectedNodeId.value ? hub.accounts[selectedNodeId.value] : undefined,
)

const symbolOptions = computed<string[]>(() => {
  const found = new Set<string>([DEFAULT_SYMBOL])
  for (const sym of Object.keys(acct.value?.quotes || {})) found.add(sym.toUpperCase())
  for (const pos of acct.value?.positions || []) {
    if (pos.symbol) found.add(pos.symbol.toUpperCase())
  }
  const filters = parseNodeDispatchFilters(selectedNode.value?.filters)
  for (const sym of Object.keys(filters)) found.add(sym.toUpperCase())
  return [...found].sort()
})

function onDocClick(e: MouseEvent): void {
  const root = (e.target as HTMLElement | null)?.closest?.('.trend-hub-field')
  if (!root) nodeMenuOpen.value = false
}

watch(selectedNodeId, (id) => {
  // 借用他人节点作行情源时不要拉其账户快照（后端会 404，且本就无权看）
  if (active.value && id && !hub.accounts[id] && !isBorrowedSource.value) {
    void hub.fetchNodeAccount(id)
  }
})

watch(
  () => hub.nodes.map((n) => n.node_id).join(','),
  () => {
    if (!props.home && active.value && !selectedNode.value) {
      observedNodeId.value = pickDefaultNodeId()
    }
  },
)

const active = usePageActivity(async () => {
  document.addEventListener('click', onDocClick)
  try {
    const [, sources] = await Promise.all([
      hub.fetchNodes(), hub.fetchMarketSources().catch(() => [] as MarketSource[]),
    ])
    marketSources.value = sources
    // 趋势参数普通用户也能读（全局共享），拉不到时面板用默认值兜底
    await hub.fetchTrendConfig().catch(() => {})
    if (!active.value) return
    if (!props.home && !selectedNode.value) observedNodeId.value = pickDefaultNodeId()
    if (selectedNodeId.value && !isBorrowedSource.value) {
      await hub.fetchNodeAccount(selectedNodeId.value)
    }
  } finally {
    loading.value = false
  }
}, () => {
  document.removeEventListener('click', onDocClick)
})
</script>

<template>
  <div :class="{ 'hub-trend-compact': compact && !home, 'hub-trend-home': home }">
    <div class="row between hub-trend-head">
      <!-- <div>
        <h2 v-if="!compact" style="margin: 0">趋势面板</h2>
        <strong v-else class="hub-trend-title">趋势</strong>
        <p class="muted hub-trend-desc">
          <template v-if="compact">与趋势面板同一套 EMA / RSI 观测；默认在线节点、{{ DEFAULT_SYMBOL }}</template>
          <template v-else>跨节点只读观测 EMA / RSI 趋势；默认第一个在线节点、品种 {{ DEFAULT_SYMBOL }}</template>
        </p>
      </div> -->
      <!-- <div class="row hub-trend-actions">
        <RouterLink v-if="compact" class="hub-trend-link" to="/trend">完整面板 →</RouterLink>
        <div class="trend-hub-field">
          <span class="muted" style="font-size: 12px">观察节点</span>
          <button
            type="button"
            class="trend-hub-select"
            :disabled="!nodeOptions.length"
            :aria-expanded="nodeMenuOpen"
            @click.stop="nodeMenuOpen = !nodeMenuOpen"
          >
            <span
              class="dot"
              :class="selectedNode && statusOf(selectedNode) === 'online' ? 'online' : 'offline'"
            ></span>
            <span class="trend-hub-select-text">
              {{ selectedNode ? nodeLabel(selectedNode) : '暂无节点' }}
            </span>
            <span class="trend-hub-caret" aria-hidden="true">▾</span>
          </button>
          <div v-if="nodeMenuOpen && nodeOptions.length" class="trend-hub-menu" role="listbox">
            <button
              v-for="n in nodeOptions"
              :key="n.node_id"
              type="button"
              class="trend-hub-option"
              :class="{ active: n.node_id === selectedNodeId }"
              role="option"
              :aria-selected="n.node_id === selectedNodeId"
              @click="onSelectNode(n.node_id)"
            >
              <span class="dot" :class="statusOf(n) === 'online' ? 'online' : 'offline'"></span>
              <span>{{ nodeLabel(n) }}</span>
            </button>
          </div>
        </div>
      </div> -->
    </div>

    <div v-if="loading" class="card card-pad muted" :class="{ 'hub-home-note': home }">正在加载节点列表…</div>
    <div v-else-if="!selectedNodeId" class="card card-pad muted" :class="{ 'hub-home-note': home }">
      {{ home ? '暂无可用主节点，请先设置自己的主节点。' : '系统暂无可用行情源节点，请稍后再查看看板。' }}
    </div>
    <TrendPanel
      v-else
      :key="selectedNodeId"
      :node-id="selectedNodeId"
      :trend-config="hub.trendConfig"
      :symbol-options="home ? undefined : symbolOptions"
      :default-symbol="DEFAULT_SYMBOL"
      :symbol-storage-prefix="symbolStoragePrefix ?? 'trend:hub:symbol'"
      :online="online"
      :compact="compact && !home"
      :home="home"
      :view="view"
    />
  </div>
</template>

<style scoped>
.hub-trend-head {
  margin-bottom: 16px;
  align-items: flex-start;
}
.hub-trend-compact .hub-trend-head {
  margin-bottom: 10px;
}
.hub-trend-home .hub-trend-head { display: none; }
.hub-home-note {
  background: #101828;
  border: 1px solid #1C2740;
  border-radius: 12px;
  box-shadow: 0 2px 12px rgba(0, 0, 0, 0.35);
  color: #8B96A8;
}
.hub-trend-title {
  font-size: 15px;
}
.hub-trend-desc {
  margin: 6px 0 0;
  font-size: 13px;
}
.hub-trend-compact .hub-trend-desc {
  font-size: 12px;
}
.hub-trend-actions {
  gap: 12px;
  align-items: flex-end;
  flex-wrap: wrap;
  justify-content: flex-end;
}
.hub-trend-link {
  font-size: 12px;
  color: var(--primary);
  text-decoration: none;
  padding-bottom: 8px;
}
.hub-trend-link:hover {
  text-decoration: underline;
}
.trend-hub-field {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 240px;
}
.trend-hub-select {
  display: flex;
  align-items: center;
  gap: 8px;
  background: rgba(12, 18, 32, 0.6);
  border: 1px solid var(--el-border-color);
  border-radius: 8px;
  color: var(--text);
  font-size: 13px;
  padding: 8px 12px;
  text-align: left;
  cursor: pointer;
  width: 100%;
}
.trend-hub-select:focus {
  border-color: var(--primary);
  outline: none;
}
.trend-hub-select:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.trend-hub-select-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.trend-hub-caret {
  color: var(--muted);
  font-size: 11px;
}
.trend-hub-menu {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  right: 0;
  z-index: 20;
  background: rgba(12, 18, 32, 0.98);
  border: 1px solid var(--el-border-color);
  border-radius: 8px;
  padding: 4px;
  box-shadow: 0 10px 28px rgba(0, 0, 0, 0.35);
  max-height: 280px;
  overflow: auto;
}
.trend-hub-option {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  border: 0;
  background: transparent;
  color: var(--text);
  font-size: 13px;
  padding: 8px 10px;
  border-radius: 6px;
  cursor: pointer;
  text-align: left;
}
.trend-hub-option:hover,
.trend-hub-option.active {
  background: linear-gradient(135deg, var(--primary) 0%, var(--primary-d) 100%);
  color: #ffffff;
  box-shadow: 0 0 12px rgba(37, 99, 234, 0.32);
}
.trend-hub-option.active .dot.online { box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.4), 0 0 12px rgba(16, 185, 129, 0.6); }
.trend-hub-option.active .dot.offline { background: #9ca3af; box-shadow: none; }
@media (max-width: 768px) {
  .hub-trend-head {
    flex-direction: column;
    gap: 10px;
  }
  .hub-trend-actions {
    width: 100%;
    justify-content: flex-start;
  }
  .trend-hub-field {
    min-width: 0;
    flex: 1;
  }
}
</style>
