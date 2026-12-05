"""分组持久化：MySQL/SQLite 为权威，Redis 作缓存（与节点账本同样的读写顺序）。

分组是 strategy 信号（model=strategy）的分发单元：分组自带 sync/poll 分发模式，
成员节点通过 node_group_member 关联，一个节点可同时属于多个分组。
每个分组最多绑定一个交易策略（一对一）；同一策略不可挂到多个分组。

数据归属：分组有所有者（owner_user_id，空 = 管理员名下），成员节点与绑定策略
必须与分组同一所有者；分组名称在同一所有者内唯一。

所有写操作都遵循“先写库、再刷新缓存”，保证重启后能从库里恢复全部状态。
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from sqlalchemy import delete, select, update

from . import group_rules, permissions
from .db import SessionLocal
from .group_rules import normalize_dispatch_mode
from .limit_watch import is_trend_strategy, normalize_keyword
from .models import GroupCreate, GroupUpdate
from .orm import GroupFollowerNode, NodeGroup, NodeGroupMember, TradingStrategy
from .redis_store import RedisStore
from .security import make_group_id
from .signal_meta import normalize_signal_source

logger = logging.getLogger(__name__)

_LIMIT_WATCH_ONLY_TREND = "限价单监听仅适用于绑定趋势策略（模版2）的分组"
_SIGNAL_CONCURRENT_ONLY_GRID_TREND = "信号并发仅适用于绑定网格策略（模版3）、趋势策略（模版2）的分组"


def group_row_to_dict(
    row: NodeGroup,
    members: list[NodeGroupMember],
    followers: Optional[list[GroupFollowerNode]] = None,
) -> dict:
    """ORM 行 -> Redis 缓存用的 dict（created_at 转成 epoch 便于排序）。

    members（owner 自有节点）与 followers（跟单员节点）严格分开存放：
    前者可被 owner 编辑排序，后者只读。分组缓存同时带 owner_user_id，
    分发时据此现算带单员的主节点，避免主节点切换后用过期快照。
    """
    ordered = sorted(members, key=lambda m: (m.sort_order or 0, m.node_id))
    ordered_followers = sorted(
        followers or [], key=lambda f: (f.sort_order or 0, f.node_id)
    )
    return {
        "group_id": row.group_id,
        "name": row.name,
        "enabled": row.enabled,
        "dispatch_mode": row.dispatch_mode,
        "signal_concurrent_enabled": bool(getattr(row, "signal_concurrent_enabled", False)),
        "trend_risk_enabled": bool(getattr(row, "trend_risk_enabled", False)),
        "limit_watch_enabled": bool(getattr(row, "limit_watch_enabled", False)),
        "limit_watch_keyword": normalize_keyword(
            getattr(row, "limit_watch_keyword", None),
        ),
        "accept_ai_follow": bool(getattr(row, "accept_ai_follow", False)),
        # 终止连带开关：缺省视为开（存量分组零行为变化）
        "stop_cascade_enabled": bool(
            getattr(row, "stop_cascade_enabled", None) is not False
        ),
        # 信号来源模式：direct（默认）/ auto。存量分组没有这列时按 direct 处理。
        # 遗留的 center 原样保留（不回落 direct），由管理员显式改成 direct / auto。
        "signal_source": normalize_signal_source(
            getattr(row, "signal_source", None),
        ),
        "strategy_id": row.strategy_id,
        "remark": row.remark,
        "owner_user_id": row.owner_user_id,
        "created_at": row.created_at.timestamp() if row.created_at else time.time(),
        "members": [
            {
                "node_id": m.node_id,
                "sort_order": m.sort_order or 0,
                "limit_watch_report": bool(getattr(m, "limit_watch_report", False)),
            }
            for m in ordered
        ],
        "followers": [
            {
                "node_id": f.node_id,
                "follower_user_id": f.follower_user_id,
                "follow_state": getattr(f, "follow_state", None) or "running",
                "leader_paused": bool(f.leader_paused),
                "settings": f.follow_settings_json,
                "leader_user_id": f.leader_user_id,
                "leader_primary_node_id": f.leader_primary_node_id,
                "sort_order": f.sort_order or 0,
                "joined_at": f.joined_at.timestamp() if f.joined_at else None,
            }
            for f in ordered_followers if getattr(f, "follow_state", "running") != "stopped"
        ],
    }


async def _load_group(session, group_id: str) -> Optional[dict]:
    row = await session.get(NodeGroup, group_id)
    if not row:
        return None
    members = (
        await session.execute(
            select(NodeGroupMember).where(NodeGroupMember.group_id == group_id)
        )
    ).scalars().all()
    followers = (
        await session.execute(
            select(GroupFollowerNode).where(GroupFollowerNode.group_id == group_id)
        )
    ).scalars().all()
    return group_row_to_dict(row, list(members), list(followers))


async def warm_cache(store: RedisStore) -> int:
    """启动时把库里的分组（含成员与跟单关系）全部预热进 Redis。"""
    async with SessionLocal() as s:
        rows = (await s.execute(select(NodeGroup))).scalars().all()
        members = (await s.execute(select(NodeGroupMember))).scalars().all()
        followers = (await s.execute(select(GroupFollowerNode))).scalars().all()
    by_group: dict[str, list[NodeGroupMember]] = {}
    for m in members:
        by_group.setdefault(m.group_id, []).append(m)
    by_group_followers: dict[str, list[GroupFollowerNode]] = {}
    for f in followers:
        by_group_followers.setdefault(f.group_id, []).append(f)
    for row in rows:
        await store.cache_group(group_row_to_dict(
            row,
            by_group.get(row.group_id, []),
            by_group_followers.get(row.group_id, []),
        ))
    return len(rows)


def _dedup_node_ids(node_ids: Optional[list[str]]) -> list[str]:
    """去重并保持传入顺序（顺序即组内轮询顺序）。"""
    out: list[str] = []
    seen: set[str] = set()
    for nid in node_ids or []:
        key = str(nid).strip()
        if key and key not in seen:
            out.append(key)
            seen.add(key)
    return out


def _normalize_strategy_id(raw: Optional[str]) -> Optional[str]:
    sid = (raw or "").strip()
    return sid or None


async def validate_node_ids(
    store: RedisStore, node_ids: list[str], owner_user_id: Optional[int] = None,
) -> Optional[str]:
    """校验成员节点均存在且与分组同一所有者；返回错误说明或 None。"""
    for nid in node_ids:
        node = await store.get_node(nid)
        if not node:
            return f"节点不存在：{nid}"
        if permissions.foreign_node_ids([node], owner_user_id):
            return f"节点不存在或不属于该分组所有者：{nid}"
    return None


async def validate_strategy_binding(
    strategy_id: Optional[str],
    *,
    owner_user_id: Optional[int] = None,
    exclude_group_id: Optional[str] = None,
) -> Optional[str]:
    """校验策略存在、与分组同一所有者且未被其它分组占用；返回错误说明或 None。"""
    if not strategy_id:
        return None
    async with SessionLocal() as s:
        sty = await s.get(TradingStrategy, strategy_id)
        if not sty:
            return f"策略不存在：{strategy_id}"
        if not permissions.same_owner(sty.owner_user_id, owner_user_id):
            return f"策略不存在或不属于该分组所有者：{strategy_id}"
        stmt = select(NodeGroup.group_id, NodeGroup.name).where(
            NodeGroup.strategy_id == strategy_id
        )
        if exclude_group_id:
            stmt = stmt.where(NodeGroup.group_id != exclude_group_id)
        occupied = (await s.execute(stmt)).first()
        if occupied:
            return f"策略已被分组「{occupied.name}」绑定（一对一）"
    return None


async def _strategy_dict(store: RedisStore, strategy_id: Optional[str]) -> Optional[dict]:
    sid = _normalize_strategy_id(strategy_id)
    if not sid:
        return None
    cached = await store.get_strategy(sid)
    if cached:
        return cached
    async with SessionLocal() as s:
        row = await s.get(TradingStrategy, sid)
        if not row:
            return None
        return {"strategy_id": row.strategy_id, "template_id": row.template_id, "name": row.name}


async def _require_trend_strategy(store: RedisStore, strategy_id: Optional[str]) -> None:
    sty = await _strategy_dict(store, strategy_id)
    if not is_trend_strategy(sty):
        raise ValueError(_LIMIT_WATCH_ONLY_TREND)


async def _require_concurrent_strategy(store: RedisStore, strategy_id: Optional[str]) -> None:
    sty = await _strategy_dict(store, strategy_id)
    if not group_rules.supports_signal_concurrent(sty):
        raise ValueError(_SIGNAL_CONCURRENT_ONLY_GRID_TREND)


def _limit_watch_fields(payload: GroupCreate) -> tuple[bool, str]:
    enabled = bool(payload.limit_watch_enabled)
    keyword = normalize_keyword(payload.limit_watch_keyword)
    return enabled, keyword


def _report_ids_for(
    node_ids: list[str],
    requested: Optional[list[str]],
    *,
    explicit: bool,
    previous: dict[str, bool],
) -> set[str]:
    """算出哪些成员打开限价监听上报。

    explicit：按 requested 与本次成员的交集（未列入的关闭）。
    否则保留 previous 里仍在成员列表中的开关，新节点默认关闭。
    """
    if explicit:
        wanted = set(_dedup_node_ids(requested))
        return {nid for nid in node_ids if nid in wanted}
    return {nid for nid in node_ids if previous.get(nid)}


async def _member_rows(session, group_id: str) -> list[NodeGroupMember]:
    rows = (
        await session.execute(
            select(NodeGroupMember).where(NodeGroupMember.group_id == group_id)
        )
    ).scalars().all()
    return sorted(rows, key=lambda m: (m.sort_order or 0, m.node_id))


async def _replace_members(
    session, group_id: str, node_ids: list[str], report_ids: Optional[set[str]] = None,
) -> None:
    """整体替换分组成员（传入顺序即组内轮询顺序）。"""
    reporting = report_ids or set()
    await session.execute(
        delete(NodeGroupMember).where(NodeGroupMember.group_id == group_id)
    )
    for idx, nid in enumerate(node_ids):
        session.add(NodeGroupMember(
            group_id=group_id,
            node_id=nid,
            sort_order=idx,
            limit_watch_report=nid in reporting,
        ))


async def migrate_primary_members(
    session, *, owner_user_id: Optional[int], old_node_id: str, new_node_id: str,
) -> list[dict]:
    """主节点切换：把 owner 名下「含旧主节点」的分组里的旧主节点换成新主节点。

    口径：只有含旧主节点的分组才迁移 —— 含主节点 = 带单源分组，切换后仍应是
    带单源分组，只是带单源换人。组内顺序（sort_order）与「限价监听上报」
    标记随成员一起搬过去，跟单关系挂在 group_id 上，不受成员替换影响。

    新主节点本来就在该分组里时：删掉旧主节点那一行，并把它的限价监听标记
    补到新主节点上（标记只能有一个来源，不能因替换而丢失）。

    返回被迁移的分组明细 [{group_id, old_node_id, new_node_id}]。
    """
    if not old_node_id or not new_node_id or old_node_id == new_node_id:
        return []
    owner = permissions.normalize_owner(owner_user_id)
    stmt = (
        select(NodeGroup.group_id)
        .join(NodeGroupMember, NodeGroupMember.group_id == NodeGroup.group_id)
        .where(NodeGroupMember.node_id == old_node_id)
    )
    stmt = stmt.where(
        NodeGroup.owner_user_id.is_(None) if owner is None
        else NodeGroup.owner_user_id == owner
    )
    group_ids = list((await session.scalars(stmt)).all())
    migrated: list[dict] = []
    for gid in group_ids:
        rows = (await session.scalars(select(NodeGroupMember).where(
            NodeGroupMember.group_id == gid,
            NodeGroupMember.node_id.in_([old_node_id, new_node_id]),
        ))).all()
        old_row = next((r for r in rows if r.node_id == old_node_id), None)
        if old_row is None:
            continue
        new_row = next((r for r in rows if r.node_id == new_node_id), None)
        if new_row is None:
            old_row.node_id = new_node_id
        else:
            if bool(getattr(old_row, "limit_watch_report", False)) and not bool(
                getattr(new_row, "limit_watch_report", False)
            ):
                new_row.limit_watch_report = True
            await session.delete(old_row)
        migrated.append({
            "group_id": gid, "old_node_id": old_node_id, "new_node_id": new_node_id,
        })
    if migrated:
        await session.flush()
    return migrated


async def name_exists(
    name: str,
    exclude_group_id: Optional[str] = None,
    *,
    owner_user_id: Optional[int] = None,
) -> bool:
    """分组名称在同一所有者内是否已被占用（分组名用于日志与信号明细展示）。"""
    owner = permissions.normalize_owner(owner_user_id)
    async with SessionLocal() as s:
        stmt = select(NodeGroup.group_id).where(NodeGroup.name == name)
        stmt = stmt.where(
            NodeGroup.owner_user_id.is_(None) if owner is None
            else NodeGroup.owner_user_id == owner
        )
        if exclude_group_id:
            stmt = stmt.where(NodeGroup.group_id != exclude_group_id)
        return (await s.execute(stmt)).first() is not None


async def group_owner(group_id: str) -> tuple[bool, Optional[int]]:
    """(分组是否存在, 所有者)；以库为准，供编辑时按原所有者校验成员与策略。"""
    async with SessionLocal() as s:
        row = await s.get(NodeGroup, group_id)
        if not row:
            return False, None
        return True, permissions.normalize_owner(row.owner_user_id)


async def create_group(store: RedisStore, payload: GroupCreate, *, owner_user_id: Optional[int] = None) -> dict:
    from .node_lifecycle import locked, node_key
    async with locked(*(node_key(nid) for nid in payload.node_ids)):
        return await _create_group(store, payload, owner_user_id=owner_user_id)


async def _create_group(
    store: RedisStore, payload: GroupCreate, *, owner_user_id: Optional[int] = None,
) -> dict:
    """创建分组：写库 + 刷新缓存。owner_user_id 为空 = 管理员名下。"""
    owner = permissions.normalize_owner(owner_user_id)
    node_ids = _dedup_node_ids(payload.node_ids)
    err = await validate_node_ids(store, node_ids, owner)
    if err:
        raise ValueError(err)
    strategy_id = _normalize_strategy_id(payload.strategy_id)
    err = await validate_strategy_binding(strategy_id, owner_user_id=owner)
    if err:
        raise ValueError(err)
    watch_enabled, watch_keyword = _limit_watch_fields(payload)
    if watch_enabled:
        await _require_trend_strategy(store, strategy_id)
    sty = await _strategy_dict(store, strategy_id)
    report_ids: set[str] = set()
    if is_trend_strategy(sty):
        report_ids = _report_ids_for(
            node_ids,
            payload.limit_watch_node_ids,
            explicit="limit_watch_node_ids" in payload.model_fields_set,
            previous={},
        )
    group_id = make_group_id()
    mode = normalize_dispatch_mode(payload.dispatch_mode)
    want_concurrent = bool(payload.signal_concurrent_enabled) and mode == "sync"
    if want_concurrent:
        await _require_concurrent_strategy(store, strategy_id)
    async with SessionLocal() as s:
        s.add(
            NodeGroup(
                group_id=group_id,
                name=payload.name.strip(),
                enabled=payload.enabled,
                dispatch_mode=mode,
                signal_concurrent_enabled=want_concurrent,
                trend_risk_enabled=bool(payload.trend_risk_enabled),
                limit_watch_enabled=watch_enabled,
                limit_watch_keyword=watch_keyword,
                accept_ai_follow=bool(payload.accept_ai_follow),
                stop_cascade_enabled=bool(payload.stop_cascade_enabled),
                signal_source=normalize_signal_source(payload.signal_source),
                strategy_id=strategy_id,
                remark=(payload.remark or "").strip() or None,
                owner_user_id=owner,
            )
        )
        await _replace_members(s, group_id, node_ids, report_ids)
        await s.commit()
        d = await _load_group(s, group_id)
    await store.cache_group(d)
    # 自动自跟单 T2：新分组可能成为带单源分组（含主节点 + 绑带单市场策略），
    # 此时把本人的非主节点补建进这个分组。
    await _reconcile_auto_follow(store, owner)
    return d


async def _reconcile_auto_follow(store: RedisStore, owner_user_id: Optional[int]) -> None:
    """触发自动自跟单对账；失败不影响主流程（建分组不应因跟单建关系失败而失败）。"""
    if owner_user_id is None:
        return
    try:
        from . import follow_auto_service
        await follow_auto_service.reconcile_for_owner(store, owner_user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("自动自跟单对账失败 owner=%s: %s", owner_user_id, exc)


async def update_group(store: RedisStore, group_id: str, patch: GroupUpdate) -> Optional[dict]:
    from .node_lifecycle import group_key, locked, node_key
    async with SessionLocal() as session:
        members = (await session.scalars(select(NodeGroupMember.node_id).where(NodeGroupMember.group_id == group_id))).all()
    async with locked(group_key(group_id), *(node_key(nid) for nid in {*members, *(patch.node_ids or [])})):
        return await _update_group(store, group_id, patch)


async def _update_group(store: RedisStore, group_id: str, patch: GroupUpdate) -> Optional[dict]:
    """更新分组：仅写入提供的字段；node_ids 传入即整体替换成员。

    成员与策略按分组原所有者校验（管理员编辑用户的分组时同样只能选该用户名下的）。
    """
    exists, owner = await group_owner(group_id)
    if not exists:
        return None
    node_ids: Optional[list[str]] = None
    if patch.node_ids is not None:
        node_ids = _dedup_node_ids(patch.node_ids)
        err = await validate_node_ids(store, node_ids, owner)
        if err:
            raise ValueError(err)

    update_strategy = "strategy_id" in patch.model_fields_set
    strategy_id: Optional[str] = None
    if update_strategy:
        strategy_id = _normalize_strategy_id(patch.strategy_id)
        err = await validate_strategy_binding(
            strategy_id, owner_user_id=owner, exclude_group_id=group_id,
        )
        if err:
            raise ValueError(err)

    async with SessionLocal() as s:
        row = await s.get(NodeGroup, group_id)
        if not row:
            return None
        previous_strategy_id = row.strategy_id
        if patch.name is not None and patch.name.strip():
            row.name = patch.name.strip()
        if patch.enabled is not None:
            row.enabled = patch.enabled
        if patch.dispatch_mode is not None:
            row.dispatch_mode = normalize_dispatch_mode(patch.dispatch_mode)
        if patch.signal_concurrent_enabled is not None:
            row.signal_concurrent_enabled = bool(patch.signal_concurrent_enabled)
        # 轮询不使用信号并发；切到轮询时关掉，避免再切回全员同步时意外放开
        if normalize_dispatch_mode(row.dispatch_mode) != "sync":
            row.signal_concurrent_enabled = False
        if patch.trend_risk_enabled is not None:
            row.trend_risk_enabled = bool(patch.trend_risk_enabled)
        if patch.accept_ai_follow is not None:
            row.accept_ai_follow = bool(patch.accept_ai_follow)
        if patch.stop_cascade_enabled is not None:
            row.stop_cascade_enabled = bool(patch.stop_cascade_enabled)
        if patch.signal_source is not None:
            # 非法值回落 direct，绝不抛异常（这个开关只影响路由，不影响交易）
            row.signal_source = normalize_signal_source(patch.signal_source)
        if patch.remark is not None:
            row.remark = patch.remark.strip() or None
        if update_strategy:
            row.strategy_id = strategy_id
        if (update_strategy and previous_strategy_id != row.strategy_id) or patch.enabled is False or patch.accept_ai_follow is False:
            from .ai_application_store import cancel_applications
            await cancel_applications(s, "机器人配置已失效，请重新申请", group_ids=[group_id], pending_only=True)
        if (update_strategy and previous_strategy_id != row.strategy_id) or patch.enabled is False:
            from .follow_requests import cancel
            await cancel(s, "带单分组配置已失效，请重新申请", group_ids=[group_id])
        final_sid = row.strategy_id
        if row.signal_concurrent_enabled:
            sty = await _strategy_dict(store, final_sid)
            if not group_rules.supports_signal_concurrent(sty):
                if patch.signal_concurrent_enabled:
                    raise ValueError(_SIGNAL_CONCURRENT_ONLY_GRID_TREND)
                # 换绑/解绑到不适用的策略时自动关闭，避免存量开关意外生效
                row.signal_concurrent_enabled = False
        if "limit_watch_keyword" in patch.model_fields_set:
            row.limit_watch_keyword = normalize_keyword(patch.limit_watch_keyword)
        want_watch = bool(getattr(row, "limit_watch_enabled", False))
        if patch.limit_watch_enabled is not None:
            want_watch = bool(patch.limit_watch_enabled)
        elif update_strategy:
            sty = await _strategy_dict(store, final_sid)
            if not is_trend_strategy(sty):
                want_watch = False
        if want_watch:
            await _require_trend_strategy(store, final_sid)
        row.limit_watch_enabled = want_watch
        final_sty = await _strategy_dict(store, final_sid)
        existing = await _member_rows(s, group_id)
        previous = {
            m.node_id: bool(getattr(m, "limit_watch_report", False)) for m in existing
        }
        existing_ids = [m.node_id for m in existing]
        target_ids = node_ids if node_ids is not None else existing_ids
        update_reports = "limit_watch_node_ids" in patch.model_fields_set
        if not is_trend_strategy(final_sty):
            # 非趋势策略不能当触发来源，成员开关一并清掉
            report_ids = set()
            rewrite = node_ids is not None or any(previous.values())
        elif update_reports or node_ids is not None:
            report_ids = _report_ids_for(
                target_ids,
                patch.limit_watch_node_ids if update_reports else None,
                explicit=update_reports,
                previous=previous,
            )
            rewrite = True
        else:
            report_ids = set()
            rewrite = False
        if rewrite:
            await _replace_members(s, group_id, target_ids, report_ids)
        if node_ids is not None:
            from .follow_requests import cancel
            removed_sources = set(existing_ids) - set(target_ids)
            if removed_sources:
                await cancel(s, "带单源成员已移出分组", group_ids=[group_id], primary_ids=removed_sources)
        await s.commit()
        d = await _load_group(s, group_id)
    await store.cache_group(d)
    # 自动自跟单 T2：分组改绑策略 / 改成员 / 重新启用后可能成为带单源分组，
    # 此时把本人的非主节点补建进这个分组。
    # 只在这些字段真的变了时才触发 —— 改名 / 改备注不影响「是否带单源」，
    # 无谓地对账只会白白读一遍缓存和库。
    if (update_strategy and previous_strategy_id != final_sid) or node_ids is not None \
            or patch.enabled is not None:
        await _reconcile_auto_follow(store, owner)
    return d


async def delete_group(store: RedisStore, group_id: str) -> bool:
    from .node_lifecycle import group_key, locked
    async with locked(group_key(group_id)):
        return await _delete_group(store, group_id)


async def _delete_group(store: RedisStore, group_id: str) -> bool:
    """删除分组：先删库（成员关联 + 跟单关系级联），再清理 Redis 缓存与轮转顺序。

    跟单关系必须一并删：分组没了，留下来的跟单行就是永远不会被分发的脏数据。
    """
    async with SessionLocal() as s:
        row = await s.get(NodeGroup, group_id)
        if not row:
            return False
        from .ai_application_store import cancel_applications
        await cancel_applications(s, "机器人分组已删除", group_ids=[group_id])
        from .follow_requests import cancel
        await cancel(s, "带单分组已删除", group_ids=[group_id], pending_only=False)
        await s.execute(delete(NodeGroupMember).where(NodeGroupMember.group_id == group_id))
        await s.execute(delete(GroupFollowerNode).where(GroupFollowerNode.group_id == group_id))
        await s.delete(row)
        await s.commit()
    await store.delete_group(group_id)
    return True


async def clear_strategy_bindings(store: RedisStore, strategy_id: str) -> list[str]:
    """策略被删除时，解除所有分组对该策略的绑定；返回受影响的分组 ID。"""
    sid = _normalize_strategy_id(strategy_id)
    if not sid:
        return []
    async with SessionLocal() as s:
        rows = (
            await s.execute(
                select(NodeGroup.group_id).where(NodeGroup.strategy_id == sid)
            )
        ).scalars().all()
        affected = sorted(set(rows))
        if not affected:
            return []
        from .ai_application_store import cancel_applications
        await cancel_applications(s, "机器人策略已删除", group_ids=affected)
        from .follow_requests import cancel
        await cancel(s, "带单策略已删除", group_ids=affected)
        await s.execute(
            update(NodeGroup).where(NodeGroup.strategy_id == sid).values(
                strategy_id=None, limit_watch_enabled=False,
                signal_concurrent_enabled=False,
            )
        )
        await s.commit()
        for gid in affected:
            d = await _load_group(s, gid)
            if d:
                await store.cache_group(d)
    return affected


async def remove_node_from_all_groups(store: RedisStore, node_id: str) -> list[str]:
    """节点被删除时，把它从所有分组成员中摘掉；返回受影响的分组 ID。"""
    async with SessionLocal() as s:
        rows = (
            await s.execute(
                select(NodeGroupMember.group_id).where(NodeGroupMember.node_id == node_id)
            )
        ).scalars().all()
        affected = sorted(set(rows))
        if not affected:
            return []
        await s.execute(delete(NodeGroupMember).where(NodeGroupMember.node_id == node_id))
        await s.commit()
        for gid in affected:
            d = await _load_group(s, gid)
            if d:
                await store.cache_group(d)
    return affected
