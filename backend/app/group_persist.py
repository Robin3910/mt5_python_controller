"""strategy 分组链路的持久化：主任务与各节点明细（best-effort，永不阻塞交易）。

与 `persist.py` 的分工：
- `persist.py` 负责 signal_history（两条链路共用的信号台账）与 signal_dispatch（normal 链路）；
- 本模块只读写 group_signal_task / group_task_dispatch（strategy 链路），
  并在明细收口时同步刷新 signal_history 的整体状态。

魔术号绑在节点子任务上：`magic = NODE_TASK_MAGIC_BASE + group_task_dispatch.id`，
每个节点独立持有，因此一个魔术号全局唯一地对应一次节点执行。分组主任务
（group_signal_task）退化为分发记录，只汇总一条信号在该分组内命中了哪些节点。

组内节点互斥占位存在 Redis 里，本模块不碰 Redis：凡是让子任务进入终态的函数都会
把需要释放的 (group_id, node_id) 回传给调用方，由调用方去释放。
"""
from __future__ import annotations

import logging
import time
from math import isfinite
from datetime import datetime
from typing import Optional

from sqlalchemy import func, or_, select, update

from . import group_rules, latency_marks, signal_codes, signal_meta, strategy_templates
from . import ai_follow_runtime
from .db import SessionLocal
from .db_retry import raise_if_retryable, retry_on_db_conflict
from .orm import (
    GroupFollowerNode,
    GroupSignalTask,
    GroupTaskDispatch,
    GroupTaskEvent,
    SignalEntryLeg,
    SignalHistory,
    TradingStrategy,
)

logger = logging.getLogger(__name__)

# 子任务终态；仍在途的不参与主任务收口
_TERMINAL = frozenset(group_rules.SUBTASK_TERMINAL)
# 已停手但仍有持仓：非终态，继续持有节点占位
_STUCK = frozenset(group_rules.SUBTASK_STUCK)
# 手动单生命周期的合并优先级：越靠后越「靠后」。
# filled（已成交，配置锁死）> pending（挂单在盘上，还能改）> void（已被撤销）
# > none。多节点合并时取最靠后的那个。
_MANUAL_STATE_RANK = {"none": 0, "void": 1, "pending": 2, "filled": 3}
# 账户快照对账：连续几轮都看不到该魔术号才收口，避免一轮残缺快照误平
RECONCILE_EMPTY_CONFIRM = 2


def note_absent_magics(
    present: set[int],
    watched: set[int],
    hits: dict[int, int],
    *,
    confirm: int = RECONCILE_EMPTY_CONFIRM,
) -> set[int]:
    """按本轮快照更新连续缺失计数，返回已确认不在盘上的魔术号。

    present: 本轮快照里出现过的魔术号（持仓 ∪ 挂单）
    watched: 该节点仍在跑、且已经开过仓的子任务魔术号
    hits: 调用方持有的 {magic: consecutive_misses}，本函数就地更新
    """
    confirm = max(1, int(confirm or 1))
    for magic in list(hits):
        if magic not in watched:
            hits.pop(magic, None)
    confirmed: set[int] = set()
    for magic in watched:
        if magic in present:
            hits.pop(magic, None)
            continue
        hits[magic] = int(hits.get(magic) or 0) + 1
        if hits[magic] >= confirm:
            confirmed.add(magic)
    return confirmed


@retry_on_db_conflict
async def create_task(
    *,
    signal_id: str,
    group: dict,
    signal,
    dispatch_mode: str,
    source_ip: Optional[str] = None,
    raw_payload: Optional[str] = None,
    strategy: Optional[dict] = None,
    strategy_snapshot: Optional[dict] = None,
    trigger_source: Optional[str] = None,
    route_mode: Optional[str] = None,
) -> Optional[int]:
    """在下发节点之前创建一条分组主任务（分发记录），返回 task_id。

    落库失败时返回 None——调用方据此放弃该分组的下发：主任务是子任务的归属，
    没有它就无法把节点执行归拢回这条信号。

    **死锁重试**：主任务是子任务的父行，写丢整条信号就断了归属。
    主任务先单独提交，入场明细再单独提交——**两次提交之间不抛异常**，
    这样死锁只可能发生在主任务提交之前（重跑安全，不会多建主任务），
    而入场明细失败仍然只是「明细缺失」，不影响主任务（保持原语义）。
    """
    try:
        async with SessionLocal() as s:
            row = GroupSignalTask(
                signal_id=signal_id,
                group_id=group["group_id"],
                group_name=group.get("name"),
                action=getattr(signal, "action", None),
                symbol=getattr(signal, "symbol", None),
                volume=getattr(signal, "volume", None),
                sl=getattr(signal, "stop_loss", None),
                tp=getattr(signal, "take_profit", None),
                comment=getattr(signal, "comment", None),
                source_ip=source_ip,
                raw_payload=raw_payload,
                strategy_id=(strategy or {}).get("strategy_id"),
                strategy_name=(strategy or {}).get("name"),
                strategy_snapshot_json=strategy_snapshot,
                dispatch_mode=dispatch_mode,
                status="pending",
                trigger_source=signal_meta.safe_trigger_source(trigger_source),
                route_mode=signal_meta.safe_route_mode(route_mode),
            )
            s.add(row)
            await s.flush()
            task_id = row.task_id
            await s.commit()
            # 入场明细是 best-effort 的补充数据：失败只记日志，不影响主任务，
            # 也不上抛（避免把「明细写不进去」变成整条信号失败）。
            try:
                _expand_entry_legs(
                    s,
                    signal_id=signal_id,
                    task_id=task_id,
                    signal=signal,
                    snapshot=strategy_snapshot,
                )
                await s.commit()
            except Exception as e:  # noqa: BLE001
                logger.warning("create_task entry legs failed: %s", e)
            return task_id
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("create_task failed: %s", e)
        return None


# ---------------------------------------------------------------------------
# 入场明细（signal_entry_leg）
# ---------------------------------------------------------------------------
def _leg_rows(
    *,
    signal_id: str,
    task_id: int,
    signal,
    snapshot: Optional[dict],
) -> list[SignalEntryLeg]:
    """按策略快照展开「这一次信号会有哪些入场」。

    展开的是**计划**（首仓 + 各档加仓），成交后的手数 / 成交价 / 盈亏由
    `record_strategy_progress` 与成交入库回填。

    周期语义（务必分清）：
    - 首仓用**信号级**周期（TV 告警带的 tf）；
    - 加仓档位用**档位自己的**周期，但**点数（point）与指定价（price）恒为 NULL**
      —— 这两种加仓不依赖周期，配了也不读。硬凑一个周期会把「点数间距」
      混进「ATR 间距」的分桶，统计出来的胜率没有意义。
    """
    action = str(getattr(signal, "action", None) or "").upper() or None
    symbol = str(getattr(signal, "symbol", None) or "").upper() or None
    signal_tf = signal_meta.normalize_timeframe(getattr(signal, "timeframe", None))
    signal_type = signal_meta.normalize_signal_type(getattr(signal, "signal_type", None))

    # 首仓：入场原因 = 信号类型（未标注时归 first）
    first_reason = signal_type or signal_meta.ENTRY_FIRST
    rows: list[SignalEntryLeg] = [
        SignalEntryLeg(
            signal_id=signal_id,
            task_id=task_id,
            symbol=symbol,
            action=action,
            seq=0,
            reason=signal_meta.normalize_entry_reason(first_reason) or signal_meta.ENTRY_FIRST,
            rule_type=None,
            level_index=None,
            timeframe=signal_meta.leg_timeframe(first_reason, signal_tf),
        )
    ]

    rules = (snapshot or {}).get("rules") if isinstance(snapshot, dict) else None
    if not isinstance(rules, list):
        return rows

    seq = 0
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rule_type = _int_or_none(rule.get("type"))
        if rule_type is None:
            continue
        levels = rule.get("batch_levels")
        if not isinstance(levels, list) or not levels:
            continue
        for idx, level in enumerate(levels):
            if not isinstance(level, dict):
                continue
            calc_type = str(level.get("calc_type") or "").strip().lower()
            reason = calc_type or signal_meta.ENTRY_POINT
            seq += 1
            rows.append(
                SignalEntryLeg(
                    signal_id=signal_id,
                    task_id=task_id,
                    symbol=symbol,
                    action=action,
                    seq=seq,
                    reason=signal_meta.normalize_entry_reason(reason),
                    rule_type=rule_type,
                    level_index=idx,
                    timeframe=signal_meta.leg_timeframe(reason, level.get("timeframe")),
                )
            )
    return rows


def _expand_entry_legs(
    session, *, signal_id: str, task_id: int, signal, snapshot: Optional[dict],
) -> None:
    """把入场明细写进 `signal_entry_leg`（best-effort，失败不影响主任务）。"""
    try:
        rows = _leg_rows(
            signal_id=signal_id, task_id=task_id, signal=signal, snapshot=snapshot,
        )
        if rows:
            session.add_all(rows)
    except Exception as e:  # noqa: BLE001
        logger.warning("expand entry legs failed: %s", e)


@retry_on_db_conflict
async def create_dispatch(
    *,
    task_id: int,
    signal_id: str,
    group_id: str,
    node_id: str,
    symbol: Optional[str],
    decided_vol: Optional[float],
    hold_when_empty: bool = False,
    action: Optional[str] = None,
    follower_id: int | None = None,
) -> Optional[dict]:
    """创建一条节点子任务并分配魔术号，返回 {dispatch_id, magic}。

    必须在下发命令之前落库：魔术号由自增主键派生，而且节点的回报可能在下发流程
    还没走完时就到达，先有记录才不会丢报。

    hold_when_empty：网格等策略空仓是常态，为 True 时账户快照对账不会因无持仓
    强制收口。建子任务时按策略快照写入，对账热路径不必再解析 JSON。

    这里只做插入，不刷新主任务与信号状态——紧随其后的 set_dispatch_status 会刷，
    多个节点并发下发时少一轮读写能明显减少写锁竞争。

    **死锁重试**：插入失败 -> 子任务不存在，节点的魔术号回报就定位不到子任务，
    这次执行永远收不了口。写入在单个事务内，重跑安全（自增主键会换号，
    但失败的行已随事务回滚，不会有残留）。
    """
    try:
        async with SessionLocal() as s:
            # 候选节点选出后用户仍可能暂停或移出，在分配魔术号前复核已批准关系。
            if follower_id is not None and not await s.scalar(select(GroupFollowerNode.id).where(
                GroupFollowerNode.group_id == group_id, GroupFollowerNode.node_id == node_id,
                GroupFollowerNode.follower_user_id == follower_id, GroupFollowerNode.follow_state == "running",
                GroupFollowerNode.leader_paused.is_(False)).with_for_update()):
                return {"skip_reason": "跟单已暂停或移出"}
            relation, settings, reason = await ai_follow_runtime.prepare_dispatch(s, task_id, group_id, node_id)
            if reason:
                return {"skip_reason": reason}
            row = GroupTaskDispatch(
                task_id=task_id,
                signal_id=signal_id,
                group_id=group_id,
                node_id=node_id,
                symbol=symbol,
                decided_vol=decided_vol,
                hold_when_empty=bool(hold_when_empty),
                action=action,
                status="pending",
                dispatched_at=datetime.now(),
                follow_settings_json=settings,
            )
            s.add(row)
            await s.flush()
            magic = group_rules.subtask_magic(row.id)
            row.magic = magic
            dispatch_id = row.id
            if relation and settings and settings.get("run_mode") == "single":
                relation.single_dispatch_id = dispatch_id
            await s.commit()
            return {"dispatch_id": dispatch_id, "magic": magic, "follow_settings": settings}
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("create_dispatch failed: %s", e)
        return None


