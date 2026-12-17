"""strategy 分组分发的纯规则——不含任何 I/O，可单独做单元测试。

与 `rules.py`（normal 链路，按币种配置）完全隔离：

- 不读中控台 `config:filters`，不做币种准入 / 多区间方向过滤 / 持仓过滤；
- 不读节点按币种配置（follow_sync / follow_poll / lot_mode / poll_order）；
- 分发模式来自分组自身（sync / poll），与币种无关；
- 手数直接采用信号手数（仅做单笔上限保护）。

判定“有效节点”的口径固定为：节点已启用 且 当前在线。

并发控制的粒度在**节点**上：真正的执行单元是「节点子任务」，各自持有独立魔术号；
分组主任务只汇总一条信号在该分组内的分发情况，不参与互斥判定。
"""
from __future__ import annotations

from typing import Callable, Optional

from . import strategy_templates, symbol_aliases, trend_indicators
from .config import Config
from .models import GROUP_DISPATCH_MODES, SIGNAL_MODEL_NORMAL, SIGNAL_MODELS

_TREND_VERDICT_LABELS = {
    trend_indicators.TREND_BULLISH: "多头",
    trend_indicators.TREND_BEARISH: "空头",
    trend_indicators.TREND_NEUTRAL: "中性",
    trend_indicators.TREND_UNKNOWN: "数据不足",
}


def normalize_signal_model(value: object) -> Optional[str]:
    """规范化 Webhook 的 model 字段。

    空 / 缺失 -> normal（保持当前项目默认行为）；normal / strategy 原样返回（大小写不敏感）；
    其它取值返回 None，表示是非法枚举值，应由调用方拒收。
    """
    if value is None:
        return SIGNAL_MODEL_NORMAL
    text = str(value).strip().lower()
    if not text:
        return SIGNAL_MODEL_NORMAL
    return text if text in SIGNAL_MODELS else None


def unknown_template_ids(template_ids: Optional[list[str]]) -> list[str]:
    """信号 template_ids 里不存在于模版注册表的项，供入口层拒收明显的配置错误。"""
    return [
        tid for tid in (template_ids or [])
        if tid not in strategy_templates.STRATEGY_TEMPLATES
    ]


def template_reject_reason(
    strategy: dict, template_ids: Optional[list[str]],
) -> Optional[str]:
    """策略模版定向：信号指定 template_ids 时，只有绑定这些模版的策略才接收。

    template_ids 缺省 / 为空表示不限制；可接收时返回 None，否则返回人读的落选原因。
    """
    if not template_ids:
        return None
    template_id = str(strategy.get("template_id") or "").strip().lower()
    if template_id in template_ids:
        return None
    label = (
        strategy_templates.live_template_name(
            template_id, strategy.get("template_name")
        )
        or template_id
        or "未知模版"
    )
    return f"策略模版 {label} 不在信号指定的 template_ids（{'、'.join(template_ids)}）内"


def group_targeted(group: dict, group_ids: Optional[list[str]]) -> bool:
    """分组定向：信号是否点名了这个分组；group_ids 为空表示不限制（全部视为被点名）。"""
    if not group_ids:
        return True
    return str(group.get("group_id") or "").strip().lower() in group_ids


def missing_group_ids(groups: list[dict], group_ids: Optional[list[str]]) -> list[str]:
    """信号点名了、但当前并不存在的分组 ID，供落选说明指出是哪几个写错或已删除。"""
    if not group_ids:
        return []
    known = {str(g.get("group_id") or "").strip().lower() for g in groups}
    return [gid for gid in group_ids if gid not in known]


def normalize_dispatch_mode(value: object) -> str:
    """规范化分组分发模式；非法值回落到 sync。"""
    mode = str(value or "").strip().lower()
    return mode if mode in GROUP_DISPATCH_MODES else "sync"


def allows_signal_concurrent(group: dict) -> bool:
    """全员同步且打开信号并发时，同组同节点可同时承接多条开仓信号。"""
    if normalize_dispatch_mode(group.get("dispatch_mode")) != "sync":
        return False
    return bool(group.get("signal_concurrent_enabled"))


