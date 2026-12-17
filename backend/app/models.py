"""Pydantic 模型：API 入参/出参、领域对象、以及下发给节点的命令构造。"""
from __future__ import annotations

import time
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, PositiveInt
from .ai_follow_settings import FollowSettings
from .strategy_templates import StrategyOpeningMethod


# ----------------------------- 节点 -----------------------------
class NodeCreate(BaseModel):
    """创建节点的入参。"""
    admin_owner_id: Optional[int] = Field(default=None, gt=0)
    name: Optional[str] = None  # 留空则自动生成 "{序号}-{mt5_login}"（序号从 1 起按节点位置递增）
    mt5_login: int = Field(gt=0, description="绑定的 MT5 账户登录号（全局唯一）")
    filters: Optional[dict] = None  # 节点级按币种配置（分发参与、手数策略、轮询顺序）


class NodeUpdate(BaseModel):
    """更新节点的入参（全部可选，仅更新提供的字段；mt5_login 创建后不可改）。"""
    name: Optional[str] = None
    enabled: Optional[bool] = None
    filters: Optional[dict] = None
    # 账户级风控（浮盈亏比等）；结构见 risk_control.normalize_risk
    risk: Optional[dict] = None


class NodePrimaryUpdate(BaseModel):
    """设置 / 取消节点的主节点标记入参。"""
    is_primary: bool


class NodeOut(BaseModel):
    """节点对外展示对象（合并了在线状态与账户登录信息）。"""
    node_id: str
    name: str
    enabled: bool = True
    status: str = "offline"  # online / offline
    deletion_pending: bool = False
    filters: Optional[dict] = None
    risk: Optional[dict] = None
    mt5_login: Optional[int] = None
    mt5_server: Optional[str] = None
    # 节点鉴权首包上报的客户端版本；旧版本客户端不上报，为空即未知
    client_version: Optional[str] = None
    client_version_at: Optional[float] = None
    created_at: float = 0
    last_seen: Optional[float] = None
    # 数据归属：实际用户 ID，旧资产修复前可能为空
    owner_user_id: Optional[int] = None
    owner_username: Optional[str] = None
    # 归属用户最新 KYC 姓名。只在管理员查看节点时填写。
    owner_real_name: Optional[str] = None
    approval_status: str = "approved"
    requested_by_user_id: Optional[int] = None
    requested_by_username: Optional[str] = None
    admin_enable_requested: bool = False
    credential_generation: int = 0
    legacy_allowed: bool = True
    has_credential: bool = False
    # 主节点：每个实际所有者最多一个主节点。
    is_primary: bool = False


class NodeTokenInfo(BaseModel):
    """全局节点接入令牌（所有节点共享）。明文存储，便于管理员复制到各节点 .env。"""
    token: str
    updated_at: float = 0


class WebhookAuthInfo(BaseModel):
    """Webhook 共享 token（.env 的 AUTH_TOKEN），供管理员复制进 TradingView 请求体。"""
    enabled: bool
    token: str


class WebhookAuthUpdate(BaseModel):
    """配置页开关：开启后 /webhook 必须带 AUTH_TOKEN。"""
    enabled: bool


class FeatureSwitchInfo(BaseModel):
    """单个功能开关的当前状态（配置页展示用）。"""
    enabled: bool


class FeatureSwitchUpdate(BaseModel):
    """配置页开关：开关某个全局行为。"""
    enabled: bool


class ClientVersionOut(BaseModel):
    """客户端安装包版本条目。"""
    version: str
    filename: str
    size: int = 0
    sha256: str = ""
    notes: Optional[str] = None
    uploaded_by: str = ""
    created_at: float = 0
    is_current: bool = False       # 是否为当前发布版本
    node_count: int = 0            # 已上报运行该版本的节点数


class ClientReleaseOut(BaseModel):
    """当前发布指针；previous 是服务端回滚的落点。"""
    version: str = ""
    previous: str = ""
    updated_at: float = 0


class ClientForceOut(BaseModel):
    """当前有效的强制更新令；user_ids 为空表示全部已登录控制端。"""
    id: str = ""
    version: str = ""
    user_ids: list[int] = Field(default_factory=list)
    created_at: float = 0
    created_by: str = ""


class ClientVersionListOut(BaseModel):
    """版本清单 + 发布指针 + 节点版本分布。"""
    items: list[ClientVersionOut] = Field(default_factory=list)
    release: ClientReleaseOut = Field(default_factory=ClientReleaseOut)
    unknown_node_count: int = 0    # 未上报版本的节点数（旧客户端或从未上线）
    force: Optional[ClientForceOut] = None


class ClientReleasePayload(BaseModel):
    """发布某个版本；降级为高危动作，必须显式确认。"""
    confirm_downgrade: bool = False


class ClientForcePayload(BaseModel):
    """下发强制更新令。user_ids 为空表示全部已登录控制端。"""
    user_ids: list[int] = Field(default_factory=list)


class LotBatch(BaseModel):
    """批量设置节点手数策略。"""
    node_ids: list[str]
    lot_mode: str
    lot: Optional[float] = None


class NodeDispatchRecord(BaseModel):
    """单节点分发/成交明细（信号原始数据 + 本节点处理情况）。"""
    id: int                       # 分发明细行唯一 ID（同一 signal_id 可能有多条，用于前端行级展开）
    signal_id: str
    symbol: Optional[str] = None
    action: Optional[str] = None
    volume: Optional[float] = None
    sl: Optional[float] = None
    tp: Optional[float] = None
    comment: Optional[str] = None
    source_ip: Optional[str] = None
    parsed_ok: Optional[bool] = None
    dispatch_mode: Optional[str] = None
    signal_status: Optional[str] = None
    received_at: Optional[float] = None
    raw_payload: Optional[str] = None
    decided_vol: Optional[float] = None
    gate_result: Optional[str] = None
    skip_reason: Optional[str] = None
    status: str = "pending"
    retcode: Optional[int] = None
    order: Optional[int] = None
    deal: Optional[int] = None
    price: Optional[float] = None
    error: Optional[str] = None
    dispatched_at: Optional[float] = None
    finished_at: Optional[float] = None


class PaginatedNodeDispatches(BaseModel):
    """节点分发/成交明细分页结果。"""
    items: list[NodeDispatchRecord]
    total: int
    page: int
    page_size: int


class DealRecord(BaseModel):
    """单笔 MT5 成交明细。"""
    id: int
    node_id: str
    deal_id: int                        # MT5 成交票号（deal.ticket）
    order_id: Optional[int] = None
    position_id: Optional[int] = None
    symbol: Optional[str] = None
    direction: str = "BUY"              # 成交方（MT5 原始方向：平多单是 SELL）
    # 出场成交的方向色按「被平掉的那个持仓的方向」取。
    # 平多单在 MT5 里是 SELL，直接展示 direction 会让人误以为又开了空仓。
    position_direction: str = "BUY"
    entry_type: str = "IN"              # IN / OUT / INOUT / OUT_BY
    entry_label: str = "开仓"           # 开仓 / 平仓 / 双向 / 对冲平仓
    reason: int = 0                     # MT5 DEAL_REASON
    volume: float = 0.0
    price: float = 0.0
    profit: float = 0.0
    swap: float = 0.0
    commission: float = 0.0
    net_profit: float = 0.0
    magic: Optional[int] = None
    comment: Optional[str] = None
    source: str = "terminal"            # terminal / strategy / signal / manual
    source_label: str = "终端"
    signal_id: Optional[str] = None
    task_id: Optional[int] = None
    group_id: Optional[str] = None
    opening_method: Optional[StrategyOpeningMethod] = None
    deal_time: int = 0  # 原始 MT5 服务器钟面秒
    deal_time_utc: int = 0  # 真实 UTC Unix 秒


class DealSummary(BaseModel):
    """成交汇总（统计口径集中在 deal_stats，前端直接展示不要自己再算）。"""
    total_profit: float = 0.0
    profit_rate: float = 0.0
    win_rate: float = 0.0
    # 交易笔数 = 持仓数（position_id 聚合），不是成交笔数
    total_trades: int = 0
    win_trades: int = 0
    lose_trades: int = 0
    gross_volume: float = 0.0
    commission_total: float = 0.0
    swap_total: float = 0.0
    # 区间期初权益（收益率的分母）
    base_equity: float = 0.0
    # 期初权益拿不到时收益率为 0 且此标志为 False（前端应显示「暂无数据」）
    profit_rate_valid: bool = True
    # 节点未上报 / 无成交 / 同步未开 —— 与「有数据但全亏」区分开
    data_available: bool = False
    updated_at: Optional[int] = None


class PaginatedDeals(BaseModel):
    """成交明细分页结果（summary 与 items 同一 WHERE 条件）。"""
    items: list[DealRecord]
    total: int
    page: int
    page_size: int
    summary: DealSummary = Field(default_factory=DealSummary)


class LeaderPerformance(BaseModel):
    """带单员绩效（由成交聚合而来）。"""
    leader_user_id: int
    window: str = "30d"
    performance: DealSummary = Field(default_factory=DealSummary)
    follower_count: int = 0


class NodeDailyProfitPoint(BaseModel):
    """节点每日已实现净盈亏（柱状图数据源）。

    日期由后端按节点所在时区分好，前端只显示 `date` 字符串，不再本地换算
    （服务端与浏览器分属不同机器/时区，前端换算会整体错位一天）。
    """
    date: str                    # 'MM-DD'
    ts: float                    # 该日 00:00 的 Unix 秒
    profit: float = 0.0          # 当日已实现净盈亏
    deals: int = 0               # 当日出场成交笔数


class NodePerformanceResponse(BaseModel):
    """节点绩效（汇总 + 按日序列），节点详情页概览用。"""
    node_id: str
    window: str = "30d"          # 统计窗口：7d / 30d / 90d / all
    summary: DealSummary = Field(default_factory=DealSummary)
    daily: list[NodeDailyProfitPoint] = Field(default_factory=list)


class SignalEventDispatch(BaseModel):
    """单条 Webhook 信号在某节点上的处理明细。"""
    id: int
    node_id: str
    node_name: Optional[str] = None
    decided_vol: Optional[float] = None
    gate_result: str = "passed"
    skip_reason: Optional[str] = None
    status: str = "pending"
    retcode: Optional[int] = None
    order: Optional[int] = None
    deal: Optional[int] = None
    price: Optional[float] = None
    error: Optional[str] = None
    dispatched_at: Optional[float] = None
    finished_at: Optional[float] = None