def _subtask_dict(r: GroupTaskDispatch) -> dict:
    """子任务 ORM 行 -> 终止/补发指令用的精简 dict。"""
    return {
        "dispatch_id": r.id,
        "task_id": r.task_id,
        "signal_id": r.signal_id,
        "group_id": r.group_id,
        "node_id": r.node_id,
        "symbol": r.symbol,
        "magic": r.magic,
        "status": r.status,
        "stop_source": r.stop_source,
        "follow_settings": r.follow_settings_json,
    }


async def _task_snapshots(task_ids: set[int]) -> dict[int, Optional[dict]]:
    """批量取主任务的策略快照 {task_id: snapshot}；查不到时值为 None。"""
    if not task_ids:
        return {}
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(
                        GroupSignalTask.task_id,
                        GroupSignalTask.strategy_snapshot_json,
                    ).where(GroupSignalTask.task_id.in_(sorted(task_ids)))
                )
            ).all()
        return {int(tid): snap for tid, snap in rows}
    except Exception as e:  # noqa: BLE001
        logger.warning("_task_snapshots failed: %s", e)
        return {}


async def get_subtask(group_id: str, dispatch_id: int) -> Optional[dict]:
    """按分组 + 子任务号读取一条节点子任务；不存在或不属于该分组时返回 None。"""
    try:
        async with SessionLocal() as s:
            row = await s.get(GroupTaskDispatch, dispatch_id)
            if not row or row.group_id != group_id:
                return None
            return _subtask_dict(row)
    except Exception as e:  # noqa: BLE001
        logger.warning("get_subtask failed: %s", e)
        return None