def supports_signal_concurrent(strategy: Optional[dict]) -> bool:
    """该绑定策略是否可用信号并发：仅网格策略（模版3）、趋势策略（模版2）。

    未绑定 / 非字典 / 其它模版一律返回 False。分发时配合
    `allows_signal_concurrent` 使用，兜底存量分组上的陈旧开关。
    """
    if not isinstance(strategy, dict):
        return False
    return str(strategy.get("template_id") or "").strip().lower() in (
        strategy_templates.TEMPLATE_2_ID, strategy_templates.TEMPLATE_3_ID,
    )


def resolve_volume(signal_volume: float) -> float:
    """分组链路的手数：直接用信号手数，仅做单笔上限保护。"""
    try:
        vol = float(signal_volume)
    except (TypeError, ValueError):
        vol = 0.0
    return min(max(vol, 0.0), Config.MAX_LOT_SIZE)


def normalize_symbol_key(symbol: object) -> str:
    """品种归一化：去掉非字母数字并大写，便于跨券商比较。"""
    text = str(symbol or "").upper()
    return "".join(ch for ch in text if ch.isalnum())


def symbol_match(strategy_symbol: object, signal_symbol: object) -> bool:
    """策略绑定品种与信号品种是否同一标的。

    不同券商对同一标的会加后缀（XAUUSD / XAUUSDm / XAUUSD.pro），因此归一化后
    只要互为前缀即视为匹配，与节点侧 resolve_symbol 的宽松口径保持一致。
    中控台显式配置的别名组优先（BTCUSD / BTCUST 这类不能靠前缀推导的关系）。
    """
    if symbol_aliases.same_symbol(strategy_symbol, signal_symbol):
        return True
    a = normalize_symbol_key(strategy_symbol)
    b = normalize_symbol_key(signal_symbol)
    if not a or not b:
        return False
    return a.startswith(b) or b.startswith(a)


def subtask_magic(dispatch_id: int) -> int:
    """子任务号 -> MT5 魔术号（基数 + 子任务号）。

    魔术号绑在「节点子任务」而不是分组主任务上：每个节点独立维护自己的执行单元，
    所以一个魔术号全局唯一地对应一次节点执行，可由 MT5 订单直接反查到子任务。
    """
    return Config.NODE_TASK_MAGIC_BASE + int(dispatch_id)


def subtask_id_from_magic(magic: object) -> Optional[int]:
    """MT5 魔术号 -> 子任务号；不在 strategy 魔术号区间内则返回 None。"""
    try:
        value = int(magic)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    dispatch_id = value - Config.NODE_TASK_MAGIC_BASE
    return dispatch_id if dispatch_id > 0 else None


def _ordered_members(group: dict) -> list[dict]:
    members = group.get("members") or []
    return sorted(
        (m for m in members if isinstance(m, dict) and m.get("node_id")),
        key=lambda m: (int(m.get("sort_order") or 0), str(m.get("node_id"))),
    )


def member_ids(group: dict) -> list[str]:
    """分组成员的 node_id 列表，按组内顺序（sort_order 升序）排列。"""
    return [str(m["node_id"]) for m in _ordered_members(group)]


def _ordered_followers(group: dict) -> list[dict]:
    """跟单成员，按 sort_order 升序（与 owner 成员同口径）。"""
    followers = group.get("followers") or []
    return sorted(
        (f for f in followers if isinstance(f, dict) and f.get("node_id")),
        key=lambda f: (int(f.get("sort_order") or 0), str(f.get("node_id"))),
    )


def follower_ids(group: dict) -> list[str]:
    """跟单成员的 node_id 列表（不含 owner 自己的成员）。"""
    return [str(f["node_id"]) for f in _ordered_followers(group)]


def participant_ids(group: dict) -> list[str]:
    """分组**参与者**：owner 成员在前、跟单成员在后，各自按 sort_order，去重保序。

    分发链路用这个口径而不是 member_ids —— 跟单员加入的节点同样要接收信号。
    owner 成员永远排在跟单成员之前，保持「带单方优先」的轮转顺序。
    """
    seen: set[str] = set()
    out: list[str] = []
    for nid in member_ids(group) + follower_ids(group):
        if nid not in seen:
            out.append(nid)
            seen.add(nid)
    return out


