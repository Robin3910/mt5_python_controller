import { defineStore } from 'pinia'
import api, { extractApiError } from '@/api/client'
import type {
  AccountSnapshot,
  AdoptFollowersResult,
  AiSignalList,
  AiSignalOverview,
  AiTpDistribution,
  CloseRequest,
  CloseBatchResult,
  CancelPendingRequest,
  CancelPendingResult,
  CancelPendingOrdersResult,
  CancelPendingOrderResult,
  FilterRulesConfig,
  GridSizingData,
  GroupCreatePayload,
  GroupOut,
  GroupCloseResult,
  GroupUpdatePayload,
  HubEvent,
  LeaderPerformance,
  ManualSignalPayload,
  ManualSignalResult,
  PurgeTradeLogsResult,
  NodeCreatePayload,
  NodeFeedItem,
  NodeOut,
  NodePrimaryUpdatePayload,
  NodePerformance,
  NodeTokenInfo,
  NodeUpdatePayload,
  OrderPreset,
  OrderPresetStrategyType,
  RiskFeedItem,
  SmsConfig,
  GroupTaskEventRecord,
  LimitWatchLogOut,
  PaginatedAudits,
  PaginatedDeals,
  PaginatedGroupSignals,
  PaginatedLimitWatchLogs,
  PaginatedNodeDispatches,
  PaginatedSignalEvents,
  SignalCenterLatency,
  SignalCenterNodes,
  SignalCenterOverview,
  SignalCenterPerformance,
  SignalCenterQuality,
  SignalCenterQuery,
  SignalCenterDetail,
  SignalCenterStream,
  SignalCenterTasks,
  SignalRouteRule,
  SignalRouteRuleInput,
  StrategyCreatePayload,
  StrategyOut,
  StrategyTemplateOut,
  StrategyUpdatePayload,
  SymbolAliasGroupsConfig,
  TrendConfig,
  TrendPanelData,
  WebhookAuthInfo,
  FeatureSwitchInfo,
} from '@/api/types'

/**
 * 成交汇总的空值占位（接口失败 / 尚未加载时用）。
 *
 * data_available=false —— UI 能区分「没数据」与「有数据但全亏」：
 * 前者要显示「暂无数据」，后者要显示 0.00%。
 */
function EMPTY_DEAL_SUMMARY() {
  return {
    total_profit: 0,
    profit_rate: 0,
    win_rate: 0,
    total_trades: 0,
    win_trades: 0,
    lose_trades: 0,
    gross_volume: 0,
    commission_total: 0,
    swap_total: 0,
    base_equity: 0,
    profit_rate_valid: true,
    data_available: false,
    updated_at: null,
  }
}

/**
 * 去掉筛选参数里的空值。
 *
 * 后端对 `source=""` 与「不传」的处理一致（都当无筛选），但把空串发过去
 * 会让后端生成无意义的缓存 key（每个空串组合一份缓存），所以这里统一清掉。
 */
function cleanQuery(query?: SignalCenterQuery): Record<string, string> {
  const out: Record<string, string> = {}
  if (!query) return out
  if (query.window) out.window = query.window
  for (const key of [
    'source', 'model', 'symbol', 'action', 'status', 'node_id', 'group_id',
    'keyword', 'timeframe', 'signal_type', 'route_state', 'direction',
  ] as const) {
    const v = query[key]
    if (v) out[key] = v
  }
  return out
}

// 业务总线 store：集中保存节点、账户、配置与实时事件
interface HubState {
  nodes: NodeOut[]                          // 节点列表（来自 REST，字段最全）
  groups: GroupOut[]                        // 分组列表（strategy 信号的分发单元）
  strategies: StrategyOut[]                 // 策略实例列表（基于模版创建）
  accounts: Record<string, AccountSnapshot> // node_id -> 最新账户快照（实时 WS 更新）
  statuses: Record<string, string>          // node_id -> 在线状态（实时 WS 更新）
  filters: FilterRulesConfig          // 区间过滤
  trendConfig: TrendConfig | null     // 趋势面板全局参数（全后台共享）
  events: HubEvent[]                        // 实时事件流（用于总览页展示）
  nodeFeed: Record<string, NodeFeedItem[]>  // node_id -> 实时分发/回报（详情页“成交回报”用）
  riskFeed: Record<string, RiskFeedItem[]>  // node_id -> 账户级风控执行回报
  limitWatchLogs: Record<string, LimitWatchLogOut[]>  // group_id -> 限价监听日志（新→旧）
  // 自动路由规则（信号中心配置）：一条规则 = 一组过滤条件 → 一组目标分组
  routeRules: SignalRouteRule[]
  // node_id -> 成交入库计数（每次 +1）。概览面板监听它来触发重新拉取，
  // 这样节点上报新成交后页面能自动刷新，不必手动点刷新。
  dealVersions: Record<string, number>
  // 策略列表当前的检索词：WS 触发的自动刷新要沿用它
  strategyQuery: string
  // 开仓参数预设（我的下单默认值）：【策略配置】页预设，【交易】页开仓时回填
  presets: OrderPreset[]
  // node_id -> 删除状态（WS node_deletion 推来）：pending = 已提交、等待清空核验；
  // deleted = 已真正删除。页面据此隐藏节点，不必等下一轮 REST 拉取。
  deletingNodes: Record<string, 'pending' | 'deleted'>
}