async def active_subtasks(group_id: str) -> list[dict]:
    """分组下仍未收口的节点子任务（CLOSE 终止指令的目标）。"""
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch)
                    .where(
                        GroupTaskDispatch.group_id == group_id,
                        GroupTaskDispatch.status.notin_(tuple(_TERMINAL)),
                    )
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).scalars().all()
            return [_subtask_dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("active_subtasks failed: %s", e)
        return []


async def active_subtasks_for_node(node_id: str) -> list[dict]:
    """某节点上仍未收口的策略子任务（总览全平要连监控一起停）。

    含所有分组：一个节点可以同时跑多个分组的任务，全平是账户级的，必须全部终止。
    """
    if not node_id:
        return []
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch)
                    .where(
                        GroupTaskDispatch.node_id == node_id,
                        GroupTaskDispatch.status.notin_(tuple(_TERMINAL)),
                    )
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).scalars().all()
            return [_subtask_dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("active_subtasks_for_node failed: %s", e)
        return []


async def active_subtasks_for_magic(
    group_id: str, node_id: str, magic: int,
) -> list[dict]:
    """某分组某节点某魔术号下仍未收口的子任务（同步平仓按 magic 定位子任务）。

    正常情况下一个 (节点, magic) 至多一条活动子任务；返回列表是为了与其它
    `active_subtasks_for_*` 保持一致的调用形态。
    """
    if not group_id or not node_id:
        return []
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch)
                    .where(
                        GroupTaskDispatch.group_id == group_id,
                        GroupTaskDispatch.node_id == node_id,
                        GroupTaskDispatch.magic == int(magic),
                        GroupTaskDispatch.status.notin_(tuple(_TERMINAL)),
                    )
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).scalars().all()
            out = [_subtask_dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("active_subtasks_for_magic failed: %s", e)
        return []
    # 带上主任务的策略快照：调用方据此判断是否 tpl_2 限价开仓（撤单同步只对它生效）
    snaps = await _task_snapshots({int(r["task_id"]) for r in out})
    for r in out:
        r["strategy_snapshot"] = snaps.get(int(r["task_id"]))
    return out


async def subtasks_for_magic(
    group_id: str, node_id: str, magic: int, *, latest: bool = True,
) -> list[dict]:
    """某分组某节点某魔术号下的子任务，**不区分是否已收口**。

    与 `active_subtasks_for_magic` 的区别：不按终态过滤。

    撤单同步必须用它：主节点撤掉限价挂单后，它自己的子任务往往已经被
    账户对账收口成 `done`（挂单消失 → 「该魔术号没有痕迹」→ 自动收口）。
    若这里只查非终态子任务，就永远查不到主节点子任务 → 撤单指令发不出去
    → 跟单节点的挂单留在盘上没人管。

    `latest=True` 时只返回最近一条（id 最大）：同一 (节点, magic) 可能有多条
    历史子任务（重试 / 复用魔术号），只有最近那条才是当前这次执行。
    """
    if not group_id or not node_id:
        return []
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch)
                    .where(
                        GroupTaskDispatch.group_id == group_id,
                        GroupTaskDispatch.node_id == node_id,
                        GroupTaskDispatch.magic == int(magic),
                    )
                    .order_by(GroupTaskDispatch.id.desc())
                )
            ).scalars().all()
            if latest and rows:
                rows = rows[:1]
            out = [_subtask_dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("subtasks_for_magic failed: %s", e)
        return []
    # 带上主任务的策略快照：调用方据此判断是否 tpl_2 限价开仓（撤单同步只对它生效）
    snaps = await _task_snapshots({int(r["task_id"]) for r in out})
    for r in out:
        r["strategy_snapshot"] = snaps.get(int(r["task_id"]))
    return out


async def strategy_metadata_by_magic(
    node_id: str, magics: set[int],
) -> dict[int, tuple[Optional[str], Optional[strategy_templates.StrategyOpeningMethod]]]:
    """返回某节点上各魔术号最近一次子任务的模版 ID 和开仓方式。

    账户快照使用最近一次子任务的快照（`id` 最大）。没有快照时两个字段均为 None。

    分两步查（先子任务行、再主任务快照）：不 JOIN 可以走 `(node_id, magic)` 索引，
    账户快照每条消息都会调一次，走短查询比联表更省。
    """
    wanted = {int(m) for m in magics if m}
    if not node_id or not wanted:
        return {}
    try:
        async with SessionLocal() as s:
            dispatch_rows = (
                await s.execute(
                    select(GroupTaskDispatch.id, GroupTaskDispatch.magic, GroupTaskDispatch.task_id)
                    .where(
                        GroupTaskDispatch.node_id == node_id,
                        GroupTaskDispatch.magic.in_(sorted(wanted)),
                    )
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).all()
            if not dispatch_rows:
                return {}
            # asc 遍历，后到的覆盖前面的 → 留下最近一次子任务的快照
            latest: dict[int, int] = {}
            for _id, magic, task_id in dispatch_rows:
                try:
                    latest[int(magic)] = int(task_id)
                except (TypeError, ValueError):
                    continue
            if not latest:
                return {}
            snapshots = dict(
                (
                    await s.execute(
                        select(GroupSignalTask.task_id, GroupSignalTask.strategy_snapshot_json)
                        .where(GroupSignalTask.task_id.in_(sorted(set(latest.values()))))
                    )
                ).all()
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("strategy_metadata_by_magic failed: %s", e)
        return {}
    out = {}
    for magic, task_id in latest.items():
        snapshot = snapshots.get(task_id)
        tpl = snapshot.get("template_id") if isinstance(snapshot, dict) else None
        out[magic] = (
            str(tpl).strip() if tpl else None,
            strategy_templates.opening_method_from_snapshot(snapshot),
        )
    return out


async def follower_subtasks_for_task(
    task_id: int, follower_nodes: set[str], *, include_terminal: bool = False,
) -> list[dict]:
    """某主任务下、指定跟单节点的子任务（同步平仓的连带目标）。

    只取 `node_id ∈ follower_nodes` 的 —— 主节点自己的子任务不在其中，
    同组的其它 owner 成员也不在内（连带只从带单方流向跟单方）。

    `include_terminal=False`（默认）时只取仍未收口的子任务。
    `include_terminal=True` 时连**已收口**的也一起返回：跟单子任务可能先于主节点
    收口（或已被强制收口成 failed），但它名下的仓位还留在账户上 —— 这时仍然
    需要把主节点的平仓同步过去，否则跟单节点的仓位会留在盘上没人管。
    """
    if not task_id or not follower_nodes:
        return []
    try:
        async with SessionLocal() as s:
            stmt = select(GroupTaskDispatch).where(
                GroupTaskDispatch.task_id == int(task_id),
                GroupTaskDispatch.node_id.in_(list(follower_nodes)),
            )
            if not include_terminal:
                stmt = stmt.where(GroupTaskDispatch.status.notin_(tuple(_TERMINAL)))
            rows = (
                await s.execute(stmt.order_by(GroupTaskDispatch.id.asc()))
            ).scalars().all()
            out = [_subtask_dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("follower_subtasks_for_task failed: %s", e)
        return []
    snaps = await _task_snapshots({int(task_id)})
    for r in out:
        r["strategy_snapshot"] = snaps.get(int(task_id))
    return out


async def active_follower_subtasks_for_task(
    task_id: int, follower_nodes: set[str],
) -> list[dict]:
    """某主任务下、指定跟单节点**仍未收口**的子任务（同步平仓的连带目标）。"""
    return await follower_subtasks_for_task(
        task_id, follower_nodes, include_terminal=False,
    )


async def subtasks_for_task(
    group_id: str, task_id: int,
) -> list[dict]:
    """某分组某主任务下的**全部**节点子任务（**不区分是否已收口**）。

    与 `active_subtasks_for_task` 的区别：不按终态过滤。

    主节点「全部平仓」时，服务器先给主节点下发 `strategy_stop`，主节点平完仓立刻
    上报 `strategy_finished` -> 主节点子任务收口成终态 `done`。这时再按
    「活跃子任务」查就会查不到主节点那条记录 -> 同步平仓链路拿不到 task_id ->
    不会给跟单节点下发任何 close -> 跟单节点的仓位留在盘上没人管。
    """
    if not group_id or not task_id:
        return []
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch)
                    .where(
                        GroupTaskDispatch.group_id == group_id,
                        GroupTaskDispatch.task_id == int(task_id),
                    )
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).scalars().all()
            return [_subtask_dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("subtasks_for_task failed: %s", e)
        return []


async def active_subtasks_for_task(
    group_id: str, task_id: Optional[int] = None,
) -> list[dict]:
    """某分组下（可选限定某主任务）仍未收口的节点子任务。

    task_id 给出时只取该主任务的子任务 —— 这是「连带终止同一任务」的公共键：
    主节点与所有跟随节点的子任务本就同属一个主任务（见 group_dispatcher 的下发流程）。

    task_id 为 None 时取该分组的全部未收口子任务 —— 用于频道级 / 账户级的连带。
    """
    if not group_id:
        return []
    try:
        async with SessionLocal() as s:
            stmt = select(GroupTaskDispatch).where(
                GroupTaskDispatch.group_id == group_id,
                GroupTaskDispatch.status.notin_(tuple(_TERMINAL)),
            )
            if task_id is not None:
                stmt = stmt.where(GroupTaskDispatch.task_id == int(task_id))
            rows = (
                await s.execute(stmt.order_by(GroupTaskDispatch.id.asc()))
            ).scalars().all()
            return [_subtask_dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("active_subtasks_for_task failed: %s", e)
        return []


async def all_active_subtasks() -> list[dict]:
    """全库仍未收口的节点子任务（清空交易日志前需先通知节点停止）。"""
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch)
                    .where(GroupTaskDispatch.status.notin_(tuple(_TERMINAL)))
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).scalars().all()
            return [_subtask_dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("all_active_subtasks failed: %s", e)
        return []


@retry_on_db_conflict
async def rewrite_running_strategy_snapshots(
    strategy_id: str, snapshot: dict,
) -> list[dict]:
    """重写该策略下非终态子任务所属主任务的规则快照，返回这些子任务。

    断线 resume 读的是主任务 strategy_snapshot_json；不改库只推 WS 会在重连后回到旧规则。
    调用方（strategies 热推）只对加仓策略（模版1）调这里；网格 / 趋势策略
    的在跑任务全程用下发时的快照。

    **死锁重试**：纯 UPDATE，幂等，重跑安全。
    """
    sid = str(strategy_id or "").strip()
    if not sid or not isinstance(snapshot, dict):
        return []
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch, GroupSignalTask)
                    .join(
                        GroupSignalTask,
                        GroupSignalTask.task_id == GroupTaskDispatch.task_id,
                    )
                    .where(
                        GroupSignalTask.strategy_id == sid,
                        GroupTaskDispatch.status.notin_(tuple(_TERMINAL)),
                    )
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).all()
            task_ids = {t.task_id for _, t in rows}
            if task_ids:
                values: dict = {"strategy_snapshot_json": snapshot}
                name = snapshot.get("name")
                if name:
                    values["strategy_name"] = str(name)[:64]
                await s.execute(
                    update(GroupSignalTask)
                    .where(GroupSignalTask.task_id.in_(task_ids))
                    .values(**values)
                )
                await s.commit()
            return [_subtask_dict(d) for d, _ in rows]
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("rewrite_running_strategy_snapshots failed: %s", e)
        return []


async def running_strategy_subtasks(strategy_id: str) -> list[dict]:
    """该策略下所有非终态子任务（按任务查在跑节点用）。"""
    sid = str(strategy_id or "").strip()
    if not sid:
        return []
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch, GroupSignalTask)
                    .join(
                        GroupSignalTask,
                        GroupSignalTask.task_id == GroupTaskDispatch.task_id,
                    )
                    .where(
                        GroupSignalTask.strategy_id == sid,
                        GroupTaskDispatch.status.notin_(tuple(_TERMINAL)),
                    )
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).all()
            return [_subtask_dict(d) for d, _ in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("running_strategy_subtasks failed: %s", e)
        return []


def merge_manual_runtime(
    runtime: dict, manual_state: dict[int, str], manual_off_reason: dict[int, str],
) -> None:
    """把一个节点的运行态里的手动单信息并进汇总（就地修改两个 dict）。

    生命周期按「最靠后」的状态合并：任一节点已成交就整体按已成交算。
    优先级 filled > pending > void > none。

    早期版本的判断条件漏了 void（`value != "void"` 那一支永远进不去），
    导致「挂单被撤销」这个状态永远进不了提示，前端那条提示实际是死代码。
    """
    if not isinstance(runtime, dict):
        return
    for key, value in (runtime.get("manual_state") or {}).items():
        n = _int_or_none(key)
        if n is None or not isinstance(value, str):
            continue
        prev = manual_state.get(n, "")
        if _MANUAL_STATE_RANK.get(value, 0) > _MANUAL_STATE_RANK.get(prev, 0):
            manual_state[n] = value
    # 撤销原因：同一规则可能多个节点各撤各的，取任一即可
    for key, value in (runtime.get("manual_off_reason") or {}).items():
        n = _int_or_none(key)
        if n is None or not isinstance(value, str) or not value:
            continue
        manual_off_reason.setdefault(n, value)


async def strategy_runtime_hints(strategy_id: str) -> dict:
    """该策略在跑任务的运行态提示，供前端做保存前校验。

    返回：
    {
      "running_task_count": 在跑子任务数,
      "max_added_by_rule": {规则类型: 各在跑任务里已开笔数的最大值},
      "manual_fired":      已开过手动分散仓的规则类型,
      "manual_state":      {规则类型: 手动单生命周期}（none/pending/filled/void）,
      "manual_off_reason": {规则类型: 挂单被撤销的原因},
      "add_progress":      {规则类型: 加仓进度}（当前第几批 / 还能再加几笔）,
      "nodes_offline":     在跑但节点不在线的子任务数,
    }

    多任务场景取**最大值**：任何节点的实际已开笔数超过新上限都会让该节点
    进入非法状态，宁可严不可松。
    """
    sid = str(strategy_id or "").strip()
    empty = {
        "running_task_count": 0,
        "max_added_by_rule": {},
        "manual_fired": [],
        "manual_state": {},
        "manual_off_reason": {},
        "add_progress": {},
        "nodes_offline": 0,
    }
    if not sid:
        return empty
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch, GroupSignalTask)
                    .join(
                        GroupSignalTask,
                        GroupSignalTask.task_id == GroupTaskDispatch.task_id,
                    )
                    .where(
                        GroupSignalTask.strategy_id == sid,
                        GroupTaskDispatch.status.notin_(tuple(_TERMINAL)),
                    )
                )
            ).all()
            if not rows:
                return empty

            max_added: dict[str, int] = {}
            manual_fired: set[int] = set()
            manual_state: dict[int, str] = {}
            manual_off_reason: dict[int, str] = {}
            add_progress: dict[str, dict] = {}
            offline = 0
            for dispatch, _task in rows:
                counts = dispatch.add_counts_json
                if isinstance(counts, dict):
                    for key, value in counts.items():
                        n = _int_or_none(value)
                        if n is None:
                            continue
                        prev = max_added.get(str(key), 0)
                        if n > prev:
                            max_added[str(key)] = n
                # 加仓进度：多个节点各加各的，取「已加笔数最多的那个节点」为准
                progress = dispatch.add_progress_json
                if isinstance(progress, dict):
                    for key, value in progress.items():
                        if not isinstance(value, dict):
                            continue
                        cur = add_progress.get(str(key))
                        if cur is None:
                            add_progress[str(key)] = dict(value)
                            continue
                        added_now = _int_or_none(value.get("added")) or 0
                        added_prev = _int_or_none(cur.get("added")) or 0
                        if added_now > added_prev:
                            add_progress[str(key)] = dict(value)
                        else:
                            # 已加笔数相同时取更新的上限（配置是全局的，取最新即可）
                            for field in ("limit", "remaining", "closed"):
                                if field in value:
                                    cur[field] = value[field]
                runtime = dispatch.runtime_json
                if isinstance(runtime, dict):
                    for item in runtime.get("manual_fired") or []:
                        n = _int_or_none(item)
                        if n is not None:
                            manual_fired.add(n)
                    merge_manual_runtime(
                        runtime, manual_state, manual_off_reason,
                    )
                if not dispatch.last_report_at:
                    offline += 1
            return {
                "running_task_count": len(rows),
                "max_added_by_rule": max_added,
                "manual_fired": sorted(manual_fired),
                "manual_state": {str(k): v for k, v in sorted(manual_state.items())},
                "manual_off_reason": {
                    str(k): v for k, v in sorted(manual_off_reason.items())
                },
                "add_progress": add_progress,
                "nodes_offline": offline,
            }
    except Exception as e:  # noqa: BLE001
        logger.warning("strategy_runtime_hints failed: %s", e)
        return empty


async def active_subtasks_overview() -> list[dict]:
    """全库活动子任务 + 主任务品种 / 模版快照，供 CLOSE 独立候选。

    CLOSE 不能复用开仓 `_candidate_groups`：分组或策略后来被禁用时，仍要能终止
    已在跑的任务。筛选依据是子任务自身与开仓时落库的策略快照，而不是当前配置。
    """
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch, GroupSignalTask)
                    .join(
                        GroupSignalTask,
                        GroupSignalTask.task_id == GroupTaskDispatch.task_id,
                    )
                    .where(GroupTaskDispatch.status.notin_(tuple(_TERMINAL)))
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).all()
            out: list[dict] = []
            for d, t in rows:
                snap = t.strategy_snapshot_json if isinstance(t.strategy_snapshot_json, dict) else {}
                item = _subtask_dict(d)
                item["symbol"] = d.symbol or t.symbol
                item["template_id"] = snap.get("template_id")
                item["action"] = t.action
                out.append(item)
            return out
    except Exception as e:  # noqa: BLE001
        logger.warning("active_subtasks_overview failed: %s", e)
        return []


async def active_subtask_id(group_id: str, node_id: str) -> Optional[int]:
    """该分组内该节点仍未收口的子任务号（无则 None）。

    Redis 占位有 TTL 兜底，长时间运行的任务可能在占位过期后被重复下发；
    下发前用库里的真实状态复核，DB 为准。
    """
    try:
        async with SessionLocal() as s:
            return (
                await s.execute(
                    select(GroupTaskDispatch.id)
                    .where(
                        GroupTaskDispatch.group_id == group_id,
                        GroupTaskDispatch.node_id == node_id,
                        GroupTaskDispatch.status.in_(group_rules.SUBTASK_HOLDS_LOCK),
                    )
                    .order_by(GroupTaskDispatch.id.asc())
                    .limit(1)
                )
            ).scalar_one_or_none()
    except Exception as e:  # noqa: BLE001
        logger.warning("active_subtask_id failed: %s", e)
        return None


async def active_node_locks() -> list[dict]:
    """仍持有组内节点占位的子任务（服务端重启后据此重建 Redis 占位）。"""
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(
                        GroupTaskDispatch.id,
                        GroupTaskDispatch.group_id,
                        GroupTaskDispatch.node_id,
                    )
                    .where(GroupTaskDispatch.status.in_(group_rules.SUBTASK_HOLDS_LOCK))
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).all()
            return [
                {"dispatch_id": did, "group_id": gid, "node_id": nid}
                for did, gid, nid in rows
                if gid and nid
            ]
    except Exception as e:  # noqa: BLE001
        logger.warning("active_node_locks failed: %s", e)
        return []