def has_followers(group: dict) -> bool:
    """该分组是否已有跟单成员（有跟单才需要判定带单员是否仍有带单能力）。"""
    return bool(group.get("followers"))


def limit_watch_report_ids(group: dict) -> list[str]:
    """已打开「限价监听上报」的成员，按组内顺序。缺字段视为关闭。

    只看 owner 成员：跟单员的挂单永不作为触发源，否则跟单者在自己终端随手挂一张
    限价单就会触发带单方的分组开仓。
    """
    return [
        str(m["node_id"])
        for m in _ordered_members(group)
        if m.get("limit_watch_report")
    ]


def effective_node_ids(group: dict, nodemap: dict[str, dict], online_ids: set[str]) -> list[str]:
    """分组内的“有效节点”：节点存在 + 已启用 + 当前在线，保持组内顺序。

    参与者 = owner 成员 + 跟单成员（跟单员加入的节点同样接收信号）。
    这里**不过滤主节点**：带单方自己的主节点本来就要接收信号。
    跟单准入由申请审批校验，这里只筛选分发时的节点可达性。
    """
    return [
        nid for nid in participant_ids(group)
        if (node := nodemap.get(nid)) is not None
        and node.get("enabled", True)
        and nid in online_ids
    ]


def owner_effective_node_ids(
    group: dict, nodemap: dict[str, dict], online_ids: set[str],
) -> list[str]:
    """只算 owner 自己的有效节点（带单员失去带单能力时退回这个口径，跟单成员不再接收）。"""
    return [
        nid for nid in member_ids(group)
        if (node := nodemap.get(nid)) is not None
        and node.get("enabled", True)
        and nid in online_ids
    ]


def group_skip_reason(group: dict, effective: list[str]) -> Optional[str]:
    """分组不参与本次分发的原因；可参与时返回 None。"""
    if not group.get("enabled", True):
        return f"分组已禁用：{group.get('name') or group.get('group_id')}"
    if not participant_ids(group):
        return f"分组无成员节点：{group.get('name') or group.get('group_id')}"
    if not effective:
        return f"分组无有效节点：{group.get('name') or group.get('group_id')}（成员均未启用或不在线）"
    return None


# 主任务 skip_reason 与 GroupSignalTask.skip_reason 列宽对齐
_TASK_SKIP_REASON_MAX = 255
_BUSY_REASON = "目标节点在本分组内均有进行中的任务"
_UNAVAILABLE_REASON = "下发失败：目标节点连接均不可用"
_TREND_ALL_REASON = "本组有效节点均被趋势风控拦截"


def _clip_skip_reason(text: str) -> str:
    text = str(text or "").strip()
    if len(text) <= _TASK_SKIP_REASON_MAX:
        return text
    return text[: _TASK_SKIP_REASON_MAX - 1] + "…"


def _no_target_kind(outcome: dict) -> str:
    """把零下发节点结果分成 trend / busy / skipped_other / unavailable。"""
    reason = str(outcome.get("reason") or "").strip()
    status = str(outcome.get("status") or "").strip()
    if reason.startswith("趋势风控"):
        return "trend"
    if "进行中的子任务" in reason:
        return "busy"
    if status == "skipped":
        return "skipped_other"
    return "unavailable"


