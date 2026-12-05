"""complete_single_rounds 的加锁方式回归：必须只锁 group_follower_node。

线上死锁（InnoDB LATEST DETECTED DEADLOCK）根因：原来的
`group_follower_node JOIN group_task_dispatch ... FOR UPDATE` 在两个并发
事务里走了不同的索引路径（`ix_group_task_dispatch_task_id` vs `PRIMARY`），
按相反顺序加锁，必然交叉等待 -> MySQL 报 1213，整个事务回滚。

修复方式是拆成两步：先只读 dispatch（不加锁），再只对
`group_follower_node` 加 `FOR UPDATE`。

sqlite 测不出真死锁（单写锁），所以这里**直接断言生成的 SQL**：
带 FOR UPDATE 的那条只能涉及 group_follower_node，不得碰 group_task_dispatch。
这才是死锁的直接成因。
"""
from datetime import datetime

import pytest
from sqlalchemy import delete, select
from sqlalchemy.dialects import mysql

from app import ai_follow_runtime
from app.db import SessionLocal, init_db
from app.orm import GroupFollowerNode, GroupSignalTask, GroupTaskDispatch


@pytest.fixture(autouse=True)
async def _clean():
    await init_db()
    async with SessionLocal() as s:
        for table in (GroupFollowerNode, GroupTaskDispatch, GroupSignalTask):
            await s.execute(delete(table))
        await s.commit()


def _compile(stmt) -> str:
    return str(stmt.compile(dialect=mysql.dialect()))


async def _make_dispatch(session, *, task_id, node_id, group_id, status,
                          follow_settings=None, opened_at=None, total_orders=0):
    """建一条子任务 + 一条指向它的跟单关系。"""
    task = await session.get(GroupSignalTask, task_id)
    if task is None:
        task = GroupSignalTask(task_id=task_id, signal_id=f"sig_{task_id}",
                               group_id=group_id, group_name="g", status="running")
        session.add(task)
        await session.flush()
    dispatch = GroupTaskDispatch(
        task_id=task_id, signal_id=f"sig_{task_id}", group_id=group_id,
        node_id=node_id, symbol="XAUUSD", status=status,
        follow_settings_json=follow_settings,
        opened_at=opened_at, total_orders=total_orders,
    )
    session.add(dispatch)
    await session.flush()
    relation = GroupFollowerNode(
        group_id=group_id, node_id=node_id, follower_user_id=99,
        follow_state="running", leader_paused=False, leader_user_id=77,
        follow_settings_json=follow_settings,
        single_dispatch_id=dispatch.id,
    )
    session.add(relation)
    await session.flush()
    return dispatch.id, relation.id


class _DispatchRow:
    """模拟 SQLAlchemy 的 Row：支持属性访问（`row.id`）。"""

    def __init__(self, id, group_id, node_id, follow_settings_json, opened_at, total_orders):
        self.id = id
        self.group_id = group_id
        self.node_id = node_id
        self.follow_settings_json = follow_settings_json
        self.opened_at = opened_at
        self.total_orders = total_orders


class _RecordingSession:
    """记录生成的 SQL，并按查询类型返回可控结果。

    dispatch_rows: 第一步（读 dispatch）返回的行；为空则整段提前返回。
    relation_rows: 第二步（锁 follower_node）返回的行。
    """

    def __init__(self, dispatch_rows=None, relation_rows=None):
        self.captured: list[str] = []
        self._dispatch_rows = dispatch_rows if dispatch_rows is not None else [
            _DispatchRow(1, "grp_x", "nd_x", {"application_id": 7}, None, 0)
        ]
        self._relation_rows = relation_rows if relation_rows is not None else []

    async def execute(self, stmt):
        sql = _compile(stmt)
        self.captured.append(sql)
        if "group_follower_node" in sql:
            return _RowsResult(self._relation_rows)
        return _RowsResult(self._dispatch_rows)


@pytest.mark.asyncio
async def test_lock_sql_never_locks_dispatch_table():
    """核心回归：FOR UPDATE 只能落在 group_follower_node 上。"""
    session = _RecordingSession()
    await ai_follow_runtime.complete_single_rounds(session, 9001)

    captured = session.captured
    assert captured, "应当至少执行一次查询"
    locked = [sql for sql in captured if "FOR UPDATE" in sql]
    assert locked, "应当有带 FOR UPDATE 的查询（锁住要改的表）"
    for sql in locked:
        assert "group_follower_node" in sql, (
            "带 FOR UPDATE 的查询必须锁 group_follower_node；实际：%s" % sql
        )
        assert "group_task_dispatch" not in sql, (
            "不得对 group_task_dispatch 加排它锁 —— 这是线上死锁的直接成因；实际：%s" % sql
        )


@pytest.mark.asyncio
async def test_dispatch_read_query_has_no_for_update():
    """第一步（读 dispatch）必须是不加锁的普通 SELECT。"""
    session = _RecordingSession()
    await ai_follow_runtime.complete_single_rounds(session, 9001)

    dispatch_sql = [s for s in session.captured if "group_task_dispatch" in s]
    assert dispatch_sql, "应当有读取 dispatch 的查询"
    for sql in dispatch_sql:
        assert "FOR UPDATE" not in sql, (
            "读 dispatch 的查询不该加锁；实际：%s" % sql
        )


