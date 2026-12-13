// 前后端共享的数据结构定义（与后端 Pydantic 模型一一对应）

export type RiskMonitorMode = 'loop' | 'times'
export type RiskOrderOp = 'any' | 'gt' | 'gte' | 'eq' | 'lte' | 'lt'
export type RiskCloseAction = 'all' | 'buy' | 'sell' | 'hedge'
export type RiskSideAction = 'all' | 'buy' | 'sell'

/** 账户浮盈亏比风控规则 */
export interface FloatPlRatioRule {
  enabled: boolean
  /** 触发比例（%），负数为浮亏侧，正数为浮盈侧 */
  ratio: number
  /** 触达后操作，目前仅清仓全部 */
  action: 'close_all'
  monitor_mode: RiskMonitorMode
  max_times: number
  remaining_times: number
}

/** 账户净值下限风控规则：净值低于 amount（USD）触发清仓 */
export interface EquityMinRule {
  enabled: boolean
  amount: number
  action: 'close_all'
  monitor_mode: RiskMonitorMode
  max_times: number
  remaining_times: number
}

/** 品种盈亏金额 + 订单数条件（可多条） */
export interface SymbolPlOrderItem {
  id: string
  enabled: boolean
  symbol: string
  /** 盈亏金额：正=盈利侧达阈值，负=亏损侧达阈值 */
  pl_amount: number
  order_op: RiskOrderOp
  order_count: number
  close_action: RiskCloseAction
  monitor_mode: RiskMonitorMode
  max_times: number
  remaining_times: number
}

/** 品种浮盈亏保护（可多条）：先触达触发金额进入保护，再收窄到目标金额平仓 */
export interface SymbolPlProtectItem {
  id: string
  enabled: boolean
  symbol: string
  trigger_amount: number
  narrow_amount: number
  monitor_mode: RiskMonitorMode
  max_times: number
  remaining_times: number
}

export interface LotPlTier {
  min_lot: number
  pl_amount: number
}

/** 按持仓手数分档 + 盈亏金额平仓 */
export interface LotPlTiersRule {
  enabled: boolean
  batch_count: number
  close_action: RiskSideAction
  tiers: LotPlTier[]
}

/** 模版1 信号级浮盈亏比（配置不含运行时 remaining_times） */
export interface SignalFloatPlRatio {
  enabled: boolean
  /** 触发比例（%），负数为浮亏侧，正数为浮盈侧。分子=该信号浮盈亏，分母=账户余额 */
  ratio: number
  action: 'close_all'
  monitor_mode: RiskMonitorMode
  max_times: number
}

/** 模版1 信号级分档手数盈亏 */
export type SignalLotPlTiers = LotPlTiersRule

/** 节点账户级风控配置 */
export interface NodeRiskConfig {
  float_pl_ratio: FloatPlRatioRule
  equity_min: EquityMinRule
  symbol_pl_orders: { items: SymbolPlOrderItem[] }
  symbol_pl_protect: { items: SymbolPlProtectItem[] }
  lot_pl_tiers: LotPlTiersRule
}

/** 节点风控执行回报（实时 WS） */
export interface RiskFeedItem {
  ts: number
  rule?: string
  event?: string
  message: string
  success: boolean
  remaining_times?: number
  disabled?: boolean
  current_ratio?: number
  ratio_threshold?: number
}

/** 趋势面板可选 K 线周期（与节点侧 MT5 周期一一对应） */
export type TrendTimeframe = 'M1' | 'M5' | 'M15' | 'M30' | 'H1' | 'H4' | 'D1' | 'W1' | 'MN'

/**
 * 趋势面板参数（权威存库，见后端 trend_indicators.normalize_config）。
 * 只影响趋势得分的展示口径，不参与任何下单与过滤决策。
 */
export interface TrendConfig {
  timeframe: TrendTimeframe
  ema_period: number
  rsi_period: number
  ema_weight: number
  rsi_weight: number
  /** 价格偏离 EMA 达到该百分比即视为方向满分 */
  ema_full_scale_pct: number
  rsi_bull: number
  rsi_bear: number
  rsi_overbought: number
  rsi_oversold: number
  bullish: number
  bearish: number
  /** 面板展示的 K 线根数（计算用的根数由后端按周期自行放大） */
  bars: number
}

export type TrendVerdict = 'bullish' | 'bearish' | 'neutral' | 'unknown'
export type RsiState = TrendVerdict | 'overbought' | 'oversold'

export interface TrendBar {
  time: number
  open: number
  high: number
  low: number
  close: number
}

export interface TrendEmaDetail {
  period: number
  value: number | null
  /** 加权前的原始分（-100 ~ +100） */
  raw: number
  /** 计入权重后的得分 */
  score: number
  /** 该指标的最高贡献（= 权重 × 100） */
  max_score?: number
  deviation_pct: number
  position: 'above' | 'below' | 'equal' | 'unknown'
}

export interface TrendRsiDetail {
  period: number
  value: number | null
  raw: number
  score: number
  max_score?: number
  state: RsiState
}

/** GET /api/nodes/{id}/trend 的响应 */
export interface TrendPanelData {
  node_id: string
  symbol: string
  config: TrendConfig
  /** false 表示 K 线不足、算不出指标（区别于「中性」） */
  ready: boolean
  score: number
  trend: TrendVerdict
  price: number
  /** quote：用的是实时报价；close：报价读不到，回落到最后一根收盘价 */
  price_source: 'quote' | 'close'
  last_close: number
  ema: TrendEmaDetail
  rsi: TrendRsiDetail
  bars: TrendBar[]
  ema_series: Array<number | null>
  rsi_series: Array<number | null>
  bar_time: number
  bar_count: number
  quote?: Partial<QuoteInfo>
  /** true 表示命中后端行情缓存，未重新惊动节点终端 */
  cached: boolean
  fetched_at: number
  updated_at: number
}

export type AiScoreProfileId = 'scalp' | 'swing'
export type AiScoreLabel = 'bullish' | 'bearish' | 'neutral'

export interface AiScoreFactor {
  id: string
  label: string
  category: string
  score: number | null
  weight: number
  contribution: number
  detail: string
}

export interface AiScoreProfile {
  score: number
  label: AiScoreLabel
  confidence: number
  risk_level: 'low' | 'medium' | 'high'
  timeframe_scores: Record<string, number>
  factors: AiScoreFactor[]
  top_positive: string[]
  top_negative: string[]
  available_timeframes: string[]
}

/** GET /api/nodes/{id}/ai-score 的响应（仅看板展示，不参与开仓） */
export interface AiScoreData {
  node_id: string
  symbol: string
  ready: boolean
  version: string
  disclaimer: string
  data_time: number
  timeframe_scores: Record<string, number>
  profiles: Record<AiScoreProfileId, AiScoreProfile>
  news_blocked: boolean
  news_reason: string | null
  errors: string[]
  cached: boolean
  updated_at: number
}

/** GET /api/nodes/market-sources 的一行：仅行情源可用性，不含账户/归属信息 */
export interface MarketSource {
  node_id: string
  name: string
  status: 'online' | 'offline'
  own: boolean
}

export interface NodeOut {
  node_id: string
  name: string
  enabled: boolean
  status: 'online' | 'offline'
  deletion_pending?: boolean
  filters?: NodeDispatchFiltersConfig | null
  risk?: NodeRiskConfig | null
  mt5_login: number | null
  mt5_server: string | null
  /** 节点鉴权时上报的客户端版本；旧版本客户端不上报，为空即未知 */
  client_version: string | null
  client_version_at: number | null
  created_at: number
  last_seen: number | null
  /** 数据归属：null = 管理员名下 */
  owner_user_id?: number | null
  owner_username?: string | null
  /** 归属用户的 KYC 真实姓名。只有管理员的节点接口会带。 */
  owner_real_name?: string | null
  /** 面板申请默认待开通。普通用户申请时归属即为申请人，管理员确认启用后才开通 */
  approval_status?: 'approved' | 'pending'
  requested_by_user_id?: number | null
  requested_by_username?: string | null
  admin_enable_requested?: boolean
  credential_generation?: number
  has_credential?: boolean
  legacy_allowed?: boolean
  /** 主节点：每个 owner 维度下唯一；后续如默认节点、Webhook 目标等会优先选它 */
  is_primary?: boolean
}

export type StrategyOpeningMethod = 'trend_market' | 'trend_limit' | 'grid' | 'ai'

export interface Position {
  ticket: number
  symbol: string
  type: string
  volume: number
  price_open: number
  price_current: number
  sl: number
  tp: number
  profit: number
  magic: number
  comment: string
  time: number
  /**
   * 所属策略子任务的模版 ID（后端按魔术号反查后补上；对不上 / 老节点无此字段）。
   * 前端据此识别 AI 智能加仓（`tpl_1`）的仓位。
   */
  ai_template?: string
  opening_method?: StrategyOpeningMethod | null
}

export interface QuoteInfo {
  bid: number
  ask: number
  mid: number
  change: number
}

/** 未成交挂单：字段口径对齐节点侧 mt5_client.pending_orders() */
export interface PendingOrder {
  ticket: number
  symbol: string
  type: string
  volume: number
  price_open: number
  sl: number
  tp: number
  /** 魔术号：0 表示手工单（limit_watch 认的手工触发单口径） */
  magic: number
  comment: string
  time: number
  /** 挂单类型：limit=限价（等回调成交）/ stop=突破（等突破成交）。老版本节点不上报 */
  pending_kind?: 'limit' | 'stop' | string
  /** 挂单当前市场价；老版本节点不上报 */
  price_current?: number
  /** 所属策略子任务的模版 ID（后端按魔术号反查后补上；对不上 / 老节点无此字段） */
  ai_template?: string
  opening_method?: StrategyOpeningMethod | null
}

export interface AccountSnapshot {
  node_id?: string
  login?: number | null
  server?: string | null
  balance: number
  equity: number
  margin: number
  free_margin: number
  leverage: number
  positions: Position[]
  /** 未成交挂单：限价开仓在成交前只有它；老版本节点客户端没有该字段 */
  orders?: PendingOrder[]
  prices: Record<string, number>
  quotes?: Record<string, QuoteInfo>
  updated_at: number
  /** 券商 MT5 服务器相对真实 UTC 的偏移（秒）。实时持仓和挂单用它还原 UTC。 */
  server_time_offset?: number | null
}

/** 区间方向过滤：单条价格区间允许的开仓方向 */
export type FilterDirection = 'BUY' | 'SELL'

/** 价格不在任何区间时的默认处理 */
export type DefaultFilterAction = 'block' | 'pass'

export interface FilterInterval {
  low: number
  high: number
  allow: FilterDirection[]
}

/**
 * AI 策略（tpl_1，AI 智能加仓）的开仓准入。
 *
 * 与普通区间过滤（`SymbolFilterRule.intervals`）**互不影响**：
 * 普通区间只作用 normal 链路；这一块只作用 tpl_1 分组的首仓开仓信号。
 * 平仓与已在跑的任务不受影响。
 */
export interface AiEntryRule {
  /** 总开关，默认 false（存量配置零行为变化） */
  enabled: boolean
  /** 是否允许接收做多 (BUY) 信号，默认 true */
  allow_buy: boolean
  /** 是否允许接收做空 (SELL) 信号，默认 true */
  allow_sell: boolean
  /** 价格不在任何区间时的默认处理，默认 block */
  default_action: DefaultFilterAction
  /** 允许开仓的价格区间 */
  intervals: FilterInterval[]
}

/** 单个品种的区间过滤与分发规则（键为品种代码，如 XAUUSD，全局 filters） */
export interface SymbolFilterRule {
  /** false：拒收该品种全部信号（含 Webhook 平仓；后台手动平仓除外） */
  enabled: boolean
  /** 是否允许接收做多 (BUY) 信号，默认 true */
  allow_buy: boolean
  /** 是否允许接收做空 (SELL) 信号，默认 true */
  allow_sell: boolean
  /** 该币种信号的分发模式，默认 sync */
  dispatch_mode: 'sync' | 'poll'
  /** 持仓判定范围，默认 symbol */
  position_scope: 'symbol' | 'account'
  default_action: DefaultFilterAction
  /** 是否启用该品种的全局手数（节点手数策略为「跟随中控台」时生效） */
  lot_enabled: boolean
  /** 该品种全局手数 */
  lot: number
  intervals: FilterInterval[]
  /** AI 策略（tpl_1）开仓准入（可选；缺失视为未启用） */
  ai_entry?: AiEntryRule
}

export type FilterRulesConfig = Record<string, SymbolFilterRule>

/** 节点 filters：按币种配置分发参与、手数策略与轮询顺序 */
export interface NodeSymbolDispatchRule {
  follow_sync: boolean
  follow_poll: boolean
  lot_mode: 'global' | 'fixed' | 'signal'
  lot: number | null
  poll_order: number
}

export type NodeDispatchFiltersConfig = Record<string, NodeSymbolDispatchRule>

// 全局节点接入令牌（所有节点共享，存于「账户设置」）
export interface NodeTokenInfo {
  token: string
  updated_at: number
}

/** Webhook 共享 token（.env AUTH_TOKEN），供复制进 TradingView 请求体 */
export interface WebhookAuthInfo {
  enabled: boolean
  token: string
}

export interface FeatureSwitchInfo {
  enabled: boolean
}

export interface NodeCreatePayload {
  admin_owner_id?: number
  // 留空时后端会自动生成 "{序号}-{mt5_login}"（序号从 1 起按节点位置递增）
  name?: string
  mt5_login: number
  filters?: NodeDispatchFiltersConfig | null
}

export interface NodeUpdatePayload {
  name?: string
  enabled?: boolean
  filters?: NodeDispatchFiltersConfig | null
  risk?: NodeRiskConfig | null
}

/** 设置 / 取消节点的主节点标记 */
export interface NodePrimaryUpdatePayload {
  is_primary: boolean
}

export interface CloseRequest {
  target: 'all' | 'symbol' | 'ticket'
  symbol?: string | null
  ticket?: number | null
}