class SignalEventRecord(BaseModel):
    """Webhook 信号事件（原始参数 + 各节点处理情况）。"""
    signal_id: str
    received_at: Optional[float] = None
    source_ip: Optional[str] = None
    raw_payload: Optional[str] = None
    action: Optional[str] = None
    symbol: Optional[str] = None
    volume: Optional[float] = None
    sl: Optional[float] = None
    tp: Optional[float] = None
    comment: Optional[str] = None
    parsed_ok: bool = False
    dispatch_mode: Optional[str] = None
    status: str = "pending"
    source: Optional[str] = None  # tradingview（外部 Webhook）/ manual（中控台手动触发）
    model: Optional[str] = None   # normal（按币种分发）/ strategy（按分组分发）
    dispatches: list[SignalEventDispatch] = Field(default_factory=list)


class PaginatedSignalEvents(BaseModel):
    """Webhook 信号事件分页结果。"""
    items: list[SignalEventRecord]
    total: int
    page: int
    page_size: int


# ----------------------------- 分组 -----------------------------
# Webhook 新增字段 model 的取值：normal（默认，按币种分发）/ strategy（按分组分发）
SIGNAL_MODEL_NORMAL = "normal"
SIGNAL_MODEL_STRATEGY = "strategy"
SIGNAL_MODELS = (SIGNAL_MODEL_NORMAL, SIGNAL_MODEL_STRATEGY)

# 分组分发模式（与中控台一致的两种模式，但作用于整个分组而非单个币种）
GROUP_DISPATCH_MODES = ("sync", "poll")


class GroupNodeRef(BaseModel):
    """分组内的成员节点（合并了在线状态，供分组列表展示）。"""
    node_id: str
    name: Optional[str] = None
    mt5_login: Optional[int] = None
    enabled: bool = True
    status: str = "offline"  # online / offline
    sort_order: int = 0
    # 该成员的挂单是否作为限价监听触发来源（默认关）
    limit_watch_report: bool = False


class GroupCreate(BaseModel):
    """创建分组的入参。"""
    name: str = Field(min_length=1, max_length=64)
    enabled: bool = True
    dispatch_mode: str = "sync"  # sync / poll
    # 信号并发：仅全员同步 + 绑定网格/趋势策略时可用；开启后同组同节点可同时处理多条开仓信号（默认开）
    signal_concurrent_enabled: bool = False
    # 趋势风控：开仓前按全局趋势参数对各节点算信号品种趋势（默认关）
    trend_risk_enabled: bool = False
    # 限价挂单监听：仅绑定趋势策略的分组可开（默认关）；关键字默认 limit，空串表示不按注释过滤
    limit_watch_enabled: bool = False
    limit_watch_keyword: Optional[str] = Field(default=None, max_length=32)
    # 是否开放【AI 交易】广场的跟单（默认关）；只对绑定 tpl_1 的分组有意义
    accept_ai_follow: bool = False
    # 终止连带：带单员在主节点上终止任务时，是否连带终止跟单节点的同任务（默认开）
    stop_cascade_enabled: bool = True
    # 信号来源模式：direct（TV / 手动信号直连触发，默认）/ auto（自动触发，
    # 但只接收命中自动路由规则的信号）。
    # auto 模式下该分组会被自动触发，但信号必须命中【信号中心】里配置的
    # 自动路由规则才会发到这个分组。
    # 遗留的 center（只接受信号中心下发）已下线：仍可在存量分组里读到，
    # 但**不可再写入**，且这类分组不接收任何信号（不会回落成 direct）。
    signal_source: str = "direct"
    remark: Optional[str] = None
    # 一对一绑定交易策略；空 / null = 不绑定
    strategy_id: Optional[str] = Field(default=None, max_length=32)
    node_ids: list[str] = Field(default_factory=list)
    # 这些成员打开「限价监听上报」；省略或未列入的成员为关闭。不在 node_ids 里的 id 忽略
    limit_watch_node_ids: Optional[list[str]] = None


class GroupUpdate(BaseModel):
    """更新分组的入参（全部可选，仅更新提供的字段）。"""
    name: Optional[str] = None
    enabled: Optional[bool] = None
    dispatch_mode: Optional[str] = None
    signal_concurrent_enabled: Optional[bool] = None
    trend_risk_enabled: Optional[bool] = None
    limit_watch_enabled: Optional[bool] = None
    limit_watch_keyword: Optional[str] = Field(default=None, max_length=32)
    # 是否开放【AI 交易】广场的跟单（默认关）；只对绑定 tpl_1 的分组有意义
    accept_ai_follow: Optional[bool] = None
    # 终止连带：带单员终止任务时是否连带终止跟单节点；省略则不改
    stop_cascade_enabled: Optional[bool] = None
    # 信号来源模式：direct / auto；省略则不改
    signal_source: Optional[str] = None
    remark: Optional[str] = None
    # 传入空字符串或 null 表示解除绑定；省略字段则不改
    strategy_id: Optional[str] = Field(default=None, max_length=32)
    node_ids: Optional[list[str]] = None  # 传入即整体替换成员列表
    # 传入即按该列表重算成员上报开关（仅对当前成员生效）。省略则：未改成员时保持原开关；
    # 替换成员时，留下的节点保留原开关，新节点默认关闭
    limit_watch_node_ids: Optional[list[str]] = None


class AdoptFollowersResponse(BaseModel):
    """分组 owner 认领跟单节点的结果（跨策略类型 / 品种继承）。

    adopted = 实际新写入的跟单关系；skipped = 因已存在 / 源信息缺失而未写入的条目。
    """
    adopted: list[dict] = Field(default_factory=list)
    skipped: list[dict] = Field(default_factory=list)
    # 参与扫描的来源分组数（不含目标分组自身）
    scanned_groups: int = 0


class LimitWatchLogRecord(BaseModel):
    """分组限价监听日志（落库 + 后台 WS 实时推送）。"""
    id: int
    ts: Optional[float] = None
    group_id: str
    group_name: Optional[str] = None
    node_id: str
    ticket: int = 0
    symbol: Optional[str] = None
    action: Optional[str] = None
    volume: Optional[float] = None
    price: Optional[float] = None
    sl: Optional[float] = None
    tp: Optional[float] = None
    comment: Optional[str] = None
    event: str
    message: str = ""
    detail: Optional[dict] = None


class PaginatedLimitWatchLogs(BaseModel):
    """分组限价监听日志分页。"""
    items: list[LimitWatchLogRecord]
    total: int
    page: int
    page_size: int


class GroupFollowerRef(BaseModel):
    """分组内的跟单节点（跟单员把自己的非主节点放进他人分组）。

    与 GroupNodeRef 严格分离：跟单节点对分组 owner 只读，不可排序 / 移出 /
    开限价监听（那都是 NodeGroupMember 的职责）。
    """
    node_id: str
    name: Optional[str] = None
    mt5_login: Optional[int] = None
    enabled: bool = True
    status: str = "offline"  # online / offline
    # 跟单员（节点所有者）—— 管理员需要知道是谁在跟
    follower_user_id: int
    follower_username: Optional[str] = None
    # 加入跟单的时间（epoch 秒）
    joined_at: Optional[float] = None


class GroupOut(BaseModel):
    """分组对外展示对象（含成员节点与信号计数）。"""
    group_id: str
    name: str
    enabled: bool = True
    dispatch_mode: str = "sync"
    signal_concurrent_enabled: bool = False
    trend_risk_enabled: bool = False
    limit_watch_enabled: bool = False
    # 空串 = 不按注释过滤；缺省展示仍是 limit
    limit_watch_keyword: str = "limit"
    # 是否开放【AI 交易】广场的跟单（只对绑定 tpl_1 的分组有意义）
    accept_ai_follow: bool = False
    # 终止连带：带单员在主节点终止任务时，是否连带终止跟单节点的同任务
    stop_cascade_enabled: bool = True
    # 信号来源模式：direct（默认，TV / 手动信号直连触发）/ auto（只接收命中
    # 自动路由规则的信号）。遗留的 center（只接受信号中心下发）已下线，
    # 存量分组仍会原样返回，由管理员显式改成 direct 或 auto。
    signal_source: str = "direct"
    strategy_id: Optional[str] = None
    strategy_name: Optional[str] = None
    remark: Optional[str] = None
    created_at: float = 0
    nodes: list[GroupNodeRef] = Field(default_factory=list)
    node_count: int = 0
    # 有效节点数（已启用 + 在线）= owner 成员与跟单节点的合并口径
    online_node_count: int = 0
    # 跟单节点（跟单员放进本分组的节点，只读；与上面的 nodes 互不重叠）
    followers: list[GroupFollowerRef] = Field(default_factory=list)
    follower_count: int = 0
    # 跟单节点中已启用且在线的数量
    online_follower_count: int = 0
    signal_count: int = 0        # 该分组已处理的信号主任务数
    active_task_count: int = 0   # 进行中主任务数（pending/dispatching/running）
    # 已开监听时附带最近若干条；未开启为空列表
    limit_watch_logs: list[LimitWatchLogRecord] = Field(default_factory=list)
    # 数据归属：实际用户 ID，旧资产修复前可能为空
    owner_user_id: Optional[int] = None
    owner_username: Optional[str] = None


class GroupTaskDispatchRecord(BaseModel):
    """节点信号任务：策略执行的实际单元，自持魔术号。"""
    id: int
    node_id: str
    symbol: Optional[str] = None
    node_name: Optional[str] = None
    decided_vol: Optional[float] = None
    status: str = "pending"
    skip_reason: Optional[str] = None
    retcode: Optional[int] = None
    order: Optional[int] = None
    deal: Optional[int] = None
    price: Optional[float] = None
    error: Optional[str] = None
    magic: Optional[int] = None
    # —— 策略托管运行期快照 ——
    position_count: int = 0
    # 未成交挂单笔数；限价开仓在成交前只有它
    pending_orders: int = 0
    add_count: int = 0
    total_orders: int = 0
    total_volume: float = 0.0
    realized_profit: float = 0.0
    finish_reason: Optional[str] = None
    # 这次终止是谁发起的：self / leader_cascade / account_close / leave_follow / close_signal
    stop_source: Optional[str] = None
    dispatched_at: Optional[float] = None
    opened_at: Optional[float] = None
    last_report_at: Optional[float] = None
    finished_at: Optional[float] = None
    # —— 时延埋点（观测用）——
    # sent_at：服务端发包时刻，跨节点唯一可比的时间轴
    sent_at: Optional[float] = None
    # queued_ms：节点内部排队耗时（单线程 MT5 队列抢占）
    queued_ms: Optional[float] = None
    # order_to_fill_ms：券商往返耗时
    order_to_fill_ms: Optional[float] = None


