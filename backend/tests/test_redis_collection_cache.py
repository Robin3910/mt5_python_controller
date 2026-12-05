"""进程内集合缓存（TTL 缓存）的行为测试。

背景：账户快照路径（limit_watch / leader_close_sync）每个在线节点每 5 秒就要读
一遍「全部分组」「全部策略」「带单反向索引」。这些集合在 Redis 里只有几十个 key、
几百 KB，却被高频重复拉取 —— 线上实测 Redis 每秒向 backend 回吐 10MB。
这里给这些「全局集合」加一层进程内短 TTL 缓存，用例覆盖四件事：
命中、过期、写入失效、并发回源合并。

断言方式：统计底层 Redis 的 **SMEMBERS 调用次数**。集合类读取必然先做一次
SMEMBERS 取 id 列表，所以「有没有打 Redis」等价于「SMEMBERS 被调了几次」。
这种方式不依赖内部实现细节（回源函数名），也不会自我递归。
"""
import asyncio

import fakeredis
import pytest

from app.redis_store import RedisStore


@pytest.fixture
def store():
    return RedisStore(fakeredis.FakeAsyncRedis(decode_responses=True))


@pytest.fixture
def spy(store, monkeypatch):
    """统计底层 Redis 的 SMEMBERS / MGET 调用次数（按 key 分类），并可人为放慢。

    按 key 分类很重要：写入路径（cache_group）自身也会 SMEMBERS 一次反向索引，
    不分类的话「读缓存」的计数会被写入操作污染。
    """
    calls = {"smembers": {}, "mget": 0}
    delay = {"seconds": 0.0}
    real_smembers = store.r.smembers
    real_mget = store.r.mget

    async def counting_smembers(key, *a, **kw):
        calls["smembers"][key] = calls["smembers"].get(key, 0) + 1
        if delay["seconds"]:
            await asyncio.sleep(delay["seconds"])
        return await real_smembers(key, *a, **kw)

    async def counting_mget(*a, **kw):
        calls["mget"] += 1
        if delay["seconds"]:
            await asyncio.sleep(delay["seconds"])
        return await real_mget(*a, **kw)

    monkeypatch.setattr(store.r, "smembers", counting_smembers)
    monkeypatch.setattr(store.r, "mget", counting_mget)
    spy.calls = calls
    spy.delay = delay

    def count(key: str) -> int:
        """某个 key 上的 SMEMBERS 次数。"""
        return calls["smembers"].get(key, 0)

    spy.count = count
    return spy


def mk_group(gid: str, **kw) -> dict:
    d = {
        "group_id": gid,
        "name": gid,
        "enabled": True,
        "members": [],
        "owner_user_id": 1,
    }
    d.update(kw)
    return d


def mk_strategy(sid: str, **kw) -> dict:
    d = {
        "strategy_id": sid,
        "name": sid,
        "enabled": True,
        "owner_user_id": 1,
    }
    d.update(kw)
    return d


def mk_node(nid: str, **kw) -> dict:
    d = {
        "node_id": nid,
        "name": nid,
        "enabled": True,
        "mt5_login": abs(hash(nid)) % 100000,
        "owner_user_id": 1,
    }
    d.update(kw)
    return d


# ---------------- 缓存命中 ----------------

async def test_all_groups_second_call_hits_cache(store, spy):
    """第二次读全部分组不应再打 Redis。"""
    await store.cache_group(mk_group("g1"))
    await store.all_groups()  # 第一次：回源并写入缓存

    before = spy.count("groups")
    groups = await store.all_groups()
    assert [g["group_id"] for g in groups] == ["g1"]
    assert spy.count("groups") == before, "命中缓存时不应再打 Redis"


async def test_all_strategies_second_call_hits_cache(store, spy):
    await store.cache_strategy(mk_strategy("s1"))
    await store.all_strategies()

    before = spy.count("strategies")
    strategies = await store.all_strategies()
    assert [s["strategy_id"] for s in strategies] == ["s1"]
    assert spy.count("strategies") == before


