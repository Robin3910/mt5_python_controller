"""主节点平仓 -> 跟单节点同步平仓。

## 为什么是「同步平仓」而不是「终止任务」

非网格策略（市价 / 限价开仓、AI 逆势加仓）在节点侧的既有语义是
**空仓即收口**：

- `node_client/market_hub._classify`：`hold_when_empty=False` 的订阅连续
  `empty_confirm` 轮读到空仓就发 `GONE`；
- `node_client/strategy_runner`：收到 `GONE` 先撤掉残留挂单，再
  `_finish("done", positions_cleared)`，任务结束；
- 服务端 `group_persist.reconcile_node_positions` 还有一层账户快照兜底。

所以「把仓位平掉」和「让任务结束」本来就是同一件事，服务器**不需要**
再补一刀 `strategy_stop`。更关键的是，`strategy_stop` 是「按 magic 全平 +
停监控」，做不出「主节点只平一笔、跟单节点也平一笔，任务继续跑」这种场景。

结论：这里只同步**平仓动作**（按 ticket 下发 `close`），任务是否结束交给
节点侧按空仓自然收口。

## 三块拼图

1. **感知**：持仓快照对比。上一轮基线里有、本轮没有了 -> 那一笔被平掉了。
   这是唯一能同时覆盖「手动在 MT5 里平」「券商止盈止损平」「系统平仓 API」
   三种来源的办法 —— 后两者我们没有事件可用。
2. **映射**：主节点与跟单节点在不同账户，ticket 各自独立。同一个 task 下，
   两侧各自的持仓按开仓时间排序，第 i 笔配对第 i 笔。
3. **执行**：`build_close_command(..., "ticket", ..., 跟单那一笔的 ticket)`。

## 方向性

只有**带单方自有节点**（`group.members`）上报的快照才会触发同步。跟单节点
自己的持仓变化不触发任何动作 —— 跟单员平仓不得影响带单员。

## 兜底

跟单节点离线导致 close 没执行成功时：close 立即入 `pending_stop` 队列等重连
补发；若主节点侧该任务已经彻底结束（无持仓、无挂单）而跟单节点仍有持仓，
再强制收口跟单子任务，避免留下僵尸任务占着节点占位。
"""
from __future__ import annotations

import logging
import secrets
import time
from typing import Optional

from . import group_persist, group_rules, strategy_templates
from .connections import manager
from .models import build_close_command
from .redis_store import RedisStore

logger = logging.getLogger(__name__)

# 下发 close 失败（节点离线）时，入队等重连补发的 TTL
_PENDING_CLOSE_TTL = 24 * 3600

# 同步平仓的 source 标记（审计 / 日志用，不进 stop_source —— 这不是「终止」）
PENDING_REASON = "leader_close_sync"
# 同步撤单写进子任务的 stop_source（前端据此展示「主节点撤单同步」）
PENDING_SOURCE = "leader_cancel"


def _cmd_id() -> str:
    """同步平仓的命令 ID（关联审计与节点回报）。"""
    return "lcs_" + format(int(time.time() * 1000), "x") + secrets.token_hex(2)


def _position_key(row: dict) -> tuple:
    """持仓排序键：按开仓时间，同一时刻再按 ticket 兜底保证顺序稳定。

    配对完全依赖这个顺序 —— 主节点第 i 笔对应跟单节点第 i 笔。时间精度不够时
    ticket 兜底能避免同一拍开出的多笔在两侧排出不同顺序。
    """
    try:
        opened = float(row.get("time") or 0)
    except (TypeError, ValueError):
        opened = 0.0
    try:
        ticket = int(row.get("ticket") or 0)
    except (TypeError, ValueError):
        ticket = 0
    return (opened, ticket)


def _positions_by_magic(positions: list) -> dict[int, list[dict]]:
    """按魔术号归集持仓，每组内部按开仓时间排序（配对用）。"""
    out: dict[int, list[dict]] = {}
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        try:
            magic = int(row.get("magic") or 0)
        except (TypeError, ValueError):
            continue
        if magic <= 0:
            continue
        out.setdefault(magic, []).append(row)
    for rows in out.values():
        rows.sort(key=_position_key)
    return out


KIND_POSITION = "position"
KIND_ORDER = "order"


def _snapshot_rows(positions: list) -> list[dict]:
    """把持仓精简成基线需要的字段（全量持仓太大，且我们只关心这几列）。"""
    out: list[dict] = []
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        magic = row.get("magic")
        if group_rules.subtask_id_from_magic(magic) is None:
            continue  # 不是 strategy 子任务的魔术号，不进基线
        out.append({
            "ticket": row.get("ticket"),
            "magic": magic,
            "symbol": row.get("symbol"),
            "type": row.get("type"),
            "volume": row.get("volume"),
            "time": row.get("time"),
            # 档位备注：跨节点配对同步平仓要靠它对齐主从（见 `_position_pair_key`）。
            # 缺这一列会让基线里的持仓行配不出档位键，只能回落位置配对。
            "comment": row.get("comment"),
            "kind": KIND_POSITION,
        })
    return out


def _order_rows(orders: list) -> list[dict]:
    """把在途挂单精简成基线需要的字段，`kind="order"`。

    挂单与持仓合并进同一条基线：撤单同步需要「上一轮挂了多少张」，而挂单
    消失既可能是成交（变成持仓）也可能是被撤 —— 需要两类行一起算净变化。
    """
    out: list[dict] = []
    for row in orders or []:
        if not isinstance(row, dict):
            continue
        magic = row.get("magic")
        if group_rules.subtask_id_from_magic(magic) is None:
            continue
        out.append({
            "ticket": row.get("ticket"),
            "magic": magic,
            "symbol": row.get("symbol"),
            "type": row.get("type"),
            "volume": row.get("volume"),
            "time": row.get("time"),
            "kind": KIND_ORDER,
        })
    return out


def _lost_tickets(baseline: list[dict], current: list[dict]) -> set[int]:
    """上一轮有、本轮没有的**持仓** ticket（即被平掉的那些）。

    只认 `kind == "position"`：挂单从账本里消失不代表仓位被平（限价单撤回
    或被成交都不是平仓），把它算成平仓会把撤单误当成平仓下发给跟单节点。
    没有 kind 字段的旧基线行按持仓处理（兼容升级前的存量基线）。
    """
    alive = set()
    for row in current:
        try:
            alive.add(int(row.get("ticket") or 0))
        except (TypeError, ValueError):
            continue
    lost: set[int] = set()
    for row in baseline:
        if str(row.get("kind") or KIND_POSITION) != KIND_POSITION:
            continue
        try:
            ticket = int(row.get("ticket") or 0)
        except (TypeError, ValueError):
            continue
        if ticket and ticket not in alive:
            lost.add(ticket)
    return lost