export interface CloseBatchResult {
  status: string
  sent: string[]
  failed: Array<{ node_id: string; reason: string }>
  target: string
  strategies_total?: number
}

/** 批量撤挂单范围：all 撤光 / manual 只撤手工单 / strategy 只撤指定魔术号 */
export type CancelPendingScope = 'all' | 'manual' | 'strategy'

export interface CancelPendingRequest {
  scope?: CancelPendingScope
  magics?: number[] | null
}

/** 节点主页：一个策略魔术号属于 AI 交易还是带单，以及子任务是否还在跑。 */
export interface FollowMagicChannel {
  magic: number
  market: 'ai' | 'follow' | string
  template_id: string
  group_id: string
  dispatch_id: number
  active: boolean
}

/** 频道历史持仓：同一笔仓的开平仓成交收成一行。 */
export interface FollowClosedPosition {
  position_id: number
  symbol: string
  direction: string
  volume: number
  price_open: number
  price_close: number
  closed_at: number
  status: 'tp' | 'sl' | 'closed' | string
  status_label: string
  profit: number
}

export interface FollowChannelsOut {
  magics: FollowMagicChannel[]
  ai_history: FollowClosedPosition[]
  follow_history: FollowClosedPosition[]
}

export interface FollowChannelCloseResult {
  status: string
  node_id: string
  market: string
  mode: string
  closed: number
  failed: number[]
  strategies?: { stopped: number; forced: number; total: number }
}

export interface CancelPendingResult {
  status: 'ok' | 'partial' | 'regenerated' | 'error' | string
  node_id: string
  scope?: string
  /** 实际撤掉的挂单笔数 */
  cancelled: number
  failed: Array<{ ticket: number; symbol: string; error: string }>
  /** 撤完复读后仍存在的挂单数；>0 说明外部又补了单 */
  remaining: number
  /** 实际下发的撤单轮数（最多 2） */
  rounds: number
  /** 被停掉的策略任务统计 */
  strategies?: { stopped: number; forced: number; total: number }
  /** 停完策略后是否等到了子任务收口 */
  settled?: boolean
  /** 该节点是否属于开启限价监听的分组 */
  limit_watch_active?: boolean
  /** status=regenerated 时的再生单数 */
  regenerated?: number
  error?: string
}

/** 按订单号精确撤挂单的结果（交易页「按品种批量撤」用） */
export interface CancelPendingOrdersResult {
  status: 'ok' | 'partial' | 'error' | string
  node_id: string
  /** 实际撤掉的挂单笔数 */
  cancelled: number
  failed: Array<{ ticket: number; symbol: string; error: string }>
  results: Array<{
    ticket: number
    symbol: string
    success: boolean
    error: string | null
  }>
  /**
   * 被撤的挂单里属于策略单的魔术号。
   * 撤单没有停策略，这些单可能在下一轮被策略重新挂出来。
   */
  strategy_owned?: number[]
}

/** 撤单张的结果（交易页行内「撤单」用） */
export interface CancelPendingOrderResult {
  status: 'ok' | 'error' | string
  node_id: string
  ticket: number
  symbol: string
  cancelled: boolean
  error: string | null
  /** 所属魔术号；非 0 表示这是策略单，策略下一轮可能把它重新挂出 */
  strategy_owned?: number
}

/** 手动触发的信号方向；CLOSE 仅 strategy 模型开放（终止分组内进行中的策略任务） */
export type ManualSignalAction = 'BUY' | 'SELL' | 'CLOSE'

/** 手动触发的 SMC 价位，与 Webhook type=smc-data 的 data 项一致 */
export interface ManualSmcLevel {
  type: 'fvg' | 'ob' | 'pdz' | 'fibo'
  /** 1=支撑，-1=阻力 */
  side: 1 | -1
  price: number
}

// 后台手动触发的信号（复用 Webhook 分发流程）
export interface ManualSignalPayload {
  trading_primary_id?: string
  symbol: string
  /** 交易信号必填；type=smc-data 时不需要 */
  action?: ManualSignalAction
  /** smc-data：推送 SMC 价位，不走开仓分发 */
  type?: 'smc-data'
  tf?: BatchTimeframe
  data?: ManualSmcLevel[]
  /** 开仓（BUY / SELL）必填；CLOSE 不需要手数 */
  volume?: number
  /** 处理模型：normal（按币种分发，默认）/ strategy（按分组分发） */
  model?: SignalModel
  stop_loss?: number
  take_profit?: number
  /** 限价开仓的挂单价（对应 Webhook 的 limit_price）；只有配成限价的模版2 会用它 */
  entry_price?: number
  comment?: string
  /** 策略模版定向（仅 strategy 模型）：只发给绑定了这些模版的分组；省略或空数组 = 不限制 */
  template_ids?: string[]
  /** 分组定向（仅 strategy 模型）：只发给 ID 在列表内的分组；省略或空数组 = 不限制 */
  group_ids?: string[]
  /**
   * 节点定向（仅 strategy 模型）：把信号限制到指定节点；省略或空数组 = 按分组参与者分发。
   * OrderDialog 在「带单」关闭时由前端写入 [primary_node_id]，让信号只推到主节点。
   */
  node_ids?: string[]
  /**
   * 信号级信号类型（首仓入场原因，对应 Webhook 的 signal_type）。
   * 手动触发时留空 = 由后端按自动路由规则推导。
   */
  signal_type?: string
  /**
   * 是否为「自动（按规则）」分组推导信号维度并拆分下发（默认开启）。
   * 关闭后自动分组不接收手动信号。
   */
  auto_mock?: boolean
}

/** Webhook model 字段：normal = 按币种分发（默认），strategy = 按分组分发 */
export type SignalModel = 'normal' | 'strategy'

/** 分组分发模式：与中控台一致的两种模式，但作用于整个分组而非单个币种 */
export type GroupDispatchMode = 'sync' | 'poll'

/**
 * 分组的信号来源模式：
 * - `direct`：TV 告警 / 手动信号直接触发该分组（默认，存量行为不变）；
 * - `auto`：该分组**会**被自动触发，但信号必须命中【信号中心】里配置的
 *   自动路由规则才会发到这个分组（订阅语义，不同于 direct 的广播语义）。
 *
 * ⚠️ `center`（只接受信号中心人工下发）**已下线**：不可再写入。
 * 存量分组可能仍返回这个值 —— 这类分组**不接收任何信号**（不会回落成 direct），
 * 需要管理员显式改成 `direct` 或 `auto` 后才会重新生效。
 */
export type GroupSignalSource = 'direct' | 'auto' | 'center'

/** 分组成员节点（含在线状态） */
export interface GroupNodeRef {
  node_id: string
  name: string | null
  mt5_login: number | null
  enabled: boolean
  status: 'online' | 'offline'
  sort_order: number
  /** 该成员的挂单是否作为限价监听触发来源（默认关） */
  limit_watch_report?: boolean
}

/** 分组内的跟单节点：跟单员把自己的非主节点放进他人分组，对分组 owner 只读 */
export interface GroupFollowerRef {
  node_id: string
  name: string | null
  mt5_login: number | null
  enabled: boolean
  status: 'online' | 'offline'
  /** 跟单员（节点所有者）用户 ID */
  follower_user_id: number
  /** 跟单员用户名；仅管理员能拿到全量映射 */
  follower_username?: string | null
  /** 加入跟单时间（epoch 秒） */
  joined_at?: number | null
}

export interface GroupOut {
  group_id: string
  name: string
  enabled: boolean
  dispatch_mode: GroupDispatchMode
  /** 信号并发：仅全员同步 + 绑定网格/趋势策略时可用；开启后同组同节点可同时处理多条开仓信号（默认关） */
  signal_concurrent_enabled: boolean
  /** 趋势风控：开仓前按全局趋势参数对各节点算信号品种趋势（默认关） */
  trend_risk_enabled: boolean
  /** 限价挂单监听：把节点 MT5 上手动挂的带关键字限价单转成 strategy 信号（默认关） */
  limit_watch_enabled: boolean
  /** 订单注释包含该关键字即视为触发单；空字符串表示不限注释；未填时新建默认 limit */
  limit_watch_keyword: string
  /** 是否开放【AI 交易】广场的跟单（默认关）；只对绑定 AI 智能加仓策略(tpl_1)的分组有意义 */
  accept_ai_follow: boolean
  /**
   * 终止连带（默认开）：带单员在主节点上终止任务时，跟单节点的同任务一起终止。
   * 关闭后跟单节点会继续跑，直到自己结束或被单独终止。
   */
  stop_cascade_enabled: boolean
  /**
   * 信号来源模式：
   * - `direct`（默认）：TV 告警 / 手动信号直接触发该分组开仓；
   * - `auto`：该分组**会**被自动触发，但信号必须命中【信号中心】里配置的
   *   自动路由规则才会发到它（订阅语义，不同于 direct 的广播语义）。
   * - `center`：**已下线**，仅存量分组可能仍是这个值（不接收任何信号）。
   */
  signal_source: GroupSignalSource
  /** 一对一绑定的策略 ID；未绑定为 null */
  strategy_id?: string | null
  /** 绑定策略名称（展示用） */
  strategy_name?: string | null
  remark: string | null
  created_at: number
  nodes: GroupNodeRef[]
  node_count: number
  /** 有效节点数（已启用 + 在线）= owner 成员与跟单节点的合并口径 */
  online_node_count: number
  /** 跟单节点（只读，与 nodes 互不重叠） */
  followers?: GroupFollowerRef[]
  /** 跟单节点数 */
  follower_count?: number
  /** 跟单节点中已启用且在线的数量 */
  online_follower_count?: number
  /** 该分组已处理的信号主任务数 */
  signal_count: number
  /** 进行中主任务数（pending/dispatching/running） */
  active_task_count: number
  /** 已开限价监听时附带的最近日志（新→旧）；未开启为空 */
  limit_watch_logs?: LimitWatchLogOut[]
  /** 数据归属：null = 管理员名下；成员节点与绑定策略必须同一所有者 */
  owner_user_id?: number | null
  owner_username?: string | null
}

export type LimitWatchLogEvent =
  | 'rejected'
  | 'cancel_failed'
  | 'ok'
  | 'dispatch_rejected'
  | 'duplicate'

/** 分组限价监听日志（落库 + 后台 WS 实时推送） */
export interface LimitWatchLogOut {
  id: number
  ts: number | null
  group_id: string
  group_name?: string | null
  node_id: string
  ticket: number
  symbol?: string | null
  action?: string | null
  volume?: number | null
  price?: number | null
  sl?: number | null
  tp?: number | null
  comment?: string | null
  event: LimitWatchLogEvent | string
  message: string
  detail?: Record<string, unknown> | null
}

export interface PaginatedLimitWatchLogs {
  items: LimitWatchLogOut[]
  total: number
  page: number
  page_size: number
}

/** 分组一键平仓结果：终止该分组未收口子任务并按魔术号平仓 */
export interface GroupCloseResult {
  group_id: string
  group_name?: string | null
  dispatch_mode?: string
  task_id?: number | null
  /** 已向在线节点下发 strategy_stop 的子任务数 */
  targets: number
  /** 离线强制收口并排队待重连补发的子任务数 */
  forced?: number
  /** closing=已下发；skipped=无任务；failed=目标均离线 */
  status: string
  reason?: string | null
  /**
   * @deprecated 上一版「强制连带终止」的返回字段。新版改为「同步平仓」：
   * 主节点平仓时只同步平仓动作，任务结束由节点侧按空仓自然收口，
   * 因此后端不再返回这个字段。保留类型定义仅为兼容旧缓存响应。
   */
  cascade?: { stopped?: number; forced?: number; total?: number; nodes?: string[] }
}

export interface GroupCreatePayload {
  name: string
  enabled?: boolean
  dispatch_mode?: GroupDispatchMode
  signal_concurrent_enabled?: boolean
  trend_risk_enabled?: boolean
  limit_watch_enabled?: boolean
  limit_watch_keyword?: string
  /** 是否开放【AI 交易】广场的跟单（默认关）；前端只对 tpl_1 分组展示。 */
  accept_ai_follow?: boolean
  /** 终止连带（默认开）：带单方终止任务时连带终止跟单节点的同任务 */
  stop_cascade_enabled?: boolean
  /** 信号来源模式：direct（默认）/ auto；center 已下线 */
  signal_source?: GroupSignalSource
  remark?: string | null
  /** 一对一绑定策略；空 / null = 不绑定 */
  strategy_id?: string | null
  node_ids?: string[]
  /** 这些成员打开限价监听上报；未列入的成员为关闭 */
  limit_watch_node_ids?: string[]
}

/**
 * 认领跟单节点的结果（POST /api/groups/{id}/adopt-followers）。
 * 普通带单分组自动批准继承申请，AI 分组仍需人工审核。
 */
export interface AdoptFollowersResult {
  adopted: { node_id: string; follower_user_id: number; from_group_id?: string | null; request_id: number; status: 'pending' | 'approved' }[]
  /** 因已存在或源信息缺失而未写入的条目 */
  skipped: { node_id: string; reason?: string }[]
  /** 参与扫描的来源分组数（不含目标分组自身） */
  scanned_groups: number
}

export interface GroupUpdatePayload {
  name?: string
  enabled?: boolean
  dispatch_mode?: GroupDispatchMode
  signal_concurrent_enabled?: boolean
  trend_risk_enabled?: boolean
  limit_watch_enabled?: boolean
  limit_watch_keyword?: string
  /** 是否开放【AI 交易】广场的跟单（默认关） */
  accept_ai_follow?: boolean
  /** 终止连带（默认开）：带单方终止任务时连带终止跟单节点的同任务；省略则不改 */
  stop_cascade_enabled?: boolean
  /** 信号来源模式：direct（默认）/ auto；center 已下线；省略则不改 */
  signal_source?: GroupSignalSource
  remark?: string | null
  /** 传入空字符串或 null 表示解除绑定 */
  strategy_id?: string | null
  /** 传入即整体替换成员列表 */
  node_ids?: string[]
  /** 传入即重算成员上报开关；省略则替换成员时保留原开关，新节点默认关闭 */
  limit_watch_node_ids?: string[]
}