async def task_status(task_id: int) -> Optional[str]:
    """主任务当前状态。"""
    try:
        async with SessionLocal() as s:
            return (
                await s.execute(
                    select(GroupSignalTask.status).where(
                        GroupSignalTask.task_id == task_id
                    )
                )
            ).scalar_one_or_none()
    except Exception as e:  # noqa: BLE001
        logger.warning("task_status failed: %s", e)
        return None


def _snapshot_subtask(d: GroupTaskDispatch, t: GroupSignalTask) -> dict:
    """未收口子任务 + 主任务快照。resume 与 SMC 匹配共用这一行映射。"""
    return {
        "dispatch_id": d.id,
        "task_id": d.task_id,
        "magic": d.magic,
        "group_id": d.group_id,
        "node_id": d.node_id,
        "signal_id": d.signal_id,
        "action": t.action,
        "symbol": d.symbol or t.symbol,
        "volume": d.decided_vol if d.decided_vol is not None else t.volume,
        "strategy_snapshot": t.strategy_snapshot_json,
        "follow_settings": d.follow_settings_json,
        "status": d.status,
        "stop_requested_at": (
            d.stop_requested_at.timestamp()
            if d.stop_requested_at is not None else None
        ),
        "runtime": d.runtime_json,
    }


def _active_snapshot_query():
    """未收口子任务联主任务。调用方再按节点收窄，并自行排序。"""
    return (
        select(GroupTaskDispatch, GroupSignalTask)
        .join(
            GroupSignalTask,
            GroupSignalTask.task_id == GroupTaskDispatch.task_id,
        )
        .where(GroupTaskDispatch.status.notin_(tuple(_TERMINAL)))
    )