class GroupSignalTaskRecord(BaseModel):
    """分组信号主任务：分发记录（信号信息 + 下发数据 + 各节点子任务）。

    魔术号在子任务上（各节点独立），主任务本身不持有。
    """
    task_id: int
    signal_id: str
    group_id: str
    group_name: Optional[str] = None
    created_at: Optional[float] = None
    action: Optional[str] = None
    symbol: Optional[str] = None
    volume: Optional[float] = None
    sl: Optional[float] = None
    tp: Optional[float] = None
    comment: Optional[str] = None
    source_ip: Optional[str] = None
    raw_payload: Optional[str] = None
    strategy_id: Optional[str] = None
    strategy_name: Optional[str] = None
    dispatch_mode: str = "sync"
    payload: Optional[dict] = None
    node_ids: list[str] = Field(default_factory=list)
    node_count: int = 0
    status: str = "pending"
    skip_reason: Optional[str] = None
    # —— 策略托管汇总（各子任务累加）——
    total_orders: int = 0
    total_volume: float = 0.0
    realized_profit: float = 0.0
    opened_at: Optional[float] = None
    finished_at: Optional[float] = None
    dispatches: list[GroupTaskDispatchRecord] = Field(default_factory=list)


class PaginatedGroupSignals(BaseModel):
    """分组信号主任务分页结果。"""
    items: list[GroupSignalTaskRecord]
    total: int
    page: int
    page_size: int


class GroupTaskEventRecord(BaseModel):
    """节点策略子任务的执行事件（开仓 / 加仓 / 平仓等关联订单）。"""
    id: int
    task_id: int
    node_id: str
    magic: Optional[int] = None
    created_at: Optional[float] = None
    event_type: str
    symbol: Optional[str] = None
    action: Optional[str] = None
    volume: Optional[float] = None
    price: Optional[float] = None
    order_ticket: Optional[int] = None
    position_count: Optional[int] = None
    total_volume: Optional[float] = None
    profit: Optional[float] = None
    message: Optional[str] = None       # 开单原因（人读的一句话说明）
    detail: Optional[dict] = None       # 计算依据明细：偏离 / 阈值 / 手数公式等逐项参数


# ----------------------------- 策略管理 ----------------------------
class StrategyBatchLevel(BaseModel):
    """分批加仓档位：本规则第几次加仓区间内的间距 / 倍数。

    加仓间距由 calc_type 决定读哪个参数。点数 / 指定价 / ATR / 波幅换算成偏离点数；
    fvg / ob / pdz / fibo 只作标识，触发价来自 TradingView 推送。
    """
    pos_from: int = Field(default=1, ge=0)
    pos_to: int = Field(default=4, ge=0)
    calc_type: str = Field(
        default="point",
        description=(
            "间距计算方式：point=点数 / price=指定价位 / atr=ATR / range=K线波幅 / "
            "fvg / ob / pdz / fibo=TradingView 价位标识（仅逆势）"
        ),
    )
    point: float = Field(default=100, ge=0, description="calc_type=point 时的触发点数")
    price: float = Field(
        default=0.0, ge=0,
        description="calc_type=price 时的绝对价位；指定价档位下它就是这一档的入场价",
    )
    price_tp: float = Field(
        default=0.0, ge=0,
        description=(
            "指定价档位的止盈参考价（绝对价位）：**只用于反推这一档的手数**"
            "（按阶梯止盈第 1 档的目标金额）；这一档不单独止盈，"
            "成交后出场跟随大部队的阶梯止盈"
        ),
    )
    price_sl: float = Field(
        default=0.0, ge=0,
        description=(
            "指定价档位的自有止损（绝对价位），0=不设。成交后锁定不可改；"
            "与大部队的共同止损并存，离现价更近的那道生效"
        ),
    )
    timeframe: str = Field(
        default="M5",
        description="atr / range 的统计周期，或 fvg / ob / pdz / fibo 用来匹配推送的周期标识",
    )
    range_include_live: bool = Field(
        default=False,
        description=(
            "波幅间距是否纳入当前未收盘 K 线的实时高低差（仅逆势可用）。"
            "开启后急跌时自动把加仓限价推远，避免在下跌中位加仓"
        ),
    )
    range_live_cap: float = Field(
        default=1000.0, gt=0,
        description=(
            "纳入实时后的波幅上限倍数（基线 × 该值）。这是数据异常的安全网："
            "实时波幅超过这个倍数时判定为数据异常，直接忽略实时值退回基线"
        ),
    )
    range_live_refresh: int = Field(
        default=5, ge=1,
        description="重检间隔（秒）：刷新实时波幅的节奏，同时也是限价改价的最小间隔",
    )
    lot_times: float = Field(default=1.0, ge=0)
    extra_lot: float = Field(default=0.0, ge=0)


class SignalFloatPlRatio(BaseModel):
    """模版1 信号级浮盈亏比。次数耗尽是节点任务内存态，配置里不存 remaining_times。"""
    enabled: bool = False
    ratio: float = Field(default=-20.0, description="触发比例（%）；负=浮亏侧，正=浮盈侧")
    action: str = Field(default="close_all", description="触达后操作，目前仅清该信号全部")
    monitor_mode: str = Field(default="loop", description="loop=循环 / times=指定次数")
    max_times: int = Field(default=1, ge=1, description="指定次数模式下的次数上限")


class SignalLotPlTier(BaseModel):
    min_lot: float = Field(default=0.1, ge=0)
    pl_amount: float = Field(default=50.0, description="盈亏金额；负=亏损侧达阈值")


class SignalLotPlTiers(BaseModel):
    """模版1 信号级分档手数盈亏。"""
    enabled: bool = False
    batch_count: int = Field(default=2, ge=1, le=10)
    close_action: str = Field(default="all", description="all|buy|sell")
    tiers: list[SignalLotPlTier] = Field(
        default_factory=lambda: [
            SignalLotPlTier(min_lot=0.1, pl_amount=50.0),
            SignalLotPlTier(min_lot=0.5, pl_amount=100.0),
        ],
    )


class ManualScatterConfig(BaseModel):
    """模版1 手动分散仓：视觉上像分批最后一档，运行时与分批加仓隔离。"""
    enabled: bool = False
    entry_price: float = Field(
        default=0.0, ge=0,
        description="入场价；成交侧到价后市价开仓（BUY 卖价 / SELL 买价）",
    )
    take_profit: float = Field(default=0.0, ge=0, description="止盈价")
    stop_loss: float = Field(default=0.0, ge=0, description="止损价，0=不设")
    volume: float = Field(default=0.0, ge=0, description="手数；0 且未锁定时由节点按分档手数盈亏反推")
    volume_locked: bool = Field(default=False, description="用户手改手数后不再自动重算")
    close_all_on_tp: bool = Field(
        default=True,
        description="止盈联动清仓（默认开启）：该手动单被券商止盈平掉后，节点平掉该信号其余持仓并收口",
    )


class StrategyRule(BaseModel):
    """单条策略规则，字段按 type 分组使用。

    type=1 逆势加仓 / type=2 顺势加仓（模版1）：point ~ batch_levels、manual_scatter，以及
    策略共享的信号级盈亏控制 float_pl_ratio / lot_pl_tiers；
    type=3 以损定量趋势单（模版2）：risk_amount ~ breakeven_times；
    type=4 网格交易（模版3）：price_lower ~ assist_max_loss。

    保持单一扁平模型是为了让 API 契约、前端类型与 config_json 落库格式都不变；
    服务端 `strategy_templates.normalize_rule` 会按 type 只保留该类型的字段，
    因此传给别的 type 的字段不会被写进库。
    """
    type: int = Field(description="1=逆势加仓，2=顺势加仓，3=以损定量趋势单，4=网格交易")
    status: int = Field(description="0=关闭，1=启用")
    action: str = Field(default="all", description="监控方向 all|buy|sell")
    # --- type=1 / 2：加仓类 ---
    point: float = Field(default=100, ge=0)
    lot_times: float = Field(default=1.0, ge=0)
    extra_lot: float = Field(default=0.0, ge=0)
    max_allow_num: int = Field(default=5, ge=0)
    batch_enabled: bool = Field(default=False, description="是否启用分批加仓")
    batch_action: str = Field(default="all", description="分批监控方向 all|buy|sell")
    batch_count: int = Field(default=0, ge=0, description="分批批数")
    total_lot_limit: float = Field(
        default=0.0, ge=0,
        description="模版1=本规则最多加仓笔数（不含开仓）；模版3=总手数上限；0=不限制",
    )
    batch_levels: list[StrategyBatchLevel] = Field(default_factory=list)
    # 模版1 信号级盈亏控制（顺势/逆势写入相同值；其它 type 规范化时丢弃）
    float_pl_ratio: Optional[SignalFloatPlRatio] = None
    lot_pl_tiers: Optional[SignalLotPlTiers] = None
    # 模版1 手动分散仓（顺势 / 逆势各至多一条；不进 batch_levels）
    manual_scatter: Optional[ManualScatterConfig] = None
    # --- type=3：以损定量趋势单 ---
    risk_amount: float = Field(default=100.0, ge=0, description="风险金额（账户货币）")
    rr_ratio: float = Field(default=2.5, ge=0, description="盈亏比：止盈距离 = 止损距离 × 该值（挂在分散仓）")
    base_ratio: float = Field(default=30.0, ge=0, le=100, description="底仓占总手数的百分比；0=没有底仓，全部手数进分散仓")
    add_batches: int = Field(default=10, ge=0, le=50, description="分散仓单数，0=底仓即全仓")
    max_total_lot: float = Field(default=0.0, ge=0, description="总手数上限，0=只受单笔上限约束")
    breakeven_enabled: bool = Field(default=True, description="是否启用保本触发")
    breakeven_times: float = Field(
        default=2.0, ge=0, description="浮盈达到止损距离 × 该倍数时把止损移到保本",
    )
    breakeven_mode: str = Field(
        default="once",
        description="保本监控：once=按次（触发一次后停止）/ loop=循环（可持续监控）",
    )
    entry_mode: str = Field(
        default="market",
        description="开仓方式：market=市价打齐 / limit=在信号入场价挂限价等成交",
    )
    # --- type=4：网格交易 ---
    price_lower: float = Field(default=0.0, ge=0, description="网格区间下限")
    price_upper: float = Field(default=0.0, ge=0, description="网格区间上限")
    grid_count: int = Field(default=10, ge=2, le=200, description="网格数量（2-200）")
    grid_mode: str = Field(
        default="arithmetic", description="网格模式：arithmetic=等差 / geometric=等比",
    )
    grid_side: str = Field(
        default="long", description="网格方向：long=只做多 / short=只做空",
    )
    lot_per_grid: float = Field(default=0.01, ge=0, description="每格手数")
    trigger_price: float = Field(default=0.0, ge=0, description="触发价，0=立即启动")
    stop_lower: float = Field(
        default=0.0, ge=0,
        description="下沿终止价（须低于区间下限；多头为止损、空头为止盈），0=不设",
    )
    stop_upper: float = Field(
        default=0.0, ge=0,
        description="上沿终止价（须高于区间上限；多头为止盈、空头为止损），0=不设",
    )
    close_on_stop: bool = Field(default=True, description="终止时是否清仓")
    trailing_up: bool = Field(
        default=False,
        description="向上追踪：价格越过区间外沿时网格连同止损止盈整体平移一格",
    )
    trailing_max: int = Field(default=0, ge=0, description="最大平移格数，0=不限")
    # type=4 的配置期试算助手：只记录建议值是怎么算出来的，执行层不读
    assist_enabled: bool = Field(
        default=False, description="是否启用网格试算助手（仅配置期，默认关闭）",
    )
    assist_max_loss: float = Field(
        default=0.0, ge=0, description="试算用的最大可接受亏损（账户货币）",
    )


