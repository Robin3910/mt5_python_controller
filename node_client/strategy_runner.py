"""策略托管执行器：一个分组任务一个实例，事件驱动，直到魔术号持仓全平。

职责：
1. 收到 strategy_start 后下首单（魔术号 = 服务端下发的任务魔术号）；
2. 订阅 MarketHub 事件，在持仓构成或价格变化时按策略规则推进仓位；
3. 收到 GONE（已确认该魔术号持仓归零）即上报 strategy_finished，服务端据此收口；
4. strategy_stop 时平掉该魔术号全部持仓后结束。

按策略快照里的规则走三条互斥的执行路径：

- 加仓路径（模版1）：首单手数用信号手数。顺势仍按 `strategy_rules.evaluate`
  采样到价后市价加；逆势每次只挂一张限价，见 `plan_counter_limit`；
- 以损定量路径（模版2）：手数由「风险金额 ÷ 止损距离」反推，底仓市价成交（TP=0）
  后立即拆开等手数分散仓市价单（按等分阶梯挂止盈），可选浮盈达标后移动止损保本，
  计算见 `risk_sizing`；
- 网格路径（模版3）：区间内逐格买卖的手动网格，空仓是正常运行态，
  只由止损 / 止盈 / strategy_stop 收口，计算见 `grid_trading`。

执行器自己不读行情与持仓，也没有轮询循环——监控数据由 MarketHub 统一采样后以
事件送达（见 market_hub.py）；下单与平仓仍由执行器直接调用 MT5。

完成判定放在节点侧：只有节点能实时看到 MT5 持仓。服务端另有账户快照对账兜底，
所以这里即使漏报一次，最终也不会让分组永久卡住。网格任务因 hold_when_empty
豁免「空仓即收口」。
"""
from __future__ import annotations

import asyncio
import copy
import logging
import math
import time
from dataclasses import replace
from functools import partial
from typing import Callable, Optional

import grid_trading
import latency_marks
import manual_scatter
import margin_guard
import risk_sizing
import signal_pl
from market_hub import GONE, STALE, WAKE, MarketEvent, MarketHub, Subscription
from risk_sizing import EntryPlan, RiskSizedConfig, SymbolSpec
import close_reason
import strategy_reconcile
from strategy_rules import (
    CALC_BAR_TYPES,
    CALC_RANGE,
    MT5_COMMENT_LIMIT,
    RULE_TYPE_COUNTER,
    RULE_TYPE_TREND,
    PositionCtx,
    count_adds_by_rule,
    counter_anchor_price,
    counter_order_key,
    counter_pending_key,
    decision_comment,
    decision_detail,
    describe_counter_limit,
    describe_decision,
    describe_price_level,
    deviation_points,
    evaluate,
    is_price_level,
    metric_key,
    parse_add_rule_type,
    parse_price_level,
    pick_batch_level,
    plan_counter_limit,
    plan_price_level,
    price_level_active,
    price_level_comment,
    price_level_order_key,
    price_level_params,
    price_level_tp_ok,
    price_level_valid,
    range_adapt_enabled,
    smc_key_from_comment,
)

# 执行路径
_MODE_ADD_ON = "add_on"
_MODE_RISK_SIZED = "risk_sized"
_MODE_GRID = "grid"

# 模版 -> 期望执行路径。快照里找不到对应规则时必须失败退出而不是回退到加仓路径：
# 加仓路径会用信号自带的手数与止损直接开一笔市价单，与网格 / 以损定量的语义完全不同。
_TEMPLATE_MODES = {
    "tpl_2": _MODE_RISK_SIZED,
    "tpl_3": _MODE_GRID,
}

# 模版1「AI智能加仓策略」。走加仓路径（没有对应规则时也回退到这条路径）。
_TEMPLATE_AI_ADD_ON = "tpl_1"

# 事件说明落库字段为 VARCHAR(255)，本地先截断，避免整条上报被后端丢弃
MESSAGE_LIMIT = 255

# 模版1「AI智能加仓」判定「持仓已归零」所需的连续空仓轮数。
#
# 与 hub 的 `STRATEGY_EMPTY_CONFIRM` 同量纲：MT5 偶发返回不完整持仓时，
# 单轮读到空仓不代表真的平光了，要连着几轮都读到空仓才认。
# 这里自己数而不用 hub 的 GONE，是为了覆盖「持仓在节点连上前就被平掉」
# 这种 hub 永远观察不到的场景（见 `_maybe_finish_on_empty`）。
_EMPTY_CONFIRM = 2

# 模版1「AI智能加仓」判定「持仓已归零」的宽限期（秒）。
#
# 首单是市价单，下单成功不代表终端已经把它反映到 positions 里。
# 宽限期内读到空仓不算「已平光」，否则刚开的任务会被立刻收掉。
# 宽限期过了还空仓，说明首单成交后被立刻平掉（止损打得太快），照样收口。
_EMPTY_GRACE_SEC = 10.0

# 真正的终态：服务端收到后会清零持仓数、释放节点占位。
# stop_failed / detached / faulted 表示「已停止交易但魔术号下仍有持仓」，
# 属于非终态，服务端据此保留占位，不会把这批仓位当成已经平掉。
_TERMINAL_STATUSES = ("done", "failed")
# 一次停止流程内的「读持仓 -> 平仓」轮次；平仓本身在 mt5_client 层已有瞬时错误重试
_CLOSE_ALL_ATTEMPTS = 3

# 撤单收口（服务端同步「主节点撤单」）的等待节奏与轮次：
# 首次立即撤，撤不干净时隔多久重试、最多重试几次（1 + 5 = 6 轮）。
# 撤不干净不报终态：带着挂单收口，那几张单随时可能成交成没人管的孤儿仓。
_CANCEL_ONLY_RETRY_SEC = 5.0
_CANCEL_ONLY_RETRIES = 5
# 网格这一格被券商止损平掉时的原因文案（与 `_grid_exit_reason` 的返回值对应）。
# 网格终止价写在挂单的止损上，所以价格击穿终止价时是**券商**平的仓，
# 节点只是事后观察到「这一格没了」。
_GRID_SL_EXIT_REASON = "网格止损出场"
# 分档改单被券商拒绝后，按行情保活间隔再试，避免跟着 0.5 秒报价连刷
_LOT_SLTP_RETRY_SEC = 5.0

# 出入金探测：客户在 MT5 里手动加保证金后，止损要在多久内跟着重算。
#
# 探测放在节点侧而不是靠服务端推送：客户是在 MT5 终端里操作资金的，终端与
# 中控台之间没有事件，节点只能自己读账户。轮询节流到这个间隔即可 ——
# 余额变了最多等这么久就该反映到止损上。
_BALANCE_PROBE_INTERVAL_SEC = 5.0
# 查资金操作成交的回看窗口（秒）。取宽是为了覆盖节点卡顿 / 断线重连那几秒：
# 漏掉一笔出入金意味着这次止损没跟着重算。
_BALANCE_PROBE_LOOKBACK_SEC = 3600.0

logger = logging.getLogger("node.strategy")


def _as_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _as_int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _normalize_cancel_comment(comment: object) -> str:
    """把挂单备注归一化成跨节点可比的「档位键」。

    必须与服务端 `leader_close_sync._normalize_cancel_comment` **完全同口径**，
    否则主节点撤单同步到跟单节点会配不上：

    - 分散仓备注 `R3B{n}`：两个节点一致，直接可比；
    - 底仓备注 `S{task_id}`：**两个节点的 task_id 不同**，直接比永远配不上，
      统一映射成 `R3B0`（底仓在分散仓编号体系里就是第 0 档）。

    两端口径不一致的后果：服务端下发 `R3B0`，节点侧拿 `S800758` 去比对，
    匹配不到任何挂单 -> 撤单指令被当成「已完成」悄悄丢掉，**底仓撤不掉**。
    """
    text = str(comment or "").strip()
    if text.startswith("S") and text[1:].isdigit():
        return "R3B0"
    return text


def _level_at(levels: list[dict], position_no: int) -> Optional[tuple[dict, int]]:
    """找出覆盖「第 position_no 次加仓」的档位；没覆盖则回退到最接近的档位。

    回退规则与节点侧的判定一致（见 strategy_rules.pick_batch_level）：
    - 在所有档位之后 → 沿用最后一档
    - 落在两档之间的洞里 → 沿用洞前面那一档
    - 在第一档之前 → 没有档位（用户把起点设在 2 就是说前面不加）
    """
    if not levels:
        return None
    for idx, level in enumerate(levels):
        lo = _as_int(level.get("pos_from"), 0)
        hi = _as_int(level.get("pos_to"), 0)
        if lo <= position_no <= hi:
            return level, idx
    first_from = _as_int(levels[0].get("pos_from"), 0)
    if position_no < first_from:
        return None
    prev_idx = -1
    for idx, level in enumerate(levels):
        if _as_int(level.get("pos_from"), 0) <= position_no:
            prev_idx = idx
        else:
            break
    if prev_idx < 0:
        prev_idx = 0
    return levels[prev_idx], prev_idx


def _deep_copy_snapshot(snapshot: dict) -> dict:
    """深拷贝一份策略快照。

    热推换快照时不能让新旧配置共享嵌套对象：否则旧快照上残留的引用会被
    一起改掉，reconcile 算出来的「旧值」就不准了。
    """
    return copy.deepcopy(snapshot) if isinstance(snapshot, dict) else {}


def _fmt_stop(value: object) -> str:
    number = _as_float(value)
    if number <= 0:
        return "不设"
    return f"{number:g}"


def _trim_price(value: object, digits: int = 5) -> str:
    """价格按位数格式化并去掉尾随零（说明里不要出现 2399.00000）。"""
    number = _as_float(value)
    if number == 0:
        return "0"
    text = f"{number:.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _trade_error_text(res: object, *, fallback: str = "改单失败") -> str:
    """从单笔或批量 order_send 回包抽出券商原文（comment + retcode）。

    保本改止损是按魔术号逐笔改，全部成功才算成功；失败时界面原先只写
    `modify_sl_failed`，看不到 Invalid stops 这类回报。
    """
    if not isinstance(res, dict):
        return fallback
    rows = [r for r in (res.get("results") or []) if isinstance(r, dict)]
    failed = [r for r in rows if not r.get("success")] if rows else []
    sources = failed if failed else [res]
    parts: list[str] = []
    seen: set[str] = set()
    for row in sources:
        if not isinstance(row, dict):
            continue
        err = str(row.get("error") or "").strip()
        rc = row.get("retcode")
        if err and rc is not None:
            bit = err if str(rc) in err else f"{err} ({rc})"
        elif err:
            bit = err
        elif rc is not None:
            bit = f"retcode {rc}"
        else:
            continue
        if bit not in seen:
            seen.add(bit)
            parts.append(bit)
    body = "；".join(parts) if parts else fallback
    if failed and rows and len(failed) < len(rows):
        return f"{len(failed)}/{len(rows)} 笔失败：{body}"
    return body