async def test_all_nodes_second_call_hits_cache(store, spy):
    await store.cache_node(mk_node("n1"))
    await store.all_nodes()

    before = spy.count("nodes")
    nodes = await store.all_nodes()
    assert [n["node_id"] for n in nodes] == ["n1"]
    assert spy.count("nodes") == before


async def test_groups_led_by_second_call_hits_cache(store, spy):
    await store.cache_group(mk_group("g1", members=[{"node_id": "n1"}]))
    first = await store.groups_led_by("n1")
    assert [g["group_id"] for g in first] == ["g1"]

    before = spy.count("group:leader:n1")
    second = await store.groups_led_by("n1")
    assert [g["group_id"] for g in second] == ["g1"]
    assert spy.count("group:leader:n1") == before


# ---------------- TTL 过期 ----------------

async def test_cache_expires_after_ttl(store, spy, monkeypatch):
    """TTL 到了就该回源，避免拿到过期的数据。"""
    monkeypatch.setattr(
        "app.redis_store.settings.redis_collection_cache_ttl", 0.05,
    )
    await store.cache_group(mk_group("g1"))
    assert len(await store.all_groups()) == 1

    await asyncio.sleep(0.12)
    before = spy.count("groups")
    groups = await store.all_groups()
    assert len(groups) == 1
    assert spy.count("groups") > before, "TTL 过期后必须回源"


async def test_ttl_zero_disables_cache(store, spy, monkeypatch):
    """TTL=0 表示关闭缓存，每次都真读 Redis。"""
    monkeypatch.setattr("app.redis_store.settings.redis_collection_cache_ttl", 0.0)
    await store.cache_group(mk_group("g1"))

    before = spy.count("groups")
    await store.all_groups()
    await store.all_groups()
    assert spy.count("groups") - before == 2, "TTL=0 时不该缓存任何结果"


# ---------------- 写入失效 ----------------

async def test_cache_group_invalidates_groups_cache(store, spy):
    await store.cache_group(mk_group("g1"))
    assert len(await store.all_groups()) == 1

    # 直接绕过 store 写 Redis 模拟「别处改了数据」，缓存期内不该被看到
    await store.r.set("group:g2", '{"group_id": "g2", "name": "g2"}')
    await store.r.sadd("groups", "g2")
    assert len(await store.all_groups()) == 1, "外部改动在 TTL 内不该被看到"

    # 走正常写入路径 -> 立即失效
    await store.cache_group(mk_group("g2"))
    assert len(await store.all_groups()) == 2


async def test_delete_group_invalidates_cache(store):
    await store.cache_group(mk_group("g1"))
    assert len(await store.all_groups()) == 1

    await store.delete_group("g1")
    assert await store.all_groups() == []


async def test_cache_strategy_invalidates_cache(store):
    await store.cache_strategy(mk_strategy("s1"))
    assert len(await store.all_strategies()) == 1

    await store.cache_strategy(mk_strategy("s2"))
    assert len(await store.all_strategies()) == 2


async def test_delete_strategy_invalidates_cache(store):
    await store.cache_strategy(mk_strategy("s1"))
    assert len(await store.all_strategies()) == 1

    await store.delete_strategy("s1")
    assert await store.all_strategies() == []


async def test_cache_node_invalidates_cache(store):
    await store.cache_node(mk_node("n1"))
    assert len(await store.all_nodes()) == 1

    await store.cache_node(mk_node("n2"))
    assert len(await store.all_nodes()) == 2


async def test_delete_node_invalidates_cache(store):
    await store.cache_node(mk_node("n1"))
    assert len(await store.all_nodes()) == 1

    await store.delete_node("n1")
    assert await store.all_nodes() == []


