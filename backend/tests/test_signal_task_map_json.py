"""`signal_perf._signal_task_map` 的**库侧 JSON 提取**用例。

## 为什么单独钉这一条

这个函数原本把 `group_signal_task.strategy_snapshot_json` **整列**拉回 Python，
再由驱动逐行 `json.loads`。线上快照平均 2.3 KB/行，30 天窗口约 7000 行 ≈ 16 MB，
光 JSON 解码就要 0.6~0.9 s —— 而这里真正需要的只有 `template_id` 一个字符串。

改成让数据库用 JSON 路径表达式取出该字段后，**必须钉死两件事**，
否则「优化」会悄悄改掉口径：

1. **取出来的 `template_id` 与原来逐行解码的结果完全一致**；
2. **回退链没坏**：快照里没有 `template_id` 时（旧版快照）仍回查策略表。

## 两条方言路径

`JSON_EXTRACT` 的写法 MySQL 与 SQLite 不同。本仓库用 SQLAlchemy 的
`col["key"].as_string()` 抽象 —— 两条路径由 SQLAlchemy 各自编译，
所以**这里跑的是 SQLite（本地/CI），生产是 MySQL**：
用 `test_mysql_dialect_compiles_json_extract` 断言 MySQL 侧的编译结果，
保证生产路径不会因为「SQLite 上能跑」而翻车。
"""
import asyncio
import pathlib

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import mysql as mysql_dialect

from app import signal_perf
from app.db import SessionLocal, engine, init_db
from app.orm import GroupSignalTask, TradingStrategy

# conftest 把 MYSQL_DSN 指向 _test_api.db —— 必须用同一个文件，
# 否则引擎连的是别的库，表根本没建。
_TEST_DB = pathlib.Path(__file__).resolve().parent / "_test_api.db"


def _run(coro):
    """跑一个协程，并在收尾时 dispose 引擎。

    引擎是模块级的，连接池里的连接绑定在创建它的事件循环上。测试里每次
    `asyncio.run` 都是新循环 —— 不 dispose 的话，第二次会拿到上一个循环的
    连接，报「attached to a different loop」。
    """

    async def _wrapper():
        try:
            return await coro
        finally:
            await engine.dispose()

    return asyncio.run(_wrapper())


@pytest.fixture(autouse=True)
def _db():
    """每个用例一个干净的库（建表 + 清空）。"""
    from tests.test_helpers import drop_test_db, reset_test_db

    reset_test_db(_TEST_DB)

    async def _init():
        try:
            await init_db()
        finally:
            await engine.dispose()

    asyncio.run(_init())
    yield
    drop_test_db(_TEST_DB)


async def _seed_task(signal_id: str, task_id: int, *,
                     template_id: str | None = "tpl_1",
                     strategy_id: str | None = None,
                     extra_snapshot: dict | None = None) -> None:
    """一条 group_signal_task。

    `template_id=None` 表示**快照里没有模版字段**（旧版快照），
    用来验证回退链。
    """
    snapshot: dict = {}
    if template_id is not None:
        snapshot["template_id"] = template_id
    if extra_snapshot:
        snapshot.update(extra_snapshot)
    async with SessionLocal() as s:
        s.add(GroupSignalTask(
            task_id=task_id,
            signal_id=signal_id,
            group_id=f"grp_{task_id}",
            group_name=f"组{task_id}",
            action="BUY",
            symbol="XAUUSD",
            volume=0.1,
            status="done",
            strategy_id=strategy_id or f"sty_{task_id}",
            strategy_snapshot_json=snapshot,
            trigger_source="tv_webhook",
            route_mode="direct",
        ))
        await s.commit()


async def _seed_strategy(strategy_id: str, template_id: str) -> None:
    """一条 trading_strategy（快照缺模版时的回退来源）。"""
    async with SessionLocal() as s:
        s.add(TradingStrategy(
            strategy_id=strategy_id,
            name=f"策略{strategy_id}",
            template_id=template_id,
            template_name="AI 智能加仓",
            symbol="XAUUSD",
            enabled=True,
        ))
        await s.commit()


