"""数据库死锁 / 锁等待超时的重试。

## 背景

生产上 MySQL 用的是 REPEATABLE-READ，多个节点同时回报同一条信号时，
`group_persist` 里的写路径会交叉加锁：

- `ai_follow_runtime.complete_single_rounds` 对 `group_follower_node` JOIN
  `group_task_dispatch` 做 `FOR UPDATE`，按 `task_id` 过滤时走
  `ix_group_task_dispatch_task_id` 索引；
- 同一个 JOIN 在别的路径上按 `group_task_dispatch.id` 过滤，走 PRIMARY。

两个事务各按不同顺序拿锁就必然交叉等待，MySQL 判定死锁（错误码 1213），
**回滚整个事务**。在线上实测 24 小时内出现上万次 `record_strategy_progress`
死锁、`finish_subtask` 死锁也有 22 次。

> **注**：上述 JOIN 的加锁顺序问题已在 `ai_follow_runtime.complete_single_rounds`
> 里根治 —— 改成「先只读 dispatch（不加锁），再只对 `group_follower_node`
> 加 `FOR UPDATE`」，不再锁 `group_task_dispatch`，两个事务的加锁对象只剩
> 同一张表且顺序一致，死锁从根上消失。
>
> 这一层重试**保留**：它防的不只是这一个 JOIN。任何写路径都可能撞上
> 其它事务的行锁（尤其是同一批节点并发上报时的间隙锁竞争），重试是
> 兜底而不是根治手段。

## 为什么致命

这些写路径原本都是「捕获异常 -> 记一条 warning -> 返回 None」的 best-effort
写法。死锁把事务回滚了，代码却当成「这次没写成功，算了」，于是：

- 节点上报了 `strategy_finished`，服务端收口却恰好撞上死锁 ->
  子任务永远停在 `running`，Redis 里的节点占位不释放 ->
  该节点在分组内再也接不到新任务；
- `update_dispatch_result` 死锁 -> `opened_at` 写不进去 ->
  账户快照对账（要求 `opened_at IS NOT NULL`）也救不回来。

也就是说：**一次可恢复的数据库死锁，被「吞异常」的写法放大成了永久卡死。**

## 这里的做法

死锁和锁等待超时都是**可重试**的错误：InnoDB 已经把事务回滚干净了，
原样重跑一次通常就能成功。所以给这些写路径套一层重试：

- 只对 1213（死锁）、1205（锁等待超时）重试，其它异常照旧上抛；
- 指数退避 + 抖动，避免多个并发事务用同样的节奏再次撞上；
- 重试耗尽后仍然上抛，由调用方原有的 `except` 兜住并记日志。

**事务安全性**：重试的前提是「失败的事务已经回滚，重跑不会重复写」。
下面所有被装饰的函数都用 `async with SessionLocal() as s` 开独立会话，
异常退出 `async with` 时会话会回滚，所以重跑是干净的。
但要注意：函数体内如果已经 `commit()` 过一部分，重试会重复执行那一段。
被装饰的函数都要保证「要么全部写入在一次提交里，要么两次提交之间不抛异常」。
`create_task` 是唯一有两次提交的（主任务、入场明细），它把第二次提交
包在自己的 try 里，失败只记日志不上抛——这样死锁只可能发生在主任务提交之前，
重跑不会多建主任务。

**配合 `raise_if_retryable`**：写路径普遍是「捕获异常 -> 记日志 -> 返回默认值」
的 best-effort 写法，那个 except 会把死锁一起吞掉，重试层根本看不到异常。
所以每个被装饰函数的 except 块开头都要先调 `raise_if_retryable(exc)`，
把可重试的冲突放出去让重试层接手；其它异常照旧被 except 吞掉并记日志。
"""
from __future__ import annotations

import asyncio
import functools
import logging
import random
from typing import Awaitable, Callable, TypeVar

from sqlalchemy.exc import DBAPIError, OperationalError

logger = logging.getLogger(__name__)