// 列表类接口的去重：多处（页面自身 + 内嵌组件）会在同一时刻拉同一份数据。
// - 进行中的同 key 请求直接复用同一个 Promise，不再发第二条；
// - 刚完成（500ms 内）的同 key 请求不再重发，覆盖「组件先后挂载」的场景。
// 刻意不做长时间结果缓存：WS 事件、增删改之后必须能拿到最新数据。
const inflight = new Map<string, Promise<unknown>>()
const recent = new Map<string, number>()
const RECENT_MS = 500

function dedupe<T>(key: string, run: () => Promise<T>): Promise<T> {
  const pending = inflight.get(key)
  if (pending) return pending as Promise<T>
  const doneAt = recent.get(key)
  if (doneAt !== undefined && Date.now() - doneAt < RECENT_MS) return Promise.resolve(undefined as T)
  const p = run().finally(() => {
    inflight.delete(key)
    recent.set(key, Date.now())
  })
  inflight.set(key, p)
  return p
}

export const useHubStore = defineStore('hub', {  state: (): HubState => ({
    nodes: [],
    groups: [],
    strategies: [],
    accounts: {},
    statuses: {},
    filters: {},
    trendConfig: null,
    events: [],
    nodeFeed: {},
    riskFeed: {},
    limitWatchLogs: {},
    routeRules: [],
    dealVersions: {},
    strategyQuery: '',
    presets: [],
    deletingNodes: {},
  }),
  getters: {
    isNodeOnline: (s) => (node: { node_id: string; status: string | null }) =>
      (s.statuses[node.node_id] ?? node.status) === 'online',
    onlineCount(): number {
      return this.nodes.filter(this.isNodeOnline).length
    },
    // 已提交删除（pending / deleted）或状态里仍挂着 deletion_pending 的 node_id 集合。
    // 列表页统一按它过滤：删除一提交就从页面上消失，不依赖后端再推一次列表。
    hiddenNodeIds: (s): Set<string> => {
      const ids = new Set<string>(Object.keys(s.deletingNodes))
      for (const node of s.nodes) {
        if (node.deletion_pending) ids.add(node.node_id)
      }
      return ids
    },
    // 所有节点净值合计
    totalEquity: (s): number =>
      Object.values(s.accounts).reduce((acc, a) => acc + (a?.equity || 0), 0),
  },
  actions: {
    // ---- REST 拉取 ----
    async fetchNodes(options?: { q?: string }): Promise<void> {
      const q = options?.q?.trim()
      const params = q ? { q } : undefined
      const data = await dedupe(`nodes:${q || ''}`, async () =>
        (await api.get('/api/nodes', { params })).data,
      ) as NodeOut[] | undefined
      // 去重短路（undefined）时不覆盖当前数据
      if (data) this.nodes = data
    },
    async fetchConfig(): Promise<void> {
      this.filters = (await api.get('/api/config/filters')).data
    },
    /** 拉取全局趋势面板参数（全后台共享，落库） */
    async fetchTrendConfig(): Promise<TrendConfig> {
      const cfg = (await api.get('/api/config/trend')).data as TrendConfig
      this.trendConfig = cfg
      return cfg
    },
    /** 保存全局趋势面板参数 */
    async saveTrendConfig(cfg: TrendConfig): Promise<TrendConfig> {
      const saved = (await api.put('/api/config/trend', cfg)).data as TrendConfig
      this.trendConfig = saved
      return saved
    },
    // 拉取单节点最新账户快照（详情页兜底；之后由 WS 实时刷新）
    async fetchNodeAccount(id: string): Promise<boolean> {
      try {
        const { data } = await api.get<AccountSnapshot>(`/api/nodes/${id}/account`)
        // HTTP 请求期间可能已收到更新时间更晚的 WS 快照。
        if ((data.updated_at ?? 0) >= (this.accounts[id]?.updated_at ?? 0)) this.accounts[id] = data
        return true
      } catch {
        return false
      }
    },
    // 拉取单节点的分发/成交历史（持久化）
    async fetchNodeDispatches(
      id: string,
      page = 1,
      pageSize = 20,
    ): Promise<PaginatedNodeDispatches> {
      try {
        return (
          await api.get(`/api/nodes/${id}/dispatches`, {
            params: { page, page_size: pageSize },
          })
        ).data
      } catch {
        return { items: [], total: 0, page, page_size: pageSize }
      }
    },
    // 拉取单节点的 MT5 成交明细（订单历史 Tab 的数据源）
    async fetchNodeDeals(
      id: string,
      page = 1,
      pageSize = 50,
      params: Record<string, string | number> = {},
    ): Promise<PaginatedDeals> {
      try {
        return (
          await api.get(`/api/deals/nodes/${id}/deals`, {
            params: { page, page_size: pageSize, ...params },
          })
        ).data
      } catch {
        return {
          items: [],
          total: 0,
          page,
          page_size: pageSize,
          summary: EMPTY_DEAL_SUMMARY(),
        }
      }
    },
    // 拉取带单员绩效（成交聚合 + 跟单人数）
    async fetchLeaderPerformance(
      leaderUserId: number,
      window = '30d',
    ): Promise<LeaderPerformance> {
      try {
        return (
          await api.get(`/api/deals/follow/leaders/${leaderUserId}/performance`, {
            params: { window },
          })
        ).data
      } catch {
        return {
          leader_user_id: leaderUserId,
          window,
          performance: EMPTY_DEAL_SUMMARY(),
          follower_count: 0,
        }
      }
    },
    /**
     * 某节点的绩效汇总与按日收益序列（概览页历史盈亏）。
     *
     * 失败返回 null：概览据此显示「加载失败」而不是伪造一份空数据 ——
     * 空数据会被误读成「这个节点没赚过钱」。
     */
    async fetchNodePerformance(
      id: string,
      window = '30d',
      days = 7,
    ): Promise<NodePerformance | null> {
      try {
        return (
          await api.get(`/api/deals/nodes/${id}/performance`, {
            params: { window, days },
          })
        ).data
      } catch {
        return null
      }
    },
    /**
     * 某节点某品种的实时趋势快照（趋势面板）。
     * overrides 省略时后端沿用全局已保存参数；错误向上抛，由面板显示具体原因
     * （节点离线、品种无 K 线等），不能静默成空面板。
     */
    async fetchNodeTrend(
      id: string,
      symbol: string,
      overrides?: Partial<TrendConfig>,
    ): Promise<TrendPanelData> {
      return (
        await api.get(`/api/nodes/${id}/trend`, {
          params: { symbol, ...(overrides || {}) },
        })
      ).data
    },
    /**
     * 网格试算：借某节点的合约规格，算出建议的网格数量与每格手数。
     * 节点只是行情源，不会写进策略配置；错误向上抛，由表单提示具体原因。
     */
    async fetchGridSizing(
      id: string,
      symbol: string,
      params: Record<string, string | number | boolean>,
      signal?: AbortSignal,
    ): Promise<GridSizingData> {
      return (
        await api.get(`/api/nodes/${id}/grid_sizing`, {
          params: { symbol, ...params },
          signal,
        })
      ).data
    },
    async fetchSignalEvents(page = 1, pageSize = 20): Promise<PaginatedSignalEvents> {
      try {
        return (
          await api.get('/api/events/signals', {
            params: { page, page_size: pageSize },
          })
        ).data
      } catch {
        return { items: [], total: 0, page, page_size: pageSize }
      }
    },
    // ---- 信号管理中心 ----
    // 四个接口共用同一套筛选语义（signal_stats.SignalFilters），
    // 前端不再自己拼参数，免得概览过滤了、信号流却没过滤。
    async fetchSignalCenterOverview(
      query?: SignalCenterQuery,
    ): Promise<SignalCenterOverview | null> {
      try {
        return (
          await api.get('/api/signal-center/overview', { params: cleanQuery(query) })
        ).data
      } catch {
        return null
      }
    },
    async fetchSignalCenterStream(
      query?: SignalCenterQuery,
      cursor?: string | null,
      limit = 20,
    ): Promise<SignalCenterStream> {
      try {
        return (
          await api.get('/api/signal-center/stream', {
            params: { ...cleanQuery(query), cursor: cursor || undefined, limit },
          })
        ).data
      } catch {
        return { items: [], next_cursor: null }
      }
    },
    async fetchSignalCenterNodes(
      query?: SignalCenterQuery,
    ): Promise<SignalCenterNodes> {
      try {
        return (await api.get('/api/signal-center/nodes', { params: cleanQuery(query) })).data
      } catch {
        return { items: [] }
      }
    },
    async fetchSignalCenterLatency(
      query?: SignalCenterQuery,
    ): Promise<SignalCenterLatency | null> {
      try {
        return (
          await api.get('/api/signal-center/latency', { params: cleanQuery(query) })
        ).data
      } catch {
        return null
      }
    },
    async fetchSignalCenterTasks(
      query?: SignalCenterQuery,
    ): Promise<SignalCenterTasks> {
      try {
        return (await api.get('/api/signal-center/tasks', { params: cleanQuery(query) })).data
      } catch {
        return {
          items: [],
          totals: { tasks: 0, orders: 0, volume: 0, realized_profit: 0 },
          tasks: [],
          profit_scope: '',
        }
      }
    },
    /** 单条信号明细（含原始 Webhook 载荷）；按需拉取，列表页不带 */
    async fetchSignalCenterDetail(
      signalId: string,
    ): Promise<SignalCenterDetail | null> {
      try {
        return (await api.get(`/api/signal-center/signal/${signalId}`)).data
      } catch {
        return null
      }
    },
    /** 绩效：信号级 + 持仓级胜率（只统计 tpl_1） */
    async fetchSignalCenterPerformance(
      query?: SignalCenterQuery,
    ): Promise<SignalCenterPerformance | null> {
      try {
        return (
          await api.get('/api/signal-center/performance', { params: cleanQuery(query) })
        ).data
      } catch {
        return null
      }
    },
    /** 质量分先验表（历史同类信号的成功率） */
    async fetchSignalCenterQuality(
      query?: SignalCenterQuery,
    ): Promise<SignalCenterQuality | null> {
      try {
        return (
          await api.get('/api/signal-center/quality', { params: cleanQuery(query) })
        ).data
      } catch {
        return null
      }
    },
    /** AI 信号管理中心 · 上半屏（指标卡 / 质量总览 / 类型对比 / 周期总览 / TOP5） */
    async fetchAiSignalOverview(
      query?: SignalCenterQuery,
    ): Promise<AiSignalOverview | null> {
      try {
        return (
          await api.get('/api/signal-center/ai/overview', { params: cleanQuery(query) })
        ).data
      } catch {
        return null
      }
    },
    /** AI 信号管理中心 · 马丁止盈分布（按节点分开统计） */
    async fetchAiTpDistribution(
      query?: SignalCenterQuery,
    ): Promise<AiTpDistribution | null> {
      try {
        return (
          await api.get('/api/signal-center/ai/tp-distribution', {
            params: cleanQuery(query),
          })
        ).data
      } catch {
        return null
      }
    },
    /** AI 信号管理中心 · 信号明细表（页码分页） */
    async fetchAiSignals(params: {
      query?: SignalCenterQuery
      page?: number
      page_size?: number
      tp_level?: number | null
      node_id?: string | null
      type_group?: string | null
    }): Promise<AiSignalList | null> {
      const { query, page, page_size, tp_level, node_id, type_group } = params
      try {
        const paramsObj: Record<string, unknown> = {
          ...(cleanQuery(query) as Record<string, unknown>),
          page: page ?? 1,
          page_size: page_size ?? 10,
        }
        if (tp_level !== null && tp_level !== undefined) {
          paramsObj.tp_level = tp_level
        }
        if (node_id) paramsObj.node_id = node_id
        if (type_group) paramsObj.type_group = type_group
        return (await api.get('/api/signal-center/ai/signals', { params: paramsObj }))
          .data
      } catch {
        return null
      }
    },
    // ---- 自动路由规则 ----
    /** 拉取自动路由规则列表（含命中统计） */
    async fetchRouteRules(): Promise<void> {
      const { data } = await api.get('/api/signal-center/route-rules')
      this.routeRules = data?.items ?? []
    },
    /** 新建一条自动路由规则 */
    async createRouteRule(
      body: SignalRouteRuleInput,
    ): Promise<{ ok: boolean; message: string }> {
      try {
        await api.post('/api/signal-center/route-rules', body)
        await this.fetchRouteRules()
        return { ok: true, message: '规则已创建' }
      } catch (e) {
        return { ok: false, message: extractApiError(e, '创建规则失败') }
      }
    },
    /** 更新一条自动路由规则 */
    async updateRouteRule(
      ruleId: string,
      body: SignalRouteRuleInput,
    ): Promise<{ ok: boolean; message: string }> {
      try {
        await api.put(`/api/signal-center/route-rules/${ruleId}`, body)
        await this.fetchRouteRules()
        return { ok: true, message: '规则已保存' }
      } catch (e) {
        return { ok: false, message: extractApiError(e, '保存规则失败') }
      }
    },
    /** 删除一条自动路由规则 */
    async deleteRouteRule(ruleId: string): Promise<{ ok: boolean; message: string }> {
      try {
        await api.delete(`/api/signal-center/route-rules/${ruleId}`)
        await this.fetchRouteRules()
        return { ok: true, message: '规则已删除' }
      } catch (e) {
        return { ok: false, message: extractApiError(e, '删除规则失败') }
      }
    },
    async fetchAudits(
      page = 1,
      pageSize = 20,
      category?: string | null,
    ): Promise<PaginatedAudits> {
      try {
        return (
          await api.get('/api/audits', {
            params: {
              page,
              page_size: pageSize,
              ...(category ? { category } : {}),
            },
          })
        ).data
      } catch {
        return { items: [], total: 0, page, page_size: pageSize }
      }
    },
    // ---- 节点增删改 ----
    async createNode(payload: NodeCreatePayload, options?: { q?: string }): Promise<NodeOut> {
      const created = (await api.post('/api/nodes', payload)).data
      await this.fetchNodes(options)
      return created
    },
    async updateNode(id: string, patch: NodeUpdatePayload, options?: { q?: string }): Promise<void> {
      await api.patch(`/api/nodes/${id}`, patch)
      await this.fetchNodes(options)
    },
    async deleteNode(id: string, options: { q?: string } | undefined, version: string): Promise<'pending' | 'deleted'> {
      const { data } = await api.delete<{ status: 'pending' | 'deleted' }>(`/api/nodes/${id}`, { data: { version } })
      this.applyWs({ type: 'node_deletion', data: { node_id: id, status: data.status } })
      await this.fetchNodes(options).catch(() => {})
      return data.status
    },
    /**
     * 设置 / 取消某节点的主节点标记。后端已确保同 owner 维度下唯一：
     * 把 A 设为主时，原主节点的标记会自动被清掉，所以本地拿到的最新列表里
     * `is_primary` 已是最终态。失败抛错，由调用方决定怎么提示。
     */
    async setNodePrimary(
      id: string,
      isPrimary: boolean,
      options?: { q?: string },
    ): Promise<NodeOut> {
      const payload: NodePrimaryUpdatePayload = { is_primary: isPrimary }
      const { data } = await api.post<NodeOut>(`/api/nodes/${id}/primary`, payload)
      // 后端会清掉同 owner 下其它节点的原主节点标记，整列表都要刷
      await this.fetchNodes(options)
      return data
    },
    // ---- 分组增删改查（strategy 信号链路）----
    async fetchGroups(options?: { q?: string }): Promise<void> {
      const q = options?.q?.trim()
      const params = q ? { q } : undefined
      const data = await dedupe(`groups:${q || ''}`, async () =>
        (await api.get('/api/groups', { params })).data,
      ) as GroupOut[] | undefined
      if (!data) return
      this.groups = data
      this.mergeLimitWatchLogsFromGroups(this.groups)
    },
    async createGroup(payload: GroupCreatePayload, options?: { q?: string }): Promise<GroupOut> {
      const created = (await api.post('/api/groups', payload)).data
      await this.fetchGroups(options)
      return created
    },
    async updateGroup(
      id: string,
      patch: GroupUpdatePayload,
      options?: { q?: string },
    ): Promise<void> {
      await api.patch(`/api/groups/${id}`, patch)
      await this.fetchGroups(options)
    },
    async deleteGroup(id: string, options?: { q?: string }): Promise<void> {
      await api.delete(`/api/groups/${id}`)
      await this.fetchGroups(options)
    },
    /**
     * 分组 owner 认领自己其它分组的跟单节点（跨策略类型 / 品种继承）。
     * 带单员换品种或换策略类型时会新建分组，新分组默认只有主节点；
     * 为既有跟单节点生成待审申请，通过后才进入新分组。幂等。
     */
    async adoptFollowers(id: string): Promise<AdoptFollowersResult> {
      const { data } = await api.post<AdoptFollowersResult>(`/api/groups/${id}/adopt-followers`)
      await this.fetchGroups()
      return data
    },
    /** 取全量分组但不写入 state：供手动触发弹窗预演命中范围，不受列表搜索条件影响 */
    async listGroups(): Promise<GroupOut[]> {
      return (await api.get('/api/groups')).data
    },
    // ---- 策略增删改查（基于模版的加仓规则实例）----
    async fetchStrategyTemplates(): Promise<StrategyTemplateOut[]> {
      return (await api.get('/api/strategies/templates')).data
    },
    async fetchStrategies(options?: { q?: string }): Promise<void> {
      const q = options?.q?.trim()
      const params = q ? { q } : undefined
      const data = await dedupe(`strategies:${q || ''}`, async () =>
        (await api.get('/api/strategies', { params })).data,
      ) as StrategyOut[] | undefined
      if (!data) return
      // 记下当前检索词：WS 触发的自动刷新要沿用它，否则列表页会突然显示全量
      this.strategyQuery = q || ''
      this.strategies = data
    },
    /**
     * 取单个策略详情：带 runtime_hints（在跑任务的已开笔数等）。
     * 列表接口不带这些运行时信息，编辑表单要用它做保存前校验。
     */
    async fetchStrategyDetail(id: string): Promise<StrategyOut> {
      return (await api.get(`/api/strategies/${id}`)).data
    },
    async createStrategy(
      payload: StrategyCreatePayload,
      options?: { q?: string },
    ): Promise<StrategyOut> {
      const created = (await api.post('/api/strategies', payload)).data
      try {
        await this.fetchStrategies(options)
      } catch {
        const exists = this.strategies.some((s) => s.strategy_id === created.strategy_id)
        if (!exists) this.strategies = [...this.strategies, created]
      }
      return created
    },
    async updateStrategy(
      id: string,
      patch: StrategyUpdatePayload,
      options?: { q?: string },
    ): Promise<void> {
      const { data } = await api.patch<StrategyOut>(`/api/strategies/${id}`, patch)
      try {
        await this.fetchStrategies(options)
      } catch {
        const idx = this.strategies.findIndex((s) => s.strategy_id === id)
        if (idx >= 0) this.strategies[idx] = data
        else this.strategies.push(data)
      }
    },
    async deleteStrategy(id: string, options?: { q?: string }): Promise<void> {
      await api.delete(`/api/strategies/${id}`)
      await this.fetchStrategies(options)
    },
    // ---- 开仓参数预设（我的下单默认值）----
    /**
     * 拉取我的开仓参数预设。
     *
     * 服务端在读取时会顺带做一次老用户种子回填（从已有策略实例推导预设），
     * 所以这里拿到的列表可能比「用户手动配过的」更多。
     */
    async fetchPresets(): Promise<void> {
      this.presets = (await api.get<{ presets: OrderPreset[] }>('/api/me/order-presets')).data.presets
    },
    /** 保存一条预设（upsert），并同步到本地缓存 */
    async savePreset(payload: {
      symbol: string
      strategy_type: OrderPresetStrategyType
      risk_amount?: number
      rr_ratio?: number
      base_ratio?: number
      breakeven_times?: number
      grid_mode?: 'arithmetic' | 'geometric'
      max_allow_loss?: number
      trailing_up?: boolean
    }): Promise<OrderPreset> {
      const { data } = await api.put<{ preset: OrderPreset }>('/api/me/order-presets', payload)
      const saved = data.preset
      const idx = this.presets.findIndex(
        (p) => p.symbol === saved.symbol && p.strategy_type === saved.strategy_type,
      )
      if (idx >= 0) this.presets.splice(idx, 1, saved)
      else this.presets.push(saved)
      return saved
    },
    /** 删除一条预设，并同步到本地缓存 */
    async removePreset(symbol: string, strategyType: OrderPresetStrategyType): Promise<void> {
      await api.delete(`/api/me/order-presets/${encodeURIComponent(symbol)}/${encodeURIComponent(strategyType)}`)
      this.presets = this.presets.filter(
        (p) => !(p.symbol === symbol && p.strategy_type === strategyType),
      )
    },
    /**
     * 解析一条预设：精确品种优先，其次 '*' 通用模板。
     *
     * 与后端 `order_presets.resolve_preset` 同口径。
     */
    resolvePreset(symbol: string, strategyType: OrderPresetStrategyType): OrderPreset | null {
      const sym = (symbol || '').trim().toUpperCase()
      if (!sym) return null
      const exact = this.presets.find(
        (p) => p.symbol === sym && p.strategy_type === strategyType,
      )
      if (exact) return exact
      return (
        this.presets.find((p) => p.symbol === '*' && p.strategy_type === strategyType) ?? null
      )
    },
    // 分组已处理的信号明细（主任务 + 各节点处理过程）
    async fetchGroupSignals(
      id: string,
      page = 1,
      pageSize = 20,
      status?: string,
      signalId?: string,
    ): Promise<PaginatedGroupSignals> {
      try {
        const params: Record<string, string | number> = { page, page_size: pageSize }
        if (status) params.status = status
        if (signalId) params.signal_id = signalId
        return (
          await api.get(`/api/groups/${id}/signals`, { params })
        ).data
      } catch {
        return { items: [], total: 0, page, page_size: pageSize }
      }
    },
    /** 节点策略子任务的关联订单/事件流 */
    async fetchGroupDispatchEvents(
      groupId: string,
      dispatchId: number,
    ): Promise<GroupTaskEventRecord[]> {
      try {
        return (
          await api.get(`/api/groups/${groupId}/dispatches/${dispatchId}/events`)
        ).data
      } catch {
        return []
      }
    },
    /** 分组限价监听日志（落库分页；列表预览走 GroupOut.limit_watch_logs + WS） */
    async fetchLimitWatchLogs(
      groupId: string,
      page = 1,
      pageSize = 50,
    ): Promise<PaginatedLimitWatchLogs> {
      try {
        return (
          await api.get(`/api/groups/${groupId}/limit-watch-logs`, {
            params: { page, page_size: pageSize },
          })
        ).data
      } catch {
        return { items: [], total: 0, page, page_size: pageSize }
      }
    },
    /** 手动终止单个节点策略子任务（下发 strategy_stop） */
    async closeGroupDispatch(
      groupId: string,
      dispatchId: number,
    ): Promise<{
      status: string
      node_id?: string
      reason?: string
      /** @deprecated 上一版「强制连带终止」字段；新版后端不再返回，保留仅为类型兼容 */
      cascade?: { stopped?: number; forced?: number; total?: number; nodes?: string[] }
    }> {
      return (await api.post(`/api/groups/${groupId}/dispatches/${dispatchId}/close`)).data
    },
    /** 分组一键平仓：终止该分组全部未收口子任务并按魔术号平仓 */
    async closeGroup(groupId: string): Promise<GroupCloseResult> {
      return (await api.post(`/api/groups/${groupId}/close`)).data
    },
    // ---- 配置保存 ----
    async saveFilters(cfg: FilterRulesConfig): Promise<void> {
      this.filters = (await api.put('/api/config/filters', cfg)).data
    },
    // ---- 中控台手动触发信号（复用 Webhook 分发流程）----
    async triggerManualSignal(payload: ManualSignalPayload): Promise<ManualSignalResult> {
      return (await api.post('/api/console/manual-signal', payload)).data
    },
    /** 清空全部交易日志表与记录表（分组/策略/节点配置保留） */
    async purgeTradeLogs(confirm: string): Promise<PurgeTradeLogsResult> {
      const res = (await api.post('/api/console/purge-trade-logs', { confirm })).data
      this.limitWatchLogs = {}
      return res
    },
    // ---- 全局节点接入令牌（账户设置）----
    async fetchNodeToken(): Promise<NodeTokenInfo> {
      return (await api.get('/api/config/node-token')).data
    },
    async rotateNodeToken(): Promise<NodeTokenInfo> {
      return (await api.post('/api/config/node-token/rotate')).data
    },
    async fetchWebhookAuth(): Promise<WebhookAuthInfo> {
      return (await api.get('/api/config/webhook-auth')).data
    },
    async setWebhookAuth(enabled: boolean): Promise<WebhookAuthInfo> {
      return (await api.put('/api/config/webhook-auth', { enabled })).data
    },
    // ---- 短信服务配置（手机号注册 / 验证码登录）----
    async fetchSmsConfig(): Promise<SmsConfig> {
      return (await api.get('/api/config/sms')).data
    },
    async setSmsConfig(payload: Partial<SmsConfig>): Promise<SmsConfig> {
      return (await api.put('/api/config/sms', payload)).data
    },
    async fetchConsumePriceLevel(): Promise<FeatureSwitchInfo> {
      return (await api.get('/api/config/consume-price-level')).data
    },
    async setConsumePriceLevel(enabled: boolean): Promise<FeatureSwitchInfo> {
      return (await api.put('/api/config/consume-price-level', { enabled })).data
    },
    // ---- 跨券商品种别名组（配置页）----
    async fetchSymbolGroups(): Promise<SymbolAliasGroupsConfig> {
      return (await api.get('/api/config/symbol-groups')).data as SymbolAliasGroupsConfig
    },
    async saveSymbolGroups(cfg: SymbolAliasGroupsConfig): Promise<SymbolAliasGroupsConfig> {
      return (await api.put('/api/config/symbol-groups', cfg)).data as SymbolAliasGroupsConfig
    },
    // ---- 远程平仓 ----
    async closeNode(id: string, body: CloseRequest): Promise<void> {
      await api.post(`/api/nodes/${id}/close`, body)
    },
    async closeBatch(nodeIds: string[], body: CloseRequest): Promise<CloseBatchResult> {
      return (
        await api.post('/api/close-batch', {
          node_ids: nodeIds,
          ...body,
        })
      ).data
    },
    // ---- 远程撤挂单（不动持仓） ----
    async cancelPendingAll(
      id: string,
      body: CancelPendingRequest = { scope: 'all' }
    ): Promise<CancelPendingResult> {
      return (await api.post(`/api/nodes/${id}/cancel-pending`, body)).data
    },
    // ---- 按订单号精确撤挂单（不动持仓、不越界到别的品种） ----
    async cancelPendingOrders(
      id: string,
      tickets: number[],
      manualOnly = false
    ): Promise<CancelPendingOrdersResult> {
      return (
        await api.post(`/api/nodes/${id}/pending-orders/cancel`, { tickets, manual_only: manualOnly || undefined })
      ).data
    },
    // ---- 撤单张（行内操作） ----
    async cancelPendingOrder(id: string, ticket: number): Promise<CancelPendingOrderResult> {
      return (await api.post(`/api/nodes/${id}/pending-orders/${ticket}/cancel`)).data
    },
    // ---- 事件流 ----
    pushEvent(text: string, kind: HubEvent['kind'] = 'info'): void {
      this.events.unshift({ ts: Date.now(), text, kind })
      if (this.events.length > 120) this.events.pop()  // 限制长度，避免无限增长
    },
    // 按 signal_id 原地更新某节点的实时回报条目（同一信号的 dispatch→trade_result 合并为一行）
    upsertFeed(nodeId: string, item: NodeFeedItem): void {
      if (!nodeId) return
      const list = this.nodeFeed[nodeId] ? [...this.nodeFeed[nodeId]] : []
      const i = list.findIndex((x) => x.signal_id === item.signal_id)
      if (i >= 0) list[i] = { ...list[i], ...item }
      else list.unshift(item)
      this.nodeFeed[nodeId] = list.slice(0, 100)  // 每节点最多保留 100 条
    },
    mergeLimitWatchLogItems(
      incoming: LimitWatchLogOut[],
      existing: LimitWatchLogOut[] = [],
    ): LimitWatchLogOut[] {
      const byId = new Map<number, LimitWatchLogOut>()
      for (const row of [...incoming, ...existing]) {
        if (!row || typeof row.id !== 'number') continue
        if (!byId.has(row.id)) byId.set(row.id, row)
      }
      return [...byId.values()].sort((a, b) => b.id - a.id).slice(0, 50)
    },
    mergeLimitWatchLogsFromGroups(groups: GroupOut[]): void {
      const next = { ...this.limitWatchLogs }
      for (const g of groups) {
        if (g.limit_watch_enabled) {
          next[g.group_id] = this.mergeLimitWatchLogItems(
            g.limit_watch_logs || [],
            next[g.group_id] || [],
          )
        } else if (g.group_id in next) {
          delete next[g.group_id]
        }
      }
      this.limitWatchLogs = next
    },
    prependLimitWatchLog(row: LimitWatchLogOut): void {
      const gid = row?.group_id
      if (!gid) return
      this.limitWatchLogs = {
        ...this.limitWatchLogs,
        [gid]: this.mergeLimitWatchLogItems([row], this.limitWatchLogs[gid] || []),
      }
    },
    // 处理来自后台 WS 的实时消息，按 type 分发更新本地状态
    applyWs(msg: { type: string; data?: Record<string, unknown> }): void {
      const t = msg.type
      const d = (msg.data || {}) as Record<string, unknown>
      if (t === 'snapshot') {
        // 连接建立后的全量快照
        const nodes = (d.nodes || []) as Array<Record<string, unknown>>
        for (const n of nodes) {
          const id = n.node_id as string
          this.statuses[id] = n.status as string
          if (n.account) this.accounts[id] = n.account as AccountSnapshot
        }
      } else if (t === 'node_deletion') {
        const id = d.node_id as string
        if (d.status === 'deleted') {
          this.nodes = this.nodes.filter((node) => node.node_id !== id)
          delete this.accounts[id]
          delete this.statuses[id]
          // 保留 deleted 记录：REST 列表可能还没刷新，页面仍要先隐藏它
          this.deletingNodes[id] = 'deleted'
        } else if (d.status === 'pending') {
          const node = this.nodes.find((item) => item.node_id === id)
          if (node) node.deletion_pending = true
          this.deletingNodes[id] = 'pending'
        } else {
          // 删除被取消（归属/权限变化）：恢复显示
          delete this.deletingNodes[id]
          const node = this.nodes.find((item) => item.node_id === id)
          if (node) node.deletion_pending = false
        }
      } else if (t === 'node_status') {
        // 节点上下线
        const id = d.node_id as string
        this.statuses[id] = d.status as string
        this.pushEvent(`节点 ${id} ${d.status === 'online' ? '上线' : '下线'}`, d.status === 'online' ? 'ok' : 'warn')
      } else if (t === 'node_rejected') {
        // 节点被拒绝（重复在线 / 登录号不符等）
        const reasonText: Record<string, string> = {
          already_online: '已有在线连接',
          mt5_login_mismatch: 'MT5 登录号不匹配（终端换号）',
        }
        const why = reasonText[d.reason as string] || (d.reason as string) || '未知原因'
        this.pushEvent(`节点 ${d.node_id} 接入被拒绝（${why}）`, 'warn')
      } else if (t === 'node_registered') {
        // 新节点首次登录被自动注册入库
        this.pushEvent(
          `节点 ${d.name || d.node_id} (MT5: ${d.mt5_login}) 已自动注册（默认禁用，请启用后接入）`,
          'ok',
        )
        // 拉取最新节点列表，让侧栏/列表实时刷新
        this.fetchNodes().catch(() => {})
      } else if (t === 'account') {
        // 账户快照更新
        this.accounts[d.node_id as string] = d as unknown as AccountSnapshot
      } else if (t === 'dispatch') {
        // 一次分发动作
        const reason = d.reason ? `(${d.reason})` : ''
        this.pushEvent(`分发 ${d.symbol || ''} ${d.action || ''} → ${d.node_id} ${d.status}${reason}`)
        this.upsertFeed(d.node_id as string, {
          signal_id: (d.signal_id as string) || '',
          ts: Date.now(),
          symbol: d.symbol as string | undefined,
          action: d.action as string | undefined,
          status: (d.status as string) || 'pending',
          volume: d.volume as number | undefined,
          sl: d.sl as number | undefined,
          tp: d.tp as number | undefined,
          reason: d.reason as string | undefined,
        })
      } else if (t === 'group_dispatch') {
        // strategy 分组分发：一条主任务向某个节点的下发结果
        const reason = d.reason ? `(${d.reason})` : ''
        this.pushEvent(
          `分组 ${d.group_name || d.group_id} 任务 #${d.task_id} ${d.symbol || ''} ${d.action || ''} → ${d.node_id} ${d.status}${reason}`,
          d.status === 'offline' ? 'warn' : 'info',
        )
      } else if (t === 'trade_result') {
        // 成交回报
        const ok = !!d.success
        this.pushEvent(`回报 ${d.node_id} ${ok ? '成功' : '失败'} ${d.symbol || ''} ${d.error || ''}`, ok ? 'ok' : 'warn')
        this.upsertFeed(d.node_id as string, {
          signal_id: (d.signal_id as string) || '',
          ts: Date.now(),
          symbol: d.symbol as string | undefined,
          action: d.action as string | undefined,
          status: ok ? 'done' : 'failed',
          volume: d.volume as number | undefined,
          price: d.price as number | undefined,
          order: (d.order as number | undefined) ?? (d.ticket as number | undefined),
          error: d.error as string | undefined,
          detail: d.detail as string | undefined,
        })
      } else if (t === 'risk_event') {
        // 账户级风控触发 / 状态回写
        const nodeId = d.node_id as string
        const ok = d.success !== false
        const text = (d.message as string) || `风控 ${d.rule || ''} ${d.event || ''}`
        this.pushEvent(`风控 ${nodeId} ${text}`, 'warn')
        if (nodeId) {
          const item: RiskFeedItem = {
            ts: Date.now(),
            rule: d.rule as string | undefined,
            event: d.event as string | undefined,
            message: text,
            success: ok,
            remaining_times: d.remaining_times as number | undefined,
            disabled: d.disabled as boolean | undefined,
            current_ratio: d.current_ratio as number | undefined,
            ratio_threshold: d.ratio_threshold as number | undefined,
          }
          const list = this.riskFeed[nodeId] ? [item, ...this.riskFeed[nodeId]] : [item]
          this.riskFeed[nodeId] = list.slice(0, 50)
          if (d.risk) {
            const idx = this.nodes.findIndex((n) => n.node_id === nodeId)
            if (idx >= 0) {
              const nodes = [...this.nodes]
              nodes[idx] = { ...nodes[idx], risk: d.risk as NodeOut['risk'] }
              this.nodes = nodes
            }
          }
        }
      } else if (t === 'limit_watch_log') {
        const row = d as unknown as LimitWatchLogOut
        this.prependLimitWatchLog(row)
        const name = (d.group_name as string) || (d.group_id as string) || ''
        const text = (d.message as string) || '限价监听'
        const ev = d.event as string
        const kind = ev === 'ok' ? 'ok' : ev === 'rejected' || ev === 'cancel_failed' ? 'warn' : 'info'
        this.pushEvent(`限价监听 ${name} ${text}`, kind)
      } else if (t === 'strategy_config_changed') {
        // 后端把策略配置改了（指定价加仓下发一次即摘除）：重新拉一遍策略列表，
        // 让客户在页面上立刻看到摘除后的配置，不必手动刷新页面。
        void this.fetchStrategies({ q: this.strategyQuery }).catch(() => {
          /* 拉取失败不打扰页面：用户手动刷新也能拿到最新配置 */
        })
      } else if (t === 'deals') {
        // 节点上报了新的历史成交：把该节点的成交版本号 +1，
        // 概览面板监听它重新拉取绩效数据（否则页面会一直停在旧值，
        // 看起来就像「数据和 MT5 对不上」）。
        //
        // 只在**确有新成交入库**时才 +1：后端每轮采集都会广播（哪怕全是重复的
        // 老成交，inserted=0），无条件 +1 会让概览按采集周期反复空拉。
        const nodeId = d.node_id as string
        const inserted = Number(d.inserted ?? 0)
        if (nodeId && inserted > 0) {
          this.dealVersions[nodeId] = (this.dealVersions[nodeId] ?? 0) + 1
        }
      }
    },
  },
})