def summarize_no_target(outcomes: list[dict]) -> tuple[str, str]:
    """一个节点都没发出去时的 (状态, 原因)。

    必须看各节点 `reason`：`skipped` 既可能是组内互斥，也可能是趋势风控。
    全忙仍用「均有进行中的任务」；全趋势抄节点文案（多条不同则归并）；
    混因用分号拼接，避免把趋势拦截写成节点忙或连接失败。
    """
    items = [o for o in outcomes if isinstance(o, dict)]
    if not items:
        return "failed", _UNAVAILABLE_REASON

    kinds = [_no_target_kind(o) for o in items]
    unique: list[str] = []
    seen: set[str] = set()
    for o in items:
        reason = str(o.get("reason") or "").strip()
        if reason and reason not in seen:
            seen.add(reason)
            unique.append(reason)

    skip_kinds = {"trend", "busy", "skipped_other"}
    all_skipped = all(k in skip_kinds for k in kinds)
    status = "skipped" if all_skipped else "failed"
    kind_set = set(kinds)

    if kind_set == {"busy"}:
        return "skipped", _BUSY_REASON
    if kind_set == {"trend"}:
        if len(unique) == 1:
            return "skipped", _clip_skip_reason(unique[0])
        return "skipped", _TREND_ALL_REASON
    if kind_set == {"unavailable"}:
        if len(unique) == 1:
            return "failed", _clip_skip_reason(unique[0])
        return "failed", _UNAVAILABLE_REASON

    if len(unique) == 1:
        return status, _clip_skip_reason(unique[0])
    if unique:
        return status, _clip_skip_reason("；".join(unique))
    return status, _BUSY_REASON if all_skipped else _UNAVAILABLE_REASON


def trend_verdict_label(verdict: str) -> str:
    """趋势结论的中文标签（供 skip_reason / 日志展示）。"""
    return _TREND_VERDICT_LABELS.get(str(verdict or "").strip().lower(), str(verdict or "未知"))


def trend_risk_reject_reason(
    action: str,
    verdict: str,
    *,
    ready: bool,
    score: float | None = None,
) -> Optional[str]:
    """趋势风控门禁：顺势才放行；返回拦截原因，放行时返回 None。

    口径（分组开关开启时）：
    - BUY 仅多头放行，SELL 仅空头放行；
    - 中性 / 数据不足 / ready=false 一律拦截；
    - CLOSE 与其它非开仓动作不参与判定（返回 None）。
    """
    act = str(action or "").strip().upper()
    if act not in ("BUY", "SELL"):
        return None

    score_part = ""
    if score is not None:
        try:
            score_part = f"（得分 {float(score):+.1f}）"
        except (TypeError, ValueError):
            score_part = ""

    if not ready:
        return f"趋势风控：信号 {act}，当前趋势为数据不足{score_part}，已拦截"

    v = str(verdict or "").strip().lower()
    if v == trend_indicators.TREND_UNKNOWN or not v:
        return f"趋势风控：信号 {act}，当前趋势为数据不足{score_part}，已拦截"

    label = trend_verdict_label(v)
    if act == "BUY" and v == trend_indicators.TREND_BULLISH:
        return None
    if act == "SELL" and v == trend_indicators.TREND_BEARISH:
        return None
    return f"趋势风控：信号 {act}，当前趋势为{label}{score_part}，已拦截"


def reconcile_rotation(order: list[str], participants: list[str]) -> list[str]:
    """把持久化的组内轮转顺序与当前成员对齐。

    保留仍在组内的节点的既有相对顺序（维持轮转位置），丢弃已移出分组的节点，
    并把新加入的节点按组内顺序追加到队尾。
    """
    participant_set = set(participants)
    merged = [nid for nid in order if nid in participant_set]
    seen = set(merged)
    for nid in participants:
        if nid not in seen:
            merged.append(nid)
            seen.add(nid)
    return merged


# 子任务在途状态：命令已投递但策略尚未收口
SUBTASK_PENDING = ("pending", "sent")
# 子任务运行态：首单已成交，节点正在按策略监控与加仓
SUBTASK_RUNNING = ("opened", "running", "closing")
# 节点已停止交易、但魔术号下仍有持仓：
# stop_failed 平仓没平干净 / detached 按配置保留持仓 / faulted 执行器异常退出。
# 这些都不是终态——持仓还在就必须继续持有占位，不能让下一条信号叠上来。
SUBTASK_STUCK = ("stop_failed", "detached", "faulted")
# 子任务终态：不再变化，可参与主任务收口，并触发节点占位释放
SUBTASK_TERMINAL = ("done", "failed", "skipped", "offline")
# 子任务占位态：持有节点互斥占位的状态集合（在途 + 运行中 + 残仓待处理）
SUBTASK_HOLDS_LOCK = SUBTASK_PENDING + SUBTASK_RUNNING + SUBTASK_STUCK