class StrategyTemplateOut(BaseModel):
    """策略模版（只读）。"""
    template_id: str
    name: str
    description: str = ""
    rules: list[StrategyRule] = Field(default_factory=list)


class StrategyCreate(BaseModel):
    """新建策略：选择模版 + 名称 + 绑定品种；可选覆盖模版默认规则。"""
    template_id: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=64)
    symbol: str = Field(min_length=1, max_length=32)
    enabled: bool = True
    remark: Optional[str] = None
    # 传入则用自定义规则覆盖模版默认值；不传则复制模版默认规则
    rules: Optional[list[StrategyRule]] = None


class StrategyUpdate(BaseModel):
    """更新策略（全部可选）。"""
    name: Optional[str] = None
    symbol: Optional[str] = None
    enabled: Optional[bool] = None
    remark: Optional[str] = None
    rules: Optional[list[StrategyRule]] = None


class StrategyOut(BaseModel):
    """策略对外展示对象。"""
    strategy_id: str
    name: str
    template_id: str
    template_name: str
    symbol: str
    enabled: bool = True
    rules: list[StrategyRule] = Field(default_factory=list)
    remark: Optional[str] = None
    created_at: float = 0
    # 配置版本：每次保存 +1，热推时随快照下发
    config_version: int = 0
    # 运行态提示：在跑任务数、各规则已开笔数、手动仓是否已开
    runtime_hints: Optional[dict] = None
    # 数据归属：实际用户 ID，旧资产修复前可能为空
    owner_user_id: Optional[int] = None
    owner_username: Optional[str] = None


class AuditRecord(BaseModel):
    """操作审计记录（含操作前后数据）。"""
    id: int
    ts: Optional[float] = None
    operator: str
    action: str
    target: Optional[str] = None
    params: Optional[dict] = None
    result: str = "ok"
    ip: Optional[str] = None
    category: Optional[str] = None  # console / node / system
    before: Optional[Any] = None
    after: Optional[Any] = None


class PaginatedAudits(BaseModel):
    """操作审计分页结果。"""
    items: list[AuditRecord]
    total: int
    page: int
    page_size: int


# --------------------------- 账户 ---------------------------
class Position(BaseModel):
    """单个持仓。"""
    ticket: int
    symbol: str
    type: str  # BUY / SELL
    volume: float
    price_open: float = 0
    price_current: float = 0
    sl: float = 0      # 止损价（0 表示未设置）
    tp: float = 0      # 止盈价（0 表示未设置）
    profit: float = 0
    magic: int = 0
    comment: str = ""
    time: float = 0


class QuoteInfo(BaseModel):
    """单个品种的实时报价。"""
    bid: float = 0       # 买价
    ask: float = 0       # 卖价
    mid: float = 0         # 中间价（供区间过滤）
    change: float = 0    # 日变化 %（MT5 SYMBOL_PRICE_CHANGE，相对昨收，与终端 Daily Change 一致）


class AccountSnapshot(BaseModel):
    """节点上报的账户快照。"""
    node_id: Optional[str] = None
    login: Optional[int] = None
    server: Optional[str] = None
    balance: float = 0
    equity: float = 0
    margin: float = 0
    free_margin: float = 0
    leverage: int = 0
    positions: list[Position] = Field(default_factory=list)
    prices: dict[str, float] = Field(default_factory=dict)  # 品种 -> 中间价（供区间过滤）
    quotes: dict[str, QuoteInfo] = Field(default_factory=dict)  # 品种 -> 完整报价
    updated_at: float = Field(default_factory=lambda: time.time())
    # 券商 MT5 服务器相对真实 UTC 的偏移（秒）。IC Markets 夏令时约为 +10800。
    server_time_offset: Optional[int] = None


# ---------------------------- 配置 ---------------------------
class IntervalRule(BaseModel):
    """单条价格区间规则：在 [low, high] 内允许哪些方向。"""
    low: float
    high: float
    allow: list[str] = Field(default_factory=list)  # BUY / SELL 的子集


class AiEntryRule(BaseModel):
    """AI 策略（tpl_1）的开仓准入：独立于普通区间过滤，只作用 AI 分组的首仓信号。"""
    enabled: bool = False  # 默认关闭 → 存量配置零行为变化
    allow_buy: bool = True
    allow_sell: bool = True
    default_action: str = "block"  # 不在任何区间时：block 拦截 / pass 放行
    intervals: list[IntervalRule] = Field(default_factory=list)


class SymbolFilter(BaseModel):
    """某品种的多区间过滤与分发配置（全局 filters 键值）。"""
    enabled: bool = True  # False：拒收该品种全部信号（含 Webhook CLOSE；手动平仓除外）
    allow_buy: bool = True
    allow_sell: bool = True
    dispatch_mode: str = "sync"  # sync / poll
    position_scope: str = "symbol"  # symbol / account
    default_action: str = "block"  # 不在任何区间时：block 拦截 / pass 放行
    lot_enabled: bool = False  # 是否启用该品种的全局手数
    lot: float = 0.01  # 该品种全局手数（lot_enabled 时生效）
    intervals: list[IntervalRule] = Field(default_factory=list)
    ai_entry: Optional[AiEntryRule] = None  # AI 开仓准入（缺失视为未启用）


class NodeSymbolDispatchRule(BaseModel):
    """节点 filters 中单个品种的配置。"""
    follow_sync: bool = True
    follow_poll: bool = True
    lot_mode: str = "fixed"  # global / fixed / signal
    lot: Optional[float] = 0.01
    poll_order: int = 0


# ------------------------- 平仓请求 -----------------------
class CloseRequest(BaseModel):
    """远程平仓请求。"""
    target: str = "all"  # all（全平）/ symbol（按品种）/ ticket（按订单）
    symbol: Optional[str] = None
    ticket: Optional[int] = None


class CloseBatchRequest(CloseRequest):
    """对指定节点批量平仓。"""
    node_ids: list[str] = Field(min_length=1)


# ------------------------- 删挂单请求 -----------------------
class CancelPendingRequest(BaseModel):
    """远程批量撤挂单请求（只撤未成交挂单，不动持仓）。"""
    # all（默认，撤光）/ manual（只撤手工单）/ strategy（只撤 magics 里的策略单）
    # strategy 且带 magics 时，只停这些魔术号的子任务，不影响同节点其它频道。
    scope: str = "all"
    magics: Optional[list[int]] = None


class CancelPendingTicketsRequest(BaseModel):
    """按订单号批量撤挂单（交易页「按张撤」用）。

    与 `CancelPendingRequest` 的区别：批量撤单按**魔术号**圈定范围，
    同一魔术号在别的品种上的单会被一起撤掉；而这里按订单号精确到张。
    """
    tickets: list[int] = Field(min_length=1, max_length=200)
    manual_only: bool = False


class CancelPendingTicketResult(BaseModel):
    """单张挂单撤销的结果。"""
    status: str = "ok"          # ok / error
    node_id: str
    ticket: int
    symbol: Optional[str] = None
    cancelled: bool = False
    error: Optional[str] = None


class FollowMagicChannel(BaseModel):
    """一个策略魔术号属于哪个频道，以及它的子任务是否还在跑。"""
    magic: int
    market: str
    template_id: str
    group_id: str
    dispatch_id: int
    active: bool


class FollowClosedPosition(BaseModel):
    """频道历史持仓：同一笔仓的开平仓成交收成一行。"""
    position_id: int
    symbol: str
    direction: str
    volume: float
    price_open: float
    price_close: float
    closed_at: int
    status: str
    status_label: str
    profit: float


class FollowChannelsOut(BaseModel):
    """节点主页频道数据。实时持仓不在这里，前端用账户快照按 magic 过滤。"""
    magics: list[FollowMagicChannel] = Field(default_factory=list)
    ai_history: list[FollowClosedPosition] = Field(default_factory=list)
    follow_history: list[FollowClosedPosition] = Field(default_factory=list)
    manual_history: list[FollowClosedPosition] = Field(default_factory=list)


class FollowChannelCloseRequest(BaseModel):
    """策略频道的 all 停策略。任务平仓及手工单批量平仓须指定确认过的持仓票号。"""
    group_id: Optional[str] = None
    market: str
    mode: str = "all"
    ticket: Optional[int] = None
    dispatch_id: Optional[int] = Field(default=None, gt=0)
    tickets: Optional[list[PositiveInt]] = None


