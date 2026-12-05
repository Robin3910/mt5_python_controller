"""自动自跟单：把本人的非主节点补建成其带单源分组的跟单成员（免申请免审核）。

为什么存在这个模块
------------------
系统里「子节点」就是**同一用户自己的非主节点**（`nodes.is_primary=False`），
所以本功能是**自跟单**：跟单员与带单员是同一个人（同一个 `user_id`）。
既有的手工路径要求「申请 + 带单员审核」——自跟单场景下就是「自己申请自己审」，
两个动作都要人点，正是本模块要消除的。

既有能力的复用（本模块**不另写一套校验**）
----------------------------------------
| 校验项 | 复用 |
|---|---|
| 带单源分组判定 | `follow_rules.followable_groups` |
| 审批通过的全部校验与副作用 | `follow_requests.review` |
| 写生效关系 | `follow_service.write_following` |
| 刷新分组缓存 | `follow_service._refresh_groups` |
| 审计 | `follow_requests.audit` |
| 「曾被拒绝 / 曾被移出 → 不再自动跟」 | `follow_inheritance._skip_reason`（只用后半段，见下） |

三条红线（任何实现不得违反）
--------------------------
1. **主节点永不参与**：主节点是带单源，让它跟自己的单会造成信号回流。
2. **人工移除过的不自动复活**：自动跟单只在**首次**建立；一旦用户手动移出 /
   带单员移除 / 拒绝过，以人工为准，该 (分组, 节点) 组合不再自动重建。
3. **用户永远能自行退出**：靠「频道页移除成员」（粒度=分组×节点）或「停用节点」，
   两条既有路径语义与手工关系完全一致。

「_skip_reason 只用后半段」的坑
------------------------------
`follow_inheritance._skip_reason` 对 **pending** 行先返回「主动申请仍需人工审核」——
那是**继承**场景的要求（那里 pending 必须等人审）。
本功能恰恰要**自动批准**那个 pending，若整段照抄，所有「用户手动申请过」的组合
都会被跳过，自动批准这条路径永远走不到。
所以判定顺序必须是：**先看有没有 pending → 有就自动批准；没有 pending 时，
才用 `_skip_reason` 判定 rejected / cancelled 的历史。**
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select

from . import follow_rules, follow_service, permissions, rbac_service
from .db import SessionLocal
from .orm import FollowRequest, GroupFollowerNode, Node, NodeGroupMember, User
from .redis_store import RedisStore

logger = logging.getLogger(__name__)

# 已被人工介入（移出 / 拒绝）的组合不再自动重建 —— 与 follow_inheritance._skip_reason 同源
MANUAL_REJECT_REASONS = ("带单员已移出该节点", "跟单已移出")
MANUAL_REJECT_REASON = "目标组曾拒绝或移出该节点，请主动重新申请"


async def reconcile_for_owner(
    store: RedisStore,
    owner_user_id: int,
    *,
    actor=None,
    ip: str | None = None,
) -> dict:
    """把该用户的非主节点补建成其带单源分组的跟单成员。

    语义：把本人的非主节点拉进**自己还没在里面的**带单源分组。
    已在该分组里的非主节点（作为 owner 成员）**跳过** —— 它本来就在
    `participant_ids`（owner 成员 + 跟单成员）里，天然收得到信号，
    不需要跟单关系（见设计文档 §7.3）。

    幂等：重复调用不产生重复行（`uq_follow_group_node` 唯一约束）。

    返回 {"adopted": [...], "skipped": [...], "groups": N, "nodes": N}
    """
    uid = permissions.normalize_owner(owner_user_id)
    empty = {"adopted": [], "skipped": [], "groups": 0, "nodes": 0}
    if uid is None:
        return empty

    async with SessionLocal() as session:
        user = await session.get(User, uid)
        if user is None or not user.is_active:
            return empty
        # 管理员止血阀：关掉就完全不建关系
        if not getattr(user, "auto_follow_own_groups", True):
            return empty
        principal = await rbac_service.load_principal(store, user.username)
        if principal is None or not permissions.can_menu(principal, permissions.MENU_FOLLOW):
            return empty
        # 必须持带单能力：带单源分组是「带单员」的东西，没有 follow_leader
        # 能力的人不构成带单源（`follow_requests.review` 也要求这一条）。
        if not permissions.can_be_leader(principal):
            return empty

    # ── 1. 本人节点（Redis 缓存为准）──
    all_nodes = await store.all_nodes()
    owned = [
        n for n in all_nodes
        if isinstance(n, dict) and permissions.same_owner(n.get("owner_user_id"), uid)
    ]
    # ── 2. 主节点（没有主节点就没有带单源分组）──
    primary = follow_rules.primary_node_of(owned, uid)
    if not primary:
        return empty
    primary_id = str(primary.get("node_id"))

    # ── 3. 可跟分组（带单市场，与带单广场 / 详情 / join 同一口径）──
    all_groups = await store.all_groups()
    strategies = await follow_service._strategies_of(all_groups, store)
    # 模版快照 = 缓存优先 + 回源补齐缺失（与 follow_api 的列表 / 详情同一口径）
    tmpl_map = {sid: str(st.get("template_id") or "") for sid, st in strategies.items()}
    missing = {sid for sid in strategies if not tmpl_map.get(sid)}
    if missing:
        tmpl_map.update(await follow_service.template_ids_from_db(missing))
    groups = follow_rules.followable_groups(
        all_groups, uid, primary_id,
        market=follow_rules.FOLLOW_MARKET_TEMPLATE_IDS,
        strategy_templates_map=tmpl_map,
    )
    if not groups:
        return empty

    # ── 4. 候选节点：已开通 + 已启用 + 非主节点 ──
    candidates = [
        n for n in owned
        if n.get("approval_status") == "approved"
        and n.get("enabled", True)
        and not n.get("is_primary")
    ]
    if not candidates:
        return empty

    adopted: list[dict] = []
    skipped: list[dict] = []
    affected_groups: set[str] = set()
    group_ids = [str(g.get("group_id")) for g in groups]

    # ── 5a. 只读阶段：算出每个 (分组, 节点) 该做什么 ──
    #
    # ⚠️ 这一阶段**只读不写**，且必须在写事务之外。原因：
    # `follow_requests.review`（自动批准 pending 用）会自己开一个 session 写库，
    # 若此时外面还持着一个开着读事务的 session，SQLite 会「database is locked」——
    # 读写两个连接互相等死。所以这里先把所有决策算完，**关掉 session**，
    # 再进写入阶段。
    plan: list[dict] = []
    async with SessionLocal() as session:
        # 已生效关系与分组成员一次性取回，避免逐对查库
        existing_relations = {
            (r.group_id, r.node_id)
            for r in (await session.scalars(
                select(GroupFollowerNode).where(GroupFollowerNode.group_id.in_(group_ids))
            )).all()
        }
        owner_members = {
            (r.group_id, r.node_id)
            for r in (await session.scalars(
                select(NodeGroupMember).where(NodeGroupMember.group_id.in_(group_ids))
            )).all()
        }
        histories: dict[tuple[str, str], list[FollowRequest]] = {}
        for r in (await session.scalars(
            select(FollowRequest).where(
                FollowRequest.group_id.in_(group_ids),
                FollowRequest.follower_user_id == uid,
                FollowRequest.leader_user_id == uid,
            ).order_by(FollowRequest.id.desc())
        )).all():
            histories.setdefault((r.group_id, r.node_id), []).append(r)

        for group in groups:
            gid = str(group.get("group_id"))
            for node in candidates:
                nid = str(node.get("node_id"))
                key = (gid, nid)
                # (a) 已是该分组的 owner 成员 → 天然收信号，不需要跟单关系
                if key in owner_members:
                    skipped.append({"group_id": gid, "node_id": nid,
                                    "reason": "节点已是该分组的自有成员，天然接收信号"})
                    continue
                # (b) 已有生效关系
                if key in existing_relations:
                    skipped.append({"group_id": gid, "node_id": nid, "reason": "已跟随该分组"})
                    continue

                history = histories.get(key) or []
                pending = next((r for r in history if r.status == "pending"), None)
                if pending is not None:
                    # (c) 有 pending 手工申请 → 直接批准（走既有审批收口处）
                    plan.append({"action": "approve", "group": group, "node": node,
                                 "gid": gid, "nid": nid, "request_id": pending.id})
                    continue

                # (d) 历史上被拒绝 / 被移出 → 不复活
                manual = _manual_decision(history)
                if manual:
                    skipped.append({"group_id": gid, "node_id": nid, "reason": manual})
                    continue

                # (e) 其余 → 新建关系
                plan.append({"action": "create", "group": group, "node": node,
                             "gid": gid, "nid": nid})

    # ── 5b. 写入阶段 ──
    # pending 的自动批准走 `follow_requests.review`（自带事务），**逐条**执行，
    # 不与本函数的写入事务重叠 —— 否则两个写连接互相等死。
    for item in plan:
        if item["action"] == "approve":
            ok, reason = await _approve_pending(store, item["request_id"], principal, ip=ip)
            if ok:
                affected_groups.add(item["gid"])
                adopted.append({"group_id": item["gid"], "node_id": item["nid"],
                                "request_id": item["request_id"], "source": "auto_pending"})
            else:
                skipped.append({"group_id": item["gid"], "node_id": item["nid"], "reason": reason})

    # 新建关系：走一个自己的写事务
    creates = [i for i in plan if i["action"] == "create"]
    if creates:
        async with SessionLocal() as session:
            for item in creates:
                reason = await _create_relation(
                    session, item["group"], item["node"], uid, primary_id)
                if reason:
                    skipped.append({"group_id": item["gid"], "node_id": item["nid"],
                                    "reason": reason})
                    continue
                affected_groups.add(item["gid"])
                adopted.append({"group_id": item["gid"], "node_id": item["nid"],
                                "source": "auto"})
            await session.commit()

    # ── 6. 刷新受影响分组的缓存 ──
    if affected_groups:
        await follow_service._refresh_groups(store, affected_groups)

    # ── 7. 汇总审计 ──
    if adopted:
        from . import follow_requests
        async with SessionLocal() as session:
            follow_requests.audit(
                session, actor, "follow_auto_reconcile", uid,
                after={"adopted": len(adopted), "skipped": len(skipped),
                       "groups": len(groups), "nodes": len(candidates)},
                params={"owner_user_id": uid}, ip=ip,
            )
            await session.commit()

    return {"adopted": adopted, "skipped": skipped,
            "groups": len(groups), "nodes": len(candidates)}


def _manual_decision(history: list[FollowRequest]) -> Optional[str]:
    """该 (分组, 节点) 组合是否被人工介入过（拒绝 / 移出）。

    判定口径与 `follow_inheritance._skip_reason` 的后半段一致：
    rejected，或 cancelled 且 reason 属于「人工移出」这两类。
    """
    for row in history:
        if row.status == "rejected":
            return MANUAL_REJECT_REASON
        if row.status == "cancelled" and row.reason in MANUAL_REJECT_REASONS:
            return MANUAL_REJECT_REASON
    return None


async def _approve_pending(
    store: RedisStore, request_id: int, principal, *, ip: str | None,
) -> tuple[bool, str]:
    """把一条 pending 的手工申请自动批准。

    复用 `follow_requests.review` —— 审批通过的全部校验与副作用都收在那一处，
    重建申请单等于把那套逻辑复制一遍，日后必然漂移。

    `review` **自带事务**（自己开 session），所以：
    - 调用它时外面不能有开着的 session（SQLite 会 database is locked）；
    - 这里只传 `request_id`，不传行对象 —— 行对象属于已关闭的那个 session。

    它会抛 409 表示「带单源或策略已变更」（申请后主节点换过等时序差异）——
    那是**正常差异**不是错误，记为 skip，不让整个 reconcile 失败。
    """
    from . import follow_requests
    try:
        await follow_requests.review(store, principal, request_id, approve=True, ip=ip)
    except HTTPException as exc:
        detail = getattr(exc, "detail", None)
        return False, str(detail or "审批未通过")
    except Exception as exc:  # noqa: BLE001
        logger.warning("自动批准申请失败 request_id=%s: %s", request_id, exc)
        return False, f"审批未通过：{exc}"
    return True, ""


async def _create_relation(
    session, group: dict, node: dict, uid: int, primary_id: str,
) -> Optional[str]:
    """新建一条自跟单关系；返回 None 表示成功，否则返回跳过原因。

    必须**同时**写两张表：
    - `group_follower_node`：生效关系（真正收信号）
    - `follow_request`：带单员移除成员的入口是先查这张表再查生效关系，
      只有生效关系没有申请单的话，这个节点就成了「移不出去」的僵尸跟单成员。
    """
    from . import follow_requests
    gid = str(group.get("group_id"))
    nid = str(node.get("node_id"))
    try:
        await follow_service.write_following(
            session, group_id=gid, node_id=nid,
            follower_user_id=uid, leader_user_id=uid,
            leader_primary_node_id=primary_id,
            follow_state="running", restart_stopped=False,
        )
    except HTTPException as exc:
        return str(getattr(exc, "detail", None) or "写入跟单关系失败")

    strategy_id = group.get("strategy_id") or None
    row = FollowRequest(
        group_id=gid, node_id=nid, follower_user_id=uid, leader_user_id=uid,
        owner_user_id=uid, leader_primary_node_id=primary_id,
        strategy_id=strategy_id,
        snapshot={"name": node.get("name"), "mt5_login": node.get("mt5_login"),
                  "is_primary": False, "group_name": group.get("name"),
                  "follow_state": "running"},
        source="auto", status="approved", pending_key=None,
        reviewer_user_id=uid, reviewed_at=datetime.now(),
    )
    session.add(row)
    await session.flush()
    return None