# 主任务未收口状态：仅用于展示与断线恢复筛选，不再承担互斥职责
TASK_ACTIVE = ("pending", "dispatching", "running")


def can_apply_phase(current: str, phase: str) -> bool:
    """节点上报的运行阶段能否覆盖当前子任务状态。

    状态只允许前向流动：已进入终止流程（closing）或已停手待处理残仓（STUCK）的
    子任务，不能被一条迟到的运行心跳改回 running，否则终止意图会凭空丢掉。
    """
    if phase not in SUBTASK_RUNNING:
        return False
    if current in SUBTASK_TERMINAL or current in SUBTASK_STUCK:
        return False
    if current == "closing" and phase != "closing":
        return False
    return True


def aggregate_task_status(dispatch_statuses: list[str]) -> str:
    """按各子任务状态汇总主任务状态。

    - 无子任务 -> skipped（没有任何节点被下发）
    - 仍有 pending/sent -> dispatching（还没确认首单）
    - 有 opened/running/closing 或残仓待处理 -> running（还没了结）
    - 既有成功又有失败 -> partial
    - 任一成功（无失败）-> done
    - 全部失败 -> failed
    - 全部跳过 -> skipped
    """
    if not dispatch_statuses:
        return "skipped"
    if any(st in SUBTASK_RUNNING or st in SUBTASK_STUCK for st in dispatch_statuses):
        return "running"
    if any(st in SUBTASK_PENDING for st in dispatch_statuses):
        return "dispatching"
    has_done = any(st == "done" for st in dispatch_statuses)
    has_failed = any(st in ("failed", "offline") for st in dispatch_statuses)
    if has_done and has_failed:
        return "partial"
    if has_done:
        return "done"
    if has_failed:
        return "failed"
    return "skipped"


def _ensure_batch_coverage(rule: dict) -> dict:
    """保证分批档位连续覆盖 [1, total_lot_limit]；不足就在尾部补档。

    为什么要补：节点按「本规则第几次加仓」命中档位，档位没覆盖到下一次加仓
    时节点会沿用相邻档位的参数兜底（不会卡死），但补出来的参数是猜的。
    服务端先补齐，节点就总能命中用户真正配置的那一档。

    补档参数沿用最后一档（间距 / 倍数 / 手数原样带过去）——用户扩容时最
    常见的意图就是「照着上一档继续加」。

    **指定价档位不参与补档**：补档是把最后一档的参数复制到后面的空位，
    而指定价档位挂的是一张**指定价的单**。复制它等于替用户多挂了几张
    他没配的单（同一个价位挂好几张）。所以末档是指定价时**不往后补**：
    超出部分由节点侧的兜底逻辑处理（`_fallback_batch_level` 会往回找
    最近的间距型档位；实在没有就不加仓）——不会凭空多挂指定价单。
    """
    if not isinstance(rule, dict):
        return rule
    if not rule.get("batch_enabled"):
        return rule
    levels = [
        dict(lv) for lv in (rule.get("batch_levels") or []) if isinstance(lv, dict)
    ]
    if not levels:
        return rule
    try:
        limit = int(float(rule.get("total_lot_limit") or 0))
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        # 0 = 不限：只保证现有档位自洽，不往上补
        return rule
    # 按 pos_from 排序，让「末尾」有确定含义
    levels = sorted(levels, key=lambda lv: int(lv.get("pos_from") or 0))
    cursor = 1
    for lv in levels:
        lo = int(lv.get("pos_from") or 0)
        hi = int(lv.get("pos_to") or 0)
        if lo > cursor:
            # 中间有洞：把这一档的起点拉到 cursor，先把连续性补上
            lv["pos_from"] = cursor
        cursor = max(cursor, hi + 1)
    last = levels[-1]
    # 末档是指定价档位时不补档（复制它会凭空多挂指定价单）
    if str(last.get("calc_type") or "").strip().lower() == strategy_templates.BATCH_CALC_PRICE:
        out = dict(rule)
        out["batch_levels"] = levels
        return out
    while cursor <= limit:
        levels.append({
            **dict(last),
            "pos_from": cursor,
            "pos_to": cursor,
        })
        cursor += 1
    out = dict(rule)
    out["batch_levels"] = levels
    return out