def _count_by_magic(rows: list[dict], kind: str) -> dict[int, int]:
    out: dict[int, int] = {}
    for row in rows or []:
        if str(row.get("kind") or KIND_POSITION) != kind:
            continue
        magic = _int(row.get("magic"))
        if magic is None:
            continue
        out[magic] = out.get(magic, 0) + 1
    return out


def _order_book(rows: list[dict]) -> dict[str, dict]:
    """把挂单行压成 `{magic: {"count": n, "tickets": [...]}}` 形式的挂单基线。

    与持仓基线分开存的原因见 `RedisStore.get_leader_order_book`。
    """
    out: dict[str, dict] = {}
    for row in rows or []:
        if str(row.get("kind") or KIND_POSITION) != KIND_ORDER:
            continue
        magic = _int(row.get("magic"))
        if magic is None:
            continue
        key = str(magic)
        item = out.setdefault(key, {"count": 0, "tickets": []})
        item["count"] = int(item["count"]) + 1
        ticket = _int(row.get("ticket"))
        if ticket is not None:
            item["tickets"].append(ticket)
    return out


def _order_book_counts(rows: list[dict]) -> dict[int, int]:
    """本轮挂单行按 magic 归集（只取 kind=order）。"""
    return _count_by_magic(rows, KIND_ORDER)


async def _leader_groups_of(store: RedisStore, node_id: str) -> list[dict]:
    """该节点作为**带单方自有成员**参与、且开启了同步平仓的分组。

    只返回 `stop_cascade_enabled` 为真、且节点在 `members` 里的分组。
    节点可能是某个分组的跟单成员（在 `followers` 里），那种分组必须排除 ——
    跟单员的持仓变化不触发任何同步动作。

    账户快照每 5 秒一份、每个在线节点都会走这里，所以优先走「节点 -> 分组」
    反向索引；索引未命中时回落到全量扫描（存量缓存要等分组下次写入才建索引，
    这个回退是上线过渡期和索引异常时的正确性兜底）。
    """
    candidates = await store.groups_led_by(node_id)
    if not candidates:
        candidates = await store.all_groups()
    out: list[dict] = []
    for group in candidates:
        if not isinstance(group, dict):
            continue
        if not group.get("stop_cascade_enabled", True):
            continue
        members = {
            str(m.get("node_id") or "").strip()
            for m in (group.get("members") or [])
            if isinstance(m, dict)
        }
        if node_id not in members:
            continue
        followers = [
            f for f in (group.get("followers") or [])
            if isinstance(f, dict) and f.get("node_id")
        ]
        if not followers:
            continue
        out.append(group)
    return out


async def _send_close_to_node(store: RedisStore, node_id: str, ticket: int,
                              signal_id: str) -> str:
    """给节点下发一笔按 ticket 的平仓；返回 sent / queued。"""
    cmd = build_close_command(signal_id, "ticket", None, ticket)
    if await manager.send_to_node(node_id, cmd):
        return "sent"
    # 节点离线：入队等重连补发（与手动终止共用同一条队列）
    await store.push_pending_stop(node_id, cmd, _PENDING_CLOSE_TTL)
    return "queued"


def _is_limit_risk_sized(snapshot: object) -> bool:
    """该子任务的策略快照是否为 tpl_2「以损定量 + 限价开仓」。

    只有这种任务会在信号时把整批单一次性挂成限价等成交；撤单同步只对它有意义。
    """
    if not isinstance(snapshot, dict):
        return False
    rule = strategy_templates.pick_risk_sized_rule(snapshot.get("rules"))
    return bool(rule) and strategy_templates.is_limit_entry(rule)


async def _detect_pending_cancelled(
    store: RedisStore, node_id: str, current: list[dict],
    *, positions: list[dict],
) -> set[int]:
    """基于**挂单基线记忆**检出「主节点的限价挂单被撤光」。

    为什么不用「本轮净减少」：挂单消失的那一轮，持仓基线里的挂单行也一起
    被覆盖成空 —— 下一轮再对比就看不出「曾经挂过单」。用户手动撤单恰好
    撞在这个窗口里，撤单检出就永远不触发（跟单节点的挂单留在盘上）。

    这里用一份**独立的挂单基线**（`leader_order_book`）记住每个魔术号
    曾经挂过多少张：
    - 基线里记着 N 张，本轮一张都没有 -> 挂单被撤光 -> 撤单；
    - 本轮还剩几张 -> 只是部分撤单，继续等（但要记住撤过，等它归零时才算）。

    成交不会被误判：成交会让持仓 +1、挂单等量减少，本轮仍有挂单时
    继续等；只有「挂单归零 **且** 持仓没有相应增加」才判撤单。

    返回已确认撤单的 magic 集合。
    """
    book = await store.get_leader_order_book(node_id)
    cur_counts = _order_book_counts(current)
    cur_pos = _count_by_magic(positions, KIND_POSITION)
    confirmed: set[int] = set()
    next_book: dict[str, dict] = {}
    prev_book = book or {}

    for key, prev in prev_book.items():
        try:
            magic = int(key)
        except (TypeError, ValueError):
            continue
        prev_count = int((prev or {}).get("count") or 0)
        if prev_count <= 0:
            continue
        cur = int(cur_counts.get(magic, 0))
        pos_now = int(cur_pos.get(magic, 0))
        pos_prev = int((prev or {}).get("position_count") or 0)
        if cur >= prev_count:
            # 挂单还在（数量没少）：不是撤单，继续记住基线。
            next_book[key] = {
                "count": cur,
                "tickets": list((prev or {}).get("tickets") or []),
                "position_count": pos_now,
            }
            continue
        # 挂单比基线少了：可能是撤单，也可能是成交（成交 → 持仓 +1）。
        filled = max(pos_now - pos_prev, 0)
        lost = prev_count - cur
        cancelled = lost - filled
        if cancelled <= 0:
            # 减少量能被持仓增长解释 -> 是成交，不是撤单。继续等。
            next_book[key] = {
                "count": cur,
                "tickets": list((prev or {}).get("tickets") or []),
                "position_count": pos_now,
            }
            continue
        if cur > 0:
            # 部分撤单：还剩几张挂单在盘上。等它们也归零再确认 ——
            # 但要把「撤过几张」记下来，避免下一轮基线被覆盖后忘了。
            next_book[key] = {
                "count": cur,
                "tickets": list((prev or {}).get("tickets") or []),
                "position_count": pos_now,
                "cancelled": int((prev or {}).get("cancelled") or 0) + cancelled,
            }
            continue
        # 挂单归零，且减少量无法用成交解释 -> 撤单。
        # 不写进 next_book：这一批挂单已经结束，下一轮不该再检出同一批。
        confirmed.add(magic)

    # 本轮仍挂着的单：记进基线。已经确认撤单的魔术号若又挂上了新的单
    # （策略重新挂单），也要能重新跟踪 —— 否则新挂的单被撤掉时检不出来。
    for magic, cnt in cur_counts.items():
        key = str(magic)
        if key in next_book:
            continue
        next_book[key] = {
            "count": cnt,
            "tickets": [],
            "position_count": int(cur_pos.get(magic, 0)),
        }

    await store.set_leader_order_book(node_id, next_book)
    return confirmed