async def test_group_membership_change_invalidates_leader_index_cache(store):
    """分组成员变了 -> 该节点的带单索引缓存必须失效。

    带单索引是「节点 -> 分组」的反向表：某节点原本是带单方，改了分组之后
    它不再是了，索引结果就变了。若不失效，leader_close_sync 会拿着旧索引
    判定「这个节点还参与该分组」，从而漏掉或误做平仓级联。
    """
    await store.cache_group(mk_group("g1", members=[{"node_id": "n1"}]))
    assert [g["group_id"] for g in await store.groups_led_by("n1")] == ["g1"]

    # 把 n1 从成员里摘掉：索引应重建，缓存必须失效
    await store.cache_group(mk_group("g1", members=[]))
    assert await store.groups_led_by("n1") == []


async def test_leader_index_cache_is_invalidated_for_other_nodes(store):
    """改了 A 分组，B 节点的带单索引缓存也要失效。

    索引是全局的（`_index_group_leaders` 会按分组重建所有受影响节点的索引），
    任何一个分组的成员变化都可能改变其它节点的索引结果。
    """
    await store.cache_group(mk_group("g1", members=[{"node_id": "n1"}]))
    await store.groups_led_by("n1")  # 预热 n1 的索引缓存

    await store.cache_group(mk_group("g1", members=[{"node_id": "n2"}]))
    assert [g["group_id"] for g in await store.groups_led_by("n2")] == ["g1"]
    assert await store.groups_led_by("n1") == []


# ---------------- 返回值隔离 ----------------

async def test_cached_result_is_not_shared_between_callers(store):
    """缓存里的数据不能被调用方改坏。

    缓存存的是字符串，每次读取都重新解析，所以两个调用方拿到的是独立副本。
    """
    await store.cache_group(mk_group("g1"))
    first = await store.all_groups()
    first[0]["name"] = "被改坏了"
    first[0]["members"] = [{"node_id": "hacker"}]

    second = await store.all_groups()
    assert second[0]["name"] == "g1"
    assert second[0]["members"] == []


# ---------------- 并发回源合并（singleflight） ----------------

async def test_concurrent_reads_are_merged_into_single_load(store, spy, monkeypatch):
    """TTL 刚过期时几十个协程同时读，应该只回源一次。"""
    monkeypatch.setattr("app.redis_store.settings.redis_collection_cache_ttl", 0.05)
    await store.cache_group(mk_group("g1"))
    await store.all_groups()  # 预热

    await asyncio.sleep(0.12)  # 让缓存过期

    spy.delay["seconds"] = 0.05
    before = spy.count("groups")

    tasks = [asyncio.create_task(store.all_groups()) for _ in range(20)]
    await asyncio.sleep(0.02)
    results = await asyncio.gather(*tasks)

    assert spy.count("groups") - before == 1, (
        f"并发回源应合并成 1 次，实际 {spy.count('groups') - before} 次"
    )
    assert all(len(r) == 1 for r in results)


async def test_concurrent_reads_after_invalidation_are_merged(store, spy):
    """写入触发失效后，紧接着的一批并发读也只回源一次。"""
    await store.cache_group(mk_group("g1"))
    await store.all_groups()

    spy.delay["seconds"] = 0.05
    before = spy.count("groups")

    # 写入使缓存失效
    await store.cache_group(mk_group("g2"))
    await store.cache_group(mk_group("g3"))

    tasks = [asyncio.create_task(store.all_groups()) for _ in range(20)]
    await asyncio.sleep(0.02)
    results = await asyncio.gather(*tasks)

    assert spy.count("groups") - before == 1, (
        f"并发回源应合并成 1 次，实际 {spy.count('groups') - before} 次"
    )
    assert all(len(r) == 3 for r in results)


async def test_loader_failure_is_not_cached(store, spy):
    """回源失败不能把失败结果缓存住，否则会一直报错。"""
    async def boom(*a, **kw):
        raise RuntimeError("redis 挂了")

    real_smembers = store.r.smembers
    store.r.smembers = boom
    try:
        with pytest.raises(RuntimeError, match="redis 挂了"):
            await store.all_groups()
    finally:
        store.r.smembers = real_smembers

    # 失败不应留下缓存条目，下一次仍会回源
    assert store._collection_cache == {}
    assert store._collection_flights == {}