async def resumable_tasks(node_id: str) -> list[dict]:
    """某节点上仍未收口的策略子任务（重连后据此重建监控）。

    magic 取子任务自己的，不再是分组主任务的——这是节点级执行单元的关键。
    """
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    _active_snapshot_query()
                    .where(GroupTaskDispatch.node_id == node_id)
                    .order_by(GroupTaskDispatch.id.asc())
                )
            ).all()
            return [_snapshot_subtask(d, t) for d, t in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("resumable_tasks failed: %s", e)
        return []


async def active_subtasks_with_snapshot() -> list[dict]:
    """全部未收口子任务及其策略快照，供 SMC 推送按品种和档位匹配。"""
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    _active_snapshot_query().order_by(GroupTaskDispatch.id.asc())
                )
            ).all()
            return [_snapshot_subtask(d, t) for d, t in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("active_subtasks_with_snapshot failed: %s", e)
        return []


async def cancel_pending_orphans(node_id: str) -> list[dict]:
    """该节点上「主节点撤单同步」相关、且可能仍有残留挂单的子任务。

    来源为 leader_cancel 的子任务在下发撤单指令时就被收口，正常流程下这里
    通常是空的；重连补发是对 `pending_stop` 队列丢失的兜底：节点重启后本地
    runner 可能不认识这个 task，按魔术号再撤一次挂单（幂等，不平仓）。
    """
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    _active_snapshot_query().where(
                        GroupTaskDispatch.node_id == node_id,
                        GroupTaskDispatch.stop_source == "leader_cancel",
                    ).order_by(GroupTaskDispatch.id.asc())
                )
            ).all()
            return [_snapshot_subtask(d, t) for d, t in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("cancel_pending_orphans failed: %s", e)
        return []


async def mark_dispatches_cancel_source(dispatch_ids: list[int]) -> None:
    """把子任务标成「主节点撤单同步」，节点重连时据此补发撤单（不平仓）。"""
    await mark_dispatches_stop_source(dispatch_ids, "leader_cancel", force=True)


@retry_on_db_conflict
async def mark_task_dispatched(
    task_id: int, *, payload: dict, node_ids: list[str], status: str = "dispatching",
) -> None:
    """记录主任务的下发数据与目标节点。"""
    try:
        async with SessionLocal() as s:
            await s.execute(
                update(GroupSignalTask)
                .where(GroupSignalTask.task_id == task_id)
                .values(
                    payload_json=payload,
                    node_ids_json=list(node_ids),
                    node_count=len(node_ids),
                    status=status,
                )
            )
            await s.commit()
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("mark_task_dispatched failed: %s", e)


@retry_on_db_conflict
async def mark_task_skipped(task_id: int, reason: Optional[str],
                           skip_code: Optional[str] = None) -> None:
    """主任务未产生任何下发（分组无有效节点等）。"""
    try:
        async with SessionLocal() as s:
            values: dict = {
                "status": "skipped", "skip_reason": reason,
                "finished_at": datetime.now(),
            }
            if skip_code:
                values["skip_code"] = skip_code
            await s.execute(
                update(GroupSignalTask)
                .where(GroupSignalTask.task_id == task_id)
                .values(**values)
            )
            await s.commit()
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("mark_task_skipped failed: %s", e)


@retry_on_db_conflict
async def record_skipped_dispatch(
    *,
    task_id: int,
    signal_id: str,
    group_id: str,
    node_id: str,
    symbol: Optional[str],
    decided_vol: Optional[float],
    status: str,
    skip_reason: Optional[str] = None,
    skip_code: Optional[str] = None,
    action: Optional[str] = None,
) -> None:
    """落库一条未真正执行的节点明细（节点忙 / 连接断开）。

    这类子任务不分配魔术号——它没有也不会有 MT5 订单，留个记录只为可追溯。
    skip_code：结构化跳过编码（见 signal_codes.SKIP_CODES），统计按它聚合。

    **死锁重试**：漏记会让主任务的节点命中数对不上（统计口径失真）。
    """
    try:
        async with SessionLocal() as s:
            s.add(
                GroupTaskDispatch(
                    task_id=task_id,
                    signal_id=signal_id,
                    group_id=group_id,
                    node_id=node_id,
                    symbol=symbol,
                    decided_vol=decided_vol,
                    action=action,
                    status=status,
                    skip_reason=skip_reason,
                    skip_code=skip_code,
                    dispatched_at=datetime.now(),
                    finished_at=datetime.now(),
                )
            )
            await s.flush()
            await _refresh_task_status(s, task_id)
            await _refresh_signal_status(s, signal_id)
            await s.commit()
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("record_skipped_dispatch failed: %s", e)


@retry_on_db_conflict
async def set_dispatch_status(
    dispatch_id: int, status: str, *, skip_reason: Optional[str] = None,
    sent_at: Optional[datetime] = None,
    skip_code: Optional[str] = None,
) -> Optional[dict]:
    """更新子任务状态（下发成功 / 失败）。终态时回传需要释放的节点占位。

    sent_at：服务端发包时刻，写入后成为跨节点唯一可比的时间轴。
    skip_code：结构化跳过编码（见 signal_codes.SKIP_CODES）。

    **死锁重试**：下发状态写丢会让子任务停在错误的阶段；整段写入在单个事务内。
    """
    try:
        async with SessionLocal() as s:
            row = await s.get(GroupTaskDispatch, dispatch_id)
            if not row:
                return None
            row.status = status
            if skip_reason:
                row.skip_reason = skip_reason
            if skip_code:
                row.skip_code = skip_code
            if sent_at is not None:
                row.sent_at = sent_at
            terminal = status in _TERMINAL
            if terminal:
                row.finished_at = datetime.now()
            await s.flush()
            await _refresh_task_status(s, row.task_id)
            # 信号整体状态只在子任务收口时才可能变化，非终态不必回查
            if terminal:
                await _refresh_signal_status(s, row.signal_id)
            await s.commit()
            return {
                "task_id": row.task_id,
                "released": _released(row) if terminal else [],
            }
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("set_dispatch_status failed: %s", e)
        return None


@retry_on_db_conflict
async def update_dispatch_result(
    *, node_id: str, result: dict, dispatch_id: Optional[int] = None,
    task_id: Optional[int] = None, signal_id: Optional[str] = None, opening_balance=None,
) -> Optional[dict]:
    """按节点回报更新子任务；未命中返回 None，命中返回 {released, task_ids}。

    定位优先级：子任务号（由回报里的 magic 反查，最精确）-> (主任务号, 节点) ->
    (信号号, 节点) 且仍在途，后两者兼容未上报魔术号的旧版节点客户端。

    注意：下单成功不等于任务完成。策略托管下首单成交只是进入 opened，
    真正的完成要等 magic 持仓全平后由 finish_subtask 收口；只有下单失败才直接终态。

    **死锁重试**：这里写 `opened_at`，而账户快照对账要求 `opened_at IS NOT NULL`
    才会兜底收口。这条路径一旦死锁，子任务既收不了口、也没法被对账捞回来。
    """
    success = bool(result.get("success"))
    now = datetime.now()
    try:
        async with SessionLocal() as s:
            stmt = select(GroupTaskDispatch).where(GroupTaskDispatch.node_id == node_id)
            if dispatch_id is not None:
                stmt = stmt.where(GroupTaskDispatch.id == dispatch_id)
            elif task_id is not None:
                stmt = stmt.where(GroupTaskDispatch.task_id == task_id)
            elif signal_id:
                stmt = stmt.where(
                    GroupTaskDispatch.signal_id == signal_id,
                    GroupTaskDispatch.status.in_(group_rules.SUBTASK_PENDING),
                )
            else:
                return None
            rows = (await s.execute(stmt.order_by(GroupTaskDispatch.id.asc()))).scalars().all()
            if not rows:
                return None
            released: list[tuple[str, str]] = []
            for row in rows:
                if row.status in _TERMINAL:
                    continue
                row.retcode = result.get("retcode")
                row.order_ticket = result.get("order") or result.get("ticket")
                if row.deal and row.deal != result.get("deal"):
                    row.opening_balance = None
                if (row.opening_balance is None and not (row.follow_settings_json or {}).get("application_id")
                        and success and not result.get("pending")
                        and result.get("deal") and result.get("retcode") in (10009, 10010)
                        and type(opening_balance) in (int, float) and isfinite(opening_balance)):
                    row.opening_balance = opening_balance
                row.deal = result.get("deal")
                row.price = result.get("price")
                row.error = result.get("error")
                # 时延埋点：节点上报的观测字段，缺失或非法都不影响交易逻辑
                for key, value in latency_marks.extract(result).items():
                    if value is not None:
                        setattr(row, key, value)
                if success:
                    row.status = "opened"
                    row.opened_at = row.opened_at or now
                    row.total_orders = max(row.total_orders, 1)
                    # 挂单成功只是挂上了并未成交，此时记在途挂单而不是持仓；
                    # 账户快照对账已把挂单计入存活判据，opened_at 照常写
                    if result.get("pending"):
                        row.pending_orders = max(row.pending_orders, 1)
                    else:
                        row.position_count = max(row.position_count, 1)
                    row.last_report_at = now
                else:
                    row.status = "failed"
                    row.finish_reason = "open_failed"
                    row.skip_code = signal_codes.SKIP_ERROR_MT5
                    row.finished_at = now
                    released.extend(_released(row))
            await s.flush()
            task_ids = {row.task_id for row in rows}
            for tid in task_ids:
                await _refresh_task_status(s, tid)
                await _refresh_task_totals(s, tid)
            for sid in {row.signal_id for row in rows}:
                await _refresh_signal_status(s, sid)
            await s.commit()
            return {"released": released, "task_ids": sorted(task_ids)}
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("group update_dispatch_result failed: %s", e)
        return None


@retry_on_db_conflict
async def mark_dispatches_closing(dispatch_ids: list[int]) -> None:
    """收到终止指令后把这些子任务标为 closing（等节点回报平仓完成）。

    终止意图同时落 stop_requested_at：服务重启或节点重连后据此补发终止指令，
    而不是把一个已经决定要停的子任务又恢复成继续跑。
    """
    if not dispatch_ids:
        return
    try:
        async with SessionLocal() as s:
            now = datetime.now()
            rows = (
                await s.execute(
                    select(GroupTaskDispatch).where(
                        GroupTaskDispatch.id.in_(dispatch_ids),
                        GroupTaskDispatch.status.notin_(tuple(_TERMINAL)),
                    )
                )
            ).scalars().all()
            for row in rows:
                row.status = "closing"
                row.stop_requested_at = row.stop_requested_at or now
            await s.flush()
            for tid in {row.task_id for row in rows}:
                await _refresh_task_status(s, tid)
            await s.commit()
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("mark_dispatches_closing failed: %s", e)


@retry_on_db_conflict
async def mark_dispatches_stop_source(
    dispatch_ids: list[int], source: str, *, force: bool = False,
) -> None:
    """记录「这次终止是谁发起的」；只覆盖还没写过来源的子任务。

    只在首次写入时赋值（`stop_source` 仍是 NULL 才写）：一个子任务只会被终止一次，
    先到先得 —— 后续的兜底路径（快照对账、强制收口）不该改写已有的来源标记。
    `force=True` 时不看旧值（系统内部收口要保证来源一定是这一类）。
    """
    if not dispatch_ids:
        return
    try:
        async with SessionLocal() as s:
            stmt = update(GroupTaskDispatch).where(
                GroupTaskDispatch.id.in_(dispatch_ids),
            )
            if not force:
                stmt = stmt.where(GroupTaskDispatch.stop_source.is_(None))
            await s.execute(
                stmt.values(stop_source=str(source or "")[:24])
            )
            await s.commit()
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("mark_dispatches_stop_source failed: %s", e)


@retry_on_db_conflict
async def record_leader_stop_event(
    *, task_id: int, node_id: str, magic: Optional[int],
    message: str, detail: Optional[dict] = None,
    event_type: str = "leader_stop",
) -> None:
    """落一条「被带单员连带终止」的事件流记录。

    与普通 close_all 事件分开：跟单员需要一眼看出「不是我平掉的，是主人停的」。
    `event_type="leader_cancel"`：主节点撤掉限价挂单、跟单节点同步撤单（不平仓）。
    """
    try:
        async with SessionLocal() as s:
            s.add(
                GroupTaskEvent(
                    task_id=task_id,
                    node_id=node_id,
                    magic=magic,
                    event_type=event_type,
                    message=str(message or "")[:255],
                    detail_json=detail if isinstance(detail, dict) else None,
                )
            )
            await s.commit()
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("record_leader_stop_event failed: %s", e)


async def _locate_dispatch(
    session, *, node_id: str, dispatch_id: Optional[int], task_id: Optional[int],
):
    """按子任务号（优先）或 (主任务号, 节点) 定位子任务行。"""
    stmt = select(GroupTaskDispatch).where(GroupTaskDispatch.node_id == node_id)
    if dispatch_id is not None:
        stmt = stmt.where(GroupTaskDispatch.id == dispatch_id)
    elif task_id is not None:
        stmt = stmt.where(GroupTaskDispatch.task_id == task_id)
    else:
        return None
    return (
        await session.execute(stmt.order_by(GroupTaskDispatch.id.asc()).limit(1))
    ).scalar_one_or_none()


async def task_strategy_id(task_id: int) -> Optional[str]:
    """子任务所属主任务绑定的策略 ID（手动单消费要用）。"""
    tid = _int_or_none(task_id)
    if tid is None:
        return None
    try:
        async with SessionLocal() as s:
            row = await s.get(GroupSignalTask, tid)
            if row is None:
                return None
            sid = str(row.strategy_id or "").strip()
            return sid or None
    except Exception as e:  # noqa: BLE001
        logger.warning("task_strategy_id failed %s: %s", tid, e)
        return None


@retry_on_db_conflict
async def consume_manual_scatter(strategy_id: str, rule_type: int) -> bool:
    """把策略配置里的手动分散仓摘掉：挂出即消费，一次信号只发一次。

    客户的要求：手动单触发完成一次之后，后续就从参数里面删除，
    下一次信号得等客户重新设置（重新敲数字）。

    这里做的是**字面删除**：`config_json` 里那条规则的 `manual_scatter`
    整块去掉。配置版本 +1，后续信号拿到的快照自然不带手动单。

    幂等：已经摘掉（或本来就没配）时返回 False，不重复改版本。
    """
    sid = str(strategy_id or "").strip()
    rt = int(rule_type or 0)
    if not sid or rt not in (1, 2):
        return False
    try:
        async with SessionLocal() as s:
            row = await s.get(TradingStrategy, sid)
            if row is None:
                return False
            rules = list(row.config_json or [])
            changed = False
            out: list = []
            for raw in rules:
                if not isinstance(raw, dict):
                    out.append(raw)
                    continue
                if int(raw.get("type") or 0) != rt:
                    out.append(raw)
                    continue
                block = raw.get("manual_scatter")
                if not isinstance(block, dict) or not block.get("enabled"):
                    out.append(raw)
                    continue
                new_rule = dict(raw)
                new_rule.pop("manual_scatter", None)
                out.append(new_rule)
                changed = True
            if not changed:
                return False
            row.config_json = out
            row.config_version = int(row.config_version or 0) + 1
            await s.commit()
            logger.info(
                "strategy %s manual scatter consumed (rule type %s), version %s",
                sid, rt, row.config_version,
            )
            return True
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("consume_manual_scatter failed %s: %s", sid, e)
        return False


@retry_on_db_conflict
async def consume_price_levels(strategy_id: str) -> bool:
    """把策略配置里的指定价加仓档位摘掉：下发一次即消费。

    客户的要求：指定价加仓**交付给节点一次之后**，指定价的参数配置就从
    配置里删掉。节点拿到的是交付那一刻的快照（v1），照它执行；配置这边
    摘掉后（v2），前端与后续信号都不再带指定价。

    这里做的是**删整档 + 后续档位上移**（口径见
    `strategy_templates.strip_price_levels`，与前端 `removeBatchLevel` 一致）。

    幂等：已经摘掉（或本来就没配）时返回 False，不重复改版本。

    调用点有两个（都是「真正把配置交付给节点」的那一刻）：
    - `group_dispatcher._dispatch_group`：新任务下发生效（`strategy_start`）；
    - `strategies._hot_push_running_snapshot`：保存热推生效（`strategy_update`）。

    两个路径都要挂：指定价档位既可能随新任务下发，也可能随客户保存时的
    热推改到在跑任务上（存量任务还在跑时保存，就是走热推）。

    本函数本身不判开关，开关判断在 `consume_price_levels_with_cache` 里
    （那是两条路径唯一的公共入口）。
    """
    sid = str(strategy_id or "").strip()
    if not sid:
        return False
    try:
        async with SessionLocal() as s:
            row = await s.get(TradingStrategy, sid)
            if row is None:
                return False
            rules = list(row.config_json or [])
            out, changed = strategy_templates.strip_price_levels(rules)
            if not changed:
                return False
            row.config_json = out
            row.config_version = int(row.config_version or 0) + 1
            await s.commit()
            logger.info(
                "strategy %s price levels consumed, version %s",
                sid, row.config_version,
            )
            return True
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("consume_price_levels failed %s: %s", sid, e)
        return False


async def consume_price_levels_with_cache(
    store, strategy_id: str, *, notify: bool = False,
) -> bool:
    """摘掉指定价档位 + 刷新 Redis 缓存（+ 通知前端刷新）。

    摘除改的是库里的 `config_json`，但分发时读策略的权威入口是 Redis 缓存
    （见 group_dispatcher 的 store.get_strategy），所以必须一起刷新，否则
    下一条信号还会带上刚被摘掉的指定价档位。

    `notify=True` 时广播 `strategy_config_changed`，前端据此自动重拉策略
    列表——客户在页面上立刻看到摘除后的配置，不必手动刷新页面。

    **受开关控制**：`consume_price_level_enabled` 关闭时直接返回 False，
    不摘除任何档位（指定价会一直留在配置里，每次下发都带上）。
    开关可在配置页随时改，无需重启、无需发版。
    """
    sid = str(strategy_id or "").strip()
    if not sid:
        return False
    if not await _consume_price_level_switch_on(store):
        return False
    if not await consume_price_levels(sid):
        return False
    try:
        from . import strategy_service

        await strategy_service.reload_strategy_cache(store, sid)
        if notify:
            from .connections import manager

            await manager.broadcast_admin({
                "type": "strategy_config_changed",
                "data": {"strategy_id": sid},
            })
        return True
    except Exception as e:  # noqa: BLE001
        # 摘除已经落库了（配置已干净），只是缓存没刷上：记日志即可，
        # 下次读缓存拿到旧值也只是多带一次指定价，不会出错。
        logger.warning("refresh price level cache failed %s: %s", sid, e)
        return True


async def _consume_price_level_switch_on(store) -> bool:
    """读「下发即消费」开关；读取失败时按开启处理（保持既有行为）。

    读失败就摘除是更安全的默认：摘除最多让客户少配一档（可再加回来），
    而不摘除会让指定价反复下单。
    """
    try:
        from . import system_settings

        return await system_settings.is_consume_price_level_enabled(store)
    except Exception as e:  # noqa: BLE001
        logger.warning("read consume price level switch failed: %s", e)
        return True


@retry_on_db_conflict
async def record_strategy_progress(
    *, node_id: str, data: dict,
    dispatch_id: Optional[int] = None, task_id: Optional[int] = None,
) -> bool:
    """节点策略执行上报：更新子任务实时快照，状态变更事件另外落事件流。

    纯行情心跳（event 为空或 heartbeat）只刷新快照字段，不写事件表，
    避免长周期任务把 group_task_event 写爆。

    **死锁重试**：这是死锁最高发的路径（线上 24 小时内 9000+ 次）——
    多个节点的策略心跳同时落库时会交叉加锁。丢一次心跳本身不致命，
    但它顺带写的 `opened_at` / 状态推进一旦丢了，对账兜底就再也够不着这个子任务。
    """
    event_type = str(data.get("event") or "").strip()
    try:
        async with SessionLocal() as s:
            row = await _locate_dispatch(
                s, node_id=node_id, dispatch_id=dispatch_id, task_id=task_id,
            )
            if not row:
                return False
            task_id = row.task_id

            now = datetime.now()
            row.last_report_at = now
            phase = str(data.get("phase") or "").strip()
            if group_rules.can_apply_phase(row.status, phase):
                row.status = phase
            if _num(data.get("position_count")) is not None:
                row.position_count = int(data["position_count"])
            if _num(data.get("pending_orders")) is not None:
                row.pending_orders = int(data["pending_orders"])
            if _num(data.get("add_count")) is not None:
                row.add_count = int(data["add_count"])
            # 各规则已开笔数（按规则类型分开）：前端校验「上限不能低于已开笔数」
            # 的依据。心跳也要刷——加仓是随时可能发生的
            add_counts = data.get("add_counts")
            if isinstance(add_counts, dict) and add_counts:
                row.add_counts_json = {
                    str(int(k)): int(v) for k, v in add_counts.items()
                    if _num(v) is not None
                }
            # 加仓进度（当前第几批 / 还能再加几笔 / 下一批参数）：
            # 前端展示「加到第几批第几仓」的唯一来源
            add_progress = data.get("add_progress")
            if isinstance(add_progress, dict) and add_progress:
                row.add_progress_json = {
                    str(k): v for k, v in add_progress.items()
                    if isinstance(v, dict)
                }
            if _num(data.get("total_orders")) is not None:
                row.total_orders = int(data["total_orders"])
            if _num(data.get("total_volume")) is not None:
                row.total_volume = float(data["total_volume"])
            if _num(data.get("profit")) is not None:
                row.realized_profit = float(data["profit"])
            if event_type == "open" and row.opened_at is None:
                row.opened_at = now
                order = data.get("last_order") or {}
                row.order_ticket = order.get("ticket") or row.order_ticket
                row.price = order.get("price") if order.get("price") is not None else row.price
            # 网格运行态只在非心跳事件里落库：触发状态 / 平移量 / 当前网格线，
            # 供节点重连后原样恢复；心跳不写，避免把库打爆
            runtime = data.get("runtime")
            if event_type and event_type != "heartbeat" and isinstance(runtime, dict):
                row.runtime_json = runtime

            if event_type and event_type != "heartbeat":
                order = data.get("last_order") or {}
                detail = data.get("detail")
                ticket = order.get("ticket")
                # 没有票号的是日志（如越过止盈暂不开仓），不是关联订单；
                # 持仓/累计手数/盈亏仍刷新子任务快照，但不写进事件行，避免看起来像一笔仓。
                is_order = ticket is not None
                s.add(
                    GroupTaskEvent(
                        task_id=task_id,
                        node_id=node_id,
                        magic=row.magic,
                        event_type=event_type[:16],
                        symbol=data.get("symbol"),
                        action=data.get("action"),
                        volume=_num(order.get("volume")) or _num(data.get("volume")),
                        price=_num(order.get("price")),
                        order_ticket=ticket,
                        position_count=_int_or_none(data.get("position_count")) if is_order else None,
                        total_volume=_num(data.get("total_volume")) if is_order else None,
                        profit=_num(data.get("profit")) if is_order else None,
                        # 开单原因（人读）与计算依据（结构化）由节点在下单时一并上报
                        message=(str(data["message"])[:255] if data.get("message") else None),
                        detail_json=detail if isinstance(detail, dict) else None,
                    )
                )
                # 入场明细回填：把这一笔的手数 / 成交价落到对应的入场行
                if is_order:
                    await _update_entry_legs(
                        s, task_id=task_id, node_id=node_id, magic=row.magic,
                        event_type=event_type, detail=detail, order=order,
                    )

            await s.flush()
            await _refresh_task_status(s, task_id)
            await _refresh_task_totals(s, task_id)
            await s.commit()
            return True
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("record_strategy_progress failed: %s", e)
        return False


async def _update_entry_legs(
    session, *, task_id: int, node_id: str, magic: Optional[int],
    event_type: str, detail: Optional[dict], order: dict,
) -> None:
    """节点回报成交后，把手数 / 成交价回填到对应的入场明细行。

    匹配规则（从窄到宽，先命中先算）：
    1. `detail.level_index` 有值 → 匹配该规则下的第 N 档；
    2. 事件是首仓（open）→ 匹配 seq=0；
    3. 都没有 → 退化成「该任务下还没填过手数的第一条」（兜底）。

    回填是**尽力而为**：匹配不上就跳过，绝不影响交易逻辑。
    """
    if not isinstance(detail, dict):
        detail = {}
    volume = _num(order.get("volume")) or _num(detail.get("volume"))
    price = _num(order.get("price")) or _num(detail.get("price"))
    if volume is None and price is None:
        return

    stmt = select(SignalEntryLeg).where(SignalEntryLeg.task_id == task_id)
    if magic is not None:
        stmt = stmt.where(
            or_(
                SignalEntryLeg.magic == magic,
                SignalEntryLeg.magic.is_(None),
            )
        )
    rows = (await session.execute(stmt)).scalars().all()
    if not rows:
        return

    level_index = _int_or_none(detail.get("level_index"))
    rule_type = _int_or_none(detail.get("rule_type"))
    target: Optional[SignalEntryLeg] = None
    if level_index is not None:
        for r in rows:
            if r.level_index == level_index and (
                rule_type is None or r.rule_type == rule_type
            ):
                target = r
                break
    if target is None and event_type == "open":
        for r in rows:
            if r.seq == 0:
                target = r
                break
    if target is None:
        for r in rows:
            if r.volume is None and r.price is None:
                target = r
                break
    if target is None:
        return

    if magic is not None and target.magic is None:
        target.magic = magic
    if node_id and not target.node_id:
        target.node_id = node_id
    if volume is not None:
        target.volume = volume
    if price is not None:
        target.price = price
    ticket = _int_or_none(order.get("ticket"))
    if ticket is not None and target.order_ticket is None:
        target.order_ticket = ticket


@retry_on_db_conflict
async def record_strategy_update_ack(
    *, node_id: str, data: dict,
    dispatch_id: Optional[int] = None, task_id: Optional[int] = None,
) -> bool:
    """节点回执：热推配置的逐字段结论落成一条任务事件。

    事件类型固定为 strategy_update，结论放在 detail_json 里：
    {"kind": "strategy_update", "result": ..., "fields": [...]}
    前端据此渲染「生效 / 部分生效 / 被拒」。
    """
    result = str(data.get("result") or "applied").strip().lower() or "applied"
    fields = data.get("fields")
    fields = fields if isinstance(fields, list) else []
    config_version = _int_or_none(data.get("config_version"))
    try:
        async with SessionLocal() as s:
            row = await _locate_dispatch(
                s, node_id=node_id, dispatch_id=dispatch_id, task_id=task_id,
            )
            if not row:
                return False
            task_id = row.task_id

            messages = [
                str(f.get("message") or "").strip() for f in fields
                if isinstance(f, dict) and str(f.get("message") or "").strip()
            ]
            if result == "applied":
                summary = "配置已生效"
            elif result == "rejected":
                summary = "配置被拒绝"
            else:
                summary = "配置部分生效"
            if messages:
                summary = f"{summary}：" + "；".join(messages)[:180]

            s.add(
                GroupTaskEvent(
                    task_id=task_id,
                    node_id=node_id,
                    magic=row.magic,
                    event_type="strategy_update",
                    symbol=None,
                    action=None,
                    volume=None,
                    price=None,
                    order_ticket=None,
                    position_count=row.position_count,
                    total_volume=row.total_volume,
                    profit=None,
                    message=summary[:255],
                    detail_json={
                        "kind": "strategy_update",
                        "result": result,
                        "config_version": config_version,
                        "fields": fields,
                        # 加仓进度：用户刚改完配置就能看到「加到第几批、还能再加几笔」
                        "progress": data.get("progress")
                        if isinstance(data.get("progress"), dict) else {},
                    },
                )
            )
            await s.flush()
            await s.commit()
            return True
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("record_strategy_update_ack failed: %s", e)
        return False


@retry_on_db_conflict
async def finish_subtask(
    *, node_id: str, data: dict,
    dispatch_id: Optional[int] = None, task_id: Optional[int] = None,
) -> Optional[dict]:
    """节点上报策略结束。

    只有确认 magic 名下已无持仓才算收口。节点报回 stop_failed / detached / faulted
    或带上 residual_positions 时，说明持仓还在：落非终态、保留节点占位，等它真正
    平干净（或被账户快照对账确认已无持仓）再释放。

    返回 {task_id, task_status, released}，released 是需要释放的节点占位。

    **死锁重试**：这是收口的唯一入口，一旦撞上死锁，节点占位就不会被释放，
    该节点在分组内再也接不到新任务（线上真实故障）。整段写入在单个事务内，
    死锁回滚后重跑是安全的。
    """
    status = str(data.get("status") or "done").strip().lower()
    residual = _int_or_none(data.get("residual_positions")) or 0
    if status not in _TERMINAL and status not in _STUCK:
        status = "done"
    if status in _TERMINAL and residual > 0:
        # 自报终态却还留着持仓：以持仓为准，按未收口处理
        status = "stop_failed"
    stuck = status in _STUCK
    try:
        async with SessionLocal() as s:
            row = await _locate_dispatch(
                s, node_id=node_id, dispatch_id=dispatch_id, task_id=task_id,
            )
            if not row:
                return None
            task_id = row.task_id
            released = [] if stuck else _released(row)
            now = datetime.now()
            row.status = status
            reason = str(data.get("reason") or "positions_cleared")[:255]
            row.finish_reason = reason
            row.last_report_at = now
            row.residual_positions = residual
            if stuck:
                row.position_count = residual
            else:
                row.finished_at = now
                row.position_count = 0
            # 收口路径已连挂单一起撤，不论是否 stuck，在途挂单都归零
            row.pending_orders = 0
            if _num(data.get("total_orders")) is not None:
                row.total_orders = int(data["total_orders"])
            if _num(data.get("total_volume")) is not None:
                row.total_volume = float(data["total_volume"])
            if _num(data.get("realized_profit")) is not None:
                row.realized_profit = float(data["realized_profit"])
            if data.get("error"):
                row.error = str(data["error"])[:255]
            detail = data.get("detail")
            await _write_event_order_profits(
                s, task_id=task_id, node_id=node_id,
                profits=_parse_order_profits(data.get("order_profits")),
            )

            s.add(
                GroupTaskEvent(
                    task_id=task_id,
                    node_id=node_id,
                    magic=row.magic,
                    event_type="error" if stuck else "close_all",
                    symbol=data.get("symbol"),
                    position_count=residual,
                    total_volume=row.total_volume,
                    profit=row.realized_profit,
                    message=(
                        f"[{status}] 仍有 {residual} 笔持仓未平掉：{reason}"[:255]
                        if stuck else reason
                    ),
                    detail_json=detail if isinstance(detail, dict) else None,
                )
            )

            await s.flush()
            await _refresh_task_status(s, task_id)
            await _refresh_task_totals(s, task_id)
            task_status = (
                await s.execute(
                    select(GroupSignalTask.status).where(GroupSignalTask.task_id == task_id)
                )
            ).scalar_one_or_none()
            await _refresh_signal_status(s, row.signal_id)
            await s.commit()
            return {
                "task_id": task_id,
                "task_status": task_status,
                "released": released,
            }
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("finish_subtask failed: %s", e)
        return None


# 对账「有没有待对账的子任务」的短缓存：{node_id: (到期时刻, 是否存在)}。
# 账户快照 5 秒一份，同一节点两次快照之间几乎没有状态变化，重复查库纯属浪费。
_RECONCILE_PRESENCE_TTL = 2.0
_reconcile_presence: dict[str, tuple[float, bool]] = {}


def _watched_clause():
    """「需要对账的子任务」条件：运行中/卡住、开过仓、且不是空仓即收口的网格任务。

    预检与正式查询共用同一条件，预检为假时正式查询必然查不到行，语义不变。
    """
    return (
        GroupTaskDispatch.status.in_(group_rules.SUBTASK_RUNNING + group_rules.SUBTASK_STUCK),
        GroupTaskDispatch.opened_at.is_not(None),
        or_(
            GroupTaskDispatch.hold_when_empty.is_(False),
            GroupTaskDispatch.status.in_(group_rules.SUBTASK_STUCK),
        ),
    )


async def node_has_pending_subtasks(node_id: str) -> bool:
    """节点上是否还有待对账的子任务（与正式查询同条件，带 2 秒进程内缓存）。"""
    now = time.monotonic()
    cached = _reconcile_presence.get(node_id)
    if cached is not None and cached[0] > now:
        return cached[1]
    try:
        async with SessionLocal() as s:
            found = await s.scalar(
                select(GroupTaskDispatch.id).where(
                    GroupTaskDispatch.node_id == node_id, *_watched_clause(),
                ).limit(1)
            )
    except Exception:  # noqa: BLE001
        return True  # 查不了就当有，让正式查询按原逻辑处理
    exists = found is not None
    _reconcile_presence[node_id] = (now + _RECONCILE_PRESENCE_TTL, exists)
    return exists


@retry_on_db_conflict
async def reconcile_node_positions(
    node_id: str, magics: set[int],
    *, hits: dict[int, int] | None = None,
    confirm: int = RECONCILE_EMPTY_CONFIRM,
) -> list[dict]:
    """账户快照对账：节点上已无痕迹的运行中子任务，判定为已平仓并收口。

    这是 strategy_finished 的兜底——上报丢包或节点在监控启动前就平了仓时，
    单靠节点主动上报会让子任务永远停在 running，进而把该节点该品种锁死。
    只处理已经开过仓（opened_at 非空）的子任务，避免把刚下发还没成交的误判为完成。

    `magics` 由调用方按「持仓 ∪ 未成交挂单」汇总：限价开仓的任务在成交前只有挂单，
    漏掉挂单会让它在成交前就被收口。

    网格空仓是常态，正常运行时不据此收口；但已经停手、只等残仓被处理掉的子任务
    （STUCK）反过来必须靠这里收口，否则占位会一直挂着。

    默认要连续 `confirm` 轮快照都看不到该魔术号才收口。`hits` 由调用方跨轮持有；
    不传则本轮单独计数，confirm>1 时这一轮不会收口。
    返回 [{task_id, task_status, released}]，供调用方释放节点占位。
    """
    if not await node_has_pending_subtasks(node_id):
        return []
    finished: list[dict] = []
    # 连续缺失计数先在副本上算：死锁重试时不能让同一轮快照被计两次，
    # 否则 confirm=2 会被一轮快照骗过，把还可能有持仓的子任务提前收口。
    bucket = hits if hits is not None else {}
    counter = dict(bucket)
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupTaskDispatch).where(
                        GroupTaskDispatch.node_id == node_id,
                        *_watched_clause(),
                    )
                )
            ).scalars().all()
            if not rows:
                return []
            watched = {int(row.magic) for row in rows if row.magic is not None}
            confirmed = note_absent_magics(
                magics, watched, counter, confirm=confirm,
            )
            now = datetime.now()
            touched: dict[int, list[tuple[str, str]]] = {}
            for row in rows:
                if row.magic is None or int(row.magic) not in confirmed:
                    continue
                row.status = "done"
                row.finish_reason = "reconciled_no_position"
                row.position_count = 0
                row.pending_orders = 0
                row.residual_positions = 0
                row.finished_at = now
                row.last_report_at = now
                s.add(
                    GroupTaskEvent(
                        task_id=row.task_id,
                        node_id=node_id,
                        magic=row.magic,
                        event_type="close_all",
                        position_count=0,
                        message="账户快照中已无该魔术号持仓，自动收口",
                    )
                )
                touched.setdefault(row.task_id, []).extend(_released(row))
            if not touched:
                # 本轮没有可收口的子任务，但连续缺失计数要跨轮留住
                bucket.clear()
                bucket.update(counter)
                return []
            await s.flush()
            for tid in touched:
                await _refresh_task_status(s, tid)
                await _refresh_task_totals(s, tid)
            task_rows = (
                await s.execute(
                    select(GroupSignalTask.task_id, GroupSignalTask.status,
                           GroupSignalTask.signal_id)
                    .where(GroupSignalTask.task_id.in_(touched.keys()))
                )
            ).all()
            for _tid, _status, sid in task_rows:
                await _refresh_signal_status(s, sid)
            await s.commit()
            bucket.clear()
            bucket.update(counter)
            finished = [
                {"task_id": tid, "task_status": st, "released": touched.get(tid, [])}
                for tid, st, _sid in task_rows
            ]
            _reconcile_presence.pop(node_id, None)  # 有子任务收口，预检缓存作废
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("reconcile_node_positions failed: %s", e)
        return []
    return finished