_PARTIAL_CANCEL_REASON = "leader_partial_cancel"


def _normalize_cancel_comment(comment: object, *, owner_task_id: int | None = None) -> str:
    """把挂单备注归一化成跨节点可比的「档位键」。

    分散仓备注是 `R3B{n}`，主节点与跟单节点完全一致；底仓备注是 `S{task_id}`，
    两个节点的 task_id 不同，直接比对永远配不上 —— 统一映射成 `R3B0`
    （底仓在分散仓编号体系里就是第 0 档）。

    其它备注（券商改写 / 手工单）原样返回；配不上就不撤，安全降级。
    """
    text = str(comment or "").strip()
    if text.startswith("S") and text[1:].isdigit():
        return "R3B0"
    return text


def _position_pair_key(comment: object) -> str:
    """把持仓备注归一化成跨节点可比的「档位键」（配对同步平仓用）。

    与 `_normalize_cancel_comment` **完全同口径**（同一套归一化规则，两处必须一致，
    否则主节点的底仓配不到跟单节点的底仓）。

    为什么持仓也要按备注配对，而不是按开仓顺序（第 i 笔 ↔ 第 i 笔）：

    位置配对的前提是「两侧笔数一致」，而这个前提在**连续平仓**场景下必然崩掉 ——
    主节点每轮平掉一部分，`leader_snapshot` 基线就变短，跟单节点因为对不上而
    一直没跟上平、越攒越多。于是 `leader=2 follower=10` 直接触发
    「position count mismatch」整组降级，跟单侧的仓位永远平不掉（死锁）。

    档位备注是**跨节点稳定**的：同一个任务在主节点和跟单节点上开的第 n 笔
    分散仓，备注都是 `R3B{n}`（底仓是 `S{task_id}`，归一化后同为 `R3B0`），
    与开仓顺序、笔数、快照新旧都无关 —— 这才是能跨账户对齐的键。
    """
    return _normalize_cancel_comment(comment)


