"""strategy 信号的分组分发引擎（model=strategy 专用，与 `dispatcher.py` 完全隔离）。

与 normal 链路（`dispatcher.py`）的差异：

- 分发单元是「分组」而不是「币种」：不读中控台 filters，不做币种准入、多区间方向
  过滤、持仓过滤，也不读节点的按币种配置；
- 只有「已启用 + 绑定了启用中策略 + 策略品种与信号品种一致」的分组才参与；信号带
  `group_ids` / `template_ids` 时再叠加定向：分别按分组 ID、按绑定的策略模版收窄；
- 每个入选分组独立处理同一条信号，分组的 sync / poll 模式由分组自身决定；
- 有效节点口径固定为「节点已启用 + 当前在线」；
- 明细写 group_task_dispatch（节点子任务），不写 normal 链路的 signal_dispatch。

执行单元是**节点子任务**：每个节点各自持有一个魔术号（由子任务自增号派生），
在 MT5 下单时写入，因此一个魔术号全局唯一地对应「哪个节点上的哪次执行」。
分组主任务（group_signal_task）只记录这条信号在该分组内的分发情况。

策略托管：开仓信号下发的是 `strategy_start`，携带首单参数与策略规则快照，
节点据此持续监控加仓，直到该魔术号的持仓全部平掉才算完成。

并发控制的粒度是「分组 + 节点」：默认同一分组内一个节点同时只允许一个策略任务
（Redis 占位 + 落库的子任务状态双保险）。全员同步且分组打开「信号并发」时跳过
这两道门，同一节点可同时承接该分组的多条开仓信号，且不下写单槽占位。
信号并发仅网格策略（模版3）、趋势策略（模版2）可用，其它模版即使开关为真
也按单槽互斥走。
不同分组各自独立，同一节点可以同时承接多个分组的任务。CLOSE 信号是终止指令，
绕过互斥直接结束相关子任务。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from . import (
    ai_entry_guard,
    ai_follow_settings,
    node_lifecycle,
    follow_rules,
    group_persist,
    group_rules,
    market_probe,
    mt5_link,
    news_guard,
    permissions,
    persist,
    rbac_service,
    signal_codes,
    signal_meta,
    signal_route_rules,
    strategy_templates,
    system_settings,
    trend_indicators,
    user_service,
)
from .config import Config
from .connections import manager
from .models import SIGNAL_MODEL_STRATEGY
from .parser import TradingSignal
from .redis_store import RedisStore

logger = logging.getLogger(__name__)

# 写入 signal_history.dispatch_mode 的标识，用于把 strategy 信号与 sync/poll/manual 区分开
SIGNAL_DISPATCH_MODE = "group"
# 热推单节点发送封顶，避免半死 WS 拖住保存后的后台任务。
STRATEGY_UPDATE_SEND_TIMEOUT = 2.0


def _trigger_source_for(source: str) -> str:
    """把信号来源（signal_history.source）映射成触发来源编码。

    `signal_history.source` 是「谁发来的」，`group_signal_task.trigger_source` 是
    「怎么触发的」。两者不总是同一个维度，所以单列一个映射，而不是直接复用。
    """
    code = str(source or "").strip().lower()
    if code in ("tradingview", "tv", "webhook"):
        return signal_meta.TRIGGER_TV_WEBHOOK
    if code == "manual":
        return signal_meta.TRIGGER_MANUAL
    if code == "limit_watch":
        return signal_meta.TRIGGER_LIMIT_WATCH
    return signal_meta.TRIGGER_TV_WEBHOOK


@dataclass(frozen=True)
class LeaderState:
    """分组所有者的带单状态快照（一次查询拿全，避免重复打 IO）。

    两个暂停标志各自对应一个市场：follow_paused 管带单市场（趋势/网格），
    ai_follow_paused 管 AI 市场（AI 智能加仓）。分发时按分组所属模版取用
    对应那个 —— 暂停一边不影响另一边。
    """

    enabled: bool            # 是否仍持有 follow_leader 能力
    follow_paused: bool      # 带单市场是否已暂停接单
    ai_follow_paused: bool  # AI 市场是否已暂停接单
    primary_node_id: Optional[str]  # 当前主节点 id（带单源）
    ai_enabled: bool = True


def build_strategy_start_command(
    signal_id: str, signal: TradingSignal, volume: float,
    task_id: int, group_id: str, strategy_snapshot: dict,
    sent_at: Optional[float] = None,
) -> dict:
    """策略托管开仓命令的公共部分：首单参数 + 策略规则快照。

    魔术号与子任务号按节点各不相同，下发前用 `for_node` 补齐。

    sent_at：服务端下发时刻（Unix 秒，浮点），跨节点唯一可比的时间轴。
    字段可选：旧节点忽略它，不影响下发。
    """
    cmd = {
        "cmd": "strategy_start",
        "signal_id": signal_id,
        "task_id": task_id,
        "group_id": group_id,
        "model": SIGNAL_MODEL_STRATEGY,
        "entry": {
            "action": signal.action,
            "symbol": signal.symbol,
            "volume": volume,
            "stop_loss": signal.stop_loss,
            "take_profit": signal.take_profit,
            # 限价开仓的挂单价；市价链路为空，节点据此按现价成交
            "entry_price": signal.entry_price,
            "comment": signal.comment or "",
        },
        "strategy": strategy_snapshot,
        "report_interval": Config.STRATEGY_REPORT_INTERVAL,
    }
    if sent_at is not None:
        cmd["sent_at"] = round(float(sent_at), 6)
    return cmd


def for_node(command: dict, *, dispatch_id: int, magic: int) -> dict:
    """给公共命令补上该节点自己的子任务号与魔术号。"""
    return {**command, "dispatch_id": dispatch_id, "magic": magic}


def _stop_source_of_reason(reason: str) -> str:
    """把终止原因（strategy_stop.reason）映射成 `stop_source` 编码。

    终止原因是一串人读的短语（manual_close / manual_close_all / leave_follow…），
    而 `stop_source` 是稳定的结构化编码，供统计与前端展示用。映射表放在这里，
    避免各处各写一份字符串判断。
    """
    text = str(reason or "").strip().lower()
    if not text:
        return "self"
    if text.startswith("leave_follow"):
        return "leave_follow"
    if text.startswith("leader_cascade"):
        return "leader_cascade"
    # 节点级批量终止：账户全平 / 频道平仓 / 撤挂单连带停策略 —— 都是「清掉整个
    # 节点或频道」的动作，来源口径归到 account_close。
    if text.startswith(("manual_close_all", "manual_close_channel",
                        "manual_cancel_pending", "account_close")):
        return "account_close"
    if text.startswith("close_signal"):
        return "close_signal"
    return "self"


def build_strategy_stop_command(
    signal_id: str, task_id: int, dispatch_id: int, magic: Optional[int],
    group_id: str, symbol: Optional[str], reason: str = "close_signal",
) -> dict:
    """策略终止命令：平掉该魔术号的全部持仓并结束节点侧监控。"""
    return {
        "cmd": "strategy_stop",
        "signal_id": signal_id,
        "task_id": task_id,
        "dispatch_id": dispatch_id,
        "magic": magic,
        "group_id": group_id,
        "symbol": symbol,
        "model": SIGNAL_MODEL_STRATEGY,
        "reason": reason,
    }


def build_strategy_cancel_pending_command(
    *, signal_id: str, task_id: int, dispatch_id: int, magic: Optional[int],
    group_id: str, symbol: Optional[str], reason: str = "leader_cancelled",
    cancel_comments: Optional[list[str]] = None,
    partial: bool = False,
) -> dict:
    """撤挂单命令：撤掉该魔术号下全部或指定档位的挂单，**不平仓**。

    主节点撤掉 tpl_2 限价开仓的挂单时下发给跟单节点：已成交的持仓保留，
    剩余挂单撤掉，任务正常结束。与 `strategy_stop` 的区别是后者会把持仓也平掉。

    `cancel_comments` + `partial=True` 表示部分撤单：只撤指定 comment 的档位，
    任务**继续跑**、不收口。空列表 / partial=False 走原有的「全撤 + 收口」路径。
    """
    cmd = {
        "cmd": "strategy_cancel_pending",
        "signal_id": signal_id,
        "task_id": task_id,
        "dispatch_id": dispatch_id,
        "magic": magic,
        "group_id": group_id,
        "symbol": symbol,
        "model": SIGNAL_MODEL_STRATEGY,
        "reason": reason,
    }
    if partial and cancel_comments:
        cmd["partial"] = True
        cmd["cancel_comments"] = [str(c) for c in cancel_comments]
    return cmd


def build_strategy_resume_command(subtask: dict, smc: Optional[dict] = None) -> dict:
    """策略恢复命令：节点重连后据此重建监控（不重复下首单）。

    smc 是该任务当前的 TradingView 价位副本；没有则不带，节点继续等下一次推送。
    """
    cmd = {
        "cmd": "strategy_resume",
        "signal_id": subtask.get("signal_id"),
        "task_id": subtask.get("task_id"),
        "dispatch_id": subtask.get("dispatch_id"),
        "magic": subtask.get("magic"),
        "group_id": subtask.get("group_id"),
        "model": SIGNAL_MODEL_STRATEGY,
        "entry": {
            "action": subtask.get("action"),
            "symbol": subtask.get("symbol"),
            "volume": subtask.get("volume"),
        },
        "strategy": ai_follow_settings.apply_settings(subtask.get("strategy_snapshot") or {}, subtask.get("follow_settings")),
        "report_interval": Config.STRATEGY_REPORT_INTERVAL,
    }
    runtime = subtask.get("runtime")
    if isinstance(runtime, dict) and runtime:
        cmd["runtime"] = runtime
    if isinstance(smc, dict) and smc:
        cmd["smc"] = smc
    return cmd


def build_strategy_smc_command(
    *, task_id: int, dispatch_id: int, magic: Optional[int], smc: dict,
) -> dict:
    """把一份 SMC 价位副本推给进行中的任务。形状对齐 strategy_update。"""
    return {
        "cmd": "strategy_smc",
        "task_id": task_id,
        "dispatch_id": dispatch_id,
        "magic": magic,
        "smc": smc,
    }


def build_strategy_update_command(
    *, task_id: int, dispatch_id: int, magic: Optional[int], snapshot: dict,
) -> dict:
    """热推进行中任务的策略快照，形状对齐 strategy_stop（cmd 直发、不包 type/data）。"""
    version = None
    if isinstance(snapshot, dict):
        try:
            version = int(snapshot.get("config_version"))
        except (TypeError, ValueError):
            version = None
    return {
        "cmd": "strategy_update",
        "task_id": task_id,
        "dispatch_id": dispatch_id,
        "magic": magic,
        "config_version": version,
        "strategy": snapshot,
    }


class GroupDispatcher:
    def __init__(self, store: RedisStore) -> None:
        self.store = store

    # ------------------------------------------------------------------
    # 带单（跟单成员）参与判定
    # ------------------------------------------------------------------
    async def _effective_with_follows(
        self, group: dict, nodemap: dict[str, dict], online_ids: set[str],
        *, signal: Optional[TradingSignal] = None,
        strategy: Optional[dict] = None,
    ) -> tuple[list[str], Optional[str]]:
        """本次分发的有效节点，串起 跟单员准入 / 跟单市场准入 / 暂停接单 / 节点定向。

        返回 (有效节点列表, 暂停提示语)。暂停提示语仅在「因暂停而收窄」时非空，
        用来在任务上留一句人话原因（否则主节点不在线时会误报「分组无有效节点」）。

        三种情况处理准入（带单员是否仍有 follow_leader 能力）：
        1. 没有跟单成员 -> owner 成员口径；AI 暂停仍会拦截整组新开仓；
        2. 有跟单成员 + 带单员仍有能力 -> owner 成员 + 跟单成员；
        3. 带单员已被撤销能力 -> 退回 owner 成员口径；已在跑的任务继续跑。

        跟单市场准入：分组绑定的策略模版决定该分组属于哪个跟单市场
        （带单市场 = 趋势 / 网格，AI 市场 = AI 智能加仓策略，两个市场互斥）。
        跟单关系的市场 = 它所在分组的市场（一个分组只绑定一个策略），
        所以 AI 分组的跟单员收 AI 信号、带单分组的跟单员收带单信号，
        天然互不串台。模版未知（两个市场都不收）时保守退回 owner 口径 ——
        宁可漏发也不误发。

        暂停接单：AI 暂停时整组所有节点均不接收新开仓，带单暂停仍只发主节点。
        暂停按分组所属模版读取对应市场的持久标志，webhook / 限价监听等入口同样生效。
        **只影响新信号**：已在跑的子任务不终止（由各自自然结束），
        CLOSE 信号走 `_dispatch_close`（按活动子任务筛），完全不受暂停影响 ——
        否则跟单节点的持仓会平不掉。

        节点定向（OrderDialog「带单」关闭 / 节点定向 webhook）：
        信号带 node_ids 时，最终下发集合**按 node_ids 收窄**，
        留一个稳定的可解释口径：「带单关 ⇒ 主节点」「带单开 ⇒ 全部参与者」。
        空列表视为不限制。
        """
        template_id = (strategy or {}).get("template_id")
        has_followers = group_rules.has_followers(group)
        group = follow_rules.group_for_follow_dispatch(group, template_id, nodemap)
        base = group_rules.effective_node_ids(group, nodemap, online_ids)
        pause_note: Optional[str] = None
        use_ai_pause = follow_rules.pause_flags_for_template(template_id)[1]
        if has_followers or use_ai_pause:
            state = await self._leader_state(group, nodemap)
            if use_ai_pause and state.ai_follow_paused:
                return [], follow_rules.paused_dispatch_note(template_id)
            if has_followers:
                if use_ai_pause and (not state.ai_enabled or not group.get("accept_ai_follow")
                                     or not follow_rules.group_contains_primary(group, state.primary_node_id)):
                    base = group_rules.owner_effective_node_ids(group, nodemap, online_ids)
                elif not state.enabled:
                    base = group_rules.owner_effective_node_ids(group, nodemap, online_ids)
                elif not follow_rules.market_for_template(template_id):
                    base = group_rules.owner_effective_node_ids(group, nodemap, online_ids)
                elif self._paused_for(template_id, state):
                    if follow_rules.group_contains_primary(group, state.primary_node_id):
                        base = follow_rules.paused_dispatch_targets(
                            group, nodemap, online_ids, state.primary_node_id,
                        )
                    else:
                        base = group_rules.owner_effective_node_ids(group, nodemap, online_ids)
                    pause_note = follow_rules.paused_dispatch_note(template_id)
        if signal and getattr(signal, "node_ids", None):
            wanted = {str(n).strip().lower() for n in signal.node_ids if n}
            base = [nid for nid in base if nid.lower() in wanted]
        return base, pause_note

    @staticmethod
    def _paused_for(template_id: object | None, state: "LeaderState") -> bool:
        """该分组是否处于「暂停接单」状态。

        按分组所属模版取用对应市场的标志 —— 两个市场各停各的：
        暂停带单不影响 AI 分组，反之亦然。
        """
        use_follow, use_ai = follow_rules.pause_flags_for_template(template_id)
        if use_follow:
            return state.follow_paused
        if use_ai:
            return state.ai_follow_paused
        return False

    async def _leader_state(
        self, group: dict, nodemap: Optional[dict[str, dict]] = None,
    ) -> "LeaderState":
        """分组所有者的带单状态：能力 + 暂停标志 + 主节点。

        一次查询拿全三样 —— 查用户本来就为了取能力，暂停标志与主节点
        顺手读出来，不额外打 IO。

        暂停标志两个都返回：调用方按**分组所属模版**取用对应那个
        （见 `_paused_for`），不在这里判模版 —— 同一个带单员名下可能同时有
        带单分组与 AI 分组，只有分组才知道自己属于哪个市场。

        所有者是管理员（owner_user_id 为空）时没有对应的「带单员用户」，
        按不可带单处理 —— 带单源必须挂在某个用户的角色能力上。
        """
        owner = permissions.normalize_owner(group.get("owner_user_id"))
        if owner is None:
            return LeaderState(False, False, False, None)
        try:
            user = await user_service.get_user_by_id(owner)
            if not user or not user.is_active:
                return LeaderState(False, False, False, None)
            principal = await rbac_service.load_principal(self.store, user.username)
        except Exception:  # noqa: BLE001
            # 鉴权侧临时故障不应放大成「所有跟单节点收不到信号」，按仍可带单处理
            logger.warning(
                "leader capability lookup failed for group %s", group.get("group_id"),
            )
            return LeaderState(True, False, False, None)
        if principal is None:
            return LeaderState(False, False, False, None)
        primary_id: Optional[str] = None
        if nodemap:
            primary = follow_rules.primary_node_of(list(nodemap.values()), owner)
            primary_id = str(primary.get("node_id")) if primary else None
        return LeaderState(
            enabled=permissions.can_be_leader(principal),
            follow_paused=bool(getattr(user, "follow_paused", False)),
            ai_follow_paused=bool(getattr(user, "ai_follow_paused", False)),
            primary_node_id=primary_id,
            ai_enabled=permissions.can_host_ai_robot(principal),
        )

    # ------------------------------------------------------------------
    # 分组筛选
    # ------------------------------------------------------------------
    async def _candidate_groups(
        self, signal: TradingSignal,
    ) -> tuple[list[tuple[dict, dict]], list[str], dict[str, str]]:
        """挑出该信号应当进入的分组。

        入选条件：命中信号的分组定向（group_ids，为空则不限制）+ 分组启用 +
        绑定了策略 + 策略启用 + 命中信号的策略模版定向（template_ids，为空则不限制）+
        策略品种与信号品种一致 +
        通过策略自身的开仓准入（如以损定量趋势单要求信号带止损价）。
        返回 (入选的 (group, strategy) 列表, 落选原因说明, 分组 ID -> 落选原因)。

        group_ids 是精确点名：没被点名的分组静默跳过，落选说明只讲被点名的那几个，
        否则一条只发给单个分组的信号会带回几十条无关的落选原因。

        **第三项（分组 ID -> 落选原因）**是给「手动触发」的分组级计划用的：
        手动触发要能逐个分组说清「这个分组为什么没收到信号」，光有一条拼接的
        原因字符串是不够的。
        """
        groups = sorted(
            await self.store.all_groups(),
            key=lambda g: (g.get("created_at", 0), g.get("group_id", "")),
        )
        matched: list[tuple[dict, dict]] = []
        reasons: list[str] = []
        rejects: dict[str, str] = {}

        def _reject(group: dict, reason: str, *, to_reasons: bool = True) -> None:
            """记一条落选原因。

            `to_reasons=False` 时只进分组级明细（`rejects`），不进拼接的原因列表 ——
            「分组已禁用」这类原因只在信号**点名了该分组**时才出现在总原因里
            （否则一条只发给单个分组的信号会带回几十条无关的落选原因）。
            分组级明细没有这个限制：它只用来给手动触发逐个分组解释。
            """
            if to_reasons:
                reasons.append(
                    f"{group.get('name') or group.get('group_id')}：{reason}"
                )
            gid = str(group.get("group_id") or "").strip().lower()
            if gid:
                rejects.setdefault(gid, reason)

        if missing := group_rules.missing_group_ids(groups, signal.group_ids):
            reasons.append(f"指定的分组不存在：{'、'.join(missing)}")
        for group in groups:
            if not group_rules.group_targeted(group, signal.group_ids):
                continue
            if not group.get("enabled", True):
                _reject(group, "分组已禁用", to_reasons=bool(signal.group_ids))
                continue
            strategy_id = group.get("strategy_id")
            if not strategy_id:
                _reject(group, "未绑定策略")
                continue
            strategy = await self.store.get_strategy(strategy_id)
            if not strategy:
                _reject(group, f"绑定的策略不存在（{strategy_id}）")
                continue
            if not strategy.get("enabled", True):
                _reject(group, f"绑定策略已禁用（{strategy.get('name')}）")
                continue
            off_target = group_rules.template_reject_reason(strategy, signal.template_ids)
            if off_target:
                _reject(group, off_target)
                continue
            if not group_rules.symbol_match(strategy.get("symbol"), signal.symbol):
                _reject(group, f"策略品种 {strategy.get('symbol')} 与信号 {signal.symbol} 不符")
                continue
            reject = group_rules.entry_reject_reason(
                strategy, signal.stop_loss, signal_action=signal.action,
                signal_entry_price=signal.entry_price,
            )
            if reject:
                _reject(group, reject)
                continue
            matched.append((group, strategy))
        return matched, reasons, rejects

    async def split_candidate_groups(
        self, signal: TradingSignal,
    ) -> tuple[list[tuple[dict, dict]], list[tuple[dict, dict]],
               list[tuple[dict, dict]], list[str], dict[str, str]]:
        """准入筛选 + 按信号来源模式三分流。

        返回 `(直连分组, 自动分组, 遗留 center 分组, 落选原因, 分组 ID -> 落选原因)`。

        **这是「自动分组预演」与「真实分发」共用的唯一准入口径** ——
        手动触发要预演「这条信号该发给哪些自动分组、各用什么 tf/type」，
        如果预演用一套独立的筛选逻辑，两边迟早漂移（预演说能发、实际被准入挡掉）。
        所以这里把分流抽成公开方法，`dispatch` 与预演都调它。
        """
        matched, reasons, rejects = await self._candidate_groups(signal)
        direct_groups: list[tuple[dict, dict]] = []
        auto_groups: list[tuple[dict, dict]] = []
        legacy_center_groups: list[tuple[dict, dict]] = []
        for group, strategy in matched:
            src = signal_meta.normalize_signal_source(group.get("signal_source"))
            if src == signal_meta.ROUTE_MODE_LEGACY_CENTER:
                # 遗留 center 分组：不接收（也不回落 direct）。
                legacy_center_groups.append((group, strategy))
            elif src == signal_meta.ROUTE_MODE_AUTO:
                auto_groups.append((group, strategy))
            else:
                direct_groups.append((group, strategy))
        return direct_groups, auto_groups, legacy_center_groups, reasons, rejects

    # ------------------------------------------------------------------
    # 入口
    # ------------------------------------------------------------------
    async def dispatch(self, signal: TradingSignal, signal_id: str,
                       source_ip: Optional[str] = None,
                       raw_payload: Optional[str] = None,
                       source: str = "tradingview",
                       trigger_source: Optional[str] = None) -> dict:
        """分发入口：按绑定策略的品种筛选分组，各自独立处理本信号。

        **两种分组模式**（`group.signal_source`）：

        | 分组模式 | 行为 |
        |---|---|
        | `direct`（默认） | 信号直接下发到该分组，立刻开仓 |
        | `auto` | 信号自动下发，但**只发给命中自动路由规则的分组** |

        遗留的 `center`（信号中心人工路由）模式**已下线**：这类分组**不接收任何信号**，
        也不会回落成 direct（那等于让它们突然开始无条件开仓）。管理员需要显式
        把它改成「直连」或「自动（按规则）」后才会重新生效。

        **自动路由的落点**：规则匹配放在 `_candidate_groups` **之后** ——
        准入（启用状态 / 绑定策略 / 品种匹配 / 模版定向 / 策略开仓准入）
        已经过完，规则只回答「要不要它」这一个收窄问题。
        这样自动路由对**所有信号来源**生效（webhook / 手动触发 / 限价监听），
        且天然复用了全部准入校验。
        """
        if signal.action == "CLOSE":
            return await self._dispatch_close(
                signal, signal_id, source_ip=source_ip, raw_payload=raw_payload, source=source,
            )

        # 两种分组模式：把 auto 分组从「无条件下发」里摘出去。
        # 摘出去不是丢弃 —— 这条信号仍然入库，由自动路由规则决定 auto 分组要不要收。
        direct_groups, auto_groups, legacy_center_groups, reasons, _ = (
            await self.split_candidate_groups(signal)
        )

        # 自动路由：auto 分组按规则挑。命中即占位（同一分组不会被下发两次）。
        auto_hit, auto_rule_owner = await self._match_auto_groups(auto_groups, signal)
        direct_groups.extend(auto_hit)
        # 每个分组的 route_mode 各自记：direct 分组是「直连」，
        # auto 分组是「按规则自动下发」—— 分组主任务上要能区分这两种来源。
        auto_hit_ids = {
            str(g.get("group_id") or "").strip().lower() for g, _ in auto_hit
        }

        if not direct_groups:
            # 没有可下发的分组。
            if auto_groups:
                # 有 auto 分组，但**没有一条规则命中这条信号**。
                # 这不是「信号有问题」—— 信号本身是好的，只是没有分组要它。
                # 所以不能判 rejected（那会让用户看到一堆莫名「已拒收」），
                # 而是正常入库、targets=0，并说明原因。
                await persist.record_signal(
                    signal_id, signal, source_ip, True, None, status="dispatching",
                    raw_payload=raw_payload, source=source, model=SIGNAL_MODEL_STRATEGY,
                    route_state=signal_meta.ROUTE_AUTO,
                    route_mode=signal_meta.ROUTE_MODE_AUTO,
                )
                names = [g.get("name") or g.get("group_id") for g, _ in auto_groups]
                reason = (
                    f"已入库但未下发：无自动路由规则匹配这条信号"
                    f"（{'、'.join(names)} 均为自动模式）"
                )
                logger.info("strategy signal no auto rule matched: %s", reason)
                return {
                    "mode": "group", "targets": 0, "groups": 0,
                    "reason": reason, "tasks": [],
                    "route_state": signal_meta.ROUTE_AUTO,
                    "route_mode": signal_meta.ROUTE_MODE_AUTO,
                    "pending_groups": [],
                    "auto_groups": [],
                    "auto_rule_hits": {},
                }
            await persist.record_signal(
                signal_id, signal, source_ip, True, None, status="rejected",
                raw_payload=raw_payload, source=source, model=SIGNAL_MODEL_STRATEGY,
                route_state=signal_meta.ROUTE_DROPPED,
                route_mode=signal_meta.ROUTE_MODE_DIRECT,
            )
            detail = "；".join(reasons) if reasons else "没有已启用且绑定该品种策略的分组"
            if legacy_center_groups:
                names = [g.get("name") or g.get("group_id") for g, _ in legacy_center_groups]
                detail = (
                    f"{detail}；{'、'.join(names)} 仍为已下线的「信号中心」模式，"
                    f"请在分组设置里改为「直连」或「自动（按规则）」"
                )
            reason = f"无匹配分组：{detail}"
            logger.info("strategy signal rejected: %s", reason)
            return {"mode": "rejected", "targets": 0, "groups": 0, "reason": reason, "tasks": []}

        # route_state 复用 'auto'（两种自动场景都是「没人干预就下发了」），
        # 用 route_mode 区分来源（direct 直连 / auto 规则命中）。
        has_auto_hit = bool(auto_hit)
        route_state = signal_meta.ROUTE_AUTO
        # 信号级 route_mode：有 auto 命中就算 auto（这条信号确实走的是自动路由），
        # 分组级 route_mode 各自算（见下面的 _dispatch_group 调用）。
        route_mode = (
            signal_meta.ROUTE_MODE_AUTO if has_auto_hit
            else signal_meta.ROUTE_MODE_DIRECT
        )

        # 命中统计：规则卡上要显示「命中 N 条 / 最近命中时间」。
        #
        # 刻意放在 AI 开仓准入闸门**之前**：即使这条信号随后被准入拦下，
        # 规则确实命中了这件事也要如实记录 —— 否则管理员会以为规则没配好。
        for rule_id in set(auto_rule_owner.values()):
            if not rule_id:
                continue
            try:
                await self.store.record_route_rule_hit(
                    rule_id, signal_id, ts=time.time(),
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("record_route_rule_hit failed: %s", e)

        nodes = await self.store.all_nodes()
        nodemap = {n["node_id"]: n for n in nodes}
        online_ids = set(manager.online_node_ids())

        # ★ L1：AI 开仓准入闸门（tpl_1 专有）
        #
        # 位置说明（顺序不可颠倒）：
        #   1. 在**自动路由规则匹配之后** —— 否则 auto 规则的「命中 N 条 / 最近命中时间」
        #      会失真，管理员会以为规则没配好；
        #   2. 在**建主任务之前** —— 被拦的分组不产生 group_signal_task 记录，
        #      避免信号中心任务列表被一堆「skipped」污染。
        #
        # 判定粒度是**分组**：同一分组内所有节点结论一致（不会出现主节点放行、
        # 跟单节点被拦的分歧）。不同分组可结论不同（各自用自己的报价源）。
        allowed_groups, filtered_groups = await self._ai_entry_admission(
            direct_groups, signal, nodemap, online_ids,
        )
        if filtered_groups:
            for item in filtered_groups:
                reasons.append(
                    f"{item.get('group_name') or item.get('group_id')}：{item.get('reason')}"
                )
        direct_groups = allowed_groups

        # 全部候选分组都被准入拦下 —— 信号本身是好的，只是没有分组要它。
        # 与「无匹配分组」同构：入库、reject_code 标出真实原因，targets=0。
        if not direct_groups:
            detail = "；".join(reasons) if reasons else "AI 开仓准入不通过"
            reason = f"AI 开仓准入不通过：{detail}"
            logger.info("strategy signal blocked by ai entry admission: %s", reason)
            await persist.record_signal(
                signal_id, signal, source_ip, True, None, status="rejected",
                raw_payload=raw_payload, source=source, model=SIGNAL_MODEL_STRATEGY,
                reject_code=signal_codes.REJECT_AI_ENTRY,
                route_state=signal_meta.ROUTE_DROPPED,
                route_mode=route_mode,
            )
            return {
                "mode": "rejected", "targets": 0, "groups": 0,
                "reason": reason, "tasks": [],
                "route_state": route_state,
                "route_mode": route_mode,
                "pending_groups": [],
                "auto_groups": [g.get("group_id") for g, _ in auto_hit],
                "auto_rule_hits": auto_rule_owner,
                "filtered_groups": filtered_groups,
            }

        # 通过准入闸门 → 正常入库并下发。
        # 放在闸门**之后**：被拦的那条信号走上面的 rejected 分支，不会重复入库。
        await persist.record_signal(
            signal_id, signal, source_ip, True, SIGNAL_DISPATCH_MODE,
            raw_payload=raw_payload, source=source, model=SIGNAL_MODEL_STRATEGY,
            route_state=route_state,
            route_mode=route_mode,
        )

        tasks = []
        for group, strategy in direct_groups:
            gid = str(group.get("group_id") or "").strip().lower()
            group_route_mode = (
                signal_meta.ROUTE_MODE_AUTO if gid in auto_hit_ids
                else signal_meta.ROUTE_MODE_DIRECT
            )
            tasks.append(
                await self._dispatch_group(
                    group, strategy, signal, signal_id, nodemap, online_ids,
                    source_ip=source_ip, raw_payload=raw_payload,
                    trigger_source=trigger_source or _trigger_source_for(source),
                    route_mode=group_route_mode,
                )
            )
        return {
            "mode": "group",
            "groups": len(tasks),
            "targets": sum(t.get("targets", 0) for t in tasks),
            "tasks": tasks,
            "route_state": route_state,
            "route_mode": route_mode,
            "pending_groups": [],
            "auto_groups": [g.get("group_id") for g, _ in auto_hit],
            "auto_rule_hits": auto_rule_owner,
            "filtered_groups": filtered_groups,
        }

    async def _ai_entry_admission(
        self, groups: list[tuple[dict, dict]], signal: TradingSignal,
        nodemap: dict, online_ids: set[str],
    ) -> tuple[list[tuple[dict, dict]], list[dict]]:
        """L1：AI 开仓准入闸门。返回 (放行的分组列表, 被拦分组的明细)。

        只处理绑定 **tpl_1**（AI 智能加仓）的分组；其它模版原样放行。

        判定内容（方向总开关 / 区间裁决 / 缺价拦截）见 `ai_entry_guard.evaluate`。
        区间裁决与 normal 链路共用 `rules.interval_decision` —— 口径永不漂移。

        **判定层异常一律 fail-open（放行）**：与财经日历一致 ——
        判定层故障不能静默变成「永不开单」。
        """
        if not groups:
            return groups, []

        # 只有存在 tpl_1 分组时才去读配置 / 取价（绝大多数信号走不到这里）
        targets = [
            (g, s) for g, s in groups
            if str((s or {}).get("template_id") or "").strip().lower()
            == ai_entry_guard.AI_TEMPLATE_ID
        ]
        if not targets:
            return groups, []

        try:
            filters_cfg = await self.store.get_filters()
        except Exception as e:  # noqa: BLE001
            logger.warning("ai entry admission: load filters failed, fail-open: %s", e)
            return groups, []

        # 逐分组取「该品种的 ai_entry 配置」—— 只有配置了且启用的品种才需要判定
        pending: list[tuple[dict, dict, dict]] = []
        for group, strategy in targets:
            cfg = ai_entry_guard.lookup_ai_entry(filters_cfg, signal.symbol)
            if not cfg.get("enabled"):
                continue
            pending.append((group, strategy, cfg))
        if not pending:
            return groups, []

        # 批量取账户快照（避免 N 次 IO）
        accounts: dict = {}
        needed: set[str] = set()
        for group, _strategy, _cfg in pending:
            for node_id, _desc in ai_entry_guard.reference_node_ids(group, nodemap, online_ids):
                needed.add(node_id)
        for node_id in needed:
            try:
                snapshot = await self.store.get_account(node_id)
            except Exception as e:  # noqa: BLE001
                logger.warning("ai entry admission: get_account %s failed: %s", node_id, e)
                continue
            if snapshot:
                accounts[node_id] = snapshot

        allowed: list[tuple[dict, dict]] = []
        filtered: list[dict] = []
        for group, strategy, cfg in pending:
            try:
                price, price_src = ai_entry_guard.resolve_price(
                    signal, group, nodemap, accounts, online_ids,
                )
                ok, reason = ai_entry_guard.evaluate(
                    signal.action, signal.symbol, price, cfg,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "ai entry admission: evaluate failed for group %s, fail-open: %s",
                    group.get("group_id"), e,
                )
                allowed.append((group, strategy))
                continue
            if ok:
                allowed.append((group, strategy))
                continue
            filtered.append({
                "group_id": group.get("group_id"),
                "group_name": group.get("name") or group.get("group_id"),
                "reason": reason,
                "code": signal_codes.REJECT_AI_ENTRY,
                "price": price,
                "price_source": price_src,
            })
            logger.info(
                "group %s blocked by ai entry admission: %s",
                group.get("group_id"), reason,
            )

        # 保持原顺序：被拦的剔除，其余原位保留
        blocked_ids = {str(f.get("group_id") or "") for f in filtered}
        kept = [
            (g, s) for g, s in groups
            if str(g.get("group_id") or "") not in blocked_ids
        ]
        return kept, filtered

    async def _match_auto_groups(
        self, auto_groups: list[tuple[dict, dict]], signal: TradingSignal,
    ) -> tuple[list[tuple[dict, dict]], dict[str, str]]:
        """自动路由：按规则挑出「这条信号要发给哪些 auto 分组」。

        返回 `(命中的 (group, strategy) 列表, {group_id: 命中的规则 ID})`。

        **命中即占位**：一个分组被某条规则占用后，从后续规则的候选集里移除，
        所以同一个分组不会被下发两次（不去重会重复开仓）。

        规则读取失败时**保守处理**：返回空命中（宁可不发也不乱发），
        且不抛异常 —— 分发链路不能因为规则表出问题就整体挂掉。
        """
        if not auto_groups:
            return [], {}
        try:
            rules = await signal_route_rules.list_rules(only_enabled=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("load auto route rules failed: %s", e)
            return [], {}

        candidate_ids = {
            str(g.get("group_id") or "").strip().lower()
            for g, _ in auto_groups
        }
        hit_ids, owner = signal_route_rules.match_groups(
            rules,
            {
                "signal_type": signal.signal_type,
                "timeframe": signal.timeframe,
                "action": signal.action,
            },
            candidate_ids,
        )
        hit_set = set(hit_ids)
        hits = [
            (g, s) for g, s in auto_groups
            if str(g.get("group_id") or "").strip().lower() in hit_set
        ]
        if hits:
            logger.info(
                "auto route matched %d group(s) for signal %s: %s",
                len(hits), signal.symbol, ", ".join(hit_ids),
            )
        return hits, owner

    # ------------------------------------------------------------------
    # CLOSE：终止指令，绕过互斥
    # ------------------------------------------------------------------
    async def _dispatch_close(
        self, signal: TradingSignal, signal_id: str, *,
        source_ip: Optional[str], raw_payload: Optional[str], source: str,
    ) -> dict:
        """CLOSE 信号：结束匹配的活动子任务，平掉各自魔术号的持仓。

        不建新任务、不受互斥限制——它本身就是用来解锁的。
        候选按「活动子任务 + 开仓快照」筛选，不复用开仓 `_candidate_groups`：
        分组/策略后来被禁用、或规则已改到通不过准入时，仍应能终止在跑任务。
        """
        overview = await group_persist.active_subtasks_overview()
        matched_subs, reasons = self._close_candidates(signal, overview)
        if not matched_subs:
            await persist.record_signal(
                signal_id, signal, source_ip, True, None, status="rejected",
                raw_payload=raw_payload, source=source, model=SIGNAL_MODEL_STRATEGY,
            )
            detail = "；".join(reasons) if reasons else "没有进行中的匹配子任务"
            return {"mode": "rejected", "targets": 0, "groups": 0,
                    "reason": f"无匹配任务：{detail}", "tasks": []}

        await persist.record_signal(
            signal_id, signal, source_ip, True, SIGNAL_DISPATCH_MODE,
            raw_payload=raw_payload, source=source, model=SIGNAL_MODEL_STRATEGY,
        )

        by_group: dict[str, list[dict]] = {}
        for sub in matched_subs:
            by_group.setdefault(str(sub.get("group_id") or ""), []).append(sub)

        results = []
        for group_id, subs in by_group.items():
            group = await self.store.get_group(group_id) or {
                "group_id": group_id, "name": group_id,
            }
            results.append(await self._close_group_subs(group, signal_id, subs))
        return {
            "mode": "group_close",
            "groups": len(results),
            "targets": sum(r.get("targets", 0) for r in results),
            "tasks": results,
        }

    @staticmethod
    def _close_candidates(
        signal: TradingSignal, overview: list[dict],
    ) -> tuple[list[dict], list[str]]:
        """CLOSE 候选：按 group_ids / template_ids（快照）/ 品种过滤活动子任务。"""
        reasons: list[str] = []
        if not overview:
            return [], ["当前没有进行中的策略子任务"]

        wanted_groups = {
            str(g).strip().lower() for g in (signal.group_ids or []) if str(g).strip()
        }
        if wanted_groups:
            present = {str(s.get("group_id") or "").strip().lower() for s in overview}
            missing = sorted(wanted_groups - present)
            if missing:
                reasons.append(f"指定的分组没有活动子任务：{'、'.join(missing)}")

        matched: list[dict] = []
        for sub in overview:
            gid = str(sub.get("group_id") or "").strip().lower()
            if wanted_groups and gid not in wanted_groups:
                continue
            if not group_rules.symbol_match(sub.get("symbol"), signal.symbol):
                continue
            # template_ids 对快照里的 template_id 做定向；空则不限制
            fake_strategy = {"template_id": sub.get("template_id")}
            off = group_rules.template_reject_reason(fake_strategy, signal.template_ids)
            if off:
                continue
            matched.append(sub)

        if not matched and not reasons:
            reasons.append(
                f"没有与品种 {signal.symbol} 匹配的活动子任务"
                + ("（含分组/模版定向）" if (signal.group_ids or signal.template_ids) else "")
            )
        return matched, reasons

    async def _close_group_subs(
        self, group: dict, signal_id: str, subtasks: list[dict],
        *, reason: str = "close_signal",
    ) -> dict:
        """对同一分组下已筛选的子任务下发终止。"""
        group_id = group["group_id"]
        mode = group_rules.normalize_dispatch_mode(group.get("dispatch_mode"))
        if not subtasks:
            out = self._result(group, mode, 0, "skipped", "分组没有进行中的任务")
            out["forced"] = 0
            return out

        closing = 0
        forced = 0
        task_id = subtasks[0].get("task_id")
        for sub in subtasks:
            outcome = await self._stop_subtask(
                sub, signal_id=signal_id, reason=reason,
            )
            if outcome["status"] == "closing":
                closing += 1
            elif outcome["status"] == "forced":
                forced += 1
        # 分组级 / 信号级终止天然覆盖全部分组节点（含跟单节点），不需要连带
        await group_persist.mark_dispatches_stop_source(
            [int(s["dispatch_id"]) for s in subtasks], _stop_source_of_reason(reason),
        )
        if not closing:
            out = self._result(
                group, mode, 0, "failed",
                "目标节点均不在线，已强制结束子任务，待其重连后补发平仓",
                task_id,
            )
            out["forced"] = forced
            return out
        logger.info(
            "group %s CLOSE -> %d subtask(s) closing, %d forced", group_id, closing, forced,
        )
        out = self._result(group, mode, closing, "closing", None, task_id)
        out["forced"] = forced
        return out

    async def _close_group(self, group: dict, signal: TradingSignal, signal_id: str) -> dict:
        """兼容旧调用：按分组拉活动子任务后终止（手动场景仍可用）。"""
        del signal  # 品种已在上层筛过；此处只按分组收口
        subtasks = await group_persist.active_subtasks(group["group_id"])
        return await self._close_group_subs(group, signal_id, subtasks)

    async def close_group(
        self, group_id: str, *, reason: str = "manual_close_group",
    ) -> dict:
        """手动终止该分组全部未收口子任务：下发 strategy_stop，按魔术号平仓并结束监控。

        只作用于本分组。同一节点上其它分组的任务与持仓不动（与账户级 close_all 不同）。
        """
        group = await self.store.get_group(group_id)
        if not group:
            raise ValueError("分组不存在")
        subtasks = await group_persist.active_subtasks(group_id)
        signal_id = f"mclose_grp_{format(int(time.time() * 1000), 'x')}"
        outcome = await self._close_group_subs(
            group, signal_id, subtasks, reason=reason,
        )
        logger.info(
            "group %s manual close -> %s targets=%s forced=%s",
            group_id, outcome.get("status"), outcome.get("targets"), outcome.get("forced"),
        )
        return outcome

    async def close_subtask(
        self, group_id: str, dispatch_id: int, *, reason: str = "manual_close",
    ) -> dict:
        """手动终止单个节点子任务：下发 strategy_stop，在线标 closing，离线强制收口并排队补发。

        这里只管**本节点**这一条子任务。主节点平仓后跟单节点的同步不由这里负责：
        见 `leader_close_sync` —— 那条链路只同步平仓动作，任务结束交给节点侧按空仓
        自然收口（非网格策略空仓即收口），因此不在这里强制终止跟单任务。
        """
        sub = await group_persist.get_subtask(group_id, dispatch_id)
        if not sub:
            raise ValueError("子任务不存在或不属于该分组")
        if sub["status"] in group_rules.SUBTASK_TERMINAL:
            raise ValueError(f"子任务已结束（{sub['status']}），无需平仓")
        signal_id = sub.get("signal_id") or f"mclose_{dispatch_id}"
        outcome = await self._stop_subtask(sub, signal_id=signal_id, reason=reason)
        await group_persist.mark_dispatches_stop_source(
            [int(sub["dispatch_id"])], _stop_source_of_reason(reason),
        )
        logger.info(
            "group %s dispatch #%s manual close -> %s (node %s)",
            group_id, dispatch_id, outcome["status"], sub["node_id"],
        )
        return outcome

    async def stop_all_on_node(
        self, node_id: str, *, signal_id: str, reason: str = "manual_close_all",
    ) -> dict:
        """终止该节点上所有未收口的策略子任务（复用单任务 strategy_stop）。

        总览/节点全平是账户级清仓，不停监控的话网格会重新挂格、限价单会被补挂。
        在线：下发 strategy_stop 并标 closing；离线：强制收口并排队等重连补发。

        跟单侧不在这里处理：主节点平仓后由 `leader_close_sync` 按 ticket 同步平仓，
        任务结束交给跟单节点侧按空仓自然收口。
        """
        subs = await group_persist.active_subtasks_for_node(node_id)
        closing = 0
        forced = 0
        for sub in subs:
            if sub.get("status") in group_rules.SUBTASK_TERMINAL:
                continue
            outcome = await self._stop_subtask(sub, signal_id=signal_id, reason=reason)
            if outcome["status"] == "closing":
                closing += 1
            elif outcome["status"] == "forced":
                forced += 1
        await group_persist.mark_dispatches_stop_source(
            [int(s["dispatch_id"]) for s in subs], "account_close",
        )

        if subs:
            logger.info(
                "node %s close-all -> %d strategy task(s) closing, %d forced",
                node_id, closing, forced,
            )
        return {
            "stopped": closing,
            "forced": forced,
            "total": closing + forced,
        }

    async def stop_magics_on_node(
        self, node_id: str, magics: list[int], *, signal_id: str,
        reason: str = "manual_close_channel",
    ) -> dict:
        """只终止该节点上这些魔术号对应的未收口子任务。

        频道平仓 / 频道删挂单用它：同一节点上另一个频道的任务保持运行。

        跟单侧不在这里处理：主节点平仓后由 `leader_close_sync` 同步平仓；
        网格策略只平仓、不停任务，因此不存在「停掉频道」在跟单侧不生效的问题。
        """
        want = {int(m) for m in magics}
        empty = {"stopped": 0, "forced": 0, "total": 0}
        if not node_id or not want:
            return dict(empty)
        subs = await group_persist.active_subtasks_for_node(node_id)
        closing = 0
        forced = 0
        stopped_ids: list[int] = []
        for sub in subs:
            if sub.get("status") in group_rules.SUBTASK_TERMINAL:
                continue
            magic = sub.get("magic")
            try:
                magic_i = int(magic) if magic is not None else 0
            except (TypeError, ValueError):
                continue
            if magic_i not in want:
                continue
            outcome = await self._stop_subtask(sub, signal_id=signal_id, reason=reason)
            if outcome["status"] == "closing":
                closing += 1
            elif outcome["status"] == "forced":
                forced += 1
            stopped_ids.append(int(sub["dispatch_id"]))
        await group_persist.mark_dispatches_stop_source(stopped_ids, "account_close")

        if closing or forced:
            logger.info(
                "node %s channel close -> %d strategy task(s) closing, %d forced",
                node_id, closing, forced,
            )
        return {
            "stopped": closing,
            "forced": forced,
            "total": closing + forced,
        }

    async def _stop_subtask(
        self, sub: dict, *, signal_id: str, reason: str,
    ) -> dict:
        """对单个子任务下发终止指令；返回 status=closing|forced。"""
        dispatch_id = sub["dispatch_id"]
        node_id = sub["node_id"]
        cmd = build_strategy_stop_command(
            signal_id, sub["task_id"], dispatch_id, sub["magic"],
            sub.get("group_id") or "", sub.get("symbol"),
            reason=reason,
        )
        if await manager.send_to_node(node_id, cmd):
            await group_persist.mark_dispatches_closing([dispatch_id])
            return {
                "status": "closing",
                "dispatch_id": dispatch_id,
                "node_id": node_id,
                "task_id": sub["task_id"],
                "magic": sub.get("magic"),
            }

        # 目标节点离线：强制收口并放开占位，终止指令入队等重连补发
        await self.store.push_pending_stop(node_id, cmd, Config.NODE_BUSY_TTL)
        res = await group_persist.force_finish_subtasks(
            [dispatch_id],
            reason=f"{reason}_node_offline"[:64],
        )
        await self._release(res)
        return {
            "status": "forced",
            "dispatch_id": dispatch_id,
            "node_id": node_id,
            "task_id": sub["task_id"],
            "magic": sub.get("magic"),
            "reason": "目标节点不在线，已强制结束子任务，待其重连后补发平仓",
        }

    # ------------------------------------------------------------------
    # 单分组开仓
    # ------------------------------------------------------------------
    async def _dispatch_group(
        self, group: dict, strategy: dict, signal: TradingSignal, signal_id: str,
        nodemap: dict[str, dict], online_ids: set[str],
        *, source_ip: Optional[str], raw_payload: Optional[str],
        trigger_source: Optional[str] = None,
        route_mode: str = "direct",
    ) -> dict:
        """单个分组的处理：建主任务 -> 选节点 -> 逐节点抢占位并下发。"""
        mode = group_rules.normalize_dispatch_mode(group.get("dispatch_mode"))
        effective, pause_note = await self._effective_with_follows(
            group, nodemap, online_ids, signal=signal, strategy=strategy,
        )

        snapshot = group_rules.strategy_rules_snapshot(strategy)
        task_id = await group_persist.create_task(
            signal_id=signal_id, group=group, signal=signal, dispatch_mode=mode,
            source_ip=source_ip, raw_payload=raw_payload, strategy=strategy,
            strategy_snapshot=snapshot,
            trigger_source=trigger_source,
            route_mode=route_mode,
        )
        if task_id is None:
            logger.warning("group %s task creation failed, skip dispatch",
                           group["group_id"])
            return self._result(group, mode, 0, "failed", "主任务创建失败，已放弃下发")

        skip_reason = group_rules.group_skip_reason(group, effective)
        if skip_reason:
            if pause_note:
                skip_reason = pause_note
                if not effective and not follow_rules.pause_flags_for_template(strategy.get("template_id"))[1]:
                    skip_reason = f"{pause_note}（主节点当前不可用，本次未下发）"
            await group_persist.mark_task_skipped(
                task_id, skip_reason,
                skip_code=signal_codes.classify_group_skip_reason(skip_reason),
            )
            logger.info("group %s skipped: %s", group["group_id"], skip_reason)
            return self._result(group, mode, 0, "skipped", skip_reason, task_id)

        command = build_strategy_start_command(
            signal_id, signal, group_rules.resolve_volume(signal.volume),
            task_id, group["group_id"], snapshot,
        )
        if mode == "poll":
            outcomes = await self._send_poll(group, signal, task_id, effective, command)
        else:
            outcomes = await self._send_sync(group, signal, task_id, effective, command)

        sent = [o for o in outcomes if o["status"] == "sent"]
        await group_persist.mark_task_dispatched(
            task_id, payload=command, node_ids=[o["node_id"] for o in sent],
        )
        for outcome in outcomes:
            await self._broadcast(group, signal, signal_id, task_id, outcome)

        if not sent:
            status, reason = self._no_target(outcomes)
            await group_persist.mark_task_skipped(
                task_id, reason,
                skip_code=signal_codes.classify_group_skip_reason(reason),
            )
            return self._result(group, mode, 0, status, reason, task_id)
        # 指定价加仓**下发一次即消费**：这份配置已经交到节点手上了（节点按下发
        # 时的快照执行），配置这边立刻把指定价档位摘掉，前端与后续信号都不再
        # 带指定价。摘除只改配置，不改已下发的快照。
        await self._consume_price_levels(strategy)
        return self._result(group, mode, len(sent), "dispatching", None, task_id)

    async def _consume_price_levels(self, strategy: dict) -> bool:
        """指定价加仓用一次即摘除：改库 + 刷新缓存 + 通知前端刷新。

        幂等：`consume_price_levels` 在没有指定价档位时返回 False（不改版本）。
        刷新缓存是必须的——缓存是分发时读策略的权威入口，不刷新的话下一条
        信号还会带上刚被摘掉的指定价档位。
        """
        sid = str((strategy or {}).get("strategy_id") or "").strip()
        if not sid:
            return False
        try:
            ok = await group_persist.consume_price_levels_with_cache(
                self.store, sid, notify=True,
            )
            if ok:
                logger.info(
                    "strategy %s price levels consumed after dispatch", sid,
                )
            return ok
        except Exception as e:  # noqa: BLE001
            # 摘除失败不影响本次下发：节点已经拿到快照在执行了，
            # 配置摘不掉只是下一次信号还会再带一次指定价。
            logger.warning("consume price levels failed %s: %s", sid, e)
            return False

    @staticmethod
    def _no_target(outcomes: list[dict]) -> tuple[str, str]:
        """一个节点都没发出去时的 (状态, 原因)：按各节点真实 reason 汇总。"""
        return group_rules.summarize_no_target(outcomes)

    # ------------------------------------------------------------------
    # 逐节点下发
    # ------------------------------------------------------------------
    async def _send_sync(
        self, group: dict, signal: TradingSignal, task_id: int,
        effective: list[str], command: dict,
    ) -> list[dict]:
        """全员同步：分组内所有有效节点并发下发（各节点独立抢占位、独立魔术号）。"""
        results = await asyncio.gather(
            *[
                self._dispatch_node(group, signal, task_id, nid, command)
                for nid in effective
            ],
            return_exceptions=True,
        )
        outcomes: list[dict] = []
        for node_id, res in zip(effective, results):
            if isinstance(res, dict):
                outcomes.append(res)
                continue
            logger.warning("group %s node %s dispatch error: %s",
                           group["group_id"], node_id, res)
            outcomes.append(
                {"node_id": node_id, "status": "offline", "magic": None,
                 "volume": command["entry"]["volume"],
                 "reason": "下发失败：节点处理异常"}
            )
        return outcomes

    async def _send_poll(
        self, group: dict, signal: TradingSignal, task_id: int,
        effective: list[str], command: dict,
    ) -> list[dict]:
        """组内轮转：把任务交给队首第一个可下发的有效节点，成功后移到队尾。

        轮转队列用 participant_ids（owner 成员 + 跟单成员）：跟单员加入的节点
        同样参与轮转，且稳定排在 owner 成员之后。
        """
        group_id = group["group_id"]
        order = group_rules.reconcile_rotation(
            await self.store.get_group_rotation(group_id), group_rules.participant_ids(group),
        )
        eligible = set(effective)
        outcomes: list[dict] = []
        consumer: Optional[str] = None
        for node_id in order:
            if node_id not in eligible:
                continue
            outcome = await self._dispatch_node(group, signal, task_id, node_id, command)
            outcomes.append(outcome)
            if outcome["status"] == "sent":
                consumer = node_id
                break
            logger.info("group %s poll node %s unavailable (%s), fall through",
                        group_id, node_id, outcome.get("reason"))

        if consumer:
            # 领取成功的节点移到队尾，其余保持原相对顺序，实现循环轮转
            await self.store.save_group_rotation(
                group_id, [nid for nid in order if nid != consumer] + [consumer],
            )
            logger.info("group %s poll: task %s consumed by %s", group_id, task_id, consumer)
        return outcomes

    async def _dispatch_node(
        self, group: dict, signal: TradingSignal, task_id: int,
        node_id: str, command: dict,
    ) -> dict:
        """单节点下发：抢组内节点占位 -> 建子任务拿魔术号 -> 发命令。

        占位在「建子任务」之前抢、在「下发失败」时立即放开；下发成功后由子任务
        收口（节点上报 / 快照对账 / CLOSE）负责释放。
        """
        group_id = group["group_id"]
        volume = command["entry"]["volume"]
        base = {
            "task_id": task_id, "signal_id": command["signal_id"],
            "group_id": group_id, "node_id": node_id,
            "symbol": signal.symbol, "decided_vol": volume,
            "action": signal.action,
        }
        # 全员同步 + 信号并发：不抢、不写单槽占位，允许同节点多条开仓并存
        # （仅网格 / 趋势策略可用；存量分组上的陈旧开关在此兜底，按单槽互斥走）
        concurrent = group_rules.allows_signal_concurrent(group)
        if concurrent and not group_rules.supports_signal_concurrent(
            command.get("strategy")
        ):
            concurrent = False

        if not concurrent:
            if not await self.store.acquire_group_node_busy(
                group_id, node_id, "pending", Config.NODE_BUSY_TTL,
            ):
                reason = await self._busy_reason(group_id, node_id)
                await group_persist.record_skipped_dispatch(
                    **base, status="skipped", skip_reason=reason,
                    skip_code=signal_codes.SKIP_CONFLICT_BUSY,
                )
                logger.info("group %s node %s busy: %s", group_id, node_id, reason)
                return {"node_id": node_id, "status": "skipped", "magic": None,
                        "volume": volume, "reason": reason}

            # 占位有 TTL 兜底，长期运行的子任务可能在占位过期后被再次抢到；
            # 以库里的真实状态复核，命中则续上占位并跳过，避免同一节点跑两个任务
            stale = await group_persist.active_subtask_id(group_id, node_id)
            if stale is not None:
                await self.store.set_group_node_busy(
                    group_id, node_id, str(stale), Config.NODE_BUSY_TTL,
                )
                reason = f"该节点在本分组内已有进行中的子任务 #{stale}，本次跳过"
                await group_persist.record_skipped_dispatch(
                    **base, status="skipped", skip_reason=reason,
                    skip_code=signal_codes.SKIP_CONFLICT_BUSY,
                )
                logger.info("group %s node %s busy (db): %s", group_id, node_id, reason)
                return {"node_id": node_id, "status": "skipped", "magic": None,
                        "volume": volume, "reason": reason}

        # 财经日历黑名单：高影响数据公布前后停止**新开仓**。
        # 判定用的是**这个节点对应的那个人的**个人设置：
        #   - 分组 owner 自己的成员节点 → 分组所有者；
        #   - 跟单员节点 → 跟单员本人（用他自己的开关，跟单员暂停不该影响带单员）。
        # 与 follow_state / leader_paused 是**再叠加的一层**，不混进那套语义。
        # 平仓走 _dispatch_close（按活动子任务筛），完全不受这里影响。
        news_reason = await self._news_block_reason(group, node_id, signal)
        if news_reason:
            if not concurrent:
                await self.store.release_group_node_busy(group_id, node_id)
            await group_persist.record_skipped_dispatch(
                **base, status="skipped", skip_reason=news_reason,
                skip_code=signal_codes.SKIP_NEWS_BLACKOUT,
            )
            logger.info("group %s node %s news blackout skip: %s",
                        group_id, node_id, news_reason)
            return {"node_id": node_id, "status": "skipped", "magic": None,
                    "volume": volume, "reason": news_reason}

        # 链路闸门（服务端侧）：终端与券商断联的节点不下发开仓指令。
        # 断联期间下单回执不可靠，订单却可能已成交 —— 发了就可能留下孤儿仓。
        # 这里只是「不浪费一次下发」，真正把关的是节点侧闸门（那里离下单最近）。
        blocked = await self._link_offline_block(
            node_id, base, volume, release_busy=not concurrent,
        )
        if blocked is not None:
            return blocked

        # 趋势风控：建子任务前，按该节点终端行情做顺势门禁
        if group.get("trend_risk_enabled"):
            blocked = await self._trend_risk_block(
                group_id, node_id, signal, base, volume,
                release_busy=not concurrent,
            )
            if blocked is not None:
                return blocked

        follower_id = None
        if (command.get("strategy") or {}).get("template_id") in follow_rules.FOLLOW_MARKET_TEMPLATE_IDS:
            follower_id = next((f.get("follower_user_id") for f in group.get("followers") or []
                                if f.get("node_id") == node_id), None)
        try:
            return await self._dispatch_locked_node(
                base, command, hold_busy=not concurrent, follower_id=follower_id,
            )
        except Exception as e:  # noqa: BLE001
            # 抢到占位后中途出错：立刻放开，否则要等 TTL 才能再下发
            if not concurrent:
                await self.store.release_group_node_busy(group_id, node_id)
            logger.warning("group %s node %s dispatch failed: %s", group_id, node_id, e)
            return {"node_id": node_id, "status": "offline", "magic": None,
                    "volume": volume, "reason": "下发失败：节点处理异常"}

    async def _news_block_reason(
        self, group: dict, node_id: str, signal: TradingSignal,
    ) -> Optional[str]:
        """财经日历黑名单判定：这个节点此刻是否禁止新开仓；禁止返回原因。

        用户身份按节点在分组里的角色取：
          - 跟单成员 → 跟单员本人（`GroupFollowerNode.follower_user_id`）；
          - owner 成员 → 分组所有者（`group.owner_user_id`）。

        没有归属（管理员名下 / 数据缺失）→ 放行：没有主人就没有开关，
        按「不拦」处理比按「全站拦」安全。
        """
        user_id: Optional[int] = permissions.normalize_owner(group.get("owner_user_id"))
        for follower in group.get("followers") or []:
            if not isinstance(follower, dict):
                continue
            if str(follower.get("node_id") or "") != node_id:
                continue
            follower_id = permissions.normalize_owner(follower.get("follower_user_id"))
            if follower_id is not None:
                user_id = follower_id
            break
        if user_id is None:
            return None
        return await news_guard.block_open_reason(user_id=user_id, symbol=signal.symbol)

    async def _link_offline_block(
        self, node_id: str, base: dict, volume: float, *, release_busy: bool = True,
    ) -> Optional[dict]:
        """终端与券商断联的节点不下发开仓指令；可下发返回 None。

        判据是节点最近一次上报的账户快照里的 mt5_link 字段。**状态过期或
        缺失一律放行** —— 服务端看到的是滞后信息，拿它当权威会把节点误伤。
        真正把关的是节点侧闸门（离下单最近）。

        这一层的价值在于：不给断联节点白白发指令、抢占位、建子任务，
        并且后台能提前看到「这个节点现在断联了」。
        """
        try:
            snapshot = await self.store.get_account(node_id) or {}
        except Exception:  # noqa: BLE001
            logger.debug("read account snapshot for %s failed", node_id, exc_info=True)
            return None
        reason = mt5_link.link_offline_reason(snapshot)
        if not reason:
            return None
        if release_busy:
            await self.store.release_group_node_busy(base["group_id"], node_id)
        await group_persist.record_skipped_dispatch(
            **base, status="skipped", skip_reason=reason,
            skip_code=signal_codes.SKIP_LINK_OFFLINE,
        )
        logger.info("group node %s link offline, skip dispatch: %s", node_id, reason)
        return {
            "node_id": node_id, "status": "skipped", "magic": None,
            "volume": volume, "reason": reason,
        }

    async def _trend_risk_block(
        self,
        group_id: str,
        node_id: str,
        signal: TradingSignal,
        base: dict,
        volume: float,
        *,
        release_busy: bool = True,
    ) -> Optional[dict]:
        """开启趋势风控时：探针 + 判定；需拦截则记 skipped，返回 outcome。

        调用方已抢到占位时 release_busy 为真，拦截后放开占位。
        信号并发未占位时不得删键，否则会清掉其它任务留下的占位。
        放行时返回 None，由调用方继续建子任务下发。
        """
        reason: Optional[str] = None
        try:
            cfg = await system_settings.get_trend_config()
            market = await market_probe.fetch(
                node_id,
                str(signal.symbol or "").strip().upper(),
                str(cfg["timeframe"]),
                trend_indicators.bars_needed(cfg),
            )
            result = trend_indicators.evaluate(
                market.get("bars") or [],
                market_probe.quote_price(market.get("quote")),
                cfg,
            )
            reason = group_rules.trend_risk_reject_reason(
                signal.action,
                str(result.get("trend") or ""),
                ready=bool(result.get("ready")),
                score=result.get("score"),
            )
        except market_probe.ProbeError as e:
            reason = f"趋势风控：读取行情失败：{e}"
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "group %s node %s trend risk probe failed: %s", group_id, node_id, e,
            )
            reason = f"趋势风控：读取行情失败：{e}"

        if not reason:
            return None

        if release_busy:
            await self.store.release_group_node_busy(group_id, node_id)
        await group_persist.record_skipped_dispatch(
            **base, status="skipped", skip_reason=reason,
            skip_code=signal_codes.SKIP_RISK_TREND,
        )
        logger.info("group %s node %s trend risk skip: %s", group_id, node_id, reason)
        return {
            "node_id": node_id, "status": "skipped", "magic": None,
            "volume": volume, "reason": reason,
        }

    async def _dispatch_locked_node(self, base: dict, command: dict, *, hold_busy: bool = True, follower_id: int | None = None) -> dict:
        node_id = base["node_id"]
        async with node_lifecycle.locked(node_lifecycle.node_key(node_id)):
            pending_deletion = node_id in node_lifecycle.pending_deletions
            if pending_deletion or await self.store.get_node(node_id) is None:
                if hold_busy:
                    await self.store.release_group_node_busy(base["group_id"], node_id)
                return {"node_id": node_id, "status": "skipped", "magic": None, "volume": base["decided_vol"],
                        "reason": "节点等待删除" if pending_deletion else "节点已删除"}
            return await self._dispatch_locked_node_active(base, command, hold_busy=hold_busy, follower_id=follower_id)

    async def _dispatch_locked_node_active(
        self, base: dict, command: dict, *, hold_busy: bool = True, follower_id: int | None = None,
    ) -> dict:
        """下发已通过互斥门禁的节点：建子任务拿魔术号 -> 发命令。

        hold_busy 为假表示信号并发，不写、不释放单槽占位。
        """
        node_id, group_id = base["node_id"], base["group_id"]
        volume = base["decided_vol"]
        # 网格等策略空仓是常态：建子任务时写入，对账热路径不必再解析策略快照
        strategy_snap = command.get("strategy") or {}
        hold_when_empty = strategy_templates.pick_grid_rule(
            strategy_snap.get("rules"),
        ) is not None
        created = await group_persist.create_dispatch(
            **base, hold_when_empty=hold_when_empty, follower_id=follower_id,
        )
        if created is None:
            if hold_busy:
                await self.store.release_group_node_busy(group_id, node_id)
            reason = "子任务创建失败，已放弃该节点"
            logger.warning("group %s node %s: %s", group_id, node_id, reason)
            return {"node_id": node_id, "status": "offline", "magic": None,
                    "volume": volume, "reason": reason}

        if created.get("skip_reason"):
            if hold_busy:
                await self.store.release_group_node_busy(group_id, node_id)
            await group_persist.record_skipped_dispatch(**base, status="skipped", skip_reason=created["skip_reason"])
            return {"node_id": node_id, "status": "skipped", "magic": None,
                    "volume": volume, "reason": created["skip_reason"]}
        dispatch_id, magic = created["dispatch_id"], created["magic"]
        if hold_busy:
            await self.store.set_group_node_busy(
                group_id, node_id, str(dispatch_id), Config.NODE_BUSY_TTL,
            )
        cmd = for_node(command, dispatch_id=dispatch_id, magic=magic)
        follow_settings = created.get("follow_settings")
        cmd["strategy"] = ai_follow_settings.apply_settings(cmd.get("strategy") or {}, follow_settings)
        if follower_id is not None or (follow_settings or {}).get("application_id"):
            cmd["entry"] = {**cmd["entry"], "capture_balance_before_open": True}
        # 发包时刻：逐节点各记一次（同步模式下各节点的命令是分别发出的，
        # 记同一个时间会掩盖节点间的先后差）。跨节点唯一可比的时间轴。
        sent_at = time.time()
        cmd["sent_at"] = round(sent_at, 6)
        if await manager.send_to_node(node_id, cmd):
            # 落库的是**真正的发包时刻**（上面那个 epoch），不是 send_to_node
            # 返回后的时刻：send_to_node 之后还有一次库往返，记那一时刻会把时延算高。
            await group_persist.set_dispatch_status(dispatch_id, "sent",
                                                   sent_at=datetime.fromtimestamp(sent_at))
            return {"node_id": node_id, "status": "sent", "magic": magic,
                    "dispatch_id": dispatch_id, "volume": volume, "reason": None}

        reason = "下发失败：节点连接已断开"
        await group_persist.set_dispatch_status(
            dispatch_id, "offline", skip_reason=reason,
            skip_code=signal_codes.SKIP_UNAVAILABLE,
        )
        if hold_busy:
            await self.store.release_group_node_busy(group_id, node_id)
        return {"node_id": node_id, "status": "offline", "magic": magic,
                "dispatch_id": dispatch_id, "volume": volume, "reason": reason}

    async def _busy_reason(self, group_id: str, node_id: str) -> str:
        marker = await self.store.get_group_node_busy(group_id, node_id)
        if marker and marker != "pending":
            return f"该节点在本分组内已有进行中的子任务 #{marker}，本次跳过"
        return "该节点在本分组内已有进行中的子任务，本次跳过"

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------
    async def push_strategy_updates(self, subtasks: list[dict], snapshot: dict) -> int:
        """把新快照发给仍未收口的节点；离线节点只靠库内快照，重连 resume 会带上。

        只有加仓策略（模版1）的热推会调这里；网格 / 趋势策略不热推。
        """
        sent = 0
        for sub in subtasks or []:
            node_id = str(sub.get("node_id") or "")
            if not node_id:
                continue
            try:
                task_id = int(sub.get("task_id"))
                dispatch_id = int(sub.get("dispatch_id"))
            except (TypeError, ValueError):
                continue
            cmd = build_strategy_update_command(
                task_id=task_id,
                dispatch_id=dispatch_id,
                magic=sub.get("magic"),
                snapshot=ai_follow_settings.apply_settings(snapshot, sub.get("follow_settings")),
            )
            try:
                ok = await asyncio.wait_for(
                    manager.send_to_node(node_id, cmd),
                    timeout=STRATEGY_UPDATE_SEND_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "strategy_update send timed out: node %s task %s",
                    node_id, task_id,
                )
                continue
            if ok:
                sent += 1
            else:
                logger.info(
                    "strategy_update queued-by-snapshot only: node %s task %s offline",
                    node_id, task_id,
                )
        return sent

    async def _release(self, result: Optional[dict]) -> None:
        """释放持久化层回传的组内节点占位。"""
        for group_id, node_id in (result or {}).get("released", []):
            await self.store.release_group_node_busy(group_id, node_id)
        if (result or {}).get("released"):
            from .follow_service import _refresh_groups
            await _refresh_groups(self.store, {gid for gid, _ in result["released"]})

    @staticmethod
    def _result(group: dict, mode: str, targets: int, status: str,
                reason: Optional[str] = None,
                task_id: Optional[int] = None) -> dict:
        return {
            "group_id": group["group_id"],
            "group_name": group.get("name"),
            "dispatch_mode": mode,
            "task_id": task_id,
            "targets": targets,
            "status": status,
            "reason": reason,
        }

    @staticmethod
    async def _broadcast(
        group: dict, signal: TradingSignal, signal_id: str,
        task_id: int, outcome: dict,
    ) -> None:
        """把单节点的下发结果推给后台实时展示。"""
        await manager.broadcast_admin({
            "type": "group_dispatch",
            "data": {
                "signal_id": signal_id,
                "task_id": task_id,
                "dispatch_id": outcome.get("dispatch_id"),
                "magic": outcome.get("magic"),
                "group_id": group["group_id"],
                "group_name": group.get("name"),
                "node_id": outcome["node_id"],
                "action": signal.action,
                "symbol": signal.symbol,
                "volume": outcome.get("volume"),
                "status": outcome["status"],
                "reason": outcome.get("reason"),
            },
        })