class FollowChannelCloseResult(BaseModel):
    status: str
    node_id: str
    market: str
    mode: str
    closed: int = 0
    failed: list[int] = Field(default_factory=list)
    strategies: dict = Field(default_factory=dict)


# ----------------------- 中控台手动触发 -----------------------
class ManualSignalRequest(BaseModel):
    """后台手动触发的信号（复用 Webhook 分发流程）。

    volume 只有开仓（BUY / SELL）才必填，由接口层按 action 校验：CLOSE 是终止
    指令，手数没有意义。stop_loss / take_profit / entry_price / comment 对齐
    Webhook 的同名字段。

    type=smc-data 时不走开仓分发，改为推送 SMC 价位：此时 action 可空，
    用 tf + data，分组定向仍用 group_ids。

    **自动分组的手动触发**（tf / signal_type / auto_mock）：自动路由规则的匹配
    依赖信号级的周期与类型，而手动触发的信号体默认不带这两个维度 → 自动分组
    收不到信号。开启 auto_mock 时后端会按各分组命中的规则**推导**出维度，
    并把一次触发拆成若干条信号（每条只发给精确且互不重叠的分组集合）。
    tf / signal_type 可由调用方显式指定，覆盖推导结果。
    """
    trading_primary_id: Optional[str] = Field(default=None, min_length=1, max_length=32)
    symbol: str = Field(min_length=1)
    action: str = ""  # BUY / SELL / CLOSE；SMC 价位推送可空
    type: Optional[str] = None  # smc-data：TradingView 价位推送
    tf: Optional[str] = None
    data: list[dict] = Field(default_factory=list)
    volume: Optional[float] = Field(default=None, gt=0)
    model: Optional[str] = None  # normal（默认）/ strategy
    stop_loss: Optional[float] = Field(default=None, gt=0)
    take_profit: Optional[float] = Field(default=None, gt=0)
    # 限价开仓的挂单价，对应 Webhook 的 limit_price；只有配成限价的模版2 会用它
    entry_price: Optional[float] = Field(default=None, gt=0)
    comment: Optional[str] = Field(default=None, max_length=64)
    # 策略模版定向（仅 strategy 链路）：只发给绑定了这些模版的分组；空 = 不限制
    template_ids: list[str] = Field(default_factory=list)
    # 分组定向（仅 strategy 链路）：只发给 ID 在列表内的分组；空 = 不限制
    group_ids: list[str] = Field(default_factory=list)
    # 节点定向（仅 strategy 链路）：把信号限制到指定节点；空 = 不限制（按分组参与者全量）。
    # Webhook 同名字段 node_ids；用于 OrderDialog「带单」关闭时把信号只推到主节点。
    node_ids: list[str] = Field(default_factory=list)
    # 信号级信号类型（首仓入场原因，对应 Webhook 的 signal_type）。
    # 手动触发时留空 = 由后端按自动路由规则推导。
    signal_type: Optional[str] = Field(default=None, max_length=32)
    # 是否为「自动（按规则）」分组推导信号维度并拆分下发。默认开启；
    # 关闭后行为与历史一致（自动分组不接收手动信号）。
    auto_mock: bool = True


# 清空交易记录时前端/调用方必须原样提交的确认词
PURGE_TRADE_LOGS_CONFIRM = "清空交易记录"


class PurgeTradeLogsRequest(BaseModel):
    """清空全部交易日志/记录表；需提交确认词防止误触。"""
    confirm: str = Field(description=f"必须为「{PURGE_TRADE_LOGS_CONFIRM}」")


# ----------------------------- 交易页一键触发 -----------------------------
STRATEGY_TYPE_TREND_MARKET = "trend_market"
STRATEGY_TYPE_TREND_LIMIT = "trend_limit"
STRATEGY_TYPE_GRID = "grid"
TRADING_STRATEGY_TYPES = (
    STRATEGY_TYPE_TREND_MARKET,
    STRATEGY_TYPE_TREND_LIMIT,
    STRATEGY_TYPE_GRID,
)


class QuickTriggerRequest(BaseModel):
    """交易页一键触发：主节点 + 策略类型 + 开仓参数。"""
    node_id: str = Field(min_length=1, max_length=32)
    strategy_type: str = Field(description="trend_market / trend_limit / grid")
    symbol: str = Field(min_length=1, max_length=32)
    volume: float = Field(gt=0)
    sl: Optional[float] = Field(default=None, gt=0)
    tp: Optional[float] = Field(default=None, gt=0)
    # 限价开仓必填；其它模式忽略
    entry_price: Optional[float] = Field(default=None, gt=0)
    # 网格模式必填（all/buy/sell，默认 long=all=long）；
    # 趋势模式忽略（后端根据现价/SL 自动判断）
    direction: Optional[str] = Field(default=None)
    remark: Optional[str] = Field(default=None, max_length=64)
    # 网格参数
    price_lower: Optional[float] = Field(default=None, ge=0)
    price_upper: Optional[float] = Field(default=None, ge=0)
    grid_count: Optional[int] = Field(default=None, ge=2, le=200)
    grid_mode: Optional[str] = Field(default=None)
    grid_side: Optional[str] = Field(default=None)
    lot_per_grid: Optional[float] = Field(default=None, gt=0)
    trigger_price: Optional[float] = Field(default=None, ge=0)
    stop_loss: Optional[float] = Field(default=None, ge=0)
    stop_profit: Optional[float] = Field(default=None, ge=0)
    trailing_up: Optional[bool] = Field(default=None)
    assist_max_loss: Optional[float] = Field(default=None, ge=0)


class QuickTriggerResult(BaseModel):
    """一键触发结果。"""
    group_id: str
    strategy_id: str
    result: dict  # webhook.process_signal 的返回体


class PurgeTradeLogsResult(BaseModel):
    """清空交易记录的结果：各表删除行数与 Redis 运行态清理数。"""
    deleted: dict[str, int]
    redis_cleared: int
    total_deleted: int
    # 清空前已下发终止指令的策略子任务数，以及因节点离线未能下发的数量
    strategies_stopped: int = 0
    strategies_unreachable: int = 0


# ----------------------------- 鉴权 ----------------------------
class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    """修改当前登录用户的密码（需携带当前密码）。"""
    current_password: str
    new_password: str


class Login2FARequest(BaseModel):
    login_token: str
    totp_code: str

class TwoFACodeRequest(BaseModel):
    totp_code: str


class TwoFAPasswordRequest(BaseModel):
    password: str
    totp_code: Optional[str] = None


# ------------------------- 手机号注册 / 验证码登录 -------------------------
class PhoneSmsSendRequest(BaseModel):
    """发送验证码。

    purpose 目前只有 auth 一个取值（登录与注册共用同一种验证码）。
    captcha_verify_param 是阿里云验证码的回传参数，**仅在服务端返回 428
    （需要人机验证）时**才需要带上。
    """
    phone: str = Field(min_length=1, max_length=32)
    purpose: str = Field(default="auth", max_length=16)
    captcha_verify_param: Optional[str] = Field(default=None, max_length=4096)


class PhoneSmsVerifyRequest(BaseModel):
    """校验验证码；通过后返回 ticket 与 next_action。"""
    phone: str = Field(min_length=1, max_length=32)
    code: str = Field(min_length=1, max_length=16)
    purpose: str = Field(default="auth", max_length=16)


class PhoneRegisterRequest(BaseModel):
    """手机号注册。ticket 是 /api/auth/sms/verify 换来的「手机号已验证」票据。

    username / password 均可省略：省略 username 时自动生成 m{手机号}，
    省略 password 时生成随机强密码（该用户只能走验证码登录）。

    **实名材料**：只有「姓名」与「邮箱」两项，都可选。
    - 填了姓名 → 提交 KYC 审核单，等管理员审核通过才能登录；
    - 没填姓名 → 审核单仍会建（`kyc_submitted=False`），管理员可手工补录；
    - 邮箱只做格式校验，不填不报错。
    """
    phone: str = Field(min_length=1, max_length=32)
    ticket: str = Field(min_length=1)
    nickname: Optional[str] = Field(default=None, max_length=64)
    username: Optional[str] = Field(default=None, max_length=64)
    password: Optional[str] = Field(default=None, max_length=128)
    # —— 实名材料（可选）——
    real_name: Optional[str] = Field(default=None, max_length=64)
    email: Optional[str] = Field(default=None, max_length=128)


class PhoneRegisterResult(BaseModel):
    """注册结果。require_approval=true 时只返回 pending_approval，不签发 token。"""
    ok: bool = True
    pending_approval: bool = False
    user_id: Optional[int] = None
    username: Optional[str] = None
    token: Optional[str] = None
    token_type: Optional[str] = None
    requires_2fa: bool = False
    # 新建的 KYC 审核单 id（require_approval 且提交了实名材料时才有值）
    review_id: Optional[int] = None
    # 本次是「驳回后重新提交」（True）而非首次注册
    resubmitted: bool = False


class PhoneSmsLoginRequest(BaseModel):
    """验证码登录。

    code 与 ticket 二选一：
    - code：验证码明文，服务端自行校验
    - ticket：/sms/verify 已校验过的票据，服务端直接采信（省一次往返）
    """
    phone: str = Field(min_length=1, max_length=32)
    code: Optional[str] = Field(default=None, max_length=16)
    ticket: Optional[str] = Field(default=None, max_length=4096)


# ------------------------- 自助改绑手机号 -------------------------
class PhoneRebindSendRequest(BaseModel):
    """改绑：发送验证码。

    target 决定收码号码与验证码用途：
    - "new"：码发到**新**号（用途 rebind_new），验证新号所有权
    - "old"：码发到**当前绑定**的旧号（用途 rebind_old），验证本人身份

    phone 只在 target="new" 时必填；target="old" 时**由服务端取当前绑定号码**
    （前端拿到的 /api/me 里的号码是脱敏的，让前端回传完整旧号等于要求前端
    持有明文 —— 没必要，也不安全）。

    captcha_verify_param 与注册链路一致：仅在服务端返回 428 时才需要带上。
    """
    target: str = Field(default="new", max_length=8)
    phone: Optional[str] = Field(default=None, max_length=32)
    captcha_verify_param: Optional[str] = Field(default=None, max_length=4096)