/** 分批档位的加仓间距计算方式 */
export type BatchCalcType = 'point' | 'price' | 'atr' | 'range' | 'fvg' | 'ob' | 'pdz' | 'fibo'

/** ATR / 波幅可选的 K 线周期 */
export type BatchTimeframe = 'M1' | 'M5' | 'M15' | 'M30' | 'H1' | 'H4' | 'D1' | 'W1' | 'MN'

/** 分批加仓档位：本规则第几次加仓区间内的间距 / 倍数 */
export interface StrategyBatchLevel {
  pos_from: number
  pos_to: number
  /** 间距计算方式：point / price / atr / range，或 fvg / ob / pdz / fibo（仅逆势，只作标识） */
  calc_type: BatchCalcType
  /** calc_type=point 时的触发点数 */
  point: number
  /** calc_type=price 时的绝对价位；指定价档位下它就是这一档的入场价 */
  price: number
  /** 指定价档位的止盈价：成交后接管该方向的止盈（存量一起对齐到它） */
  price_tp?: number
  /** 指定价档位的自有止损（绝对价位），0=不设；成交后锁定 */
  price_sl?: number
  /** atr / range 的统计周期，或 SMC 标识用来匹配推送的周期 */
  timeframe: BatchTimeframe
  /** 波幅间距是否纳入当前未收盘 K 线的实时高低差（仅逆势可用） */
  range_include_live: boolean
  /** 纳入实时后的波幅上限倍数（基线 × 该值） */
  range_live_cap: number
  /** 重检间隔（秒）：刷新实时波幅的节奏，也是限价改价的最小间隔 */
  range_live_refresh: number
  lot_times: number
  extra_lot: number
}

/** 模版1 手动分散仓：看起来像分批最后一档，运行时与分批加仓隔离 */
export interface ManualScatterConfig {
  enabled: boolean
  entry_price: number
  take_profit: number
  stop_loss: number
  volume: number
  volume_locked: boolean
  /** 止盈联动清仓：该手动单被券商止盈平掉后，节点平掉该信号其余持仓并收口 */
  close_all_on_tp: boolean
}

/** 以损定量的补仓方向（历史字段，模版2 已改为分散仓市价） */
export type EntryDirection = 'pullback' | 'breakout'

/**
 * 以损定量的开仓方式：market 信号一到市价打齐 / limit 在信号入场价挂限价等成交。
 * 限价模式要求信号携带入场价（limit_price / price）。
 */
export type EntryMode = 'market' | 'limit'

/** 网格模式：arithmetic 等差 / geometric 等比 */
export type GridMode = 'arithmetic' | 'geometric'

/** 网格方向：long 只做多 / short 只做空 */
export type GridSide = 'long' | 'short'

/**
 * 策略规则，字段按 type 分组使用（与后端独立模型对齐）：
 * type=1 逆势加仓 / type=2 顺势加仓（模版1）；type=3 以损定量趋势单（模版2）；
 * type=4 网格交易（模版3）。
 * 后端会按 type 只保留该类型的字段，因此另一组字段可以留空。
 *
 * 前端新建策略时的默认启用状态：type=1 逆势加仓默认打开，type=2 顺势加仓默认关闭；
 * 编辑存量策略时保留已保存的状态。
 */
export interface StrategyRule {
  type: number
  /** 0=关闭，1=启用 */
  status: number
  /** 监控方向 all | buy | sell */
  action: string
  // --- type=1 / 2：加仓类 ---
  point?: number
  lot_times?: number
  extra_lot?: number
  max_allow_num?: number
  /** 是否启用分批加仓 */
  batch_enabled?: boolean
  /** 分批监控方向 all | buy | sell */
  batch_action?: string
  /** 分批批数 */
  batch_count?: number
  /** 本规则最多加仓笔数（不含开仓），0=不限制 */
  total_lot_limit?: number
  batch_levels?: StrategyBatchLevel[]
  /** 信号级盈亏比（模版1 顺势/逆势写入相同值） */
  float_pl_ratio?: SignalFloatPlRatio
  /** 信号级分档手数盈亏（模版1 顺势/逆势写入相同值） */
  lot_pl_tiers?: SignalLotPlTiers
  /** 手动分散仓（模版1 顺势/逆势各至多一条；不进 batch_levels） */
  manual_scatter?: ManualScatterConfig
  // --- type=3：以损定量趋势单 ---
  /** 风险金额（账户货币） */
  risk_amount?: number
  /** 盈亏比：止盈距离 = 止损距离 × 该值；分散仓按等分阶梯挂，末档才吃满 */
  rr_ratio?: number
  /** 底仓占总手数的百分比（底仓止盈为 0） */
  base_ratio?: number
  /** 分散仓单数，0=底仓即全仓 */
  add_batches?: number
  /** 总手数上限，0=只受单笔上限约束 */
  max_total_lot?: number
  /** 是否启用保本触发 */
  breakeven_enabled?: boolean
  /** 浮盈达到止损距离 × 该倍数时把止损移到保本 */
  breakeven_times?: number
  /** 保本监控：once=按次 / loop=循环 */
  breakeven_mode?: 'once' | 'loop'
  /**
   * 开仓方式。limit 下底仓与分散仓全部挂在信号入场价（同一点位），止损距离与
   * 手数口径与市价相同；挂单一直等到成交（GTC）。
   */
  entry_mode?: EntryMode
  // --- type=4：网格交易 ---
  /** 网格区间下限 */
  price_lower?: number
  /** 网格区间上限 */
  price_upper?: number
  /** 网格数量（2-200） */
  grid_count?: number
  grid_mode?: GridMode
  grid_side?: GridSide
  /** 每格手数 */
  lot_per_grid?: number
  /** 触发价，0=立即启动 */
  trigger_price?: number
  /** 下沿终止价（须低于区间下限），0=不设；多头为止损、空头为止盈 */
  stop_lower?: number
  /** 上沿终止价（须高于区间上限），0=不设；多头为止盈、空头为止损 */
  stop_upper?: number
  /** 终止时是否清仓 */
  close_on_stop?: boolean
  /** 向上追踪：价格越过区间外沿时整个网格连同止损止盈平移一格 */
  trailing_up?: boolean
  /** 最大平移格数，0=不限 */
  trailing_max?: number
  // --- type=4 的配置期试算助手：只记录建议值怎么算出来的，执行层不读 ---
  /** 是否启用试算，默认关闭 */
  assist_enabled?: boolean
  /** 试算用的最大可接受亏损（账户货币） */
  assist_max_loss?: number
}

/** 试算提示：warn=需注意，info=仅说明口径 */
export interface GridSizingWarning {
  code: string
  level: 'warn' | 'info'
  message: string
}

/** GET /api/nodes/{id}/grid_sizing 的响应：网格数量与每格手数的建议值 */
export interface GridSizingData {
  node_id: string
  symbol: string
  quote: Record<string, number>
  cached: boolean
  fetched_at: number
  updated_at: number
  /** false 表示连网格数量都算不出（区间非法 / 缺止损 / 缺预算），原因看 warnings */
  ready: boolean
  grid_count: number
  /** 0 表示手数算不出（缺合约规格 / 缺止损），原因看 warnings */
  lot_per_grid: number
  /** 满仓打止损的真实亏损（按建议手数） */
  worst_loss: number
  /** 满仓总手数 */
  worst_lot: number
  levels: number[]
  /** 区间中点到止损价的距离：预算反推手数用的代表距离 */
  avg_stop_distance: number
  /** 每手满仓打止损的亏损金额 */
  risk_per_lot: number
  /** 每格一手打止损的亏损金额 */
  risk_per_grid: number
  /** 当前预算最多能拆几格（每格至少一手最小手数） */
  budget_grid_count: number
  /** 是否因每格手数降到最小手数而超预算 */
  over_budget: boolean
  /** 超出预算的金额 */
  budget_excess: number
  warnings: GridSizingWarning[]
}

export interface StrategyTemplateOut {
  template_id: string
  name: string
  description: string
  rules: StrategyRule[]
}

/**
 * 开仓参数预设（我的下单默认值）。
 *
 * 在【我的 → 策略配置】里预设好固定参数，之后每次去【交易】页真实开仓时，
 * 弹窗自动把这些参数填好；用户只填随行情变化的实时价格
 * （市价/限价：止损价 + 可选止盈价；网格：区间上下限 + 止损价）。
 *
 * **手数不在这里** —— 手数由节点按「风险金额 ÷ 止损距离」反推，或由网格试算
 * 按「最大亏损预算」反推，用户不填手数。
 */
export type OrderPresetStrategyType = 'trend_market' | 'trend_limit' | 'grid'

export interface OrderPreset {
  /** '*' = 通用模板（所有品种共用一套）；否则是具体品种（大写） */
  symbol: string
  strategy_type: OrderPresetStrategyType
  // —— 市价 / 限价：固定参数（4 项）——
  /** 以损定量（账户货币，USD） */
  risk_amount: number
  /** 盈亏比：止盈距离 = 止损距离 × 该值 */
  rr_ratio: number
  /** 底仓占总手数的百分比 */
  base_ratio: number
  /** 保本触发倍数；0 = 不启用 */
  breakeven_times: number
  // —— 网格：固定参数（3 项）——
  /** 网格模式：arithmetic 等差 / geometric 等比 */
  grid_mode: GridMode
  /** 网格的以损定量（最大可接受亏损）：网格试算的预算输入 */
  max_allow_loss: number
  /** 向上追踪开关 */
  trailing_up: boolean
}

export interface StrategyOut {
  strategy_id: string
  name: string
  template_id: string
  template_name: string
  symbol: string
  enabled: boolean
  rules: StrategyRule[]
  remark: string | null
  created_at: number
  /** 配置版本：每次保存 +1，热推时随快照下发 */
  config_version?: number
  /**
   * 运行态提示：用于保存前校验。
   * - running_task_count：在跑的子任务数
   * - max_added_by_rule：各规则已开笔数的最大值（键是规则类型字符串）
   * - manual_fired：已开过手动分散仓的规则类型
   * - manual_state：手动分散仓的生命周期（none/pending/filled/void）
   * - nodes_offline：在跑但节点不在线的子任务数
   */
  runtime_hints?: StrategyRuntimeHints | null
  /** 数据归属：null = 管理员名下 */
  owner_user_id?: number | null
  owner_username?: string | null
}

/**
 * 手动分散仓的生命周期：
 * - none：未配置或已被消费摘除
 * - pending：挂单在盘上，**允许客户改参数**（节点撤旧单重算重挂）
 * - filled：挂单已成交成持仓，**配置彻底锁定**，之后一律不许改
 * - void：挂单被撤销（配置已删除 / 阶梯止盈先到等），本任务内不再自动挂
 */
export type ManualScatterState = 'none' | 'pending' | 'filled' | 'void'

/** 手动分散仓挂单被撤销的原因 */
export type ManualScatterOffReason = 'ladder_tp' | 'replaced' | 'closed' | 'removed'

export interface StrategyRuntimeHints {
  running_task_count: number
  /** 键是规则类型字符串（"1" 逆势 / "2" 顺势） */
  max_added_by_rule: Record<string, number>
  manual_fired: number[]
  /** 键是规则类型字符串，值是手动单生命周期 */
  manual_state?: Record<string, ManualScatterState>
  /** 键是规则类型字符串，值是挂单被撤销的原因 */
  manual_off_reason?: Record<string, ManualScatterOffReason>
  /** 键是规则类型字符串，值是该规则的加仓进度 */
  add_progress?: Record<string, StrategyAddProgress>
  nodes_offline: number
}

/**
 * 一条规则的加仓进度：加到第几批、还能再加几笔、下一批按什么参数加。
 * 键是规则类型字符串（"1" 逆势 / "2" 顺势）。
 */
export interface StrategyAddProgress {
  /** 已加仓笔数（不含开仓、不含手动仓） */
  added: number
  /** 当前生效的上限；0 = 不限 */
  limit: number
  /** 还能再加几笔；-1 = 不限（limit 为 0 时） */
  remaining: number
  /** 该规则是否已收口（手动分散仓已成交） */
  closed?: boolean
  /** 当前处在第几批（档位序号，从 0 起）；-1 = 还没加过 */
  current_level_index: number
  /** 当前批覆盖的加仓次数区间 */
  current_level_range?: [number, number]
  /** 下一批的档位序号；-1 = 没有下一批 */
  next_level_index: number
  /** 下一批覆盖的加仓次数区间 */
  next_level_range?: [number, number]
  /** 下一批的间距（点数口径） */
  next_gap_points: number
  /** 下一批的手数 */
  next_volume: number
}

export interface StrategyCreatePayload {
  template_id: string
  name: string
  symbol: string
  enabled?: boolean
  remark?: string | null
  /** 自定义规则；不传则使用模版默认值 */
  rules?: StrategyRule[]
}

export interface StrategyUpdatePayload {
  name?: string
  symbol?: string
  enabled?: boolean
  remark?: string | null
  rules?: StrategyRule[]
}

/** 节点信号任务：策略执行的实际单元，自持魔术号 */
/** 状态流转：pending/sent/opened/running/closing/done/failed/skipped/offline */
export interface GroupTaskDispatchRecord {
  id: number
  node_id: string
  node_name: string | null
  symbol: string | null
  decided_vol: number | null
  status: string
  skip_reason: string | null
  retcode: number | null
  order: number | null
  deal: number | null
  price: number | null
  error: string | null
  magic: number | null
  /** 当前该魔术号的持仓笔数 */
  position_count: number
  /** 当前该魔术号的未成交挂单笔数；限价开仓在成交前只有它 */
  pending_orders: number
  /** 已加仓次数 */
  add_count: number
  total_orders: number
  total_volume: number
  realized_profit: number
  finish_reason: string | null
  /**
   * 这次终止是谁发起的：
   * - `self` 自己停自己
   * - `leader_cascade` 被带单员在主节点上的平仓连带（仅上一版存量数据；
   *   新版只同步平仓，任务按空仓自然结束，不再写这个值）
   * - `account_close` 账户级全平
   * - `leave_follow` 跟单员移出跟单
   * - `close_signal` Webhook CLOSE 信号
   *
   * 存量数据为 null（来源未知）。
   */
  stop_source: string | null
  dispatched_at: number | null
  opened_at: number | null
  last_report_at: number | null
  finished_at: number | null
  // —— 时延埋点（观测用）——
  /** 服务端发包时刻（Unix 秒）；跨节点唯一可比的时间轴 */
  sent_at: number | null
  /** 节点内部排队耗时（毫秒）：从读到命令到真正调 order_send */
  queued_ms: number | null
  /** 券商往返耗时（毫秒）：从 order_send 到拿到成交价 */
  order_to_fill_ms: number | null
}

