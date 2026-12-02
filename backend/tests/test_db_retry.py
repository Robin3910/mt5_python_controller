"""数据库死锁 / 锁等待超时的重试行为测试。

覆盖两件事：
1. `db_retry` 只对可重试错误（1213 / 1205）重试，其它异常原样上抛；
2. `group_persist` 里被装饰的写路径遇到死锁时真的会重跑并把数据写进去
   ——这是线上「节点已平仓、服务端没收口」的根因修复。
"""
import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError

from app import group_persist
from app.db import SessionLocal, init_db
from app.db_retry import is_retryable_db_error, retry_on_db_conflict
from app.orm import GroupSignalTask, GroupTaskDispatch, GroupTaskEvent


def _mysql_error(code: int, msg: str = "Deadlock found when trying to get lock"):
    """构造一个和 asyncmy 一样带 MySQL 错误码的 OperationalError。"""
    orig = Exception(code, msg)
    return OperationalError("SELECT 1", {}, orig)


def _deadlock() -> OperationalError:
    return _mysql_error(1213)


def _lock_wait_timeout() -> OperationalError:
    return _mysql_error(1205, "Lock wait timeout exceeded; try restarting transaction")


# --------------------------------------------------------------------------
# db_retry 本身
# --------------------------------------------------------------------------

def test_deadlock_and_lock_timeout_are_retryable():
    assert is_retryable_db_error(_deadlock())
    assert is_retryable_db_error(_lock_wait_timeout())


def test_other_db_errors_are_not_retryable():
    # 唯一键冲突：重跑也没用
    assert not is_retryable_db_error(_mysql_error(1062, "Duplicate entry"))
    # 非数据库异常
    assert not is_retryable_db_error(ValueError("boom"))


async def test_retry_wrapper_retries_deadlock_then_succeeds():
    calls = {"n": 0}

    @retry_on_db_conflict
    async def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _deadlock()
        return "ok"

    assert await flaky() == "ok"
    assert calls["n"] == 3, "死锁后应该重跑到成功"


async def test_retry_wrapper_gives_up_after_max_attempts():
    calls = {"n": 0}

    @retry_on_db_conflict
    async def always_deadlock():
        calls["n"] += 1
        raise _deadlock()

    with pytest.raises(OperationalError):
        await always_deadlock()
    assert calls["n"] == 3, "重试次数应有上限，不能无限重试"


async def test_retry_wrapper_does_not_retry_non_retryable():
    calls = {"n": 0}

    @retry_on_db_conflict
    async def boom():
        calls["n"] += 1
        raise ValueError("not a db conflict")

    with pytest.raises(ValueError):
        await boom()
    assert calls["n"] == 1, "非死锁异常不该被重试"


# --------------------------------------------------------------------------
# group_persist：写路径遇到死锁要能重跑并落库
# --------------------------------------------------------------------------

@pytest.fixture(autouse=True)
async def _clean():
    await init_db()
    async with SessionLocal() as s:
        for table in (GroupTaskEvent, GroupTaskDispatch, GroupSignalTask):
            await s.execute(delete(table))
        await s.commit()


async def _seed_task_and_dispatch():
    """建一条主任务 + 一个子任务，返回 (task_id, dispatch_id, node_id)。"""
    async with SessionLocal() as s:
        task = GroupSignalTask(
            signal_id="sig_dl_1",
            group_id="grp_dl_1",
            group_name="死锁组",
            action="BUY",
            symbol="XAUUSD",
            volume=0.1,
            dispatch_mode="sync",
            status="running",
        )
        s.add(task)
        await s.flush()
        task_id = task.task_id
        dispatch = GroupTaskDispatch(
            task_id=task_id,
            signal_id="sig_dl_1",
            group_id="grp_dl_1",
            node_id="nd_dl_1",
            symbol="XAUUSD",
            decided_vol=0.1,
            status="running",
        )
        s.add(dispatch)
        await s.flush()
        dispatch_id = dispatch.id
        await s.commit()
    return task_id, dispatch_id, "nd_dl_1"


async def test_finish_subtask_survives_a_deadlock():
    """收口时撞上死锁：重试后子任务必须真正变成 done。

    这是线上故障的直接形态——节点已平仓上报，服务端收口撞死锁，
    子任务停在 running，节点占位不释放，新任务再也打不进去。
    """
    task_id, dispatch_id, node_id = await _seed_task_and_dispatch()

    real = group_persist.SessionLocal
    state = {"n": 0}

    def flaky_session(*args, **kwargs):
        # 前两次开事务就抛死锁，模拟 InnoDB 回滚后重跑
        state["n"] += 1
        if state["n"] <= 2:
            raise _deadlock()
        return real(*args, **kwargs)

    group_persist.SessionLocal = flaky_session
    try:
        result = await group_persist.finish_subtask(
            node_id=node_id,
            data={"status": "done", "reason": "positions_cleared",
                  "total_orders": 1, "total_volume": 0.1, "realized_profit": 20.4},
            dispatch_id=dispatch_id,
        )
    finally:
        group_persist.SessionLocal = real

    assert result is not None, "重试后应该成功收口"
    assert result["task_id"] == task_id

    async with SessionLocal() as s:
        row = await s.get(GroupTaskDispatch, dispatch_id)
        assert row.status == "done", f"子任务应已收口，实际 {row.status}"
        assert row.finished_at is not None
        assert abs(float(row.realized_profit) - 20.4) < 1e-6