def strategy_rules_snapshot(strategy: Optional[dict]) -> Optional[dict]:
    """把绑定策略压成随任务下发的快照。

    每个任务下发时新建一份，运行周期内以此为准；加仓策略（模版1）保存时还
    会对进行中子任务重写并热推（见 group_persist
    rewrite_running_strategy_snapshots），网格 / 趋势策略不热推。

    分批档位在这里补齐（见 `_ensure_batch_coverage`）：保证节点永远能命中
    下一档，不会因为用户扩容忘了加档而沿用兜底参数。
    """
    if not strategy:
        return None
    try:
        version = int(strategy.get("config_version") or 0)
    except (TypeError, ValueError):
        version = 0
    return {
        "strategy_id": strategy.get("strategy_id"),
        "name": strategy.get("name"),
        "symbol": strategy.get("symbol"),
        "template_id": strategy.get("template_id"),
        # 配置版本：热推时带上，节点用它做版本门（迟到的旧包直接丢弃）
        "config_version": version,
        "rules": [
            _ensure_batch_coverage(r)
            for r in (strategy.get("rules") or []) if isinstance(r, dict)
        ],
    }


def _reject_risk_sized(rule: dict, *, signal_stop_loss: object,
                       signal_action: object = None,
                       signal_entry_price: object = None) -> Optional[str]:
    """以损定量趋势单准入：手数由风险金额 ÷ 止损距离反推，没有止损价就算不出手数。

    限价开仓还要额外有入场价，且必须落在止损价的盈利侧——挂在止损之外的单一旦
    成交就已经越过止损，等于开仓即止损。
    """
    try:
        stop_loss = float(signal_stop_loss)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        stop_loss = 0.0
    if stop_loss <= 0:
        return "以损定量趋势单需要信号携带止损价（sl），本信号未提供"
    if float(rule.get("risk_amount") or 0) <= 0:
        return "以损定量趋势单的风险金额需大于 0"
    if not strategy_templates.is_limit_entry(rule):
        return None  # 市价开仓不看入场价，方向也由节点按现价判定

    try:
        entry_price = float(signal_entry_price)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        entry_price = 0.0
    if entry_price <= 0:
        return "限价开仓需要信号携带入场价（limit_price / price），本信号未提供"
    action = str(signal_action or "").strip().upper()
    if action == "BUY" and entry_price <= stop_loss:
        return f"限价开仓的入场价 {entry_price} 需高于止损价 {stop_loss}"
    if action == "SELL" and entry_price >= stop_loss:
        return f"限价开仓的入场价 {entry_price} 需低于止损价 {stop_loss}"
    return None


def _reject_grid(rule: dict, *, signal_stop_loss: object,
                 signal_action: object = None,
                 signal_entry_price: object = None) -> Optional[str]:
    """网格交易准入：区间合法、每格手数 > 0、方向与信号匹配。"""
    del signal_stop_loss, signal_entry_price  # 网格不依赖信号止损与入场价
    try:
        lower = float(rule.get("price_lower") or 0)
        upper = float(rule.get("price_upper") or 0)
    except (TypeError, ValueError):
        lower, upper = 0.0, 0.0
    if lower <= 0 or upper <= 0 or upper <= lower:
        return "网格交易需要合法的价格区间（上限须大于下限，且均大于 0）"
    if float(rule.get("lot_per_grid") or 0) <= 0:
        return "网格交易的每格手数需大于 0"
    try:
        lot_limit = float(rule.get("total_lot_limit") or 0)
        lot = float(rule.get("lot_per_grid") or 0)
    except (TypeError, ValueError):
        lot_limit, lot = 0.0, 0.0
    if lot_limit > 0 and lot > 0 and lot_limit < lot:
        return "网格交易的总手数上限须不小于每格手数"
    side = str(rule.get("grid_side") or strategy_templates.GRID_SIDE_LONG).strip().lower()
    action = str(signal_action or "").strip().upper()
    if side == strategy_templates.GRID_SIDE_LONG and action == "SELL":
        return "网格方向为只做多（long），不接受 SELL 信号"
    if side == strategy_templates.GRID_SIDE_SHORT and action == "BUY":
        return "网格方向为只做空（short），不接受 BUY 信号"
    return None