/** 分组信号主任务：分发记录；魔术号在各节点子任务上，主任务不持有 */
export interface GroupSignalTaskRecord {
  task_id: number
  signal_id: string
  group_id: string
  group_name: string | null
  created_at: number | null
  action: string | null
  symbol: string | null
  volume: number | null
  sl: number | null
  tp: number | null
  comment: string | null
  source_ip: string | null
  raw_payload: string | null
  /** 触发时绑定的策略 */
  strategy_id: string | null
  strategy_name: string | null
  dispatch_mode: GroupDispatchMode
  payload: Record<string, unknown> | null
  node_ids: string[]
  node_count: number
  /** pending/dispatching/running/done/partial/failed/skipped */
  status: string
  skip_reason: string | null
  /** 策略托管汇总（各子任务累加） */
  total_orders: number
  total_volume: number
  realized_profit: number
  opened_at: number | null
  finished_at: number | null
  dispatches: GroupTaskDispatchRecord[]
}

export interface PaginatedGroupSignals {
  items: GroupSignalTaskRecord[]
  total: number
  page: number
  page_size: number
}

/** 节点策略子任务执行事件（开仓 / 加仓 / 平仓等关联订单） */
export interface GroupTaskEventRecord {
  id: number
  task_id: number
  node_id: string
  magic: number | null
  created_at: number | null
  /**
   * open / add_counter / add_trend / add_manual / manual_pending / manual_filled /
   * manual_off / manual_tp_align / manual_tp_close /
   * grid_add / grid_shift / cnt_limit / cnt_limit_mod / cnt_limit_off / close_partial /
   * close_all / error / resume
   */
  event_type: string
  symbol: string | null
  action: string | null
  volume: number | null
  price: number | null
  order_ticket: number | null
  position_count: number | null
  total_volume: number | null
  profit: number | null
  /** 开单原因：人读的一句话说明 */
  message: string | null
  /** 计算依据明细：偏离点数、阈值、手数公式等逐项参数 */
  detail: GroupTaskEventDetail | null
}

/** 策略热推回执里的单个字段结论 */
export interface StrategyUpdateField {
  /** 字段路径，如 rules[type=1].total_lot_limit */
  field: string
  /** applied=已生效 / partial=部分生效 / frozen=冻结 / locked=锁定 / no_effect=无效果 */
  status: string
  old?: unknown
  new?: unknown
  /** 人类可读的说明 */
  message?: string
  /**
   * 本字段带来的执行结论：
   * will_add=还能继续加 / no_more_adds=已达上限不再加 /
   * waiting_tp_sl=等止盈止损 / locked_by_manual=被手动单锁定
   */
  exec?: string
}

/** 事件的计算依据明细。字段随 kind 不同 */
export interface GroupTaskEventDetail {
  kind?:
    | 'open'
    | 'add'
    | 'risk_sized_plan'
    | 'risk_sized_add'
    | 'risk_sized_distribute'
    | 'risk_sized_reject'
    | 'risk_sized_limit_filled'
    | 'breakeven'
    | 'grid_plan'
    | 'grid_fill'
    | 'grid_close'
    | 'grid_shift'
    | 'account_risk'
    | 'close_reason'
    | 'manual_scatter'
    | 'signal_pl'
    | 'strategy_update'
  // —— 加仓（kind=add）——
  rule_type?: number
  rule_type_label?: string
  rule_index?: number
  level_index?: number | null
  batch?: boolean
  direction?: string
  base_price?: number
  price?: number
  point?: number
  deviation?: number
  threshold?: number
  base_volume?: number
  lot_times?: number
  extra_lot?: number
  volume?: number
  volume_formula?: string
  position_count?: number
  add_count?: number
  next_rule_add_no?: number
  next_position_no?: number
  limit_kind?: string
  limit_value?: number
  error?: string
  calc_type?: string
  calc_type_label?: string
  gap_source?: string
  timeframe?: string
  target_price?: number
  smc_key?: string
  smc_side?: number
  smc_received_at?: number
  // —— 波幅纳入当前 K 线 ——
  /** 基线波幅（14 根已收盘 K 线的高低点总跨度） */
  baseline_range?: number | null
  /** 实时波幅（当前这根未收盘 K 线已走出的高低差） */
  live_range?: number | null
  /** 最终生效波幅 */
  effective_range?: number | null
  /** 是否发生了自适应放大 */
  range_live_adapted?: boolean
  /** 是否被上限裁剪 */
  range_live_clamped?: boolean
  // —— 首单（kind=open）——
  signal_id?: string
  task_id?: number
  magic?: number
  symbol?: string
  action?: string
  stop_loss?: number | null
  take_profit?: number | null
  /** 手动分散仓（kind=manual_scatter） */
  target_pl?: number | null
  profit_per_lot?: number
  /** 存量仓位到止盈时刻的预估盈亏：浮盈抵扣目标、浮亏补进目标 */
  projected_pl?: number
  volume_locked?: boolean
  volume_step?: number
  comment?: string
  close_all_on_tp?: boolean
  /** 止盈联动清仓事件：离场原因 / 判定来源（deal=成交历史，price=平仓侧现价兜底）/ 联动前剩余持仓 */
  exit_reason?: string
  exit_source?: string
  linked_close?: boolean
  remaining?: number
  signal_comment?: string | null
  strategy_id?: string
  strategy_name?: string
  template_id?: string
  rule_count?: number
  enabled_rule_count?: number
  // —— 以损定量 / 保本 / 网格（共用扩展字段）——
  risk_amount?: number
  risk_used?: number
  rr_ratio?: number
  sl_distance?: number
  sl_points?: number
  loss_per_lot?: number
  /** 按风险金额反推的总手数；等分后实下可能略少 */
  planned_lot?: number
  total_lot?: number
  /** 分散仓等分除不尽、放弃不开的手数 */
  dropped_lot?: number | null
  lot_formula?: string
  base_ratio?: number
  distribute_volume?: number
  add_batches?: number
  order_count?: number
  /** 止损触发侧报价（多单 bid / 空单 ask），止损距离以此为准 */
  risk_price?: number
  spread?: number | null
  /** 开仓方式：market 市价打齐 / limit 挂限价等成交 */
  entry_mode?: EntryMode
  entry_mode_label?: string
  /** 限价模式下相邻两档挂单价的间隔；同价挂单后恒为空 */
  ladder_step?: number | null
  /** 该档的挂单价（限价模式的分散仓事件） */
  limit_price?: number | null
  /** 限价单成交后的等待时长（秒） */
  waited_seconds?: number
  /** 阶梯止盈相邻两档的间隔 */
  tp_step?: number | null
  /** 阶梯最远一档（吃满盈亏比） */
  tp_full?: number | null
  entry_direction?: string
  entry_direction_label?: string
  gap_points?: number
  gap_capped?: boolean
  breakeven_enabled?: boolean
  breakeven_times?: number
  breakeven_mode?: string
  breakeven_mode_label?: string
  batch_index?: number
  batch_total?: number
  trigger_price?: number
  entry_price?: number
  fill_price?: number
  avg_price?: number
  favorable?: number
  reason?: string
  // —— 被动平仓原因（kind=close_reason）——
  message?: string
  sl?: number
  tp?: number
  so?: number
  manual?: number
  expert?: number
  other?: number
  total?: number
  // —— 账户风控平仓（kind=account_risk）——
  rule?: string
  rule_label?: string
  close_action?: string
  close_action_label?: string
  // —— 策略热推回执（kind=strategy_update）——
  /** 整体结论：applied=全部生效 / partial=部分生效 / rejected=被拒 */
  result?: string
  /** 生效的配置版本 */
  config_version?: number | null
  /** 逐字段结论 */
  fields?: StrategyUpdateField[]
  /** 热推后的加仓进度：各规则加到第几批、还能再加几笔、下一批参数 */
  progress?: Record<string, StrategyAddProgress>
  message_core?: string
  monitor_mode?: string
  item_id?: string
  ratio_threshold?: number
  current_ratio?: number
  floating_pl?: number
  balance?: number
  equity?: number
  amount_threshold?: number
  pl_amount?: number
  current_pl?: number
  close_count?: number
  trigger_amount?: number
  narrow_amount?: number
  tier_index?: number
  min_lot?: number
  current_lot?: number
  // —— 信号盈亏控制（kind=signal_pl）——
  /** 生效的止盈金额（当前总手数命中的那一档） */
  amount?: number | null
  /** 盈亏比折出的亏损金额 */
  sl_amount?: number | null
  /** 加权开仓价 */
  weighted_open?: number | null
  /** 现价 */
  market?: number | null
  /** 越价哪一侧：tp / sl */
  crossed?: string | null
  /**
   * 本轮结论：written=新值已写入 / kept=越价被拒保留旧值 / crossed_closed=现价越价已平仓
   */
  status?: string
  /** 保留旧值的是哪一侧：tp / sl */
  kept_side?: string
  /** 保留旧值的原因（人话） */
  kept_reason?: string
  /** 越价被拒时，本来要写的止损价 */
  new_sl?: number | null
  /** 越价被拒时，本来要写的止盈价 */
  new_tp?: number | null
  // —— 网格 ——
  side?: string
  grid_side?: string
  grid_side_label?: string
  grid_mode?: string
  grid_mode_label?: string
  price_lower?: number
  price_upper?: number
  grid_count?: number
  lot_per_grid?: number
  total_lot_limit?: number
  stop_lower?: number
  stop_upper?: number
  close_on_stop?: boolean
  trailing_up?: boolean
  trailing_max?: number | null
  levels?: number[]
  level_price?: number
  exit_price?: number
  holding_count?: number
  /** 已挂出的入场挂单所在格位 */
  placed_levels?: number[]
  /** 在途入场挂单所在格位（runtime 快照） */
  pending_levels?: number[]
  waiting_trigger?: boolean
  ticket?: number | null
  // —— 网格平移（kind=grid_shift）——
  /** 平移格数：正=上移 / 负=下移 */
  steps?: number
  /** 累计平移格数 */
  shift_count?: number
  /** 平移前的区间 */
  from_lower?: number
  from_upper?: number
  /** 被挤出网格、已兑现的格位 */
  dropped_levels?: number[]
  /** 该持仓的格位已被平移挤出网格 */
  out_of_grid?: boolean
}

// 手动触发接口返回（与 /webhook 响应同构，字段视 status 而定）
export interface ManualSignalResult {
  status: string // accepted / duplicate / rejected
  signal_id?: string
  action?: string
  symbol?: string
  volume?: number
  /** 处理模型：normal / strategy */
  model?: SignalModel
  /** normal：close / poll / sync；strategy：group / group_close / rejected */
  mode?: string
  /** strategy 链路命中的分组数 */
  groups?: number
  targets?: number
  reason?: string
  /** strategy 链路各分组的处理结果；SMC 推送时这里是命中的任务数 */
  tasks?: ManualSignalGroupTask[] | number
  /** SMC 推送命中的节点数 */
  nodes?: number
  /** SMC 推送保留的价位条数 */
  levels?: number
  /** SMC 推送丢弃的非法价位条数 */
  dropped?: number
  tf?: string
  type?: string
  /**
   * 手动触发时**逐个分组**的处置结果（自动分组拆桶下发时返回）。
   * 一行一个分组，说清它是被下发了还是被挡下了、以及为什么。
   */
  plan?: ManualSignalPlanItem[]
  /** 本次拆成了几条信号发出（自动分组按规则分桶时可能 > 1） */
  buckets?: ManualSignalBucket[]
}

/** 手动触发：单个分组的处置结果 */
export interface ManualSignalPlanItem {
  group_id: string
  name?: string
  /** 分组信号来源模式：direct（直连）/ auto（自动按规则）/ center（已下线） */
  mode?: GroupSignalSource
  /** sent（已下发）/ skipped（被规则挡下）/ failed（下发失败） */
  action: string
  /** 命中的自动路由规则（自动分组才有） */
  rule_id?: string | null
  rule_name?: string | null
  /** 该次信号使用的周期（后端按规则推导） */
  tf?: string | null
  /** 该次信号使用的信号类型（后端按规则推导） */
  signal_type?: string | null
  signal_id?: string | null
  /** 下发到的节点数 */
  targets?: number
  /** 未下发 / 被挡下的原因 */
  reason?: string | null
}

/** 手动触发：一条信号（= 一个桶） */
export interface ManualSignalBucket {
  /** 分组路由模式：direct（直连桶）/ auto（按规则命中） */
  mode?: GroupSignalSource
  /** 信号分发模式：group / rejected（与单条信号同构） */
  dispatch_mode?: string
  rule_id?: string | null
  rule_name?: string | null
  tf?: string | null
  signal_type?: string | null
  /** 本条信号精确发往的分组（互不重叠） */
  group_ids: string[]
  status: string
  signal_id?: string
  groups?: number
  targets?: number
  reason?: string | null
  /** 各分组的下发明细 */
  tasks?: ManualSignalGroupTask[]
  auto_groups?: string[]
}

/** 清空交易记录结果 */
export interface PurgeTradeLogsResult {
  deleted: Record<string, number>
  redis_cleared: number
  total_deleted: number
  /** 清空前已下发终止指令的策略子任务数 */
  strategies_stopped: number
  /** 因节点离线未能下发终止指令的子任务数（其 MT5 持仓需人工确认） */
  strategies_unreachable: number
}

