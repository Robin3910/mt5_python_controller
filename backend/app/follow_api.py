"""带单（跟单）API。

- 带单员列表 / 详情 / 我的跟单（只读，鉴权 = require_menu(MENU_FOLLOW)）
- 加入 / 移出跟单（鉴权同上；**不需要** follow_leader 能力 —— 跟单方向人人可做）

方向性约定（改动前请先读）：
- 我能否**带单**给他人 → 需要 follow_leader 角色能力；
- 我能否**跟**别人的单 → 只需要能进【带单】菜单（assignable，默认人人有）；
- 带单源永远是带单员的**主节点**，且分组必须包含该主节点才算带单源分组。

数据来源：分组 / 节点读 Redis 缓存，跟单关系读库，带单员能力按用户名现算
（`load_principal` 带缓存），避免管理员刚撤销能力却仍对外可见。
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from . import (
    deal_stats,
    follow_requests,
    follow_rules,
    my_follow,
    node_lifecycle,
    follow_service,
    group_persist,
    permissions,
    persist,
    rbac_service,
    strategy_templates,
    user_service,
)
from .db import SessionLocal
from .deps import client_ip, get_store, require_admin, require_menu
from .models import (
    AutoFollowToggleRequest,
    AutoReconcileRequest,
    AutoReconcileResult,
    FollowDetailOut,
    FollowJoinRequest,
    FollowJoinResponse,
    FollowLeaveRequest,
    FollowLeaveResponse,
    FollowLeaderListResponse,
    FollowLeaderVisibility,
    FollowLeaderVisibilityRequest,
    FollowMeResponse,
    FollowPauseRequest,
    FollowPauseResponse,
    FollowStateRequest,
)
from .orm import User
from .permissions import MENU_FOLLOW, Principal
from .redis_store import RedisStore

router = APIRouter(prefix="/api/follow", tags=["follow"])


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------
def _node_brief(node: Optional[dict]) -> Optional[dict]:
    """节点精简展示（带单员摘要 / 我的可跟单节点）。

    只给跟单员判断「这单靠不靠谱」所需的最小信息，不暴露对方账户细节。
    """
    if not node:
        return None
    return {
        "node_id": node.get("node_id"),
        "name": node.get("name"),
        "mt5_login": node.get("mt5_login"),
        "status": node.get("status"),
        "enabled": bool(node.get("enabled", True)),
        "is_primary": bool(node.get("is_primary")),
        # 建节点时间：详情页算「已运行 N 天」用。
        # 前端自己的节点列表里查不到**别人**的主节点，这个时间只能由后端带出来。
        "created_at": node.get("created_at") or 0,
    }


def _owned_nodes(all_nodes: list[dict], user_id: int) -> list[dict]:
    return [
        n for n in all_nodes
        if permissions.normalize_owner(n.get("owner_user_id")) == user_id
    ]


def _primary_of(all_nodes: list[dict], user_id: int) -> Optional[dict]:
    """某用户的主节点（带单源）。没有主节点 = 不对外接单的资格。

    实现委托 `follow_rules.primary_node_of`（与 AI 机器人页共用），
    这里保留薄封装只为读起来像本地工具函数。
    """
    return follow_rules.primary_node_of(all_nodes, user_id)


def _viewable_follow_nodes(all_nodes: list[dict], principal: Principal) -> list[dict]:
    """只允许使用本人已开通节点，主节点与非主节点均可申请。"""
    return [
        n for n in all_nodes
        if permissions.same_owner(n.get("owner_user_id"), permissions.owner_for_new(principal))
        and n.get("enabled", True)
        and n.get("approval_status", "approved") == "approved"
    ]


def _count_online(group: dict) -> int:
    """分组中在线的节点数（含 owner 成员 + 跟单成员），用于粗判「这单响不响应」。"""
    members = (group.get("members") or []) + (group.get("followers") or [])
    return sum(1 for m in members if isinstance(m, dict) and m.get("status") == "online")


async def _strategies_of(groups: list[dict], store: RedisStore) -> dict[str, dict]:
    """分组绑定的策略快照 {strategy_id: strategy}（只取这些分组用到的）。

    读缓存，缺失的策略按「已停用」处理（调用方据此把分组标为不可选），
    不为一次列表请求去逐个回源查库。
    """
    return await follow_service._strategies_of(groups, store)


def _template_ids_of(strategies: dict[str, dict]) -> dict[str, str]:
    """{strategy_id: strategy} -> {strategy_id: template_id}（跟单市场判定用）。

    缺失的策略（已删除）不会出现在入参里，调用方据此把分组判为不可跟（保守）。
    """
    return follow_service._template_ids_of(strategies)


async def _leader_ids_with_capability(
    store: RedisStore, users: list,
) -> set[int]:
    """持有 follow_leader 能力且启用的用户 ID（含自己，用于带单界面自跟单）。"""
    out: set[int] = set()
    for u in users:
        if not u.is_active:
            continue
        principal = await rbac_service.load_principal(store, u.username)
        if principal and permissions.can_be_leader(principal):
            out.add(u.id)
    return out


# ---------------------------------------------------------------------------
# 带单员列表
# ---------------------------------------------------------------------------
def _leader_visibility(user: User) -> FollowLeaderVisibility:
    return FollowLeaderVisibility(
        leader_user_id=user.id, username=user.username, display_name=user.display_name,
        visible=user.follow_square_visible,
    )


@router.get("/leaders", response_model=FollowLeaderListResponse)
async def list_follow_leaders(
    q: str = "",
    window: str = "30d",
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_menu(MENU_FOLLOW)),
) -> FollowLeaderListResponse:
    """带单广场列出已启用展示的带单员，另提供自己的带单摘要和管理员候选名单。

    未打开广场展示时，别人的列表里没有他。本人只要已有可跟分组，仍出现在
    自己的列表里，用来给子节点跟单。搜索关键字对这张卡片同样生效。

    节点 / 分组 / 我的跟单关系都**批量预取一次**再在内存里筛，
    避免「每个用户查一次 Redis」的 N+1。

    绩效来自后台预聚合的 Redis 缓存（deal_agg）。**未命中不回源查库** ——
    带单广场一次要展示 N 个带单员，回源就是 N+1 查询，接口延迟会随人数线性劣化。
    未命中时返回 `data_available=False`，前端显示「暂无数据」而不是 0。
    """
    users = [u for u in await user_service.list_users() if p.is_admin or u.follow_square_visible or u.id == p.user_id]
    eligible = await _leader_ids_with_capability(store, users)
    by_id = {u.id: u for u in users if u.id in eligible}
    candidates = [_leader_visibility(u) for u in by_id.values()] if p.is_admin else []
    shown = {u.id for u in by_id.values() if u.follow_square_visible}
    leaders = shown | ({p.user_id} & eligible)
    if not leaders:
        return FollowLeaderListResponse(leaders=[], visibility_candidates=candidates)

    all_groups = await store.all_groups()
    all_nodes = await store.all_nodes()
    # 跟单市场判定所需的模版快照：一次批量读 Redis，不在循环里逐个查
    strategies = await _strategies_of(all_groups, store)
    tmpl_map = _template_ids_of(strategies)
    mine_by_leader: dict[int, list[dict]] = {}
    for f in await follow_service.list_followings(p.user_id):
        mine_by_leader.setdefault(int(f["leader_user_id"]), []).append(f)
    # 每个带单员被多少节点跟随（按 leader 聚合全量跟单关系）
    followers_by_leader: dict[int, set[str]] = {}
    for f in await follow_service.list_for_leaders(leaders):
        followers_by_leader.setdefault(int(f["leader_user_id"]), set()).add(f["node_id"])
    # 「我已跟」的计数必须**按市场隔离**（只算带单市场 tpl_2 / tpl_3）：
    # 两个市场共用同一张跟单关系表，不隔离的话，客户只跟了 AI 分组时，
    # 带单卡片也会打上「已跟」—— 误导他以为已经跟了带单策略。
    groups_by_id = {g["group_id"]: g for g in all_groups}
    mine_counts: dict[int, tuple[int, int]] = {
        uid: follow_rules.my_follow_counts_in_market(
            items, groups_by_id, follow_rules.FOLLOW_MARKET_TEMPLATE_IDS, tmpl_map,
        )
        for uid, items in mine_by_leader.items()
    }

    # 绩效：一次 MGET 拿全部带单员的预聚合结果（未命中就是 None）
    win = window if window in deal_stats.WINDOWS else deal_stats.DEFAULT_WINDOW
    cached: dict[int, dict] = {}
    for uid in leaders:
        entry = await store.get_leader_stats(uid)
        if entry and win in entry:
            cached[uid] = entry[win]

    needle = q.strip().lower()
    out: list[dict] = []
    my_leader = None
    for uid in leaders:
        u = by_id[uid]
        primary = _primary_of(all_nodes, uid)
        followable = follow_rules.followable_groups(
            all_groups, uid, primary.get("node_id"),
            market=follow_rules.FOLLOW_MARKET_TEMPLATE_IDS,
            strategy_templates_map=tmpl_map,
        ) if primary else []
        primary_brief = primary or {}
        haystack = " ".join(str(x) for x in [
            u.username, u.display_name or "",
            primary_brief.get("name") or "", primary_brief.get("mt5_login") or "",
        ]).lower()
        # 「我已跟」计数：**只算带单市场**（tpl_2 / tpl_3）的跟单关系。
        # AI 市场（tpl_1）的关系不算 —— 跟了 AI 分组 ≠ 跟了带单策略。
        my_group_count, my_node_count = mine_counts.get(uid, (0, 0))
        # 缓存结构：{window: {**summary, follower_count}} —— 与 deal_agg 写入的一致
        perf = dict(cached.get(uid) or {})
        summary = {
            "leader_user_id": uid,
            "username": u.username,
            "display_name": u.display_name,
            "intro": (getattr(u, "leader_intro", None) or "").strip() or None,
            "primary_node": _node_brief(primary),
            "followable_group_count": len(followable),
            "follower_node_count": len(followers_by_leader.get(uid, set())),
            "my_follow_group_count": my_group_count,
            "my_follow_node_count": my_node_count,
            "marketable": bool(followable),
            # 绩效：聚合公开可见（带单广场是给潜在跟单者看的）
            "performance": {
                k: v for k, v in perf.items() if k != "follower_count"
            },
            "perf_window": win,
            "follower_count": int(perf.get("follower_count") or 0)
            or len(followers_by_leader.get(uid, set())),
            "perf_available": bool(perf),
            # 暂停带单状态：暂停后不再接受新跟单，新信号只发主节点
            "follow_paused": bool(getattr(u, "follow_paused", False)),
        }
        own_followable = uid == p.user_id and bool(followable)
        if own_followable:
            my_leader = summary
        # 广场开关只决定别人看不看得到。本人有可跟分组时，自己的列表仍要带上这张卡片。
        if (uid in shown or own_followable) and needle in haystack:
            out.append(summary)
    # 已跟过的排前面，其余按用户名
    out.sort(key=lambda x: (x["my_follow_group_count"] == 0, x["username"]))
    return FollowLeaderListResponse(leaders=out, my_leader=my_leader, visibility_candidates=candidates)


@router.patch("/leaders/{leader_user_id}/visibility", response_model=FollowLeaderVisibility)
async def set_leader_visibility(
    leader_user_id: int, body: FollowLeaderVisibilityRequest, request: Request,
    p: Principal = Depends(require_admin),
) -> FollowLeaderVisibility:
    async with SessionLocal() as session:
        user = await session.get(User, leader_user_id, with_for_update=True)
        principal = await rbac_service.load_principal(None, user.username) if user and user.is_active else None
        if not principal or not permissions.can_be_leader(principal):
            raise HTTPException(status_code=404, detail="带单员不存在或未获带单权限")
        before = user.follow_square_visible
        if before != body.visible:
            user.follow_square_visible = body.visible
            follow_requests.audit(
                session, p, "follow_square_visibility", leader_user_id, ip=client_ip(request),
                before={"visible": before}, after={"visible": body.visible},
            )
            await session.commit()
        return _leader_visibility(user)


# ---------------------------------------------------------------------------
# 带单员详情
# ---------------------------------------------------------------------------
@router.get("/leaders/{leader_user_id}", response_model=FollowDetailOut)
async def get_leader_detail(
    leader_user_id: int,
    window: str = "30d",
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_menu(MENU_FOLLOW)),
) -> FollowDetailOut:
    """带单员详情：可跟单分组（含我的已跟标记）+ 我可用于跟单的节点 + 绩效。

    **已结束（能力被撤销）的带单员也返回 200**，只是全部内容置为只读：
    带单广场的卡片是公开的，跟单员点开看一眼他过去做了什么属于合理诉求，
    没理由因为对方下架就把页面变成 404（404 还会让人以为是自己权限出问题）。
    写侧（join）仍然是权威拦截点 —— 详情只负责「看得见」，不负责「能加入」。
    """
    user = await user_service.get_user_by_id(leader_user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=404, detail="带单员不存在或已停用")
    principal = await rbac_service.load_principal(store, user.username)
    if not principal:
        raise HTTPException(status_code=404, detail="该用户暂未开放带单")
    # 能力被撤销 = 已结束：仍可查看历史数据，但不可再跟单
    leader_has_capability = permissions.can_be_leader(principal)

    all_nodes = await store.all_nodes()
    primary = _primary_of(all_nodes, leader_user_id)
    if not primary:
        raise HTTPException(status_code=404, detail="该带单员尚无主节点")

    all_groups = await store.all_groups()
    # 跟单市场判定所需的模版快照：一次批量读 Redis
    all_strategies = await _strategies_of(all_groups, store)
    tmpl_map = _template_ids_of(all_strategies)
    # 市场内（可跟）：趋势 / 网格
    followable = follow_rules.followable_groups(
        all_groups, leader_user_id, primary.get("node_id"),
        market=follow_rules.FOLLOW_MARKET_TEMPLATE_IDS,
        strategy_templates_map=tmpl_map,
    )
    # 市场外（AI 加仓等）：仅提示，不可选 —— 支撑「存量关系人工清理」需要看得见
    followable_ids = {g["group_id"] for g in followable}
    hidden = [
        g for g in follow_rules.followable_groups(
            all_groups, leader_user_id, primary.get("node_id"),
            market=follow_rules.AI_MARKET_TEMPLATE_IDS,
            strategy_templates_map=tmpl_map,
        )
        if g["group_id"] not in followable_ids
    ]
    strategies = all_strategies
    signal_counts = await group_persist.count_by_group()
    active_counts = await group_persist.count_active_by_group()

    mine_by_group: dict[str, list[str]] = {}
    my_followings_for_leader: list[dict] = []
    for f in await follow_service.list_followings(p.user_id):
        if int(f["leader_user_id"]) == leader_user_id:
            mine_by_group.setdefault(f["group_id"], []).append(f["node_id"])
            my_followings_for_leader.append(f)
    # 「我已跟」计数：**只算带单市场**（tpl_2 / tpl_3）的跟单关系。
    # AI 市场（tpl_1）的关系不算 —— 跟了 AI 分组 ≠ 跟了带单策略。
    my_group_count, my_node_count = follow_rules.my_follow_counts_in_market(
        my_followings_for_leader,
        {g["group_id"]: g for g in all_groups},
        follow_rules.FOLLOW_MARKET_TEMPLATE_IDS,
        tmpl_map,
    )

    detail_groups = []
    # 暂停带单：分组置灰 + 给出原因，让跟单员**看得出**这里已经收口，
    # 而不是点了「确认跟单」才吃到一句 400。
    # 写侧仍会再拦一次（写侧拦截才是权威，前端置灰只是提示）。
    leader_paused = bool(getattr(user, "follow_paused", False))
    for g in sorted(followable, key=follow_rules.leader_group_sort_key):
        gid = g["group_id"]
        strategy = strategies.get(g.get("strategy_id") or "")
        reason = None if g.get("enabled", True) else "分组已禁用"
        if (strategy is None or not strategy.get("enabled", True)) and g.get("strategy_id"):
            reason = "已停止接收新信号（策略已停用）"
        # 已结束（能力被撤销）优先于暂停 —— 能力撤销是更强的下架信号
        if reason is None and not leader_has_capability:
            reason = follow_rules.CAPABILITY_REVOKED_REASON
        if reason is None and leader_paused:
            reason = follow_rules.PAUSED_FOLLOW_REASON
        detail_groups.append({
            "group_id": gid,
            "name": g.get("name"),
            # 品种：优先策略快照（跟单市场里分组都绑了策略），回退分组冗余字段
            "symbol": (strategy or {}).get("symbol") or g.get("strategy_symbol"),
            "strategy_name": (strategy or {}).get("name"),
            "strategy_template": (strategy or {}).get("template_name"),
            "dispatch_mode": g.get("dispatch_mode", "sync"),
            "signal_concurrent_enabled": bool(g.get("signal_concurrent_enabled")),
            "trend_risk_enabled": bool(g.get("trend_risk_enabled")),
            "enabled": bool(g.get("enabled", True)),
            "member_count": len(g.get("members") or []),
            "follower_count": len(g.get("followers") or []),
            "online_count": _count_online(g),
            "active_task_count": active_counts.get(gid, 0),
            "signal_count": signal_counts.get(gid, 0),
            "my_follow_node_ids": mine_by_group.get(gid, []),
            "selectable": reason is None,
            "unselectable_reason": reason,
        })

    # 市场外分组（AI 加仓等）：置灰展示 + 原因，供「存量关系人工清理」看得见
    hidden_groups = []
    for g in sorted(hidden, key=follow_rules.leader_group_sort_key):
        gid = g["group_id"]
        strategy = strategies.get(g.get("strategy_id") or "")
        hidden_groups.append({
            "group_id": gid,
            "name": g.get("name"),
            "symbol": (strategy or {}).get("symbol") or g.get("strategy_symbol"),
            "strategy_name": (strategy or {}).get("name"),
            "strategy_template": (strategy or {}).get("template_name"),
            "dispatch_mode": g.get("dispatch_mode", "sync"),
            "signal_concurrent_enabled": bool(g.get("signal_concurrent_enabled")),
            "trend_risk_enabled": bool(g.get("trend_risk_enabled")),
            "enabled": bool(g.get("enabled", True)),
            "member_count": len(g.get("members") or []),
            "follower_count": len(g.get("followers") or []),
            "online_count": _count_online(g),
            "active_task_count": active_counts.get(gid, 0),
            "signal_count": signal_counts.get(gid, 0),
            "my_follow_node_ids": mine_by_group.get(gid, []),
            "selectable": False,
            "unselectable_reason": follow_rules.market_reject_reason(
                (strategy or {}).get("template_id"),
                follow_rules.FOLLOW_MARKET_TEMPLATE_IDS,
            ) or "该分组不在普通跟单市场",
        })

    # 绩效：读后台预聚合的 Redis 缓存（与列表同一份，口径完全一致）。
    # 详情是单个人，允许回源查库兜底（缓存刚建立时可能还没有）。
    win = window if window in deal_stats.WINDOWS else deal_stats.DEFAULT_WINDOW
    perf: dict = {}
    cached = await store.get_leader_stats(leader_user_id) or {}
    if win in cached:
        perf = dict(cached[win])
    else:
        # 缓存未命中：就地算一次（详情是单人，不构成 N+1）。
        # 口径与预聚合一致 —— **主节点**（`primary` 已在上面做过存在性校验）。
        perf = dict(await deal_stats.leader_batch(
            [str(primary.get("node_id"))], deal_stats.window_start(win), None,
        ))
    follower_count = int(perf.pop("follower_count", 0) or 0) or len({
        f["node_id"] for f in await follow_service.list_for_leaders({leader_user_id})
    })
    perf["follower_count"] = follower_count

    # 近 7 日每日收益（柱状图数据源）。
    # 口径与上面完全一致（主节点 + 出场类成交的 net_profit），所以 7 根柱子的和
    # 必然等于 7d 窗口的 total_profit —— 两条数字对不上用户会怀疑整个页面。
    # 这里**不回源缓存**：日序列与四窗口汇总结构不同，塞进 K_LEADER_STATS 会让
    # 缓存语义变浑浊；详情是单人，一次轻量查询即可。
    daily_profit = await deal_stats.daily_net_profit(
        [str(primary.get("node_id"))], days=7,
    )
    from .connections import manager
    my_nodes = _viewable_follow_nodes(all_nodes, p)
    accounts = await asyncio.gather(*(store.get_account(n["node_id"]) for n in my_nodes))

    return FollowDetailOut(
        leader={
            "leader_user_id": leader_user_id,
            "username": user.username,
            "display_name": user.display_name,
            "intro": (getattr(user, "leader_intro", None) or "").strip() or None,
            "primary_node": _node_brief(primary),
            "followable_group_count": len(followable),
            "follower_node_count": len({
                f["node_id"] for f in await follow_service.list_for_leaders({leader_user_id})
            }),
            "my_follow_group_count": my_group_count,
            "my_follow_node_count": my_node_count,
            # 已结束（能力被撤销）= 不可再跟单，但详情仍可查看
            "marketable": leader_has_capability,
            "performance": {k: v for k, v in perf.items() if k != "follower_count"},
            "perf_window": win,
            "follower_count": follower_count,
            "perf_available": True,
            # 暂停带单状态（详情页据此显示「暂停 / 恢复带单」按钮）
            "follow_paused": bool(getattr(user, "follow_paused", False)),
        },
        groups=detail_groups,
        hidden_groups=hidden_groups,
        my_nodes=[{**_node_brief(n), "online": manager.is_node_online(n["node_id"]),
                   "balance": (account or {}).get("balance")} for n, account in zip(my_nodes, accounts)],
        daily_profit=daily_profit,
    )


# ---------------------------------------------------------------------------
# 我的跟单
# ---------------------------------------------------------------------------
@router.get("/me", response_model=FollowMeResponse)
async def list_my_followings(
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_menu(MENU_FOLLOW)),
) -> FollowMeResponse:
    """我的跟单：按带单员分组；带单员已撤销能力时标 unmarketable 但仍可自行移出。"""
    applications = await follow_requests.list_mine(p.user_id)
    followings = await follow_service.list_followings(p.user_id)
    if not followings:
        return FollowMeResponse(
            following=[], applications=applications,
            summary={"following_count": 0, "follow_node_count": 0,
                     "pending_node_count": len({r["node_id"] for r in applications if r["status"] == "pending"})},
        )
    all_groups = {g["group_id"]: g for g in await store.all_groups()}
    all_nodes = await store.all_nodes()
    active_counts = await group_persist.count_active_by_group()
    # 跟单市场判定所需的模版快照（存量 AI 分组的关系仍在，只是标不可跟）
    strategies = await _strategies_of(list(all_groups.values()), store)
    tmpl_map = _template_ids_of(strategies)
    # Redis 策略缓存缺项时回源补齐：模版 ID 决定分组属于哪个市场
    # （tpl_1 -> AI 交易，tpl_2/tpl_3 -> 带单），补不齐会把 AI 分组
    # 误当成普通带单分组混进【跟单列表】。
    tmpl_map.update(await follow_service.template_ids_from_db({
        str(g.get("strategy_id") or "") for g in all_groups.values() if g.get("strategy_id")
    } - set(tmpl_map.keys())))

    by_leader: dict[int, list[dict]] = {}
    for f in followings:
        by_leader.setdefault(int(f["leader_user_id"]), []).append(f)

    following_out: list[dict] = []
    # 「我已跟」节点总数（只算带单市场）—— 与 leader 上的口径一致
    owned_by_id = {n["node_id"]: n for n in _owned_nodes(all_nodes, p.user_id)}
    market_node_total = 0
    for lid, items in sorted(by_leader.items()):
        user = await user_service.get_user_by_id(lid)
        if not user:
            continue
        principal = await rbac_service.load_principal(store, user.username)
        has_cap = bool(principal) and permissions.can_be_leader(principal)
        primary = _primary_of(all_nodes, lid)

        by_group: dict[str, list[dict]] = {}
        for it in items:
            by_group.setdefault(it["group_id"], []).append(it)

        groups_out = []
        for gid, fs in by_group.items():
            g = all_groups.get(gid)
            if not g:
                continue  # 分组已被删除（理论上 delete_group 已级联），跳过
            # 分组是否**已死**（能力撤销 / 换主节点 / 模版不在本市场 / 分组禁用）。
            # 先不带 paused 判一次：暂停只是「不接新单」，关系与在跑任务都还在，
            # 与「已死」必须区分 —— 前端据此决定是暂停展示还是直接隐藏。
            dead_reason = follow_rules.marketable_reason(
                g, has_cap, primary.get("node_id") if primary else None,
                template_id=tmpl_map.get(str(g.get("strategy_id") or "")),
                market=follow_rules.FOLLOW_MARKET_TEMPLATE_IDS,
                paused=False,
            )
            leader_paused = bool(getattr(user, "follow_paused", False))
            if dead_reason is not None:
                reason, paused = dead_reason, False
            elif leader_paused:
                reason, paused = follow_rules.PAUSED_FOLLOW_REASON, True
            else:
                reason, paused = None, False
            fs = [f for f in fs if f["node_id"] in owned_by_id]
            if not fs:
                continue
            template_id = tmpl_map.get(str(g.get("strategy_id") or ""))
            strategy = strategies.get(g.get("strategy_id")) or {}
            mode = None
            if template_id == strategy_templates.TEMPLATE_3_ID:
                mode = "grid"
            elif template_id == strategy_templates.TEMPLATE_2_ID and strategy:
                rule = strategy_templates.pick_risk_sized_rule(strategy.get("rules"))
                mode = "trend_limit" if strategy_templates.is_limit_entry(rule) else "trend_market"
            groups_out.append({
                "mode": mode,
                "group_id": gid,
                "group_name": g.get("name"),
                "symbol": strategy.get("symbol") or g.get("strategy_symbol"),
                "strategy_name": strategy.get("name") or g.get("strategy_name"),
                # 模版 / 市场：前端据此把 AI 市场（tpl_1）的关系从【带单】列表里摘掉
                "strategy_template": template_id or None,
                "market": follow_rules.market_key_of(template_id),
                # 暂停 = 关系仍有效，只是这个带单员不再对外接单（与「已失效」不同）
                "paused": paused,
                "marketable": reason is None,
                "unmarketable_reason": reason,
                "active_task_count": active_counts.get(gid, 0),
                "my_nodes": [
                    {
                        **_node_brief(owned_by_id[f["node_id"]]),
                        "joined_at": f.get("joined_at"),
                        "follow_state": f.get("follow_state", "running"),
                        "leader_paused": f.get("leader_paused", False),
                    }
                    for f in sorted(fs, key=lambda x: x.get("joined_at") or 0)
                ],
            })
        my_group_count, my_node_count = follow_rules.my_follow_counts_in_market(
            items, all_groups, follow_rules.FOLLOW_MARKET_TEMPLATE_IDS, tmpl_map,
        )
        market_node_total += my_node_count
        following_out.append({
            "leader": {
                "leader_user_id": lid,
                "username": user.username,
                "display_name": user.display_name,
                "primary_node": _node_brief(primary),
                "followable_group_count": 0,
                "follower_node_count": 0,
                # 「我已跟」计数：**只算带单市场**（tpl_2 / tpl_3）。
                # 存量 AI 分组的关系在这里**可见**（便于人工清理），但不算本市场计数。
                "my_follow_group_count": my_group_count,
                "my_follow_node_count": my_node_count,
                "marketable": has_cap,
                # 暂停状态：跟单员据此看到「该带单员已暂停带单」
                "follow_paused": bool(getattr(user, "follow_paused", False)),
            },
            "groups": groups_out,
        })
    books = {g["group_id"]: g for item in following_out for g in item["groups"]
             if g["market"] == "follow" and (g["marketable"] or g["paused"])}
    node_ids = sorted({n["node_id"] for g in books.values() for n in g["my_nodes"]})
    snapshots = await asyncio.gather(*(store.get_account(nid) for nid in node_ids))
    accounts = {nid: account or {} for nid, account in zip(node_ids, snapshots)}
    metrics, group_profits = await my_follow.read_books(p.user_id, books, accounts)
    for entry in following_out:
        profits = [group_profits[g["group_id"]] for g in entry["groups"] if g["group_id"] in group_profits]
        entry["net_profit"] = round(sum(profits), 2) if profits else None
    for group in books.values():
        for node in group["my_nodes"]:
            account = accounts[node["node_id"]]
            magics = set(group.get("magics", {}).get(node["node_id"], []))
            node.update(
                leverage=account.get("leverage"), balance=account.get("balance"), server=account.get("server"),
                server_time_offset=account.get("server_time_offset"),
                positions=[pos for pos in account.get("positions") or [] if pos.get("magic") in magics],
            )
    return FollowMeResponse(
        following=following_out,
        applications=applications,
        summary={
            **metrics,
            "following_count": len(by_leader),
            # 计数也只算带单市场的关系（与 leader 上的口径一致）
            "follow_node_count": market_node_total,
            # 待审核节点数同样只算带单市场 —— AI 市场（tpl_1）的申请归【AI 交易】页
            "pending_node_count": len({
                r["node_id"] for r in applications
                if r["status"] == "pending"
                and str(r.get("template_id") or "") != strategy_templates.TEMPLATE_1_ID
            }),
        },
    )


# ---------------------------------------------------------------------------
# 加入跟单
# ---------------------------------------------------------------------------
@router.post("/me/state")
async def set_my_follow_state(body: FollowStateRequest, request: Request, store=Depends(get_store),
                              p: Principal = Depends(require_menu(MENU_FOLLOW))):
    try:
        return await my_follow.set_state(store, p, body, client_ip(request))
    except HTTPException as exc:
        await persist.audit(p.username, "follow_pause_mine" if body.paused else "follow_resume_mine",
                            params=body.model_dump(), result="failed", ip=client_ip(request),
                            category="follow", after={"reason": exc.detail})
        raise


@router.post("/join", response_model=FollowJoinResponse)
async def join_follow(
    body: FollowJoinRequest,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_menu(MENU_FOLLOW)),
) -> FollowJoinResponse:
    """提交带单申请，审核通过前不建立生效关系。"""
    try:
        return FollowJoinResponse(**await follow_requests.submit(
            store, p, body.leader_user_id, body.group_ids, body.node_ids, ip=client_ip(request),
        ))
    except HTTPException as exc:
        await persist.audit(p.username, "follow_request_create", str(body.leader_user_id),
            {"detail": exc.detail}, "failed", client_ip(request), category="follow")
        if exc.status_code == 409:
            raise HTTPException(400, exc.detail) from exc
        raise

# ---------------------------------------------------------------------------
# 暂停 / 恢复带单
# ---------------------------------------------------------------------------
@router.post("/pause", response_model=FollowPauseResponse)
async def set_follow_paused(
    body: FollowPauseRequest,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_menu(MENU_FOLLOW)),
) -> FollowPauseResponse:
    """暂停 / 恢复【带单】市场的对外接单。

    语义（三条，缺一不可）：
    ① 新的客户无法再加入该带单员名下的跟单分组（写侧拦截 + 展示侧置灰）；
    ② 已有跟单关系与在跑任务**不动** —— 等跟单员自行移出，本接口不碰
       任何跟单数据、不平任何仓（这是与「移出跟单」的本质区别）；
    ③ 之后触发的信号只发主节点，不再下发给跟单节点（服务端在分发侧收窄，
       webhook / 限价监听等非前端发起的信号同样被收窄）。

    只作用于【带单】市场（趋势 / 网格分组）。AI 市场（AI 智能加仓分组）有
    独立的开关（/api/ai-follow/pause），两边互不影响。

    权限：只能操作自己（管理员可代操作他人）—— 这是主人级的对外接单开关，
    不能被别人替他暂停。必须仍持有带单资格，否则暂停一个带不单的人没有意义。
    """
    if body.leader_user_id != p.user_id and not p.is_admin:
        raise HTTPException(status_code=403, detail="只能暂停自己的带单")

    user = await user_service.get_user_by_id(body.leader_user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=404, detail="带单员不存在或已停用")

    principal = await rbac_service.load_principal(store, user.username)
    if not principal or not permissions.can_be_leader(principal):
        raise HTTPException(status_code=400, detail="该用户暂未开放带单，无法暂停带单")

    before = bool(getattr(user, "follow_paused", False))
    if before == body.paused:
        # 幂等：状态没变就不写库（避免审计日志刷屏）
        return FollowPauseResponse(
            leader_user_id=user.id,
            follow_paused=before,
            paused_at=_paused_at(user.follow_paused_at) if before else None,
        )

    updated = await user_service.set_follow_paused(user.id, body.paused)
    if updated is None:
        raise HTTPException(status_code=404, detail="带单员不存在")

    await persist.audit(
        p.username, "pause_follow" if body.paused else "resume_follow", user.username,
        {"leader_user_id": user.id, "paused": body.paused},
        "ok", client_ip(request), category="follow",
        before={"follow_paused": before},
        after={"follow_paused": body.paused},
    )
    return FollowPauseResponse(
        leader_user_id=updated.id,
        follow_paused=bool(updated.follow_paused),
        paused_at=_paused_at(updated.follow_paused_at) if updated.follow_paused else None,
    )


def _paused_at(value: object) -> Optional[float]:
    """暂停时刻 -> Unix 秒（供前端展示「暂停于 …」）。"""
    if value is None:
        return None
    ts = getattr(value, "timestamp", None)
    try:
        return float(ts()) if callable(ts) else None
    except (TypeError, ValueError, OSError):
        return None


# ---------------------------------------------------------------------------
# 移出跟单
# ---------------------------------------------------------------------------
@router.post("/leave", response_model=FollowLeaveResponse)
async def leave_follow(
    body: FollowLeaveRequest,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_menu(MENU_FOLLOW)),
) -> FollowLeaveResponse:
    """把当前用户的若干节点移出带单员的若干分组。

    不要求带单员仍有 follow_leader 能力 —— 跟单员必须始终能自行清理自己的节点。
    close_tasks=True 时按「节点在该分组的子任务」逐个终止（复用现有 stop 路径）。

    **市场隔离**：只允许移出**带单市场**的分组。AI 分组（tpl_1）虽然因存量
    关系需要在【我的跟单】里可见（便于人工清理），但它的关系归【AI 交易】
    市场管 —— 在这里删掉会让跟单员在另一侧还自以为在跟。两个市场共用同一张
    关系表，所以这个校验必须在**写入侧**，不能只靠前端不显示。
    跨市场的分组会被跳过（关系不动）并在 skipped 里回报原因。
    """
    removed: list[dict] = []
    closing: list[dict] = []
    forced: list[dict] = []
    skipped: list[dict] = []
    stopped = 0

    keys = [node_lifecycle.node_key(nid) for nid in body.node_ids]
    for gid in dict.fromkeys(body.group_ids):
        gid = gid.strip()
        if not gid:
            continue
        async with node_lifecycle.locked(node_lifecycle.group_key(gid), *keys):
            group = await store.get_group(gid)
            if not group:
                continue
            strategy_id = str(group.get("strategy_id") or "")
            templates = _template_ids_of(await _strategies_of([group], store))
            if strategy_id and strategy_id not in templates:
                templates.update(await follow_service.template_ids_from_db({strategy_id}))
            reason = follow_rules.leave_market_skip_reason(templates.get(strategy_id), follow_rules.FOLLOW_MARKET_TEMPLATE_IDS)
            if not permissions.same_owner(group.get("owner_user_id"), body.leader_user_id):
                reason = "分组带单员已变更，请刷新"
            if reason:
                skipped.append({"group_id": gid, "group_name": group.get("name"), "reason": reason})
                continue
            node_ids = [
                nid for nid in (body.node_ids or [])
                if follow_service.follows_node(group, nid, p.user_id)
            ]
            if not node_ids:
                continue
            if body.close_tasks:
                for nid in node_ids:
                    outcome = await _stop_following_subtasks(store, gid, nid, follower_user_id=p.user_id)
                    if outcome["status"] == "closing":
                        closing.append(outcome)
                    elif outcome["status"] == "forced":
                        forced.append(outcome)
                    if outcome["status"] != "none":
                        stopped += 1
            await follow_service.remove_following(
                store, group_id=gid, node_ids=node_ids, follower_user_id=p.user_id,
            )
            removed.append({"group_id": gid, "node_ids": node_ids})

    warning = None
    if stopped and body.close_tasks is False:
        warning = "存在进行中的任务，移出后不会停止，将继续按策略运行至结束"

    user = await user_service.get_user_by_id(body.leader_user_id)
    await persist.audit(
        p.username, "leave_follow", (user or _Stub(body.leader_user_id)).username,
        {
            "leader_user_id": body.leader_user_id,
            "group_ids": [r["group_id"] for r in removed],
            "node_ids": body.node_ids,
            "close_tasks": body.close_tasks,
            "stopped_subtasks": stopped,
            "skipped_group_ids": [s["group_id"] for s in skipped],
        },
        "ok", client_ip(request), category="follow",
        before=None,
        after={"removed": removed, "closing": closing, "forced": forced, "skipped": skipped},
    )
    return FollowLeaveResponse(
        removed=removed, closing=closing, forced=forced, warning=warning,
        skipped=skipped,
    )


class _Stub:
    """用户已删除时的兜底（删除用户时已清过跟单，这里只是审计 target 兜底）。"""

    def __init__(self, user_id: int) -> None:
        self.username = f"user#{user_id}"


async def _stop_following_subtasks(store: RedisStore, group_id: str, node_id: str, *, follower_user_id: int | None = None) -> dict:
    """终止某节点在某分组的在跑子任务；返回 closing / forced / none 三态之一。

    复用 group_dispatcher.close_subtask（在线下发 strategy_stop 标 closing，
    离线强制收口并把平仓入队等重连补发），不另写一套强平逻辑 —— 平仓口径
    必须与手动 CLOSE 完全一致，否则会出现「移出跟单平不掉仓」的口径分裂。
    """
    from .group_dispatcher import GroupDispatcher

    dispatcher = GroupDispatcher(store)

    outcome: dict = {
        "node_id": node_id, "group_id": group_id, "status": "none",
        "dispatch_ids": [], "magic": None,
    }
    subs = [
        s for s in await group_persist.active_subtasks(group_id)
        if s.get("node_id") == node_id
    ]
    if subs and follower_user_id is not None:
        current = await my_follow.own_dispatches(follower_user_id, node_id, group_id, [s["dispatch_id"] for s in subs])
        subs = [s for s in subs if s["dispatch_id"] in current]
    for sub in subs:
        try:
            r = await dispatcher.close_subtask(
                group_id, int(sub["dispatch_id"]), reason="leave_follow",
            )
        except ValueError:
            # 已被并发收口（终态），跳过
            continue
        status = r.get("status")
        if status in ("closing", "forced"):
            outcome["status"] = "forced" if status == "forced" else outcome["status"]
            outcome["dispatch_ids"].append(int(sub["dispatch_id"]))
            outcome["magic"] = sub.get("magic") or outcome["magic"]
    if outcome["dispatch_ids"] and outcome["status"] == "none":
        outcome["status"] = "closing"
    return outcome


# ---------------------------------------------------------------------------
# 自动自跟单
# ---------------------------------------------------------------------------
@router.post("/auto-reconcile", response_model=AutoReconcileResult)
async def auto_reconcile(
    body: AutoReconcileRequest,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_menu(MENU_FOLLOW)),
) -> AutoReconcileResult:
    """自动自跟单对账：把本人的非主节点补建成其带单源分组的跟单成员。

    正常情况下**不需要**手动调用 —— 节点开通 / 建分组 / 换主节点这三个触发点
    会自动对账。这个接口是给「想立刻补齐」的场景用的（幂等，重复调用无副作用）。

    权限：本人可对自己调用；管理员可对任意用户调用。
    """
    from . import follow_auto_service
    target_id = body.user_id if body.user_id is not None else p.user_id
    if target_id != p.user_id and not p.is_admin:
        raise HTTPException(status_code=403, detail="只能对账自己的自动跟单")
    result = await follow_auto_service.reconcile_for_owner(
        store, target_id, actor=p, ip=client_ip(request),
    )
    return AutoReconcileResult(**result)


@router.patch("/auto-follow")
async def set_auto_follow(
    body: AutoFollowToggleRequest,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_admin),
) -> dict:
    """管理员止血阀：按用户开关自动自跟单。

    **仅管理员**。用户侧没有这个入口 —— 自动自跟单是功能的固有行为，
    用户想退出走「频道页移除成员」或「停用节点」（粒度=分组×节点，更细）。

    关闭时**不删除**已建立的关系：关 = 不再新增，已生效的关系仍在跑。
    需要彻底停掉 → 走 /api/follow/leave 或频道页移除。
    """
    async with SessionLocal() as session:
        user = await session.get(User, body.user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        before = bool(getattr(user, "auto_follow_own_groups", True))
        user.auto_follow_own_groups = bool(body.enabled)
        await session.commit()
        await session.refresh(user)
    await persist.audit(
        p.username, "follow_auto_follow_toggle", user.username,
        {"user_id": body.user_id, "enabled": bool(body.enabled)},
        "ok", client_ip(request), category="follow",
        before={"auto_follow_own_groups": before},
        after={"auto_follow_own_groups": bool(body.enabled)},
    )
    return {"user_id": body.user_id, "enabled": bool(body.enabled)}
