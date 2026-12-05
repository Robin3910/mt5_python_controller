"""AI 跟单配置随子任务冻结，单次跟单与任务终态同事务收口。"""
from sqlalchemy import select

from . import group_rules, strategy_templates
from .orm import GroupFollowerNode, GroupSignalTask, GroupTaskDispatch


async def prepare_dispatch(session, task_id, group_id, node_id):
    task = await session.get(GroupSignalTask, task_id)
    if not task or (task.strategy_snapshot_json or {}).get("template_id") != strategy_templates.TEMPLATE_1_ID:
        return None, None, None
    relation = await session.scalar(select(GroupFollowerNode).where(
        GroupFollowerNode.group_id == group_id, GroupFollowerNode.node_id == node_id,
    ).with_for_update())
    if not relation:
        return None, None, None
    settings = relation.follow_settings_json
    if relation.follow_state != "running" or relation.leader_paused:
        return relation, settings, "跟单已暂停或停止"
    if settings and settings.get("run_mode") == "single" and relation.single_dispatch_id is not None:
        return relation, settings, "单次跟单已启动一轮策略"
    return relation, settings, None


async def complete_single_rounds(session, task_id):
    """收口单次跟单：任务终态时把对应跟单关系标记为 stopped。

    ## 为什么拆成两次查询（而不是一条 JOIN ... FOR UPDATE）

    线上死锁报告（InnoDB LATEST DETECTED DEADLOCK）显示两个并发事务
    执行**同一条** JOIN 语句，却因为优化器在不同数据分布下选到了不同的
    索引路径，从而按相反顺序加锁：

    - 事务 A：先持 `ix_group_task_dispatch_task_id` 的锁（按 task_id 过滤），
      再等 `PRIMARY` 的锁（按 id 关联）；
    - 事务 B：先持 `PRIMARY` 的锁，再等 `ix_group_task_dispatch_task_id`。

    两边各持一半对方要的东西，必然交叉等待，MySQL 判定死锁 1213，
    **整个事务回滚**。这条路径每次策略心跳都会调用，是全库死锁的主要来源。

    拆开之后：

    1. 第一步只**读** `group_task_dispatch`（不加锁），取出终态子任务的
       `id` 与 `follow_settings_json`；
    2. 第二步只对 `group_follower_node` 加 `FOR UPDATE` 锁 —— 这才是
       真正会被修改的表。

    这样就**彻底不再锁 `group_task_dispatch`**，两个事务的加锁对象只剩
    `group_follower_node`（而且按 `id` 升序，顺序一致），死锁从根上消失。

    代价是多一次往返查询，但 `group_follower_node` 只有百来行，
    `group_task_dispatch` 的 task_id 过滤也走索引，两步都是毫秒级 ——
    比起死锁回滚（整个事务重跑）划算得多。
    """
    # 第一步：只读终态子任务。刻意不加 FOR UPDATE ——
    # 这一步不修改 dispatch 行，没必要为它拿排它锁。
    dispatch_rows = (
        await session.execute(
            select(
                GroupTaskDispatch.id,
                GroupTaskDispatch.group_id,
                GroupTaskDispatch.node_id,
                GroupTaskDispatch.follow_settings_json,
                GroupTaskDispatch.opened_at,
                GroupTaskDispatch.total_orders,
            ).where(
                GroupTaskDispatch.task_id == task_id,
                GroupTaskDispatch.status.in_(group_rules.SUBTASK_TERMINAL),
            )
        )
    ).all()
    if not dispatch_rows:
        return

    # 第二步：只锁 group_follower_node（真正要改的表）。按 id 升序加锁，
    # 保证并发事务的加锁顺序一致。
    # 关联条件与原来那条 JOIN 完全一致：single_dispatch_id 指向子任务，
    # 且分组 / 节点要对得上。
    relations = (
        await session.execute(
            select(GroupFollowerNode).where(
                GroupFollowerNode.single_dispatch_id.in_([r.id for r in dispatch_rows]),
            ).order_by(GroupFollowerNode.id.asc()).with_for_update()
        )
    ).scalars().all()
    if not relations:
        return

    dispatch_by_id = {r.id: r for r in dispatch_rows}
    for relation in relations:
        dispatch = dispatch_by_id.get(relation.single_dispatch_id)
        if dispatch is None:
            continue
        # 与原 JOIN 一致：分组 / 节点必须对得上这个子任务
        if relation.group_id != dispatch.group_id or relation.node_id != dispatch.node_id:
            continue
        settings = dispatch.follow_settings_json or {}
        if settings.get("application_id") != (relation.follow_settings_json or {}).get("application_id"):
            continue
        if dispatch.opened_at is None and not dispatch.total_orders:
            relation.single_dispatch_id = None
        elif relation.follow_state != "stopped":
            from .ai_application_store import audit
            relation.follow_state = "stopped"
            audit(session, None, "ai_follow_single_complete", relation.id,
                  after={"group_id": relation.group_id, "node_id": relation.node_id, "dispatch_id": dispatch.id})