/** strategy 链路中单个分组的下发结果 */
export interface ManualSignalGroupTask {
  group_id: string
  group_name?: string | null
  dispatch_mode?: GroupDispatchMode
  task_id?: number | null
  targets: number
  status: string
  reason?: string | null
}

export interface HubEvent {
  ts: number
  text: string
  kind: 'info' | 'ok' | 'warn'
}

// 单节点的「信号 + 本节点处理」明细（来自 GET /api/nodes/{id}/dispatches）
export interface NodeDispatchRecord {
  id: number // 分发明细行唯一 ID（同一 signal_id 可能有多条）
  signal_id: string
  // —— 信号原始数据 ——
  symbol: string | null
  action: string | null
  volume: number | null
  sl: number | null
  tp: number | null
  comment: string | null
  source_ip: string | null
  parsed_ok: boolean | null
  dispatch_mode: string | null
  signal_status: string | null
  received_at: number | null
  raw_payload: string | null
  // —— 本节点处理情况 ——
  decided_vol: number | null
  gate_result: string
  skip_reason: string | null
  status: string
  retcode: number | null
  order: number | null
  deal: number | null
  price: number | null
  error: string | null
  dispatched_at: number | null
  finished_at: number | null
  // —— 时延埋点（观测用）——
  /** 服务端发包时刻（Unix 秒）；跨节点唯一可比的时间轴 */
  sent_at: number | null
  /** 节点内部排队耗时（毫秒）：从读到命令到真正调 order_send */
  queued_ms: number | null
  /** 券商往返耗时（毫秒）：从 order_send 到拿到成交价 */
  order_to_fill_ms: number | null
}

export interface PaginatedNodeDispatches {
  items: NodeDispatchRecord[]
  total: number
  page: number
  page_size: number
}

// ----------------------------- 成交明细（MT5 deal）-----------------------------
/** 单笔 MT5 成交明细（订单历史 Tab 的数据源） */
export interface DealRecord {
  id: number
  node_id: string
  /** MT5 成交票号（deal.ticket） */
  deal_id: number
  order_id: number | null
  position_id: number | null
  symbol: string | null
  /** 成交方向（MT5 原始方向：平多单是 SELL） */
  direction: 'BUY' | 'SELL' | string
  /**
   * 出场成交的方向色按「被平掉的那个持仓的方向」取。
   * 平多单在 MT5 里是 SELL，直接展示 direction 会让人误以为又开了空仓。
   */
  position_direction: 'BUY' | 'SELL' | string
  /** 开仓 / 平仓 / 双向 / 对冲平仓 */
  entry_type: 'IN' | 'OUT' | 'INOUT' | 'OUT_BY' | string
  /** 开平仓的人读标签：开仓 / 平仓 / 双向 / 对冲平仓 */
  entry_label: string
  /** MT5 DEAL_REASON：0=客户端 1=移动 2=网页 3=专家 4=止损 5=止盈 6=对手方 */
  reason: number
  volume: number
  price: number
  profit: number
  swap: number
  commission: number
  /** 净盈亏 = profit + swap + commission（统计口径统一用它） */
  net_profit: number
  magic: number | null
  comment: string | null
  /** 来源：terminal / strategy / signal / manual */
  source: string
  /** 来源的人读标签：终端 / 策略 / 信号 / 手工 */
  source_label: string
  signal_id: string | null
  task_id: number | null
  group_id: string | null
  opening_method?: StrategyOpeningMethod | null
  /** MT5 原始服务器钟面秒，保留用于对账 */
  deal_time: number
  /** 成交时刻（真实 UTC Unix 秒） */
  deal_time_utc: number
}

/** 成交汇总（统计口径集中在后端 deal_stats，前端直接展示不要自己再算） */
export interface DealSummary {
  total_profit: number
  profit_rate: number
  win_rate: number
  /** 交易笔数 = 持仓数（position_id 聚合），不是成交笔数 */
  total_trades: number
  win_trades: number
  lose_trades: number
  gross_volume: number
  commission_total: number
  swap_total: number
  /** 区间期初权益（收益率的分母） */
  base_equity: number
  /** 期初权益拿不到时收益率为 0 且此标志为 false（前端应显示「暂无数据」） */
  profit_rate_valid: boolean
  /** 节点未上报 / 无成交 / 同步未开 —— 与「有数据但全亏」区分开 */
  data_available: boolean
  updated_at: number | null
}

export interface PaginatedDeals {
  items: DealRecord[]
  total: number
  page: number
  page_size: number
  /** 与 items 同一 WHERE 条件算出的汇总 */
  summary: DealSummary
}

/** 带单员绩效（由成交聚合而来） */
export interface LeaderPerformance {
  leader_user_id: number
  window: string
  performance: DealSummary
  follower_count: number
}

/**
 * 节点每日已实现净盈亏（柱状图数据源）。
 *
 * 日期由后端按节点所在时区分好，前端只显示 `date` 字符串，不再本地换算
 * （服务端与浏览器分属不同机器/时区，前端换算会整体错位一天）。
 */
export interface NodeDailyProfitPoint {
  date: string
  /** 该日 00:00 的 Unix 秒 */
  ts: number
  /** 当日已实现净盈亏 */
  profit: number
  /** 当日出场成交笔数 */
  deals: number
}

/** 节点绩效（汇总 + 按日序列），节点详情页概览用。 */
export interface NodePerformance {
  node_id: string
  /** 统计窗口：7d / 30d / 90d / all */
  window: string
  summary: DealSummary
  daily: NodeDailyProfitPoint[]
}

export interface SignalEventDispatch {
  id: number
  node_id: string
  node_name: string | null
  decided_vol: number | null
  gate_result: string
  skip_reason: string | null
  status: string
  retcode: number | null
  order: number | null
  deal: number | null
  price: number | null
  error: string | null
  dispatched_at: number | null
  finished_at: number | null
  // —— 时延埋点（观测用）——
  /** 服务端发包时刻（Unix 秒）；跨节点唯一可比的时间轴 */
  sent_at: number | null
  /** 节点内部排队耗时（毫秒）：从读到命令到真正调 order_send */
  queued_ms: number | null
  /** 券商往返耗时（毫秒）：从 order_send 到拿到成交价 */
  order_to_fill_ms: number | null
}

export interface SignalEventRecord {
  signal_id: string
  received_at: number | null
  source_ip: string | null
  raw_payload: string | null
  action: string | null
  symbol: string | null
  volume: number | null
  sl: number | null
  tp: number | null
  comment: string | null
  parsed_ok: boolean
  dispatch_mode: string | null
  status: string
  /** 信号来源：tradingview / manual / limit_watch；空按 TradingView 展示 */
  source: string | null
  /** 处理模型：normal（按币种分发）/ strategy（按分组分发）；空按 normal 展示 */
  model: string | null
  dispatches: SignalEventDispatch[]
}

export interface PaginatedSignalEvents {
  items: SignalEventRecord[]
  total: number
  page: number
  page_size: number
}

/* ══════════════════════════════════════════════════════════════════════
   信号管理中心（Signal Center）
   —— 后端 `signal_stats` 是这套口径的唯一实现，前端只展示，不再自己算。
   ══════════════════════════════════════════════════════════════════════ */

/** 概览总量。
 *
 * 注意两套成功率口径不可混用：
 * - `signal_success_rate`：信号级，分母 = 非拒收信号数
 * - `dispatch_success_rate`：分发级，分母 = 投递总数
 */
export interface SignalCenterTotals {
  signals: number
  accepted: number
  rejected: number
  /** 去重抑制次数：本期不采集（恒为 0），`duplicate_collected=false` 时前端显示「—」 */
  duplicate: number
  duplicate_collected: boolean
  dispatch_total: number
  passed: number
  skipped: number
  failed: number
  pending: number
  signal_success_rate: number
  dispatch_success_rate: number
  avg_targets_per_signal: number
}

export interface SignalStatusCount {
  status: string
  count: number
}

export interface SignalSourceCount {
  source: string
  count: number
}

export interface SignalModelCount {
  model: string
  count: number
}

export interface SignalSymbolCount {
  symbol: string
  count: number
  success_rate: number
}

/** 拦截原因（按结构化 skip_code 聚合，不解析中文文案） */
export interface SignalSkipReasonCount {
  code: string
  label: string
  count: number
}

/** 每日信号量（后端已按 UTC+8 自然日分好，前端不再本地换算） */
export interface SignalDailyPoint {
  date: string
  ts: number
  signals: number
  accepted: number
  failed: number
  success_rate: number
}

export interface SignalCenterOverview {
  window: string
  from_ts: number | null
  totals: SignalCenterTotals
  status_distribution: SignalStatusCount[]
  by_source: SignalSourceCount[]
  by_model: SignalModelCount[]
  by_symbol: SignalSymbolCount[]
  skip_reasons: SignalSkipReasonCount[]
  daily: SignalDailyPoint[]
  updated_at: number
}

/** 统一信号流里的一条分发明细 */
export interface SignalStreamDispatch {
  node_id: string
  model: string
  status: string
  skip_code: string | null
  skip_label: string | null
  skip_reason: string | null
  decided_vol: number | null
  error: string | null
}

/** 统一信号流里的一条信号（normal + strategy 混排） */
/** 单条信号的质量分：历史同类信号（类型×周期）的信号级胜率 */
export interface SignalQuality {
  /** 质量分（0~100）；null = 没有可用先验（暂无历史），与「分数是 0」不同 */
  score: number | null
  /** 该桶的原始胜率（百分数） */
  win_rate: number
  /** 样本量 / 赢数 */
  n: number
  wins: number
  /** 单信号平均净盈亏（参考用，不进分数） */
  avg_profit: number
  /** 分数取自哪个桶（类型|周期 / 类型 / __global__） */
  basis: string
  basis_label: string
  /** 回退层级：type_tf / type / global / none */
  level: SignalQualityLevel
  /** 样本充分度：sufficient / thin / insufficient / none */
  sample_level: SignalQualitySampleLevel
}

export type SignalQualityLevel = 'type_tf' | 'type' | 'global' | 'none'
export type SignalQualitySampleLevel =
  | 'sufficient'
  | 'thin'
  | 'insufficient'
  | 'none'

export interface SignalStreamItem {
  signal_id: string
  received_at: number | null
  source: string
  model: string
  action: string | null
  symbol: string | null
  volume: number | null
  status: string
  /** 信号级周期（TV 告警的 {{interval}}）；缺失 = 未标注 */
  timeframe: string | null
  /** 首仓信号类型（ob / fvg / …）；缺失 = 未标注 */
  signal_type: string | null
  /** 路由状态：auto（已自动下发）/ dropped（已丢弃）；pending / routed 已下线 */
  route_state: string | null
  reject_code: string | null
  reject_label: string | null
  targets: number
  done: number
  skipped: number
  failed: number
  /** 端到端耗时（毫秒，服务端时钟） */
  elapsed_ms: number | null
  /** 质量分：历史同类信号的成功率（只展示，不参与交易决策） */
  quality: SignalQuality | null
  dispatches: SignalStreamDispatch[]
}

export interface SignalCenterStream {
  items: SignalStreamItem[]
  next_cursor: string | null
}

/** 单条信号明细里的分发明细 */
export interface SignalDetailDispatch {
  node_id: string
  model: string
  status: string
  gate_result: string
  skip_code: string | null
  skip_label: string | null
  skip_reason: string | null
  decided_vol: number | null
  sent_at: number | null
  finished_at: number | null
  /** 节点内排队（仅节点内可比） */
  queued_ms: number | null
  /** 券商往返（仅节点内可比） */
  order_to_fill_ms: number | null
  error: string | null
}

/** strategy 链路的主任务摘要 */
export interface SignalDetailGroupTask {
  task_id: number
  group_id: string
  group_name: string | null
  strategy_name: string | null
  status: string
  skip_code: string | null
  skip_label: string | null
  skip_reason: string | null
  node_count: number
  total_orders: number
  total_volume: number
  /** 口径：group_signal_task.realized_profit，与成交侧净盈亏不可加总 */
  realized_profit: number
  opened_at: number | null
  finished_at: number | null
}

/** 单条信号的完整明细（含原始 Webhook 载荷） */
export interface SignalCenterDetail {
  signal_id: string
  received_at: number | null
  source_ip: string | null
  raw_payload: string | null
  action: string | null
  symbol: string | null
  volume: number | null
  sl: number | null
  tp: number | null
  comment: string | null
  parsed_ok: boolean
  dispatch_mode: string | null
  status: string
  source: string
  model: string
  reject_code: string | null
  reject_label: string | null
  dispatches: SignalDetailDispatch[]
  group_tasks: SignalDetailGroupTask[]
}

/** 一个节点的命中统计 */
export interface SignalNodeHit {
  node_id: string
  node_name: string
  signal_count: number
  dispatch_count: number
  done: number
  skipped: number
  failed: number
  pending: number
  success_rate: number
  /** 端到端时延分位（服务端时钟，跨节点可比） */
  latency_p50_ms: number | null
  latency_p90_ms: number | null
  top_skip_code: string | null
  top_skip_label: string | null
  /** 节点内两段耗时：只在同一节点内部可比，不可跨节点比较 */
  queued_p50_ms: number | null
  queued_p90_ms: number | null
  fill_p50_ms: number | null
  fill_p90_ms: number | null
}

export interface SignalCenterNodes {
  items: SignalNodeHit[]
}

export interface SignalLatencyBucket {
  p50: number | null
  p90: number | null
  samples: number
  /** server_clock（跨节点可比）/ node_local（仅节点内可比） */
  scope: string
  note?: string | null
}

export interface SignalLatencyEndToEnd extends SignalLatencyBucket {
  p99: number | null
}

export interface SignalNodeLatencyRow {
  node_id: string
  queued_p50: number | null
  queued_p90: number | null
  fill_p50: number | null
  fill_p90: number | null
}

export interface SignalSlowNode {
  node_id: string
  p50: number | null
  p90: number | null
  samples: number
}

export interface SignalDailyLatencyPoint {
  date: string
  ts: number
  p50: number | null
  p90: number | null
  samples: number
}

export interface SignalCenterLatency {
  window: string
  end_to_end: SignalLatencyEndToEnd
  queued_ms: SignalLatencyBucket
  order_to_fill_ms: SignalLatencyBucket
  by_node: SignalNodeLatencyRow[]
  slow_nodes: SignalSlowNode[]
  daily: SignalDailyLatencyPoint[]
  note: string
}

/** 一个分组的策略任务汇总 */
export interface SignalStrategyTaskItem {
  group_id: string
  group_name: string
  tasks: number
  orders: number
  volume: number
  /**
   * 口径：`group_signal_task.realized_profit`（任务收口时节点上报的累计值）。
   * 与成交侧逐笔净盈亏（deal_stats）**不是同一口径**，两者不可加总。
   */
  realized_profit: number
  statuses: Record<string, number>
}

export interface SignalStrategyTaskTotals {
  tasks: number
  orders: number
  volume: number
  realized_profit: number
}

/** 主任务下的节点子任务 */
export interface SignalStrategyTaskDispatch {
  node_id: string
  status: string
  skip_code: string | null
  skip_label: string | null
  skip_reason: string | null
  decided_vol: number | null
  total_orders: number
  total_volume: number
  realized_profit: number
  finish_reason: string | null
  error: string | null
  queued_ms: number | null
  order_to_fill_ms: number | null
  dispatched_at: number | null
  finished_at: number | null
}

/** 一个策略主任务（含子任务明细） */
export interface SignalStrategyTaskDetail {
  task_id: number
  signal_id: string
  group_id: string
  group_name: string
  strategy_name: string | null
  symbol: string | null
  action: string | null
  volume: number | null
  status: string
  skip_code: string | null
  skip_label: string | null
  skip_reason: string | null
  node_count: number
  total_orders: number
  total_volume: number
  /** 口径：group_signal_task.realized_profit，与成交侧净盈亏不可加总 */
  realized_profit: number
  created_at: number | null
  opened_at: number | null
  finished_at: number | null
  dispatches: SignalStrategyTaskDispatch[]
}

export interface SignalCenterTasks {
  items: SignalStrategyTaskItem[]
  totals: SignalStrategyTaskTotals
  /** 主任务列表（含子任务），用于从汇总下钻到具体任务 */
  tasks: SignalStrategyTaskDetail[]
  /** 明确标注这批盈亏的口径来源 */
  profit_scope: string
}

/** 信号中心的统一筛选参数（所有接口共用同一套语义） */
export interface SignalCenterQuery {
  window?: string
  source?: string | null
  model?: string | null
  symbol?: string | null
  action?: string | null
  status?: string | null
  node_id?: string | null
  group_id?: string | null
  keyword?: string | null
  /** 信号级周期（M15 / H1 / …） */
  timeframe?: string | null
  /** 首仓信号类型（ob / fvg / …） */
  signal_type?: string | null
  /** 路由状态（auto / dropped；pending / routed 已下线） */
  route_state?: string | null
  /** 多空（buy / sell） */
  direction?: string | null
}

/**
 * 一个绩效聚合桶（按周期 / 按信号类型 / 按入场原因）。
 *
 * **信号级与持仓级是两套分母，不可混用**：
 * - 信号级：分母 = 已收口且有成交的信号数；该信号全部持仓净盈亏合计 > 0 即赢；
 * - 持仓级：分母 = 已收口的持仓数；单个持仓净盈亏 > 0 即赢。
 * 进行中的信号 / 持仓**不进分母**（单列在 signals_running / running_profit）。
 */
export interface SignalPerfBucket {
  key: string
  label: string
  signals_total: number
  signals_closed: number
  signals_win: number
  signals_running: number
  signals_no_trade: number
  signal_win_rate: number
  signal_profit: number
  avg_signal_profit: number
  /** 进行中浮盈（单列，不进胜率分母） */
  running_profit: number
  positions_total: number
  positions_closed: number
  positions_win: number
  position_win_rate: number
  position_profit: number
  avg_position_profit: number
  running_position_profit: number
  volume: number
  orders: number
}

/** 一条入场明细（首仓 / 某一档加仓） */
export interface SignalEntryLeg {
  signal_id: string
  task_id: number | null
  node_id: string | null
  symbol: string | null
  action: string | null
  seq: number
  reason: string
  reason_label: string
  rule_type: number | null
  level_index: number | null
  /** 入场级周期；点数 / 指定价加仓恒为 null（不依赖周期） */
  timeframe: string | null
  timeframe_label: string
  volume: number | null
  price: number | null
  realized_profit: number | null
  closed: boolean
}

export interface SignalCenterPerformance {
  window: string
  from_ts: number | null
  totals: SignalPerfBucket
  by_timeframe: SignalPerfBucket[]
  by_signal_type: SignalPerfBucket[]
  by_entry_reason: SignalPerfBucket[]
  legs: SignalEntryLeg[]
  updated_at: number
  /** 口径说明，前端需原样展示 */
  scope: string
}

/** 质量分先验表的一行（按「信号类型 × 周期」） */
export interface SignalQualityBucket {
  key: string
  signal_type: string | null
  timeframe: string | null
  label: string
  n: number
  wins: number
  win_rate: number
  score: number
  avg_profit: number
  sample_level: SignalQualitySampleLevel
}

/** 质量分先验表 */
export interface SignalCenterQuality {
  window: string
  global: {
    n: number
    wins: number
    win_rate: number
    score: number
    avg_profit: number
    sample_level: SignalQualitySampleLevel
  }
  buckets: SignalQualityBucket[]
  updated_at: number
  /** 口径说明，前端需原样展示 */
  scope: string
}

// ───────────────────────────────────────────────────────────────────────────
// AI 信号管理中心（原型复刻）
// ───────────────────────────────────────────────────────────────────────────

/** 可靠性等级：绝对阈值（≥85 高 / 70-84 中等 / <70 低） */
export type SignalReliabilityLevel = 'high' | 'mid' | 'low' | 'none'

/** 信号明细的一行（也用于 TOP 5 列表） */
export interface AiSignalRow {
  signal_id: string
  received_at: number | null
  timeframe: string | null
  timeframe_label: string
  signal_type: string | null
  signal_type_label: string
  /** 业务分类（结构分析 / 突破信号 / …） */
  type_group: string
  /** 可读信号名（前端拼装） */
  name: string
  action: string | null
  action_label: string
  symbol: string | null
  quality: SignalQuality | null
  score: number | null
  level: SignalReliabilityLevel
  /** 决策指导：关注 / 观察 / 暂不参与 / 暂无历史 */
  advice: string
  /** 马丁止盈档位（null = 未止盈 / 持仓中） */
  tp_level: number | null
  tp_level_label: string | null
  /** tp / sl / running / none */
  tp_state: string
  tp_units: Array<{
    node_id: string | null
    tp_level: number | null
    tp_state: string
    tp_at: number | null
  }>
  /**
   * —— TOP 列表按「类型 × 周期」聚合后的桶信息 ——
   *
   * 质量分是**桶级**指标（同桶信号分数完全相同），TOP 列表按桶聚合，
   * 一行 = 一个桶，桶内最新一条作代表信号。
   */
  /** 桶主键（如 `fibo|M30`），与后端 `signal_quality.bucket_key` 同源 */
  bucket_key: string
  /** 桶标签（如「斐波那契 Fibo · 30 分钟」） */
  bucket_label: string
  /** 该桶在窗口内的信号条数 */
  bucket_count: number
}

/** 四个指标卡 */
export interface AiKpi {
  /** 今日触发信号（UTC+8 自然日） */
  today_signals: number
  /** 覆盖周期：只给个数，不写分母 */
  timeframes_covered: number
  /** 高可靠信号：等级为「高」的信号条数 */
  high_reliability: number
  /** 平均信号质量 */
  avg_quality: number
  signals_total: number
  signals_scored: number
}

/** 可靠性等级分布的一档 */
export interface AiReliabilityItem {
  level: SignalReliabilityLevel
  label: string
  count: number
  pct: number
  advice: string
}

/** 质量分区间分布的一档 */
export interface AiScoreBucket {
  key: string
  label: string
  count: number
  pct: number
}

/** 信号类型质量对比的一栏 */
export interface AiTypeQualityItem {
  key: string
  label: string
  count: number
  avg_score: number
  high_count: number
  level: SignalReliabilityLevel
  advice: string
  best_signal: AiSignalRow | null
  /** 该分类下的类型码（联动筛选用） */
  types: string[]
}

/** 周期质量总览的一张卡 */
export interface AiTimeframeQualityItem {
  key: string
  label: string
  count: number
  avg_score: number
  high_count: number
  level: SignalReliabilityLevel
  advice: string
  best_signal: AiSignalRow | null
}

/** AI 信号管理中心上半屏 */
export interface AiSignalOverview {
  window: string
  from_ts: number | null
  kpi: AiKpi
  reliability: AiReliabilityItem[]
  score_buckets: AiScoreBucket[]
  by_type: AiTypeQualityItem[]
  by_timeframe: AiTimeframeQualityItem[]
  top_signals: AiSignalRow[]
  updated_at: number
  /** 口径说明，前端需原样展示 */
  scope: string
}

/** 一个止盈档位 */
export interface AiTpBucket {
  level: number
  label: string
  count: number
  pct: number
}

/**
 * 一个节点的止盈档位分布。
 *
 * **接口保留、界面不再展示** —— 统计口径仍是「按节点分开算」，
 * 但前端只画一条合并后的分布条（`overall`）。
 * 保留这个字段是为了将来要看「哪个账户马丁加得深」时不用改后端。
 */
export interface AiTpNodeItem {
  node_id: string
  node_name: string
  units: number
  buckets: AiTpBucket[]
}

/** 马丁止盈分布 */
export interface AiTpDistribution {
  window: string
  /** 窗口内信号总数 */
  total_signals: number
  /** 已止盈的统计单元数（分布分母） */
  closed_tp_units: number
  /** 各账户的分开统计（界面不展示，见 AiTpNodeItem 注释） */
  by_node: AiTpNodeItem[]
  /** 各账户汇总后的分布（界面展示这一条） */
  overall: {
    units: number
    buckets: AiTpBucket[]
  }
  /** tp / sl / running / none 的单元数 */
  states: Record<string, number>
  /** 每个档位的重点信号 TOP 5（按质量分降序），键是档位号 */
  top_by_level: Record<string, AiSignalRow[]>
  updated_at: number
  scope: string
}

/** 信号明细表（页码分页） */
export interface AiSignalList {
  window: string
  total: number
  total_signals: number
  page: number
  pages: number
  page_size: number
  items: AiSignalRow[]
  updated_at: number
  scope: string
}

/**
 * 自动路由规则的过滤条件取值。
 *
 * `signal_types` 为**类型码**（ob / fvg / pdz / fibo / …）。
 * 后端在匹配时仍兼容**业务分类**（结构分析 / 突破信号 / …），
 * 会展开成它包含的类型码集合（见 `signal_meta.types_in_group`），
 * 但前端已不再提供分类选项。
 */
export type SignalRouteRuleType = string

/**
 * 周期 → 类型 **白名单映射**（新形态）。
 *
 * - key：周期码（M1 / M5 / H1 / …）
 * - value：该周期允许的类型码数组
 *
 * **两种「没有类型限制」的区别是白名单的核心**：
 * - map 里**没有**某个周期 → 该周期**不收**
 * - map 里**有**某个周期但值是 `[]` → 该周期**不限类型**（收该周期全部类型）
 *
 * map 为空对象时走旧的扁平条件（`signal_types` / `timeframes`）。
 */
export type SignalRouteRuleTypeMap = Record<string, SignalRouteRuleType[]>

/** 自动路由规则的命中统计 */
export interface SignalRouteRuleHit {
  count: number
  last_hit_ts: number | null
  last_signal_id: string
}

/** 自动路由规则：一条规则 = 一组过滤条件 → 一组目标分组 */
export interface SignalRouteRule {
  rule_id: string
  name: string
  enabled: boolean
  /** 信号类型条件；空数组 = 不限制（所有类型都收） */
  signal_types: SignalRouteRuleType[]
  /** 周期条件（M15 / H1 / …）；空数组 = 不限制 */
  timeframes: string[]
  /** 周期 → 类型白名单映射；空对象 = 走上面的扁平条件 */
  type_by_timeframe?: SignalRouteRuleTypeMap
  /** 方向条件（BUY / SELL）；空数组 = 不限制 */
  directions: string[]
  /** 目标分组（必填） */
  group_ids: string[]
  /** 参数覆盖：当前未启用，仅结构预留 */
  volume?: number | null
  sl?: number | null
  tp?: number | null
  /** 优先级：数值小的先挑走分组（命中即占位） */
  priority: number
  owner_user_id?: number | null
  created_at?: number | null
  updated_at?: number | null
  hit: SignalRouteRuleHit
}

/** 自动路由规则的入参 */
export interface SignalRouteRuleInput {
  name: string
  enabled?: boolean
  signal_types?: SignalRouteRuleType[]
  timeframes?: string[]
  type_by_timeframe?: SignalRouteRuleTypeMap
  directions?: string[]
  group_ids: string[]
  priority?: number
}

export interface AuditRecord {
  id: number
  ts: number | null
  operator: string
  action: string
  target: string | null
  params: Record<string, unknown> | null
  result: string
  ip: string | null
  category: string | null
  before: unknown
  after: unknown
}

export interface PaginatedAudits {
  items: AuditRecord[]
  total: number
  page: number
  page_size: number
}

export interface NodeFeedItem {
  signal_id: string
  ts: number
  symbol?: string
  action?: string
  status: string
  volume?: number | null
  sl?: number | null
  tp?: number | null
  price?: number | null
  raw_payload?: string | null
  order?: number | null
  error?: string
  reason?: string
  detail?: string
}

// ----------------------------- 客户端版本管理 -----------------------------

/** 客户端安装包版本条目 */
export interface ClientVersionOut {
  version: string
  filename: string
  size: number
  sha256: string
  notes: string | null
  uploaded_by: string
  created_at: number
  /** 是否为当前发布版本 */
  is_current: boolean
  /** 已上报运行该版本的节点数 */
  node_count: number
}

/** 当前发布指针；previous 是服务端回滚的落点 */
export interface ClientReleaseOut {
  version: string
  previous: string
  updated_at: number
}

/** 已下发的强制更新令；user_ids 为空表示全部已登录控制端 */
export interface ClientForceOut {
  id: string
  version: string
  user_ids: number[]
  created_at: number
  created_by: string
}

export interface ClientVersionListOut {
  items: ClientVersionOut[]
  release: ClientReleaseOut
  /** 未上报版本的节点数（旧客户端或从未上线） */
  unknown_node_count: number
  force?: ClientForceOut | null
}

// ----------------------------- 用户与权限 -----------------------------

export interface RoleRef {
  id: number
  code: string
  name: string
  enabled: boolean
}

/** 当前登录用户：menus 驱动导航与路由守卫，is_admin 控制管理员操作是否显示 */
export interface MeInfo {
  user_id: number
  username: string
  display_name: string | null
  is_admin: boolean
  roles: RoleRef[]
  menus: string[]
  /** 角色能力列表，如 ai_strategy；管理员固定全部能力 */
  capabilities: string[]
  /**
   * 我自己的两个「暂停接单」开关（两个市场各自独立）。
   *
   * 暂停后不接收新跟单，已有关系与在跑任务不动。
   * 带单暂停仍只发主节点；AI 暂停拦截分组所有节点的新开仓。
   */
  follow_paused?: boolean
  ai_follow_paused?: boolean
  // —— 个人中心自助维护字段 ——
  /** 联系邮箱，不参与登录，允许重复 */
  email?: string | null
  /** 带单员展示名；为空时回退显示 display_name */
  leader_name?: string | null
  /** 带单员介绍；目前只在个人中心自己可见 */
  leader_intro?: string | null
  /** 绑定的手机号（脱敏 138****8000）；未绑定为 null */
  phone?: string | null
  /** 是否已通过短信验证 */
  phone_verified?: boolean
}

/** PATCH /api/me/profile 的请求体：字段级「传什么改什么」，传空串表示清空 */
export interface ProfileUpdate {
  display_name?: string
  email?: string
  leader_name?: string
  leader_intro?: string
}

/** 「我的」枢纽页模块卡片 */
export interface ProfileHubModule {
  code: string
  label: string
  description: string
  path: string
  icon: string
  accent: string
}

/** 菜单注册表条目；assignable=false 的只属于超级管理员 */
export interface MenuDef {
  code: string
  name: string
  path: string
  assignable: boolean
}

export interface RoleOut {
  id: number
  code: string
  name: string
  is_builtin: boolean
  enabled: boolean
  remark: string | null
  menus: string[]
  capabilities: string[]
  user_count: number
  created_at: number | null
}

export interface RoleCreatePayload {
  code: string
  name: string
  remark?: string | null
  enabled?: boolean
  menus: string[]
  capabilities: string[]
}

export interface RoleUpdatePayload {
  name?: string
  remark?: string | null
  enabled?: boolean
}

export interface UserOut {
  id: number
  username: string
  display_name: string | null
  is_active: boolean
  is_admin: boolean
  totp_enabled: boolean
  /** 绑定的手机号（脱敏：138****8000）；未绑定为 null */
  phone: string | null
  /** 是否已通过短信验证（管理员手工绑定时为 false） */
  phone_verified: boolean
  roles: RoleRef[]
  node_ids: string[]
  group_count: number
  strategy_count: number
  created_at: number | null
  /** 启用角色的能力码并集（如 ['follow_leader']）；管理员固定全部能力 */
  capabilities: string[]
}

export interface UserCreatePayload {
  username: string
  password: string
  display_name?: string | null
  is_active?: boolean
  role_ids?: number[]
}

export interface UserUpdatePayload {
  display_name?: string | null
  is_active?: boolean
  /** 绑定手机号（11 位）；传空串表示解绑；不传表示不改 */
  phone?: string | null
}

// ----------------------------- 手机号注册 / 验证码登录 -----------------------------

/**
 * 验证码用途：登录与注册**共用**同一种验证码（purpose=auth）。
 *
 * 用户从登录入口点「获取验证码」时还不知道自己有没有注册过 —— 如果分两种用途，
 * 未注册的用户就得收两次短信。校验通过后由服务端返回 next_action 决定走向。
 */
export type SmsPurpose = 'auth'

/** 校验通过后的下一步走向（服务端根据该号码是否已注册决定） */
export type SmsNextAction = 'login' | 'register' | 'pending_approval' | 'rejected'

/** GET /api/auth/sms/status：短信服务是否可用（前端据此隐藏验证码入口） */
export interface SmsStatus {
  enabled: boolean
  require_approval: boolean
  code_ttl_seconds: number
  send_interval_seconds: number
  /** 是否启用了阿里云验证码（人机验证） */
  captcha_enabled: boolean
  /** 阿里云验证码身份标（前端初始化 SDK 用） */
  captcha_prefix: string
  /** 阿里云验证码场景 ID；加密模式下服务端会刻意置空 */
  captcha_scene_id: string
  /** 是否处于加密模式（服务端配了 ekey） */
  captcha_encrypted: boolean
}

/** GET /api/auth/sms/captcha-scene：人机验证的场景凭据 */
export interface SmsCaptchaScene {
  /** 明文场景 ID（加密模式下可能为空） */
  scene_id: string
  /** 加密串（加密模式下的短效凭据；非加密模式为空串） */
  encrypted_scene_id: string
}

/** POST /api/auth/sms/send 的响应 */
export interface SmsSendResult {
  ok: boolean
  /** 验证码有效期（秒） */
  expire_in: number
  /** 重发冷却（秒） */
  cooldown: number
}

/** POST /api/auth/sms/verify 的响应 */
export interface SmsVerifyResult {
  /** 「手机号已验证」票据（登录与注册两个动作都可用） */
  ticket: string
  /** 下一步走向 */
  next_action: SmsNextAction
  /** 已注册时的用户名（pending_approval / rejected 分支才有） */
  username?: string | null
  /** 驳回原因（next_action === 'rejected' 时有值） */
  reject_reason?: string | null
}

/** POST /api/auth/register 的响应 */
export interface PhoneRegisterResult {
  ok: boolean
  /** true = 等待管理员审核（此时没有 token） */
  pending_approval: boolean
  user_id: number | null
  username: string | null
  token: string | null
  token_type: string | null
  requires_2fa: boolean
  /** 新建的 KYC 审核单 id（提交了实名材料时才有值） */
  review_id?: number | null
  /** true = 本次是「驳回后重新提交」而非首次注册 */
  resubmitted?: boolean
}

export interface PhoneRegisterPayload {
  phone: string
  ticket: string
  nickname?: string | null
  username?: string | null
  password?: string | null
  // —— 实名材料（姓名 / 邮箱，都可选）——
  real_name?: string | null
  email?: string | null
}

// ---------------------------------------------------------------------------
// 自助改绑手机号
// ---------------------------------------------------------------------------

/**
 * 改绑发码的目标号码：
 * - 'new' 码发到**新**号（验证新号所有权）
 * - 'old' 码发到**当前绑定的旧**号（验证本人身份的第二条路径）
 */
export type PhoneRebindTarget = 'new' | 'old'

/**
 * 改绑的「本人身份」验证方式（二选一）：
 * - 'password' 登录密码（开了 2FA 时还要 totp_code）
 * - 'old_code' 旧手机号收到的验证码（手机号注册且未设密码的用户走这条）
 */
export type PhoneRebindAuthMethod = 'password' | 'old_code'

/** POST /api/me/phone/verify-new 的响应 */
export interface PhoneRebindTicketResult {
  ok: boolean
  /** 「新号已验证」票据（绑定 uid + 新号，10 分钟有效） */
  ticket: string
  /** 票据有效期（秒） */
  expire_in: number
}

export interface PhoneRebindPayload {
  new_phone: string
  ticket: string
  auth_method: PhoneRebindAuthMethod
  password?: string
  totp_code?: string
  old_code?: string
}

/** POST /api/me/phone/rebind 的响应 */
export interface PhoneRebindResult {
  ok: boolean
  /** 改绑后的脱敏号码（展示用） */
  phone: string
}

// ---------------------------------------------------------------------------
// 注册用户 KYC 实名审核
// ---------------------------------------------------------------------------

export type UserReviewStatus = 'pending' | 'approved' | 'rejected'

/** 审核卡片里的「名下节点」条目 */
export interface ReviewNodeOut {
  node_id: string
  name: string
  status: 'online' | 'offline'
  balance: number
}

/** 审核页顶部统计块。始终是全局数，不受 status / keyword 筛选影响。 */
export interface UserReviewStats {
  total: number
  pending: number
  approved: number
  rejected: number
  node_total: number
  node_online: number
}

/** 一张审核单 + 该用户的最新状态 */
export interface UserReviewOut {
  id: number
  user_id: number
  username: string
  display_name: string | null
  account: string
  /** 脱敏 138****8000 */
  phone: string | null
  email: string | null
  real_name: string | null
  /** false = 用户未自填姓名，由管理员补录 */
  kyc_submitted: boolean
  status: UserReviewStatus
  register_time: number | null
  submit_time: number | null
  audit_time: number | null
  audited_by: string | null
  reject_reason: string | null
  nodes: ReviewNodeOut[]
}

export interface UserReviewList {
  stats: UserReviewStats
  items: UserReviewOut[]
}

/** 驳回原因预设文案 */
export const REJECT_REASONS: readonly string[] = [
  '姓名信息填写不完整，请补充后重新提交',
  '姓名与手机号实名认证信息不一致',
  '邮箱无效或无法接收通知，请更换',
  '注册信息存在明显异常，请补充说明',
]

/** 短信服务配置（管理员配置页；密钥永不回显） */
export interface SmsConfig {
  enabled: boolean
  provider: string
  endpoint: string
  sign_name: string
  template_code: string
  require_approval: boolean
  code_ttl_seconds: number
  send_interval_seconds: number
  daily_limit_per_phone: number
  hourly_limit_per_ip: number
  max_verify_attempts: number
  /** 全局每日发送上限（0 = 不限） */
  daily_limit_total: number
  /** 每 IP 每日发送上限（0 = 不限） */
  daily_limit_per_ip: number
  /** 是否启用阿里云验证码（人机验证） */
  captcha_enabled: boolean
  /** 阿里云验证码身份标 */
  captcha_prefix: string
  /** 阿里云验证码场景 ID */
  captcha_scene_id: string
  /** 阿里云验证码服务端 endpoint */
  captcha_endpoint: string
  /** 该号码 24h 内发送次数达到该值时要求人机验证（0 = 不触发） */
  captcha_phone_threshold: number
  /** 该 IP 1h 内发送次数达到该值时要求人机验证（0 = 不触发） */
  captcha_ip_threshold: number
  /** 新注册账号（24h 内）发码是否要求人机验证 */
  captcha_new_account: boolean
  /** 今日已发送条数（只读） */
  today_sent: number
  /** AccessKey 是否已注入 env（只回显有没有，不回显内容） */
  credentials_present: boolean
}

export interface UserNodesResult {
  node_ids: string[]
  added: string[]
  removed: string[]
  removed_memberships: NodeMembershipConflict[]
}

/** 节点分配时仍在分组中的成员关系（确认后会被移出分组） */
export interface NodeMembershipConflict {
  group_id: string
  group_name: string | null
  node_id: string
  node_name: string | null
}

/** 节点分配 409 的两类原因：有进行中的策略任务 / 需确认移出分组 */
export type NodeAssignConflict =
  | {
      reason: 'active_tasks'
      message: string
      nodes: { node_id: string; name: string | null; tasks: number }[]
    }
  | { reason: 'confirm_required'; message: string; memberships: NodeMembershipConflict[] }

// ── 带单（follow）───────────────────────────────────────────────
/** 节点精简信息（带单员摘要 / 我的可跟单节点共用） */
export interface FollowNodeBrief {
  node_id: string
  name: string | null
  mt5_login: number | null
  status: string | null
  enabled: boolean
  is_primary?: boolean
  /** 建节点时间（Unix 秒）；详情页算「已运行 N 天」用 */
  created_at?: number
  /** 主节点 / 机器人在场时附带；不带则表示未接入或离线聚合展示 */
  online?: boolean
  balance?: number | null
  owner_name?: string
  selectable?: boolean
  unselectable_reason?: string | null
}

/** 带单员摘要：他的主节点就是带单源 */
export interface FollowLeaderSummary {
  leader_user_id: number
  username: string
  display_name: string | null
  /** 带单广场卡片上的介绍；空则前端显示统一说明 */
  intro?: string | null
  primary_node: FollowNodeBrief | null
  /** 可跟单分组数（启用 + 含其主节点） */
  followable_group_count: number
  /** 全局：他的分组被多少个节点跟随 */
  follower_node_count: number
  /** 我已跟其中几个分组（**只算带单市场** tpl_2 / tpl_3，不含 AI 市场） */
  my_follow_group_count: number
  /** 我用了几个节点跟（**只算带单市场** tpl_2 / tpl_3，不含 AI 市场） */
  my_follow_node_count: number
  /** 带单员是否仍持有 follow_leader 能力；false 时已下架但仍可移出 */
  marketable: boolean
  /**
   * 绩效（由历史成交聚合，与订单历史页同一套口径）。
   *
   * `data_available=false` 表示该带单员**暂无成交数据**（节点未上线 / 同步未开），
   * 前端要显示「暂无数据」而不是 0 —— 0 和「没数据」是两回事。
   */
  performance: DealSummary
  /** 当前统计窗口（7d / 30d / 90d / all） */
  perf_window: string
  /** 跟单人数（来自跟单关系表，非订单数据） */
  follower_count: number
  /** 聚合缓存是否命中（false = 暂无绩效数据） */
  perf_available: boolean
  /**
   * 是否已暂停【带单】市场对外接单（趋势 / 网格分组）。
   *
   * 暂停 = 新客户无法加入 + 新信号只发主节点；已有跟单关系与在跑任务不动。
   * 只影响带单市场，AI 市场有独立的 `ai_follow_paused`。
   */
  follow_paused?: boolean
}