@pytest.mark.asyncio
async def test_relation_lock_query_is_ordered_by_id():
    """加锁查询必须按 id 排序，保证并发事务的加锁顺序一致。"""
    session = _RecordingSession()
    await ai_follow_runtime.complete_single_rounds(session, 9001)

    locked = [s for s in session.captured if "FOR UPDATE" in s]
    assert locked, "应当有带 FOR UPDATE 的查询"
    for sql in locked:
        assert "ORDER BY" in sql.upper(), (
            "加锁查询必须带 ORDER BY 以统一加锁顺序；实际：%s" % sql
        )
        assert "group_follower_node.id ASC" in sql, (
            "应当按 group_follower_node.id 升序加锁；实际：%s" % sql
        )


@pytest.mark.asyncio
async def test_complete_single_rounds_stops_relation_on_terminal_dispatch():
    """行为不能变：终态且 application_id 匹配时，跟单关系要被置为 stopped。"""
    async with SessionLocal() as session:
        _dispatch_id, relation_id = await _make_dispatch(
            session, task_id=9002, node_id="nd_b", group_id="grp_2",
            status="done", follow_settings={"application_id": 11},
            opened_at=datetime.now(), total_orders=1,
        )
        await session.commit()

    async with SessionLocal() as session:
        await ai_follow_runtime.complete_single_rounds(session, 9002)
        await session.commit()

    async with SessionLocal() as session:
        relation = await session.get(GroupFollowerNode, relation_id)
        assert relation is not None
        assert relation.follow_state == "stopped"


@pytest.mark.asyncio
async def test_complete_single_rounds_clears_single_dispatch_when_no_trade():
    """没开过仓的终态子任务：清掉 single_dispatch_id（而不是置 stopped）。"""
    async with SessionLocal() as session:
        _dispatch_id, relation_id = await _make_dispatch(
            session, task_id=9003, node_id="nd_c", group_id="grp_3",
            status="done", follow_settings={"application_id": 13},
            opened_at=None, total_orders=0,
        )
        await session.commit()

    async with SessionLocal() as session:
        await ai_follow_runtime.complete_single_rounds(session, 9003)
        await session.commit()

    async with SessionLocal() as session:
        relation = await session.get(GroupFollowerNode, relation_id)
        assert relation is not None
        assert relation.single_dispatch_id is None
        assert relation.follow_state == "running"


@pytest.mark.asyncio
async def test_complete_single_rounds_ignores_mismatched_application():
    """application_id 不匹配时不动关系（原 JOIN 的过滤语义必须保留）。"""
    async with SessionLocal() as session:
        dispatch_id, relation_id = await _make_dispatch(
            session, task_id=9004, node_id="nd_d", group_id="grp_4",
            status="done", follow_settings={"application_id": 17},
            opened_at=datetime.now(), total_orders=1,
        )
        relation = await session.get(GroupFollowerNode, relation_id)
        relation.follow_settings_json = {"application_id": 999}
        await session.commit()

    async with SessionLocal() as session:
        await ai_follow_runtime.complete_single_rounds(session, 9004)
        await session.commit()

    async with SessionLocal() as session:
        relation = await session.get(GroupFollowerNode, relation_id)
        assert relation is not None
        assert relation.follow_state == "running"
        assert relation.single_dispatch_id == dispatch_id


@pytest.mark.asyncio
async def test_complete_single_rounds_ignores_group_node_mismatch():
    """分组 / 节点对不上时不动关系（原 JOIN 的关联条件必须保留）。"""
    async with SessionLocal() as session:
        _dispatch_id, relation_id = await _make_dispatch(
            session, task_id=9005, node_id="nd_e", group_id="grp_5",
            status="done", follow_settings={"application_id": 19},
            opened_at=datetime.now(), total_orders=1,
        )
        relation = await session.get(GroupFollowerNode, relation_id)
        relation.group_id = "grp_other"
        await session.commit()

    async with SessionLocal() as session:
        await ai_follow_runtime.complete_single_rounds(session, 9005)
        await session.commit()

    async with SessionLocal() as session:
        relation = await session.get(GroupFollowerNode, relation_id)
        assert relation is not None
        assert relation.follow_state == "running"


@pytest.mark.asyncio
async def test_complete_single_rounds_noop_without_terminal_dispatch():
    """没有终态子任务时什么都不做（不产生额外锁）。"""
    async with SessionLocal() as session:
        await _make_dispatch(
            session, task_id=9006, node_id="nd_f", group_id="grp_6",
            status="running", follow_settings={"application_id": 21},
        )
        await session.commit()

    session = _RecordingSession(dispatch_rows=[])
    await ai_follow_runtime.complete_single_rounds(session, 9006)
    assert not [s for s in session.captured if "FOR UPDATE" in s], (
        "没有终态子任务时不该去锁 group_follower_node；实际：%s" % session.captured
    )


class _RowsResult:
    """模拟 SQLAlchemy 的 Result：`.scalars().all()` 是**同步**链式调用。

    SQLAlchemy 2.0 的异步引擎里，`await session.execute(...)` 得到的 Result
    上，`.all()` / `.scalars()` 都是同步方法。
    """

    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows
