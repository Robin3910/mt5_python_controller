"""补索引迁移：order_ticket / order_id（P2 —— 消除全表扫）。

背景：成交明细与分发明细之间要按 MT5 订单票号互相反查，但这两列上
**都没有索引**，查询走全表扫：

| 表.列              | 线上行数 | 谁在查                                        |
| ------------------ | -------- | --------------------------------------------- |
| signal_dispatch.order_ticket | ~6.7k  | deal_store 回填 signal_id（慢日志 19 次 / 12.6 万行） |
| mt5_deal.order_id   | ~35k     | signal_perf 反查 position_id（EXPLAIN type=ALL / 3.2 万行） |

直接测迁移函数，用**独立的临时库**：不走共享的 _test_api.db —— 那个文件
被全套用例共用，在别的用例之间做「改表结构」会互相干扰。

覆盖五件事：
1. 老库（表已存在、无索引）能被补上索引；
2. 重复跑迁移不报错（init_db 每次启动都会调它）；
3. 已有**同名不同名**的同列索引时不再重复建（MySQL 会报
   Duplicate index deprecated）；
4. ORM 的 index=True 让**新库**（create_all 建表）自带这个索引；
5. 补完索引后查询计划确实从全表扫变成索引查找（不是只建了个摆设索引）。
"""
import pathlib
import sqlite3

import pytest
from sqlalchemy import create_engine, inspect, text

from app.db import (
    _migrate_mt5_deal_order_id_index,
    _migrate_signal_dispatch_order_ticket_index,
)
from app.orm import Base

# (迁移函数, 表名, 列名, 索引名)
CASES = [
    (
        _migrate_signal_dispatch_order_ticket_index,
        "signal_dispatch",
        "order_ticket",
        "ix_signal_dispatch_order_ticket",
    ),
    (
        _migrate_mt5_deal_order_id_index,
        "mt5_deal",
        "order_id",
        "ix_mt5_deal_order_id",
    ),
]


def _make_legacy_db(path: pathlib.Path, table: str, column: str) -> None:
    """造一个「老库」：表已存在，但没有目标列的索引。"""
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.execute(
        f"CREATE TABLE {table} ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " node_id VARCHAR(32),"
        f" {column} BIGINT"
        ")"
    )
    conn.commit()
    conn.close()


def _indexed_cols(eng, table: str) -> set[str]:
    """返回该表上被索引覆盖的列名集合。"""
    with eng.connect() as conn:
        insp = inspect(conn)
        out: set[str] = set()
        for idx in insp.get_indexes(table):
            for col in idx.get("column_names") or []:
                out.add(col)
        return out


def _index_names(eng, table: str) -> set[str]:
    with eng.connect() as conn:
        return {i["name"] for i in inspect(conn).get_indexes(table)}


@pytest.mark.parametrize(
    "migrate, table, column, index_name",
    CASES,
    ids=[c[1] for c in CASES],
)
def test_migration_creates_index_on_legacy_table(tmp_path, migrate, table, column, index_name):
    path = tmp_path / "legacy.db"
    _make_legacy_db(path, table, column)

    eng = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        assert column not in _indexed_cols(eng, table)
        with eng.begin() as conn:
            migrate(conn)
        assert column in _indexed_cols(eng, table)
        assert index_name in _index_names(eng, table)
    finally:
        eng.dispose()


@pytest.mark.parametrize(
    "migrate, table, column, index_name",
    CASES,
    ids=[c[1] for c in CASES],
)
def test_migration_is_idempotent(tmp_path, migrate, table, column, index_name):
    """重复跑迁移不应报错 —— 启动时 init_db 每次都会调用它。"""
    path = tmp_path / "legacy.db"
    _make_legacy_db(path, table, column)

    eng = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        for _ in range(3):
            with eng.begin() as conn:
                migrate(conn)
        assert column in _indexed_cols(eng, table)
    finally:
        eng.dispose()


@pytest.mark.parametrize(
    "migrate, table, column, index_name",
    CASES,
    ids=[c[1] for c in CASES],
)
def test_migration_skips_when_column_already_indexed(
    tmp_path, migrate, table, column, index_name
):
    """已有同列索引（哪怕名字不同）就不再重复建。

    MySQL 对同列再建一个索引会报 "Duplicate index ... deprecated"，
    所以这里按**列**判断，而不是按索引名。
    """
    path = tmp_path / "legacy.db"
    _make_legacy_db(path, table, column)
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE INDEX ix_custom_idx ON {table} ({column})")
    conn.commit()
    conn.close()

    eng = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with eng.begin() as conn:
            migrate(conn)
        names = _index_names(eng, table)
        assert "ix_custom_idx" in names
        assert index_name not in names
    finally:
        eng.dispose()


@pytest.mark.parametrize(
    "migrate, table, column, index_name",
    CASES,
    ids=[c[1] for c in CASES],
)
def test_migration_skipped_when_table_missing(tmp_path, migrate, table, column, index_name):
    """表还没建时（比如首次建库）迁移应直接跳过，不报错。"""
    path = tmp_path / "empty.db"
    eng = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with eng.begin() as conn:
            migrate(conn)
    finally:
        eng.dispose()


@pytest.mark.parametrize(
    "migrate, table, column, index_name",
    CASES,
    ids=[c[1] for c in CASES],
)
def test_new_db_created_by_orm_has_index(tmp_path, migrate, table, column, index_name):
    """新库由 create_all 建表，ORM 的 index=True 应自带这个索引。"""
    path = tmp_path / "fresh.db"
    eng = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        Base.metadata.create_all(eng)
        with eng.begin() as conn:
            migrate(conn)
        assert column in _indexed_cols(eng, table)
        assert index_name in _index_names(eng, table)
    finally:
        eng.dispose()


@pytest.mark.parametrize(
    "migrate, table, column, index_name",
    CASES,
    ids=[c[1] for c in CASES],
)
def test_index_makes_query_plan_use_index(
    tmp_path, migrate, table, column, index_name
):
    """补完索引后，查询计划必须从「全表扫」变成「索引查找」。

    光断言「索引存在」不够 —— 建错列 / 建成无效索引，查询计划仍是 SCAN。
    """
    path = tmp_path / "legacy.db"
    _make_legacy_db(path, table, column)
    conn = sqlite3.connect(path)
    conn.executemany(
        f"INSERT INTO {table} (node_id, {column}) VALUES (?, ?)",
        [("nd%d" % (i % 5), 700000000 + i) for i in range(2000)],
    )
    conn.commit()
    conn.close()

    eng = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with eng.begin() as conn:
            migrate(conn)
        with eng.connect() as conn:
            plan = " ".join(
                str(row[3])
                for row in conn.execute(
                    text(
                        f"EXPLAIN QUERY PLAN SELECT id FROM {table} "
                        f"WHERE {column} IN (700000123, 700000456)"
                    )
                )
            )
        assert index_name in plan
        # SEARCH = 走索引查找；SCAN = 全表扫。覆盖索引（COVERING INDEX）也算走索引。
        assert "SEARCH" in plan
        assert "SCAN" not in plan
    finally:
        eng.dispose()