async def _sync_partial_cancel(
    store: RedisStore, group: dict, leader_node_id: str,
    cancelled_rows: list[dict],
) -> dict:
    """主节点撤掉部分挂单 -> 跟单节点撤掉对应档位，任务继续。

    与 `_sync_cancel_pending`（全撤 + 收口）并存：本函数只处理**确实撤掉了，
    且该 magic 下仍有挂单**的部分撤单；全撤仍走原路径收口 done。

    **幂等标记的时机**：只有「确实处理完了」的 ticket 才写进 seen 集合。
    配不上 / 跟单节点快照还没到 这类**临时性**失败一律不标记 —— 否则
    主节点撤了单、跟单节点却永远不跟撤（下一轮重报会被去重挡掉）。
    """
    out = {"sent": 0, "queued": 0, "skipped": 0, "marked": 0, "retry": 0}
    # 按 magic 归集，记下被撤的档位键 -> 该 magic 下对应的 ticket
    by_magic: dict[int, list[str]] = {}
    magic_tickets: dict[int, list[int]] = {}
    # 没有可用档位键的 ticket：永远配不上，标记后不再重试（安全降级）
    dead_tickets: list[int] = []
    for row in cancelled_rows:
        if not isinstance(row, dict):
            continue
        magic = _int(row.get("magic"))
        if magic is None:
            continue
        ticket = _int(row.get("ticket"))
        if ticket is None:
            continue
        if await store.is_leader_cancel_seen(leader_node_id, ticket):
            out["skipped"] += 1
            continue
        key = _normalize_cancel_comment(row.get("comment"))
        if not key:
            # 没有可用档位键：标记已处理避免反复重试，但不下发（安全降级）
            dead_tickets.append(ticket)
            out["skipped"] += 1
            continue
        by_magic.setdefault(magic, [])
        if key not in by_magic[magic]:
            by_magic[magic].append(key)
        magic_tickets.setdefault(magic, []).append(ticket)

    if dead_tickets:
        await store.mark_leader_cancel_seen(leader_node_id, dead_tickets)
        out["marked"] += len(dead_tickets)

    followers = {
        str(f.get("node_id") or "").strip()
        for f in (group.get("followers") or [])
        if isinstance(f, dict) and f.get("node_id")
    }
    leader_acct = await store.get_account(leader_node_id)
    leader_orders = _current_orders_by_magic(leader_acct)
    # 主节点这次上报快照的时间：跟单节点的快照比它旧 -> 跟单节点还没看到
    # 这次撤单，「它那边没有该档位」就只是**快照滞后**，不是「真的没了」。
    leader_seen_at = _float(leader_acct.get("updated_at")) if isinstance(leader_acct, dict) else None

    for magic, comment_keys in by_magic.items():
        tickets = magic_tickets.get(magic, [])
        # 全撤：该 magic 下已经没有在途挂单 -> 交给原路径收口，不在这里处理
        if magic not in leader_orders:
            # 全撤由 `_sync_cancel_pending`（同一轮的下一步）收口，这里不下发。
            # 标记已处理：全撤是**终态**，下一轮重报也不该再走部分撤单路径。
            if tickets:
                await store.mark_leader_cancel_seen(leader_node_id, tickets)
                out["marked"] += len(tickets)
            out["skipped"] += 1
            continue
        leader_subs = await group_persist.subtasks_for_magic(
            group["group_id"], leader_node_id, magic,
        )
        if not leader_subs:
            # 还没建立子任务（或已收口）：临时状态，下一轮再试
            out["skipped"] += 1
            out["retry"] += 1
            continue
        leader_sub = leader_subs[0]
        if not _is_limit_risk_sized(leader_sub.get("strategy_snapshot")):
            # 不是限价开仓任务：撤单同步对它无意义，永远不会变 -> 标记
            out["skipped"] += 1
            continue
        task_id = int(leader_sub["task_id"])
        subs = await group_persist.active_follower_subtasks_for_task(
            task_id, followers,
        )
        if not subs:
            # 跟单子任务暂时查不到（还没建立 / 已收口）：下一轮再试
            out["skipped"] += 1
            out["retry"] += 1
            continue
        # 该 ticket 只有在**所有**跟单子任务都处理掉后才算处理完：
        # 只要还有一个跟单节点没处理（快照还没到、指令没下发），
        # 就不能标记已处理 —— 否则其余跟单节点永远不会收到撤单指令。
        pending_followers = list(subs)
        # 注意：下面要在循环里从 pending_followers 里删除元素，
        # 必须遍历**副本** —— 边遍历边删会跳过元素，导致有跟单节点收不到指令。
        for sub in list(subs):
            follower_node_id = str(sub.get("node_id") or "")
            f_magic = _int(sub.get("magic"))
            f_acct = await store.get_account(follower_node_id)
            follower_orders = _current_orders_by_magic(f_acct).get(
                f_magic, [],
            ) if f_magic is not None else []
            live_keys = {
                _normalize_cancel_comment(o.get("comment"))
                for o in follower_orders
            }
            targets = [k for k in comment_keys if k in live_keys]
            if not targets:
                # 该档位在跟单节点上「查不到」。
                #
                # 两种可能，分不清就**不能**当成处理完：
                #   a) 真的已成交/已撤 -> 终态，标记已处理；
                #   b) 跟单节点的账户快照还没同步过来 -> 必须重试。
                # 判据是快照新鲜度：跟单节点的快照比主节点这次上报还旧，
                # 说明它还没看到这次撤单 -> 判为 (b)，保留待重试。
                # (a)/(b) 分不清时的默认必须是「重试」：宁可多试一轮，
                # 也不能出现「主节点撤了单、跟单节点永远不跟撤」。
                out["skipped"] += 1
                if _follower_snapshot_is_stale(f_acct, leader_seen_at):
                    # 快照滞后 -> 不算处理完，下一轮再试
                    continue
                if follower_orders:
                    # 快照是新的，且该 magic 下还有别的挂单 ->
                    # 只说明这一档确实没了
                    pending_followers.remove(sub)
                    continue
                # 快照是新的，但该 magic 下一张挂单都没有：
                # 这一批确实已经全部成交/撤销（跟单节点侧已无该档位）
                pending_followers.remove(sub)
                continue
            from .group_dispatcher import build_strategy_cancel_pending_command

            cmd = build_strategy_cancel_pending_command(
                signal_id=sub.get("signal_id") or _cmd_id(),
                task_id=int(sub["task_id"]),
                dispatch_id=int(sub["dispatch_id"]),
                magic=_int(sub.get("magic")),
                group_id=str(sub.get("group_id") or ""),
                symbol=sub.get("symbol"),
                reason=_PARTIAL_CANCEL_REASON,
                cancel_comments=targets,
                partial=True,
            )
            if await manager.send_to_node(follower_node_id, cmd):
                out["sent"] += 1
            else:
                await store.push_pending_stop(follower_node_id, cmd, _PENDING_CLOSE_TTL)
                out["queued"] += 1
            # 指令已下发（或已入待补发队列）-> 该跟单节点处理完了
            pending_followers.remove(sub)
            await group_persist.record_leader_stop_event(
                task_id=task_id, node_id=follower_node_id,
                magic=_int(sub.get("magic")),
                message="带单员撤消了部分限价挂单，已同步撤单（任务继续）",
                event_type="leader_cancel",
            )
        if not pending_followers:
            # 所有跟单节点都处理完了 -> 标记已处理，后续重报不再重复下发
            await store.mark_leader_cancel_seen(leader_node_id, tickets)
            out["marked"] += len(tickets)
        else:
            # 还有跟单节点没处理掉（通常是它的账户快照还没到）-> 不标记，
            # 下一轮重报时再试，避免「主节点撤了单、跟单节点永远不跟撤」。
            out["retry"] += len(tickets)
            logger.info(
                "leader-partial-cancel node %s magic %s -> %d 个跟单节点暂未处理，"
                "保留待重试 (tickets %s)",
                leader_node_id, magic, len(pending_followers), tickets,
            )
    return out


def _current_orders_by_magic(snapshot: object) -> dict[int, list[dict]]:
    """从账户快照里取在途挂单，按 magic 归集。"""
    out: dict[int, list[dict]] = {}
    if not isinstance(snapshot, dict):
        return out
    for row in snapshot.get("orders") or []:
        if not isinstance(row, dict):
            continue
        magic = _int(row.get("magic"))
        if magic is None:
            continue
        out.setdefault(magic, []).append(row)
    return out


async def _send_cancel_pending_to_node(
    store: RedisStore, sub: dict, reason: str,
) -> str:
    """给跟单子任务下发「撤挂单 + 收口」；返回 sent / queued。"""
    from .group_dispatcher import build_strategy_cancel_pending_command

    cmd = build_strategy_cancel_pending_command(
        signal_id=sub.get("signal_id") or _cmd_id(),
        task_id=int(sub["task_id"]),
        dispatch_id=int(sub["dispatch_id"]),
        magic=_int(sub.get("magic")),
        group_id=str(sub.get("group_id") or ""),
        symbol=sub.get("symbol"),
        reason=reason,
    )
    node_id = str(sub.get("node_id") or "")
    if await manager.send_to_node(node_id, cmd):
        return "sent"
    # 节点离线：入「待补发策略指令」队列，重连后只重发 strategy_* 指令
    await store.push_pending_stop(node_id, cmd, _PENDING_CLOSE_TTL)
    return "queued"


