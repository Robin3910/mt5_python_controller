"""带单持久化：跟单关系的增删查，以及节点 / 用户生命周期变化时的连带清理。

与 group_service 分工：group_service 管分组自身与 owner 成员；这里只管
group_follower_node 这一张跟单关系表。所有写操作遵循「先写库、再刷新分组缓存」，
保证重启后能从库里恢复（warm_cache 已把 followers 一并预热）。

关联节点生命周期时**必须**调用本模块的清理函数，否则会留下永远不会被分发的脏关系：
- group_service.delete_group      -> 分组没了，级联删（已内置在删除事务里）
- group_service.remove_node_from_all_groups -> 节点被删 / 归属转移
- node_service.set_primary        -> 保留跟单关系，取消带单源变更的待审申请
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import delete, func, select

from . import follow_rules
from .db import SessionLocal
from .group_service import _load_group
from .orm import GroupFollowerNode, Node, TradingStrategy
from .redis_store import RedisStore

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 跟单市场判定所需的策略快照
# ---------------------------------------------------------------------------
# 放在本模块而非 follow_api：groups.py（adopt-followers 的跨市场隔离）也要用，
# 而 groups.py 导入 follow_api 会形成循环依赖。
async def _strategies_of(groups: list[dict], store: RedisStore) -> dict[str, dict]:
    """分组绑定的策略快照 {strategy_id: strategy}（只取这些分组用到的）。

    读缓存，缺失的策略按「已停用」处理（调用方据此把分组标为不可选），
    不为一次列表请求去逐个回源查库。
    """
    out: dict[str, dict] = {}
    ids = {str(g["strategy_id"]) for g in groups if g.get("strategy_id")}
    if not ids:
        return out
    try:
        return await store.get_strategies(sorted(ids))
    except Exception:  # noqa: BLE001
        # 缓存不可用时逐个兜底（保持旧行为：单条失败不影响其它）
        for sid in ids:
            try:
                s = await store.get_strategy(sid)
            except Exception:  # noqa: BLE001
                s = None
            if s:
                out[sid] = s
        return out


def _template_ids_of(strategies: dict[str, dict]) -> dict[str, str]:
    """{strategy_id: strategy} -> {strategy_id: template_id}（跟单市场判定用）。

    缺失的策略（已删除）不会出现在入参里，调用方据此把分组判为不可跟（保守）。
    """
    return {sid: str(st.get("template_id") or "") for sid, st in strategies.items()}


async def market_template_map(
    groups: list[dict], store: RedisStore,
) -> dict[str, str]:
    """分组用的完整模版快照 {strategy_id: template_id}（缓存优先 + 回源补齐）。

    **两个跟单市场共用的唯一模版快照入口。**

    为什么必须回源补齐：模版 ID 决定分组属于哪个市场（tpl_1 -> AI 交易，
    tpl_2/tpl_3 -> 带单）。Redis 策略缓存缺项时若不补齐，分组的模版会退化成
    空串 -> 「模版未知」-> 两个市场都收 -> 带单分组（tpl_2/tpl_3）会串进
    【AI 交易】界面（管理员的【运行中】tab 里出现 grid / trend 分组）。

    空串只保留给**真的**没有策略的分组（`strategy_id` 为空 / 策略已被删除）：
    那种分组本来就不属于任何市场，保持既有口径（两个市场都算），
    由调用方决定怎么处理。

    只补缺失的那几个，不整表扫。
    """
    ids = {str(g.get("strategy_id")) for g in (groups or []) if g.get("strategy_id")}
    if not ids:
        return {}
    try:
        strategies = await _strategies_of(groups, store)
    except Exception:  # noqa: BLE001
        logger.warning("market_template_map: strategy cache read failed")
        strategies = {}
    tmpl_map = _template_ids_of(strategies)
    missing = {sid for sid in ids if not tmpl_map.get(sid)}
    if missing:
        tmpl_map.update(await template_ids_from_db(missing))
    return tmpl_map


async def template_ids_from_db(strategy_ids: set[str]) -> dict[str, str]:
    """回源查库补齐 Redis 策略缓存里缺失的模版 ID。

    模版 ID 决定分组属于哪个跟单市场（tpl_1 -> AI 交易，tpl_2/tpl_3 -> 带单），
    缓存缺失时若不补齐，AI 分组会被误判成普通带单分组而混进【跟单列表】。
    只补缺失的那几个，不整表扫。
    """
    missing = {str(sid) for sid in strategy_ids if sid}
    if not missing:
        return {}
    try:
        async with SessionLocal() as s:
            rows = (await s.execute(
                select(TradingStrategy.strategy_id, TradingStrategy.template_id)
                .where(TradingStrategy.strategy_id.in_(missing))
            )).all()
        return {str(sid): str(tid or "") for sid, tid in rows}
    except Exception as e:  # noqa: BLE001
        logger.warning("template_ids_from_db failed: %s", e)
        return {}


def _row_to_dict(row: GroupFollowerNode) -> dict:
    return {
        "id": row.id,
        "group_id": row.group_id,
        "node_id": row.node_id,
        "follower_user_id": row.follower_user_id,
        "follow_state": row.follow_state,
        "leader_paused": bool(row.leader_paused),
        "settings": row.follow_settings_json,
        "leader_user_id": row.leader_user_id,
        "leader_primary_node_id": row.leader_primary_node_id,
        "sort_order": row.sort_order or 0,
        "joined_at": row.joined_at.timestamp() if row.joined_at else None,
    }


async def _refresh_groups(store: RedisStore, group_ids: set[str]) -> None:
    """把指定分组的缓存重新读库刷新（跟单关系变了，缓存里的 followers 必须跟上）。"""
    if not group_ids:
        return
    async with SessionLocal() as s:
        for gid in group_ids:
            d = await _load_group(s, gid)
            if d:
                await store.cache_group(d)


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
async def refresh_leader_primary_snapshot(
    session, group_ids: list[str], new_primary_id: str,
) -> int:
    """主节点切换：把受影响分组下的「带单源主节点」快照刷成新主节点。

    刷的三处：
    - group_follower_node.leader_primary_node_id：生效跟单关系的带单源快照
    - follow_request.leader_primary_node_id：待审 / 已审申请的带单源快照
    - ai_follow_application.leader_primary_node_id：AI 跟单申请的带单源快照

    跟单关系挂在 group_id 上，group_id 不变 —— 切换主节点**不会**让跟单员掉线，
    只是带单源换人。待审申请同样保留（仍可被批准），但快照必须跟上，
    否则审批时的「带单源未变更」校验会把申请判成失效。

    返回被更新的行数。
    """
    ids = [str(g).strip() for g in (group_ids or []) if str(g or "").strip()]
    if not ids or not new_primary_id:
        return 0
    from .orm import AiFollowApplication as Application, FollowRequest

    changed = 0
    relations = (await session.scalars(select(GroupFollowerNode).where(
        GroupFollowerNode.group_id.in_(ids),
    ))).all()
    for row in relations:
        if row.leader_primary_node_id != new_primary_id:
            row.leader_primary_node_id = new_primary_id
            changed += 1
    requests = (await session.scalars(select(FollowRequest).where(
        FollowRequest.group_id.in_(ids),
    ))).all()
    for row in requests:
        if row.leader_primary_node_id != new_primary_id:
            row.leader_primary_node_id = new_primary_id
            changed += 1
    applications = (await session.scalars(select(Application).where(
        Application.group_id.in_(ids),
    ))).all()
    for row in applications:
        if row.leader_primary_node_id != new_primary_id:
            row.leader_primary_node_id = new_primary_id
            changed += 1
    if changed:
        await session.flush()
    return changed


async def list_followings(follower_user_id: int, *, include_stopped: bool = False) -> list[dict]:
    """某跟单员的全部跟单关系（按加入时间正序）。"""
    async with SessionLocal() as s:
        statement = select(GroupFollowerNode).where(GroupFollowerNode.follower_user_id == int(follower_user_id))
        if not include_stopped:
            statement = statement.where(GroupFollowerNode.follow_state != "stopped")
        rows = (
            await s.execute(
                statement.order_by(GroupFollowerNode.joined_at.asc(), GroupFollowerNode.id.asc())
            )
        ).scalars().all()
    return [_row_to_dict(r) for r in rows]


async def list_for_groups(group_ids: list[str]) -> list[dict]:
    """若干分组的全部跟单关系（带单员侧展示「被谁跟随」用）。"""
    ids = [str(g).strip() for g in (group_ids or []) if str(g or "").strip()]
    if not ids:
        return []
    async with SessionLocal() as s:
        rows = (
            await s.execute(
                select(GroupFollowerNode)
                .where(GroupFollowerNode.group_id.in_(ids), GroupFollowerNode.follow_state != "stopped")
                .order_by(GroupFollowerNode.joined_at.asc(), GroupFollowerNode.id.asc())
            )
        ).scalars().all()
    return [_row_to_dict(r) for r in rows]


async def list_for_node(node_id: str) -> list[dict]:
    """某节点当前的全部跟单关系（升主节点前的阻塞预检用）。

    口径：group_follower_node 中 node_id == 该节点的记录，即该节点正在
    作为「跟单方」参与别人的带单源分组。
    """
    nid = str(node_id or "").strip()
    if not nid:
        return []
    async with SessionLocal() as s:
        rows = (
            await s.execute(
                select(GroupFollowerNode)
                .where(GroupFollowerNode.node_id == nid, GroupFollowerNode.follow_state != "stopped")
                .order_by(GroupFollowerNode.joined_at.asc(), GroupFollowerNode.id.asc())
            )
        ).scalars().all()
    return [_row_to_dict(r) for r in rows]


async def list_for_leaders(leader_user_ids: set[int] | list[int]) -> list[dict]:
    """若干带单员名下的全部跟单关系（统计「被多少节点跟随」用）。"""
    ids = [int(i) for i in (leader_user_ids or []) if i]
    if not ids:
        return []
    async with SessionLocal() as s:
        rows = (
            await s.execute(
                select(GroupFollowerNode)
                .where(GroupFollowerNode.leader_user_id.in_(ids), GroupFollowerNode.follow_state != "stopped")
                .order_by(GroupFollowerNode.joined_at.asc(), GroupFollowerNode.id.asc())
            )
        ).scalars().all()
    return [_row_to_dict(r) for r in rows]


def follows_node(group: Optional[dict], node_id: str, follower_user_id: int) -> bool:
    """分组缓存里该用户是否真的把某节点放进来跟单（移出前的归属兜底）。

    只认 follower_user_id 一致的记录 —— 同一分组下别人的跟单节点不该被我动。
    """
    target = str(node_id or "").strip()
    if not target or not group:
        return False
    for f in (group.get("followers") or []):
        if not isinstance(f, dict):
            continue
        if str(f.get("node_id") or "").strip() != target:
            continue
        if int(f.get("follower_user_id") or 0) == int(follower_user_id):
            return True
    return False


async def count_by_group() -> dict[str, int]:
    """各分组的跟单人数（分组列表的「跟单 N」列）。"""
    try:
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(GroupFollowerNode.group_id, func.count())
                    .where(GroupFollowerNode.follow_state != "stopped")
                    .group_by(GroupFollowerNode.group_id)
                )
            ).all()
        return {gid: int(cnt) for gid, cnt in rows}
    except Exception as e:  # noqa: BLE001
        logger.warning("follow count_by_group failed: %s", e)
        return {}


async def following_group_count(follower_user_id: int) -> int:
    """某跟单员已跟的分组数（前端提示用）。"""
    async with SessionLocal() as s:
        return int(
            await s.scalar(
                select(func.count(func.distinct(GroupFollowerNode.group_id))).where(
                    GroupFollowerNode.follower_user_id == int(follower_user_id),
                    GroupFollowerNode.follow_state != "stopped",
                )
            )
            or 0
        )


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------
async def add_following(store: RedisStore, *, group_id: str, node_id: str,
                        follower_user_id: int, leader_user_id: int,
                        leader_primary_node_id: Optional[str], follow_state: str = "running",
                        restart_stopped: bool = True) -> bool:
    from .node_lifecycle import locked, node_key
    async with locked(node_key(node_id)):
        return await _add_following(store, group_id=group_id, node_id=node_id,
            follower_user_id=follower_user_id, leader_user_id=leader_user_id,
            leader_primary_node_id=leader_primary_node_id, follow_state=follow_state,
            restart_stopped=restart_stopped)


async def _add_following(
    store: RedisStore,
    *,
    group_id: str,
    node_id: str,
    follower_user_id: int,
    leader_user_id: int,
    leader_primary_node_id: Optional[str],
    follow_state: str = "running",
    restart_stopped: bool = True,
) -> bool:
    """加入一个节点的跟单关系；返回 True 表示新加入，False 表示已存在（幂等）。

    一个分组一个事务，失败即整条不写入，避免留下半条关系。
    """
    async with SessionLocal() as s:
        added = await write_following(s, group_id=group_id, node_id=node_id,
            follower_user_id=follower_user_id, leader_user_id=leader_user_id,
            leader_primary_node_id=leader_primary_node_id, follow_state=follow_state,
            restart_stopped=restart_stopped)
        await s.commit()
    await _refresh_groups(store, {group_id})
    return added


async def write_following(
    s, *, group_id: str, node_id: str, follower_user_id: int, leader_user_id: int,
    leader_primary_node_id: Optional[str], follow_state: str = "running",
    restart_stopped: bool = True, leader_paused: bool = False,
) -> bool:
    """在调用方事务中写入关系，使审批与审计能一起提交。"""
    node = await s.get(Node, node_id)
    if node is None:
        return False
    if node.owner_user_id != int(follower_user_id):
        return False
    exists = await s.scalar(select(GroupFollowerNode).where(
        GroupFollowerNode.group_id == group_id, GroupFollowerNode.node_id == node_id,
    ))
    if exists:
        if not restart_stopped or exists.follow_state != "stopped" or exists.follower_user_id != int(follower_user_id):
            return False
        exists.follow_state = follow_state
        exists.leader_paused = leader_paused
        exists.joined_at = datetime.now()
        exists.leader_user_id = int(leader_user_id)
        exists.leader_primary_node_id = leader_primary_node_id
    else:
        s.add(GroupFollowerNode(
            group_id=group_id, node_id=node_id, follower_user_id=int(follower_user_id),
            follow_state=follow_state, leader_paused=leader_paused, leader_user_id=int(leader_user_id),
            leader_primary_node_id=leader_primary_node_id, sort_order=0,
        ))
    return True


async def inheritance_sources(
    target_group: dict, groups: list[dict], primary_node_id: str,
) -> tuple[str | None, list[str]]:
    """查找同一带单员、同市场的来源分组，保留停用分组中的跟单关系。"""
    group_id = target_group["group_id"]
    owner = target_group.get("owner_user_id")
    sources = [
        g for g in groups if isinstance(g, dict) and g.get("group_id") != group_id
        and follow_rules.is_leader_source_group(g, owner, primary_node_id)
    ]
    strategy_ids = {g["strategy_id"] for g in [target_group, *sources] if g.get("strategy_id")}
    templates = await template_ids_from_db(strategy_ids)
    target_template_id = templates.get(str(target_group.get("strategy_id") or ""))
    market = follow_rules.market_for_template(target_template_id)
    if market:
        sources = [
            g for g in sources if follow_rules.template_in_market(templates.get(g.get("strategy_id")), market)
        ]
    return target_template_id, [g["group_id"] for g in sources]


async def adopt_followers_for_group(
    store: RedisStore,
    *,
    target_group: dict,
    source_group_ids: list[str],
    target_template_id: str | None = None,
    limit_watch_node_id: str | None = None,
    actor=None,
    ip: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """普通带单继承自动批准，AI 和未绑定策略的分组沿用待审流程。"""
    target_gid = str((target_group or {}).get("group_id") or "").strip()
    src_ids = [
        str(g).strip() for g in (source_group_ids or [])
        if str(g or "").strip() and str(g).strip() != target_gid
    ]
    if not target_gid or not src_ids:
        return [], []

    # 按 node_id 去重，保留首次出现的来源分组，便于回显「继承自哪个分组」
    seen: dict[str, dict] = {}
    for f in await list_for_groups(src_ids):
        nid = str(f.get("node_id") or "").strip()
        if nid and nid not in seen:
            seen[nid] = f

    adopted: list[dict] = []
    skipped: list[dict] = []
    if target_template_id is None and target_group.get("strategy_id"):
        sid = target_group["strategy_id"]
        target_template_id = (await template_ids_from_db({sid})).get(sid)
        if not target_template_id:
            return [], [{"node_id": nid, "reason": "无法核实目标策略的带单市场"} for nid in seen]
    if follow_rules.template_in_market(target_template_id, follow_rules.FOLLOW_MARKET_TEMPLATE_IDS):
        from .follow_inheritance import approve_inherited
        return await approve_inherited(
            store, target_group, src_ids, list(seen), actor, ip,
            limit_watch_node_id=limit_watch_node_id,
        )
    if target_template_id == "tpl_1":
        from . import ai_application_store, rbac_service, user_service
        by_user: dict[int, list[str]] = {}
        async with SessionLocal() as session:
            existing_ids = set((await session.scalars(select(GroupFollowerNode.node_id).where(GroupFollowerNode.group_id == target_gid))).all())
        for nid, relation in seen.items():
            if nid in existing_ids:
                skipped.append({"node_id": nid, "reason": "目标机器人已有跟单记录，继承不会重启已停止节点"})
                continue
            by_user.setdefault(relation["follower_user_id"], []).append(nid)
        for user_id, node_ids in by_user.items():
            user = await user_service.get_user_by_id(user_id)
            principal = await rbac_service.load_principal(store, user.username) if user else None
            from .permissions import MENU_AI_TRADE, can_menu
            if not principal or not can_menu(principal, MENU_AI_TRADE):
                skipped.extend({"node_id": nid, "reason": "跟单用户已失效"} for nid in node_ids)
                continue
            result = await ai_application_store.submit(store, principal, seen[node_ids[0]]["leader_user_id"],
                [target_gid], node_ids, source="inherit", follow_states={nid: seen[nid]["follow_state"] for nid in node_ids},
                node_settings={nid: seen[nid].get("settings") for nid in node_ids})
            for pending in result["pending"]:
                adopted.extend({"node_id": nid, "follower_user_id": user_id,
                                "request_id": pending["request_id"], "status": "pending"} for nid in pending["node_ids"])
            skipped.extend(result["skipped"])
        return adopted, skipped
    from . import follow_requests, permissions, rbac_service, user_service
    by_user: dict[int, list[str]] = {}
    for nid, relation in seen.items():
        by_user.setdefault(relation["follower_user_id"], []).append(nid)
    for user_id, node_ids in by_user.items():
        user = await user_service.get_user_by_id(user_id)
        principal = await rbac_service.load_principal(store, user.username) if user and user.is_active else None
        if not principal or not permissions.can_menu(principal, permissions.MENU_FOLLOW):
            skipped.extend({"node_id": nid, "reason": "跟单用户已失效"} for nid in node_ids)
            continue
        result = await follow_requests.submit(store, principal, seen[node_ids[0]]["leader_user_id"],
            [target_gid], node_ids, source="inherit", actor=actor, ip=ip,
            follow_states={nid: seen[nid].get("follow_state", "running") for nid in node_ids})
        adopted.extend({**row, "status": "pending", "follower_user_id": user_id,
                        "from_group_id": seen[row["node_id"]]["group_id"]} for row in result["pending"])
        skipped.extend(result["skipped"])
    return adopted, skipped


async def remove_following(
    store: RedisStore,
    *,
    group_id: str,
    node_ids: list[str],
    follower_user_id: Optional[int] = None,
) -> list[str]:
    """移出跟单；返回本次请求涉及的 node_ids（已按 ids 去空白保序）。

    follower_user_id 为空表示不限跟单员（节点生命周期清理时用）。
    删除本身是幂等的：不存在的关系不会报错，重复调用安全。
    """
    ids = [str(n).strip() for n in (node_ids or []) if str(n or "").strip()]
    if not ids:
        return []
    async with SessionLocal() as s:
        stmt = delete(GroupFollowerNode).where(
            GroupFollowerNode.group_id == group_id,
            GroupFollowerNode.node_id.in_(ids),
        )
        if follower_user_id is not None:
            stmt = stmt.where(
                GroupFollowerNode.follower_user_id == int(follower_user_id)
            )
        await s.execute(stmt)
        from .ai_application_store import cancel_nodes
        await cancel_nodes(s, ids, "跟单已移出", group_id=group_id, follower_user_id=follower_user_id)
        from .follow_requests import cancel
        await cancel(s, "跟单已移出", node_ids=ids, group_ids=[group_id], follower_user_id=follower_user_id, pending_only=False)
        await s.commit()
    await _refresh_groups(store, {group_id})
    return ids


# ---------------------------------------------------------------------------
# 节点 / 用户生命周期连带清理（最容易漏的地方）
# ---------------------------------------------------------------------------
async def remove_node_followings(store: RedisStore, node_id: str) -> list[str]:
    """把一个节点从所有跟单关系中摘出；返回受影响的分组 ID。

    调用时机：节点被删除、节点归属转移（assign_nodes）。
    """
    gid = str(node_id or "").strip()
    if not gid:
        return []
    async with SessionLocal() as s:
        from .ai_application_store import cancel_nodes
        await cancel_nodes(s, [gid], "节点已删除或归属已变更")
        from .follow_requests import cancel
        await cancel(s, "节点已删除或归属已变更", node_ids=[gid], pending_only=False)
        await cancel(s, "带单源节点已删除或归属已变更", primary_ids=[gid])
        affected = [
            r for (r,) in (
                await s.execute(
                    select(GroupFollowerNode.group_id).where(
                        GroupFollowerNode.node_id == gid,
                    ).distinct()
                )
            ).all()
        ]
        if not affected:
            await s.commit()
            return []
        await s.execute(
            delete(GroupFollowerNode).where(GroupFollowerNode.node_id == gid)
        )
        await s.commit()
    await _refresh_groups(store, set(affected))
    return affected


async def remove_user_followings(
    store: RedisStore, follower_user_id: int,
) -> list[str]:
    """清空某跟单员的全部跟单关系（用户被删除时用）。"""
    uid = int(follower_user_id)
    async with SessionLocal() as s:
        from .ai_application_store import cancel_applications
        await cancel_applications(s, "用户已删除", user_id=uid)
        from .follow_requests import cancel
        await cancel(s, "用户已删除", user_id=uid, pending_only=False)
        affected = [
            r for (r,) in (
                await s.execute(
                    select(GroupFollowerNode.group_id).where(
                        GroupFollowerNode.follower_user_id == uid,
                    ).distinct()
                )
            ).all()
        ]
        if not affected:
            await s.commit()
            return []
        await s.execute(
            delete(GroupFollowerNode).where(GroupFollowerNode.follower_user_id == uid)
        )
        await s.commit()
    await _refresh_groups(store, set(affected))
    return affected