T = TypeVar("T")

# MySQL 错误码
ERR_LOCK_WAIT_TIMEOUT = 1205   # Lock wait timeout exceeded; try restarting transaction
ERR_DEADLOCK = 1213            # Deadlock found when trying to get lock; try restarting transaction

# 可重试的 MySQL 错误码
_RETRYABLE_MYSQL_CODES = frozenset({ERR_LOCK_WAIT_TIMEOUT, ERR_DEADLOCK})

# SQLite（本地开发 / 测试）：整库只有一把写锁，撞上时重试同样有效
_SQLITE_BUSY_MARKERS = ("database is locked", "database table is locked")


def _mysql_errno(exc: BaseException) -> int | None:
    """从 SQLAlchemy 异常里挖出底层的 MySQL 错误码。"""
    orig = getattr(exc, "orig", None)
    if orig is None:
        return None
    args = getattr(orig, "args", None) or ()
    if args and isinstance(args[0], int):
        return int(args[0])
    return None


def is_retryable_db_error(exc: BaseException) -> bool:
    """判断异常是否为「重跑一次就能过」的瞬时数据库冲突。

    死锁（1213）与锁等待超时（1205）可重试：InnoDB 已经把事务整个回滚，
    重跑不会写坏数据。其它错误（唯一键冲突、连接断开、SQL 语法错等）
    重跑也没用，直接上抛。
    """
    if not isinstance(exc, DBAPIError):
        return False
    errno = _mysql_errno(exc)
    if errno is not None:
        return errno in _RETRYABLE_MYSQL_CODES
    # SQLite：OperationalError 里带 "database is locked"
    if isinstance(exc, OperationalError):
        text = str(getattr(exc, "orig", exc)).lower()
        return any(marker in text for marker in _SQLITE_BUSY_MARKERS)
    return False


def raise_if_retryable(exc: BaseException) -> None:
    """可重试的冲突原样上抛，其余异常交给调用方自己处理。

    写路径普遍是「捕获异常 -> 记日志 -> 返回默认值」的 best-effort 写法，
    那个 except 会把死锁一起吞掉，重试层根本看不到异常。
    所以每个 except 块的开头都要先调一次本函数，把可重试的冲突放出去，
    让 `retry_on_db_conflict` 有机会重跑。
    """
    if is_retryable_db_error(exc):
        raise exc


def retry_on_db_conflict(
    func: Callable[..., Awaitable[T]],
) -> Callable[..., Awaitable[T]]:
    """给写路径加一层「死锁 / 锁等待超时自动重试」。

    被装饰的函数必须在**单个事务**内完成写入，且失败时事务已经回滚，
    这样重跑不会重复落数据。

    重试次数与退避刻意压得很短（总耗时远小于一次节点心跳间隔），
    因为这些路径在策略心跳里每秒可能被调用多次——重试等待太长会让
    整个事件循环卡住。默认 3 次尝试，退避 20ms -> 60ms（含抖动）。
    """
    @functools.wraps(func)
    async def wrapper(*args, **kwargs) -> T:
        attempts = 3
        last_exc: BaseException | None = None
        for attempt in range(attempts):
            try:
                return await func(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                if not is_retryable_db_error(exc):
                    raise
                last_exc = exc
                if attempt >= attempts - 1:
                    break
                # 指数退避 + 抖动：抖动是为了打散并发事务的重试节奏，
                # 否则它们会再次在同一时刻互相等待。
                delay = 0.02 * (3 ** attempt) + random.uniform(0, 0.02)
                logger.warning(
                    "%s hit a transient DB conflict (attempt %d/%d), retrying in %.0fms: %s",
                    func.__name__, attempt + 1, attempts, delay * 1000, exc,
                )
                await asyncio.sleep(delay)
        assert last_exc is not None
        logger.warning(
            "%s gave up after %d attempts on a transient DB conflict: %s",
            func.__name__, attempts, last_exc,
        )
        raise last_exc

    return wrapper