class StrategyRunner:
    """单个分组任务在本节点上的执行体。"""

    def __init__(
        self,
        *,
        task_id: int,
        magic: int,
        group_id: str,
        signal_id: str,
        entry: dict,
        strategy: dict,
        mt5,
        hub: MarketHub,
        exec_fn: Callable,
        send_fn: Callable,
        report_interval: float = 5.0,
        runtime: Optional[dict] = None,
        recv_at: Optional[float] = None,
    ) -> None:
        self.task_id = int(task_id)
        self.magic = int(magic)
        self.group_id = group_id
        self.signal_id = signal_id
        self.entry = entry or {}
        self.strategy = strategy or {}
        # 服务端落库的网格运行态：重连 resume 时优先按它还原，而不是靠现价猜平移量
        self._resume_runtime = dict(runtime) if isinstance(runtime, dict) else {}
        self._mt5 = mt5
        self._hub = hub
        self._exec = exec_fn      # async (fn, *args) -> result，把阻塞 MT5 调用丢线程池
        self._send = send_fn      # async (dict) -> None，向服务端发消息
        self.report_interval = max(1.0, float(report_interval or 5.0))
        # strategy_start 命令被读到的时刻（节点本地时钟）：首单时延埋点的起点
        self._recv_at = float(recv_at) if recv_at is not None else time.time()

        self.symbol = str(self.entry.get("symbol") or "")
        self.direction = str(self.entry.get("action") or "BUY").upper()
        self.base_volume = _as_float(self.entry.get("volume"))
        self.add_count = 0
        self.add_counts: dict[int, int] = {RULE_TYPE_COUNTER: 0, RULE_TYPE_TREND: 0}
        # 已生效的配置版本：热推时用来看门，迟到的旧版本直接丢弃
        self._applied_version: Optional[int] = None
        # 已经记过账的逆势成交票号；市价兜底先记账时用 skip 避免下一拍再记一次
        self._counter_seen: set[int] = set()
        self._counter_skip_fills = 0
        self._counter_resync = False
        # 指定价档位（price level）：
        # - 在途挂单：ticket → 计划快照（重启后据此还原，不重复挂单）
        # - 已成交持仓：ticket → 档位参数（自有止损从这里取，成交后锁定）
        self._price_pending: dict[int, dict] = {}
        self._price_filled: dict[int, dict] = {}
        # 指定价档位的自有止损被打掉了（票号从持仓里消失）：
        # 置上后由 `_lot_sltp_sync` 消费一次（触发 TP/SL 重算 + 重读余额）。
        self._price_sl_dropped: bool = False
        # 热推后需要立刻做一次「加仓对齐检查」：扩容时不等价格触发就续挂下一档，
        # 缩容时立刻撤掉在途限价单。对齐完成后清掉这个标记。
        self._add_align_pending = False
        self.total_orders = 0
        self.total_volume = 0.0
        self._opened = False
        self._stopping = False
        # 只撤挂单并收口（服务端策略撤单同步）：不做平仓，持仓原样保留
        self._cancel_only = False
        self._cancel_only_tries = 0
        self._cancel_task: Optional[asyncio.Task] = None
        # 部分撤单：只撤指定 comment 的挂单，任务继续跑（不平仓、不收口）
        self._cancel_batch_comments: set[str] = set()
        self._cancel_batch_task: Optional[asyncio.Task] = None
        self._stop_reason = "positions_cleared"
        self._stop_detail: Optional[dict] = None
        # 被动全平的出场构成：是否为止盈出场（阶梯止盈先到的判定依据）
        self._passive_exit_tp = False
        self._finished = False
        self._seed_pending = False
        self._task: Optional[asyncio.Task] = None
        self._sub: Optional[Subscription] = None
        self._last_report = 0.0
        self._started_at = time.time()
        self._last_floating_profit = 0.0
        self._last_position_profits: dict[int, float] = {}
        self._metric_specs: Optional[list[tuple[str, str]]] = None
        # 需要实时口径的 (周期, 重检间隔)；None 表示还没解析过
        self._live_specs: Optional[list[tuple[str, float]]] = None
        # 逆势限价的改价限流：ticket -> 上次改价时刻
        self._counter_modify_at: dict[int, float] = {}

        # 模版1「AI智能加仓」专属：**没持仓就结束任务**。
        #
        # 该模版的加仓全是「在现有持仓上叠」（逆势挂限价 / 顺势市价加），
        # 没有持仓时加仓无从谈起，继续挂着只会留下一堆没人管的挂单。
        # 所以一旦持仓归零，任务就自动收口，并把盘上的残留挂单撤掉。
        #
        # 这个计数器是**节点自己数的**，不依赖 hub 的 seen 标志：hub 只有在
        # 观察到过持仓之后才会派发 GONE，而「持仓在节点连上前就被平掉」这种
        # 场景 hub 永远观察不到，任务就会一直挂着等服务端对账。
        self._empty_streak = 0
        # 是否真的在终端里看到过这个任务的持仓（区别于「服务端说有持仓」）
        self._saw_position = False
        # 本任务是重连续跑：重启前就已经在跑，持仓可能早就被平掉了
        self._resumed = False
        # 首单下单成功的时刻：给「终端还没把持仓反映出来」留宽限期
        self._opened_at = 0.0
        # 宽限期（秒）：刚下的市价单可能还没反映到终端
        self._empty_grace = _EMPTY_GRACE_SEC

        # 三条互斥执行路径：网格 > 以损定量 > 加仓（按规则 type 优先级）
        grid_rule = grid_trading.pick_grid_rule(self._rules)
        risk_rule = (
            None if grid_rule
            else risk_sizing.pick_risk_sized_rule(self._rules)
        )
        if grid_rule:
            self._mode = _MODE_GRID
            self._grid_cfg: Optional[grid_trading.GridConfig] = (
                grid_trading.GridConfig.from_rule(grid_rule)
            )
            self.direction = grid_trading.resolve_side(self._grid_cfg, self.direction)
        else:
            self._grid_cfg = None
            self._mode = _MODE_RISK_SIZED if risk_rule else _MODE_ADD_ON

        self._risk_cfg: Optional[RiskSizedConfig] = (
            RiskSizedConfig.from_rule(risk_rule) if risk_rule else None
        )
        self._risk_plan: Optional[EntryPlan] = None
        self._risk_spec: Optional[SymbolSpec] = None
        self._breakeven_done = False
        # 市价模式：是否已改单（所有持仓都成交后改一次）
        self._risk_sl_tp_modified = False
        # 限价模式：精确参数（挂单前计算好）
        self._risk_limit_precise_params: dict = {}
        # 限价开仓：本轮采样看到的在途挂单笔数，供上报与残留判定
        self._pending_orders = 0

        self._grid_plan: Optional[grid_trading.GridPlan] = None
        self._grid_spec: Optional[grid_trading.SymbolSpec] = None
        self._grid_prev_price: float = 0.0
        # 平移后越界、但当时没处理掉的持仓 / 挂单：脱离了格位映射，只能逐轮重试
        self._grid_orphans: set[int] = set()
        # 已停止网格交易但持仓仍保留（close_on_stop=False）
        self._grid_detached = False
        # 是否把网格终止价写进挂单的止损。
        # 「终止即清仓」（close_on_stop=True）时写：成交即带止损，节点断线期间
        # 网格仍受保护；「停止但保留持仓」（close_on_stop=False）时不写——
        # 那条配置的意思就是不清仓，挂上止损等于让券商替用户平仓。
        self._grid_sl_on_position = False
        # 券商端止损已经平掉某一格：网格终止价被打穿，整网该收了。
        # 节点断线期间也可能被券商平掉，重连后靠这个标记补上终止流程。
        self._grid_stop_hit = False
        self._reported_stuck: Optional[tuple[str, int]] = None
        self._mode_reject = self._template_mode_reject()
        # 信号级盈亏控制：仅加仓路径消费；次数是本任务内存态
        self._signal_pl = signal_pl.prepare_runtime(
            signal_pl.extract_config(self._rules),
        )
        # 分档止盈止损：订单构成或热推变化才重算；失败签名用来按保活间隔重试
        self._lot_sltp_sig: tuple = ()
        self._lot_sltp_dirty = True
        self._lot_sltp_fail_sig: Optional[tuple] = None
        self._lot_sltp_fail_at = 0.0
        self._lot_sltp_cross_blocked = False
        # 共同止盈/止损的落价：按方向记，现价越过它就要市价平仓。
        # 单独记一份是因为「越过目标价」是**价格事件**：仓位构成没变、价格冲过
        # 目标价时同样要立刻平仓，否则挂在盘上的手动单会在语境已变时成交。
        # 值：(止损价, 止盈价, 小数位)
        self._lot_sltp_levels: dict[str, tuple[float, float, int]] = {}
        # 止损配置指纹：(开关, |比例|)。比例或开关变了就要重算止损——
        # 与仓位构成是否变化无关。早期版本只看仓位构成，热推改比例时
        # 仓位没变，止损金额分支被短路，用户改的比例完全不生效。
        self._lot_sltp_sl_cfg_sig: Optional[tuple] = None
        # 止盈配置指纹：(开关, 批次1金额, 批次1门槛, 平仓方向)
        self._lot_sltp_tp_cfg_sig: Optional[tuple] = None
        # 手动分散仓在场时只写止损那条线的仓位签名（止盈听手动仓权威）
        self._lot_sltp_sl_only_sig: tuple = ()
        # 重连后的第一份持仓是已有单，不算新开仓，不重算止损
        self._lot_sltp_seed_existing = False
        # 各方向上一轮的总手数：用来识别「仓位减少」（指定价自有止损被打掉）
        self._lot_sltp_volume: dict[str, float] = {}
        # —— 出入金 → 止损重算 ——
        # 记下「当前止损是按多少余额算出来的」。余额变了才需要重算止损。
        # 重连时从 runtime 还原：节点重启后要知道这笔止损的基准余额。
        self._lot_sltp_sl_balance: Optional[float] = None
        raw_sl_balance = self._resume_runtime.get("sl_balance")
        if raw_sl_balance is not None:
            try:
                self._lot_sltp_sl_balance = float(raw_sl_balance)
            except (TypeError, ValueError):
                self._lot_sltp_sl_balance = None
        # 上一次看到的账户余额（用来发现变动）
        self._last_seen_balance: Optional[float] = None
        # 上一次探测出入金成交的时刻（节流用）
        self._balance_probe_at: float = 0.0
        # 已探测到的资金操作成交号游标：只把新出现的出入金当成新事件，
        # 否则每次轮询都会把同一笔出入金重复当成「刚刚入金」。
        self._balance_deal_cursor: int = 0
        # 是否已经做过首次探测（首次只登记游标，不追溯历史出入金）
        self._balance_deal_seeded: bool = False
        # 余额变动了（且确认是入金）→ 下一轮重算止损
        self._balance_dirty: bool = False
        # 手动分散仓：每种规则只挂一次；重连时优先用 runtime，其次用仓位 comment
        self._manual_fired: set[int] = set()
        # 各规则手动仓的在途限价单：键是规则类型，值是挂单快照（票号 / 手数 / 挂价）。
        # 挂出后节点就不盯价了，成交由终端撮合；这张单还在不在盘上要靠它记着，
        # 否则重连后会重复挂一张（挂两次就是双倍手数）。
        self._manual_pending: dict[int, dict] = {}
        # 手动单生命周期：规则类型 -> none / pending / filled / void。
        # FILLED 之后配置彻底锁定（客户说了「已成交之后不能再改」）；
        # PENDING 期间允许客户改参数，节点撤旧单重算重挂。
        self._manual_state: dict[int, str] = {}
        # 挂单被撤销的原因：规则类型 -> 撤销原因码（ladder_tp / replaced / closed / removed）。
        # 前端据此说人话（「配置已删除」和「阶梯止盈先到」不是一回事）。
        self._manual_off_reason: dict[int, str] = {}
        # 热推后要同步在途的手动挂单（撤旧单重算重挂）
        self._manual_resync = False
        # 分批未加完暂不开仓的提示每条规则只发一次
        self._manual_batch_logged: set[int] = set()
        raw_fired = self._resume_runtime.get("manual_fired")
        if isinstance(raw_fired, list):
            for item in raw_fired:
                try:
                    self._manual_fired.add(int(item))
                except (TypeError, ValueError):
                    continue
        # 止盈联动清仓：在场手动仓快照（重连从 runtime 还原，离线期间止盈也能补判）
        self._manual_open: dict[int, dict] = manual_scatter.parse_runtime_open(
            self._resume_runtime.get("manual_open"),
        )
        # 在途的手动限价单（重连从 runtime 还原）。离线期间这张单可能已经成交，
        # 重连后先对着真实持仓与挂单核对一遍再决定要不要重挂。
        self._manual_pending: dict[int, dict] = manual_scatter.parse_runtime_pending(
            self._resume_runtime.get("manual_pending"),
        )
        # 重连后还原手动单生命周期：在途挂单是 PENDING，在场手动仓是 FILLED
        for rule_type in self._manual_pending:
            self._manual_state[int(rule_type)] = manual_scatter.STATE_PENDING
        for rule_type in self._manual_open:
            self._manual_state[int(rule_type)] = manual_scatter.STATE_FILLED
        # 重连后还原挂单被撤销的原因（前端据此显示对应文案）
        raw_off = self._resume_runtime.get("manual_off_reason")
        if isinstance(raw_off, dict):
            for key, value in raw_off.items():
                try:
                    rule_type = int(key)
                except (TypeError, ValueError):
                    continue
                if rule_type in (RULE_TYPE_COUNTER, RULE_TYPE_TREND):
                    self._manual_off_reason[rule_type] = str(value or "")
        # 已消失、离场原因待确认的手动仓：成交历史可能晚一拍才写进来
        self._manual_gone: dict[int, dict] = {}
        # 手动仓在场时，它的止盈价是本魔术号所有仓位的止盈权威：
        # 键是规则类型，值是那一条手动仓的止盈价
        self._manual_tp_authority: dict[int, float] = {}
        # 重连：手动仓还在场时，它的止盈价仍是权威
        for rule_type, snap in self._manual_open.items():
            tp = _as_float(snap.get("tp"), 0.0)
            if tp > 0:
                self._manual_tp_authority[int(rule_type)] = tp
        # 指定价档位（price level）：在途挂单与已成交持仓。
        #
        # 重连后靠这两份快照还原：
        # - 在途挂单 → 不重复挂（重复挂 = 双倍手数）；
        # - 已成交持仓 → 「自有止损已锁定」（热推回执据此判 locked）。
        #
        # 两份快照都是「列表 of dict」，键是字符串（JSON 的限制）。
        for item in self._resume_runtime.get("price_pending") or []:
            if not isinstance(item, dict):
                continue
            try:
                ticket = int(item.get("ticket") or 0)
            except (TypeError, ValueError):
                continue
            if ticket > 0:
                self._price_pending[ticket] = dict(item)
        for item in self._resume_runtime.get("price_filled") or []:
            if not isinstance(item, dict):
                continue
            try:
                ticket = int(item.get("ticket") or 0)
            except (TypeError, ValueError):
                continue
            if ticket > 0:
                self._price_filled[ticket] = dict(item)
        # TradingView SMC 价位副本，以及本任务在本节点已经用过的记录
        self._smc: dict = {}
        self._smc_used: set[str] = set()
        raw_used = self._resume_runtime.get("smc_used")
        if isinstance(raw_used, list):
            for item in raw_used:
                text = str(item or "").strip()
                if text:
                    self._smc_used.add(text)
        self._last_market: Optional[MarketEvent] = None
        self._replay_market = False

    def _template_mode_reject(self) -> Optional[str]:
        """模版与快照规则对不上时的拒绝原因；一致或未知模版返回 None。"""
        template_id = str(self.strategy.get("template_id") or "").strip().lower()
        expected = _TEMPLATE_MODES.get(template_id)
        if expected is None or expected == self._mode:
            return None
        return (
            f"策略模版 {template_id} 需要 {expected} 执行路径，"
            f"但快照里没有启用中的对应规则"
        )

    @property
    def risk_sized(self) -> bool:
        """本任务是否走以损定量路径。"""
        return self._mode == _MODE_RISK_SIZED

    @property
    def is_grid(self) -> bool:
        """本任务是否走网格路径。"""
        return self._mode == _MODE_GRID

    @property
    def limit_entry(self) -> bool:
        """本任务是否走限价开仓（挂单在成交前只有挂单没有持仓）。"""
        return bool(self.risk_sized and self._risk_cfg and self._risk_cfg.is_limit_entry)

    @property
    def is_ai_add_on(self) -> bool:
        """本任务是否是模版1「AI智能加仓策略」（`tpl_1`）。

        模版1 有一条别的模版没有的规则：**没持仓就自动结束任务**。
        网格（`tpl_3`）空仓是正常运行态，以损定量（`tpl_2`）的限价开仓
        在成交前本来就没有持仓——两者都不能套用这条规则。
        """
        template_id = str((self.strategy or {}).get("template_id") or "").strip().lower()
        return template_id == _TEMPLATE_AI_ADD_ON

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self, *, resume: bool = False) -> None:
        self._task = asyncio.create_task(self._run(resume=resume))

    def request_stop(
        self, reason: str = "stop_command", *, detail: Optional[dict] = None,
    ) -> None:
        """请求终止；立刻唤醒事件等待，不必等下一轮采样。"""
        self._stopping = True
        self._stop_reason = reason
        if detail is not None:
            self._stop_detail = detail
        if self._sub is not None:
            self._sub.wake()

    def request_cancel_pending(self, *, reason: str = "leader_cancelled") -> None:
        """请求「只撤挂单 + 收口」（不平仓）。

        主节点撤掉了限价开仓的挂单，服务端把撤单同步到本节点：撤掉本任务魔术号下
        全部在途挂单，已成交的持仓保留，任务按 done 收口。
        与 `request_stop` 的区别：后者会平掉全部持仓。
        """
        if self._finished:
            return
        self._cancel_only = True
        self._cancel_only_tries = 0
        if reason:
            self._stop_reason = reason
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            # 收口不依赖行情事件，所以直接起一个独立任务立刻去撤：只靠唤醒的话，
            # `next_event` 又拿到一个合并过的空事件回到顶部，仍然会落进退避里
            # 白等一个周期（挂单等成交时本就没有新 tick，不能指望事件流推进）。
            self._cancel_task = loop.create_task(self._cancel_once_cancel_pending())
            sub = self._sub
            waker = getattr(sub, "wake", None)
            if waker is not None:
                waker()
            return
        # 没有运行中的循环（非异步调用方）：只置标志，由监控循环下一拍处理
        sub = self._sub
        if sub is not None:
            sub.wake()

    def request_cancel_batches(self, *, comments: list[str], reason: str = "leader_partial_cancel") -> None:
        """请求「撤掉指定档位的挂单」，任务**继续跑**（不平仓、不收口）。

        主节点只撤了 tpl_2 限价开仓的一部分挂单时，服务端把撤掉的档位 comment
        同步过来。跟单节点撤掉对应档位后就回到正常监控，已成交的持仓照常管理。
        与 `request_cancel_pending` 的区别：后者撤光全部挂单并按 done 收口。
        """
        if self._finished:
            return
        # 存**归一化键**（与服务端同口径）：服务端可能下发 `R3B0`，
        # 而本节点底仓挂单的原始备注是 `S{本节点task_id}`。
        # 统一成归一化键后，两边才能对上。
        wanted = {
            _normalize_cancel_comment(c) for c in comments or []
        }
        wanted.discard("")
        if not wanted:
            return
        self._cancel_batch_comments |= wanted
        if reason:
            self._stop_reason = reason
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and self._cancel_batch_task is None:
            self._cancel_batch_task = loop.create_task(self._cancel_once_cancel_batches())
        sub = self._sub
        waker = getattr(sub, "wake", None)
        if waker is not None:
            waker()

    async def _cancel_once_cancel_batches(self) -> None:
        """独立协程撤掉指定档位的挂单；撤不干净就退避重试。"""
        try:
            while self._cancel_batch_comments:
                if self._finished or self._task is None or self._task.done():
                    return
                try:
                    await self._cancel_batches_and_continue()
                except Exception:  # noqa: BLE001
                    logger.warning("task %s partial cancel failed", self.task_id, exc_info=True)
                if not self._cancel_batch_comments:
                    break
                await asyncio.sleep(_CANCEL_ONLY_RETRY_SEC)
        except asyncio.CancelledError:
            raise
        finally:
            self._cancel_batch_task = None

    async def _cancel_batches_and_continue(self) -> None:
        """撤掉 `_cancel_batch_comments` 里的挂单；撤干净的档位从待撤集合移除。

        幂等：目标档位已成交 / 已不在盘上时视为完成（不报错、不平仓）。
        """
        if not self._cancel_batch_comments:
            return
        try:
            pending = await self._exec(self._mt5.pending_orders_by_magic, self.magic)
        except Exception as e:  # noqa: BLE001
            logger.debug("task %s partial cancel: pending orders unreadable: %s", self.task_id, e)
            return
        # 比对必须走**归一化**口径（与服务端一致）：
        # 服务端下发的档位键可能是归一化后的 `R3B0`（对应本节点底仓备注
        # `S{本节点task_id}`），拿原始备注去比就永远配不上 ——
        # 撤单会被当成「没有可撤的挂单」而悄悄丢掉。
        wanted = {
            _normalize_cancel_comment(c) for c in self._cancel_batch_comments
        }
        wanted.discard("")
        targets = [
            o for o in (pending or [])
            if _normalize_cancel_comment((o or {}).get("comment")) in wanted
        ]
        if not targets:
            logger.info(
                "task %s partial cancel done (comments=%s, no pending left)",
                self.task_id, sorted(self._cancel_batch_comments),
            )
            self._cancel_batch_comments.clear()
            return
        still: list[str] = []
        for order in targets:
            ticket = int(order.get("ticket") or 0)
            if not ticket:
                continue
            try:
                res = await self._exec(self._mt5.cancel_order, ticket)
            except Exception as e:  # noqa: BLE001
                logger.warning("task %s cancel batch ticket %s failed: %s", self.task_id, ticket, e)
                res = None
            if not (res or {}).get("success"):
                still.append(_normalize_cancel_comment(order.get("comment")))
        # 复查：撤单回执说成功不代表盘上真没了（券商延迟），再读一次
        if still:
            try:
                left = await self._exec(self._mt5.pending_orders_by_magic, self.magic)
            except Exception:  # noqa: BLE001
                left = None
            if left is not None:
                live = {
                    _normalize_cancel_comment((o or {}).get("comment"))
                    for o in left
                }
                still = [c for c in still if c in live]
        if still:
            # 剩下的用**归一化键**回填（`_cancel_batch_comments` 里存的就是键）
            self._cancel_batch_comments = set(still)
            logger.warning(
                "task %s partial cancel: %d order(s) left, retry in %.0fs",
                self.task_id, len(still), _CANCEL_ONLY_RETRY_SEC,
            )
            return
        logger.info(
            "task %s partial cancel done (cancelled=%d, task continues)",
            self.task_id, len(targets),
        )
        self._cancel_batch_comments.clear()

    async def _cancel_once_cancel_pending(self) -> None:
        """独立协程执行一次撤单收口；撤不干净就退避重试，直到成功或任务结束。"""
        try:
            while not await self._cancel_pending_and_finish():
                if self._finished or self._task is None or self._task.done():
                    return
                await asyncio.sleep(_CANCEL_ONLY_RETRY_SEC)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("task %s cancel-pending failed", self.task_id)
        finally:
            # 收口完成（或放弃）后唤醒监控循环，让它回到顶部执行收尾
            sub = self._sub
            waker = getattr(sub, "wake", None)
            if waker is not None:
                waker()

    async def _drain_monitor(self) -> None:
        """挂单收口完成后的收尾：等撤单任务结束，再把监控循环退掉。

        为什么不能直接 `return`：`_run` 的 `finally` 会取消监控任务；撤单任务如果
        挂在同一个循环里会被一起取消，撤到一半的单就留在盘上了。撤单任务独立
        （`self._cancel_task`），这里等它结束再退出。
        """
        task = self._cancel_task
        if task is not None and not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # 监控循环自己被取消（节点断线）：撤单任务继续跑，重连后恢复
                raise
            except Exception:  # noqa: BLE001
                logger.debug("task %s cancel task failed", self.task_id, exc_info=True)
        # 停止流程兜底：撤单成功后 _finished 已置位，这里只处理「还在平仓」的情况
        while self._stopping and not self._finished:
            if await self._close_all():
                return
            await asyncio.sleep(_CANCEL_ONLY_RETRY_SEC)

    def cancel(self) -> None:
        """连接断开时只取消本地循环，不上报结束——持仓还在，等重连后恢复。"""
        if self._task and not self._task.done():
            self._task.cancel()

    @property
    def _rules(self) -> list[dict]:
        """当前生效的规则列表。

        判定侧（加仓判定、限价挂单、手动仓）统一从这里取规则，
        保证同一拍里读到的是同一份配置——热推换快照时不会读到半新半旧。
        """
        return self.strategy.get("rules") or []

    def apply_strategy(self, snapshot: dict) -> bool:
        """热推规则快照：只接受仍走加仓路径的更新，拒绝运行中切网格 / 以损定量。

        返回 True 表示配置已生效（整体或部分生效）；False 表示被拒
        （版本倒退 / 模式切换 / 任务已收口），此时运行态未变。
        """
        outcome = self.apply_strategy_detailed(snapshot)
        return outcome.get("result") != "rejected"

    def apply_strategy_detailed(
        self, snapshot: dict, *, config_version: Optional[int] = None,
    ) -> dict:
        """热推规则快照并给出逐字段结论。

        返回 {"result": "applied"|"partial"|"rejected", "fields": [...]}：
        - result 为 applied   —— 全部字段已采纳
        - result 为 partial   —— 有字段被冻结或不生效，但整体可用
        - result 为 rejected  —— 版本倒退 / 模式切换，运行态未变
        """
        if self._stopping or self._finished:
            return {"result": "rejected", "fields": [{
                "field": "-",
                "status": "locked",
                "message": "任务已收口，不再接受配置更新",
            }]}
        snap = dict(snapshot) if isinstance(snapshot, dict) else {}

        # 版本门：更旧的配置直接丢弃（乱序到达的迟到包）
        if config_version is not None and self._applied_version is not None:
            if int(config_version) < int(self._applied_version):
                logger.warning(
                    "task %s refuse stale strategy_update: %s < %s",
                    self.task_id, config_version, self._applied_version,
                )
                return {"result": "rejected", "fields": [{
                    "field": "config_version",
                    "status": "locked",
                    "old": self._applied_version,
                    "new": int(config_version),
                    "message": "配置版本过旧，已丢弃",
                }]}

        grid_rule = grid_trading.pick_grid_rule(snap.get("rules"))
        risk_rule = (
            None if grid_rule
            else risk_sizing.pick_risk_sized_rule(snap.get("rules"))
        )
        new_mode = (
            _MODE_GRID if grid_rule
            else (_MODE_RISK_SIZED if risk_rule else _MODE_ADD_ON)
        )
        if self._mode != _MODE_ADD_ON or new_mode != _MODE_ADD_ON:
            logger.warning(
                "task %s refuse strategy_update: running %s, incoming %s",
                self.task_id, self._mode, new_mode,
            )
            return {"result": "rejected", "fields": [{
                "field": "-",
                "status": "locked",
                "message": (
                    f"运行中模式为加仓，不接受切换到"
                    f"{'网格' if new_mode == _MODE_GRID else '以损定量'}"
                ),
            }]}

        # 逐字段结论（纯逻辑，可单测）。锁定 / 冻结的字段保留旧值。
        fields, effective = strategy_reconcile.reconcile_snapshot(
            self.strategy, snap,
            added_by_rule=dict(self.add_counts),
            closed_rules=self._closed_rule_types(),
            manual_locked=self._manual_locked_rule_types(),
            manual_pending=self._manual_pending_rule_types(),
            price_locked=self._price_locked_levels(),
        )
        result = strategy_reconcile.summarize(fields)

        # 生效快照：锁定 / 冻结的字段已保留旧值。
        # 深拷贝是为了让运行态与 reconcile 的入参互不影响——
        # 判定侧每拍都会读 self._rules，不能被外部中途改掉。
        self.strategy = _deep_copy_snapshot(effective)
        if config_version is not None:
            self._applied_version = int(config_version)
        # 次数型盈亏比：热推时沿用运行态已消耗的次数，不「复活」。
        # 只有监控方式从「循环」切成「指定次数」时才按新上限重新起算。
        prev_mode = str(
            (self._signal_pl.get(signal_pl.RULE_FLOAT_PL_RATIO) or {}).get("monitor_mode") or ""
        )
        keep_remaining = signal_pl.float_pl_remaining(self._signal_pl)
        new_cfg = signal_pl.extract_config(self._rules)
        new_mode = str(
            (new_cfg.get(signal_pl.RULE_FLOAT_PL_RATIO) or {}).get("monitor_mode") or ""
        )
        if new_mode != signal_pl.MONITOR_TIMES or prev_mode != signal_pl.MONITOR_TIMES:
            keep_remaining = None  # 监控方式变了：从头起算
        self._signal_pl = signal_pl.prepare_runtime(new_cfg, keep_remaining=keep_remaining)
        # 止盈金额是按「当前手数命中的档位」算的：改了任意一档的门槛或金额，
        # 命中的档位可能变 → 止盈价要重算（`lot_pl_cfg_sig` 已覆盖全部档位）。
        self._lot_sltp_dirty = True
        self._lot_sltp_fail_at = 0.0
        self._metric_specs = None
        self._live_specs = None
        self._counter_resync = True
        # 热推后立刻做一次加仓对齐：扩容时不等价格触发就续挂下一档逆势限价，
        # 顺势也按新参数立刻判一次。缩容时对齐会把在途限价单撤掉。
        self._add_align_pending = True
        # 手动单可能在盘上：热推改了参数就撤旧单重算重挂（下一拍执行，
        # 那时才有真实持仓可用来反推手数）
        self._manual_resync = True
        if self._sub is not None:
            self._sub.wake()
        logger.info(
            "task %s strategy snapshot updated (version %s, result %s)",
            self.task_id, self._applied_version, result,
        )
        return {"result": result, "fields": fields}

    async def send_update_ack(
        self, outcome: dict, *, config_version: Optional[int] = None,
    ) -> None:
        """把热推的逐字段结论发回服务端。

        回执走与进度上报同一条通道（服务端按 type 分流落任务事件）。
        """
        result = str((outcome or {}).get("result") or "applied")
        fields = list((outcome or {}).get("fields") or [])
        payload = {
            "type": "strategy_update_ack",
            "data": {
                "task_id": self.task_id,
                "magic": self.magic,
                "config_version": config_version,
                "result": result,
                "fields": fields,
                # 顺带带上加仓进度：用户刚改完配置就能在回执里看到
                # 「现在第几批、还能再加几笔」
                "progress": self._add_progress(),
            },
        }
        try:
            await self._send(payload)
        except Exception as e:  # noqa: BLE001
            logger.warning("task %s strategy_update_ack failed: %s", self.task_id, e)
        if result != "applied":
            logger.info(
                "task %s strategy_update %s: %s",
                self.task_id, result,
                "; ".join(str(f.get("message") or "") for f in fields),
            )

    def apply_smc(self, smc: dict) -> bool:
        """整体替换本任务的 SMC 价位副本。已用记录不随副本清空。"""
        if self._stopping or self._finished or self._mode != _MODE_ADD_ON:
            return False
        self._smc = dict(smc) if isinstance(smc, dict) else {}
        if self._sub is not None:
            self._replay_market = True
            self._sub.wake()
        logger.info(
            "task %s smc snapshot updated (%s level(s))",
            self.task_id, len(self._smc.get("levels") or []),
        )
        return True

    @property
    def done(self) -> bool:
        return self._task is None or self._task.done()

    def status_dict(self) -> dict:
        """供本机 /status 只读快照；不触发交易逻辑。"""
        return {
            "task_id": self.task_id,
            "magic": self.magic,
            "group_id": self.group_id,
            "signal_id": self.signal_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "mode": self._mode,
            "stopping": self._stopping,
            "finished": self._finished,
            "grid_detached": self._grid_detached,
            "opened": self._opened,
            "add_count": self.add_count,
            "add_counts": dict(self.add_counts),
            "total_orders": self.total_orders,
            "total_volume": self.total_volume,
            "done": self.done,
            "started_at": self._started_at,
            "template_id": str((self.strategy or {}).get("template_id") or ""),
        }

    # ------------------------------------------------------------------
    # 事件循环
    # ------------------------------------------------------------------
    async def _run(self, *, resume: bool) -> None:
        if self._mode_reject:
            logger.warning("task %s strategy mismatch: %s", self.task_id, self._mode_reject)
            await self._emit_progress(
                "error", phase="failed",
                message=f"策略无法执行：{self._mode_reject}",
                detail={"kind": "strategy_rule_missing", "reason": self._mode_reject},
            )
            await self._finish("failed", f"strategy_rule_missing: {self._mode_reject}")
            return
        sub = self._hub.subscribe(
            symbol=self.symbol, magic=self.magic, direction=self.direction,
            hold_when_empty=self.is_grid,
            # 网格全程靠挂单活着：必须盯盘上的在途单，才能认出「成交了」与
            # 「被撤了」的区别，也才能在平移后把旧单撤掉重挂。
            track_orders=self.limit_entry or self.is_grid,
        )
        # 只有模版1「AI智能加仓」是「没持仓就结束任务」：
        # 即使从没观察到过持仓也要能收口，否则首单成交后被立刻平掉的
        # 任务会一直挂着。其它模版保持默认（先观察到持仓才谈得上全平）。
        #
        # 这里直接改订阅对象的字段而不改 subscribe() 的签名：
        # 订阅契约被各个测试替身（FakeHub）实现过，加参数会让它们全部失效。
        if self.is_ai_add_on:
            sub.finish_on_empty = True
        self._sub = sub
        try:
            if not resume:
                if not await self._open_first():
                    return
            else:
                # 恢复场景：首单早已成交，按现有持仓续跑，计数待首个事件重建
                self._opened = True
                self._resumed = True
                self._seed_pending = True
                self._lot_sltp_seed_existing = True
                await self._emit_progress("resume", phase="running")

            while True:
                if self._stopping and await self._close_all():
                    return
                if self._cancel_only or self._cancel_task is not None:
                    break
                event = await sub.next_event()
                if event is None:
                    logger.info("task %s subscription closed, monitor exits", self.task_id)
                    return
                if self._stopping:
                    # 停止流程还没平干净：回到开头重试，期间不再交易
                    continue
                if self._cancel_only or self._cancel_task is not None:
                    break
                if await self._on_event(event):
                    return
            await self._drain_monitor()
        except asyncio.CancelledError:
            logger.info("task %s monitor cancelled (will resume on reconnect)", self.task_id)
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception("task %s runner crashed: %s", self.task_id, e)
            residual = len(await self._magic_positions() or []) + len(
                await self._magic_orders() or []
            )
            if residual:
                # 持仓或挂单还在就不能报终态，否则服务端会释放占位、这批单再没人负责
                await self._finish("faulted", f"runner_error: {e}", residual=residual)
            else:
                await self._finish("failed", f"runner_error: {e}")
        finally:
            self._hub.unsubscribe(sub)
            self._sub = None

    async def _on_event(self, event: MarketEvent) -> bool:
        """处理一个事件；返回 True 表示任务已收口。"""
        if self._cancel_only:
            # 撤单收口等待期间（撤不干净在重试）不处理行情，避免又挂出新的单
            return False
        if event.kind == WAKE:
            # SMC 推送重放上一口价，顺势和逆势一起再判。
            # 规则热推只改逆势限价，不重放顺势，避免同一口价连加。
            resync = self._counter_resync
            self._counter_resync = False
            # 热推后要同步在途的手动挂单（撤旧单 / 撤掉已删掉的手动单）。
            # 这一步不能等下一轮真实 tick：行情静止时（周末 / 挂单等成交）根本
            # 没有新 tick，客户保存后撤单会一直排队到下一次开市。
            if self._manual_resync and self._last_market is not None:
                self._manual_resync = False
                await self._sync_manual_pending_on_update(
                    list(self._last_market.positions),
                )
            if self._replay_market:
                self._replay_market = False
                event = self._last_market
                if event is None:
                    return False
            elif resync and self._last_market is not None:
                await self._sync_counter_limit(
                    self._last_market, list(self._last_market.positions),
                )
                # 扩容后不等价格触发：立刻按新配置对齐一次加仓。
                # 行情静止时（周末 / 挂单等成交）没有新 tick，等下一口价才对齐
                # 会让用户以为配置没生效。
                if self._add_align_pending:
                    await self._align_adds_after_update(
                        self._last_market, list(self._last_market.positions),
                    )
                return False
            else:
                return False
        elif event.kind not in (STALE, GONE):
            self._last_market = event
        if event.kind == STALE:
            # 这一轮读不到持仓：绝不能据此判定已全平，等下次成功采样
            logger.debug("task %s positions unreadable, hold judgement", self.task_id)
            return False
        if event.kind == GONE:
            if self.is_grid:
                # 网格空仓是常态；hub 已不会发 GONE，这里做双重保险
                return False
            if not self._opened:
                return False
            if self.is_ai_add_on:
                # 模版1「AI智能加仓」：没持仓就结束任务。
                # 走统一判定：hub 的 GONE 是「连续多轮读不到持仓」的确认，
                # 但「从没观察到过持仓」时（GONE 由 finish_on_empty 触发）
                # 还要过宽限期，避免把刚下的首单误判成已平光。
                return await self._maybe_finish_on_empty(
                    list(event.positions), confirmed=True,
                )
            # 收口前最后一次确认账本可信：断联时 positions_get 可能**成功**返回
            # 空集合，那是「读不到在线账户」的假象，不是「已平光」。不确认就收口，
            # 会把还活着的仓位判成已清空（真实发生过：断联 1 秒 → 任务报 done /
            # positions_cleared，而 MT5 里仓位原封不动）。宁可多等几轮。
            if not await self._books_trustworthy():
                logger.warning(
                    "task %s gone but link untrusted, keep waiting", self.task_id,
                )
                return False
            # 默认 positions_cleared 时查成交历史，区分止损 / 止盈 / 人工
            if self._stop_reason == close_reason.DEFAULT_CLEAR_REASON:
                await self._resolve_passive_close_reason()
            # 持仓没了，盘上残留的挂单必须全部撤掉。
            #
            # 关键场景：手动分散仓挂单还没成交，行情直接拉回打到阶梯止盈点，
            # 券商按仓位上的止盈把持仓平掉了。手动挂单不在 positions 里，
            # 市价平仓 / 券商平仓都碰不到它——不撤的话它就留在盘上变成孤儿单，
            # 任务收口后没人再监控它，它随时可能在不该成交的时候成交。
            #
            # 撤不干净就不报终态：交给停止流程（_close_all）重试，
            # 绝不带着残留挂单收口。
            if not await self._cleanup_pending_before_finish(reason=self._stop_reason):
                self._stopping = True
                return False
            await self._finish("done", self._stop_reason)
            return True

        positions = list(event.positions)
        self._pending_orders = len(event.orders)
        if positions and self.is_ai_add_on:
            # 终端里真的见到过这个任务的持仓了。
            # 记下来是为了区分「持仓归零（已平光）」和「还没反映到终端」：
            # 只有确认见过持仓，之后读到空仓才谈得上收口。
            self._saw_position = True
            # 之前记着的空仓轮数作废：刚才这拍是有持仓的
            self._empty_streak = 0
        if self.limit_entry and positions and not self._opened:
            # 挂单成交了：此刻才算真正开仓，之后无持仓无挂单就可以判收口
            self._opened = True
            await self._emit_limit_filled(positions)

        # 限价任务恢复时挂单可能还没成交，此刻没有持仓可供重建计划，
        # 保留 seed 标记等真正进场后再重建，否则计划会永远缺失
        if self._seed_pending and not (self.limit_entry and not positions):
            self._seed_from_positions(positions)
            if self.risk_sized:
                await self._risk_rebuild_plan(positions, event.point)
            elif self.is_grid:
                await self._grid_rebuild(positions, list(event.orders))

        if self.is_grid:
            if await self._grid_advance(event, positions):
                return True
        elif not positions:
            # 模版1「AI智能加仓」：没持仓就结束任务，并撤掉盘上的残留挂单。
            # 放在最前面：这条规则优先于底仓没了之后的其它处理。
            if await self._maybe_finish_on_empty(positions):
                return True
            if self.limit_entry:
                # 挂单未成交期间也要把上次没挂上的档补齐，否则要等成交后才补
                if await self._risk_advance(event, positions):
                    return False
                if time.time() - self._last_report >= self.report_interval:
                    # 挂单还在等成交：照常心跳，让后台看得出任务在途而不是卡死
                    await self._emit_progress("heartbeat", phase="running")
            else:
                # 底仓没了（在盘上的手动挂单不在 positions 里，平仓平不到它）：
                # 语境已经变了，手动单不能再挂着——撤掉并作废。
                await self._void_manual_pending(
                    manual_scatter.OFF_CLOSED, positions=positions,
                )
            return False
        elif self.risk_sized:
            if await self._risk_advance(event, positions):
                return False
        else:
            # 客户在 MT5 里手动出入金 → 余额变了 → 止损要跟着重算。
            # 放在热推同步之前：探测到入金后，这一拍的重算就能带上新余额。
            await self._probe_balance()
            # 指定价档位：认成交 / 认消失。
            # **必须在 `_lot_sltp_sync` 之前**：自有止损被打掉的判定要靠它，
            # 认晚一拍就会漏掉那一拍的 TP/SL 重算。
            await self._observe_price_level_fills(positions)
            # 热推后同步在途的手动挂单：客户改了参数就撤旧单重算重挂。
            # 放在成交判定之前：撤单后这一拍不再挂，等下一拍重新走挂单路径。
            if self._manual_resync:
                self._manual_resync = False
                await self._sync_manual_pending_on_update(positions)
            # 先看手动限价单有没有成交：成交了要把止盈价同步给全部持仓
            if await self._observe_manual_pending_fills(event, positions):
                # 刚成交，本拍不再走分批加仓（成交的手数要按新仓位重算）
                return False
            linked = await self._manual_tp_linkage(event, positions)
            if linked is not None:
                return linked == "done"
            if self._manual_authority_tp() is not None:
                # 手动仓的止盈价是本魔术号所有仓位的止盈权威：
                # 不再让分档手数盈亏那套反推的共同止盈来改单，只对齐到手动仓的 TP
                await self._align_positions_to_manual_tp(positions, event)
                # 止盈听手动仓的，止损仍然按盈亏比 × 余额算——早期版本在这里
                # 把整条止损线跳过了，加仓收口阶段止损热推完全失效。
                await self._lot_sltp_sync_sl(event, positions)
            else:
                lot_result = await self._lot_sltp_sync(event, positions)
                if lot_result == "done":
                    return True
                if lot_result == "hit":
                    return False
            report_due = time.time() - self._last_report >= self.report_interval
            filtered = manual_scatter.exclude_manual(positions)
            metrics, lives = await self._read_bars()
            if filtered:
                ctx = self._ctx(event, filtered)
                ctx.bar_metrics = metrics
                ctx.bar_live = lives
                # 逆势走限价，市价判定只留给顺势。
                # 手动分散仓开过的那条规则已经收口，不再加仓。
                open_types = self._open_rule_types()
                if RULE_TYPE_TREND in open_types:
                    decision = evaluate(
                        self._rules or [], ctx,
                        rule_types=(RULE_TYPE_TREND,),
                    )
                    if decision is not None:
                        await self._add_position(decision, positions)
            # 顺势加仓先做完，再判手动分散仓：手动仓要求本规则的分批已加满，
            # 同拍刚加满时就能开，不必再等下一拍
            opened_manual = await self._maybe_open_manual_scatter(event, positions)
            await self._sync_counter_limit(event, positions, metrics, lives)
            if opened_manual:
                return False
            # 热推后的加仓对齐：扩容时立刻续挂下一档，缩容时立刻撤掉在途限价单。
            # 放在最后：顺势刚加过仓时，对齐再判一次会重复加。
            if self._add_align_pending:
                await self._align_adds_after_update(event, positions)
            if report_due:
                await self._emit_progress("heartbeat", phase="running", positions=positions)
            return False

        if time.time() - self._last_report >= self.report_interval:
            await self._emit_progress("heartbeat", phase="running", positions=positions)
        return False

    def _bar_metric_specs(self) -> list[tuple[str, str]]:
        """扫策略快照，收集需要读 K 线的 (指标, 周期) 组合。

        规则在任务期内不变，所以只解析一次；没有 ATR / 波幅档位时结果为空，
        整条 K 线读取链路都不会被触发。
        """
        if self._metric_specs is not None:
            return self._metric_specs
        specs: list[tuple[str, str]] = []
        for rule in self._rules or []:
            if not isinstance(rule, dict) or not rule.get("batch_enabled"):
                continue
            for level in rule.get("batch_levels") or []:
                if not isinstance(level, dict):
                    continue
                calc_type = str(level.get("calc_type") or "").strip().lower()
                if calc_type not in CALC_BAR_TYPES:
                    continue
                spec = (calc_type, str(level.get("timeframe") or "").strip().upper())
                if spec[1] and spec not in specs:
                    specs.append(spec)
        self._metric_specs = specs
        return specs

    def _live_range_specs(self) -> list[tuple[str, float]]:
        """扫策略快照，收集需要「实时波幅」的 (周期, 重检间隔) 组合。

        只有开启了「波幅纳入当前 K 线」的档位才需要；这些档位走一次读取
        （pos=0）同时拿到基线与实时，不再走只读已收盘的旧路径——否则两者
        不是同一次读取，K 线收盘的瞬间有效波幅会塌陷。
        """
        if self._live_specs is not None:
            return self._live_specs
        specs: list[tuple[str, float]] = []
        for rule in self._rules or []:
            if not isinstance(rule, dict) or not rule.get("batch_enabled"):
                continue
            if int(rule.get("type") or RULE_TYPE_COUNTER) != RULE_TYPE_COUNTER:
                continue  # 顺势强制关闭
            for level in rule.get("batch_levels") or []:
                if not isinstance(level, dict):
                    continue
                if not range_adapt_enabled(level):
                    continue
                tf = str(level.get("timeframe") or "").strip().upper()
                if not tf:
                    continue
                refresh = max(1.0, float(level.get("range_live_refresh") or 5.0))
                spec = (tf, refresh)
                if spec not in specs:
                    specs.append(spec)
        self._live_specs = specs
        return specs

    async def _read_bar_metrics(self) -> dict[str, float]:
        """判定前预取 ATR / 波幅。取值走 MarketHub 的按周期缓存，不会每轮都读 K 线。

        开启了「波幅纳入当前 K 线」的档位不在这里取值——它们由
        _read_live_ranges 单独读（基线与实时必须同源）。
        """
        live_timeframes = {tf for tf, _ in self._live_range_specs()}
        specs = [
            spec for spec in self._bar_metric_specs()
            if not (spec[0] == CALC_RANGE and spec[1] in live_timeframes)
        ]
        if not specs:
            return {}
        metrics: dict[str, float] = {}
        for metric, timeframe in specs:
            value = await self._hub.bar_metric(self.symbol, timeframe, metric)
            if value > 0:
                metrics[metric_key(metric, timeframe)] = value
        return metrics

    async def _read_live_ranges(self) -> tuple[dict[str, float], dict[str, float]]:
        """读取需要实时口径的波幅档位，返回 (基线表, 实时表)。

        一次读取同时拿到两者：分开读的话，K 线收盘的瞬间实时值归零而基线
        还停留在旧缓存，有效波幅会从 200 塌回 50，限价单被猛地拉回来成交在最低点。
        """
        specs = self._live_range_specs()
        if not specs:
            return {}, {}
        baselines: dict[str, float] = {}
        lives: dict[str, float] = {}
        for timeframe, refresh in specs:
            baseline, live = await self._hub.bar_range_pair(
                self.symbol, timeframe, refresh=refresh,
            )
            if baseline > 0:
                baselines[metric_key(CALC_RANGE, timeframe)] = baseline
                lives[metric_key(CALC_RANGE, timeframe)] = live
        return baselines, lives

    async def _read_bars(self) -> tuple[dict[str, float], dict[str, float]]:
        """预取本拍判定需要的全部 K 线指标，返回 (基线表, 实时表)。

        基线表含 ATR 与未开启实时的波幅档位；实时表只含开启了「波幅纳入
        当前 K 线」的档位（其基线也一并给出，两者同源）。
        """
        metrics = await self._read_bar_metrics()
        baselines, lives = await self._read_live_ranges()
        metrics.update(baselines)
        return metrics, lives

    def _ctx(self, event: MarketEvent, positions: list[dict]) -> PositionCtx:
        """加仓判定上下文：顺势取最近一笔；逆势取不利方向最深开仓价（通常即首仓）。"""
        latest = max(positions, key=lambda p: (p.get("time") or 0, p.get("ticket") or 0))
        opens = [_as_float(p.get("price_open")) for p in positions]
        counted = count_adds_by_rule(positions)
        merged = {
            RULE_TYPE_COUNTER: max(
                self.add_counts.get(RULE_TYPE_COUNTER, 0),
                counted.get(RULE_TYPE_COUNTER, 0),
            ),
            RULE_TYPE_TREND: max(
                self.add_counts.get(RULE_TYPE_TREND, 0),
                counted.get(RULE_TYPE_TREND, 0),
            ),
        }
        return PositionCtx(
            direction=self.direction,
            position_count=len(positions),
            base_volume=self.base_volume,
            base_price=_as_float(latest.get("price_open")),
            counter_base_price=counter_anchor_price(self.direction, opens),
            price=event.price,
            point=event.point,
            add_count=sum(merged.values()),
            add_counts=merged,
            smc=self._smc,
            smc_used=set(self._smc_used),
            closed_rules=self._closed_rule_types(),
        )

    async def _read_balance(self) -> Optional[float]:
        """读账户余额；失败返回 None，本拍跳过信号盈亏判定以免误平。"""
        try:
            acct = dict(await self._exec(self._mt5.account_info) or {})
        except Exception:  # noqa: BLE001
            logger.debug("task %s read account_info failed", self.task_id, exc_info=True)
            return None
        try:
            bal = float(acct.get("balance") or 0)
        except (TypeError, ValueError):
            return None
        return bal

    async def _probe_balance(self) -> None:
        """探测账户余额变动；确认是入金就标脏，触发止损重算。

        **只认「出入金等资金操作」**：余额数字变了可能是两种原因 ——
        客户出入金（本金变了，止损要跟着重算），或者平仓结算（只是把浮动
        盈亏转成已实现，本金没变，止损不该动）。两者光看 balance 分不出来，
        必须去看成交的 `deal_type`。

        **出金保留旧 SL 不动**：客户把钱提走时，收紧止损等于把仓位推进
        更危险的价位；放宽止损又超出了客户现在的本金承受范围。两种都不是
        客户想要的，所以出金这一侧什么都不做 —— 止损维持客户设好时的那个值。
        （客户想改止损，走热推改比例那条路。）

        **重连后不追溯**：节点离线期间发生的出入金，重连后第一次探测到的
        余额已经变了，但那时止损是按旧余额算的。这里不把「探测之前就存在
        的出入金」当成新事件，避免节点一上线就把止损推到一个客户没预期的
        位置。首次探测时只登记游标，不标脏。
        """
        now = time.time()
        if now - self._balance_probe_at < _BALANCE_PROBE_INTERVAL_SEC:
            return
        self._balance_probe_at = now
        balance = await self._read_balance()
        if balance is None:
            return
        previous = self._last_seen_balance
        self._last_seen_balance = balance
        fresh = await self._read_new_funding_deals()
        if not fresh:
            return
        delta = signal_pl.funding_balance_delta(fresh)
        if delta > 0:
            self._balance_dirty = True
            logger.info(
                "task %s funding deposit %.2f detected (balance %s -> %.2f), "
                "stop loss will be recalculated",
                self.task_id, delta,
                "?" if previous is None else f"{previous:.2f}", balance,
            )
        elif delta < 0:
            # 出金：保留旧 SL 不动（口径见文档字符串）
            logger.info(
                "task %s funding withdrawal %.2f detected (balance %s -> %.2f), "
                "stop loss left unchanged",
                self.task_id, -delta,
                "?" if previous is None else f"{previous:.2f}", balance,
            )

    async def _read_new_funding_deals(self) -> list[dict]:
        """取游标之后新出现的资金操作成交（出入金等）。

        首次调用只登记游标并返回空列表：那之前的出入金不是「刚刚发生」的，
        不能拿来触发止损重算（见 `_probe_balance` 的说明）。

        读不到成交（异常）时返回空列表：宁可漏一次重算，也不能把平仓结算
        误判成入金 —— 那会让止损在「仓位已经走了」之后被推到别的位置。
        """
        reader = getattr(self._mt5, "balance_operations_since", None)
        if reader is None:
            # 旧版客户端没有这个能力：等价于「读不到」，不标脏
            return []
        server_now = await self._server_now()
        if server_now is None:
            return []
        since = server_now - _BALANCE_PROBE_LOOKBACK_SEC
        try:
            deals = await self._exec(reader, float(since))
        except Exception:  # noqa: BLE001
            logger.debug(
                "task %s balance operations read failed", self.task_id, exc_info=True,
            )
            return []
        if not isinstance(deals, list):
            return []
        rows = [d for d in deals if isinstance(d, dict)]
        if not self._balance_deal_seeded:
            # 首次：登记游标，不追溯
            self._balance_deal_seeded = True
            if rows:
                self._balance_deal_cursor = max(
                    int(d.get("deal_id") or 0) for d in rows
                )
            return []
        # 只看游标之后的新成交：同一笔出入金不能反复当成「刚刚入金」，
        # 否则每次探测都会重新标脏，止损会被反复重算。
        fresh = [
            d for d in rows
            if int(d.get("deal_id") or 0) > int(self._balance_deal_cursor)
        ]
        if fresh:
            # 游标推进到本批最大成交号
            self._balance_deal_cursor = max(
                int(d.get("deal_id") or 0) for d in fresh
            )
        return fresh

    async def _server_now(self) -> Optional[float]:
        """当前时刻（**服务器钟面域**）。

        成交的 `time` 与 `deal_cursor` 的 `since_ts` 都是服务器钟面，
        比真实 UTC 快 offset 秒。查资金操作成交用的起点必须落在同一时钟域，
        否则窗口整体错位 —— 错到之后就会漏掉那笔出入金。
        """
        offset: Optional[int] = None
        try:
            offset = await self._exec(self._mt5.server_time_offset_sec)
        except Exception:  # noqa: BLE001
            offset = None
        if offset is None:
            return None
        return time.time() + float(offset)

    def _sl_cfg_sig(self) -> tuple:
        """止损配置指纹：(开关, |比例|)。

        比例或开关变了就要重算止损——与仓位构成是否变化无关。
        余额不进指纹：余额变化不重算止损是既有口径。
        """
        ratio = abs(signal_pl.float_pl_ratio_value(self._signal_pl))
        return (signal_pl.float_pl_enabled(self._signal_pl), round(ratio, 6))

    def _lot_pl_tiers(self) -> dict:
        """当前的信号分档配置（`{enabled, tiers, close_action}`）。

        止盈金额按**每个方向当前总手数命中的档位**取（`signal_pl.tier_amount_for_lot`），
        所以要传的是**整份档位配置**，不是某一个标量金额。
        """
        rule = self._signal_pl.get(signal_pl.RULE_LOT_PL_TIERS)
        return dict(rule) if isinstance(rule, dict) else {}

    def _price_locked_levels(self) -> set[tuple[int, int]]:
        """**已成交**的指定价档位：(规则类型, 档位下标)。

        成交的档位：入场价 / 自有止损 / 止盈价已锁定在已开的仓位上，
        热推改这些字段不影响已开仓位（也不会改到仓位上）。
        """
        out: set[tuple[int, int]] = set()
        for info in self._price_filled.values():
            idx = _as_int((info or {}).get("level_index"), -1)
            if idx < 0:
                continue
            out.add((RULE_TYPE_COUNTER, idx))
        return out

    def _own_sl_by_ticket(self, positions: list[dict]) -> dict[int, float]:
        """指定价档位持仓的自有止损：票号 → 止损价。

        自有止损的来源只有一条：**成交时记下的**（`self._price_filled`）。
        那是用户为这一档配的 `price_sl`，成交后锁定，热推改配置也不动它。

        **绝不从持仓上 broker 侧的 `sl` 兜底**：那个值可能是**共同止损**
        （盈亏比 × 余额反推出来的），不是用户配的自有止损。把它当成「自有
        止损」会导致：改了盈亏比后，共同止损变了，但这笔被当成「自有止损
        更近」而保持旧值——指定价那笔的止损从此不再跟着盈亏比动。

        自有止损没配 / 不合法（`price_sl` 落在入场价同侧，挂单时没带上）时，
        这一笔**没有自有止损**，只受共同止损管 → 不进这张表，走共同止损。
        """
        out: dict[int, float] = {}
        for pos in positions or []:
            if not isinstance(pos, dict):
                continue
            if parse_price_level(pos.get("comment")) is None:
                continue
            ticket = int(pos.get("ticket") or 0)
            if ticket <= 0:
                continue
            own = _as_float((self._price_filled.get(ticket) or {}).get("own_sl"), 0.0)
            if own > 0:
                out[ticket] = own
        return out

    def _price_level_tp_ref(self, rule_type: int, level_index: int) -> float:
        """按 (规则类型, 档位号) 从当前配置里取指定价档位的**参考止盈价**。

        用于 runtime 丢了挂单记录时还原这一档的参数：
        档位号能唯一定位一档，配置里的 `price_tp` 就是挂单时的那个值
        （成交后该字段被锁定，不会与已开仓位不一致）。

        **它只是「反推手数的参考价」**，不是出场价：出场价按「当前手数命中的
        档位金额」算（见 `signal_pl.plan_common_stops`）。
        """
        for rule in self._rules or []:
            if not isinstance(rule, dict):
                continue
            if _as_int(rule.get("type"), RULE_TYPE_COUNTER) != int(rule_type):
                continue
            levels = rule.get("batch_levels")
            if not isinstance(levels, list):
                continue
            idx = int(level_index)
            if idx < 0 or idx >= len(levels):
                continue
            level = levels[idx]
            if not isinstance(level, dict):
                continue
            if not price_level_active(level):
                continue
            return price_level_params(level)["tp_ref"]
        return 0.0

    def _price_level_sl_tp_refs(
        self, rule_type: int, level_index: int,
    ) -> tuple[float, float]:
        """按 (规则类型, 档位号) 从当前配置里取指定价档位的 (自有止损, 止盈价)。

        用于 runtime 丢了挂单记录时还原这一档的参数：
        档位号能唯一定位一档，配置里的 `price_sl` / `price_tp` 就是成交时
        那个值（成交后这两个字段被锁定，不会与已开仓位不一致）。

        自有止损要取**配置里的值**，不能取持仓上的 `sl`——后者可能已经被
        共同止损改写了（盈亏比 × 余额），当成自有止损会把这一笔的止损
        冻结在旧盈亏比上，改了盈亏比也不动。
        """
        for rule in self._rules or []:
            if not isinstance(rule, dict):
                continue
            if _as_int(rule.get("type"), RULE_TYPE_COUNTER) != int(rule_type):
                continue
            levels = rule.get("batch_levels")
            if not isinstance(levels, list):
                continue
            idx = int(level_index)
            if idx < 0 or idx >= len(levels):
                continue
            level = levels[idx]
            if not isinstance(level, dict):
                continue
            if not price_level_active(level):
                continue
            params = price_level_params(level)
            return _as_float(params.get("own_sl"), 0.0), _as_float(params.get("tp_ref"), 0.0)
        return 0.0, 0.0

    def _lot_sltp_volume_by_side(self, positions: list[dict]) -> dict[str, float]:
        """各方向当前的总手数（用于识别「仓位减少」）。"""
        out: dict[str, float] = {}
        for pos in positions or []:
            if not isinstance(pos, dict):
                continue
            side = str(pos.get("type") or "").upper()
            if side not in ("BUY", "SELL"):
                continue
            out[side] = out.get(side, 0.0) + _as_float(pos.get("volume"), 0.0)
        return out

    def _lot_sltp_volume_dropped(self, positions: list[dict]) -> bool:
        """这一轮有没有**指定价档位的自有止损**被打掉。

        场景：指定价档位的**自有止损被打掉**——只走掉一笔，剩余仓位继续跑，
        但加权均价、总手数、余额都变了，TP/SL 必须按新的仓位重算，
        而且**不收口**（剩余仓位继续按新 TP/SL 跑）。

        只认「指定价档位 + 设了自有止损 + 刚刚消失」的持仓。
        **普通的平仓不触发**：既有语义是「平仓不重算止损」
        （`test_signal_stop_recalculates_on_open_not_on_close`），
        只有指定价的自有止损被打掉才是例外。

        判定放在 `_observe_price_level_fills`（每拍都跑）里，这里只取结果：
        标记一旦置上就**保留到被消费**，不能只看当前这一拍——
        持仓消失的那一拍可能正好没有可写的东西（没启用盈亏比），
        那一拍算不了，这一拍就不能把标记清掉。

        「在场」的判断用**全部持仓**（不限方向、不限是否被盈亏配置过滤）：
        指定价仓可能被盈亏的 `close_action` 过滤掉（只平多单时，空单侧的
        指定价仓不进 `scoped`），拿过滤后的列表当「在场」会把没被打掉的仓位
        误判成被打掉。
        """
        return self._price_sl_dropped

    def _consume_price_sl_dropped(self) -> bool:
        """取走「自有止损被打掉」的标记（消费一次就清掉）。"""
        if not self._price_sl_dropped:
            return False
        self._price_sl_dropped = False
        return True

    async def _lot_sltp_apply_plans(
        self, event: MarketEvent, positions: list[dict], plans: list[dict],
        *, allow_keep: bool = True, allow_keep_sl: Optional[bool] = None,
    ) -> dict:
        """把算好的 plan 写进持仓。

        逐侧判定（方案 2b）：新算出的价落在现价错误一侧时，比对持仓上
        **已有的**那一侧：
        - 旧值也已被现价越过 → 价格事件，市价平掉整个方向（保持现状）；
        - 旧值还有效 → 保留旧值，不强平，发告警；
        - 本来就没有旧值 → 没有可保留的，市价平掉（与现状一致）。

        allow_keep=False 时不走 2b：新值越价一律市价平掉。

        **allow_keep_sl 是止损侧的独立开关**（默认跟随 allow_keep）：有些触发
        只影响止损那一侧 —— 比如客户入金（余额变了 → 止损重算，止盈与余额
        无关）。这时止损侧可以保留旧值，但止盈侧必须维持既有口径，否则
        加仓后重算出的止盈越价会从「平掉」变成「保留」，那是另一套语义。

        返回 {"closed", "reasons", "failed", "levels", "close_any"}。
        """
        if allow_keep_sl is None:
            allow_keep_sl = allow_keep
        closed_tickets: set[int] = set()
        crossed_reasons: list[str] = []
        failed = False
        close_any = False
        # 记下这一轮实际生效的目标价：之后只有价格动、仓位构成没动的那几拍，
        # 靠它判断现价是不是冲过了共同止盈/止损。
        levels: dict[str, tuple[float, float, int]] = {}
        for plan in plans:
            side = str(plan.get("side") or "").upper()
            market = _as_float(plan.get("market"), 0.0)
            rows = list(plan.get("positions") or [])
            new_sl = plan.get("sl")
            new_tp = plan.get("tp")
            tp_dec = signal_pl.stop_side_decision(
                side, "tp", new_value=new_tp, positions=rows, market=market,
                allow_keep=allow_keep,
            )
            sl_dec = signal_pl.stop_side_decision(
                side, "sl", new_value=new_sl, positions=rows, market=market,
                allow_keep=allow_keep_sl,
            )
            close_side = ""
            if tp_dec.get("action") == "close":
                close_side = "tp"
            elif sl_dec.get("action") == "close":
                close_side = "sl"
            if close_side:
                # 价格事件：目标价已经在现价错误一侧，券商拒单，改为市价平掉。
                close_any = True
                plan["crossed"] = close_side
                # 阶梯止盈先到达：手动挂单不在 positions 里，市价平仓平不掉它。
                # 不撤单的话它会在不该成交的时候成交（语境已经变了）。
                await self._void_manual_pending(
                    manual_scatter.OFF_LADDER_TP, positions=positions,
                )
                ok = await self._lot_sltp_market_close(plan, positions)
                if ok:
                    closed_tickets.update(
                        int(p.get("ticket") or 0) for p in plan["positions"]
                    )
                    crossed_reasons.append(signal_pl.describe_lot_stops(plan))
                else:
                    failed = True
                continue

            kept: list[str] = []
            # 描述用的快照要在清空之前取：清空后 plan 里没有新价了
            describe_snapshot = dict(plan)
            if tp_dec.get("action") == "keep":
                plan["tp"] = None
                kept.append("tp")
            if sl_dec.get("action") == "keep":
                plan["sl"] = None
                kept.append("sl")
            if kept:
                # 不是价格事件：新目标越了价但旧目标还有效——不能说成「市价平仓」
                plan["crossed"] = None
                # 被拒的新价要留一份：界面上要让人看到「本来要写成多少」
                plan["new_sl"] = new_sl
                plan["new_tp"] = new_tp

            # 落价记录：保留旧值的那一侧记**持仓上的实际值**（券商侧真正的
            # 目标价）——记新算出来的被拒价会让价格事件路径按错价去平仓。
            # 没算的那一侧记 0（表示这一侧没有可跟踪的目标价）。
            def _rec(kind: str, dec: dict, new_value: float | None) -> float:
                if dec.get("action") == "keep":
                    return _as_float(dec.get("old_value"), 0.0)
                if dec.get("action") == "write" and new_value is not None:
                    return _as_float(new_value, 0.0)
                return 0.0

            levels[side] = (
                _rec("sl", sl_dec, new_sl),
                _rec("tp", tp_dec, new_tp),
                int(plan.get("digits") or 0),
            )

            ok, changed = await self._lot_sltp_modify(plan)
            if not ok:
                failed = True
            if kept:
                plan["status"] = "kept"
                plan["kept_side"] = "sl" if "sl" in kept else "tp"
                plan["market"] = market
                reason = "；".join(
                    signal_pl.describe_kept_side(
                        side, kind=kind,
                        new_value=new_tp if kind == "tp" else new_sl,
                        old_value=tp_dec.get("old_value") if kind == "tp"
                        else sl_dec.get("old_value"),
                        market=market,
                    )
                    for kind in kept
                )
                plan["kept_reason"] = reason
                if changed:
                    # 描述用清空前的快照：新价已经被拒了，不能再当成要写的价
                    reason = f"{reason}；{signal_pl.describe_lot_stops(describe_snapshot)}"
                await self._emit_progress(
                    "signal_pl", phase="running", positions=positions,
                    message=reason, detail=signal_pl.lot_stops_detail(plan),
                )
            elif changed:
                await self._emit_progress(
                    "signal_pl", phase="running", positions=positions,
                    message=signal_pl.describe_lot_stops(plan),
                    detail=signal_pl.lot_stops_detail(plan),
                )
        return {
            "closed": closed_tickets,
            "reasons": crossed_reasons,
            "failed": failed,
            "levels": levels,
            "close_any": close_any,
        }

    async def _lot_sltp_sync(self, event: MarketEvent, positions: list[dict]) -> Optional[str]:
        """分档批次1写共同止盈；盈亏比 × 余额写共同止损。

        止损在两种情况下重算：仓位构成变了（新开仓 / 加仓），或**止损配置
        变了**（热推改比例 / 开关）。早期版本只看前者，用户热推改比例时
        仓位没变，止损金额分支被短路，改动完全不生效。

        返回 done=穿过目标价后已清干净并收口；hit=本拍已市价平掉穿过的方向，不再加仓；
        None=已改单或无需动作，本拍可以继续交易。
        """
        tp_amount = signal_pl.lot_pl_amount(self._signal_pl)
        ratio_on = signal_pl.float_pl_enabled(self._signal_pl)
        sl_cfg_sig = self._sl_cfg_sig()
        tp_cfg_sig = signal_pl.lot_pl_cfg_sig(self._signal_pl)
        # 分档止盈启用与否决定「有没有止盈可写」。金额是**按每个方向的手数
        # 命中的档位**动态选的，所以这里只看「配没配金额」，不看具体数值。
        tp_enabled = signal_pl.lot_pl_tiers_enabled(self._signal_pl)
        if (not tp_enabled and not ratio_on) or not positions:
            # 没有可写的东西：把指纹记成当前配置，这样下次启用时能被认出来
            self._lot_sltp_sl_cfg_sig = sl_cfg_sig
            self._lot_sltp_tp_cfg_sig = tp_cfg_sig
            return None
        scoped = signal_pl.filter_lot_side(
            manual_scatter.exclude_manual(positions),
            signal_pl.lot_pl_close_action(self._signal_pl),
        )
        sig = signal_pl.position_book_signature(scoped)
        now = time.time()
        suppress_open = bool(self._lot_sltp_seed_existing and sig and not self._lot_sltp_sig)
        opened = False if suppress_open else signal_pl.book_has_open(self._lot_sltp_sig, sig)
        # 止损配置变了也要重算止损——与仓位构成无关（热推改比例能生效的关键）。
        # 重连后的第一轮压制住：存量仓不重算止损（与既有语义一致）。
        sl_cfg_changed = sl_cfg_sig != self._lot_sltp_sl_cfg_sig
        tp_cfg_changed = tp_cfg_sig != self._lot_sltp_tp_cfg_sig
        # 客户入金了：余额变了 → 止损金额要按新余额重算。
        # 与配置改动同类 —— 是一次的、明确的外部事件，不是价格事件的延伸。
        balance_changed = self._balance_dirty
        # **仓位减少也要重算**：指定价档位的自有止损被打掉时，只走掉一笔，
        # 剩下的仓位的加权均价与总手数都变了 → TP/SL 必须按新的仓位重算。
        #
        # 止损金额还要按**新余额**重算（余额在被打掉那笔的浮动亏损后变了），
        # 所以这里必须重新读一次余额。
        #
        # 「在场」的判断用**全部持仓**（不限方向、不限是否被盈亏配置过滤）：
        # 指定价仓可能被盈亏的 `close_action` 过滤掉（只平多单时，空单侧的
        # 指定价仓不进 `scoped`），拿过滤后的列表当「在场」会把没被打掉的仓位
        # 误判成被打掉。
        #
        # 标记是**消费式**的：这一拍算了就清掉（不能重复触发重算）。
        volume_dropped = self._consume_price_sl_dropped()
        # 2b（越价保留旧值）只针对**配置改动**：加仓后重算出的价落到现价
        # 错误一侧是价格事件的延伸，那一轮仍然按原逻辑市价平掉。
        allow_keep = sl_cfg_changed or tp_cfg_changed
        if (
            not self._lot_sltp_dirty and sig == self._lot_sltp_sig
            and not sl_cfg_changed and not tp_cfg_changed and not balance_changed
            and not volume_dropped
        ):
            # 仓位构成没变：只可能是价格动了。要判的是「现价冲过了已经落下的
            # 共同止盈/止损」——这是价格事件，不能因为签名没变就不看。
            return await self._lot_sltp_check_crossed(event, positions)
        if (
            sig == self._lot_sltp_fail_sig
            and now - self._lot_sltp_fail_at < _LOT_SLTP_RETRY_SEC
        ):
            return "hit" if self._lot_sltp_cross_blocked else None
        spec = await self._manual_symbol_spec()
        if spec is None:
            await self._lot_sltp_fail(sig, positions, "缺少合约规格，无法反推止盈止损")
            return None
        sl_amount = None
        sl_balance: Optional[float] = None
        if ratio_on and (
            opened or (sl_cfg_changed and not suppress_open) or balance_changed
            # 仓位减少（自有止损被打掉）→ 余额变了 → 止损金额要按新余额重算
            or volume_dropped
        ):
            balance = await self._read_balance()
            if balance is None:
                await self._lot_sltp_fail(sig, positions, "读不到账户余额，无法反推止损")
                return None
            sl_amount = signal_pl.float_pl_loss_amount(self._signal_pl, balance)
            if sl_amount is None:
                await self._lot_sltp_fail(sig, positions, "盈亏比无法折成止损金额")
                return None
            sl_balance = balance
        plans = signal_pl.plan_common_stops(
            scoped,
            # 整份分档配置：金额按每个方向自己的手数命中的档位选
            tp_tiers=self._lot_pl_tiers(),
            sl_amount=sl_amount,
            tp_min_lot=signal_pl.lot_pl_min_lot(self._signal_pl),
            tick_size=_as_float(spec.get("tick_size")),
            tick_value=_as_float(spec.get("tick_value")),
            digits=int(spec.get("digits") or 0),
            bid=_as_float(event.bid),
            ask=_as_float(event.ask),
            fallback_price=_as_float(event.price),
            # 指定价档位持仓的自有止损：取「更近的那道」靠它
            own_sl_by_ticket=self._own_sl_by_ticket(scoped),
        )
        applied = await self._lot_sltp_apply_plans(
            event, positions, plans,
            # 2b 只针对配置改动：加仓后重算出的价落到现价错误一侧，
            # 仍然按原逻辑市价平掉（价格事件的延伸）。
            allow_keep=allow_keep,
            # 客户入金只影响止损那一侧：止损可以保留旧值，止盈维持既有口径
            # （止盈由分档金额决定，与余额无关）。
            allow_keep_sl=sl_cfg_changed or tp_cfg_changed or balance_changed,
        )
        closed_tickets = applied["closed"]
        crossed_reasons = list(applied["reasons"])
        failed = bool(applied["failed"])
        crossed_any = bool(applied["close_any"])
        if failed:
            self._lot_sltp_fail_sig = sig
            self._lot_sltp_fail_at = now
            self._lot_sltp_cross_blocked = crossed_any
            # 失败时不更新指纹：改动会被继续重试
        else:
            self._lot_sltp_sig = sig
            self._lot_sltp_dirty = False
            self._lot_sltp_fail_sig = None
            self._lot_sltp_cross_blocked = False
            if suppress_open:
                self._lot_sltp_seed_existing = False
            # 指纹记成这次用的止损配置：改了比例的那一拍已经算过了
            self._lot_sltp_sl_cfg_sig = sl_cfg_sig
            self._lot_sltp_tp_cfg_sig = tp_cfg_sig
            # 目标价记下来：只在真的改成功（或本来就没要改）时更新，
            # 改单失败的这一轮宁可沿用旧值，也不要按错价去判「冲过了」。
            self._lot_sltp_levels = applied["levels"]
            # 止损基准余额：记下这次算止损用的余额。客户入金后要靠它判断
            # 「当前止损是不是按旧余额算的」。
            if sl_balance is not None:
                self._lot_sltp_sl_balance = sl_balance
            if balance_changed:
                # 止损已按新余额重算：脏标记清掉。
                # 只在改单成功时清 —— 失败的话下一拍还要按新余额重算。
                self._balance_dirty = False
        if not closed_tickets:
            return "hit" if crossed_any else None
        remaining = [
            p for p in positions if int(p.get("ticket") or 0) not in closed_tickets
        ]
        if remaining:
            return "hit"
        reason = "；".join(crossed_reasons) or "信号分档手数盈亏：现价已越过共同止盈止损，市价平仓"
        detail = {"kind": "signal_pl", "rule": signal_pl.RULE_LOT_PL_TIERS, "crossed": True}
        self.request_stop(reason, detail=detail)
        return "done" if await self._close_all() else "hit"

    async def _lot_sltp_sync_sl(
        self, event: MarketEvent, positions: list[dict],
    ) -> Optional[str]:
        """手动分散仓在场时只同步止损。

        止盈听手动仓权威（`_align_positions_to_manual_tp`），但**止损**仍然是
        盈亏比 × 余额反推出来的共同止损。早期版本在手动分支里把整条止损线
        跳过了，导致加仓收口阶段止损热推完全失效——而那恰恰是客户最需要
        调止损的阶段。

        止损与止盈互不干扰：这一路算出来的 plan 里 tp 恒为 None，写单时
        止盈沿用持仓上的现值（手动仓的权威价）。
        """
        if not signal_pl.float_pl_enabled(self._signal_pl) or not positions:
            return None
        scoped = signal_pl.filter_lot_side(
            manual_scatter.exclude_manual(positions),
            signal_pl.lot_pl_close_action(self._signal_pl),
        )
        if not scoped:
            return None
        sig = signal_pl.position_book_signature(scoped)
        sl_cfg_sig = self._sl_cfg_sig()
        # 客户入金了：余额变了 → 止损金额要按新余额重算
        balance_changed = self._balance_dirty
        if (
            sig == self._lot_sltp_sl_only_sig
            and sl_cfg_sig == self._lot_sltp_sl_cfg_sig
            and not balance_changed
        ):
            # 仓位构成和止损配置都没变：没有可写的东西
            return None
        spec = await self._manual_symbol_spec()
        if spec is None:
            return None
        balance = await self._read_balance()
        if balance is None:
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message="读不到账户余额，无法反推止损",
                detail={"kind": "signal_pl", "rule": signal_pl.RULE_FLOAT_PL_RATIO},
            )
            return None
        sl_amount = signal_pl.float_pl_loss_amount(self._signal_pl, balance)
        if sl_amount is None:
            return None
        plans = signal_pl.plan_common_stops(
            scoped,
            # 这一路只写止损：止盈听手动仓权威，所以不给分档配置
            tp_tiers=None,
            sl_amount=sl_amount,
            tp_min_lot=0.0,
            tick_size=_as_float(spec.get("tick_size")),
            tick_value=_as_float(spec.get("tick_value")),
            digits=int(spec.get("digits") or 0),
            bid=_as_float(event.bid),
            ask=_as_float(event.ask),
            fallback_price=_as_float(event.price),
        )
        applied = await self._lot_sltp_apply_plans(
            event, positions, plans,
            # 2b 只针对配置改动：止损配置变了才保留旧值
            allow_keep=(sl_cfg_sig != self._lot_sltp_sl_cfg_sig),
            # 客户入金也允许止损保留旧值（这一路 tp 恒为 None，没有止盈侧）
            allow_keep_sl=(sl_cfg_sig != self._lot_sltp_sl_cfg_sig) or balance_changed,
        )
        if applied["failed"]:
            # 失败时不更新指纹：下一拍继续重试
            return None
        self._lot_sltp_sl_only_sig = sig
        self._lot_sltp_sl_cfg_sig = sl_cfg_sig
        # 止盈指纹也同步一下：手动分支不写共同止盈，但指纹不该因此变陈旧，
        # 否则手动权威撤销后的第一轮会误判成「配置变了」。
        self._lot_sltp_tp_cfg_sig = signal_pl.lot_pl_cfg_sig(self._signal_pl)
        # 止损基准余额：记下这次算止损用的余额
        self._lot_sltp_sl_balance = balance
        if balance_changed:
            # 止损已按新余额重算：脏标记清掉。
            # 只在改单成功时清 —— 失败的话下一拍还要按新余额重算。
            self._balance_dirty = False
        return None

    async def _lot_sltp_check_crossed(
        self, event: MarketEvent, positions: list[dict],
    ) -> Optional[str]:
        """只判「现价是否冲过了已经落下的共同止盈/止损」。

        这是**价格事件**：仓位构成没变、价格冲过目标价时同样要立刻平仓。
        不做这一步的话，冲过目标价这件事要等下一次仓位变动才被发现，
        挂单在盘上的手动单会在语境已变之后才被处理。

        返回 done=已清干净并收口；hit=已发起清仓但未确认干净；None=没冲过。
        """
        if not self._lot_sltp_levels or not positions:
            return None
        scoped = signal_pl.filter_lot_side(
            manual_scatter.exclude_manual(positions),
            signal_pl.lot_pl_close_action(self._signal_pl),
        )
        by_side: dict[str, list[dict]] = {}
        for pos in scoped:
            by_side.setdefault(str(pos.get("type") or "").upper(), []).append(pos)
        closed_tickets: set[int] = set()
        reasons: list[str] = []
        for side, levels in self._lot_sltp_levels.items():
            rows = by_side.get(side)
            if not rows:
                continue
            market = signal_pl.market_for_side(
                side, bid=_as_float(event.bid), ask=_as_float(event.ask),
                fallback=_as_float(event.price),
            )
            if not signal_pl.cross_level(side, (levels[0], levels[1]), market):
                continue
            # 冲过了：手动挂单不在 positions 里，市价平仓平不掉它，
            # 必须先撤掉，否则它会在语境已变时成交。
            await self._void_manual_pending(
                manual_scatter.OFF_LADDER_TP, positions=positions,
            )
            plan = {
                "side": side,
                "sl": levels[0] or None,
                "tp": levels[1] or None,
                "positions": rows,
                "crossed": "tp" if levels[1] else "sl",
                "volume": sum(_as_float(p.get("volume")) for p in rows),
                "digits": levels[2],
            }
            if await self._lot_sltp_market_close(plan, positions):
                closed_tickets.update(int(p.get("ticket") or 0) for p in rows)
                reasons.append(signal_pl.describe_lot_stops(plan))
            else:
                self._lot_sltp_cross_blocked = True
        if not closed_tickets:
            return "hit" if self._lot_sltp_cross_blocked else None
        remaining = [
            p for p in positions if int(p.get("ticket") or 0) not in closed_tickets
        ]
        if remaining:
            return "hit"
        reason = "；".join(reasons) or "信号分档手数盈亏：现价已越过共同止盈止损，市价平仓"
        detail = {"kind": "signal_pl", "rule": signal_pl.RULE_LOT_PL_TIERS, "crossed": True}
        self.request_stop(reason, detail=detail)
        return "done" if await self._close_all() else "hit"

    async def _lot_sltp_modify(self, plan: dict) -> tuple[bool, bool]:
        """写入这一侧算出的止盈和/或止损。没算的一侧沿用持仓上的现值。

        **指定价档位的持仓走逐票止损**（`plan["sl_by_ticket"]`）：
        - 票号在表里 → 写表里那道（自有止损更近就写自有止损，共同止损更近
          就写共同止损）；
        - 票号不在表里 → 用这一侧的共同止损。

        表里的值**总是要写死的**（不写「沿用持仓现值」）：持仓上的 `sl`
        可能是上一轮写上去的共同止损，沿用它就再也切不回自有止损了。
        """
        sl = plan.get("sl")
        tp = plan.get("tp")
        digits = int(plan.get("digits") or 0)
        sl_by_ticket = plan.get("sl_by_ticket")
        if not isinstance(sl_by_ticket, dict):
            sl_by_ticket = {}
        changed = False
        ok = True
        for pos in plan.get("positions") or []:
            ticket = int(pos.get("ticket") or 0)
            # 这一票该带哪道止损
            if ticket in sl_by_ticket:
                want_sl = float(sl_by_ticket[ticket])
            else:
                want_sl = float(sl) if sl is not None else _as_float(pos.get("sl"), 0.0)
            if signal_pl.stops_match(pos, want_sl, tp, digits):
                continue
            changed = True
            send_sl = want_sl
            send_tp = float(tp) if tp is not None else None
            try:
                res = dict(await self._exec(
                    self._mt5.modify_position_sl,
                    int(pos.get("ticket") or 0), send_sl, send_tp,
                ) or {})
            except Exception as e:  # noqa: BLE001
                logger.warning("task %s lot sltp modify failed: %s", self.task_id, e)
                ok = False
                continue
            if not res.get("success"):
                logger.warning(
                    "task %s lot sltp modify failed: %s", self.task_id, res.get("error"),
                )
                ok = False
        if changed and not ok:
            await self._emit_progress(
                "error", phase="running", positions=plan.get("positions"),
                message=signal_pl.describe_lot_stops(plan) + "：改单失败",
                detail=signal_pl.lot_stops_detail(plan),
            )
        return ok, changed

    async def _lot_sltp_market_close(self, plan: dict, positions: list[dict]) -> bool:
        """目标价已经在现价错误一侧，券商拒单，改为市价平掉该方向。"""
        targets = list(plan.get("positions") or [])
        reason = signal_pl.describe_lot_stops(plan)
        detail = signal_pl.lot_stops_detail(plan)
        self._last_floating_profit = round(
            sum(_as_float(p.get("profit")) for p in targets), 2,
        )
        self._remember_position_profits(targets)
        try:
            res = dict(await self._exec(self._mt5.close_positions, targets) or {})
        except Exception as e:  # noqa: BLE001
            logger.warning("task %s lot sltp market close failed: %s", self.task_id, e)
            res = {"success": False, "error": str(e)}
        if not res.get("success", True):
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"{reason}：平仓失败 {res.get('error') or 'close failed'}",
                detail=detail,
            )
            return False
        closed = {int(p.get("ticket") or 0) for p in targets}
        remaining = [p for p in positions if int(p.get("ticket") or 0) not in closed]
        await self._emit_progress(
            "signal_pl", phase="running" if remaining else "closing",
            positions=remaining, message=reason, detail=detail,
        )
        return True

    async def _lot_sltp_fail(self, sig: tuple, positions: list[dict], message: str) -> None:
        self._lot_sltp_fail_sig = sig
        self._lot_sltp_fail_at = time.time()
        logger.warning("task %s %s", self.task_id, message)
        await self._emit_progress(
            "error", phase="running", positions=positions, message=message,
            detail={"kind": "signal_pl", "rule": signal_pl.RULE_LOT_PL_TIERS},
        )

    def _seed_from_positions(self, positions: list[dict]) -> None:
        """恢复后按真实持仓重建计数。

        断线时节点内存里的计数已丢失。分批 / 最大加仓次数按规则独立，
        从加仓单备注 R1 / R2 分类统计；无前缀的当作开仓，不计加仓。
        """
        self._seed_pending = False
        self._manual_fired |= manual_scatter.fired_rule_types(positions)
        filtered = manual_scatter.exclude_manual(positions)
        counted = count_adds_by_rule(filtered)
        for pos in filtered:
            if not isinstance(pos, dict):
                continue
            used = smc_key_from_comment(pos.get("comment"))
            if used:
                self._smc_used.add(used)
            if parse_add_rule_type(pos.get("comment")) == RULE_TYPE_COUNTER:
                ticket = int(pos.get("ticket") or 0)
                if ticket:
                    self._counter_seen.add(ticket)
        for rule_type, n in counted.items():
            self.add_counts[rule_type] = max(self.add_counts.get(rule_type, 0), n)
        seeded = sum(self.add_counts.values())
        self.add_count = max(self.add_count, seeded)
        if filtered:
            self.total_orders = max(self.total_orders, len(filtered))
        volume = round(sum(_as_float(p.get("volume")) for p in positions), 4)
        self.total_volume = max(self.total_volume, volume)
        logger.info(
            "task %s resumed with %d position(s) (%d add-on): add_count=%s add_counts=%s total_volume=%s",
            self.task_id, len(positions), seeded, self.add_count, self.add_counts, self.total_volume,
        )

    # ------------------------------------------------------------------
    # 交易动作
    # ------------------------------------------------------------------
    async def _open_quote(self) -> tuple[float, float]:
        """开仓用的买价 / 卖价。读不到时退回最近一次事件。"""
        bid = ask = 0.0
        try:
            quotes = dict(await self._exec(self._mt5.quotes, [self.symbol]) or {})
        except Exception:  # noqa: BLE001
            logger.debug("task %s quotes failed", self.task_id, exc_info=True)
            quotes = {}
        quote = quotes.get(self.symbol) or next(iter(quotes.values()), {})
        if isinstance(quote, dict):
            bid = _as_float(quote.get("bid"))
            ask = _as_float(quote.get("ask"))
        event = self._last_market
        if event is not None:
            if bid <= 0:
                bid = _as_float(event.bid) or _as_float(event.price)
            if ask <= 0:
                ask = _as_float(event.ask) or _as_float(event.price)
        return bid, ask

    async def _stops_on_open(
        self, side: str, volume: float, positions: list[dict],
    ) -> Optional[tuple[Optional[float], Optional[float]]]:
        """开仓前按预计成交价算出要写进市价单的共同止损、止盈。

        返回 None 表示这次没算出来，调用方沿用信号自带的止损止盈（加仓则不挂）。
        返回元组时，其中的 None 表示这一侧不写进订单。

        止盈金额按**加上这一笔之后**的该方向总手数命中的档位算：
        这一笔自己也在重算里，它带来的手数可能让方向跳档（金额变大、
        止盈价变远），止盈必须跟着跳，不能用旧的档位金额。
        """
        tp_enabled = signal_pl.lot_pl_tiers_enabled(self._signal_pl)
        ratio_on = signal_pl.float_pl_enabled(self._signal_pl)
        if not tp_enabled and not ratio_on:
            return None
        try:
            spec = await self._manual_symbol_spec()
            if spec is None:
                return None
            bid, ask = await self._open_quote()
            action = str(side or "").upper()
            fill = ask if action == "BUY" else bid
            if fill <= 0:
                fill = bid or ask
            sl_amount = None
            if ratio_on:
                balance = await self._read_balance()
                if balance is not None:
                    sl_amount = signal_pl.float_pl_loss_amount(self._signal_pl, balance)
            if not tp_enabled and sl_amount is None:
                return None
            return signal_pl.opening_stops(
                manual_scatter.exclude_manual(positions),
                side=action,
                volume=volume,
                fill_price=fill,
                tp_tiers=self._lot_pl_tiers(),
                sl_amount=sl_amount,
                tp_min_lot=signal_pl.lot_pl_min_lot(self._signal_pl),
                close_action=signal_pl.lot_pl_close_action(self._signal_pl),
                tick_size=_as_float(spec.get("tick_size")),
                tick_value=_as_float(spec.get("tick_value")),
                digits=int(spec.get("digits") or 0),
                bid=bid,
                ask=ask,
                stops_level=int(spec.get("stops_level") or 0),
                point=_as_float(spec.get("point")),
            )
        except Exception:  # noqa: BLE001
            logger.debug("task %s opening stops failed", self.task_id, exc_info=True)
            return None

    def _merge_entry_stops(
        self, computed: Optional[tuple[Optional[float], Optional[float]]],
    ) -> tuple[Optional[float], Optional[float]]:
        """首单：算出来的一侧用共同价，没启用的一侧仍用信号自带的止损止盈。"""
        signal_sl = self.entry.get("stop_loss")
        signal_tp = self.entry.get("take_profit")
        if computed is None:
            return signal_sl, signal_tp
        sl, tp = computed
        if sl is None and not signal_pl.float_pl_enabled(self._signal_pl):
            sl = signal_sl
        if tp is None and not signal_pl.lot_pl_tiers_enabled(self._signal_pl):
            tp = signal_tp
        return sl, tp

    def _attach_latency_marks(self, res: dict) -> dict:
        """给下单回报并上时延埋点（观测字段，不参与交易判断）。

        MT5 客户端在真正调 `order_send` 前后各记了一个时刻，取出后换算成
        「节点内部排队耗时」与「券商往返耗时」。取不到就退回当前时刻，
        保证字段口径一致（宁可不准，也不要缺列）。
        """
        order_at = res.pop("_order_at", None) or time.time()
        filled_at = res.pop("_filled_at", None) or time.time()
        return latency_marks.merge(res, latency_marks.build(
            recv_at=self._recv_at, order_at=order_at, filled_at=filled_at,
        ))

    async def _open_first(self) -> bool:
        """下首单；失败直接结束子任务（服务端会据此收口）。

        以损定量路径先反推手数，因此首单手数、止盈都与信号自带的值无关。
        网格路径可能先等触发价，再按现价上方格位初始建仓。
        """
        if self.is_grid:
            return await self._grid_open_first()
        if self.risk_sized:
            return await self._risk_open_base()
        order_sl, order_tp = self._merge_entry_stops(
            await self._stops_on_open(self.direction, self.base_volume, []),
        )
        place_order = self._mt5.place_market_order
        if self.entry.get("capture_balance_before_open") is True:
            place_order = partial(place_order, capture_balance_before_open=True)
        res = await self._exec(
            place_order,
            self.symbol, self.direction, self.base_volume,
            order_sl, order_tp,
            self._open_comment(), self.magic,
        )
        res = dict(res or {})
        res["signal_id"] = self.signal_id
        res["task_id"] = self.task_id
        res["magic"] = self.magic
        res.setdefault("symbol", self.symbol)
        self._attach_latency_marks(res)
        await self._send({"type": "trade_result", "data": res})

        if not res.get("success"):
            logger.warning("task %s first order failed: %s", self.task_id, res.get("error"))
            return False

        self._opened = True
        self._opened_at = time.time()
        self.total_orders += 1
        self.total_volume += self.base_volume
        await self._emit_progress(
            "open", phase="opened",
            last_order={
                "ticket": res.get("order") or res.get("ticket"),
                "price": res.get("price"),
                "volume": self.base_volume,
            },
            message=self._describe_open(order_sl, order_tp),
            detail=self._open_detail(order_sl, order_tp),
        )
        return True

    def _stops_differ(self, left: float, right: float, point: float) -> bool:
        tol = point if point > 0 else 1e-9
        return abs(_as_float(left) - _as_float(right)) >= tol

    def _counter_reprice_limits(
        self, plan, old_price: float, point: float,
    ) -> tuple[float, float]:
        """逆势限价改价的 (价格死区, 最小改价间隔)。

        未开启「波幅纳入当前 K 线」时沿用原来的 1 个最小变动单位、无限流。

        开启后间距会随行情实时变化，没有节流就会每拍都发一次改单，券商侧
        改单频率过高。死区按方向不对称：
        - 限价被推远（远离现价）：保护性动作，急 → 小死区、立即改；
        - 限价被拉回（靠近现价）：行情已恢复，不急 → 大死区、两倍间隔。
        """
        adapt = getattr(plan, "adapt", None) or {}
        if not adapt.get("adapted"):
            return point, 0.0
        effective = _as_float(adapt.get("effective"), 0.0)
        if effective <= 0:
            return point, 0.0
        base = max(point, effective * 0.01)
        new_price = _as_float(getattr(plan, "limit_price", 0.0), 0.0)
        old = _as_float(old_price, 0.0)
        pushed_away = False
        if new_price > 0 and old > 0:
            # 多单限价在下侧：挂单价变低 = 推远；空单在上侧：挂单价变高 = 推远
            direction = str(getattr(plan, "direction", "") or "").upper()
            if direction == "BUY":
                pushed_away = new_price < old
            else:
                pushed_away = new_price > old
        refresh = max(1.0, float(adapt.get("refresh") or 5.0))
        if pushed_away:
            return base, refresh
        return max(point, effective * 0.03), refresh * 2

    def _counter_modify_allowed(self, ticket: int, min_interval: float) -> bool:
        """改价节流：距上次改价不足最小间隔就不改。"""
        if min_interval <= 0:
            return True
        now = time.time()
        last = self._counter_modify_at.get(int(ticket or 0))
        if last is not None and now - last < min_interval:
            return False
        self._counter_modify_at[int(ticket or 0)] = now
        return True

    async def _counter_resting_orders(self) -> Optional[list[dict]]:
        """该魔术号上备注为逆势加仓的在途限价。读失败返回 None。

        注意这里**包含**指定价档位的挂单（备注 `R1L0X` 同样匹配 `R1`）：
        它们也是逆势加仓的在途单，计数与「本任务的加仓批次还没铺完」的判定
        都要算上。撤单时则按路径分开撤（见 `_cancel_stale_counter_limits`）。
        """
        rows = await self._magic_orders()
        if rows is None:
            return None
        return [
            o for o in rows
            if parse_add_rule_type(o.get("comment")) == RULE_TYPE_COUNTER
        ]

    async def _cancel_stale_counter_limits(self, positions: list[dict]) -> bool:
        """撤掉「逆势加仓但不是指定价档位」的在途限价单。

        指定价档位与逆势限价是两条**互斥**的加仓路径，同一档只允许一张在途单。
        用户把某一档从点数 / ATR / SMC 改成指定价后，原来那张逆势限价单还挂在
        盘上；指定价路径只认 `R1L0X` 备注，看不见那张旧单 → 不撤就会两张单同时
        在场，各自成交一次，同一档被加仓两次、手数被算两次。

        反过来（指定价改成点数）不需要在这里处理：逆势限价路径按挂单身份
        （手数 + 档位号 + 计算方式）比对，身份变了就会自己撤掉重挂。
        """
        rows = await self._magic_orders()
        if rows is None:
            return False
        stale = [
            o for o in rows
            if parse_add_rule_type(o.get("comment")) == RULE_TYPE_COUNTER
            and parse_price_level(o.get("comment")) is None
        ]
        if not stale:
            return True
        return await self._cancel_counter_orders(
            stale, positions,
            reason="这一档改成指定价加仓，撤下原来的逆势限价单",
        )

    async def _recount_pending_orders(self) -> None:
        """按券商侧的真实在途挂单数刷新 `_pending_orders`。

        撤单 / 挂单之后必须重数一次：`_cancel_counter_orders` 与
        `_place_price_level` 各自维护的是**局部**计数，撤掉别的路径的单之后
        那个值就不准了（上报的 pending_orders 会与盘上实际数量对不上）。
        """
        rows = await self._magic_orders()
        if rows is not None:
            self._pending_orders = len(rows)

    async def _cancel_counter_orders(
        self, resting: list[dict], positions: list[dict], *, reason: str,
    ) -> bool:
        """撤掉给出的逆势限价。没有单视为成功；有撤失败则整批算失败。"""
        if not resting:
            return True
        ok = True
        for order in resting:
            ticket = int(order.get("ticket") or 0)
            try:
                res = dict(await self._exec(self._mt5.cancel_order, ticket) or {})
            except Exception as e:  # noqa: BLE001
                logger.warning("task %s cancel counter limit failed: %s", self.task_id, e)
                ok = False
                continue
            if not res.get("success"):
                logger.warning(
                    "task %s cancel counter limit failed: %s",
                    self.task_id, res.get("error"),
                )
                ok = False
        if not ok:
            return False
        # 只撤了其中一部分时不能直接置 0：盘上可能还留着别的单
        # （例如指定价路径与逆势限价路径各有一张）。按真实数量重数。
        await self._recount_pending_orders()
        sample = resting[0]
        await self._emit_progress(
            "cnt_limit_off", phase="running", positions=positions,
            message=reason,
            detail={
                "kind": "counter_limit",
                "limit_action": "cancel",
                "ticket": sample.get("ticket"),
                "price": _as_float(sample.get("price_open")),
                "comment": sample.get("comment"),
            },
        )
        return True

    async def _cancel_open_counter_limits(self, *, reason: str) -> bool:
        resting = await self._counter_resting_orders()
        if resting is None:
            return False
        return await self._cancel_counter_orders(resting, [], reason=reason)

    async def _counter_price_block(self, plan) -> Optional[str]:
        """side / stops 改市价；unavailable 本拍跳过；None 可以挂。"""
        blocker = getattr(self._mt5, "pending_price_block", None)
        if blocker is None:
            checker = getattr(self._mt5, "check_pending_price", None)
            if checker is None:
                return None
            try:
                message = await self._exec(
                    checker, self.symbol, plan.action, plan.limit_price, "limit",
                )
            except Exception:  # noqa: BLE001
                return "unavailable"
            text = str(message or "")
            if not text:
                return None
            if "必须" in text:
                return "side"
            if "券商" in text:
                return "stops"
            return "unavailable"
        try:
            code = await self._exec(
                blocker, self.symbol, plan.action, plan.limit_price, "limit",
            )
        except Exception:  # noqa: BLE001
            logger.debug("task %s pending price check failed", self.task_id, exc_info=True)
            return "unavailable"
        return str(code) if code else None

    async def _observe_counter_fills(self, positions: list[dict]) -> None:
        """限价被券商成交后补记一笔逆势加仓。市价兜底已经记过的票号跳过。"""
        fresh: list[dict] = []
        for pos in positions:
            if parse_add_rule_type(pos.get("comment")) != RULE_TYPE_COUNTER:
                continue
            ticket = int(pos.get("ticket") or 0)
            if ticket <= 0 or ticket in self._counter_seen:
                continue
            fresh.append(pos)
        for pos in fresh:
            ticket = int(pos.get("ticket") or 0)
            self._counter_seen.add(ticket)
            key = smc_key_from_comment(pos.get("comment"))
            if key:
                self._smc_used.add(key)
            if self._counter_skip_fills > 0:
                self._counter_skip_fills -= 1
                continue
            comment = str(pos.get("comment") or "")
            volume = _as_float(pos.get("volume"))
            price = _as_float(pos.get("price_open"))
            self.add_counts[RULE_TYPE_COUNTER] = self.add_counts.get(RULE_TYPE_COUNTER, 0) + 1
            self.add_count = sum(self.add_counts.values())
            self.total_orders += 1
            self.total_volume += volume
            await self._emit_progress(
                "add_counter", phase="running", positions=positions,
                last_order={"ticket": ticket, "price": price, "volume": volume},
                message=(
                    f"逆势加仓限价成交：{self.direction} 票号 {ticket}，"
                    f"开仓价 {price}，手数 {volume}，备注 {comment}"
                ),
                detail={
                    "kind": "add",
                    "rule_type": RULE_TYPE_COUNTER,
                    "rule_type_label": "逆势加仓",
                    "via": "limit_fill",
                    "price": price,
                    "volume": volume,
                    "comment": comment,
                    "smc_key": key or None,
                },
            )

    async def _place_counter_limit(
        self, plan, positions: list[dict], comment: str,
    ) -> None:
        """挂出下一档逆势限价。

        挂单上**不写止损止盈**：限价的成交价是挂单价，而挂单价会随波幅自适应
        不断被推远，按现价算出来的止损可能落到入场价上方，券商会直接拒掉整张
        挂单（error 130 invalid stops）。限价成交后 `_lot_sltp_sync` 会按真实持仓
        重算并改单，风险敞口只差一个采样周期。
        """
        try:
            res = dict(await self._exec(
                self._mt5.place_pending_order,
                self.symbol, plan.action, plan.volume, plan.limit_price,
                None, None, comment, self.magic, "limit",
            ) or {})
        except Exception as e:  # noqa: BLE001
            logger.warning("task %s place counter limit failed: %s", self.task_id, e)
            res = {"success": False, "error": str(e)}
        if not res.get("success"):
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"逆势限价挂单失败：{res.get('error') or 'pending order failed'}",
                detail={
                    **decision_detail(plan),
                    "kind": "counter_limit",
                    "limit_action": "place",
                    "error": str(res.get("error") or ""),
                },
            )
            return
        self._pending_orders = 1
        await self._emit_progress(
            "cnt_limit", phase="running", positions=positions,
            last_order={
                "ticket": res.get("order") or res.get("ticket"),
                "price": plan.limit_price,
                "volume": plan.volume,
            },
            message=describe_counter_limit(plan, verb="挂出限价"),
            detail={**decision_detail(plan), "kind": "counter_limit", "limit_action": "place"},
        )

    async def _align_counter_order(
        self, plan, positions: list[dict], resting: list[dict], *, point: float,
    ) -> None:
        """在途的那一张和计划对齐：身份变了就撤掉重挂，只变价就改单。

        挂单上不带止损止盈，所以改单也只改价格（sl / tp 传 None 表示沿用挂单上的现值，
        而挂单上本来就没有）。
        """
        want = counter_order_key(plan)
        comment = decision_comment(plan)
        if len(resting) > 1:
            if not await self._cancel_counter_orders(
                resting, positions, reason="逆势限价只保留一张",
            ):
                return
            resting = []
        current = resting[0] if resting else None
        if current is not None and counter_pending_key(
            current.get("comment"), current.get("volume"),
        ) != want:
            if not await self._cancel_counter_orders(
                [current], positions, reason="逆势限价手数或价位来源变了，撤下重挂",
            ):
                return
            current = None
        if current is None:
            await self._place_counter_limit(plan, positions, comment)
            return
        old_price = _as_float(current.get("price_open"))
        # 升级前挂的老单可能还带着止损止盈：那种止损是按现价算的，限价被推远后
        # 可能落在入场价上方。这里顺手清掉，改单时统一传 0。
        legacy_stops = (
            _as_float(current.get("sl")) > 0 or _as_float(current.get("tp")) > 0
        )
        tolerance, min_interval = self._counter_reprice_limits(plan, old_price, point)
        price_moved = self._stops_differ(old_price, plan.limit_price, tolerance)
        if not price_moved and not legacy_stops:
            return
        # 改价限流：实时口径下间距会持续变化，没有节流会每拍都发一次改单
        ticket = int(current.get("ticket") or 0)
        if min_interval > 0 and not self._counter_modify_allowed(ticket, min_interval):
            return
        try:
            res = dict(await self._exec(
                self._mt5.modify_pending_order,
                ticket,
                plan.limit_price,
                0.0 if legacy_stops else None,
                0.0 if legacy_stops else None,
            ) or {})
        except Exception as e:  # noqa: BLE001
            logger.warning("task %s modify counter limit failed: %s", self.task_id, e)
            res = {"success": False, "error": str(e)}
        if not res.get("success"):
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"逆势限价改单失败：{res.get('error') or 'modify failed'}",
                detail={
                    **decision_detail(plan),
                    "kind": "counter_limit",
                    "limit_action": "modify",
                    "error": str(res.get("error") or ""),
                },
            )
            return
        await self._emit_progress(
            "cnt_limit_mod", phase="running", positions=positions,
            last_order={
                "ticket": current.get("ticket"),
                "price": plan.limit_price,
                "volume": plan.volume,
            },
            message=describe_counter_limit(plan, verb="更新限价"),
            detail={**decision_detail(plan), "kind": "counter_limit", "limit_action": "modify"},
        )

    async def _counter_market_fallback(self, plan, positions: list[dict], resting: list[dict]) -> None:
        """挂单价已经不能放在限价一侧：撤掉在途单，本档改市价。"""
        if resting and not await self._cancel_counter_orders(
            resting, positions, reason="逆势限价不可挂，撤下后改市价",
        ):
            return
        moved = deviation_points(
            RULE_TYPE_COUNTER, plan.direction, plan.base_price, plan.price, plan.point,
        )
        if moved > 0:
            plan.deviation = moved
        before = self.add_counts.get(RULE_TYPE_COUNTER, 0)
        await self._add_position(
            plan, positions,
            message=describe_counter_limit(plan, verb="限价不可挂，改为市价"),
        )
        if self.add_counts.get(RULE_TYPE_COUNTER, 0) > before:
            self._counter_skip_fills += 1

    async def _align_adds_after_update(
        self, event: MarketEvent, positions: list[dict],
    ) -> None:
        """热推后立刻做一次加仓对齐。

        为什么不等价格触发：热推可能把「不该加」变成「还能加」（扩容），
        也可能把「还能加」变成「不该加」（缩容）。等下一次价格走到阈值才生效，
        用户会以为配置没生效；更糟的是逆势那一档限价单**已经在盘上**，
        不重算就会按旧参数成交。

        对齐做的事：
        - 顺势：按新参数立刻判一次市价加仓（偏离够就立刻加）
        - 逆势：重算下一档限价（撤旧改单 / 撤掉挂新的）
        """
        self._add_align_pending = False
        filtered = manual_scatter.exclude_manual(positions)
        if not filtered:
            return
        metrics, lives = await self._read_bars()
        ctx = self._ctx(event, filtered)
        ctx.bar_metrics = metrics
        ctx.bar_live = lives
        open_types = self._open_rule_types()
        if RULE_TYPE_TREND in open_types:
            decision = evaluate(
                self._rules or [], ctx, rule_types=(RULE_TYPE_TREND,),
            )
            if decision is not None:
                await self._add_position(decision, positions)
        # 逆势：重新算下一档限价（没算出来就撤掉在途的那张）
        await self._sync_counter_limit(event, positions, metrics, lives)

    def _counter_no_next_reason(self, ctx) -> str:
        """逆势算不出下一档时的撤单原因。

        区分两种情形，用户看到的意义完全不同：
        - 上限已低于已开笔数（用户把上限调小了）→ 本任务不再新增批次
        - 档位用尽 / 参数算不出 → 逆势加仓没有下一档
        """
        rule = self._counter_rule()
        if rule is not None:
            added = int(ctx.rule_add_count(RULE_TYPE_COUNTER))
            limit = _as_int(rule.get("total_lot_limit"), 0)
            if limit and added >= limit:
                return (
                    f"上限 {limit} 笔 ≤ 已开 {added} 笔，本任务不再新增批次"
                )
        return "逆势加仓没有下一档"

    def _counter_rule(self) -> Optional[dict]:
        """本任务的逆势规则（生效快照里的 type=1 那条）。"""
        for rule in self._rules or []:
            if isinstance(rule, dict) and int(rule.get("type") or 0) == RULE_TYPE_COUNTER:
                return rule
        return None

    async def _sync_counter_limit(
        self, event: MarketEvent, positions: list[dict],
        bar_metrics: Optional[dict] = None,
        bar_live: Optional[dict] = None,
    ) -> None:
        """把下一档逆势加仓维持成唯一一张限价；成交后才挂再下一张。"""
        if self._mode != _MODE_ADD_ON or event.point <= 0:
            return
        live = await self._magic_positions()
        book = list(live) if live is not None else list(positions)
        await self._observe_counter_fills(book)
        resting = await self._counter_resting_orders()
        if resting is None:
            return
        self._pending_orders = len(resting)
        # 手动分散仓是本任务最后一次加仓：逆势这条规则的批次已经收口，
        # 在途的逆势限价单要撤掉，不能再挂下一档。
        if self._add_closed(RULE_TYPE_COUNTER):
            await self._cancel_counter_orders(
                resting, book, reason="手动分散仓已开，本任务加仓已收口",
            )
            return
        filtered = manual_scatter.exclude_manual(book)
        if not filtered:
            await self._cancel_counter_orders(resting, book, reason="没有可锚定的持仓")
            return
        counted = count_adds_by_rule(filtered)
        if self.add_counts.get(RULE_TYPE_COUNTER, 0) > counted.get(RULE_TYPE_COUNTER, 0):
            return
        ctx = self._ctx(event, filtered)
        if bar_metrics is not None and bar_live is not None:
            ctx.bar_metrics = bar_metrics
            ctx.bar_live = bar_live
        else:
            metrics, lives = await self._read_bars()
            ctx.bar_metrics = metrics
            ctx.bar_live = lives

        # 指定价档位：走自己的挂单路径，**不**进下面的「逆势限价」流程。
        #
        # 两条路径互斥的原因：指定价档位靠**挂单到指定价成交**触发，
        # 逆势限价靠「挂单价被波幅自适应推远」触发。同一档走两条路会让手数
        # 被算两次，也会挂出两张单。
        if await self._sync_price_level(event, filtered, ctx):
            return

        spec = await self._manual_symbol_spec()
        digits = int((spec or {}).get("digits") or 0)
        plan = plan_counter_limit(self._rules or [], ctx, digits=digits)
        if plan is None:
            await self._cancel_counter_orders(
                resting, book, reason=self._counter_no_next_reason(ctx),
            )
            return
        block = await self._counter_price_block(plan)
        if block == "unavailable":
            return
        if block in ("side", "stops"):
            await self._counter_market_fallback(plan, book, resting)
            return
        await self._align_counter_order(plan, book, resting, point=ctx.point)
        # 刚挂出的限价可能已经成交（挂价贴现价时终端立刻撮合）。
        # 不在这里补记一笔，下一拍才会看到成交，本轮这一档就白等一个周期。
        live2 = await self._magic_positions()
        if live2 is not None:
            await self._observe_counter_fills(list(live2))

    # ------------------------------------------------------------------
    # 指定价档位（price level）
    #
    # 与「逆势限价」的区别：
    # - 逆势限价：挂单价会随波幅自适应被推远，**不写止损止盈**，成交后重算；
    # - 指定价档位：挂单价**固定就是指定价**（成交价正好等于它），**带一道
    #   自己的止损**，出场跟大部队的阶梯止盈。
    # ------------------------------------------------------------------

    def _price_level_target(self, ctx: PositionCtx) -> Optional[tuple[dict, int, dict]]:
        """命中指定价档位时的 (规则, 档位下标, 档位)；没命中返回 None。

        只认**逆势**规则（决策 3：顺势的指定价不改）。

        **已经成交过的档位不再命中**：成交后本规则的加仓次数 +1，
        命中的是下一档；但如果下一档也是指定价档位，它会重新被挂一张单——
        这是对的（用户可以配多个指定价档位）。已经成交的那个档位本身
        不会被重复挂单，因为加仓序号已经走过它。

        **笔数上限要在这里判**（与 `_prepare_rule` 同一口径）：
        档位区间可能比 `total_lot_limit` 宽（用户自己填的），命中了档位
        不等于还能加。不判的话会挂出超出上限的那一笔。
        """
        for index, rule in enumerate(self._rules or []):
            if not isinstance(rule, dict):
                continue
            if _as_int(rule.get("type"), RULE_TYPE_COUNTER) != RULE_TYPE_COUNTER:
                continue
            if not _as_int(rule.get("status"), 0):
                continue
            added = ctx.rule_add_count(RULE_TYPE_COUNTER)
            limit = _as_int(rule.get("total_lot_limit"), 0)
            if limit and added >= limit:
                continue
            level, level_index = pick_batch_level(rule, added + 1)
            if level is None or level_index is None:
                continue
            if not price_level_active(level):
                continue
            return rule, level_index, level
        return None

    async def _price_level_plan(
        self, ctx: PositionCtx, book: list[dict], spec: dict, event: MarketEvent,
    ) -> Optional[tuple]:
        """组装指定价档位的挂单计划；本拍不该挂（算不出手数 / 现价压在入场价）返回 None。

        返回 (计划, 原因)：原因是「本拍跳过」的人话说明，用于日志与事件。
        """
        hit = self._price_level_target(ctx)
        if hit is None:
            return None
        rule, level_index, level = hit
        params = price_level_params(level)
        entry = params["entry"]
        tp_ref = params["tp_ref"]
        own_sl = params["own_sl"]
        direction = str(ctx.direction).upper()

        # 止盈价必须在入场价的盈利侧：否则手数公式的符号是反的，
        # 这一档挂上去也没意义（挂不出正确的出场价）。
        if not price_level_tp_ok(direction, entry, tp_ref):
            logger.info(
                "task %s price level skipped: tp_ref %s not on profit side of entry %s (%s)",
                self.task_id, tp_ref, entry, direction,
            )
            return None

        # 手数：按**该方向存量手数命中的档位金额**反推。
        # 存量仓位到「参考价」那一刻的预估盈亏要算进去：
        # 存量浮盈抵扣目标、浮亏补进目标，两种情况净额都等于那个档位的目标金额。
        # 手动分散仓不进基数（它有自己的止盈价与目标金额，混进来会重复计算）。
        #
        # **命中哪一档**按「挂单时该方向已有的手数」算（`current_lot`）：
        # 这一档的手数只按它成交时已经有的仓位决定，不做「成交后跳档」的
        # 不动点迭代。成交之后仓位变了 → 下一拍命中新的档位 → 止盈价重算。
        tiers = rule.get("lot_pl_tiers")
        current_lot = manual_scatter.current_lot(
            manual_scatter.exclude_manual(book),
            side=direction,
        )
        target = manual_scatter.tier_amount_for_lot(tiers, current_lot)
        projected = manual_scatter.projected_profit(
            manual_scatter.exclude_manual(book),
            tp_ref,
            _as_float(spec.get("tick_size")),
            _as_float(spec.get("tick_value")),
        )
        projected_pl = projected if target is not None else 0.0
        volume = manual_scatter.price_level_volume(
            entry=entry,
            tp_ref=tp_ref,
            lot_pl_tiers=tiers,
            tick_size=_as_float(spec.get("tick_size")),
            tick_value=_as_float(spec.get("tick_value")),
            volume_step=_as_float(spec.get("volume_step"), 0.01),
            volume_min=_as_float(spec.get("volume_min"), 0.01),
            volume_max=_as_float(spec.get("volume_max"), 100.0),
            projected_pl=projected_pl,
            current_lot=current_lot,
        )
        if volume is None or volume <= 0:
            logger.info(
                "task %s price level skipped: no volume (target %s, lot %s, tp_ref %s)",
                self.task_id, target, current_lot, tp_ref,
            )
            return None

        # 单型：现价在入场价哪一侧 → 限价单（等回落）还是止损单（等反弹）。
        # 两种单都在入场价上成交，区别只是等待的方向。
        # 现价正好压在入场价上时两种单都挂不上（券商硬约束），本拍跳过。
        price = manual_scatter.fill_side_price(
            direction,
            bid=_as_float(event.bid),
            ask=_as_float(event.ask),
            fallback=_as_float(event.price),
        )
        kind = manual_scatter.pending_kind(direction, price, entry)
        if kind is None:
            logger.debug(
                "task %s price level skipped: price %s on entry %s",
                self.task_id, price, entry,
            )
            return None

        plan = plan_price_level(
            rule, ctx, level=level, level_index=level_index,
            volume=volume, limit_kind=kind,
            # 手数是按这个金额反推的 → 记在计划上，供事件与诊断查看
            tier_amount=float(target or 0.0),
        )
        if plan is None:
            return None
        plan.volume_formula = (
            f"命中档目标 {target}（存量 {current_lot} 手）− 存量到 {_trim_price(tp_ref)} 的预估盈亏 "
            f"{round(projected_pl, 2)} = {round(abs(target) - projected_pl, 2)}，"
            f"每手止盈 {_trim_price(manual_scatter.profit_per_lot(entry, tp_ref, _as_float(spec.get('tick_size')), _as_float(spec.get('tick_value'))))}"
            f"，手数 {plan.volume}"
        )
        plan.profit_per_lot = manual_scatter.profit_per_lot(
            entry, tp_ref,
            _as_float(spec.get("tick_size")),
            _as_float(spec.get("tick_value")),
        )
        # 自有止损：配了就带上，但必须落在入场价的反方向，否则券商拒掉整张单
        order_sl = None
        if own_sl > 0:
            if manual_scatter.sl_is_sendable(
                direction, own_sl, entry,
                stops_level=int(spec.get("stops_level") or 0),
                point=_as_float(spec.get("point"), 0.0),
            ):
                order_sl = own_sl
            else:
                logger.info(
                    "task %s price level pending without stop loss: %s %s entry %s sl %s",
                    self.task_id, direction, kind, entry, own_sl,
                )
        plan.own_sl = float(order_sl or 0.0)
        return plan

    async def _place_price_level(
        self, plan, positions: list[dict], book: list[dict],
    ) -> bool:
        """挂出指定价档位的挂单。

        - 挂单价 = 指定价（固定，**不改价**——改了就违背「成交价正好等于指定价」）
        - 止损 = 自有止损（可能没有：配的不合法时券商会拒掉整张单）
        - 止盈 = 不写：成交后由它接管该方向的止盈（立起「按指定价算止盈」的
          分支），存量与它的 TP 统一对齐到档位填的止盈价（`_observe_price_level_fills`
          → `_lot_sltp_sync`）。挂单阶段还没成交，写上去也是白写。
        """
        try:
            res = dict(await self._exec(
                self._mt5.place_pending_order,
                self.symbol, plan.action, plan.volume, plan.entry,
                plan.own_sl or None, None,
                plan.comment, self.magic, plan.limit_kind,
            ) or {})
        except Exception as e:  # noqa: BLE001
            logger.warning("task %s place price level failed: %s", self.task_id, e)
            res = {"success": False, "error": str(e)}
        if not res.get("success"):
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"指定价挂单失败：{res.get('error') or 'pending order failed'}",
                detail={
                    "kind": "price_level",
                    "limit_action": "place",
                    "price_level": True,
                    "entry_price": plan.entry,
                    "tp_ref": plan.tp_ref,
                    "own_sl": plan.own_sl or None,
                    "volume": plan.volume,
                    "error": str(res.get("error") or ""),
                },
            )
            return False
        ticket = int(res.get("order") or res.get("ticket") or 0)
        # 记下这张单：重连后靠它知道已经挂过，不重复挂；
        # 成交后靠它把「档位参数」接续到持仓上（自有止损从这里锁定）。
        self._price_pending[ticket] = {
            "ticket": ticket,
            "type": plan.action,
            "volume": plan.volume,
            "entry": plan.entry,
            "tp_ref": plan.tp_ref,
            "own_sl": plan.own_sl,
            "kind": plan.limit_kind,
            "level_index": plan.level_index,
            "comment": plan.comment,
            # 挂单时用的目标金额：手数是按它反推的。记下来供诊断查看
            # （成交后的止盈价按「成交后手数命中的档位」重算，不依赖它）。
            "tier_amount": float(plan.tier_amount or 0.0),
            "time": time.time(),
        }
        # 按盘上真实数量重数（`_price_pending` 只记指定价这一类，
        # 盘上还可能有逆势限价单等别的挂单）
        await self._recount_pending_orders()
        await self._emit_progress(
            "cnt_limit", phase="running", positions=positions,
            last_order={"ticket": ticket, "price": plan.entry, "volume": plan.volume},
            message=describe_price_level(plan, verb="挂出"),
            detail={
                "kind": "price_level",
                "limit_action": "place",
                "price_level": True,
                "level_index": plan.level_index,
                "entry_price": plan.entry,
                "tp_ref": plan.tp_ref,
                "own_sl": plan.own_sl or None,
                "volume": plan.volume,
                "volume_formula": plan.volume_formula,
                "profit_per_lot": plan.profit_per_lot,
            },
        )
        return True

    async def _sync_price_level(
        self, event: MarketEvent, positions: list[dict], ctx: PositionCtx,
    ) -> bool:
        """维持指定价档位的那一张挂单；返回 True 表示这一档走的是指定价路径。

        在途挂单身份（手数 + 档位号）没变就留着；变了就撤掉重挂。
        **价格永远不改**：指定价的成交价必须正好等于指定价，改价就违背了
        「手数按这个价反推」的前提。

        返回 False = 这一档不是指定价档位 → 调用方继续走正常的逆势限价流程。
        """
        if self._price_level_target(ctx) is None:
            return False
        # 这一档现在走指定价路径 → 盘上残留的「旧路径」逆势限价单必须撤掉。
        # 两条路径互斥：留着它就会两张单同时在场，同一档被加仓两次。
        if not await self._cancel_stale_counter_limits(positions):
            return True
        spec = await self._manual_symbol_spec()
        if spec is None:
            logger.warning("task %s price level skipped: missing symbol spec", self.task_id)
            await self._recount_pending_orders()
            return True
        plan = await self._price_level_plan(ctx, positions, spec, event)
        if plan is None:
            # 这一档算不出来（没手数 / 现价压在入场价上）：把在途的单撤掉，
            # 否则会挂着一张永远等不到的正确单，而用户以为它在等。
            await self._cancel_price_levels(
                positions, reason="指定价档位暂时挂不了（算不出手数或现价压在入场价上）",
            )
            await self._recount_pending_orders()
            return True
        resting = [
            o for o in (await self._magic_orders() or [])
            if parse_price_level(o.get("comment")) is not None
        ]
        want = price_level_order_key(plan.level_index, plan.volume)
        if len(resting) > 1:
            await self._cancel_price_levels(
                positions, reason="指定价挂单只保留一张",
            )
            resting = []
        current = resting[0] if resting else None
        if current is not None:
            have = counter_pending_key(current.get("comment"), current.get("volume"))
            if have != want:
                await self._cancel_price_levels(
                    positions, reason="指定价档位的手数或档位变了，撤下重挂",
                )
                current = None
        if current is None:
            await self._place_price_level(plan, positions, positions)
            await self._recount_pending_orders()
            return True
        # 身份没变 → 留着不动。价格固定，不改单。
        await self._recount_pending_orders()
        return True

    async def _cancel_price_levels(
        self, positions: list[dict], *, reason: str,
    ) -> bool:
        """撤掉在途的指定价挂单。"""
        resting = [
            o for o in (await self._magic_orders() or [])
            if parse_price_level(o.get("comment")) is not None
        ]
        if not resting:
            self._price_pending.clear()
            return True
        ok = True
        for order in resting:
            ticket = int(order.get("ticket") or 0)
            try:
                res = dict(await self._exec(self._mt5.cancel_order, ticket) or {})
            except Exception as e:  # noqa: BLE001
                logger.warning("task %s cancel price level failed: %s", self.task_id, e)
                ok = False
                continue
            if not res.get("success"):
                logger.warning(
                    "task %s cancel price level failed: %s", self.task_id, res.get("error"),
                )
                ok = False
                continue
            self._price_pending.pop(ticket, None)
        if not ok:
            return False
        # 按盘上真实数量重数（`_price_pending` 只记指定价这一类，
        # 盘上还可能有逆势限价单等别的挂单）
        await self._recount_pending_orders()
        await self._emit_progress(
            "cnt_limit_off", phase="running", positions=positions,
            message=reason,
            detail={
                "kind": "price_level",
                "limit_action": "cancel",
                "price_level": True,
                "ticket": int(resting[0].get("ticket") or 0),
                "price": _as_float(resting[0].get("price_open")),
                "comment": resting[0].get("comment"),
            },
        )
        return True

    async def _observe_price_level_fills(self, positions: list[dict]) -> None:
        """指定价档位的挂单成交后：记账 + 把档位参数接到持仓上。

        「自有止损已锁定」这件事就靠这里落地：成交后把挂单上的自有止损
        记进 `_price_filled`，之后热推改配置也不会动它。

        同时盯住「自有止损被打掉」：票号从持仓里消失 → 置标记（`_price_sl_dropped`），
        标记会被 `_lot_sltp_sync` 消费一次（触发 TP/SL 重算 + 重读余额）。
        """
        alive = {
            int(p.get("ticket") or 0)
            for p in positions or []
            if isinstance(p, dict)
        }
        # 先认成交（把挂单上的档位参数接到持仓上），再认消失
        for pos in positions:
            parsed = parse_price_level(pos.get("comment"))
            if parsed is None:
                continue
            ticket = int(pos.get("ticket") or 0)
            if ticket <= 0 or ticket in self._price_filled:
                continue
            pending = self._price_pending.pop(ticket, None)
            if pending is None:
                # 重启后接上的持仓：从配置里按档位号把这一档的参数还原。
                #
                # 自有止损要取**配置里的 `price_sl`**（用户配的那一道），不是
                # 持仓上的 `sl`——后者可能已经被共同止损改写了（盈亏比 ×
                # 余额），当成自有止损会把这一笔的止损冻结在旧盈亏比上。
                #
                # 档位号能唯一定位一档：成交后该档的 `price_sl` 已锁定，
                # 不会与已开仓位不一致。
                cfg_sl, cfg_tp = self._price_level_sl_tp_refs(parsed[0], parsed[1])
                pending = {
                    "level_index": parsed[1],
                    "entry": _as_float(pos.get("price_open")),
                    "tp_ref": cfg_tp,
                    "own_sl": cfg_sl,
                    "kind": "",
                }
            tp_ref = _as_float(pending.get("tp_ref"), 0.0)
            if tp_ref <= 0:
                # runtime 丢了这一笔的挂单记录 → 从配置里按档位号找回来。
                # 它只是「反推手数的参考价」，没有它这一笔就只是普通仓
                # （出场跟随共同阶梯止盈）。
                tp_ref = self._price_level_tp_ref(parsed[0], parsed[1])
            self._price_filled[ticket] = {
                "ticket": ticket,
                "level_index": pending.get("level_index", parsed[1]),
                "entry": _as_float(pos.get("price_open")),
                "tp_ref": tp_ref,
                "own_sl": _as_float(pending.get("own_sl")),
                "volume": _as_float(pos.get("volume")),
                "side": str(pos.get("type") or "").upper(),
                "comment": str(pos.get("comment") or ""),
            }
            # 成交这一拍**不需要立任何分支**：止盈金额按「该方向当前总手数
            # 命中的档位」算，成交后手数变了 → 命中的档位可能跳 → 止盈价
            # 跟着重算（仓位构成变化会触发 `_lot_sltp_sync` 重算）。
        # 再认消失：设了自有止损的指定价仓不见了 → 自有止损被打掉
        for ticket, info in list(self._price_filled.items()):
            if ticket in alive:
                continue
            if _as_float((info or {}).get("own_sl"), 0.0) > 0:
                self._price_sl_dropped = True
            # 已经不在盘上了，清理掉
            self._price_filled.pop(ticket, None)

    async def _add_position(
        self, decision, positions: list[dict], *, message: Optional[str] = None,
    ) -> None:
        reason = message or describe_decision(decision)
        # 这一笔是**其它类型**的加仓（顺势 / 间距档 / 市价兜底）。
        # 止盈按「加上这一笔之后该方向的总手数命中的档位」算 ——
        # 这一笔带来的手数可能让方向跳档，止盈价跟着跳。
        order_sl, order_tp = await self._stops_on_open(
            decision.action, decision.volume, positions,
        ) or (None, None)
        if order_sl or order_tp:
            reason += f"；止损 {_fmt_stop(order_sl)}，止盈 {_fmt_stop(order_tp)}"
        res = await self._exec(
            self._mt5.place_market_order,
            self.symbol, decision.action, decision.volume,
            order_sl, order_tp, decision_comment(decision), self.magic,
        )
        res = dict(res or {})
        if not res.get("success"):
            logger.warning("task %s add failed: %s", self.task_id, res.get("error"))
            # 失败也带上判定依据，便于对照「本该按什么规则加仓」排查
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"加仓失败：{res.get('error') or 'add order failed'}；{reason}",
                detail={**decision_detail(decision), "error": str(res.get("error") or "")},
            )
            return
        rule_type = int(decision.rule_type)
        if getattr(decision, "smc_key", ""):
            self._smc_used.add(str(decision.smc_key))
        self.add_counts[rule_type] = self.add_counts.get(rule_type, 0) + 1
        self.add_count = sum(self.add_counts.values())
        self.total_orders += 1
        self.total_volume += decision.volume
        logger.info("task %s add #%s: %s", self.task_id, self.add_count, reason)
        await self._emit_progress(
            decision.event_type, phase="running",
            last_order={
                "ticket": res.get("order") or res.get("ticket"),
                "price": res.get("price"),
                "volume": decision.volume,
            },
            message=reason,
            detail={
                **decision_detail(decision),
                "stop_loss": order_sl,
                "take_profit": order_tp,
            },
        )

    async def _maybe_open_manual_scatter(
        self, event: MarketEvent, positions: list[dict],
    ) -> bool:
        """手动分散仓：分批加满后挂出限价单，成交由终端撮合。

        挂单挂上后节点就不盯价了——价格回到入场价时终端自动成交，节点只负责
        成交后把止盈价同步给本魔术号的全部持仓。成功挂出返回 True。
        """
        watches = manual_scatter.extract_watches(self._rules)
        if not watches:
            return False
        self._manual_fired |= manual_scatter.fired_rule_types(positions)
        # 在途的逆势限价单：那几档还没成交，分批算没加完
        pending_counter = await self._manual_counter_pending()
        for watch in watches:
            rule_type = int(watch.get("rule_type") or 0)
            if rule_type in self._manual_fired:
                continue
            cfg = watch.get("cfg") if isinstance(watch.get("cfg"), dict) else {}
            direction = str(watch.get("direction") or "")
            price = manual_scatter.fill_side_price(
                direction,
                bid=_as_float(event.bid),
                ask=_as_float(event.ask),
                fallback=_as_float(event.price),
            )
            entry = _as_float(cfg.get("entry_price"))
            # 不再等「回落到入场」：挂单本身就是等成交的工具，
            # 现价在入场价哪一侧就挂限价单还是止损单（pending_kind 决定）。
            # 只有现价正好压在入场价上时两种单都挂不上，那是券商硬约束。
            # 手动分散仓要等本规则的分批加仓先加完，否则不加。
            # 在途的逆势限价单只阻塞逆势规则上的手动仓（顺势规则的档位不靠限价）
            blocked = manual_scatter.manual_blocked_reason(
                watch.get("rule"), self._manual_rule_added(rule_type),
                pending_counter=pending_counter and rule_type == RULE_TYPE_COUNTER,
            )
            if blocked:
                await self._skip_manual_batch_pending(watch, positions, reason=blocked)
                continue
            if await self._place_manual_pending(
                watch, positions, price=price, event=event,
            ):
                return True
        return False

    async def _place_manual_pending(
        self, watch: dict, positions: list[dict], *, price: float,
        event: Optional[MarketEvent] = None,
    ) -> bool:
        """挂出手动分散仓的限价单。手数在这一刻算死，之后不再随行情变。

        手数按「存量仓位到止盈时刻的预估盈亏」反推：手动仓止盈那一刻的净额
        刚好等于分档第一档的目标金额，与中途行情无关——存量在止盈时刻的盈亏
        由存量开仓价决定（历史事实），手动仓的盈利由固定入场价与止盈价决定。
        存量浮盈抵扣目标、浮亏补进目标，两种情况净额都等于目标金额。

        挂单价就是配置入场价，成交价正好等于它，止盈时刻的净额才对得上。
        """
        rule_type = int(watch.get("rule_type") or 0)
        cfg = watch.get("cfg") if isinstance(watch.get("cfg"), dict) else {}
        spec = await self._manual_symbol_spec()
        if spec is None:
            logger.warning("task %s manual scatter skipped: missing symbol spec", self.task_id)
            return False
        direction = str(watch.get("direction") or "").upper()
        entry = _as_float(cfg.get("entry_price"))
        tp = _as_float(cfg.get("take_profit"))
        sl = _as_float(cfg.get("stop_loss"))
        # 现价正好压在入场价上：限价单与止损单都挂不上（都要严格在现价一侧）
        kind = manual_scatter.pending_kind(direction, price, entry)
        if kind is None:
            logger.debug(
                "task %s manual scatter pending skipped: price %s on entry %s",
                self.task_id, price, entry,
            )
            return False
        current = manual_scatter.current_lot(positions)
        # 存量仓位到止盈时刻的预估盈亏：手动仓止盈那一刻的净额要刚好等于目标金额，
        # 所以先把存量仓位在止盈价处的盈亏折算出来，一并计入要赚的钱。
        # 浮盈抵扣（少开手动仓）、浮亏补上（多开手动仓）——两种情况净额都等于目标。
        # 手动分散仓自己不进基数：它有各自的止盈价与目标金额，混进来会重复计算。
        target = manual_scatter.tier0_pl_amount(watch.get("lot_pl_tiers"))
        projected = manual_scatter.projected_profit(
            manual_scatter.exclude_manual(positions),
            tp,
            _as_float(spec.get("tick_size")),
            _as_float(spec.get("tick_value")),
        )
        projected_pl = projected if target is not None else 0.0
        volume = manual_scatter.compute_volume(
            cfg=cfg,
            current_lot_size=current,
            lot_pl_tiers=watch.get("lot_pl_tiers"),
            tick_size=_as_float(spec.get("tick_size")),
            tick_value=_as_float(spec.get("tick_value")),
            volume_step=_as_float(spec.get("volume_step"), 0.01),
            volume_min=_as_float(spec.get("volume_min"), 0.01),
            volume_max=_as_float(spec.get("volume_max"), 100.0),
            projected_pl=projected_pl,
        )
        if volume is None or volume <= 0:
            logger.debug(
                "task %s manual scatter skipped: no target volume (projected %s)",
                self.task_id, round(projected_pl, 2),
            )
            return False
        # 止损：配了就带上，但必须落在入场价的反方向，否则券商拒掉整张单
        points = _as_float(spec.get("point"), 0.0)
        stops_level = int(spec.get("stops_level") or 0)
        order_sl = None
        if sl > 0:
            if manual_scatter.sl_is_sendable(
                direction, sl, entry, stops_level=stops_level, point=points,
            ):
                order_sl = sl
            else:
                logger.info(
                    "task %s manual scatter pending without stop loss: %s %s entry %s sl %s",
                    self.task_id, direction, kind, entry, sl,
                )
        comment = str(watch.get("comment") or manual_scatter.comment_for(rule_type))[
            :MT5_COMMENT_LIMIT
        ]
        try:
            res = dict(await self._exec(
                self._mt5.place_pending_order,
                self.symbol, direction, volume, entry,
                order_sl, None,   # 止盈不写进挂单：成交后由节点统一同步
                comment, self.magic, kind,
            ) or {})
        except Exception as e:  # noqa: BLE001
            logger.warning("task %s manual scatter pending failed: %s", self.task_id, e)
            res = {"success": False, "error": str(e)}
        if not res.get("success"):
            logger.warning(
                "task %s manual scatter pending failed: %s", self.task_id, res.get("error"),
            )
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"手动分散仓挂单失败：{res.get('error') or 'pending order failed'}",
                detail={
                    **manual_scatter.open_detail(
                        watch, volume, target_pl=None, current_lot_size=current,
                        profit_per_lot_value=0.0,
                    ),
                    "error": str(res.get("error") or ""),
                },
            )
            return False
        ticket = res.get("order") or res.get("ticket")
        # 记下这张单：重连后靠它知道已经挂过，不再重复挂
        #
        # 除了「这张单本身」，还要记下**算它手数时的依据**：
        # - cfg：挂出时的手动仓配置。挂出后后端会把 manual_scatter 从策略配置里
        #   消费掉（单次消费），self._rules 里可能已经没这一块了，重挂时得从这里取。
        # - lot_pl_tiers：挂出时的分档配置。阶梯止盈的批次1 金额变了，手数就得重算；
        #   没有这份快照就看不出该不该重挂。
        self._manual_pending[rule_type] = {
            "ticket": int(ticket or 0),
            "type": direction,
            "volume": volume,
            "price_open": entry,
            "sl": float(order_sl or 0.0),
            "tp": float(tp or 0.0),
            "time": time.time(),
            "cfg": dict(cfg),
            "lot_pl_tiers": dict(watch.get("lot_pl_tiers") or {}),
            "projected_pl": round(projected_pl, 6),
        }
        self._manual_fired.add(rule_type)
        self._manual_state[rule_type] = manual_scatter.STATE_PENDING
        # 手数不在这里计入总手数：挂单还不是持仓，成交后才算
        volume_step = _as_float(spec.get("volume_step"), 0.01)
        target_pl = None if bool(cfg.get("volume_locked") and _as_float(cfg.get("volume")) > 0) else (
            manual_scatter.tier0_pl_amount(watch.get("lot_pl_tiers"))
        )
        per = manual_scatter.profit_per_lot(
            entry, tp,
            _as_float(spec.get("tick_size")),
            _as_float(spec.get("tick_value")),
        )
        reason = manual_scatter.describe_pending(
            watch, volume, target_pl=target_pl, current_lot_size=current,
            profit_per_lot_value=per, volume_step=volume_step,
            projected_pl=projected_pl,
        )
        logger.info("task %s %s", self.task_id, reason)
        await self._emit_progress(
            manual_scatter.PENDING_EVENT, phase="running",
            last_order={"ticket": ticket, "price": entry, "volume": volume},
            message=reason,
            detail=manual_scatter.pending_detail(
                watch, volume, target_pl=target_pl, current_lot_size=current,
                profit_per_lot_value=per, volume_step=volume_step,
                projected_pl=projected_pl, ticket=ticket, kind=kind,
            ),
        )
        return True

    def _manual_rule_added(self, rule_type: int) -> int:
        """本规则已加仓笔数（不含开仓、不含手动仓）。"""
        return int(self.add_counts.get(int(rule_type or 0), 0))

    def _manual_lifecycle(self, rule_type: int) -> str:
        """这条规则的手动单当前处于哪个状态。

        none（没配置 / 已消费）→ pending（挂单在盘上）→ filled（已成交，锁定）
        / void（挂单被撤销，本任务内不再自动挂）。
        """
        rt = int(rule_type or 0)
        state = self._manual_state.get(rt)
        if state:
            return state
        if rt in self._manual_pending:
            return manual_scatter.STATE_PENDING
        if rt in self._manual_open:
            return manual_scatter.STATE_FILLED
        return manual_scatter.STATE_NONE

    async def _manual_pending_can_place(
        self, watch: dict, positions: list[dict], *, spec: dict,
    ) -> bool:
        """按当前配置能不能算出可挂的手数。

        撤旧单之前先问一遍：撤了却挂不上，手动仓就彻底没了（止盈权威、
        止盈联动清仓都挂在它身上）。算不出来就保留旧单——旧单至少还在场。
        """
        cfg = watch.get("cfg") if isinstance(watch.get("cfg"), dict) else {}
        if not cfg:
            return False
        src = manual_scatter.normalize(cfg)
        if src.get("volume_locked") and src.get("volume", 0.0) > 0:
            return True
        target = manual_scatter.tier0_pl_amount(watch.get("lot_pl_tiers"))
        if target is None:
            # 没有目标金额：只有客户手填了手数才挂得出来
            return src.get("volume", 0.0) > 0
        current = manual_scatter.current_lot(positions)
        projected = manual_scatter.projected_profit(
            manual_scatter.exclude_manual(positions),
            _as_float(src.get("take_profit")),
            _as_float(spec.get("tick_size")),
            _as_float(spec.get("tick_value")),
        )
        volume = manual_scatter.compute_volume(
            cfg=cfg,
            current_lot_size=current,
            lot_pl_tiers=watch.get("lot_pl_tiers"),
            tick_size=_as_float(spec.get("tick_size")),
            tick_value=_as_float(spec.get("tick_value")),
            volume_step=_as_float(spec.get("volume_step"), 0.01),
            volume_min=_as_float(spec.get("volume_min"), 0.01),
            volume_max=_as_float(spec.get("volume_max"), 100.0),
            projected_pl=projected if target is not None else 0.0,
        )
        return volume is not None and volume > 0

    def _manual_is_locked(self, rule_type: int) -> bool:
        """这条规则的手动单是否已锁死（已成交：之后一律不许改）。

        PENDING（挂单在盘上）不算锁死——客户可以改参数，节点撤旧单重算重挂。
        """
        return self._manual_lifecycle(rule_type) == manual_scatter.STATE_FILLED

    def _manual_locked_rule_types(self) -> set[int]:
        """已成交、手动仓配置彻底锁死的规则类型。"""
        return {
            rt for rt in (RULE_TYPE_COUNTER, RULE_TYPE_TREND)
            if self._manual_is_locked(rt)
        }

    def _manual_pending_rule_types(self) -> set[int]:
        """挂单还在盘上的规则类型（客户这时改参数，节点会撤旧单重算重挂）。

        客户在这期间把手动单删掉 → 节点撤掉盘上那张单。这条信息要带回执，
        让客户知道保存后会发生什么。
        """
        return {
            rt for rt in (RULE_TYPE_COUNTER, RULE_TYPE_TREND)
            if self._manual_lifecycle(rt) == manual_scatter.STATE_PENDING
        }

    async def _void_manual_pending(
        self, reason: str, *, positions: Optional[list[dict]] = None,
        rule_types: Optional[list[int]] = None,
        discard_fired: bool = False,
        retry_on_failure: bool = False,
    ) -> list[int]:
        """撤掉在途的手动挂单并标记作废。

        阶梯止盈先到达时必须这么做：手动挂单不在 positions 里，市价平仓平不掉它，
        撤单晚了它就会在不该成交的时候成交。

        `discard_fired=True` 时同时撤销「该规则加仓已收口」的标记
        （`_manual_fired`）。用于「配置里删掉了手动单」这个场景：手动单不存在了，
        加仓收口的前提就没了，规则重新变成可加仓，客户重新填参数就能再挂一张。

        `retry_on_failure=True` 时，撤单没被券商确认就不算撤成功：保留 PENDING
        状态，下一拍继续撤。静默当成功会留下「节点以为撤了、券商那边还挂着」
        的孤儿单——那张单随时可能在一个客户已经不认可的配置上成交。

        返回被撤销的规则类型列表。
        """
        targets = (
            [int(rt) for rt in rule_types]
            if rule_types is not None
            else list(self._manual_pending.keys())
        )
        voided: list[int] = []
        for rule_type in targets:
            snap = self._manual_pending.get(rule_type)
            if snap is None:
                continue
            ticket = int(snap.get("ticket") or 0)
            cancelled = False
            if ticket > 0:
                try:
                    res = dict(await self._exec(
                        self._mt5.cancel_order, ticket,
                    ) or {})
                    cancelled = bool(res.get("success"))
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "task %s manual scatter cancel failed #%s: %s",
                        self.task_id, ticket, e,
                    )
            if retry_on_failure and ticket > 0 and not cancelled:
                # 撤单没确认：先不改状态，下一拍再撤（见上面 docstring）
                logger.warning(
                    "task %s manual scatter order #%s cancel not confirmed: "
                    "keep pending and retry next tick",
                    self.task_id, ticket,
                )
                continue
            self._manual_pending.pop(rule_type, None)
            # 作废后本任务不再自动挂这张单（要客户重新设置）
            self._manual_state[rule_type] = manual_scatter.STATE_VOID
            # 记下撤销原因：前端据此显示对应文案（配置已删除 ≠ 阶梯止盈先到）
            self._manual_off_reason[rule_type] = str(reason or "")
            if discard_fired:
                # 配置里已经没有手动单了：加仓收口的前提消失，规则重新可加仓
                self._manual_fired.discard(rule_type)
            voided.append(rule_type)
            text = manual_scatter.describe_pending_off(reason)
            logger.info("task %s %s (#%s)", self.task_id, text, ticket)
            await self._emit_progress(
                manual_scatter.PENDING_OFF_EVENT, phase="running",
                positions=positions or [],
                message=text,
                detail=manual_scatter.pending_off_detail(
                    rule_type, reason, ticket=ticket,
                ),
            )
            if not cancelled and ticket > 0:
                logger.warning(
                    "task %s manual scatter order #%s cancel not confirmed",
                    self.task_id, ticket,
                )
        return voided

    async def _sync_manual_pending_on_update(
        self, positions: list[dict],
    ) -> bool:
        """热推配置后同步在途的手动挂单。

        两种改动都要撤旧单重算手数重挂：
        1. 客户改了手动仓自己的入场 / 止盈 / 止损；
        2. 客户改了**阶梯止盈的批次1 金额**（`lot_pl_tiers.tiers[0].pl_amount`）——
           手动仓手数是按这个金额反推的（目标金额 − 存量预估盈亏）÷ 每手止盈，
           金额变了手数就不对了。

        第 2 种改动容易漏：`pending_matches_cfg` 只比手动仓自己的那几个字段，
        阶梯止盈金额不在里面，光靠它判断会以为「配置没变」就不动挂单。

        已成交（FILLED）的一律不动——客户说了「已成交之后不能再修改了」。
        手填锁定手数时也不动（手数与阶梯止盈金额无关）。
        """
        if not self._manual_pending:
            return False
        spec = await self._manual_symbol_spec()
        if spec is None:
            return False
        stops_level = int(spec.get("stops_level") or 0)
        points = _as_float(spec.get("point"), 0.0)
        changed = False
        for rule_type in list(self._manual_pending):
            snap = self._manual_pending.get(rule_type)
            if snap is None:
                continue
            # 已成交（FILLED）的手动仓配置彻底锁死：阶梯止盈金额再改也不动它
            if self._manual_is_locked(rule_type):
                continue
            cfg = self._manual_watch_cfg(rule_type)
            # 阶梯止盈的批次1 金额变了 → 手动仓手数必须重算。
            # 手动仓手数是按这个金额反推的（目标金额 − 存量预估盈亏）÷ 每手止盈，
            # 金额变了手数就不对了，在途挂单得撤旧单重挂。
            tiers_changed = manual_scatter.tiers_target_changed(
                snap.get("lot_pl_tiers"), self._manual_tiers(rule_type),
            )
            if tiers_changed and self._manual_volume_locked(rule_type, cfg, snap):
                # 手填锁定手数：手数是客户自己敲死的，与阶梯止盈金额无关。
                # 阶梯止盈金额改了只影响存量仓位的共同止盈（另一条路径处理），
                # 这张挂单的手数不动。
                tiers_changed = False
            if cfg is None:
                # 配置里已经没有这条规则的手动单了（客户删掉了手动单 / 关掉了
                # 手动单 / 规则停用 / 入场价=止盈价算出方向）：客户已经不想要
                # 这张单了，盘上那张就不能再留——留着它随时可能在一个客户已经不
                # 认可的配置上成交。
                #
                # 撤掉并作废；同时撤销「该规则加仓已收口」的标记——手动单不存在
                # 了，收口的前提就没了，客户重新填参数就能再挂一张。
                logger.info(
                    "task %s manual scatter M%s removed from config: cancel pending",
                    self.task_id, rule_type,
                )
                await self._void_manual_pending(
                    manual_scatter.OFF_REMOVED,
                    positions=positions, rule_types=[rule_type],
                    discard_fired=True, retry_on_failure=True,
                )
                continue
            if manual_scatter.pending_matches_cfg(
                cfg, snap, stops_level=stops_level, point=points,
            ) and not tiers_changed:
                # 手动仓自己的参数没变，阶梯止盈金额也没变 → 不动它
                # （撤挂会触券商限频）
                continue
            # 手动仓的参数用最新的（热推带来的）
            watch = self._manual_watch(rule_type)
            if watch is None:
                continue
            if tiers_changed:
                # 分档金额一定要用最新的：手数就是按它反推的
                watch["lot_pl_tiers"] = self._manual_tiers(rule_type) or {}
            # **先确认能重挂，再撤旧单**：撤了却挂不上，手动仓就彻底没了。
            # 典型场景：客户把分档停用了 → 算不出手数 → 不能撤。
            if not await self._manual_pending_can_place(
                watch, positions, spec=spec,
            ):
                logger.warning(
                    "task %s manual pending kept: cannot recompute volume for rule %s",
                    self.task_id, rule_type,
                )
                continue
            # 撤旧单（先撤后算，避免两张单同时在场）
            await self._void_manual_pending(
                manual_scatter.OFF_REPLACED,
                positions=positions, rule_types=[rule_type],
            )
            price = self._manual_market_price(watch)
            if price <= 0:
                continue
            if await self._place_manual_pending(
                watch, positions, price=price,
            ):
                changed = True
        return changed

    def _manual_watch(self, rule_type: int) -> Optional[dict]:
        """该规则的手动仓监视项（含 direction / lot_pl_tiers 等上下文）。"""
        for watch in manual_scatter.extract_watches(self._rules):
            if int(watch.get("rule_type") or 0) == int(rule_type):
                return watch
        return None

    def _manual_tiers(self, rule_type: int) -> Optional[dict]:
        """该规则当前的分档手数盈亏配置。

        与 `_manual_watch` 分开取：手动仓那块配置挂出后会被后端消费掉
        （单次消费），但分档配置不会——阶梯止盈金额改了，手数必须跟着重算，
        不能因为手动仓那块被摘了就看不见新金额。
        """
        for raw in self._rules or []:
            if not isinstance(raw, dict):
                continue
            if int(raw.get("type") or 0) != int(rule_type or 0):
                continue
            tiers = raw.get("lot_pl_tiers")
            return tiers if isinstance(tiers, dict) else {}
        return None

    def _manual_volume_locked(
        self, rule_type: int, cfg: Optional[dict], snap: dict,
    ) -> bool:
        """手动仓的手数是不是客户手填锁定的。

        锁定时手数与阶梯止盈金额无关，改金额不该动这张挂单。
        配置以最新的为准，拿不到就退回挂单快照里挂出时的那份。
        """
        raw = cfg if isinstance(cfg, dict) else snap.get("cfg")
        if not isinstance(raw, dict):
            return False
        src = manual_scatter.normalize(raw)
        return bool(src.get("volume_locked") and src.get("volume", 0.0) > 0)

    def _manual_market_price(self, watch: dict) -> float:
        """手动单该按哪一侧现价算（成交侧：BUY=ask，SELL=bid）。"""
        event = self._last_market
        if event is None:
            return 0.0
        direction = str(watch.get("direction") or "")
        return manual_scatter.fill_side_price(
            direction,
            bid=_as_float(event.bid),
            ask=_as_float(event.ask),
            fallback=_as_float(event.price),
        )

    def _add_closed(self, rule_type: int) -> bool:
        """这条规则的加仓是否已收口。

        手动分散仓是本任务的**最后一次加仓**：它一挂出单，这条规则的批次就铺完了，
        不能再开新的分批加仓（逆势 / 顺势都不再）。收口按规则独立判定——逆势的
        手动仓只锁逆势，顺势照常加。
        """
        return manual_scatter.is_add_closed(self._manual_fired, int(rule_type or 0))

    def _closed_rule_types(self) -> set[int]:
        """所有已收口的规则类型。"""
        return manual_scatter.add_closed_rule_types(self._manual_fired)

    def _open_rule_types(self) -> tuple[int, ...]:
        """仍可加仓的规则类型（加仓类）。"""
        closed = self._closed_rule_types()
        return tuple(
            rt for rt in (RULE_TYPE_COUNTER, RULE_TYPE_TREND)
            if rt not in closed
        )

    async def _manual_counter_pending(self) -> bool:
        """还有在途的逆势加仓限价单吗？读失败当作没有，不阻塞手动仓。"""
        try:
            resting = await self._counter_resting_orders()
        except Exception:  # noqa: BLE001
            logger.debug("task %s counter resting read failed", self.task_id, exc_info=True)
            return False
        return bool(resting)

    async def _skip_manual_batch_pending(
        self, watch: dict, positions: list[dict], *, reason: str,
    ) -> None:
        """分批没加完时不记开火：等分批加完、回到入场仍可开。"""
        rule_type = int(watch.get("rule_type") or 0)
        if rule_type in self._manual_batch_logged:
            logger.debug("task %s %s", self.task_id, reason)
            return
        self._manual_batch_logged.add(rule_type)
        logger.info("task %s %s", self.task_id, reason)
        await self._emit_progress(
            "error", phase="running", positions=positions,
            message=reason,
            detail={
                "kind": manual_scatter.DETAIL_KIND,
                "rule_type": rule_type,
                "direction": str(watch.get("direction") or ""),
                "entry_price": _as_float((watch.get("cfg") or {}).get("entry_price")),
                "take_profit": _as_float((watch.get("cfg") or {}).get("take_profit")),
                "error": "batch_pending",
            },
        )

    async def _manual_symbol_spec(self) -> Optional[dict]:
        try:
            raw = dict(await self._exec(self._mt5.symbol_spec, self.symbol) or {})
        except Exception:  # noqa: BLE001
            logger.debug("task %s symbol_spec failed", self.task_id, exc_info=True)
            return None
        if _as_float(raw.get("tick_size")) <= 0 or _as_float(raw.get("tick_value")) <= 0:
            return None
        return raw

    def _manual_runtime_payload(self) -> Optional[dict]:
        payload: dict = {}
        if self._manual_fired:
            payload["manual_fired"] = sorted(self._manual_fired)
        # 手动单生命周期：前端据此区分「挂单在盘上（还能改）」与「已成交（锁定）」
        if self._manual_state:
            payload["manual_state"] = {
                str(int(k)): str(v) for k, v in sorted(self._manual_state.items())
            }
        # 挂单被撤销的原因：前端据此显示对应文案（配置已删除 ≠ 阶梯止盈先到）
        if self._manual_off_reason:
            payload["manual_off_reason"] = {
                str(int(k)): str(v) for k, v in sorted(self._manual_off_reason.items())
            }
        if self._manual_open:
            payload["manual_open"] = manual_scatter.runtime_open_payload(self._manual_open)
        if self._manual_pending:
            payload["manual_pending"] = manual_scatter.runtime_pending_payload(
                self._manual_pending,
            )
        if self._manual_tp_authority:
            payload["manual_tp_authority"] = {
                str(int(k)): round(float(v), 8) for k, v in self._manual_tp_authority.items()
            }
        if self._smc_used:
            payload["smc_used"] = sorted(self._smc_used)
        # 指定价档位：在途挂单与已成交持仓都要落库。
        # - 在途：重连后靠它知道已经挂过，不重复挂（重复挂 = 双倍手数）；
        # - 已成交：靠它还原「自有止损已锁定」这件事（热推回执要据此判定锁定）。
        if self._price_pending:
            payload["price_pending"] = [
                {str(k): v for k, v in sorted(item.items())}
                for _k, item in sorted(self._price_pending.items())
            ]
        if self._price_filled:
            payload["price_filled"] = [
                {str(k): v for k, v in sorted(item.items())}
                for _k, item in sorted(self._price_filled.items())
            ]
        # 止损基准余额：重连后要知道「当前止损是按多少余额算的」，
        # 才能判断客户入金后该不该重算。
        if self._lot_sltp_sl_balance is not None:
            payload["sl_balance"] = round(float(self._lot_sltp_sl_balance), 8)
        return payload or None

    def _manual_authority_tp(self) -> Optional[float]:
        """手动仓在场时的止盈权威价。多条手动仓在场时取规则类型最小的那条。"""
        for rule_type in sorted(self._manual_tp_authority):
            tp = _as_float(self._manual_tp_authority.get(rule_type), 0.0)
            if tp > 0:
                return tp
        return None

    async def _align_positions_to_manual_tp(
        self, positions: list[dict], event: MarketEvent,
    ) -> list[int]:
        """把本魔术号下所有仓位的止盈价对齐到手动仓的止盈价。

        手动仓的止盈价一旦成为权威，其它仓位就不再由「信号分档手数盈亏」反推
        各自的共同止盈——那套价是按加权开仓价算的，和手动仓的绝对价对不上，
        会出现存量仓位先被平掉、手动仓还挂着的情况。

        返回本次改成功的票号列表（空列表表示这次没有改动）。
        """
        tp = self._manual_authority_tp()
        if tp is None:
            return []
        spec = await self._manual_symbol_spec()
        if spec is None:
            return []
        digits = int(spec.get("digits") or 0)
        stops_level = int(spec.get("stops_level") or 0)
        point = _as_float(spec.get("point"), 0.0)
        changed: list[int] = []
        failed = False
        for pos in positions:
            ticket = int(pos.get("ticket") or 0)
            if ticket <= 0:
                continue
            cur_tp = _as_float(pos.get("tp"), 0.0)
            if abs(cur_tp - tp) <= 1e-9:
                continue
            # 止盈价已经落在现价错误一侧时券商会拒单：这次先不改，等价格回来
            if not manual_scatter.tp_is_sendable(
                str(pos.get("type") or ""), tp, _as_float(event.price),
                stops_level=stops_level, point=point,
            ):
                continue
            try:
                res = dict(await self._exec(
                    self._mt5.modify_position_sl, ticket, _as_float(pos.get("sl"), 0.0), tp,
                ) or {})
            except Exception as e:  # noqa: BLE001
                logger.warning("task %s manual tp align failed: %s", self.task_id, e)
                failed = True
                continue
            if not res.get("success"):
                logger.warning(
                    "task %s manual tp align failed: %s", self.task_id, res.get("error"),
                )
                failed = True
                continue
            changed.append(ticket)
        if changed:
            logger.info(
                "task %s manual tp authority %s applied to %d position(s)",
                self.task_id, _fmt_stop(tp), len(changed),
            )
            await self._emit_progress(
                manual_scatter.TP_ALIGN_EVENT, phase="running", positions=positions,
                message=f"手动仓止盈价 {_fmt_stop(tp)} 已同步到 {len(changed)} 笔持仓",
                detail={
                    "kind": manual_scatter.DETAIL_KIND,
                    "take_profit": tp,
                    "aligned_tickets": changed,
                },
            )
        return changed

    async def _observe_manual_pending_fills(
        self, event: MarketEvent, positions: list[dict],
    ) -> bool:
        """检查在途的手动限价单是否已成交；成交则把止盈价同步给全部持仓。

        挂单成交是终端撮合的，节点只在持仓快照里看到它变成了持仓。成交之后
        立刻要做两件事：
        1. 把手动仓的止盈价设为权威（本魔术号所有仓位的止盈都对齐过去）
        2. 记一笔成交事件，让前端看到「挂单成交了」

        返回 True 表示本拍有手动单成交（调用方本拍不要再走分批加仓）。
        """
        if not self._manual_pending:
            return False
        # 在途挂单：还在盘上的手动单。读失败当「不知道」，不能当成已撤单。
        resting = await self._magic_orders()
        resting_by_rule: dict[int, dict] = {}
        if resting is not None:
            for order in resting:
                rt = manual_scatter.pending_rule_type(order)
                if rt is not None:
                    resting_by_rule[rt] = order
        # 持仓快照里带 M1/M2 备注的，就是已成交的手动仓
        held_manual = manual_scatter.snapshot_open(positions)
        filled = False
        for rule_type in list(self._manual_pending):
            snap = held_manual.get(rule_type)
            if snap is None:
                # 还没成交
                if resting is not None and rule_type not in resting_by_rule:
                    # 挂单确定已不在盘上：被撤了或被拒了，
                    # 这条规则的手动仓就此作废，不要再重挂
                    logger.info(
                        "task %s manual scatter M%s pending order gone without fill",
                        self.task_id, rule_type,
                    )
                    self._manual_pending.pop(rule_type, None)
                    self._manual_fired.discard(rule_type)
                    self._manual_state.pop(rule_type, None)
                    continue
                # 挂单还在盘上，但配置里已经没有这条规则的手动单了 → 撤掉。
                #
                # 兜底场景：热推包没送到（节点离线 / WS 断了），但库里的运行快照
                # 已经被改写；节点重连 resume 时拿到的快照没有手动单，而 runtime
                # 里还记着这张挂单——不撤就留下一张永远没人管的孤儿单。
                if self._manual_watch_cfg(rule_type) is None:
                    logger.info(
                        "task %s manual scatter M%s removed from config: cancel pending",
                        self.task_id, rule_type,
                    )
                    await self._void_manual_pending(
                        manual_scatter.OFF_REMOVED,
                        positions=positions, rule_types=[rule_type],
                        discard_fired=True, retry_on_failure=True,
                    )
                continue
            # 成交了
            self._manual_pending.pop(rule_type, None)
            # 已成交：配置彻底锁定，之后一律不许改
            self._manual_state[rule_type] = manual_scatter.STATE_FILLED
            filled = True
            # 成交后手数才计入总手数（挂单期间不是持仓）
            filled_volume = _as_float(snap.get("volume"))
            if filled_volume > 0:
                self.total_volume = round(self.total_volume + filled_volume, 4)
                self.total_orders += 1
            cfg = self._manual_watch_cfg(rule_type)
            tp = _as_float(snap.get("tp"), 0.0)
            if tp <= 0:
                # 挂单上没写止盈（止盈是成交后统一同步的），按配置补上
                tp = _as_float((cfg or {}).get("take_profit"), 0.0)
            if tp > 0:
                self._manual_tp_authority[rule_type] = tp
                # 挂单上没写止盈（止盈是成交后统一同步的），持仓快照里的 tp 也是 0。
                # 这里补上，让随事件落库的 runtime 带上止盈价——重连后它就是权威价。
                snap["tp"] = tp
            # 在场快照立即登记：随事件落库的 runtime 才有票号，
            # 重连后才知道离场的是哪一笔
            self._manual_open[rule_type] = dict(snap)
            # 立刻把存量仓位的止盈价对齐到手动仓 TP，不能等下一拍：
            # 存量原本的共同止盈可能更近（按加权开仓价反推），价格先到那儿
            # 存量就被平掉了，手动仓还挂着
            aligned = await self._align_positions_to_manual_tp(positions, event)
            count = len(aligned)
            reason = manual_scatter.describe_pending_filled(rule_type, snap, aligned=count)
            logger.info("task %s %s", self.task_id, reason)
            await self._emit_progress(
                manual_scatter.PENDING_FILLED_EVENT, phase="running",
                last_order={
                    "ticket": snap.get("ticket"),
                    "price": snap.get("price_open"),
                    "volume": snap.get("volume"),
                },
                message=reason,
                detail=manual_scatter.pending_filled_detail(
                    rule_type, snap, aligned=count,
                ),
            )
        return filled

    def _manual_watch_cfg(self, rule_type: int) -> Optional[dict]:
        """该规则手动仓的配置快照（入口价 / 止盈价）。"""
        for watch in manual_scatter.extract_watches(self._rules):
            if int(watch.get("rule_type") or 0) == int(rule_type):
                cfg = watch.get("cfg")
                return cfg if isinstance(cfg, dict) else None
        return None

    async def _manual_tp_linkage(
        self, event: MarketEvent, positions: list[dict],
    ) -> Optional[str]:
        """跟踪手动分散仓离场；止盈离场且该规则开了联动，就清掉该信号其余持仓。

        返回 done=已清干净并收口；hit=已发起清仓但未确认干净（主循环续平，本拍不再交易）；
        None=无动作。离场原因以出场成交 DEAL_REASON 为准，成交历史还没写进来时用
        平仓侧现价兜底，仍判不出就下一拍再看，最多等 EXIT_RESOLVE_ATTEMPTS 拍。
        """
        current = manual_scatter.snapshot_open(positions)
        gone = manual_scatter.gone_manual(self._manual_open, current)
        # 在场的以真实持仓为准；仍在跟踪但本拍没出现的挪到待确认。
        # 刚下单那拍的持仓采样可能还没包含新仓，下一拍它又出现了：撤回待确认
        self._manual_open = current
        for rule_type in current:
            self._manual_gone.pop(rule_type, None)
            # 权威价跟随真实持仓快照：手动仓的止盈价被改过（比如用户热推配置）后，
            # 这里拿到的是券商侧的实际值，不会拿着过期的价去改其它仓位
            tp = _as_float((current.get(rule_type) or {}).get("tp"), 0.0)
            if tp > 0:
                self._manual_tp_authority[int(rule_type)] = tp
        for rule_type, snap in gone.items():
            self._manual_gone[rule_type] = {**snap, "attempts": 0}
            # 手动仓不在场了，它的止盈价不再权威：撤掉，
            # 否则会一直拿一个已经失效的止盈价去改其它仓位的单
            self._manual_tp_authority.pop(rule_type, None)
        if not self._manual_gone:
            return None
        linked = manual_scatter.linkage_rule_types(self._rules)
        for rule_type in list(self._manual_gone):
            pending = self._manual_gone[rule_type]
            if rule_type not in linked:
                logger.debug(
                    "task %s manual scatter M%s left without tp linkage configured",
                    self.task_id, rule_type,
                )
                self._manual_gone.pop(rule_type, None)
                continue
            deals = await self._manual_exit_deals(pending)
            verdict = manual_scatter.resolve_exit(
                pending, deals,
                bid=_as_float(event.bid), ask=_as_float(event.ask),
                fallback=_as_float(event.price),
            )
            if verdict is None:
                pending["attempts"] = int(pending.get("attempts") or 0) + 1
                if pending["attempts"] >= manual_scatter.EXIT_RESOLVE_ATTEMPTS:
                    logger.info(
                        "task %s manual scatter M%s #%s exit reason unresolved after %s ticks, skip linkage",
                        self.task_id, rule_type, pending.get("ticket"), pending["attempts"],
                    )
                    self._manual_gone.pop(rule_type, None)
                continue
            self._manual_gone.pop(rule_type, None)
            if verdict.get("exit") != manual_scatter.EXIT_TP:
                logger.info(
                    "task %s manual scatter M%s #%s closed by %s, no linkage",
                    self.task_id, rule_type, pending.get("ticket"),
                    manual_scatter.exit_label(verdict.get("reason")),
                )
                continue
            return await self._manual_linked_close(
                rule_type, pending, positions, source=str(verdict.get("source") or ""),
            )
        return None

    async def _manual_exit_deals(self, snap: dict) -> list[dict]:
        """读该魔术号出场成交，用于核对某笔手动仓的离场原因；读不到当作空。"""
        if not hasattr(self._mt5, "exit_deals_by_magic"):
            return []
        since = manual_scatter.exit_lookup_since(snap, self._started_at)
        try:
            deals = await self._exec(self._mt5.exit_deals_by_magic, self.magic, since or None)
        except Exception:  # noqa: BLE001
            logger.debug("task %s exit_deals_by_magic failed", self.task_id, exc_info=True)
            return []
        return list(deals or [])

    async def _manual_linked_close(
        self, rule_type: int, snap: dict, positions: list[dict], *, source: str,
    ) -> str:
        remaining = len(positions)
        reason = manual_scatter.describe_tp_close(rule_type, snap, remaining=remaining)
        detail = manual_scatter.tp_close_detail(
            rule_type, snap, remaining=remaining, source=source,
        )
        logger.info("task %s %s", self.task_id, reason)
        self.request_stop(reason, detail=detail)
        await self._emit_progress(
            manual_scatter.TP_CLOSE_EVENT, phase="closing", positions=positions,
            message=reason, detail=detail,
        )
        return "done" if await self._close_all() else "hit"

    # ------------------------------------------------------------------
    # 以损定量路径（模版2）
    # ------------------------------------------------------------------
    async def _risk_symbol_spec(self) -> SymbolSpec:
        """读一次品种规格并缓存——任务期内合约规格不会变。"""
        if self._risk_spec is None:
            raw = dict(await self._exec(self._mt5.symbol_spec, self.symbol) or {})
            self._risk_spec = SymbolSpec(
                point=_as_float(raw.get("point")),
                digits=int(raw.get("digits") or 5),
                tick_size=_as_float(raw.get("tick_size")),
                tick_value=_as_float(raw.get("tick_value")),
                volume_min=_as_float(raw.get("volume_min")),
                volume_step=_as_float(raw.get("volume_step")),
                volume_max=_as_float(raw.get("volume_max")),
                contract_size=_as_float(raw.get("contract_size")),
                tick_value_source=str(raw.get("tick_value_source") or ""),
                cross_check_ok=bool(raw.get("cross_check_ok", True)),
                cross_check_reason=str(raw.get("cross_check_reason") or ""),
            )
        return self._risk_spec

    async def _risk_margin_gate(self, total_lot: float) -> dict:
        """开仓前的保证金闸门：算所需保证金，超限就拒单（或缩手数）。

        所需保证金用 `mt5.order_calc_margin`（终端按合约规格算的纯算术，
        不依赖历史成交）。可用保证金取账户快照的 `margin_free`。

        顺序很重要：**先尝试缩手数，再判定**。手数缩到上限内就放行（风险更小，
        是保守方向）；缩不动（缩完不足最小手数）才拒单。

        **读不到就放行**：算不出保证金是「不知道」，不是「保证金不够」，
        两者的处置不该一样——fail-closed 会让断连/休市时完全开不了仓。
        """
        if total_lot <= 0:
            return {"ok": True, "reason": "", "scaled_lot": 0.0}
        required = await self._margin_required(self.symbol, self.direction, total_lot)
        free = await self._margin_free()
        gate = margin_guard.margin_gate(required, free)
        out = dict(gate)
        out["scaled_lot"] = 0.0
        if required is None or free is None:
            # 算不出保证金 → 放行（gate.ok 为 True 时走这里）
            return out
        if free <= 0:
            # 可用保证金 <= 0（含负数）：margin_gate 已判定拒单，直接返回
            return out
        if gate.get("ok"):
            return out
        # 超限：先尝试按上限缩手数
        scaled = margin_guard.scale_down_to_margin(
            total_lot, required, free,
            volume_step=self._risk_spec.volume_step if self._risk_spec else 0.0,
            volume_min=self._risk_spec.volume_min if self._risk_spec else 0.0,
        )
        if scaled <= 0:
            # 缩不动：拒单
            out["ok"] = False
            return out
        # 缩完重新算保证金，确认真的落进上限内
        scaled_required = await self._margin_required(self.symbol, self.direction, scaled)
        scaled_gate = margin_guard.margin_gate(scaled_required, free)
        if not scaled_gate.get("ok"):
            out["ok"] = False
            out["reason"] = (
                f"{scaled_gate.get('reason')}；按保证金上限缩手数也放不下"
            )
            return out
        out["ok"] = True
        out["scaled_lot"] = scaled
        out["reason"] = (
            f"按保证金上限把总手数从 {total_lot} 压到 {scaled}"
            f"（可用保证金 {free:.2f}，本次占用上限 "
            f"{margin_guard.DEFAULT_MARGIN_RATIO:.0%}）"
        )
        return out

    async def _margin_required(self, symbol: str, action: str, volume: float) -> Optional[float]:
        """这一笔开仓需要的保证金；读不到返回 None（不是 0）。"""
        calc = getattr(self._mt5, "calc_margin", None)
        if calc is None:
            return None
        try:
            value = await self._exec(calc, symbol, action, volume)
        except Exception:  # noqa: BLE001
            logger.debug("task %s calc_margin failed", self.task_id, exc_info=True)
            return None
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def _margin_free(self) -> Optional[float]:
        """账户可用保证金；读不到返回 None。"""
        try:
            acct = dict(await self._exec(self._mt5.account_info) or {})
        except Exception:  # noqa: BLE001
            logger.debug("task %s account_info failed", self.task_id, exc_info=True)
            return None
        raw = acct.get("free_margin")
        if raw is None:
            raw = acct.get("margin_free")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        return value

    @staticmethod
    def _risk_effective_cfg(cfg: RiskSizedConfig, plan: EntryPlan) -> RiskSizedConfig:
        """缩手或恢复截断后按实际有效风险上限重算 SL/TP，防止按原 risk_amount 拉宽止损。"""
        eff = plan.effective_risk_amount
        if eff > 0 and eff < cfg.risk_amount:
            return replace(cfg, risk_amount=eff)
        return cfg

    async def _risk_quote_pair(self) -> tuple[float, float]:
        """下底仓前的报价对：(开仓侧, 止损触发侧)。

        多单在 ask 成交、止损由 bid 触发，空单相反；止损距离要按触发侧算，阶梯止盈
        则锚在开仓侧，两者差一个点差。手数必须在下单前算出来，所以只能用当前报价
        预估；底仓成交后再用真实成交价把阶梯重锚一次（见 risk_sizing.anchor_to_fill）。
        """
        quotes = dict(await self._exec(self._mt5.quotes, [self.symbol]) or {})
        quote = quotes.get(self.symbol) or next(iter(quotes.values()), {})
        mid = _as_float(quote.get("mid"))
        bid = _as_float(quote.get("bid")) or mid
        ask = _as_float(quote.get("ask")) or mid
        return (ask, bid) if self.direction == "BUY" else (bid, ask)

    async def _risk_open_base(self) -> bool:
        """以损定量开仓：反推总手数 → 下底仓 → 铺开分散仓。

        市价模式底仓立刻成交，随后市价开齐分散仓；限价模式把底仓与全部分散仓一次
        挂成限价，成交与否交给后续采样判定。
        """
        cfg = self._risk_cfg
        assert cfg is not None
        spec = await self._risk_symbol_spec()
        entry_quote, risk_quote = await self._risk_quote_pair()
        plan = risk_sizing.plan_entries(
            cfg,
            direction=self.direction,
            entry_price=entry_quote,
            stop_loss=_as_float(self.entry.get("stop_loss")),
            spec=spec,
            risk_price=risk_quote,
            limit_price=_as_float(self.entry.get("entry_price")),
        )
        if not plan.ok:
            logger.warning("task %s risk sizing rejected: %s", self.task_id, plan.reject)
            await self._emit_progress(
                "error", phase="failed",
                message=f"以损定量无法开仓：{plan.reject}",
                detail={"kind": "risk_sized_reject", "reason": plan.reject},
            )
            await self._finish("failed", f"risk_sizing_rejected: {plan.reject}")
            return False

        # 保证金闸门：风险金额约束的是止损亏损，保证金是另一条线。
        # 合约乘数大的品种（加密货币）按风险反推出的手数可能根本开不出来，
        # 硬开只会换来一堆 `No money` 重试然后被强制平仓。
        guard = await self._risk_margin_gate(plan.total_lot)
        if not guard.get("ok"):
            reason = str(guard.get("reason") or "保证金不足")
            logger.warning("task %s margin gate rejected: %s", self.task_id, reason)
            await self._emit_progress(
                "error", phase="failed",
                message=f"以损定量无法开仓：{reason}",
                detail={"kind": "risk_sized_margin_reject", **guard},
            )
            await self._finish("failed", f"margin_rejected: {reason}")
            return False
        # 闸门缩手数：手数被压到保证金上限内，风险金额随之变小（更保守）
        scaled_lot = _as_float(guard.get("scaled_lot"))
        if scaled_lot > 0 and abs(scaled_lot - plan.total_lot) > 1e-9:
            logger.warning(
                "task %s margin gate scaled lot %s -> %s",
                self.task_id, plan.total_lot, scaled_lot,
            )
            if not risk_sizing.rescale_plan(plan, scaled_lot, spec, cfg):
                reason = f"保证金上限下算不出合法手数（{scaled_lot}）"
                await self._emit_progress(
                    "error", phase="failed",
                    message=f"以损定量无法开仓：{reason}",
                    detail={"kind": "risk_sized_margin_reject", "reason": reason},
                )
                await self._finish("failed", f"margin_rejected: {reason}")
                return False

        self._risk_plan = plan
        self.base_volume = plan.base_volume
        
        # 限价模式：挂单前精确计算止损和止盈参数
        if cfg.is_limit_entry:
            # 取整后的实际手数：止盈加权系数必须用真实手数，不能用配置推算值。
            # 底仓比例为 0 时没有 index 0，不能把第一笔分散仓当成底仓。
            dist = [b for b in plan.batches if b.is_distribute]
            actual_base = plan.base_volume
            actual_per = dist[0].volume if dist else 0.0
            actual_count = len(dist)
            precise_params = risk_sizing.recalc_sl_tp_limit(
                entry_price=plan.entry_price,
                total_lot=plan.total_lot,
                cfg=self._risk_effective_cfg(cfg, plan),
                spec=spec,
                direction=self.direction,
                base_lot=actual_base,
                per_lot=actual_per,
                count=actual_count,
            )
            if precise_params.get('error'):
                logger.warning(
                    "task %s limit precise params failed: %s",
                    self.task_id, precise_params['error'],
                )
            else:
                self._risk_limit_precise_params = precise_params
                
                # 用精确参数更新所有批次
                new_sl_price = precise_params.get('new_sl_price', plan.stop_loss)
                ladder = precise_params.get('ladder', [])
                
                # 更新底仓和分散仓的参数
                for batch in plan.batches:
                    if batch.index < len(ladder):
                        batch.take_profit = ladder[batch.index]
                
                # 更新计划的止损
                plan.stop_loss = new_sl_price
        
        base = next((b for b in plan.batches if b.is_base), None)
        if base is None:
            return await self._risk_open_without_base(plan, cfg, spec, entry_quote)

        # 底仓：止损跟信号，止盈为 0（留给保本与趋势）
        # 限价模式下会用精确的止损价
        res = dict(await self._risk_send_order(
            base, plan.stop_loss, None, self._open_comment(), first=True,
        ) or {})
        res["signal_id"] = self.signal_id
        res["task_id"] = self.task_id
        res["magic"] = self.magic
        res.setdefault("symbol", self.symbol)
        self._attach_latency_marks(res)
        await self._send({"type": "trade_result", "data": res})

        if not res.get("success"):
            logger.warning("task %s base order failed: %s", self.task_id, res.get("error"))
            return False

        pending = bool(res.get("pending"))
        if not pending:
            risk_sizing.anchor_to_fill(plan, cfg, _as_float(res.get("price")), spec)
            self._opened = True
        else:
            # 挂单只是挂上了：_opened 等真正成交时再置，否则一旦挂单被撤，
            # 无持仓会立刻被判成「开过仓又平光了」而收口
            self._pending_orders = 1
        self.total_orders += 1
        self.total_volume += plan.base_volume
        await self._emit_progress(
            "open", phase="opened",
            last_order={
                "ticket": res.get("order") or res.get("ticket"),
                "price": res.get("price"),
                "volume": plan.base_volume,
            },
            message=self._risk_describe_open(plan, cfg, spec),
            detail={
                **self._open_detail(),
                **risk_sizing.plan_detail(plan, cfg, spec),
                "kind": "open",
            },
        )
        # 分散仓紧接着铺开（对齐「订单数量 = 1 + N」）
        if self._stopping:
            return True
        await self._risk_open_pending_distribute(
            quote=_as_float(res.get("price")) or entry_quote,
        )
        return True

    async def _risk_open_without_base(
        self, plan, cfg, spec, entry_quote: float,
    ) -> bool:
        """底仓比例为 0：不下底仓。第一笔分散仓当首单，其余紧接着铺开。"""
        first = next((b for b in plan.batches if b.is_distribute), None)
        if first is None:
            await self._emit_progress(
                "error", phase="failed",
                message="以损定量无法开仓：没有可下的仓位",
                detail={"kind": "risk_sized_reject", "reason": "没有可下的仓位"},
            )
            await self._finish("failed", "risk_sizing_rejected: 没有可下的仓位")
            return False
        res = dict(await self._risk_send_order(
            first, plan.stop_loss, first.take_profit or None,
            risk_sizing.batch_comment(first), first=True,
        ) or {})
        res["signal_id"] = self.signal_id
        res["task_id"] = self.task_id
        res["magic"] = self.magic
        res.setdefault("symbol", self.symbol)
        self._attach_latency_marks(res)
        await self._send({"type": "trade_result", "data": res})
        if not res.get("success"):
            logger.warning("task %s first distribute failed: %s", self.task_id, res.get("error"))
            return False
        if not res.get("pending"):
            risk_sizing.anchor_to_fill(plan, cfg, _as_float(res.get("price")), spec)
            self._opened = True
        else:
            self._pending_orders = 1
        # index 0 空着：下一档从 first.index + 1 起，和「见过 R3B{n} 则 filled=n+1」对齐
        self.total_orders = first.index + 1
        self.add_count += 1
        self.total_volume += first.volume
        await self._emit_progress(
            "open", phase="opened",
            last_order={
                "ticket": res.get("order") or res.get("ticket"),
                "price": res.get("price"),
                "volume": first.volume,
            },
            message=self._risk_describe_open(plan, cfg, spec),
            detail={
                **self._open_detail(),
                **risk_sizing.plan_detail(plan, cfg, spec),
                "kind": "open",
            },
        )
        if self._stopping:
            return True
        await self._risk_open_pending_distribute(
            quote=_as_float(res.get("price")) or entry_quote,
        )
        return True

    async def _risk_send_order(self, batch, stop_loss: float,
                               take_profit: Optional[float], comment: str, *, first: bool = False) -> dict:
        """按计划里这一档的开仓方式下单：有挂单价就挂限价，否则市价。
        
        限价模式下使用精确计算的TP；市价模式下使用原始计划的TP。
        """
        # 限价模式：使用精确计算的参数
        if batch.is_pending and self._risk_limit_precise_params:
            precise = self._risk_limit_precise_params
            if precise.get('error') is None:
                # 从阶梯中获取这一档的TP（跳过底仓，底仓不设止盈）
                if batch.index > 0 and batch.index < len(precise.get('ladder', [])):
                    take_profit = precise['ladder'][batch.index]
                # 使用精确的止损价
                stop_loss = precise.get('new_sl_price', stop_loss)
        
        if batch.is_pending:
            return dict(await self._exec(
                self._mt5.place_pending_order,
                self.symbol, self.direction, batch.volume, batch.price,
                stop_loss, take_profit, comment, self.magic,
            ) or {})
        place_order = self._mt5.place_market_order
        if first and self.entry.get("capture_balance_before_open") is True:
            place_order = partial(place_order, capture_balance_before_open=True)
        return dict(await self._exec(
            place_order,
            self.symbol, self.direction, batch.volume,
            stop_loss, take_profit, comment, self.magic,
        ) or {})

    async def _emit_limit_filled(self, positions: list[dict]) -> None:
        """限价挂单首次成交：单独记一笔事件，后台能看出等了多久才进场。"""
        digits = self._risk_spec.digits if self._risk_spec else 5
        filled = min(positions, key=lambda p: (p.get("time") or 0, p.get("ticket") or 0))
        price = _as_float(filled.get("price_open"))
        waited = max(0, int(time.time() - self._started_at))
        await self._emit_progress(
            "open", phase="running", positions=positions,
            message=(
                f"限价单成交：{len(positions)} 笔进场，首笔 @{round(price, digits)}，"
                f"挂单等待 {waited} 秒"
            ),
            detail={
                "kind": "risk_sized_limit_filled",
                "price": price,
                "position_count": len(positions),
                "waited_seconds": waited,
            },
        )

    async def _risk_modify_sl_tp_market(self, positions: list[dict], cfg: RiskSizedConfig, 
                                        plan: EntryPlan) -> None:
        """市价开仓，所有持仓成交后改一次SL和TP。"""
        spec = self._risk_spec
        if spec is None:
            logger.warning("task %s cannot modify SL/TP: no spec", self.task_id)
            return
        
        # 计算新的精确参数
        precise = risk_sizing.recalc_sl_tp_market(
            positions=positions,
            cfg=self._risk_effective_cfg(cfg, plan),
            spec=spec,
            direction=self.direction,
        )
        
        if precise.get('error'):
            logger.warning("task %s modify SL/TP failed: %s", self.task_id, precise['error'])
            return
        
        new_sl_price = precise['new_sl_price']
        ladder = precise['ladder']
        
        # 1. 改所有单的止损
        logger.info(
            "task %s modifying SL to %s for all positions (count=%s)",
            self.task_id, new_sl_price, len(positions),
        )
        
        # 改单异常不能带崩 runner：改单失败只影响这一轮精确化，
        # 异常要吞掉并记账，否则会一路抛到 _run 的「runner crashed」。
        try:
            res_sl = await self._exec(
                self._mt5.modify_sl_by_magic,
                self.magic, new_sl_price,
            ) or {}
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "task %s modify SL raised: %s", self.task_id, e,
            )
            res_sl = {"success": False, "error": str(e)}
        
        if not res_sl.get('success'):
            logger.warning("task %s modify SL failed: %s", self.task_id, res_sl.get('error'))
            # 记录但继续处理TP
        else:
            logger.info("task %s SL modified successfully to %s", self.task_id, new_sl_price)
        
        # 2. 改分散仓的止盈
        modified_count = 0
        for pos in positions:
            # 从备注识别批次号
            batch_idx = risk_sizing.parse_batch_comment(pos.get('comment'))
            if batch_idx is None:
                # 底仓，跳过（TP保持为0）
                continue
            
            # 分散仓，改TP
            if 0 <= batch_idx < len(ladder):
                new_tp = ladder[batch_idx]
                ticket = pos.get('ticket')
                
                # 单笔改单失败不能带崩整个 runner：一笔失败只少改这一档，
                # 剩下的照常改。异常要吞掉并记账，否则会一路抛到 _run 的
                # 「runner crashed」，把整批持仓判成 faulted。
                try:
                    res_tp = await self._exec(
                        self._mt5.modify_position_sl,
                        ticket, new_sl_price, new_tp,
                    ) or {}
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "task %s distribute B%d ticket=%s TP modify raised: %s",
                        self.task_id, batch_idx, ticket, e,
                    )
                    continue
                
                if res_tp.get('success'):
                    modified_count += 1
                    logger.info(
                        "task %s distribute B%d ticket=%d TP modified to %s",
                        self.task_id, batch_idx, ticket, new_tp,
                    )
                else:
                    logger.warning(
                        "task %s distribute B%d ticket=%d TP modify failed: %s",
                        self.task_id, batch_idx, ticket, res_tp.get('error'),
                    )
        
        self._risk_sl_tp_modified = True
        
        await self._emit_progress(
            "open", phase="running",
            message=(
                f"精确止损止盈已调整：止损改为 {round(new_sl_price, spec.digits)}，"
                f"{modified_count} 个分散仓止盈已更新"
            ),
            detail={
                "kind": "risk_sized_sl_tp_adjusted",
                "new_sl_price": new_sl_price,
                "new_sl_distance": precise['new_sl_distance'],
                "modified_tp_count": modified_count,
            },
        )

    async def _risk_open_pending_distribute(self, *, quote: float,
                                           positions: Optional[list[dict]] = None) -> int:
        """把尚未开出的分散仓一次打齐。返回成功笔数。"""
        cfg, plan = self._risk_cfg, self._risk_plan
        if cfg is None or plan is None or not plan.ok:
            return 0
        opened = 0
        for batch in risk_sizing.pending_batches(plan, filled=self.total_orders):
            # stop 到达后立刻停手，余下分散仓不再打；外层循环会去平仓
            if self._stopping:
                break
            ok = await self._risk_add_batch(batch, plan, cfg, quote, positions or [])
            if not ok:
                break
            opened += 1
        return opened

    async def _risk_rebuild_plan(self, positions: list[dict], point: float) -> None:
        """恢复后按真实持仓重建建仓计划。

        断线时计划已随进程丢失，而持仓上还挂着当初写进 MT5 的止损：用最早一笔的
        开仓价与止损价就能把计划还原出来。当初的点差已无从查起，用当前点差近似。
        若止损已被保本移动过（不在不利侧），plan_entries 会拒绝重建，此时降级为
        只监控到全平，不再补开分散仓也不再动止损。

        已开档位按 R3B* 备注还原，不能用持仓笔数——中间档止盈离场后笔数会变少，
        误当「未开完」会重复开分散仓、突破 risk_amount。
        """
        del point  # 点差改由当前买卖价差近似，保留参数兼容调用方
        cfg = self._risk_cfg
        if cfg is None or not positions:
            return
        earliest = min(positions, key=lambda p: (p.get("time") or 0, p.get("ticket") or 0))
        spec = await self._risk_symbol_spec()
        entry_quote, risk_quote = await self._risk_quote_pair()
        spread = abs(entry_quote - risk_quote)
        sign = 1 if self.direction == "BUY" else -1
        entry_price = _as_float(earliest.get("price_open"))
        plan = risk_sizing.plan_entries(
            cfg,
            direction=self.direction,
            entry_price=entry_price,
            stop_loss=_as_float(earliest.get("sl")),
            spec=spec,
            risk_price=entry_price - sign * spread,
            # 限价模式：成交价就是当初的挂单价，用它还原阶梯与手数
            limit_price=entry_price if cfg.is_limit_entry else 0.0,
        )
        if not plan.ok:
            logger.info(
                "task %s resume without risk plan (%s): monitor only",
                self.task_id, plan.reject,
            )
            self._breakeven_done = True
            return
        self._risk_plan = plan
        self.base_volume = plan.base_volume
        filled = risk_sizing.filled_orders_from_positions(positions)
        held_lot = round(
            sum(_as_float(p.get("volume")) for p in positions),
            spec.volume_digits,
        )
        pending = risk_sizing.pending_batches(plan, filled=filled)

        # 用在场持仓单笔手数与原计划对应档位比对（避免把「中间档已止盈离场」误判成缩手）
        scaled_before = False
        for pos in positions:
            pos_vol = _as_float(pos.get("volume"))
            idx = risk_sizing.parse_batch_comment(pos.get("comment"))
            target_batch = plan.batch_at(idx if idx is not None else 0)
            if target_batch is not None and pos_vol > 0 and pos_vol < target_batch.volume * 0.9:
                scaled_before = True
                break

        def _apply_kept(kept_batches: list, eff_lot: float) -> None:
            nonlocal filled
            if kept_batches:
                plan.batches = kept_batches
            else:
                plan.batches = plan.batches[:1]
                filled = max(filled, plan.batches[0].index + 1)
            plan.total_lot = eff_lot
            plan.effective_risk_amount = round(eff_lot * plan.loss_per_lot, 6)
            self._risk_sl_tp_modified = True

        if scaled_before:
            _apply_kept([b for b in plan.batches if b.index < filled], held_lot)
            logger.warning(
                "task %s resume detected margin-scaled positions (held_lot=%s), skip pending adds",
                self.task_id, held_lot,
            )
        elif pending:
            rem_lot = round(sum(b.volume for b in pending), spec.volume_digits)
            guard = await self._risk_margin_gate(rem_lot)
            if not guard.get("ok"):
                _apply_kept([b for b in plan.batches if b.index < filled], held_lot)
                logger.warning(
                    "task %s resume margin gate blocked remaining %s lots: %s",
                    self.task_id, rem_lot, guard.get("reason"),
                )
            else:
                scaled_lot = _as_float(guard.get("scaled_lot"))
                if 0 < scaled_lot < rem_lot - 1e-9:
                    kept_pending = []
                    acc = 0.0
                    for b in pending:
                        if acc + b.volume <= scaled_lot + 1e-9:
                            kept_pending.append(b)
                            acc += b.volume
                        else:
                            break
                    kept = [b for b in plan.batches if b.index < filled] + kept_pending
                    new_total = round(sum(b.volume for b in kept), spec.volume_digits) if kept else held_lot
                    _apply_kept(kept, new_total)
                    logger.warning(
                        "task %s resume margin gate capped pending lots %s -> %s (%d batches kept)",
                        self.task_id, rem_lot, scaled_lot, len(kept_pending),
                    )
        elif held_lot < plan.total_lot * 0.9:
            plan.effective_risk_amount = round(held_lot * plan.loss_per_lot, 6)
            self._risk_sl_tp_modified = True

        self.total_orders = max(self.total_orders, filled)
        self.add_count = max(self.add_count, max(0, filled - 1))
        logger.info(
            "task %s risk resume: filled=%s positions=%s pending=%s",
            self.task_id, filled, len(positions),
            len(risk_sizing.pending_batches(plan, filled=filled)),
        )

    async def _risk_advance(self, event: MarketEvent, positions: list[dict]) -> bool:
        """推进以损定量任务：先补齐未开的分散仓，再改单（市价模式），再看保本。返回 True 表示本轮已有动作。"""
        cfg, plan = self._risk_cfg, self._risk_plan
        if cfg is None or plan is None or not plan.ok:
            return False
        
        # 市价模式：计划里的单都发出去之后改一次 SL/TP。
        # 没有底仓时 total_orders 比真实笔数多 1（空出的 index 0），
        # 不能再用 total_orders >= order_count 判断，否则会早改一档。
        if not cfg.is_limit_entry and not self._risk_sl_tp_modified:
            pending_left = risk_sizing.pending_batches(plan, filled=self.total_orders)
            if not pending_left and positions:
                # 确认持仓笔数是否达到预期
                position_count = len(positions)
                if position_count >= plan.order_count - 1:  # 允许一点误差
                    await self._risk_modify_sl_tp_market(positions, cfg, plan)
                    # 改单完成后继续处理其他逻辑
        
        pending = risk_sizing.pending_batches(plan, filled=self.total_orders)
        if pending:
            opened = await self._risk_open_pending_distribute(
                quote=event.price, positions=positions,
            )
            if opened:
                return True
        # 按次模式触发过后不再看；循环模式持续监控（改单本身会跳过已到位的止损）
        if self._breakeven_done and not cfg.breakeven_is_loop:
            return False
        spec = self._risk_spec
        move = risk_sizing.breakeven_move(
            cfg, plan, positions=positions, price=event.price,
            digits=(spec.digits if spec else 5),
            tick_size=(spec.tick_size if spec else 0.0),
        )
        if move is not None:
            await self._risk_move_breakeven(move, positions, cfg=cfg)
            return True
        return False

    async def _risk_add_batch(self, batch, plan: EntryPlan, cfg: RiskSizedConfig,
                              price: float, positions: list[dict]) -> bool:
        """开一笔分散仓；共用信号止损，挂阶梯上属于自己的那一档止盈。成功返回 True。"""
        spec = await self._risk_symbol_spec()
        reason = risk_sizing.describe_batch(plan, cfg, batch, spec, price)
        res = await self._risk_send_order(
            batch, plan.stop_loss, batch.take_profit or None,
            risk_sizing.batch_comment(batch),
        )
        detail = risk_sizing.batch_detail(plan, cfg, batch, spec, price)
        if not res.get("success"):
            logger.warning("task %s distribute %s failed: %s", self.task_id, batch.index, res.get("error"))
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"分散仓失败：{res.get('error') or 'distribute order failed'}；{reason}",
                detail={**detail, "error": str(res.get("error") or "")},
            )
            return False
        self.add_count += 1
        self.total_orders += 1
        self.total_volume += batch.volume
        if res.get("pending"):
            self._pending_orders += 1
        logger.info(
            "task %s distribute %s %s: %s",
            self.task_id, batch.index, "placed" if res.get("pending") else "filled", reason,
        )
        await self._emit_progress(
            "add_trend", phase="running",
            last_order={
                "ticket": res.get("order") or res.get("ticket"),
                "price": res.get("price"),
                "volume": batch.volume,
            },
            message=reason,
            detail=detail,
        )
        return True

    async def _risk_move_breakeven(self, move, positions: list[dict], *,
                                   cfg: RiskSizedConfig) -> None:
        """浮盈达标：把该魔术号全部持仓的止损挪到加权均价。"""
        digits = self._risk_spec.digits if self._risk_spec else 5
        reason = move.describe(digits)
        res = dict(await self._exec(
            self._mt5.modify_sl_by_magic, self.magic, move.stop_loss,
        ) or {})
        if not res.get("success"):
            err = _trade_error_text(res)
            logger.warning("task %s breakeven failed: %s", self.task_id, res)
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"保本止损设置失败：{err}；{reason}",
                detail={
                    **move.detail(),
                    "error": err,
                    "retcode": res.get("retcode"),
                    "modified": res.get("modified"),
                },
            )
            return
        # 按次：成功一次即置位；循环：保持监控，下次止损被拉回或均价变化时可再移
        if not cfg.breakeven_is_loop:
            self._breakeven_done = True
        logger.info("task %s breakeven: %s", self.task_id, reason)
        await self._emit_progress(
            "breakeven", phase="running", positions=positions,
            message=reason,
            detail={**move.detail(), "modified": res.get("modified")},
        )

    def _risk_describe_open(self, plan: EntryPlan, cfg: RiskSizedConfig,
                            spec: SymbolSpec) -> str:
        """以损定量首单的开单原因：信号来源 + 手数是怎么反推出来的。"""
        if plan.base_volume <= 0:
            head = (
                f"策略信号无底仓：{self.direction} {self.symbol}"
                f"（托管策略「{self._strategy_name()}」）"
            )
        else:
            head = (
                f"策略信号底仓：{self.direction} {self.symbol} "
                f"{plan.base_volume} 手（托管策略「{self._strategy_name()}」）"
            )
        return "；".join([
            head,
            risk_sizing.describe_plan(plan, cfg, spec),
            f"信号 {self.signal_id or '—'}",
        ])

    # ------------------------------------------------------------------
    # 网格路径（模版3）
    # ------------------------------------------------------------------
    async def _grid_symbol_spec(self) -> grid_trading.SymbolSpec:
        """读一次品种规格并缓存。"""
        if self._grid_spec is None:
            raw = dict(await self._exec(self._mt5.symbol_spec, self.symbol) or {})
            self._grid_spec = grid_trading.SymbolSpec(
                point=_as_float(raw.get("point")),
                digits=int(raw.get("digits") or 5),
                volume_min=_as_float(raw.get("volume_min")),
                volume_step=_as_float(raw.get("volume_step")),
                volume_max=_as_float(raw.get("volume_max")),
                stops_level=int(raw.get("stops_level") or 0),
            )
        return self._grid_spec

    async def _grid_quote(self, *, entry: bool = False) -> float:
        """取当前价。

        默认与 MarketHub 的口径一致（多头 bid / 空头 ask），保证 `_grid_prev_price`
        与事件价在点差的同一侧。entry=True 取真实入场价（多头 ask / 空头 bid）——
        挂单的成交侧就是这个价：BUY LIMIT 必须挂在 ask 下方、SELL LIMIT 必须挂在
        bid 上方，用错一侧会被券商直接拒单。
        """
        quotes = dict(await self._exec(self._mt5.quotes, [self.symbol]) or {})
        quote = quotes.get(self.symbol) or next(iter(quotes.values()), {})
        if entry:
            key = "ask" if self.direction == "BUY" else "bid"
        else:
            key = "bid" if self.direction == "BUY" else "ask"
        return _as_float(quote.get(key)) or _as_float(quote.get("mid"))

    async def _grid_account_reject(self) -> Optional[str]:
        """网格按「一格一笔持仓 + comment 记格位」运行，净持仓账户会把仓位合并。"""
        try:
            acct = dict(await self._exec(self._mt5.account_info) or {})
        except Exception:  # noqa: BLE001
            logger.debug("task %s read account_info failed", self.task_id, exc_info=True)
            return None
        mode = str(acct.get("margin_mode") or "").strip().lower()
        # 读不到模式的旧节点 / 模拟环境不拦截，只拦明确的非对冲账户
        if not mode or mode == "hedging":
            return None
        return f"账户为 {mode} 模式，网格需要对冲（hedging）账户才能逐格持仓"

    async def _grid_open_first(self) -> bool:
        """网格启动：建计划 → 等触发价 → 挂出入场单。"""
        cfg = self._grid_cfg
        assert cfg is not None
        spec = await self._grid_symbol_spec()
        reject = await self._grid_account_reject()
        if reject is None:
            plan = grid_trading.plan_grid(
                cfg, signal_action=self.entry.get("action") or self.direction, spec=spec,
            )
            reject = plan.reject if not plan.ok else None
        else:
            plan = grid_trading.GridPlan(side=self.direction, reject=reject)
        if reject:
            logger.warning("task %s grid rejected: %s", self.task_id, reject)
            await self._emit_progress(
                "error", phase="failed",
                message=f"网格无法启动：{reject}",
                detail={"kind": "grid_plan", "reason": reject},
            )
            await self._finish("failed", f"grid_rejected: {reject}")
            return False

        self._grid_plan = plan
        self.direction = plan.side
        self.base_volume = plan.lot_per_grid
        # 「终止即清仓」才把终止价写进挂单当止损；「保留持仓」那条不写
        self._grid_sl_on_position = bool(cfg.close_on_stop)

        price = await self._grid_quote()
        self._grid_prev_price = price
        if not plan.triggered and not grid_trading.trigger_reached(
            cfg, price, prev_price=0.0,
        ):
            # 未到触发价：进入事件循环等待，空仓存活靠 hold_when_empty
            self._opened = True
            await self._emit_progress(
                "open", phase="running",
                message=(
                    f"网格等待触发价 {cfg.trigger_price}，现价 {price}；"
                    + grid_trading.describe_plan(plan, cfg, spec)
                ),
                detail={
                    **self._open_detail(),
                    **grid_trading.plan_detail(plan, cfg, spec),
                    "kind": "grid_plan",
                    "waiting_trigger": True,
                },
            )
            return True

        plan.triggered = True
        return await self._grid_place_orders(price)

    async def _grid_place_orders(self, price: float) -> bool:
        """按当前价把可挂的格位挂成入场限价单。

        挂单口径：每一格在自己的**入场价**上挂一张限价单，成交后由券商端止盈在
        **出场价**平掉。只有入场价落在现价正确一侧的格位才挂得上（多头的 BUY
        LIMIT 在现价下方、空头的 SELL LIMIT 在现价上方），另一半等价格走过去
        之后由下一轮补挂。

        止盈写进挂单：成交即带着出场价，不需要节点抢时间，也省掉一次改单往返。
        出场价不满足券商的 stops_level 时**不挂这一格**——券商拒的是整张单，
        挂着止盈却挂不上去比少挂一格糟糕得多。
        """
        cfg, plan = self._grid_cfg, self._grid_plan
        assert cfg is not None and plan is not None
        spec = await self._grid_symbol_spec()
        first_run = not self._opened

        placed: list[int] = []
        if price > 0:
            # 用成交侧报价判断挂单方向：BUY LIMIT 必须在 ask 下方、SELL LIMIT 在 bid 上方
            entry_quote = await self._grid_quote(entry=True) or price
            candidates = grid_trading.placeable_levels(plan, entry_quote)
            for level in candidates:
                if not grid_trading.can_place_more(plan, cfg):
                    break
                if level in plan.pending or level in plan.holdings:
                    continue
                if not grid_trading.tp_is_sendable(
                    plan, level, stops_level=spec.stops_level, point=spec.point,
                ):
                    logger.info(
                        "task %s grid L%s skipped: exit price too close to entry",
                        self.task_id, level,
                    )
                    continue
                if await self._grid_place_level(level, price, positions=[]):
                    placed.append(level)

        self._opened = True
        self._grid_prev_price = price
        if not first_run:
            # 补挂是常规动作，不必每轮都上报一次「open」——
            # 事件流里全是 open 会把真正的开仓信号淹掉。
            return True
        msg = grid_trading.describe_plan(plan, cfg, spec)
        if placed:
            msg = f"网格挂出入场单 {len(placed)} 张；{msg}"
        else:
            msg = f"网格启动（当前价位无格可挂）；{msg}"
        await self._emit_progress(
            "open", phase="opened" if placed else "running",
            message=msg,
            detail={
                **self._open_detail(),
                **grid_trading.plan_detail(plan, cfg, spec),
                "kind": "grid_plan",
                "placed_levels": placed,
            },
        )
        return True

    def _grid_runtime_payload(self) -> Optional[dict]:
        """网格运行态快照：触发 / 平移 / 当前网格线，供服务端落库与重连还原。"""
        plan = self._grid_plan
        if plan is None or not plan.ok:
            return None
        return {
            "triggered": bool(plan.triggered),
            "shift_count": int(plan.shift_count),
            "levels": list(plan.levels),
            "stop_lower": plan.stop_lower or 0.0,
            "stop_upper": plan.stop_upper or 0.0,
            "side": plan.side,
            "lot_per_grid": plan.lot_per_grid,
            # 在途挂单的格位映射：断线恢复时靠它认出盘上已有的单，不重复挂
            "pending_levels": sorted(plan.pending.keys()),
            "total_orders": self.total_orders,
            "total_volume": round(self.total_volume, 4),
            "started_at": self._started_at,
        }

    def _apply_grid_runtime(self, plan: "grid_trading.GridPlan", runtime: dict) -> bool:
        """用落库的 runtime 还原网格线与触发态；字段齐全返回 True。"""
        levels = runtime.get("levels")
        if not isinstance(levels, list) or len(levels) < 3:
            return False
        try:
            restored = [float(x) for x in levels]
        except (TypeError, ValueError):
            return False
        if any(restored[i + 1] <= restored[i] for i in range(len(restored) - 1)):
            return False
        plan.levels = restored
        plan.triggered = bool(runtime.get("triggered", True))
        try:
            plan.shift_count = int(runtime.get("shift_count") or 0)
        except (TypeError, ValueError):
            plan.shift_count = 0
        plan.stop_lower = _as_float(runtime.get("stop_lower"))
        plan.stop_upper = _as_float(runtime.get("stop_upper"))
        if runtime.get("started_at"):
            try:
                self._started_at = float(runtime["started_at"])
            except (TypeError, ValueError):
                pass
        return True

    async def _grid_rebuild(self, positions: list[dict],
                           orders: Optional[list[dict]] = None) -> None:
        """恢复后按规则重建计划，优先用 runtime 还原，否则用持仓 / 现价猜测。

        在途挂单也要还原：挂单成交后备注会继承到持仓上，所以盘上的挂单与持仓
        带同一套 G4L{绝对格位号} 备注。还原出来的挂单不再重复挂——重复挂就是
        双倍手数。
        """
        cfg = self._grid_cfg
        if cfg is None:
            return
        spec = await self._grid_symbol_spec()
        plan = grid_trading.plan_grid(
            cfg, signal_action=self.entry.get("action") or self.direction, spec=spec,
        )
        if not plan.ok:
            logger.info(
                "task %s resume without grid plan (%s): monitor only",
                self.task_id, plan.reject,
            )
            return
        # 默认假定已触发；若 runtime 明确写了未触发，下面会覆盖
        plan.triggered = True
        self._grid_plan = plan
        self.direction = plan.side
        self.base_volume = plan.lot_per_grid
        # 与首开同口径：只有「终止即清仓」才把终止价写进挂单当止损
        self._grid_sl_on_position = bool(cfg.close_on_stop)

        price = await self._grid_quote()
        if price <= 0 and positions:
            latest = max(positions, key=lambda p: (p.get("time") or 0, p.get("ticket") or 0))
            price = _as_float(latest.get("price_current")) or _as_float(latest.get("price_open"))

        runtime = self._resume_runtime
        restored = bool(runtime) and self._apply_grid_runtime(plan, runtime)
        if restored:
            logger.info(
                "task %s resume from runtime: shift=%s levels=[%s, %s] triggered=%s",
                self.task_id, plan.shift_count,
                plan.levels[0], plan.levels[-1], plan.triggered,
            )
        elif cfg.trailing_up and price > 0:
            # 无 runtime 时的旧路径：按现价把网格追回断线前的位置，
            # 再拿 shift_count 去还原备注里的绝对格位
            shift = grid_trading.trailing_shift(plan, cfg, price, digits=spec.digits)
            if shift is not None:
                grid_trading.apply_shift(plan, shift)
                logger.info(
                    "task %s resume: grid shifted %s to [%s, %s]",
                    self.task_id, shift.steps, plan.levels[0], plan.levels[-1],
                )

        orphans = grid_trading.rebuild_holdings(plan, positions, orders)
        for ticket in orphans:
            # 越界的不一定是持仓，也可能是被平移挤出网格的挂单：
            # 挂单留在盘上随时可能成交成孤儿仓，所以照样要撤
            if not await self._grid_cancel_orphan(ticket, price, positions):
                self._grid_orphans.add(ticket)
        if price > 0:
            self._grid_prev_price = price
        # 止损止盈由同 tick 的 _grid_advance 立刻判定，这里只还原状态
        # 断线期间可能有挂单被撤 / 被错过，补挂一次
        if plan.triggered:
            await self._grid_place_orders(price)

    async def _grid_advance(self, event: MarketEvent, positions: list[dict]) -> bool:
        """推进网格：等触发 → 同步成交与出场 → 补挂入场单 → 止损止盈。

        返回 True 表示任务已收口。
        """
        cfg, plan = self._grid_cfg, self._grid_plan
        if cfg is None or plan is None or not plan.ok:
            return False

        if self._grid_detached:
            # 已停止网格交易但持仓保留：只等这批仓位被外部平光后收口
            if positions:
                return False
            await self._finish("done", self._stop_reason)
            return True

        price = event.price
        if price <= 0:
            return False

        live_tickets = {
            int(p.get("ticket") or 0) for p in positions if p.get("ticket")
        }
        # 在途挂单：网格全程都有单在盘上（可能一张都没有，但必须读，
        # 否则认不出「成交了」和「被撤了」的区别）
        resting = {
            int(o.get("ticket") or 0): o
            for o in (event.orders or []) if o.get("ticket")
        }

        await self._grid_sync_fills(plan, live_tickets, resting, price, positions)
        await self._grid_sync_exits(plan, live_tickets, price, positions)

        # 券商端止损平掉了某一格：网格终止价被打穿，整网该收了。
        # 节点断线期间也可能被券商平掉，重连后靠这个标记补上终止流程——
        # 否则网格会带着已被平掉的仓位继续跑。
        if self._grid_stop_hit:
            self._grid_stop_hit = False
            return await self._grid_terminate("触发网格终止价（券商止损）")

        # 越界的不在格位映射里，没人会再管，只能逐轮重试兑现 / 撤单
        self._grid_orphans &= live_tickets | set(resting)
        for ticket in sorted(self._grid_orphans):
            if await self._grid_cancel_orphan(ticket, price, positions, live_tickets):
                self._grid_orphans.discard(ticket)

        if not plan.triggered:
            if not grid_trading.trigger_reached(cfg, price, self._grid_prev_price):
                self._grid_prev_price = price
                return False
            plan.triggered = True
            await self._grid_place_orders(price)
            return False

        reason = grid_trading.terminate_reason(plan, price)
        if reason:
            return await self._grid_terminate(reason)

        # 平移在前、补挂在后：平移会把旧格线的挂单撤掉重挂，顺序反了会先按旧
        # 网格挂一遍再撤掉，白挂白撤。
        await self._grid_apply_trailing(price, positions)
        # 补挂：价格走过之后，原本挂不了的格位现在可能能挂了
        await self._grid_place_orders(price)
        self._grid_prev_price = price
        return False

    async def _grid_sync_fills(self, plan: "grid_trading.GridPlan",
                               live_tickets: set[int], resting: dict[int, dict],
                               price: float, positions: list[dict]) -> None:
        """认入场挂单成交：挂单票号变成持仓票号，这一格从「在途」转成「持仓」。

        MT5 的成交持仓票号沿用挂单票号，所以「在途列表里没有、持仓列表里有」
        就是刚成交。成交瞬间由券商按挂单上的出场价挂着止盈，之后到价自动平仓。

        「在途与持仓里都没有」**不等于**单被撤了：可能是这一轮没采到挂单。
        所以要回 MT5 查一次确认真没了，才把这格摘掉——宁可漏挂一轮，也不能
        误判成撤单后把同一格挂出双份手数。
        """
        for level in sorted(list(plan.pending.keys())):
            ticket = plan.pending[level]
            if ticket in live_tickets:
                # 成交了：转成持仓
                plan.pending.pop(level, None)
                plan.holdings[level] = ticket
                self.add_count += 1
                self.total_orders += 1
                self.total_volume += plan.lot_per_grid
                spec = await self._grid_symbol_spec()
                reason = grid_trading.describe_fill(
                    plan, level, price=price, action="BUY", spec=spec,
                )
                logger.info("task %s grid L%s filled: %s", self.task_id, level, reason)
                await self._emit_progress(
                    "grid_add", phase="running", positions=positions,
                    last_order={
                        "ticket": ticket,
                        "price": grid_trading.entry_price(plan, level),
                        "volume": plan.lot_per_grid,
                    },
                    message=reason,
                    detail=grid_trading.fill_detail(
                        plan, level, price=price, action="BUY", ticket=ticket,
                    ),
                )
                continue
            if ticket not in resting and not await self._grid_order_alive(ticket):
                # 回查确认这张单真的不在盘上了（被撤 / 被拒）
                # 摘掉这格，下一轮补挂
                plan.pending.pop(level, None)
                logger.info(
                    "task %s grid L%s pending gone (cancelled), will re-place",
                    self.task_id, level,
                )

    async def _grid_order_alive(self, ticket: int) -> bool:
        """回查 MT5：这张挂单是否还在盘上。

        事件里的挂单快照可能没采到这张单，靠它判断「被撤了」会误伤——误判的
    代价是同一格挂出双份手数，所以这里以 MT5 的直接读数为准。
        """
        try:
            rows = await self._exec(self._mt5.pending_orders_by_magic, self.magic)
        except Exception:  # noqa: BLE001
            logger.debug("task %s read pending orders failed", self.task_id, exc_info=True)
            return True   # 读不到就当它还在，宁可少挂也不多挂
        if rows is None:
            return True
        return any(int(o.get("ticket") or 0) == int(ticket) for o in rows)

    async def _grid_sync_exits(self, plan: "grid_trading.GridPlan",
                               live_tickets: set[int], price: float,
                               positions: list[dict]) -> None:
        """认出场：持仓消失 = 券商止盈（或人工平仓）兑现了这一格。

        出场是券商端止盈干的活，节点只是观察到「这一格没了」，于是摘掉映射，
        这一格重新变成可挂的格位。

        返回 True 表示这一格是被**券商止损**平掉的（网格终止价触发）——
        那不是一格正常兑现，而是整网该收了，调用方要据此终止网格。
        """
        stop_hit = False
        for level in sorted(list(plan.holdings.keys())):
            ticket = plan.holdings[level]
            if ticket in live_tickets:
                continue
            plan.holdings.pop(level, None)
            spec = await self._grid_symbol_spec()
            reason = grid_trading.describe_fill(
                plan, level, price=price, action="CLOSE", spec=spec,
            )
            exit_reason = await self._grid_exit_reason(ticket)
            # 只有「网格自己写的止损」被触发才算终止价打穿。
            # 「停止但保留持仓」那条没写止损，此时的止损出场是客户在 MT5 里
            # 自己设的——那是单笔的事，不该把整网收掉。
            if exit_reason == _GRID_SL_EXIT_REASON and self._grid_sl_on_position:
                stop_hit = True
            reason = f"{exit_reason}；{reason}"
            logger.info("task %s grid L%s closed: %s", self.task_id, level, reason)
            await self._emit_progress(
                "close_partial", phase="running", positions=positions,
                last_order={
                    "ticket": ticket,
                    "price": grid_trading.exit_price(plan, level),
                    "volume": plan.lot_per_grid,
                },
                message=reason,
                detail=grid_trading.fill_detail(
                    plan, level, price=price, action="CLOSE", ticket=ticket,
                ),
            )
        if stop_hit:
            self._grid_stop_hit = True

    async def _grid_exit_reason(self, ticket: int) -> str:
        """这一格为什么没的：券商止盈出场 / 人工平仓 / 其它。

        出场成交的 DEAL_REASON 才有这个信息（4=止损 5=止盈 0/1/2=人工）。
        读不到就只说「网格出场」，不猜。
        """
        if not hasattr(self._mt5, "exit_deals_by_magic"):
            return "网格出场"
        try:
            deals = await self._exec(self._mt5.exit_deals_by_magic, self.magic, 0)
        except Exception:  # noqa: BLE001
            logger.debug("task %s read exit deals failed", self.task_id, exc_info=True)
            return "网格出场"
        for deal in deals or []:
            if int(deal.get("position_id") or 0) != int(ticket):
                continue
            reason = int(deal.get("reason") or 0)
            if reason == close_reason.REASON_TP:
                return "网格止盈出场"
            if reason == close_reason.REASON_SL:
                return "网格止损出场"
            if reason in (close_reason.REASON_CLIENT, close_reason.REASON_MOBILE,
                          close_reason.REASON_WEB):
                return "人工平仓"
            return "网格出场"
        return "网格出场"

    async def _grid_place_level(self, level: int, price: float,
                                positions: list[dict]) -> bool:
        """挂出一格的入场限价单（出场价写进止盈，终止价写进止损）。"""
        plan = self._grid_plan
        if plan is None or level in plan.holdings or level in plan.pending:
            return False
        spec = await self._grid_symbol_spec()
        entry = grid_trading.entry_price(plan, level)
        exit_px = grid_trading.exit_price(plan, level)
        if entry <= 0 or exit_px <= 0:
            return False
        # 终止价也写进挂单：成交即带着止损，节点断线期间网格仍受保护。
        # 但「停止交易保留持仓」的配置不能写——那一条的语义就是不清仓，
        # 挂上止损等于让券商替用户平仓，与配置直接冲突。
        order_sl = None
        if self._grid_sl_on_position:
            if grid_trading.sl_is_sendable(
                plan, level, stops_level=spec.stops_level, point=spec.point,
            ):
                order_sl = grid_trading.stop_price(plan)
            else:
                logger.info(
                    "task %s grid L%s without stop loss: stop price unusable for entry %s",
                    self.task_id, level, entry,
                )
        reason = grid_trading.describe_place(plan, level, price=price, spec=spec)
        # 不吞异常：mt5_client 内部已经对瞬时错误重试了，能冒到这里说明终端
        # 真的掉了。吞掉的话任务会带着「挂不出一张单」的状态一直空跑，
        # 服务端还以为它在正常托管。
        res = dict(await self._exec(
            self._mt5.place_pending_order,
            self.symbol, grid_trading.pending_action(plan), plan.lot_per_grid,
            entry, order_sl, exit_px,
            grid_trading.grid_comment(plan.absolute_index(level)),
            self.magic, grid_trading.pending_kind_for(plan),
        ) or {})
        ticket = int(res.get("order") or res.get("ticket") or 0)
        if not res.get("success"):
            logger.warning(
                "task %s grid place L%s failed: %s", self.task_id, level, res.get("error"),
            )
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"网格挂单失败：{res.get('error') or 'pending order failed'}；{reason}",
                detail={
                    **grid_trading.place_detail(plan, level, price=price, ticket=ticket),
                    "error": str(res.get("error") or ""),
                },
            )
            return False
        if ticket:
            plan.pending[level] = ticket
        self._pending_orders += 1
        logger.info("task %s grid place L%s: %s", self.task_id, level, reason)
        await self._emit_progress(
            "grid_add", phase="running", positions=positions,
            last_order={
                "ticket": ticket or None,
                "price": entry,
                "volume": plan.lot_per_grid,
            },
            message=reason,
            detail=grid_trading.place_detail(plan, level, price=price, ticket=ticket),
        )
        return True

    async def _grid_close_level(self, level: int, ticket: int, price: float,
                                positions: list[dict], *, note: str = "") -> bool:
        """平掉某一格的持仓并从格位映射里摘除。"""
        plan = self._grid_plan
        if plan is None:
            return False
        spec = await self._grid_symbol_spec()
        reason = grid_trading.describe_fill(
            plan, level, price=price, action="CLOSE", spec=spec,
        )
        if note:
            reason = f"{note}；{reason}"
        res = dict(await self._exec(self._mt5.close_ticket, int(ticket)) or {})
        detail = grid_trading.fill_detail(
            plan, level, price=price, action="CLOSE", ticket=ticket,
        )
        if not res.get("success"):
            logger.warning(
                "task %s grid sell L%s failed: %s", self.task_id, level, res.get("error"),
            )
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"网格卖出失败：{res.get('error') or 'close failed'}；{reason}",
                detail={**detail, "error": str(res.get("error") or "")},
            )
            return False
        plan.holdings.pop(level, None)
        logger.info("task %s grid sell L%s: %s", self.task_id, level, reason)
        await self._emit_progress(
            "close_partial", phase="running",
            last_order={
                "ticket": ticket,
                "price": res.get("price") or price,
                "volume": plan.lot_per_grid,
            },
            message=reason,
            detail=detail,
        )
        return True

    async def _grid_close_orphan(self, ticket: int, price: float,
                                 positions: list[dict]) -> bool:
        """兑现越界持仓：它的格位已被平移挤出网格，留着没人管。"""
        res = dict(await self._exec(self._mt5.close_ticket, int(ticket)) or {})
        ok = bool(res.get("success"))
        logger.info(
            "task %s close out-of-grid ticket %s: %s",
            self.task_id, ticket, "ok" if ok else res.get("error"),
        )
        await self._emit_progress(
            "close_partial" if ok else "error", phase="running", positions=positions,
            message=(
                f"网格已平移，兑现越界持仓 #{ticket}"
                if ok else
                f"越界持仓 #{ticket} 平仓失败：{res.get('error') or 'close failed'}"
            ),
            detail={
                "kind": "grid_close",
                "ticket": ticket,
                "price": res.get("price") or price,
                "out_of_grid": True,
                "error": str(res.get("error") or ""),
            },
        )
        return ok

    async def _grid_cancel_all_pending(self, *, price: float,
                                       positions: list[dict]) -> bool:
        """撤掉网格的全部在途入场挂单。返回是否已确认撤干净。

        网格停止交易时必须做这件事：留在盘上的单随时可能成交，成交出来的持仓
        没有人管（网格已经不跑了，出场价也不再有人维护）。撤不干净的挂单转成
        orphans，由后续事件继续重试。
        """
        plan = self._grid_plan
        if plan is None:
            return True
        ok = True
        for level, ticket in list(plan.pending.items()):
            if not await self._grid_cancel_pending(ticket, price, positions):
                ok = False
                self._grid_orphans.add(ticket)
        plan.pending.clear()
        return ok

    async def _grid_cancel_pending(self, ticket: int, price: float,
                                   positions: list[dict]) -> bool:
        """撤掉一张网格入场挂单。

        撤不掉的（网络抖动、券商拒单）要留在 orphans 里逐轮重试：留在盘上的挂单
        随时可能成交，而成交后这一格已经没有对应的出场价了。
        """
        try:
            res = dict(await self._exec(self._mt5.cancel_order, int(ticket)) or {})
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "task %s grid cancel pending #%s failed: %s", self.task_id, ticket, e,
            )
            return False
        ok = bool(res.get("success"))
        logger.info(
            "task %s grid cancel pending #%s: %s",
            self.task_id, ticket, "ok" if ok else res.get("error"),
        )
        if not ok:
            await self._emit_progress(
                "error", phase="running", positions=positions,
                message=f"网格撤单失败：{res.get('error') or 'cancel failed'}（#{ticket}）",
                detail={
                    "kind": "grid_close",
                    "ticket": ticket,
                    "price": price,
                    "pending": True,
                    "error": str(res.get("error") or ""),
                },
            )
        return ok

    async def _grid_cancel_orphan(self, ticket: int, price: float,
                                  positions: list[dict],
                                  live_tickets: set[int]) -> bool:
        """兑现越界的东西：它已被平移挤出网格，留着没人管。

        持仓走市价平仓，挂单走撤单——两者语义不同，但同样地「不留孤儿在盘上」。
        """
        if ticket in live_tickets:
            return await self._grid_close_orphan(ticket, price, positions)
        return await self._grid_cancel_pending(ticket, price, positions)

    async def _grid_align_position_sl(self, plan: "grid_trading.GridPlan",
                                      positions: list[dict],
                                      price: float = 0.0) -> None:
        """把网格终止价同步到已成交持仓的止损上。

        挂单上带着止损出场时，止损是**挂单当时**的终止价。网格平移后终止价跟着
        一起移动，已成交的持仓却还守着老止损价——那样止损会比新网格早触发，
        或者干脆永远不触发。

        改单前先校验两件事：
        - 终止价对这一格的方向成立（多头终止价要低于入场价，空头要高于）；
        - 终止价离**现价**足够远。券商校验持仓止损时看的是现价那一侧，
          新终止价若已贴着现价会被拒（130 invalid stops），这时宁可留着旧止损，
          也不改到一半失败把持仓的止损抹掉。
        """
        if not self._grid_sl_on_position:
            return
        stop = grid_trading.stop_price(plan)
        if stop <= 0:
            return
        spec = await self._grid_symbol_spec()
        for pos in positions or []:
            ticket = int(pos.get("ticket") or 0)
            if ticket <= 0:
                continue
            cur_sl = _as_float(pos.get("sl"), 0.0)
            if abs(cur_sl - stop) <= 1e-9:
                continue
            entry = _as_float(pos.get("price_open"), 0.0)
            if entry <= 0:
                continue
            # 方向要对：终止价必须落在这一格的入场价的反方向
            level = plan.level_of(ticket)
            if level is None or not grid_trading.sl_is_sendable(
                plan, level, stops_level=spec.stops_level, point=spec.point,
            ):
                logger.info(
                    "task %s grid #%s keep old stop %s: new stop %s unusable for entry %s",
                    self.task_id, ticket, cur_sl, stop, entry,
                )
                continue
            # 距离要对：券商按现价校验持仓止损
            ref = price if price > 0 else entry
            if not grid_trading.stop_is_sendable(
                plan, ref, stops_level=spec.stops_level, point=spec.point,
            ):
                logger.info(
                    "task %s grid #%s keep old stop %s: new stop %s too close to %s",
                    self.task_id, ticket, cur_sl, stop, ref,
                )
                continue
            try:
                res = dict(await self._exec(
                    self._mt5.modify_position_sl, ticket, stop, None,
                ) or {})
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "task %s grid align stop failed #%s: %s", self.task_id, ticket, e,
                )
                continue
            if not res.get("success"):
                logger.warning(
                    "task %s grid align stop failed #%s: %s",
                    self.task_id, ticket, res.get("error"),
                )
                continue
            logger.info(
                "task %s grid stop aligned #%s: %s -> %s", self.task_id, ticket, cur_sl, stop,
            )

    async def _grid_apply_trailing(self, price: float, positions: list[dict]) -> bool:
        """向上追踪：价格越过区间外沿时整体平移网格。返回是否发生了平移。

        平移后**在途挂单必须撤掉重挂**：挂单价还是旧格线的价，出场价却已经跟着
        平移了，两者对不上；留在盘上的单会在旧价位成交，吃的已经不是新格子的
        差价。所以这里先撤单，再由平移后的补挂流程按新格线重新挂上去。
        """
        cfg, plan = self._grid_cfg, self._grid_plan
        if cfg is None or plan is None:
            return False
        spec = await self._grid_symbol_spec()
        shift = grid_trading.trailing_shift(plan, cfg, price, digits=spec.digits)
        if shift is None:
            return False

        # 被挤出网格的格位先兑现：它们的出场价已不在新区间内，不平就永远平不掉。
        # 这里平不掉的转入 orphans，由后续事件重试，避免持仓脱管到任务结束。
        for level, ticket in shift.dropped:
            if not await self._grid_close_level(
                level, ticket, price, positions, note="网格平移移出",
            ):
                self._grid_orphans.add(ticket)
        # 在途挂单全部撤掉：挂单价还是旧格线的价，出场价却已经跟着平移了，
        # 两者对不上；留在盘上的单会在旧价位成交，吃的已经不是新格子的差价。
        for level, ticket in list(plan.pending.items()):
            if not await self._grid_cancel_pending(ticket, price, positions):
                self._grid_orphans.add(ticket)
        # 撤完就把在途映射清空——被撤的单不该再占着格位，
        # 否则补挂时会以为「这一格已经挂上了」而漏挂。
        plan.pending.clear()
        grid_trading.apply_shift(plan, shift)
        # 已成交的持仓上带着**旧**终止价的止损，平移后终止价跟着移动了，
        # 不改的话持仓还守着老止损价，与新网格的终止价对不上。
        await self._grid_align_position_sl(plan, positions, price)

        message = grid_trading.describe_shift(plan, shift, price=price, spec=spec)
        logger.info("task %s %s", self.task_id, message)
        await self._emit_progress(
            "grid_shift", phase="running", positions=positions,
            message=message,
            detail=grid_trading.shift_detail(plan, shift, price=price),
        )
        return True

    async def _grid_terminate(self, reason: str) -> bool:
        """止损 / 止盈触发。返回 True 表示任务已收口、监控可以退出。

        close_on_stop=True 时把清仓交给主循环的停止分支，平不干净会逐轮重试。
        close_on_stop=False 时只停止网格交易、持仓原样留着，这时不能上报终态：
        服务端会清零持仓数并释放节点占位，这批仓位就再没人负责了。改报非终态
        detached，等持仓被外部平掉或管理端 CLOSE 再真正收口。
        """
        self._stop_reason = reason
        cfg = self._grid_cfg
        if cfg is None or cfg.close_on_stop:
            self._stopping = True
            return False
        # 「停止但保留持仓」：网格不再交易，但盘上的入场挂单必须撤掉——
        # 留着它们等于网格还在跑：价格回来还会成交出新仓，而配置说了不清仓。
        await self._grid_cancel_all_pending(price=0.0, positions=[])
        self._grid_detached = True
        held = await self._magic_positions()
        if held:
            await self._finish("detached", reason, residual=len(held))
            return False
        await self._finish("done", reason)
        return True

    # ------------------------------------------------------------------
    # 首单的开单原因
    # ------------------------------------------------------------------
    def _strategy_name(self) -> str:
        return str(self.strategy.get("name") or self.strategy.get("strategy_id") or "未命名策略")

    def _open_comment(self) -> str:
        """首单的 MT5 备注：信号自带备注优先，为空时回落到可反查任务的编码。"""
        comment = str(self.entry.get("comment") or "").strip()
        return (comment or f"S{self.task_id}")[:MT5_COMMENT_LIMIT]

    def _describe_open(self, stop_loss: object = None, take_profit: object = None) -> str:
        """首单的开单原因：说明这一单来自哪条信号、按哪个策略托管。"""
        parts = [
            f"策略信号首单：{self.direction} {self.symbol} {self.base_volume} 手",
            f"托管策略「{self._strategy_name()}」（{self._enabled_rule_count()} 条规则生效）",
        ]
        parts.append(f"止损 {_fmt_stop(stop_loss)}，止盈 {_fmt_stop(take_profit)}")
        parts.append(f"信号 {self.signal_id or '—'}")
        return "；".join(parts)

    def _enabled_rule_count(self) -> int:
        return sum(
            1 for r in (self._rules or [])
            if isinstance(r, dict) and str(r.get("status") or "0") not in ("0", "False")
        )

    def _open_detail(self, stop_loss: object = None, take_profit: object = None) -> dict:
        return {
            "kind": "open",
            "signal_id": self.signal_id,
            "task_id": self.task_id,
            "magic": self.magic,
            "symbol": self.symbol,
            "action": self.direction,
            "volume": self.base_volume,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "signal_comment": self.entry.get("comment") or None,
            "strategy_id": self.strategy.get("strategy_id"),
            "strategy_name": self.strategy.get("name"),
            "template_id": self.strategy.get("template_id"),
            "rule_count": len(self._rules or []),
            "enabled_rule_count": self._enabled_rule_count(),
        }

    async def _books_trustworthy(self) -> bool:
        """账本（持仓 / 挂单）当前是否可信：终端必须与券商连通。

        断联时 `positions_get` 可能**成功**返回空集合 —— 终端此刻没有在线
        账户，「没有持仓」只是「读不到在线账户」的假象。收口判定必须先确认
        账本可信，否则会把还活着的仓位判成已清空。

        客户端没有这个能力（旧版客户端）时按**可信**处理，保持原有行为。
        """
        reader = getattr(self._mt5, "books_trustworthy", None)
        if reader is None:
            return True
        try:
            return bool(await self._exec(reader))
        except Exception:  # noqa: BLE001
            logger.debug("task %s books trust check failed", self.task_id, exc_info=True)
            return False

    async def _magic_positions(self) -> Optional[list[dict]]:
        """读该魔术号当前持仓；读失败返回 None——「读不到」不等于「已平光」。"""
        try:
            rows = await self._exec(self._mt5.positions_by_magic, self.magic)
        except Exception:  # noqa: BLE001
            logger.debug("task %s read positions failed", self.task_id, exc_info=True)
            return None
        return None if rows is None else list(rows)

    async def _magic_orders(self) -> Optional[list[dict]]:
        """读该魔术号在途挂单；口径同 _magic_positions，读失败返回 None。"""
        reader = getattr(self._mt5, "pending_orders_by_magic", None)
        if reader is None:
            return []
        try:
            rows = await self._exec(reader, self.magic)
        except Exception:  # noqa: BLE001
            logger.debug("task %s read pending orders failed", self.task_id, exc_info=True)
            return None
        return None if rows is None else list(rows)

    async def _maybe_finish_on_empty(
        self, positions: list[dict], *, confirmed: bool = False,
    ) -> bool:
        """模版1「AI智能加仓」专属：**没持仓就自动结束任务**。

        返回 True 表示任务已收口（调用方应停止处理本拍）。

        为什么只有模版1 有这条规则：
        - 模版1 的加仓是**在现有持仓上叠**（逆势挂限价 / 顺势市价加）。
          没有持仓时加仓无从谈起，继续跑只会留下一堆没人管的挂单，
          它们随时可能在不该成交的时候成交成一笔孤儿仓。
        - 网格（模版3）空仓是正常运行态（等触发价 / 等回落），不能套用。
        - 以损定量（模版2）限价开仓时，成交前本来就没有持仓，不能套用。

        `confirmed=True` 表示 hub 已经确认「连续多轮读不到持仓」（GONE 事件）；
        `confirmed=False` 表示只是这一拍读到空仓，由本方法自己数连续轮数。

        判定用「连续 N 轮空仓」而不是单拍，容忍 MT5 偶发返回不完整持仓。
        计数**自己做**而不只依赖 hub 的 GONE：hub 只有在观察到过持仓之后才会
        派发 GONE，「持仓在节点连上前就被平掉」这种场景它永远观察不到，
        任务就会一直挂着等服务端对账才收口。

        前置条件（否则不动，避免把刚开的任务误收掉）：
        1. 确实开过仓（`_opened`）——首单还没成交时不算空仓。
        2. 要么在终端里真的见过持仓（`_saw_position`），要么是**重连续跑**
           （`_resumed`）——后者允许「从没在这台节点上见过持仓」，
           因为持仓可能是节点离线期间被平掉的。
        3. 没见过持仓也不是重连续跑时，给首单一个宽限期：刚下的市价单
           可能还没反映到终端（`_empty_grace`），不能立刻判收口。
        """
        if not self.is_ai_add_on:
            return False
        if positions:
            self._empty_streak = 0
            self._saw_position = True
            return False
        # 首单还没成交（MT5 还没反映出持仓）：那几拍不算空仓。
        # 误判成「已全平」会把刚开的任务直接收掉。
        if not self._opened:
            return False

        seen_before = self._saw_position or self._resumed
        if not seen_before:
            # 还没在这台节点上见过持仓：给首单一个宽限期，
            # 让终端把刚下的市价单反映出来。过了宽限期仍然空仓，
            # 说明首单刚成交就被平掉了（止损打得太快），同样要收口。
            elapsed = time.time() - self._opened_at
            if elapsed < self._empty_grace:
                logger.debug(
                    "task %s no position yet (%.1fs since open), waiting for grace",
                    self.task_id, elapsed,
                )
                return False

        if confirmed:
            # hub 已经确认「连续多轮读不到持仓」，不用再数
            self._empty_streak = max(self._empty_streak, _EMPTY_CONFIRM)
        else:
            self._empty_streak += 1
            if self._empty_streak < _EMPTY_CONFIRM:
                logger.debug(
                    "task %s empty position %d/%d, holding judgement",
                    self.task_id, self._empty_streak, _EMPTY_CONFIRM,
                )
                return False

        # 连着几轮都没有持仓了：结束任务。先把盘上的挂单撤掉 ——
        # 那些单是「在旧持仓上继续加仓」的挂单，持仓没了它们就没有意义，
        # 留在盘上就是没人管的孤儿单。
        #
        # 收口前最后一次确认账本可信：断联时 positions_get 可能**成功**返回空集，
        # 那是「读不到在线账户」的假象，不是「已平光」。不确认就收口，会把还活着
        # 的仓位判成已清空（真实发生过：断联 1 秒 → 任务报 done / positions_cleared，
        # 而 MT5 里仓位原封不动）。宁可多等几轮。
        if not await self._books_trustworthy():
            logger.warning(
                "task %s empty book but link untrusted, keep waiting (streak=%d)",
                self.task_id, self._empty_streak,
            )
            self._empty_streak = 0
            return False
        reason = self._stop_reason or close_reason.DEFAULT_CLEAR_REASON
        if reason == close_reason.DEFAULT_CLEAR_REASON:
            # 被动全平（止损 / 止盈 / 人工）：查成交历史换成中文原因
            await self._resolve_passive_close_reason()
            reason = self._stop_reason
        logger.info(
            "task %s no position left (%d consecutive empty rounds), finishing: %s",
            self.task_id, self._empty_streak, reason,
        )
        if not await self._cleanup_pending_before_finish(reason=reason):
            # 撤不干净就不报终态：交给停止流程（_close_all）重试，
            # 绝不带着残留挂单收口。
            self._stopping = True
            return False
        await self._finish("done", reason)
        return True

    async def _cleanup_pending_before_finish(self, *, reason: str) -> bool:
        """收口前把本魔术号下残留的挂单撤掉。返回是否已确认撤干净。

        为什么必须做：挂在盘上的单随时可能成交，而任务收口后就没有人再监控它了。
        最典型的场景是**手动分散仓挂单还没成交，行情直接拉回打到阶梯止盈点**——
        券商按仓位上的止盈把持仓平掉了，但手动挂单不在 `positions` 里，
        市价平仓和券商平仓都碰不到它，它就留在盘上变成孤儿单。

        这里只负责**带事件地**撤掉两类语义明确的单，让前端能看到撤单过程：
        1. 手动分散仓挂单：走 `_void_manual_pending`，带 `manual_off` 事件并把
           规则状态置成 void（本任务内不再自动挂这张单）。
        2. 逆势加仓限价：走 `_cancel_counter_orders`，带 `cnt_limit_off` 事件。

        其余挂单由第 3 步兜底撤掉。

        撤不干净就返回 False —— 调用方不能报终态，要交给停止流程重试。
        """
        # 1) 手动分散仓挂单
        if self._manual_pending:
            off_reason = (
                manual_scatter.OFF_LADDER_TP
                if self._passive_exit_tp
                else manual_scatter.OFF_CLOSED
            )
            await self._void_manual_pending(off_reason, positions=[])

        # 2) 逆势加仓限价（带 cnt_limit_off 事件，前端能看到撤单过程）
        if not await self._cancel_open_counter_limits(reason="持仓已清空，撤下逆势限价"):
            return False

        # 2b) 指定价档位的挂单（同样带 cnt_limit_off 事件）。
        #     指定价档位**不是最后一仓**，但阶梯止盈先到时它必须撤掉：
        #     大部队已经走了，还挂着的指定价单会在之后单独成交成一笔孤儿仓。
        if not await self._cancel_price_levels(
            [], reason="阶梯止盈先到，撤下在途的指定价挂单",
        ):
            return False

        # 3) 兜底：把本魔术号下其余挂单一并撤掉（语义不明的单没有事件，
        #    但留在盘上就是孤儿单，收口后没人负责）
        return await self._cancel_remaining_pending_orders()

    async def _void_orphan_manual_pending(self, resting: list[dict]) -> None:
        """把「盘上有、但内存态里没记」的手动挂单标成作废。

        重连恢复时 runtime 里可能没有 `manual_pending`（挂单是恢复前挂出的）。
        收口时这些单会被兜底撤掉，但规则状态还停在「未消费」，与盘面不一致。

        只发事件、标状态，不重复撤单（撤单由调用方统一做）。
        """
        for order in resting or []:
            rule_type = manual_scatter.pending_rule_type(order)
            if rule_type is None:
                continue
            if rule_type in self._manual_pending:
                continue
            if self._manual_state.get(rule_type) == manual_scatter.STATE_VOID:
                continue
            self._manual_state[rule_type] = manual_scatter.STATE_VOID
            logger.info(
                "task %s manual scatter M%s pending orphaned at finish", self.task_id,
                rule_type,
            )
            await self._emit_progress(
                manual_scatter.PENDING_OFF_EVENT, phase="running", positions=[],
                message=manual_scatter.describe_pending_off(manual_scatter.OFF_CLOSED),
                detail=manual_scatter.pending_off_detail(
                    rule_type, manual_scatter.OFF_CLOSED,
                    ticket=manual_scatter.pending_ticket(order),
                ),
            )

    async def _cancel_remaining_pending_orders(self) -> bool:
        """撤掉本魔术号下其余在途挂单。返回是否已确认撤干净。

        与 `_cancel_counter_orders` 的差别：那个只撤备注为逆势加仓的单，
        这里撤的是这个魔术号下的所有单（手动分散仓挂单、逆势限价、
        以损定量的分散仓限价单……），是收口前的最后一道兜底。

        撤单前先把「盘上有、但内存态里没记」的手动挂单标成作废：
        重连恢复时 runtime 里可能没有 `manual_pending`（挂单是恢复前挂出的），
        不标的话规则状态还停在「未消费」，与盘面不一致。

        读不到挂单簿时返回 False：「不知道」不能当成「干净」——
        否则带着未确认的残留挂单收口，服务端释放节点占位后就再没人负责了。
        """
        resting = await self._magic_orders()
        if resting is None:
            logger.warning(
                "task %s cleanup pending: read pending orders failed", self.task_id,
            )
            return False
        if not resting:
            self._pending_orders = 0
            return True

        await self._void_orphan_manual_pending(resting)

        for order in resting:
            ticket = int(order.get("ticket") or 0)
            if ticket <= 0:
                continue
            try:
                res = dict(await self._exec(self._mt5.cancel_order, ticket) or {})
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "task %s cleanup pending cancel failed #%s: %s",
                    self.task_id, ticket, e,
                )
                continue
            if not res.get("success"):
                logger.warning(
                    "task %s cleanup pending cancel failed #%s: %s",
                    self.task_id, ticket, res.get("error"),
                )

        # 复查：撤单期间可能刚成交（挂价被现价触及），以复查结果为准
        left_rows = await self._magic_orders()
        if left_rows is None:
            return False
        self._pending_orders = len(left_rows)
        if left_rows:
            logger.warning(
                "task %s cleanup pending: %s order(s) left", self.task_id, len(left_rows),
            )
            return False
        return True

    async def _cancel_manual_pending_for_cancel_only(self) -> None:
        """撤单收口时把已有持仓的手动分散仓在途挂单作废（只标内存状态）。

        手动单由 `_sync_manual_pending` 按规则状态重挂：不同步作废的话，即使盘上
        的单被撤掉，任务收口前的那一拍还可能把它重新挂回去。
        """
        if not self._manual_pending:
            return
        reason = (
            manual_scatter.OFF_LADDER_TP
            if self._passive_exit_tp
            else manual_scatter.OFF_CLOSED
        )
        try:
            await self._void_manual_pending(reason, positions=[])
        except Exception:  # noqa: BLE001
            logger.debug("task %s cancel-only void manual pending failed", self.task_id)

    async def _cancel_pending_and_finish(self) -> bool:
        """撤单收口：撤掉本魔术号全部在途挂单，持仓保留，按 done 收口。

        返回 True 表示已收口；False 表示没撤干净，调用方隔几拍再试。

        为什么不能直接复用 `_close_all`：那是「平仓 + 撤单」，会把已成交的持仓
        也平掉；主节点撤单同步的语义是「没成交的那部分不做了」，已成交的仓位
        应当原样保留。
        """
        if self._finished:
            return True
        tries = self._cancel_only_tries
        self._cancel_only_tries += 1
        await self._cancel_manual_pending_for_cancel_only()
        if await self._cancel_remaining_pending_orders():
            held = len(await self._magic_positions() or [])
            logger.info(
                "task %s cancel-only done (reason=%s, positions kept=%d)",
                self.task_id, self._stop_reason, held,
            )
            # residual 必须报 0：剩余持仓是「部分成交后保留下来的」，
            # 不是「该平的没平掉」。报非 0 会被服务端降级成 stop_failed。
            await self._finish("done", self._stop_reason, residual=0)
            return True
        if tries >= _CANCEL_ONLY_RETRIES:
            logger.error(
                "task %s cancel-only gave up after %d tries, pending orders left",
                self.task_id, tries + 1,
            )
            # 挂单撤不干净不能报终态（带着挂单收口，那几张单随时可能成交成
            # 没人管的孤儿仓），也不适合永久放弃 —— 重置计数，继续按间隔重试，
            # 直到撤干净为止。任务期间不再处理行情，不会再挂出新单。
            self._cancel_only_tries = 0
            logger.warning(
                "task %s cancel-only: pending orders left, retry in %.0fs",
                self.task_id, _CANCEL_ONLY_RETRY_SEC,
            )
        return False

    async def _close_all(self) -> bool:
        """终止指令：平掉该魔术号的全部持仓并撤掉挂单。返回是否已确认干净并收口。

        必须复查确认确实平干净了才能上报终态：服务端收到终态会把持仓数清零并释放
        节点占位，此时若还有残仓，这批仓位就再也没人负责了。挂单同样要算进残留
        ——留在盘上的限价单随时可能成交，收口后就没有监控它的人了。
        """
        error = ""
        left = 0
        for attempt in range(_CLOSE_ALL_ATTEMPTS):
            held = await self._magic_positions()
            resting = await self._magic_orders()
            if held is not None and resting is not None:
                left = len(held) + len(resting)
                self._pending_orders = len(resting)
                if not left:
                    # 断联时 positions_by_magic 会**成功**返回空集合 —— 那是
                    # 「读不到在线账户」的假象，不是「已经平干净了」。这时报
                    # done 等于把还活着的仓位判成已清空（服务端会清零持仓数
                    # 并释放节点占位，这批仓位就再没人负责了）。
                    # 账本不可信时不能收口：继续重试，等链路恢复。
                    if not await self._books_trustworthy():
                        logger.warning(
                            "task %s close-all: books empty but link untrusted, retry",
                            self.task_id,
                        )
                    else:
                        await self._finish("done", self._stop_reason)
                        return True
                # 平仓前先记下浮盈，成交历史查询失败时作为回退
                self._last_floating_profit = round(
                    sum(_as_float(p.get("profit")) for p in held), 2,
                )
                self._remember_position_profits(held)
            if attempt + 1 >= _CLOSE_ALL_ATTEMPTS:
                break
            res = dict(await self._exec(self._mt5.close_by_magic, self.magic) or {})
            if not res.get("success", True):
                error = str(res.get("error") or "close failed")
        await self._finish(
            "stop_failed",
            f"close_failed: {error or '平仓后仍有持仓或挂单'}",
            residual=left,
        )
        return False

    # ------------------------------------------------------------------
    # 上报
    # ------------------------------------------------------------------
    def _add_progress(self) -> dict:
        """各规则的加仓进度：加到第几批、还能再加几笔、下一批参数是多少。

        用户在后台最想知道的就这三件事：「还剩多少额度」「现在第几批」
        「下一批按什么参数加」。加仓笔数（add_counts）只回答了第一件的一半，
        档位序号和下一批参数一直没有对外暴露。

        键是规则类型字符串（"1" 逆势 / "2" 顺势），与服务端 runtime_hints 一致。
        """
        out: dict[str, dict] = {}
        for rule in self._rules or []:
            if not isinstance(rule, dict):
                continue
            rule_type = int(rule.get("type") or 0)
            if rule_type not in (RULE_TYPE_COUNTER, RULE_TYPE_TREND):
                continue
            added = int(self.add_counts.get(rule_type, 0))
            limit = _as_int(rule.get("total_lot_limit"), 0)
            levels = [
                lv for lv in (rule.get("batch_levels") or []) if isinstance(lv, dict)
            ]
            item: dict = {
                "added": added,
                "limit": limit,
                # limit == 0 表示不限，用 -1 表示「不限」，不能写 0（会误导成不能再加）
                "remaining": (limit - added) if limit else -1,
                "closed": rule_type in self._closed_rule_types(),
                "current_level_index": -1,
                "current_level_range": [],
                "next_level_index": -1,
                "next_level_range": [],
                "next_gap_points": 0.0,
                "next_volume": 0.0,
            }
            if levels:
                cur = _level_at(levels, added) if added > 0 else None
                nxt = _level_at(levels, added + 1)
                if cur is not None:
                    item["current_level_index"] = cur[1]
                    item["current_level_range"] = [cur[0].get("pos_from"), cur[0].get("pos_to")]
                if nxt is not None:
                    item["next_level_index"] = nxt[1]
                    item["next_level_range"] = [nxt[0].get("pos_from"), nxt[0].get("pos_to")]
                    item["next_gap_points"] = _as_float(nxt[0].get("point"), 0.0)
                    lot_times = _as_float(nxt[0].get("lot_times"), 1.0)
                    extra_lot = _as_float(nxt[0].get("extra_lot"), 0.0)
                    item["next_volume"] = round(
                        lot_times * self.base_volume + extra_lot, 2,
                    )
            out[str(rule_type)] = item
        return out

    def _snapshot(self, positions: Optional[list[dict]] = None) -> dict:
        pos = positions or []
        profit = round(sum(_as_float(p.get("profit")) for p in pos), 2)
        if pos:
            self._last_floating_profit = profit
            self._remember_position_profits(pos)
        return {
            "position_count": len(pos),
            "pending_orders": self._pending_orders,
            "add_count": self.add_count,
            "add_counts": dict(self.add_counts),
            "add_progress": self._add_progress(),
            "total_orders": self.total_orders,
            "total_volume": round(self.total_volume, 4),
            "profit": profit,
        }

    async def _resolve_realized_profit(self) -> float:
        """收口时的已实现盈亏：成交历史优先；历史仍为 0 时回退平仓前浮盈快照。

        网格等路径会在任务中途平仓，成交历史能累计全程盈亏；刚平完时历史库可能
        尚未写入，此时用平仓前浮盈避免把盈亏上报成 0。
        """
        floating = round(_as_float(self._last_floating_profit), 2)
        since = self._started_at or (time.time() - 86400)
        try:
            if hasattr(self._mt5, "realized_profit_by_magic"):
                val = await self._exec(
                    self._mt5.realized_profit_by_magic, self.magic, since,
                )
                if val is not None:
                    hist = round(float(val), 2)
                    if hist == 0.0 and floating != 0.0:
                        return floating
                    return hist
        except Exception:  # noqa: BLE001
            logger.debug(
                "task %s realized_profit_by_magic failed", self.task_id, exc_info=True,
            )
        return floating

    def _remember_position_profits(self, positions: list[dict]) -> None:
        """记下仍在场各票号的浮盈，收口时成交历史尚未写入则按票号回退。"""
        for p in positions or []:
            ticket = int(p.get("ticket") or 0)
            if ticket <= 0:
                continue
            self._last_position_profits[ticket] = round(_as_float(p.get("profit")), 2)

    async def _resolve_order_profits(self) -> dict[str, float]:
        """收口时各持仓票号的已实现盈亏：成交历史优先，缺票号回退平仓前浮盈。"""
        out = {
            str(ticket): round(float(pl), 2)
            for ticket, pl in self._last_position_profits.items()
            if ticket > 0
        }
        since = self._started_at or (time.time() - 86400)
        try:
            if hasattr(self._mt5, "realized_profit_by_position"):
                raw = await self._exec(
                    self._mt5.realized_profit_by_position, self.magic, since,
                )
                for key, val in dict(raw or {}).items():
                    try:
                        ticket = int(key)
                        pl = round(float(val), 2)
                    except (TypeError, ValueError):
                        continue
                    if ticket > 0:
                        out[str(ticket)] = pl
        except Exception:  # noqa: BLE001
            logger.debug(
                "task %s realized_profit_by_position failed", self.task_id, exc_info=True,
            )
        return out

    async def _emit_progress(
        self, event: str, *, phase: str,
        positions: Optional[list[dict]] = None,
        last_order: Optional[dict] = None,
        message: Optional[str] = None,
        detail: Optional[dict] = None,
    ) -> None:
        self._last_report = time.time()
        data = {
            "task_id": self.task_id,
            "magic": self.magic,
            "group_id": self.group_id,
            "signal_id": self.signal_id,
            "symbol": self.symbol,
            "action": self.direction,
            "event": event,
            "phase": phase,
            **self._snapshot(positions),
        }
        if last_order:
            data["last_order"] = last_order
        if message:
            data["message"] = message[:MESSAGE_LIMIT]
        if detail:
            data["detail"] = detail
        # 非心跳附带运行态：网格平移量，或手动分散仓已开火标记（重连防重）
        if event != "heartbeat":
            if self.is_grid:
                runtime = self._grid_runtime_payload()
                if runtime is not None:
                    data["runtime"] = runtime
            else:
                runtime = self._manual_runtime_payload()
                if runtime is not None:
                    data["runtime"] = runtime
        await self._send({"type": "strategy_progress", "data": data})

    async def _resolve_passive_close_reason(self) -> None:
        """被动全平（终端止损/止盈/人工）时，用成交历史把默认码换成中文原因。

        主动 stop（strategy_stop / 账户风控）已写过 _stop_reason，不会走进这里。
        """
        if not hasattr(self._mt5, "exit_deals_by_magic"):
            return
        since = self._started_at or (time.time() - 86400)
        try:
            deals = await self._exec(self._mt5.exit_deals_by_magic, self.magic, since)
        except Exception:  # noqa: BLE001
            logger.debug(
                "task %s exit_deals_by_magic failed", self.task_id, exc_info=True,
            )
            return
        message, detail = close_reason.summarize_exit_deals(list(deals or []))
        if message == close_reason.DEFAULT_CLEAR_REASON:
            return
        self._stop_reason = message
        if detail is not None and self._stop_detail is None:
            self._stop_detail = detail
        # 是否止盈出场：阶梯止盈先到的判定依据。
        # 混出场里只要有止盈笔也算（模版2 阶梯止盈常见形态：先兑掉若干档，
        # 剩余被共用止损收走——那也是「阶梯止盈先到」）。
        counts = close_reason.count_exit_reasons(list(deals or []))
        self._passive_exit_tp = counts.get("tp", 0) > 0

    async def _finish(self, status: str, reason: str, *, residual: int = 0) -> None:
        """上报收口结果。

        residual > 0 时 status 必须是非终态：持仓还在，服务端要继续持有节点占位。
        非终态可能被反复触发（每轮重试都会走到这里），同一状态只上报一次。
        """
        if self._finished:
            return
        if status in _TERMINAL_STATUSES:
            self._finished = True
        elif self._reported_stuck == (status, residual):
            return
        else:
            self._reported_stuck = (status, residual)
            logger.warning(
                "task %s %s: %s (residual=%s)", self.task_id, status, reason, residual,
            )
        realized = await self._resolve_realized_profit()
        order_profits = await self._resolve_order_profits()
        logger.info(
            "task %s finished: %s (%s) realized_profit=%s",
            self.task_id, status, reason, realized,
        )
        data: dict = {
            "task_id": self.task_id,
            "magic": self.magic,
            "group_id": self.group_id,
            "signal_id": self.signal_id,
            "symbol": self.symbol,
            "status": status,
            "reason": str(reason or "")[:MESSAGE_LIMIT],
            "total_orders": self.total_orders,
            "total_volume": round(self.total_volume, 4),
            "realized_profit": realized,
            "residual_positions": residual,
        }
        if order_profits:
            data["order_profits"] = order_profits
        if self._stop_detail:
            data["detail"] = self._stop_detail
        await self._send({"type": "strategy_finished", "data": data})