def _is_limit_risk_sized(snapshot: object) -> bool:
    """该子任务的策略快照是否为 tpl_2「以损定量 + 限价开仓」。

    只有这种任务会在信号时把整批单一次性挂成限价等成交；撤单同步只对它有意义。
    """
    if not isinstance(snapshot, dict):
        return False
    rule = strategy_templates.pick_risk_sized_rule(snapshot.get("rules"))
    return bool(rule) and strategy_templates.is_limit_entry(rule)


async def _sync_cancel_pending(
    store: RedisStore, group: dict, leader_node_id: str,
    leader_magic: int,
) -> dict:
    """主节点撤掉了 tpl_2 限价挂单 -> 跟单节点撤掉自己名下同任务的全部挂单并收口。

    与同步平仓不同，这里**同时**要「撤单」和「收口」：限价单在成交前只有挂单
    没有持仓，节点侧「空仓即收口」的语义走不到（`_opened` 从未置位）。
    所以每个跟单子任务都下发一条 `strategy_cancel_pending`，由节点侧撤单
    干净后回报 `strategy_finished(done)`；节点离线时入队，并直接按 done 收口
    子任务（避免僵尸任务占住节点占位，重连后补发的指令只负责撤孤儿单）。

    主节点自己的子任务同样要收口（它也不会被空仓收口兜住）。

    返回 {sent, queued, finished, reason}。
    """
    out = {"sent": 0, "queued": 0, "finished": 0, "released": [], "reason": None}
    # 主节点子任务**不能**只查非终态：主节点撤掉挂单后，它自己的子任务通常
    # 已经被账户对账收口成 done（挂单消失 → 该魔术号没痕迹 → 自动收口）。
    # 只查活动子任务会查不到 → 撤单指令永远发不出去 → 跟单节点的挂单成孤儿。
    leader_subs = await group_persist.subtasks_for_magic(
        group["group_id"], leader_node_id, leader_magic,
    )
    if not leader_subs:
        return out
    leader_sub = leader_subs[0]
    if not _is_limit_risk_sized(leader_sub.get("strategy_snapshot")):
        out["reason"] = "not_limit_entry"
        return out
    task_id = int(leader_sub["task_id"])

    follower_nodes = {
        str(f.get("node_id") or "").strip()
        for f in (group.get("followers") or [])
        if isinstance(f, dict) and f.get("node_id")
    }
    subs = await group_persist.active_follower_subtasks_for_task(
        task_id, follower_nodes,
    )

    for sub in subs:
        # 跟单子任务如果已经吃进过部分成交（有持仓），撤单只撤剩余挂单，
        # 持仓保留、由用户自己管理 —— 状态依然是 done（不是失败）。
        state = await _send_cancel_pending_to_node(store, sub, PENDING_REASON)
        if state == "sent":
            out["sent"] += 1
        else:
            out["queued"] += 1
        # 无论在线与否都按 done 收口：在线节点的撤单已下达（节点侧撤完会回报
        # strategy_finished，命中终态即忽略），离线时的指令已入队。
        # 不等节点回报，避免节点侧撤单卡住时子任务一直挂着。
        f_magic = _int(sub.get("magic"))
        f_acct = await store.get_account(str(sub.get("node_id") or "")) or {}
        f_held = (
            len(_positions_by_magic(f_acct.get("positions") or []).get(f_magic, []))
            if f_magic is not None else 0
        )
        res = await group_persist.force_finish_subtasks(
            [int(sub["dispatch_id"])],
            reason=PENDING_REASON,
            status="done",
            residual_positions=f_held,
        )
        if res:
            out["finished"] += 1
            out["released"].extend(res.get("released") or [])
        await group_persist.mark_dispatches_cancel_source(
            [int(sub["dispatch_id"])],
        )
        await group_persist.record_leader_stop_event(
            task_id=task_id, node_id=str(sub.get("node_id") or ""),
            magic=_int(sub.get("magic")),
            message="带单员撤消了限价挂单，已同步撤单并结束任务"
            if state == "sent" else
            "带单员撤消了限价挂单，节点离线：已结束任务，待重连后补发撤单",
            event_type="leader_cancel",
        )

    # 主节点自己：挂单已撤，不会再成交，子任务按 done 收口
    res = await group_persist.force_finish_subtasks(
        [int(leader_sub["dispatch_id"])],
        reason=PENDING_REASON,
        status="done",
        residual_positions=0,
    )
    if res:
        out["finished"] += 1
        out["released"].extend(res.get("released") or [])
    await group_persist.mark_dispatches_cancel_source(
        [int(leader_sub["dispatch_id"])],
    )
    return out


async def _leader_subs_for_magic(
    group: dict, leader_node_id: str, leader_magic: int,
) -> list[dict]:
    """主节点某个魔术号下的子任务（**含已收口的**），按 id 倒序（最近在前）。

    为什么必须含终态：主节点「全部平仓」时，服务器先给主节点下发 `strategy_stop`，
    主节点平完仓立刻上报 `strategy_finished` -> 主节点子任务收口成终态 `done`。
    若这里只查「活跃子任务」（`active_subtasks_for_magic`），就再也查不到主节点
    那一条记录 -> 同步平仓链路拿不到 task_id -> 不会给跟单节点下发任何 close
    -> 跟单节点的仓位留在盘上没人管。

    同一 (节点, magic) 可能有多条历史子任务（复用魔术号 / 重试），所以返回全部，
    由调用方挑出「还带着跟单子任务」的那条。
    """
    return await group_persist.subtasks_for_magic(
        group["group_id"], leader_node_id, leader_magic, latest=False,
    )


async def _sync_task_group(
    store: RedisStore, group: dict, leader_node_id: str,
    leader_magic: int, lost_in_magic: list[dict], signal_id: str,
) -> dict:
    """处理主节点某个 magic 下被平掉的若干笔。

    返回 {sent, queued, skipped, reason}。

    配对策略：**先按档位备注配，再按开仓顺序配**。

    1) 档位备注配对（首选）：主节点被平掉的那笔持仓的备注（`R3B{n}` / 底仓
       归一化成 `R3B0`）在跟单节点上是**完全一致**的 —— 这是唯一能跨账户
       对齐的键，且与笔数、开仓顺序、快照新旧都无关。
    2) 开仓顺序配对（回落）：备注缺失/对不上时才用「第 i 笔 ↔ 第 i 笔」。
       这条路要求两侧笔数一致，否则索引不可信。

    为什么必须把备注配对放在前面：位置配对在**连续平仓**场景下会死锁 ——
    主节点每轮平掉一部分，基线变短；跟单节点因为对不上一直没跟上平、越攒越多。
    于是 `leader=2 follower=10` 触发「position count mismatch」整组降级，
    跟单侧的仓位永远平不掉。备注配对不受这个漂移影响。
    """
    out = {"sent": 0, "queued": 0, "skipped": 0, "reason": None, "mismatch": False}
    leader_subs = await _leader_subs_for_magic(group, leader_node_id, leader_magic)
    if not leader_subs:
        return out

    follower_nodes = {
        str(f.get("node_id") or "").strip()
        for f in (group.get("followers") or [])
        if isinstance(f, dict) and f.get("node_id")
    }

    # 主节点子任务可能有多条（魔术号复用）：挑「该任务下还带着跟单子任务」的那条。
    # 跟单子任务连**已收口**的也要一起看：跟单侧可能先于主节点收口，但它名下的
    # 仓位还留在账户上，这时仍然要把主节点的平仓同步过去。
    subs: list[dict] = []
    task_id = 0
    for cand in leader_subs:
        cand_subs = await group_persist.follower_subtasks_for_task(
            int(cand["task_id"]), follower_nodes, include_terminal=True,
        )
        if cand_subs:
            task_id = int(cand["task_id"])
            subs = cand_subs
            break
    if not subs:
        return out

    # 主节点该 magic 下的**当前**持仓不参与配对索引：索引取自基线（按开仓时间排好），
    # 而被平掉的那几笔正是基线里有、当前没有的。归集 f_positions 时再核对笔数。
    baseline = await store.get_leader_snapshot(leader_node_id) or []
    # 基线里**持仓行与挂单行混在一起**（同一个 magic 下，限价开仓成交前只有挂单）。
    # 配对只认持仓行：挂单行的 ticket 会污染索引，也会让笔数校验失真。
    baseline_sorted = sorted(
        [
            r for r in baseline
            if _int(r.get("magic")) == leader_magic
            and str(r.get("kind") or KIND_POSITION) == KIND_POSITION
        ],
        key=_position_key,
    )
    index_of: dict[int, int] = {}
    for idx, row in enumerate(baseline_sorted):
        try:
            index_of[int(row.get("ticket") or 0)] = idx
        except (TypeError, ValueError):
            continue

    # 被平掉的笔 -> 它的档位键。基线行里带 comment；基线太旧没有 comment 时
    # 退回主节点当前快照找那笔（它可能刚被平掉，当前快照里已没有）。
    leader_acct = await store.get_account(leader_node_id) or {}
    leader_rows = _positions_by_magic(leader_acct.get("positions") or []).get(leader_magic, [])
    lost_keys: dict[int, str] = {}
    for lost in lost_in_magic:
        ticket = _int(lost.get("ticket"))
        if ticket is None:
            continue
        key = _position_pair_key(lost.get("comment"))
        if not key:
            # 基线行没带 comment（升级前的存量基线）：从主节点当前快照里补。
            row = next((r for r in leader_rows if _int(r.get("ticket")) == ticket), None)
            if row is not None:
                key = _position_pair_key(row.get("comment"))
        if key:
            lost_keys[ticket] = key

    for sub in subs:
        f_node = str(sub.get("node_id") or "")
        f_magic = _int(sub.get("magic"))
        if f_magic is None:
            continue
        f_acct = await store.get_account(f_node) or {}
        f_positions = _positions_by_magic(f_acct.get("positions") or []).get(f_magic, [])
        # 跟单侧这个魔术号下已经没有仓位了：它自己先平掉了 / 任务已收口。
        # 这不是「配对错位」，不用降级成整组不平 —— 只是这一路没有要平的。
        if not f_positions:
            out["skipped"] += 1
            out["reason"] = "already_closed"
            continue

        # 跟单侧按档位键归集（同 key 多笔时按开仓时间排队）。
        follower_by_key: dict[str, list[dict]] = {}
        for row in f_positions:
            key = _position_pair_key(row.get("comment"))
            if key:
                follower_by_key.setdefault(key, []).append(row)
        for rows in follower_by_key.values():
            rows.sort(key=_position_key)

        # 本轮已配对到的跟单票号：同一档位有多笔时按顺序消耗，不能重复发。
        used_tickets: set[int] = set()
        # 本轮还能用位置配对的笔（只有「两侧笔数一致」时位置索引才可信）。
        position_pairing_ok = len(f_positions) == len(baseline_sorted)

        for lost in lost_in_magic:
            ticket = _int(lost.get("ticket"))
            if ticket is None:
                continue
            target = None
            key = lost_keys.get(ticket)
            if key:
                # ① 档位备注配对：跟单侧同档位的第一笔还没被本轮用掉的。
                candidates = [
                    r for r in follower_by_key.get(key, [])
                    if _int(r.get("ticket")) not in used_tickets
                ]
                if candidates:
                    target = candidates[0]
            if target is None and position_pairing_ok:
                # ② 开仓顺序配对（回落）：备注对不上时的老路径。
                idx = index_of.get(ticket)
                if idx is not None and idx < len(f_positions):
                    target = f_positions[idx]
            if target is None:
                out["skipped"] += 1
                out["reason"] = "no_pair"
                continue
            target_ticket = _int(target.get("ticket"))
            if target_ticket is None:
                out["skipped"] += 1
                out["reason"] = "no_pair"
                continue
            used_tickets.add(target_ticket)
            # 每笔都在下发前核对一次「跟单节点当前确实还有这张单」：即便上游配对
            # 出现偏差，也不会向一个已不存在的 ticket 发 close。
            if not await _follower_has_ticket(
                store, f_node, f_magic, target_ticket,
            ):
                out["skipped"] += 1
                out["reason"] = "already_closed"
                continue
            state = await _send_close_to_node(store, f_node, target_ticket, signal_id)
            if state == "sent":
                out["sent"] += 1
            else:
                out["queued"] += 1

        # 备注配对完全没配上、且两侧笔数对不上：说明这个任务的档位备注不可比
        # （老节点 / 券商改写备注），位置索引也不可信 —— 宁可不平，也不错平。
        if lost_keys and not position_pairing_ok and not out["sent"] and not out["queued"]:
            logger.warning(
                "leader-close-sync skip task %s group %s follower %s: "
                "position count mismatch leader=%d follower=%d (no usable pair key)",
                task_id, group["group_id"], f_node,
                len(baseline_sorted), len(f_positions),
            )
            out["skipped"] += 1
            out["reason"] = "position_count_mismatch"
            out["mismatch"] = True
    return out


async def _follower_has_ticket(
    store: RedisStore, node_id: str, magic: int, ticket: int,
) -> bool:
    """跟单节点当前账本里是否仍有这张票（防止向已平掉的仓位重复下发 close）。"""
    acct = await store.get_account(node_id) or {}
    for row in _positions_by_magic(acct.get("positions") or []).get(magic, []):
        if _int(row.get("ticket")) == ticket:
            return True
    return False


async def _fallback_finish_orphans(
    store: RedisStore, group: dict, leader_node_id: str,
    leader_acct: dict, touched_magics: set[int],
) -> dict:
    """兜底：本轮**同步过平仓**的主节点子任务，跟单侧空仓了但子任务仍没收口 -> 强制收口。

    这是「主节点和跟单节点都已经空仓，但跟单子任务还挂着」的僵尸任务：
    正常路径下跟单节点会在若干拍后自己读到空仓收口，这里只处理收口迟迟不来的极端情况。

    触发条件（三条都必须满足，刻意收紧 —— 宁可留着让节点自己收口，也不要越权停任务）：
    1. 主节点那个 magic 本轮确实检出了平仓（`touched_magics`）—— 限价开仓在挂单成交前
       主节点侧既无持仓也无本轮平仓，绝不能被误判成「已结束」；
    2. 主节点侧该 magic 已无持仓、无挂单（任务确实结束）；
    3. 跟单节点侧**它自己的** magic 也已无持仓、无挂单（确实空仓）。

    注意主从两侧 magic 不同（同一 task 下各自分配），判定要按各自的 magic，
    不能拿跟单子任务的 magic 去和主节点的 magic 集合比。

    返回 {finished, released}；released 是需要释放的 (group_id, node_id) 占位。
    """
    out = {"finished": 0, "released": []}
    if not touched_magics:
        return out
    # 从缓存读最新分组：调用方手里的 dict 可能是建组那一刻的快照（跟单成员是后面加的）
    group = await store.get_group(str(group.get("group_id") or "")) or group
    leader_alive = set(_positions_by_magic(leader_acct.get("positions") or []))
    for order in leader_acct.get("orders") or []:
        if isinstance(order, dict):
            magic = _int(order.get("magic"))
            if magic is not None:
                leader_alive.add(magic)

    follower_nodes = {
        str(f.get("node_id") or "").strip()
        for f in (group.get("followers") or [])
        if isinstance(f, dict) and f.get("node_id")
    }
    for f_node in follower_nodes:
        subs = await group_persist.active_subtasks_for_node(f_node)
        f_acct = await store.get_account(f_node) or {}
        f_alive = set(_positions_by_magic(f_acct.get("positions") or []))
        for order in f_acct.get("orders") or []:
            if isinstance(order, dict):
                magic = _int(order.get("magic"))
                if magic is not None:
                    f_alive.add(magic)
        for sub in subs:
            if str(sub.get("group_id") or "") != str(group["group_id"]):
                continue
            task_id = _int(sub.get("task_id"))
            f_magic = _int(sub.get("magic"))
            if task_id is None or f_magic is None:
                continue
            # ① 主节点在该 task 下是否「本轮平过仓」+「确实已结束」
            # 这里必须查**含终态**的子任务：主节点「全部平仓」时子任务已经收口成
            # `done`，按活跃子任务查会查不到 -> 跟单侧的僵尸任务永远不被兜底收口。
            leader_subs = await group_persist.subtasks_for_task(
                str(group["group_id"]), task_id,
            )
            leader_subs = [s for s in leader_subs if str(s.get("node_id")) == leader_node_id]
            if not leader_subs:
                continue
            l_magic = _int(leader_subs[0].get("magic"))
            if l_magic is None or l_magic not in touched_magics:
                continue  # 主节点该任务本轮没平过仓，不归这条兜底管
            if l_magic in leader_alive:
                continue  # 主节点侧任务还活着（有仓或挂单）
            # ③ 跟单节点自己还有仓位/挂单 -> 交给它自己的空仓收口
            if f_magic in f_alive:
                continue
            # 主节点已结束、跟单节点也已空仓，但子任务还没收口 -> 强制收口
            res = await group_persist.force_finish_subtasks(
                [int(sub["dispatch_id"])], reason="leader_close_orphan",
            )
            if res:
                out["finished"] += 1
                out["released"].extend(res.get("released") or [])
    return out


def _int(value: object) -> Optional[int]:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _float(value: object) -> Optional[float]:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _follower_snapshot_is_stale(
    follower_acct: object, leader_seen_at: float | None,
) -> bool:
    """跟单节点的账户快照是不是「还没看到这次撤单」的旧快照。

    判据：跟单节点的快照时间 **早于** 主节点这次上报的时间。

    - 早于 -> 跟单节点还没上报过（撤单发生之后），它那边「查不到该档位」
      只是因为快照滞后 -> 属于临时状态，必须重试。
    - 不早于 -> 跟单节点已经报过最新快照，它那边确实没有该档位 -> 终态。

    没有主节点时间基准（老数据没有 `updated_at`）时**不**判为滞后 ——
    否则老快照会永远重试。宁可少同步一次，也不要无限重试。
    """
    if not isinstance(follower_acct, dict):
        # 根本没有快照 -> 一定还没看到
        return True
    if leader_seen_at is None:
        return False
    f_at = _float(follower_acct.get("updated_at"))
    if f_at is None:
        # 没有时间戳的旧格式快照 -> 无法判断，当成不滞后（不无限重试）
        return False
    return f_at < leader_seen_at