class PhoneRebindVerifyRequest(BaseModel):
    """改绑：校验新号验证码 → 换发改绑票据。"""
    phone: str = Field(min_length=1, max_length=32)
    code: str = Field(min_length=1, max_length=16)


class PhoneRebindRequest(BaseModel):
    """改绑：最终提交。

    ticket 是 verify 阶段换来的「新号已验证」票据（绑定 uid + 新号）。

    auth_method 决定「本人身份」怎么确认（二选一）：
    - "password"：用登录密码；账号开了 2FA 时还需 totp_code
    - "old_code"：用旧手机号收到的验证码（手机号注册且未设密码的用户走这条）
    """
    new_phone: str = Field(min_length=1, max_length=32)
    ticket: str = Field(min_length=1, max_length=4096)
    auth_method: str = Field(default="password", max_length=16)
    password: Optional[str] = Field(default=None, max_length=128)
    totp_code: Optional[str] = Field(default=None, max_length=16)
    old_code: Optional[str] = Field(default=None, max_length=16)


class SmsConfigOut(BaseModel):
    """短信配置（配置页展示）。密钥永不回显。

    sign_name / template_code 是写死的常量（见 sms_config.FIXED_*），只读展示，
    管理员改了也没用 —— 后端写入时一律覆盖回常量。
    """
    enabled: bool = True
    provider: str = "aliyun_sms_auth"
    endpoint: str = "dypnsapi.aliyuncs.com"
    sign_name: str = "恒创联众"
    template_code: str = "100001"
    require_approval: bool = True
    code_ttl_seconds: int = 300
    send_interval_seconds: int = 60
    daily_limit_per_phone: int = 10
    hourly_limit_per_ip: int = 20
    max_verify_attempts: int = 5
    daily_limit_total: int = 500
    daily_limit_per_ip: int = 50
    captcha_enabled: bool = False
    captcha_prefix: str = ""
    captcha_scene_id: str = ""
    captcha_endpoint: str = "captcha.cn-shanghai.aliyuncs.com"
    captcha_phone_threshold: int = 3
    captcha_ip_threshold: int = 5
    captcha_new_account: bool = True
    # 今日已发送条数（Redis 计数，只读）
    today_sent: int = 0
    # AccessKey 是否已注入 env（只回显「有没有」，不回显内容）
    credentials_present: bool = False


# ----------------------------- 用户与权限 ----------------------------
USERNAME_PATTERN = r"^[A-Za-z0-9_.\-]{3,32}$"
ROLE_CODE_PATTERN = r"^[a-z][a-z0-9_]{1,31}$"


class RoleRef(BaseModel):
    id: int
    code: str
    name: str
    enabled: bool = True


class MeOut(BaseModel):
    """当前登录用户：前端据 menus 渲染导航与路由守卫，据 is_admin 显示管理员操作，
    据 capabilities 判断能否使用 AI 智能加仓策略等细粒度功能。"""
    user_id: int
    username: str
    display_name: Optional[str] = None
    is_admin: bool = False
    roles: list[RoleRef] = Field(default_factory=list)
    menus: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    # 我自己的两个「暂停接单」开关（两个市场各自独立）。
    # 前端据此提示「即使打开带单开关，信号也只下发主节点」。
    follow_paused: bool = False
    ai_follow_paused: bool = False
    # —— 个人中心自助维护字段 ——
    # 邮箱：联系用，不参与登录，故允许重复。
    email: Optional[str] = None
    # 带单员展示名：为空时前端回退显示 display_name。
    leader_name: Optional[str] = None
    # 带单员介绍：目前只在个人中心自己可见，带单广场暂不公开展示。
    leader_intro: Optional[str] = None
    # 手机号（脱敏展示 138****8000）；未绑定为 None。
    phone: Optional[str] = None
    # 当前号码已通过短信验证或由超级管理员确认绑定
    phone_verified: bool = False


class ProfileUpdate(BaseModel):
    """个人中心自助修改资料：只改自己，不传表示不改。

    字段级「传什么改什么」：传空串表示清空该字段（置 NULL）。
    """
    display_name: Optional[str] = Field(default=None, max_length=64)
    # 邮箱格式由接口层校验（这里是宽松长度限制，避免 pydantic 直接拒掉空串）。
    email: Optional[str] = Field(default=None, max_length=128)
    leader_name: Optional[str] = Field(default=None, max_length=64)
    leader_intro: Optional[str] = Field(default=None, max_length=2000)


class MenuOut(BaseModel):
    """菜单注册表条目；assignable=False 的只属于超级管理员，不可分配给其它角色。"""
    code: str
    name: str
    path: str
    assignable: bool


class RoleOut(BaseModel):
    id: int
    code: str
    name: str
    is_builtin: bool = False
    enabled: bool = True
    remark: Optional[str] = None
    menus: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    user_count: int = 0
    created_at: Optional[float] = None


class CapabilityOut(BaseModel):
    """能力注册表条目；角色编辑页据此列出可勾选项。"""

    code: str
    name: str


class RoleCreate(BaseModel):
    code: str = Field(pattern=ROLE_CODE_PATTERN, description="小写字母开头，2~32 位字母数字下划线")
    name: str = Field(min_length=1, max_length=64)
    remark: Optional[str] = Field(default=None, max_length=255)
    enabled: bool = True
    menus: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)


class RoleUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=64)
    remark: Optional[str] = Field(default=None, max_length=255)
    enabled: Optional[bool] = None


class RoleMenusUpdate(BaseModel):
    menus: list[str] = Field(default_factory=list)


class RoleCapabilitiesUpdate(BaseModel):
    capabilities: list[str] = Field(default_factory=list)


# ── 带单（follow）────────────────────────────────────────────
class FollowLeaderSummary(BaseModel):
    """带单员列表 / 详情里单个带单员的摘要。"""
    leader_user_id: int
    username: str
    display_name: Optional[str] = None
    # 带单广场第二行。空则前端用统一说明，不拿绩效句子去填。
    intro: Optional[str] = None
    primary_node: Optional[dict] = None
    followable_group_count: int = 0
    follower_node_count: int = 0
    # 「我已跟」的分组数 —— **只算带单市场**（tpl_2 / tpl_3）。
    # 两个市场共用同一张跟单关系表，不按市场隔离的话，只跟了 AI 分组
    # 的客户会在带单页看到误导性的「已跟」。
    my_follow_group_count: int = 0
    # 「我已跟」的节点数（跟单关系条数），同样**只算带单市场**
    my_follow_node_count: int = 0
    marketable: bool = True
    # —— 绩效（由历史成交聚合，与订单历史页同一套口径）——
    # 口径 = **主节点**：主节点就是带单源，跟单员收到的是它的信号，
    # 广场上给他看的绩效也必须来自同一个账户。混进名下其它节点（闲置盘、
    # 跟单测试盘）会让选单依据与他实际承担的风险脱节。
    # 聚合绩效公开可见：带单广场是公开的，绩效就是给潜在跟单者看的。
    # 没有主节点或主节点无成交 -> data_available=False（前端显示「暂无数据」）
    performance: DealSummary = Field(default_factory=DealSummary)
    # 当前统计窗口（7d / 30d / 90d / all）
    perf_window: str = "30d"
    # 跟单人数（来自跟单关系表，非订单数据）
    follower_count: int = 0
    # 聚合缓存是否命中（未命中 = 该带单员暂无成交数据）
    perf_available: bool = False
    # 是否已暂停【带单】市场对外接单（趋势 / 网格分组）。
    # 暂停 = 新客户无法加入 + 新信号只发主节点；已有跟单关系与在跑任务不动。
    # 只影响带单市场，AI 市场有独立的 ai_follow_paused。
    follow_paused: bool = False


class FollowLeaderVisibilityRequest(BaseModel):
    visible: bool


class FollowLeaderVisibility(FollowLeaderVisibilityRequest):
    leader_user_id: int
    username: str
    display_name: Optional[str] = None


class FollowLeaderListResponse(BaseModel):
    leaders: list[FollowLeaderSummary]
    my_leader: Optional[FollowLeaderSummary] = None
    visibility_candidates: list[FollowLeaderVisibility] = Field(default_factory=list)


class FollowGroupDetail(BaseModel):
    """带单员详情页的分组项。"""
    group_id: str
    name: Optional[str] = None
    symbol: Optional[str] = None
    strategy_id: Optional[str] = None
    strategy_name: Optional[str] = None
    strategy_template: Optional[str] = None
    dispatch_mode: str = "sync"
    signal_concurrent_enabled: bool = False
    trend_risk_enabled: bool = False
    enabled: bool = True
    member_count: int = 0
    follower_count: int = 0
    online_count: int = 0
    active_task_count: int = 0
    signal_count: int = 0
    my_follow_node_ids: list[str] = Field(default_factory=list)
    selectable: bool = True
    unselectable_reason: Optional[str] = None


class FollowDailyProfitPoint(BaseModel):
    """近 7 日收益柱状图的一个数据点（每日已实现净盈亏）。

    口径与 `performance` 同一套：出场类成交的 net_profit、主节点范围。
    `date` 由后端按 UTC+8 自然日分好，前端直接显示，不再本地换算
    （前后端时区不同会让日期整体错位一天）。
    """
    date: str
    # 该日 00:00 (UTC+8) 的 Unix 秒
    ts: int = 0
    profit: float = 0.0
    # 当日出场成交笔数（tooltip 展示用）
    deals: int = 0


class FollowDetailOut(BaseModel):
    leader: FollowLeaderSummary
    groups: list[FollowGroupDetail]
    # 不在普通跟单市场内的分组（AI 智能加仓策略等）：仅提示，不可选
    hidden_groups: list[FollowGroupDetail] = Field(default_factory=list)
    my_nodes: list[dict] = Field(default_factory=list)
    # 近 7 日每日收益（柱状图数据源）；固定 7 日，**不随页面统计窗口变化**
    daily_profit: list[FollowDailyProfitPoint] = Field(default_factory=list)


class FollowJoinRequest(BaseModel):
    leader_user_id: int = Field(ge=1)
    group_ids: list[str] = Field(min_length=1, max_length=50)
    node_ids: list[str] = Field(min_length=1, max_length=50)


class FollowJoinResponse(BaseModel):
    joined: list[dict] = Field(default_factory=list)
    pending: list[dict] = Field(default_factory=list)
    skipped: list[dict] = Field(default_factory=list)
    leader_primary_node_id: Optional[str] = None