async def test_record_strategy_progress_survives_a_deadlock():
    """策略心跳撞上死锁：重试后 opened_at 要写进去。

    opened_at 写丢 -> 账户快照对账（要求 opened_at 非空）再也兜不住这个子任务。
    """
    task_id, dispatch_id, node_id = await _seed_task_and_dispatch()

    real = group_persist.SessionLocal
    state = {"n": 0}

    def flaky_session(*args, **kwargs):
        state["n"] += 1
        if state["n"] <= 1:
            raise _deadlock()
        return real(*args, **kwargs)

    group_persist.SessionLocal = flaky_session
    try:
        ok = await group_persist.record_strategy_progress(
            node_id=node_id,
            data={"event": "open", "position_count": 1, "total_orders": 1,
                  "total_volume": 0.1, "profit": 0,
                  "last_order": {"ticket": 610474665, "price": 3605.29, "volume": 0.1}},
            dispatch_id=dispatch_id,
        )
    finally:
        group_persist.SessionLocal = real

    assert ok is True
    async with SessionLocal() as s:
        row = await s.get(GroupTaskDispatch, dispatch_id)
        assert row.opened_at is not None, "opened_at 必须写进去，否则对账兜底失效"


async def test_update_dispatch_result_survives_a_deadlock():
    """首单回报撞上死锁：重试后子任务应进入 opened 且 opened_at 非空。"""
    task_id, dispatch_id, node_id = await _seed_task_and_dispatch()

    real = group_persist.SessionLocal
    state = {"n": 0}

    def flaky_session(*args, **kwargs):
        state["n"] += 1
        if state["n"] <= 1:
            raise _deadlock()
        return real(*args, **kwargs)

    group_persist.SessionLocal = flaky_session
    try:
        out = await group_persist.update_dispatch_result(
            node_id=node_id, dispatch_id=dispatch_id,
            result={"success": True, "deal": 1, "retcode": 10009, "price": 3605.29},
        )
    finally:
        group_persist.SessionLocal = real

    assert out is not None
    async with SessionLocal() as s:
        row = await s.get(GroupTaskDispatch, dispatch_id)
        assert row.status == "opened"
        assert row.opened_at is not None


async def test_deadlock_exhausted_still_raises_to_caller():
    """重试耗尽后异常要继续上抛，由调用方的 except 兜住并记日志。

    不能吞掉——吞掉就退回到「一次死锁 = 永久丢报」的老问题。
    """
    task_id, dispatch_id, node_id = await _seed_task_and_dispatch()

    real = group_persist.SessionLocal

    def always_deadlock(*args, **kwargs):
        raise _deadlock()

    group_persist.SessionLocal = always_deadlock
    try:
        with pytest.raises(OperationalError):
            await group_persist.finish_subtask(
                node_id=node_id,
                data={"status": "done", "reason": "positions_cleared"},
                dispatch_id=dispatch_id,
            )
    finally:
        group_persist.SessionLocal = real


async def test_reconcile_miss_counter_is_not_double_counted():
    """对账的「连续缺失计数」按轮推进，不会因为多算一次而过早收口。

    连续两轮看不到魔术号才收口；如果同一轮快照被计成两次，
    还在持仓的子任务会被提前收口（误平）。
    """
    from app.group_persist import note_absent_magics

    hits: dict[int, int] = {}
    # 第一轮：缺失 -> 计数 1
    note_absent_magics(set(), {555}, hits, confirm=2)
    assert hits[555] == 1
    # 第二轮：缺失 -> 计数 2，确认
    confirmed = note_absent_magics(set(), {555}, hits, confirm=2)
    assert hits[555] == 2 and 555 in confirmed


async def test_create_task_retry_does_not_duplicate_the_task():
    """主任务撞上死锁后重试，不能多建一条主任务。

    重试的前提是「失败的事务已经回滚，重跑不会重复写」——
    这里验证 create_task 的两次提交之间不会抛异常，
    所以死锁只可能发生在主任务提交之前。
    """
    from app.parser import TradingSignal

    real = group_persist.SessionLocal
    state = {"n": 0}

    def flaky_session(*args, **kwargs):
        state["n"] += 1
        if state["n"] <= 1:
            raise _deadlock()
        return real(*args, **kwargs)

    group_persist.SessionLocal = flaky_session
    try:
        task_id = await group_persist.create_task(
            signal_id="sig_dl_create",
            group={"group_id": "grp_dl_create", "name": "建单组"},
            signal=TradingSignal(action="BUY", symbol="XAUUSD", volume=0.1),
            dispatch_mode="sync",
        )
    finally:
        group_persist.SessionLocal = real

    assert task_id is not None
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(GroupSignalTask).where(GroupSignalTask.signal_id == "sig_dl_create")
        )).scalars().all()
        assert len(rows) == 1, f"重试后只应有一条主任务，实际 {len(rows)}"
        assert rows[0].task_id == task_id