# ---------------------------------------------------------------------------
# 1. 库侧提取的结果与「整列解码」一致
# ---------------------------------------------------------------------------
def test_extracted_template_id_matches_whole_column_decode():
    """库侧 JSON 路径提取的 template_id，必须与整列解码的结果**逐字相同**。

    这是本次优化的核心断言：优化只该改变「怎么取」，不该改变「取到什么」。
    """
    async def _main():
        await _seed_task("sig_a", 1, template_id="tpl_1")
        await _seed_task("sig_b", 2, template_id="tpl_2")
        await _seed_task("sig_c", 3, template_id="tpl_3",
                          extra_snapshot={"name": "带其它字段的快照"})

        got = await signal_perf._signal_task_map(["sig_a", "sig_b", "sig_c"])

        # —— 对照组：老办法（整列拉回 Python 逐行解码）——
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(
                        GroupSignalTask.signal_id,
                        GroupSignalTask.strategy_snapshot_json,
                    ).where(GroupSignalTask.signal_id.in_(["sig_a", "sig_b", "sig_c"]))
                )
            ).all()
        legacy = {
            r.signal_id: signal_perf._snapshot_template(r.strategy_snapshot_json)
            for r in rows
        }

        return got, legacy

    got, legacy = _run(_main())

    # 只有 tpl_1 进结果
    assert set(got.keys()) == {"sig_a"}
    assert got["sig_a"][0]["template_id"] == "tpl_1"
    # 与老办法一致
    assert legacy["sig_a"] == "tpl_1"
    assert legacy["sig_b"] == "tpl_2"
    assert legacy["sig_c"] == "tpl_3"


def test_non_tpl_1_tasks_are_excluded():
    """非 tpl_1 的任务**整个排除**（口径铁律，优化不能改）。"""
    async def _main():
        await _seed_task("sig_a", 1, template_id="tpl_1")
        await _seed_task("sig_b", 2, template_id="tpl_2")
        await _seed_task("sig_c", 3, template_id="tpl_4")
        return await signal_perf._signal_task_map(["sig_a", "sig_b", "sig_c"])

    got = _run(_main())
    assert set(got.keys()) == {"sig_a"}
    assert len(got["sig_a"]) == 1


# ---------------------------------------------------------------------------
# 2. 回退链没坏：快照缺模版 → 回查策略表
# ---------------------------------------------------------------------------
def test_fallback_to_strategy_table_when_snapshot_lacks_template():
    """快照里没有 template_id（旧版快照）时，仍回查策略表确认模版。"""
    async def _main():
        # 快照无模版，但策略表里是 tpl_1 → 应当命中
        await _seed_task("sig_a", 1, template_id=None, strategy_id="sty_a")
        await _seed_strategy("sty_a", "tpl_1")
        # 快照无模版，策略表里是 tpl_2 → 应当排除
        await _seed_task("sig_b", 2, template_id=None, strategy_id="sty_b")
        await _seed_strategy("sty_b", "tpl_2")
        # 快照无模版，策略表里也没有 → 无法判定，排除
        await _seed_task("sig_c", 3, template_id=None, strategy_id="sty_missing")
        return await signal_perf._signal_task_map(["sig_a", "sig_b", "sig_c"])

    got = _run(_main())
    assert set(got.keys()) == {"sig_a"}
    assert got["sig_a"][0]["template_id"] == "tpl_1"


def test_snapshot_template_wins_over_strategy_table():
    """快照里的模版**优先于**策略表（快照是触发那一刻的实况）。"""
    async def _main():
        await _seed_task("sig_a", 1, template_id="tpl_2", strategy_id="sty_a")
        await _seed_strategy("sty_a", "tpl_1")
        return await signal_perf._signal_task_map(["sig_a"])

    got = _run(_main())
    # 快照是 tpl_2 → 不是 tpl_1 → 排除
    assert got == {}


# ---------------------------------------------------------------------------
# 3. 空输入 / 缺字段的兜底
# ---------------------------------------------------------------------------
def test_empty_signal_ids_returns_empty():
    """空入参直接返回空，不碰数据库。"""
    assert _run(signal_perf._signal_task_map([])) == {}


def test_missing_signal_returns_empty():
    """信号不存在时返回空（不抛异常）。"""
    assert _run(signal_perf._signal_task_map(["sig_not_exist"])) == {}


def test_null_snapshot_is_handled():
    """快照整列是 NULL 时不能炸（库侧 JSON 路径对 NULL 返回 NULL）。"""
    async def _main():
        async with SessionLocal() as s:
            s.add(GroupSignalTask(
                task_id=9,
                signal_id="sig_null",
                group_id="grp_9",
                action="BUY",
                symbol="XAUUSD",
                status="done",
                strategy_id="sty_9",
                strategy_snapshot_json=None,
            ))
            await s.commit()
        return await signal_perf._signal_task_map(["sig_null"])

    got = _run(_main())
    assert got == {}