class FollowLeaveRequest(BaseModel):
    leader_user_id: int = Field(ge=1)
    group_ids: list[str] = Field(min_length=1, max_length=50)
    node_ids: list[str] = Field(min_length=1, max_length=50)
    close_tasks: bool = False


class FollowPauseRequest(BaseModel):
    """暂停 / 恢复带单（【带单】市场）。

    leader_user_id 必须是操作者自己（或管理员代操作他人）；
    paused=True 暂停，False 恢复。
    """
    leader_user_id: int = Field(ge=1)
    paused: bool


class FollowPauseResponse(BaseModel):
    leader_user_id: int
    follow_paused: bool
    # 暂停时刻（Unix 秒）；恢复后为 None
    paused_at: Optional[float] = None


class FollowLeaveResponse(BaseModel):
    removed: list[dict] = Field(default_factory=list)
    closing: list[dict] = Field(default_factory=list)
    forced: list[dict] = Field(default_factory=list)
    warning: Optional[str] = None
    # 跨市场跳过的分组（关系**未**被删除）：[{group_id, group_name, reason}]
    skipped: list[dict] = Field(default_factory=list)


class FollowRelationKey(BaseModel):
    group_id: str
    node_id: str


class FollowStateRequest(BaseModel):
    relations: list[FollowRelationKey] = Field(min_length=1)
    paused: bool


class AutoReconcileRequest(BaseModel):
    """自动自跟单对账请求。

    user_id 缺省 = 当前用户；管理员可对任意用户调用。
    """
    user_id: Optional[int] = Field(default=None, ge=1)


class AutoReconcileResult(BaseModel):
    """对账结果。

    adopted = 本次新建立（或自动批准）的跟单关系；
    skipped = 未建立的关系及原因（已跟随 / 已是自有成员 / 曾被人工移除 等）。
    """
    adopted: list[dict] = Field(default_factory=list)
    skipped: list[dict] = Field(default_factory=list)
    groups: int = 0
    nodes: int = 0


class AutoFollowToggleRequest(BaseModel):
    """管理员止血阀：按用户开关自动自跟单。

    用户侧**没有**这个入口（功能是固有行为，不需要用户设置）。
    """
    enabled: bool
    user_id: int = Field(ge=1)


class FollowExit(BaseModel):
    node_id: str
    deal_id: int
    symbol: str
    direction: str
    volume: float
    price: float
    closed_at: int
    status: str
    profit: float


class FollowMyGroup(BaseModel):
    """我的跟单里一项（按分组维度）。"""
    mode: Optional[str] = None
    last_sync: Optional[float] = None
    history: list[FollowExit] = Field(default_factory=list)
    magics: dict[str, list[int]] = Field(default_factory=dict)
    group_id: str
    group_name: Optional[str] = None
    symbol: Optional[str] = None
    strategy_id: Optional[str] = None
    strategy_name: Optional[str] = None
    # 分组绑定的策略模版（tpl_1 / tpl_2 / tpl_3）；未绑策略或策略已删为 None。
    # 前端据此把 **AI 市场（tpl_1）** 的跟单从【带单】列表里摘掉 ——
    # 那是【AI 交易】页的职责，两个市场共用同一张关系表。
    strategy_template: Optional[str] = None
    # 该分组属于哪个跟单市场：follow（带单）/ ai（AI 交易）/ unknown（未绑策略）。
    market: str = "unknown"
    # 带单员**暂停**带单（关系仍有效，只是不再收新信号）—— 与「已失效」区分开，
    # 前端据此决定是暂停展示还是直接隐藏。
    paused: bool = False
    marketable: bool = True
    unmarketable_reason: Optional[str] = None
    active_task_count: int = 0
    my_nodes: list[dict] = Field(default_factory=list)


class FollowMyLeader(BaseModel):
    net_profit: Optional[float] = None
    leader: FollowLeaderSummary
    groups: list[FollowMyGroup]


class FollowMeResponse(BaseModel):
    following: list[FollowMyLeader] = Field(default_factory=list)
    applications: list[dict] = Field(default_factory=list)
    summary: dict = Field(default_factory=dict)


# ── AI 交易（ai_follow）────────────────────────────────────────
class AiRobotSummary(BaseModel):
    """机器人广场里一个「机器人」的摘要。

    展示单位 = 绑定 AI 策略的分组；同一主人名下的不同分组独立展示。
    """
    leader_user_id: int
    group_id: str = ""
    strategy_id: Optional[str] = None
    username: str
    display_name: Optional[str] = None
    description: Optional[str] = None
    primary_node: Optional[dict] = None
    # 当前记录对应一个 AI 分组
    ai_group_count: int = 0
    # 当前分组绑定的策略名称（列表页标题用）。
    strategy_name: Optional[str] = None
    symbol: Optional[str] = None
    started_at: Optional[float] = None  # 分组创建时间（Unix 秒）
    # 当前分组策略名；保留数组格式供已有调用方使用。
    strategy_names: list[str] = Field(default_factory=list)
    editable_strategy_id: Optional[str] = None
    # 被多少个节点跟随（全量跟单关系）
    follower_node_count: int = 0
    # 「我已跟」的分组数 —— **只算 AI 市场**（tpl_1）。
    # 两个市场共用同一张跟单关系表，不按市场隔离的话，只跟了开仓策略分组的
    # 客户会在 AI 页看到误导性的「已跟」（以为已经跟了 AI 策略）。
    my_follow_group_count: int = 0
    # 「我已跟」的节点数（跟单关系条数），同样**只算 AI 市场**
    my_follow_node_count: int = 0
    # 机器人对外公开的风险上限（取各分组最大值）—— 跟单员不控手数，
    # 必须能一眼看到风险量级（决策：不控手数的对价是公开风险参数）
    max_allow_num: Optional[int] = None
    total_lot_limit: Optional[float] = None
    # 该机器人是否已对我关闭 AI 跟单（能力被撤销 / 分组下架）
    marketable: bool = True
    unmarketable_reason: Optional[str] = None
    # —— 绩效（由主节点的成交聚合而来）——
    # 广场绩效限定当前分组在主节点上的 AI 成交，不混入其它分组。
    performance: DealSummary = Field(default_factory=DealSummary)
    # 当前统计窗口（7d / 30d / 90d / all）
    perf_window: str = "30d"
    # 跟单人数（AI 市场内跟了该机器人的去重节点数）
    follower_count: int = 0
    # 是否已暂停【AI 交易】市场对外接单（AI 智能加仓分组）。
    # 暂停 = 新客户无法加入 + 分组所有节点不接收新开仓；已有关系与在跑任务不动。
    # 只影响 AI 市场，带单市场有独立的 follow_paused。
    ai_follow_paused: bool = False


class AiRobotListResponse(BaseModel):
    robots: list[AiRobotSummary] = Field(default_factory=list)


class AiRobotGroupDetail(BaseModel):
    """机器人详情页的分组项（只含已开放 AI 跟单的 tpl_1 分组）。"""
    group_id: str
    name: Optional[str] = None
    symbol: Optional[str] = None
    strategy_id: Optional[str] = None
    strategy_name: Optional[str] = None
    strategy_template: Optional[str] = None
    enabled: bool = True
    member_count: int = 0
    follower_count: int = 0
    online_count: int = 0
    active_task_count: int = 0
    signal_count: int = 0
    my_follow_node_ids: list[str] = Field(default_factory=list)
    selectable: bool = True
    unselectable_reason: Optional[str] = None
    # AI 特有的风险参数（必须公开，跟单员不控手数）
    risk_amount: Optional[float] = None
    max_allow_num: Optional[int] = None
    total_lot_limit: Optional[float] = None
    lot_times: Optional[float] = None
    point: Optional[float] = None
    # AI 智能加仓策略不支持信号并发：同一节点同时只跑一单
    signal_concurrent_enabled: bool = False
    concurrent_unavailable_reason: Optional[str] = None


class AiRobotDetailResponse(BaseModel):
    robot: AiRobotSummary
    groups: list[AiRobotGroupDetail] = Field(default_factory=list)
    my_nodes: list[dict] = Field(default_factory=list)
    # 近 7 日每日收益（柱状图数据源）；固定 7 日，**不随页面统计窗口变化**
    # 与跟单详情共用 FollowDailyProfitPoint —— 两个市场的口径本就相同（都是主节点），
    # 各写一份只会让两边日后漂移。
    daily_profit: list[FollowDailyProfitPoint] = Field(default_factory=list)


class AiMyGroup(BaseModel):
    """我的 AI 跟单里一项（按分组维度）。"""
    group_id: str
    group_name: Optional[str] = None
    symbol: Optional[str] = None
    strategy_id: Optional[str] = None
    # 该分组绑定的策略名称（「我的跟单」按策略名展示机器人）
    strategy_name: Optional[str] = None
    # 该分组绑定的策略模版（tpl_1 / tpl_2 / tpl_3）；未绑策略或策略已删为 None
    strategy_template: Optional[str] = None
    # 该分组属于哪个跟单市场：`ai`（AI 交易）/ `follow`（带单）/ `unknown`。
    #
    # 前端据此把**带单市场**（tpl_2 / tpl_3）的分组从【AI 交易】界面里摘掉 ——
    # 两个市场共用同一张 `group_follower_node` 关系表，且「自动自跟单」会把
    # 本人的非主节点挂到自己的带单分组上，不按市场隔离的话，管理员在
    # 【AI 交易】的【运行中】里会看到 grid / trend_market / trend_limit 的分组。
    #
    # 口径与带单侧的 `FollowMyGroup.market` 一致（见 follow_rules.market_key_of）。
    market: str = "unknown"
    marketable: bool = True
    unmarketable_reason: Optional[str] = None
    active_task_count: int = 0
    # 批次已用 / 批次上限 —— AI 跟单员最需要盯的指标（决定还剩多少加仓空间）
    batch_used: int = 0
    batch_limit: int = 0
    my_nodes: list[dict] = Field(default_factory=list)


class AiMyRobot(BaseModel):
    review_status: Optional[str] = None
    is_owner: bool = False
    robot: AiRobotSummary
    groups: list[AiMyGroup]
    investment_amount: Optional[float] = None
    total_profit: Optional[float] = None
    monthly_profit_rate: Optional[float] = None