def no_active_rule_reason(strategy: dict) -> Optional[str]:
    """策略规则启用态拒收原因；可开仓返回 None。

    - 规则列表为空：视为「仅首单、无加仓规则」的旧口径，不在此拦截；
    - 有规则但全部关闭：拒收；
    - 模版2/3 还必须有对应 type 的启用规则（否则节点无法走对执行路径）。
    """
    rules = strategy.get("rules")
    if not isinstance(rules, list) or not rules:
        return None
    if not any(isinstance(r, dict) and int(r.get("status") or 0) for r in rules):
        return "策略没有启用中的规则"
    template_id = str(strategy.get("template_id") or "").strip().lower()
    if template_id == strategy_templates.TEMPLATE_3_ID:
        if strategy_templates.pick_grid_rule(rules) is None:
            return "网格策略没有启用中的网格规则"
    if template_id == strategy_templates.TEMPLATE_2_ID:
        if strategy_templates.pick_risk_sized_rule(rules) is None:
            return "趋势策略没有启用中的以损定量规则"
    return None


# 各 type 的开仓准入实现。新增模版时在此登记，entry_reject_reason 无需再改。
_ENTRY_REJECTORS: dict[int, Callable[..., Optional[str]]] = {
    strategy_templates.RULE_TYPE_RISK_SIZED: _reject_risk_sized,
    strategy_templates.RULE_TYPE_GRID: _reject_grid,
}


def entry_reject_reason(
    strategy: dict,
    signal_stop_loss: object,
    signal_action: object = None,
    signal_entry_price: object = None,
) -> Optional[str]:
    """开仓前的策略级准入：策略跑不起来时给出人读的原因；可开仓返回 None。

    与其让节点收到命令后再失败一次，不如在分发前挡住，落选原因直接写进信号记录。
    先拦启用态 / 模版必备规则，再按启用中规则的 type 分派到对应校验；未知 type 不拦截。
    """
    empty = no_active_rule_reason(strategy)
    if empty:
        return empty
    rules = strategy.get("rules")
    if not isinstance(rules, list):
        return None
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if not int(rule.get("status") or 0):
            continue
        rule_type = int(rule.get("type") or 0)
        rejector = _ENTRY_REJECTORS.get(rule_type)
        if rejector is None:
            continue
        reason = rejector(
            rule, signal_stop_loss=signal_stop_loss, signal_action=signal_action,
            signal_entry_price=signal_entry_price,
        )
        if reason:
            return reason
    return None


def overlay_live_event_profits(
    events: list[dict],
    positions: Optional[list] = None,
    magic: Optional[int] = None,
) -> list[dict]:
    """用账户快照里仍在场订单的浮盈覆盖关联事件的 profit。

    事件表是下单当时的快照（开仓瞬间多为 0），不会随行情改写。读取时按票号
    对上当前持仓，才能让「关联订单」盈亏跟着浮动。无票号（异常/跳过日志）
    或已平仓的事件保持落库值。
    """
    live: dict[int, float] = {}
    want_magic = None if magic is None else int(magic)
    for pos in positions or []:
        if not isinstance(pos, dict):
            continue
        ticket = pos.get("ticket")
        if ticket is None:
            continue
        pos_magic = pos.get("magic")
        if want_magic is not None and pos_magic not in (None, "", 0, "0"):
            try:
                if int(pos_magic) != want_magic:
                    continue
            except (TypeError, ValueError):
                continue
        try:
            live[int(ticket)] = round(float(pos.get("profit") or 0.0), 2)
        except (TypeError, ValueError):
            continue
    if not live:
        return events
    out: list[dict] = []
    for ev in events:
        ticket = ev.get("order_ticket")
        if ticket is None:
            out.append(ev)
            continue
        try:
            key = int(ticket)
        except (TypeError, ValueError):
            out.append(ev)
            continue
        pl = live.get(key)
        if pl is None:
            out.append(ev)
            continue
        patched = dict(ev)
        patched["profit"] = pl
        out.append(patched)
    return out