export interface FollowLeaderVisibility {
  leader_user_id: number
  username: string
  display_name?: string | null
  visible: boolean
}

export interface FollowLeaderListResponse {
  leaders: FollowLeaderSummary[]
  my_leader: FollowLeaderSummary | null
  visibility_candidates: FollowLeaderVisibility[]
}

export interface FollowGroupDetail {
  group_id: string
  name: string | null
  /** 交易品种（XAUUSD 等），来自策略快照；未绑定策略时为 null */
  symbol?: string | null
  strategy_name?: string | null
  strategy_template?: string | null
  dispatch_mode: string
  signal_concurrent_enabled: boolean
  trend_risk_enabled: boolean
  enabled: boolean
  member_count: number
  follower_count: number
  online_count: number
  active_task_count: number
  signal_count: number
  my_follow_node_ids: string[]
  selectable: boolean
  unselectable_reason: string | null
}

export interface FollowDailyProfitPoint {
  /** 后端按 UTC+8 自然日分好，直接显示（前端不再本地换算） */
  date: string
  /** 该日 00:00 (UTC+8) 的 Unix 秒 */
  ts: number
  /** 当日已实现净盈亏（美元） */
  profit: number
  /** 当日出场成交笔数 */
  deals: number
}

export interface FollowDetailResponse {
  leader: FollowLeaderSummary
  groups: FollowGroupDetail[]
  /** 不在普通跟单市场内的分组（AI 加仓策略等）：仅提示，不可选 */
  hidden_groups?: FollowGroupDetail[]
  /** 本人已开通的可申请节点，包含主节点。 */
  my_nodes: FollowNodeBrief[]
  /** 近 7 日每日收益（柱状图数据源）；固定 7 日，不随页面统计窗口变化 */
  daily_profit?: FollowDailyProfitPoint[]
}

export interface FollowExit {
  node_id: string
  deal_id: number
  symbol: string
  direction: string
  volume: number
  price: number
  closed_at: number
  profit: number
  status: string
}

export interface FollowMyGroup {
  mode?: string | null
  magics?: Record<string, number[]>
  history?: FollowExit[]
  last_sync?: number | null
  group_id: string
  group_name: string | null
  symbol: string | null
  strategy_name: string | null
  /** 分组绑定的策略模版（tpl_1 / tpl_2 / tpl_3）；未绑策略或策略已删为 null */
  strategy_template?: string | null
  /**
   * 该分组属于哪个跟单市场：`follow`（带单）/ `ai`（AI 交易）/ `unknown`。
   * `ai` 的跟单归【AI 交易】页管，【带单】列表里不展示。
   */
  market?: string
  /** 带单员暂停带单（关系仍有效，只是不再收新信号）—— 与「已失效」区分 */
  paused?: boolean
  marketable: boolean
  unmarketable_reason: string | null
  active_task_count: number
  my_nodes: (FollowNodeBrief & {
    joined_at: number | null
    follow_state?: string
    leader_paused?: boolean
    leverage?: number | null
    balance?: number | null
    server?: string | null
    server_time_offset?: number | null
    positions?: Position[]
  })[]
}

export interface FollowMyLeader {
  net_profit?: number | null
  leader: FollowLeaderSummary
  groups: FollowMyGroup[]
}

export interface FollowMeResponse {
  following: FollowMyLeader[]
  applications: FollowApplication[]
  summary: { following_count: number; follow_node_count: number; pending_node_count?: number; net_profit?: number | null; average_rate?: number | null; first_balance?: number | null }
}

export interface FollowApplication {
  request_id: number
  group_id: string
  node_id: string
  leader_user_id: number
  follower_user_id: number
  applicant_name: string
  leader_name: string
  name: string | null
  mt5_login: number | null
  is_primary: boolean
  group_name: string | null
  strategy_name: string | null
  symbol: string | null
  /** 申请快照里记录的策略模版（tpl_1 / tpl_2 / tpl_3）；用于区分市场 */
  template_id?: string | null
  status: 'pending' | 'approved' | 'rejected' | 'cancelled'
  source: 'join' | 'inherit' | 'legacy'
  reason: string | null
  created_at: number
  reviewed_at: number | null
  available: boolean
  marketable: boolean
  leader_paused: boolean
  follow_state: string | null
}

export interface FollowJoinPayload {
  leader_user_id: number
  group_ids: string[]
  node_ids: string[]
}

export interface FollowJoinResponse {
  joined: { group_id: string; group_name: string | null; node_ids: string[]; already_node_ids: string[] }[]
  pending: { request_id: number; group_id: string; node_id: string }[]
  skipped: { node_id: string; group_id?: string; reason: string }[]
  leader_primary_node_id: string | null
}

export interface FollowLeavePayload {
  leader_user_id: number
  group_ids: string[]
  node_ids: string[]
  close_tasks: boolean
}

export interface FollowLeaveResponse {
  removed: { group_id: string; node_ids: string[] }[]
  closing: { node_id: string; group_id: string; status: string; magic: number | null }[]
  forced: { node_id: string; group_id: string; status: string; magic: number | null }[]
  warning: string | null
  /** 跨市场跳过的分组（关系**未**被删除） */
  skipped: { group_id: string; group_name: string | null; reason: string }[]
}

/** 暂停 / 恢复带单（【带单】市场） */
export interface FollowPausePayload {
  leader_user_id: number
  paused: boolean
}

export interface FollowPauseResponse {
  leader_user_id: number
  follow_paused: boolean
  /** 暂停时刻（Unix 秒）；恢复后为 null */
  paused_at: number | null
}

/**
 * 自动自跟单对账结果。
 *
 * adopted = 本次新建立（或自动批准）的跟单关系；
 * skipped = 未建立的关系及原因（已跟随 / 已是自有成员 / 曾被人工移除 等）。
 */
export interface AutoReconcileResult {
  adopted: { group_id: string; node_id: string; request_id?: number; source: string }[]
  skipped: { group_id: string; node_id: string; reason: string }[]
  groups: number
  nodes: number
}

// ===========================================================================
// AI 交易（ai_follow）：跟随 AI 智能加仓策略的机器人
// ===========================================================================

/** 每个绑定 AI 策略的分组对应一条机器人记录。 */
export interface AiRobotSummary {
  leader_user_id: number
  group_id: string
  strategy_id: string | null
  username: string
  display_name: string | null
  description?: string | null
  primary_node: FollowNodeBrief | null
  /** 当前记录对应的 AI 分组数（每条为 1） */
  ai_group_count: number
  /** 当前分组绑定的策略名称；无策略时为 null */
  strategy_name: string | null
  symbol?: string | null
  started_at?: number | null
  /** 当前分组的策略名，保留数组格式 */
  strategy_names: string[]
  editable_strategy_id: string | null
  follower_node_count: number
  /** 我已跟其中几个分组（**只算 AI 市场** tpl_1，不含带单市场） */
  my_follow_group_count: number
  /** 我用了几个节点跟（**只算 AI 市场** tpl_1，不含带单市场） */
  my_follow_node_count: number
  /** 风险上限（取各分组最大值）—— 必须公开，跟单员不控手数 */
  max_allow_num: number | null
  total_lot_limit: number | null
  /** 该机器人是否仍开放 AI 跟单；false 时已下架 */
  marketable: boolean
  unmarketable_reason: string | null
  /**
   * 绩效（由**主节点**的成交聚合，与订单历史页同一套口径）。
   *
   * 广场绩效仅统计当前分组在主人主节点上的 AI 成交。
   *
   * `data_available=false` 表示**暂无成交数据**（节点未上线 / 同步未开），
   * 前端要显示「暂无数据」而不是 0。
   */
  performance: DealSummary
  /** 当前统计窗口（7d / 30d / 90d / all） */
  perf_window: string
  /** 跟单人数（AI 市场内跟了该机器人的去重节点数） */
  follower_count: number
  /**
   * 是否已暂停【AI 交易】市场对外接单（AI 智能加仓分组）。
   *
   * 暂停 = 新客户无法加入 + 分组所有节点不接收新开仓；已有关系与在跑任务不动。
   * 只影响 AI 市场，带单市场有独立的 `follow_paused`。
   */
  ai_follow_paused?: boolean
}

/** 机器人详情里的单个 AI 分组 */
export interface AiRobotGroupDetail {
  group_id: string
  name: string | null
  symbol: string | null
  strategy_id: string | null
  strategy_name: string | null
  strategy_template: string | null
  enabled: boolean
  member_count: number
  follower_count: number
  online_count: number
  active_task_count: number
  signal_count: number
  my_follow_node_ids: string[]
  selectable: boolean
  unselectable_reason: string | null
  // AI 特有的风险参数（必须公开，跟单员不控手数）
  risk_amount: number | null
  max_allow_num: number | null
  total_lot_limit: number | null
  lot_times: number | null
  point: number | null
  // AI 智能加仓策略不支持信号并发
  signal_concurrent_enabled: boolean
  concurrent_unavailable_reason: string | null
}

export interface AiRobotDetailResponse {
  robot: AiRobotSummary
  groups: AiRobotGroupDetail[]
  my_nodes: FollowNodeBrief[]
  /** 近 7 日每日收益（柱状图数据源）；固定 7 日，不随页面统计窗口变化 */
  daily_profit?: FollowDailyProfitPoint[]
}

export interface AiRobotListResponse {
  robots: AiRobotSummary[]
}

/** 我的 AI 跟单里一项（按分组维度） */
export interface AiMyGroup {
  group_id: string
  group_name: string | null
  symbol: string | null
  strategy_id: string | null
  /** 该分组绑定的策略名称（「我的跟单」按策略名展示机器人） */
  strategy_name: string | null
  /** 该分组绑定的策略模版（tpl_1 / tpl_2 / tpl_3）；未绑策略或策略已删为 null */
  strategy_template?: string | null
  /**
   * 该分组属于哪个跟单市场：`ai`（AI 交易）/ `follow`（带单）/ `unknown`。
   * `follow` 的分组归【带单】页管，【AI 交易】界面里不展示
   * （两个市场共用同一张跟单关系表，不隔离的话会串台）。
   */
  market?: string
  marketable: boolean
  unmarketable_reason: string | null
  active_task_count: number
  /** 批次已用 / 批次上限 —— AI 跟单员最需要盯的指标 */
  batch_used: number
  batch_limit: number
  my_nodes: (FollowNodeBrief & { joined_at: number | null; follow_state: AiFollowNodeState; leader_paused?: boolean; settings?: AiFollowSettings })[]
}

export interface AiMyRobot {
  review_status?: string | null
  is_owner: boolean
  robot: AiRobotSummary
  groups: AiMyGroup[]
  investment_amount: number | null
  total_profit: number | null
  monthly_profit_rate: number | null
}

export interface AiMeResponse {
  following: AiMyRobot[]
  summary: Record<string, number>
  applications: import('./aiChannel').AiApplication[]
}

export interface AiMyRobotDetailResponse extends AiMyRobot {
  metrics: {
    follow_node_count: number
    node_count: number
    snapshot_node_count: number
    floating_profit: number | null
    position_count: number | null
    volume: number | null
    profitable_node_count: number | null
    investment_amount: number | null
    profit_rate: number | null
  }
  performance: DealSummary
  daily_profit: FollowDailyProfitPoint[]
  started_at: number | null
  updated_at: number | null
  can_control: boolean
}

export type AiFollowNodeState = 'running' | 'paused' | 'stopped'

export interface AiFollowNode {
  review_status?: string | null
  node_id: string
  name: string | null
  mt5_login: number | null
  mt5_server: string | null
  symbols: string[]
  follow_state: AiFollowNodeState
  position_count: number | null
  volume: number | null
  floating_profit: number | null
  balance: number | null
  groups: { group_id: string; strategy_name: string | null; symbol: string | null; follow_state: AiFollowNodeState }[]
}

export interface AiFollowNodesResponse {
  nodes: AiFollowNode[]
  summary: {
    node_count: number
    active_node_count: number
    position_count: number | null
    volume: number | null
    floating_profit: number | null
    profitable_node_count: number | null
    investment_amount: number | null
  }
}

export interface AiJoinPayload {
  leader_user_id: number
  group_ids: string[]
  node_ids: string[]
  settings?: AiFollowSettings
}

export interface AiFollowSettings {
  risk_mode: 'leader' | 'custom'
  loss_ratio: number | null
  run_mode: 'loop' | 'single'
}

export interface AiJoinResponse {
  pending: { request_id: number; group_id: string; node_ids: string[] }[]
  joined: { group_id: string; group_name: string | null; node_ids: string[]; already_node_ids: string[] }[]
  skipped: { node_id: string; group_id?: string; reason: string }[]
  leader_primary_node_id: string | null
}

export interface AiLeavePayload {
  leader_user_id: number
  group_ids: string[]
  node_ids: string[]
  /** false = 在跑任务不停止，继续按策略运行至结束 */
  close_tasks: boolean
}

export interface AiLeaveResponse {
  removed: { group_id: string; node_ids: string[] }[]
  closing: { node_id: string; group_id: string; status: string; magic: number | null }[]
  forced: { node_id: string; group_id: string; status: string; magic: number | null }[]
  warning: string | null
  /** 跨市场跳过的分组（关系**未**被删除） */
  skipped: { group_id: string; group_name: string | null; reason: string }[]
}

/** 暂停 / 恢复 AI 跟单（【AI 交易】市场） */
export interface AiPausePayload {
  leader_user_id: number
  paused: boolean
}

export interface AiPauseResponse {
  leader_user_id: number
  ai_follow_paused: boolean
  /** 暂停时刻（Unix 秒）；恢复后为 null */
  paused_at: number | null
}