class AiMeResponse(BaseModel):
    following: list[AiMyRobot] = Field(default_factory=list)
    summary: dict = Field(default_factory=dict)
    applications: list[dict] = Field(default_factory=list)


class AiMyRobotMetrics(BaseModel):
    follow_node_count: int = 0
    node_count: int = 0
    snapshot_node_count: int = 0
    floating_profit: Optional[float] = None
    position_count: Optional[int] = None
    volume: Optional[float] = None
    profitable_node_count: Optional[int] = None
    investment_amount: Optional[float] = None
    profit_rate: Optional[float] = None


class AiMyRobotDetailResponse(AiMyRobot):
    metrics: AiMyRobotMetrics
    performance: DealSummary
    daily_profit: list[FollowDailyProfitPoint] = Field(default_factory=list)
    started_at: Optional[float] = None
    updated_at: Optional[float] = None
    can_control: bool = False


class AiFollowNodeOut(BaseModel):
    review_status: Optional[str] = None
    node_id: str
    name: Optional[str] = None
    mt5_login: Optional[int] = None
    mt5_server: Optional[str] = None
    symbols: list[str] = Field(default_factory=list)
    follow_state: Literal["running", "paused", "stopped"] = "running"
    position_count: Optional[int] = None
    volume: Optional[float] = None
    floating_profit: Optional[float] = None
    balance: Optional[float] = None
    groups: list[dict] = Field(default_factory=list)


class AiFollowNodesSummary(BaseModel):
    node_count: int = 0
    active_node_count: int = 0
    position_count: Optional[int] = None
    volume: Optional[float] = None
    floating_profit: Optional[float] = None
    profitable_node_count: Optional[int] = None
    investment_amount: Optional[float] = None


class AiFollowNodesResponse(BaseModel):
    nodes: list[AiFollowNodeOut] = Field(default_factory=list)
    summary: AiFollowNodesSummary


class AiFollowNodesRequest(BaseModel):
    node_ids: list[str] = Field(min_length=1)


class AiFollowNodeStateRequest(AiFollowNodesRequest):
    state: Literal["running", "paused", "stopped"]
    group_id: Optional[str] = Field(default=None, min_length=1, max_length=32)


class AiJoinRequest(BaseModel):
    leader_user_id: int = Field(ge=1)
    group_ids: list[str] = Field(min_length=1, max_length=50)
    node_ids: list[str] = Field(min_length=1, max_length=50)
    settings: FollowSettings = Field(default_factory=FollowSettings)


class AiJoinResponse(BaseModel):
    joined: list[dict] = Field(default_factory=list)
    pending: list[dict] = Field(default_factory=list)
    skipped: list[dict] = Field(default_factory=list)
    leader_primary_node_id: Optional[str] = None


class AiLeaveRequest(BaseModel):
    leader_user_id: int = Field(ge=1)
    group_ids: list[str] = Field(min_length=1, max_length=50)
    node_ids: list[str] = Field(min_length=1, max_length=50)
    # False = 在跑任务不停止，继续按策略运行至结束（与带单同一口径）
    close_tasks: bool = False


class AiPauseRequest(BaseModel):
    """暂停 / 恢复 AI 跟单（【AI 交易】市场）。

    leader_user_id 必须是操作者自己（或管理员代操作他人）；
    paused=True 暂停，False 恢复。
    """
    leader_user_id: int = Field(ge=1)
    paused: bool


class AiPauseResponse(BaseModel):
    leader_user_id: int
    ai_follow_paused: bool
    # 暂停时刻（Unix 秒）；恢复后为 None
    paused_at: Optional[float] = None


class AiLeaveResponse(BaseModel):
    removed: list[dict] = Field(default_factory=list)
    closing: list[dict] = Field(default_factory=list)
    forced: list[dict] = Field(default_factory=list)
    warning: Optional[str] = None
    # 跨市场跳过的分组（关系**未**被删除）：[{group_id, group_name, reason}]
    skipped: list[dict] = Field(default_factory=list)


class UserOut(BaseModel):
    id: int
    username: str
    display_name: Optional[str] = None
    email: Optional[str] = None
    is_active: bool = True
    is_admin: bool = False
    totp_enabled: bool = False
    # 绑定的手机号（脱敏展示：138****8000）；未绑定为 None
    phone: Optional[str] = None
    # 当前号码已通过短信验证或由超级管理员确认绑定
    phone_verified: bool = False
    roles: list[RoleRef] = Field(default_factory=list)
    node_ids: list[str] = Field(default_factory=list)
    group_count: int = 0
    strategy_count: int = 0
    created_at: Optional[float] = None
    # 启用角色的能力码并集（如 ["follow_leader"]）；管理员固定全部能力。供用户列表「能力」列展示，
    # **不**参与鉴权（鉴权走 Principal，与 menus 是同一口径：只用于显示控制）。
    capabilities: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 注册用户 KYC 实名审核
# ---------------------------------------------------------------------------


class ReviewNodeOut(BaseModel):
    """审核卡片里的「名下节点」条目。"""
    node_id: str
    name: str
    status: str = "offline"      # online / offline
    balance: float = 0.0


class UserReviewStats(BaseModel):
    """审核页顶部的统计块。**始终是全局数**，不受 status / keyword 筛选影响。"""
    total: int = 0
    pending: int = 0
    approved: int = 0
    rejected: int = 0
    node_total: int = 0
    node_online: int = 0


class UserReviewOut(BaseModel):
    """一张审核单 + 该用户的最新状态。"""
    id: int                       # review id
    user_id: int
    username: str
    display_name: Optional[str] = None
    account: str                  # 展示编号，如 "U-12"
    phone: Optional[str] = None   # 脱敏 138****8000
    email: Optional[str] = None
    real_name: Optional[str] = None
    kyc_submitted: bool = False   # False = 用户未自填姓名，由管理员补录
    status: str = "pending"       # pending / approved / rejected
    register_time: Optional[float] = None
    submit_time: Optional[float] = None
    audit_time: Optional[float] = None
    audited_by: Optional[str] = None
    reject_reason: Optional[str] = None
    nodes: list[ReviewNodeOut] = Field(default_factory=list)


class UserReviewList(BaseModel):
    stats: UserReviewStats = Field(default_factory=UserReviewStats)
    items: list[UserReviewOut] = Field(default_factory=list)


class UserReviewApproveRequest(BaseModel):
    """审核通过。

    `node_ids` 为空 = 不改节点归属；非空 = 通过的同时把节点分配给该用户
    （复用 users_api.assign_nodes_core 的既有校验）。
    """
    node_ids: list[str] = Field(default_factory=list)
    # 节点仍在分组里时需 confirm=True 才会把它移出这些分组
    confirm: bool = False


class UserReviewRejectRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=256)


class UserReviewBulkApproveRequest(BaseModel):
    """批量通过；`review_ids` 为空 = 全部 pending。"""
    review_ids: list[int] = Field(default_factory=list)


class UserReviewApproveResult(BaseModel):
    ok: bool = True
    user_id: Optional[int] = None
    is_active: bool = False
    assigned_node_ids: list[str] = Field(default_factory=list)


class UserReviewBulkApproveResult(BaseModel):
    ok: bool = True
    approved: int = 0
    failed: list[dict] = Field(default_factory=list)


class UserCreate(BaseModel):
    username: str = Field(pattern=USERNAME_PATTERN, description="3~32 位字母数字及 _ . -")
    password: str = Field(min_length=6, max_length=128)
    display_name: Optional[str] = Field(default=None, max_length=64)
    is_active: bool = True
    # 为空时绑定内置「普通用户」角色
    role_ids: list[int] = Field(default_factory=list)


class UserUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=64)
    email: Optional[str] = Field(default=None, max_length=128)
    is_active: Optional[bool] = None
    # 绑定 / 解绑手机号：传 11 位手机号即绑定，传空串即解绑；不传表示不改。
    phone: Optional[str] = Field(default=None, max_length=32)


class UserRolesUpdate(BaseModel):
    role_ids: list[int] = Field(default_factory=list)


class UserPasswordReset(BaseModel):
    new_password: str = Field(min_length=6, max_length=128)


class UserNodesUpdate(BaseModel):
    """整体替换用户名下节点。节点仍在分组里时需 confirm=True 才会把它移出分组。"""
    node_ids: list[str] = Field(default_factory=list)
    reclaim_admin_id: Optional[int] = Field(default=None, gt=0)
    confirm: bool = False


def build_open_command(signal_id: str, action: str, symbol: str, volume: float,
                       stop_loss: Optional[float], take_profit: Optional[float],
                       comment: str = "", magic: Optional[int] = None,
                       sent_at: Optional[float] = None) -> dict[str, Any]:
    """构造下发给节点的“开仓”命令。

    sent_at：服务端下发时刻（Unix 秒，浮点）。这是**跨节点唯一可比**的时间轴——
    节点回报里的时刻用的是节点本地时钟，两机时钟不同源，不能直接相减。
    字段可选：旧节点会忽略它，不影响下发。
    """
    cmd = {
        "cmd": "open",
        "signal_id": signal_id,
        "action": action,
        "symbol": symbol,
        "volume": volume,
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "comment": comment,
        "magic": magic,
    }
    if sent_at is not None:
        cmd["sent_at"] = round(float(sent_at), 6)
    return cmd


def build_close_command(signal_id: str, target: str, symbol: Optional[str] = None,
                        ticket: Optional[int] = None) -> dict[str, Any]:
    """构造下发给节点的“平仓”命令。"""
    return {
        "cmd": "close",
        "signal_id": signal_id,
        "close_target": target,
        "close_symbol": symbol,
        "close_ticket": ticket,
    }


# ------------------------- 删挂单 -----------------------
CANCEL_PENDING_SCOPES = ("all", "manual", "strategy")


def build_cancel_all_command(scope: str = "all", *,
                            magics: Optional[list[int]] = None) -> dict[str, Any]:
    """构造下发给节点的“批量撤挂单”命令（不动持仓）。

    req_id 由 `node_rpc.request` 注入。
    """
    want = scope if scope in CANCEL_PENDING_SCOPES else "all"
    cmd: dict[str, Any] = {"cmd": "cancel_pending_all", "scope": want}
    if magics:
        cmd["magics"] = [int(m) for m in magics]
    return cmd