@retry_on_db_conflict
async def force_finish_subtasks(
    dispatch_ids: list[int], *, reason: str, status: str = "failed",
    residual_positions: Optional[int] = None,
) -> Optional[dict]:
    """强制收口指定子任务（目标节点离线、无人平仓 / 人工终止）。

    status：终态。默认 `failed`（强制收口意味着「该做的没做到」）；
    「主节点撤单 -> 跟单节点撤单收口」这类正常结束传 `done`。
    residual_positions：done 收口时保留下来的持仓笔数（撤单同步 Case B：部分成交
    后撤剩余挂单，持仓仍在账户上）。为 None 时不动现有持仓数。
    返回 {released, task_ids}；released 是需要释放的节点占位。

    **死锁重试**：强制收口写丢 -> 子任务停在 running，节点占位不释放。
    """
    if not dispatch_ids:
        return {"released": [], "task_ids": []}
    status = str(status or "failed").strip().lower()
    if status not in _TERMINAL:
        status = "failed"
    # 撤单收口时在途挂单已撤干净，挂单数归零；持仓数按实际保留的笔数记，
    # 不能清零 —— 账户上还留着这几笔，对账要按它继续盯着（Case B）。
    try:
        async with SessionLocal() as s:
            now = datetime.now()
            rows = (
                await s.execute(
                    select(GroupTaskDispatch).where(
                        GroupTaskDispatch.id.in_(dispatch_ids),
                        GroupTaskDispatch.status.notin_(tuple(_TERMINAL)),
                    )
                )
            ).scalars().all()
            released: list[tuple[str, str]] = []
            for row in rows:
                released.extend(_released(row))
                row.status = status
                row.finish_reason = reason[:255]
                row.finished_at = now
                row.pending_orders = 0
                if status == "failed":
                    row.position_count = 0
                elif residual_positions is not None:
                    row.position_count = max(int(residual_positions or 0), 0)
            await s.flush()
            task_ids = {row.task_id for row in rows}
            for tid in task_ids:
                await _refresh_task_status(s, tid)
                await _refresh_task_totals(s, tid)
            for sid in {row.signal_id for row in rows}:
                await _refresh_signal_status(s, sid)
            await s.commit()
            return {"released": released, "task_ids": sorted(task_ids)}
    except Exception as e:  # noqa: BLE001
        raise_if_retryable(e)
        logger.warning("force_finish_subtasks failed: %s", e)
        return None


def _released(row: GroupTaskDispatch) -> list[tuple[str, str]]:
    """子任务进入终态后需要释放的 (分组, 节点) 占位。"""
    if row.group_id and row.node_id:
        return [(row.group_id, row.node_id)]
    return []


def _num(value: object) -> Optional[float]:
    try:
        if value is None:
            return None
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _int_or_none(value: object) -> Optional[int]:
    n = _num(value)
    return int(n) if n is not None else None


def _parse_order_profits(raw: object) -> dict[int, float]:
    """strategy_finished.order_profits -> {持仓票号: 已实现盈亏}。

    兼容 JSON 把 int key 转成字符串，以及 [{ticket, profit}] 列表。
    """
    pairs: list[tuple[object, object]] = []
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            pairs.append(
                (item.get("ticket") or item.get("position_id"), item.get("profit")),
            )
    out: dict[int, float] = {}
    for ticket, profit in pairs:
        tid = _int_or_none(ticket)
        pl = _num(profit)
        if tid is None or tid <= 0 or pl is None:
            continue
        out[tid] = round(pl, 2)
    return out


async def _write_event_order_profits(
    session, *, task_id: int, node_id: str, profits: dict[int, float],
) -> None:
    """把收口时的各票号已实现盈亏写回开仓/加仓等关联订单事件。"""
    if not profits:
        return
    rows = (
        await session.execute(
            select(GroupTaskEvent).where(
                GroupTaskEvent.task_id == task_id,
                GroupTaskEvent.node_id == node_id,
                GroupTaskEvent.order_ticket.in_(list(profits.keys())),
            )
        )
    ).scalars().all()
    for row in rows:
        if row.event_type == "close_all":
            continue
        ticket = _int_or_none(row.order_ticket)
        if ticket is None:
            continue
        pl = profits.get(ticket)
        if pl is not None:
            row.profit = pl


async def _refresh_task_totals(session, task_id: int) -> None:
    """把各子任务的下单数 / 手数 / 盈亏汇总到主任务。"""
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(GroupTaskDispatch.total_orders), 0),
                func.coalesce(func.sum(GroupTaskDispatch.total_volume), 0.0),
                func.coalesce(func.sum(GroupTaskDispatch.realized_profit), 0.0),
                func.min(GroupTaskDispatch.opened_at),
            ).where(GroupTaskDispatch.task_id == task_id)
        )
    ).first()
    if not row:
        return
    orders, volume, profit, opened_at = row
    values: dict = {
        "total_orders": int(orders or 0),
        "total_volume": float(volume or 0.0),
        "realized_profit": float(profit or 0.0),
    }
    if opened_at is not None:
        values["opened_at"] = opened_at
    await session.execute(
        update(GroupSignalTask).where(GroupSignalTask.task_id == task_id).values(**values)
    )


async def _refresh_task_status(session, task_id: int) -> None:
    """按当前子任务状态收口主任务状态。"""
    await ai_follow_runtime.complete_single_rounds(session, task_id)
    statuses = (
        await session.execute(
            select(GroupTaskDispatch.status).where(GroupTaskDispatch.task_id == task_id)
        )
    ).scalars().all()
    new_status = group_rules.aggregate_task_status(list(statuses))
    values: dict = {"status": new_status}
    if new_status not in group_rules.TASK_ACTIVE:
        values["finished_at"] = datetime.now()
    await session.execute(
        update(GroupSignalTask).where(GroupSignalTask.task_id == task_id).values(**values)
    )


async def _refresh_signal_status(session, signal_id: str) -> None:
    """按该信号下所有分组主任务的状态，收口 signal_history 的整体状态。"""
    statuses = (
        await session.execute(
            select(GroupSignalTask.status).where(GroupSignalTask.signal_id == signal_id)
        )
    ).scalars().all()
    if not statuses:
        return
    if any(st in group_rules.TASK_ACTIVE for st in statuses):
        return
    # partial 本身就是“部分成功”，信号整体也应是 partial，不能被计为全成
    has_partial = any(st == "partial" for st in statuses)
    has_done = any(st == "done" for st in statuses)
    has_failed = any(st == "failed" for st in statuses)
    if has_partial or (has_done and has_failed):
        new_status = "partial"
    elif has_done:
        new_status = "done"
    elif has_failed:
        new_status = "failed"
    else:
        new_status = "done"  # 全部 skipped：处理已结束，只是无人成交
    await session.execute(
        update(SignalHistory).where(SignalHistory.signal_id == signal_id).values(status=new_status)
    )


def _dispatch_row(d: GroupTaskDispatch, node_name: Optional[str]) -> dict:
    return {
        "id": d.id,
        "node_id": d.node_id,
        "node_name": node_name,
        "symbol": d.symbol,
        "decided_vol": d.decided_vol,
        "status": d.status,
        "skip_reason": d.skip_reason,
        "retcode": d.retcode,
        "order": d.order_ticket,
        "deal": d.deal,
        "price": d.price,
        "error": d.error,
        "magic": d.magic,
        "position_count": d.position_count,
        "pending_orders": d.pending_orders,
        "add_count": d.add_count,
        "total_orders": d.total_orders,
        "total_volume": d.total_volume,
        "realized_profit": d.realized_profit,
        "finish_reason": d.finish_reason,
        "stop_source": d.stop_source,
        "dispatched_at": d.dispatched_at.timestamp() if d.dispatched_at else None,
        "opened_at": d.opened_at.timestamp() if d.opened_at else None,
        "last_report_at": d.last_report_at.timestamp() if d.last_report_at else None,
        "finished_at": d.finished_at.timestamp() if d.finished_at else None,
        # —— 时延埋点 ——
        "sent_at": d.sent_at.timestamp() if d.sent_at else None,
        "queued_ms": d.queued_ms,
        "order_to_fill_ms": d.order_to_fill_ms,
    }


def _task_row(t: GroupSignalTask, dispatches: list[dict]) -> dict:
    return {
        "task_id": t.task_id,
        "signal_id": t.signal_id,
        "group_id": t.group_id,
        "group_name": t.group_name,
        "created_at": t.created_at.timestamp() if t.created_at else None,
        "action": t.action,
        "symbol": t.symbol,
        "volume": t.volume,
        "sl": t.sl,
        "tp": t.tp,
        "comment": t.comment,
        "source_ip": t.source_ip,
        "raw_payload": t.raw_payload,
        "strategy_id": t.strategy_id,
        "strategy_name": t.strategy_name,
        "dispatch_mode": t.dispatch_mode,
        "payload": t.payload_json,
        "node_ids": t.node_ids_json or [],
        "node_count": t.node_count,
        "status": t.status,
        "skip_reason": t.skip_reason,
        "total_orders": t.total_orders,
        "total_volume": t.total_volume,
        "realized_profit": t.realized_profit,
        "opened_at": t.opened_at.timestamp() if t.opened_at else None,
        "finished_at": t.finished_at.timestamp() if t.finished_at else None,
        "dispatches": dispatches,
    }


async def recent_group_signals(
    group_id: str, page: int = 1, page_size: int = 20,
    node_names: Optional[dict[str, str]] = None,
    status: Optional[str] = None,
    signal_id: Optional[str] = None,
) -> dict:
    """分页读取某分组的信号主任务（含各节点处理明细）。

    status=\"active\" 时仅返回进行中主任务（pending/dispatching/running）。
    signal_id 非空时再按信号编号精确过滤（监听日志跳转用）。
    """
    page = max(1, page)
    page_size = max(1, min(page_size, 100))
    offset = (page - 1) * page_size
    names = node_names or {}
    filters = [GroupSignalTask.group_id == group_id]
    if status == "active":
        filters.append(GroupSignalTask.status.in_(group_rules.TASK_ACTIVE))
    sid = (signal_id or "").strip()
    if sid:
        filters.append(GroupSignalTask.signal_id == sid)
    try:
        async with SessionLocal() as s:
            total = (
                await s.execute(
                    select(func.count())
                    .select_from(GroupSignalTask)
                    .where(*filters)
                )
            ).scalar_one()
            rows = (
                await s.execute(
                    select(GroupSignalTask)
                    .where(*filters)
                    .order_by(GroupSignalTask.task_id.desc())
                    .offset(offset)
                    .limit(page_size)
                )
            ).scalars().all()

            task_ids = [r.task_id for r in rows]
            by_task: dict[int, list[dict]] = {tid: [] for tid in task_ids}
            if task_ids:
                disp_rows = (
                    await s.execute(
                        select(GroupTaskDispatch)
                        .where(GroupTaskDispatch.task_id.in_(task_ids))
                        .order_by(GroupTaskDispatch.id.asc())
                    )
                ).scalars().all()
                for d in disp_rows:
                    by_task.setdefault(d.task_id, []).append(
                        _dispatch_row(d, names.get(d.node_id))
                    )

            return {
                "items": [_task_row(t, by_task.get(t.task_id, [])) for t in rows],
                "total": total,
                "page": page,
                "page_size": page_size,
            }
    except Exception as e:  # noqa: BLE001
        logger.warning("recent_group_signals failed: %s", e)
        return {"items": [], "total": 0, "page": page, "page_size": page_size}


async def count_by_group() -> dict[str, int]:
    """各分组已处理的信号主任务数（供分组列表的「信号」列展示）。"""
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupSignalTask.group_id, func.count())
                    .group_by(GroupSignalTask.group_id)
                )
            ).all()
            return {gid: int(cnt) for gid, cnt in rows}
    except Exception as e:  # noqa: BLE001
        logger.warning("count_by_group failed: %s", e)
        return {}


async def count_active_by_group() -> dict[str, int]:
    """各分组进行中的主任务数（pending/dispatching/running）。"""
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupSignalTask.group_id, func.count())
                    .where(GroupSignalTask.status.in_(group_rules.TASK_ACTIVE))
                    .group_by(GroupSignalTask.group_id)
                )
            ).all()
            return {gid: int(cnt) for gid, cnt in rows}
    except Exception as e:  # noqa: BLE001
        logger.warning("count_active_by_group failed: %s", e)
        return {}


def _event_row(e: GroupTaskEvent) -> dict:
    return {
        "id": e.id,
        "task_id": e.task_id,
        "node_id": e.node_id,
        "magic": e.magic,
        "created_at": e.created_at.timestamp() if e.created_at else None,
        "event_type": e.event_type,
        "symbol": e.symbol,
        "action": e.action,
        "volume": e.volume,
        "price": e.price,
        "order_ticket": e.order_ticket,
        "position_count": e.position_count,
        "total_volume": e.total_volume,
        "profit": e.profit,
        "message": e.message,
        "detail": e.detail_json,
    }


def _synthetic_open_event(d: GroupTaskDispatch) -> Optional[dict]:
    """trade_result 只更新子任务快照、不写事件表；首单回报缺事件时补一条便于前端展示。"""
    if not d.order_ticket and not d.error and not d.finish_reason:
        return None
    if d.status == "failed" or d.finish_reason == "open_failed":
        event_type = "error"
    else:
        event_type = "open"
    ts = d.opened_at or d.finished_at or d.dispatched_at
    return {
        "id": 0,
        "task_id": d.task_id,
        "node_id": d.node_id,
        "magic": d.magic,
        "created_at": ts.timestamp() if ts else None,
        "event_type": event_type,
        "symbol": d.symbol,
        "action": None,
        "volume": d.decided_vol,
        "price": d.price,
        "order_ticket": d.order_ticket,
        "position_count": d.position_count if event_type == "open" else 0,
        "total_volume": d.total_volume or None,
        "profit": d.realized_profit if d.realized_profit else None,
        "message": d.error or d.finish_reason,
        "detail": None,
    }


async def list_dispatch_events(group_id: str, dispatch_id: int) -> Optional[list[dict]]:
    """读取某节点子任务的策略执行事件流（开仓 / 加仓 / 平仓等关联订单）。

    子任务不属于该分组时返回 None；否则返回按时间倒序（最新在前）的事件列表。
    """
    try:
        async with SessionLocal() as s:
            row = (
                await s.execute(
                    select(GroupTaskDispatch).where(
                        GroupTaskDispatch.id == dispatch_id,
                        GroupTaskDispatch.group_id == group_id,
                    )
                )
            ).scalar_one_or_none()
            if not row:
                return None
            events = (
                await s.execute(
                    select(GroupTaskEvent)
                    .where(
                        GroupTaskEvent.task_id == row.task_id,
                        GroupTaskEvent.node_id == row.node_id,
                    )
                    .order_by(GroupTaskEvent.id.desc())
                )
            ).scalars().all()
            items = [_event_row(e) for e in events]
            tickets = {e.order_ticket for e in events if e.order_ticket}
            # 首单回报若未进事件流，补一条挂到列表末尾（时间最早）
            if row.order_ticket and row.order_ticket not in tickets:
                syn = _synthetic_open_event(row)
                if syn:
                    items.append(syn)
            elif not items:
                syn = _synthetic_open_event(row)
                if syn:
                    items.append(syn)
            return items
    except Exception as e:  # noqa: BLE001
        logger.warning("list_dispatch_events failed: %s", e)
        return []