async def on_snapshot(
    store: RedisStore, node_id: str, positions: list,
    orders: list | None = None, cancelled_orders: list | None = None,
) -> dict:
    """账户快照到达时调用：对比主节点持仓/挂单基线，同步平仓与撤单到跟单节点。

    **必须在子任务收口（`_reconcile_strategy_tasks`）之前调用** —— 否则跟单节点
    可能先自己读到空仓收口，之后再发 close 就没人认领了。

    `orders` 用于两件事：撤单检出（tpl_2 限价开仓主节点撤掉挂单）与兜底判断
    「主节点侧任务是否还活着」。挂单消失**不会**被当成持仓被平（`kind` 区分）。

    `cancelled_orders` 是节点从 MT5 订单历史读到的「确实被撤销的挂单」，
    只用于**部分撤单**同步：精确知道撤了哪几张，不靠数量差去猜。
    """
    result = {
        "triggered": False, "sent": 0, "queued": 0, "skipped": 0, "orphans": 0,
        "released": [], "pending_sent": 0, "pending_queued": 0, "pending_finished": 0,
        "partial_sent": 0, "partial_queued": 0, "partial_skipped": 0,
        "partial_retry": 0,
    }
    groups = await _leader_groups_of(store, node_id)
    if not groups:
        # 不是任何分组的带单方节点：只需维护基线（万一以后成为带单方），
        # 但为避免空跑，这里直接返回并不写基线 —— 首次成为带单方时再建。
        return result

    order_rows = _order_rows(orders or [])
    current = _snapshot_rows(positions) + order_rows
    baseline = await store.get_leader_snapshot(node_id)
    if baseline is None:
        # 首见 / 基线过期：只建基线，不对比。
        # 服务重启后基线为空，若直接对比会把「当前所有持仓」判成「新开的」，
        # 反过来还会把「空基线」当成「上一轮空仓」而漏掉所有平仓。
        await store.set_leader_snapshot(node_id, current)
        # 挂单基线也要建：撤单检出靠它记住「曾经挂过多少张」。
        await store.set_leader_order_book(
            node_id, _order_book(current),
        )
        return result

    lost = _lost_tickets(baseline, current)
    touched_magics: set[int] = set()
    # 检出平仓、但**没能配对下发**的 magic：交给兜底，避免子任务因「配不上」而永久挂着
    unpaired_magics: set[int] = set()
    if lost:
        signal_id = _cmd_id()
        # 被平掉的笔按 magic 归集，逐个 task 处理（一个 magic 对应一个子任务）
        lost_by_magic: dict[int, list[dict]] = {}
        for row in baseline:
            if str(row.get("kind") or KIND_POSITION) != KIND_POSITION:
                continue
            ticket = _int(row.get("ticket"))
            if ticket is None or ticket not in lost:
                continue
            magic = _int(row.get("magic"))
            if magic is None:
                continue
            lost_by_magic.setdefault(magic, []).append(row)
        touched_magics = set(lost_by_magic)
        for group in groups:
            for magic, rows in lost_by_magic.items():
                out = await _sync_task_group(
                    store, group, node_id, magic, rows, signal_id,
                )
                result["sent"] += out["sent"]
                result["queued"] += out["queued"]
                result["skipped"] += out["skipped"]
                # 配对被跳过（笔数不一致 / 找不到对位）的 magic 也交兜底：
                # 若两边其实都已空仓，那条子任务就是僵尸任务，应当收口，
                # 而不是因为「配不上」就一直挂着。
                if out["skipped"] and not (out["sent"] or out["queued"]):
                    unpaired_magics.add(magic)
        if result["sent"] or result["queued"]:
            result["triggered"] = True
            logger.info(
                "leader-close-sync node %s -> sent %d, queued %d, skipped %d",
                node_id, result["sent"], result["queued"], result["skipped"],
            )

    # 部分撤单检出：节点从 MT5 订单历史读到的「确实被撤销的挂单」。
    # 这条路径**精确**（知道撤了哪几张），优先于下面的数量差推断；
    # 没有上报 cancelled_orders 的老节点仍走数量差路径，只支持全撤。
    if cancelled_orders:
        for group in groups:
            out = await _sync_partial_cancel(
                store, group, node_id, list(cancelled_orders),
            )
            result["partial_sent"] += out["sent"]
            result["partial_queued"] += out["queued"]
            result["partial_skipped"] += out["skipped"]
            result["partial_retry"] += out.get("retry", 0)
        if result["partial_sent"] or result["partial_queued"]:
            result["triggered"] = True
            logger.info(
                "leader-partial-cancel node %s -> sent %d, queued %d, skipped %d",
                node_id, result["partial_sent"], result["partial_queued"],
                result["partial_skipped"],
            )
        if result["partial_retry"]:
            # 有撤单还没处理掉：保留待重试，下一轮快照会再试。
            # 不标记已处理是故意的 —— 标记了就永远不会再跟撤。
            logger.info(
                "leader-partial-cancel node %s -> %d 笔撤单暂未处理完，"
                "保留待重试（下一轮快照会重试）",
                node_id, result["partial_retry"],
            )

    # 撤单检出（兜底）：tpl_2 限价开仓挂单被撤光 -> 同步撤单到跟单节点。
    # 用独立的「挂单基线记忆」判定，不依赖本轮净减少（净减少会被基线覆写抹平）。
    # 有 cancelled_orders 的新节点已由上面的精确路径处理；这里保留全撤兜底。
    cancelled = await _detect_pending_cancelled(
        store, node_id, current, positions=_snapshot_rows(positions),
    )
    if cancelled:
        for group in groups:
            for magic in cancelled:
                out = await _sync_cancel_pending(store, group, node_id, magic)
                result["pending_sent"] += out["sent"]
                result["pending_queued"] += out["queued"]
                result["pending_finished"] += out["finished"]
        if result["pending_sent"] or result["pending_queued"]:
            result["triggered"] = True
            logger.info(
                "leader-cancel-pending node %s magics %s -> sent %d, queued %d, finished %d",
                node_id, sorted(cancelled), result["pending_sent"],
                result["pending_queued"], result["pending_finished"],
            )

    # 基线更新放在同步之后：即使上面某笔失败，下一轮基线已是「当前持仓」，
    # 不会重复检出同一笔（避免死循环补发）。失败补偿交给 pending_stop 队列。
    await store.set_leader_snapshot(node_id, current)

    # 兜底：只是给「本轮同步过平仓、两边都已空仓、但跟单子任务迟迟没收口」的僵尸
    # 任务兜底；没有本轮平仓的 magic 一概不碰（限价开仓在成交前不能被误判成结束）。
    acct = {"positions": positions, "orders": orders or []}
    for group in groups:
        orphans = await _fallback_finish_orphans(
            store, group, node_id, acct, touched_magics | unpaired_magics,
        )
        result["orphans"] += orphans["finished"]
        result["released"].extend(orphans["released"])
    return result