def test_json_null_template_id_falls_back_to_strategy_table():
    """快照中显式含 {"template_id": null} 时，也必须回查策略表确认模版。"""
    async def _main():
        async with SessionLocal() as s:
            s.add(GroupSignalTask(
                task_id=10,
                signal_id="sig_json_null",
                group_id="grp_10",
                action="BUY",
                symbol="XAUUSD",
                status="done",
                strategy_id="sty_json_null",
                strategy_snapshot_json={"template_id": None, "name": "旧序列化快照"},
            ))
            await s.commit()
        await _seed_strategy("sty_json_null", "tpl_1")
        return await signal_perf._signal_task_map(["sig_json_null"])

    got = _run(_main())
    assert set(got.keys()) == {"sig_json_null"}
    assert got["sig_json_null"][0]["template_id"] == "tpl_1"


def test_normalize_extracted_template_treats_literal_null_as_empty():
    """MySQL JSON_UNQUOTE(JSON_EXTRACT) 对 JSON null 返回字面量 'null'，须归为空串。"""
    assert signal_perf._normalize_extracted_template(None) == ""
    assert signal_perf._normalize_extracted_template("") == ""
    assert signal_perf._normalize_extracted_template("null") == ""
    assert signal_perf._normalize_extracted_template(" NULL ") == ""
    assert signal_perf._normalize_extracted_template("tpl_1") == "tpl_1"


# ---------------------------------------------------------------------------
# 4. 生产方言（MySQL）的编译结果
# ---------------------------------------------------------------------------
def test_mysql_dialect_compiles_json_extract():
    """MySQL 侧必须编译成 `JSON_EXTRACT` + `JSON_UNQUOTE`（生产环境用这条路径）。

    本地/CI 跑的是 SQLite；SQLite 上能跑**不代表** MySQL 上能跑 ——
    这里把 MySQL 的编译结果钉死，防止方言差异悄悄上线。
    """
    expr = GroupSignalTask.strategy_snapshot_json["template_id"].as_string().label("tpl")
    sql = str(
        select(expr).compile(dialect=mysql_dialect.dialect())
    )
    assert "JSON_EXTRACT" in sql
    assert "JSON_UNQUOTE" in sql


def test_json_path_bound_at_runtime_is_valid_for_both_dialects():
    """**运行时实际绑定**的 JSON 路径必须是两种方言都合法的形式。

    ## 这条为什么重要

    编译期 `compiled.params` 里看到的是 `'template_id'`（看着像非法路径），
    但 SQLAlchemy 在**执行前**会把路径重写成 `$."template_id"`。
    两种方言对 JSON 路径的合法性要求不同：

    - MySQL：`JSON_EXTRACT(doc, 'template_id')` → **报 3143 Invalid JSON path**；
      必须以 `$` 开头。
    - SQLite：`json_extract(doc, 'template_id')` → **报 bad JSON path**；
      同样必须以 `$` 开头。

    所以「编译期看起来参数化了」是正常的，关键断言是**运行时绑定值**必须带 `$`。
    这条钉住它，免得哪天 SQLAlchemy 升级换了路径写法，线上直接 500。
    """
    from sqlalchemy import event

    captured: list[tuple] = []

    async def _main():
        from app.db import engine

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def _spy(conn, cur, statement, parameters, context, executemany):
            if "JSON_EXTRACT" in statement.upper():
                captured.append((statement, parameters))

        try:
            expr = GroupSignalTask.strategy_snapshot_json[
                "template_id"
            ].as_string().label("tpl")
            async with SessionLocal() as s:
                await s.execute(select(expr).where(GroupSignalTask.task_id == 1))
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _spy)

    _run(_main())

    assert captured, "没有捕获到 JSON_EXTRACT 查询"
    _stmt, params = captured[0]
    assert params, "查询没有绑定参数"
    # 绑定值里应含路径；路径必须以 $ 开头，否则两种方言都会报路径非法
    path_values = [v for v in params if isinstance(v, str) and "template_id" in v]
    assert path_values, f"没找到 JSON 路径参数：{params}"
    for v in path_values:
        assert v.startswith("$"), f"JSON 路径未以 $ 开头，两种方言都会报错：{v!r}"
