"""主节点切换的连带迁移：成员迁移 + 跟单关系迁移（D1-D4）。

场景：带单员 alice 的主节点从 A 切到 C。

- D1：alice 名下「含 A」的分组里，A 被换成 C（顺序与限价监听标记随成员走）；
      不含 A 的分组不动。
- D2：跟单关系挂在 group_id 上 → group_id 不变，跟单员**不掉线**；
      只是 leader_primary_node_id 快照刷成 C。
- D3：待审申请不因切换被取消，而是保留并把带单源快照刷成 C（仍可被批准）。
- D4：C 的一键触发按语义复用迁移后的分组，不再按新 MT5 登录号另建平行分组。
"""
import pathlib

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.redis_store import RedisStore

_TEST_DB = pathlib.Path(__file__).resolve().parent / "_test_api.db"
_PWD = "pass1234"
CAP = "follow_leader"


@pytest.fixture
def client(monkeypatch):
    def fake_from_url(cls, url=None):
        return RedisStore(fakeredis.FakeAsyncRedis(decode_responses=True))

    from tests.test_helpers import drop_test_db, reset_test_db

    reset_test_db(_TEST_DB)
    monkeypatch.setattr(RedisStore, "from_url", classmethod(fake_from_url))
    from app.main import app

    with TestClient(app) as c:
        yield c
    drop_test_db(_TEST_DB)


def _login(client, username: str) -> dict:
    if username == "admin":
        from tests.test_helpers import auth_headers

        return auth_headers(client)
    r = client.post("/api/login", json={"username": username, "password": _PWD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _mk_user(client, h, username: str) -> dict:
    r = client.post("/api/users", json={"username": username, "password": _PWD}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def _make_role(client, admin_h, code: str, name: str, menus: list[str], caps: list[str]) -> dict:
    r = client.post(
        "/api/roles",
        json={"code": code, "name": name, "menus": menus, "capabilities": caps},
        headers=admin_h,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _bind_role(client, admin_h, user_id: int, role_id: int) -> None:
    r = client.put(f"/api/users/{user_id}/roles", json={"role_ids": [role_id]}, headers=admin_h)
    assert r.status_code == 200, r.text


def _mk_node(client, h, name: str, mt5_login: int, primary: bool = True) -> str:
    r = client.post("/api/nodes", json={"name": name, "mt5_login": mt5_login}, headers=h)
    assert r.status_code == 201, r.text
    nid = r.json()["node_id"]
    if primary:
        p = client.post(f"/api/nodes/{nid}/primary", json={"is_primary": True}, headers=h)
        assert p.status_code == 200, p.text
    return nid


def _assign(client, h, user_id: int, node_ids: list[str], confirm: bool = False):
    return client.put(
        f"/api/users/{user_id}/nodes",
        json={"node_ids": node_ids, "confirm": confirm}, headers=h,
    )


def _mk_strategy(client, h, name: str, template_id: str = "tpl_2", symbol: str = "XAUUSD") -> str:
    payload: dict = {"name": name, "template_id": template_id, "symbol": symbol}
    if template_id == "tpl_3":
        payload["rules"] = [{
            "type": 4, "status": 1, "action": "all",
            "price_lower": 1.0, "price_upper": 1.1,
            "grid_count": 10, "grid_mode": "arithmetic",
            "grid_side": "long", "lot_per_grid": 0.01,
            "total_lot_limit": 0.0, "trigger_price": 0.0,
            "stop_lower": 0.0, "stop_upper": 0.0,
            "close_on_stop": True,
            "trailing_up": False, "trailing_max": 0,
        }]
    r = client.post("/api/strategies", json=payload, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["strategy_id"]


def _mk_group(client, h, node_ids: list[str], name: str, strategy_id: str = "",
              **extra) -> str:
    payload: dict = {"name": name, "node_ids": node_ids}
    if strategy_id:
        payload["strategy_id"] = strategy_id
    payload.update(extra)
    r = client.post("/api/groups", json=payload, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["group_id"]


def _setup(client):
    """建 alice（带单员）/ bob（跟单员），alice 有主节点 A 与非主节点 C。"""
    admin_h = _login(client, "admin")
    alice = _mk_user(client, admin_h, "alice")
    bob = _mk_user(client, admin_h, "bob")
    # 自动自跟单默认开着会改变基线（本模块测的是主节点切换 / 跟单快照语义）
    from tests.test_helpers import disable_auto_follow
    disable_auto_follow(client, alice["id"])

    leader_role = _make_role(client, admin_h, "leader", "带单员", ["follow", "trading", "groups"], [CAP])
    plain_role = _make_role(client, admin_h, "plain", "普通客户", ["follow", "trading"], [])
    _bind_role(client, admin_h, alice["id"], leader_role["id"])
    _bind_role(client, admin_h, bob["id"], plain_role["id"])

    a_primary = _mk_node(client, admin_h, "alice-A", 91001)
    c_node = _mk_node(client, admin_h, "alice-C", 91002, primary=False)
    b_primary = _mk_node(client, admin_h, "bob-primary", 91003)
    b_follow = _mk_node(client, admin_h, "bob-follow", 91004, primary=False)
    assert _assign(client, admin_h, alice["id"], [a_primary, c_node], True).status_code == 200
    assert _assign(client, admin_h, bob["id"], [b_primary, b_follow], True).status_code == 200

    alice_h = _login(client, "alice")
    strategy = _mk_strategy(client, alice_h, "alice-趋势")
    # 策略与分组一对一绑定，所以第二个分组要另一个策略
    strategy2 = _mk_strategy(client, alice_h, "alice-趋势2")
    # 含主节点 A 的带单源分组
    leader_group = _mk_group(client, alice_h, [a_primary], "alice-带单组", strategy)
    # 不含主节点的分组（只有 C）—— 切换不该动它
    other_group = _mk_group(client, alice_h, [c_node], "alice-其它组", strategy2)
    return {
        "admin": admin_h, "alice": alice, "bob": bob, "alice_h": alice_h,
        "bob_h": _login(client, "bob"),
        "a": a_primary, "c": c_node, "b_follow": b_follow,
        "strategy": strategy, "strategy2": strategy2,
        "group": leader_group, "other_group": other_group,
    }


def _group(client, h, group_id: str) -> dict:
    groups = client.get("/api/groups", headers=h).json()
    return next(g for g in groups if g["group_id"] == group_id)


def _switch_primary(client, d, node_id: str):
    r = client.post(f"/api/nodes/{node_id}/primary", json={"is_primary": True}, headers=d["admin"])
    assert r.status_code == 200, r.text
    return r


# ---------------------------------------------------------------------------
# D1：成员迁移
# ---------------------------------------------------------------------------
def test_primary_switch_migrates_group_member(client):
    """主节点 A -> C：含 A 的分组里 A 被换成 C（分组 id 不变）。"""
    d = _setup(client)
    _switch_primary(client, d, d["c"])

    group = _group(client, d["alice_h"], d["group"])
    member_ids = [m["node_id"] for m in group["nodes"]]
    assert d["c"] in member_ids, "新主节点 C 应出现在分组成员里"
    assert d["a"] not in member_ids, "旧主节点 A 应被移出分组成员"
    assert len(member_ids) == 1, "替换而非追加"


def test_primary_switch_keeps_group_without_old_primary(client):
    """不含旧主节点的分组不受切换影响。"""
    d = _setup(client)
    _switch_primary(client, d, d["c"])

    other = _group(client, d["alice_h"], d["other_group"])
    assert [m["node_id"] for m in other["nodes"]] == [d["c"]]
    assert d["a"] not in [m["node_id"] for m in other["nodes"]]


def test_primary_switch_preserves_member_order(client):
    """成员顺序（sort_order）在替换后保持不变。"""
    d = _setup(client)
    # 建一个多成员分组：A 在前，C 在后
    gid = _mk_group(client, d["alice_h"], [d["a"], d["c"]], "alice-多成员组",
                    _mk_strategy(client, d["alice_h"], "alice-多成员策略"))
    before = _group(client, d["alice_h"], gid)
    assert [m["node_id"] for m in before["nodes"]] == [d["a"], d["c"]]

    _switch_primary(client, d, d["c"])
    after = _group(client, d["alice_h"], gid)
    assert [m["node_id"] for m in after["nodes"]] == [d["c"]], "顺序应保持，新主节点在原位"


def test_primary_switch_preserves_limit_watch_flag(client):
    """旧主节点上的「限价监听上报」标记随成员迁移到新主节点。"""
    d = _setup(client)
    gid = _mk_group(
        client, d["alice_h"], [d["a"]], "alice-监听组",
        _mk_strategy(client, d["alice_h"], "alice-监听策略"),
        limit_watch_enabled=True, limit_watch_node_ids=[d["a"]],
    )
    before = _group(client, d["alice_h"], gid)
    assert any(m.get("limit_watch_report") for m in before["nodes"]), "前置条件：旧主节点开着监听上报"

    _switch_primary(client, d, d["c"])
    after = _group(client, d["alice_h"], gid)
    member = next(m for m in after["nodes"] if m["node_id"] == d["c"])
    assert member.get("limit_watch_report") is True, "监听上报标记应随成员迁移"


# ---------------------------------------------------------------------------
# D2：跟单关系保留 + 快照刷新
# ---------------------------------------------------------------------------
def test_primary_switch_keeps_followers_and_refreshes_snapshot(client):
    """A -> C：bob 的跟单关系保留（不掉线），带单源快照刷成 C。"""
    d = _setup(client)
    join = client.post(
        "/api/follow/join",
        json={"leader_user_id": d["alice"]["id"], "group_ids": [d["group"]],
              "node_ids": [d["b_follow"]]},
        headers=d["bob_h"],
    )
    assert join.status_code == 200, join.text

    from tests.test_helpers import approve_follow_requests

    approve_follow_requests(client)

    me = client.get("/api/follow/me", headers=d["bob_h"]).json()
    assert me["summary"]["follow_node_count"] == 1, "切换主节点不应让跟单员掉线"

    _switch_primary(client, d, d["c"])

    from app.db import SessionLocal
    from app.orm import GroupFollowerNode
    from sqlalchemy import select

    async def read():
        async with SessionLocal() as s:
            rows = (await s.scalars(select(GroupFollowerNode).where(
                GroupFollowerNode.group_id == d["group"],
            ))).all()
            return [(r.node_id, r.leader_primary_node_id) for r in rows]

    rows = client.portal.call(read)
    assert rows == [(d["b_follow"], d["c"])], "带单源快照应刷成新主节点 C"


def test_primary_switch_keeps_group_followable_after_switch(client):
    """切换后该分组仍是带单源分组（成员含新主节点）→ 跟单员继续收到信号。"""
    d = _setup(client)
    client.post(
        "/api/follow/join",
        json={"leader_user_id": d["alice"]["id"], "group_ids": [d["group"]],
              "node_ids": [d["b_follow"]]},
        headers=d["bob_h"],
    )
    from tests.test_helpers import approve_follow_requests

    approve_follow_requests(client)

    _switch_primary(client, d, d["c"])

    detail = client.get(f"/api/follow/leaders/{d['alice']['id']}", headers=d["bob_h"]).json()
    assert d["group"] in {g["group_id"] for g in detail["groups"]}, "迁移后分组仍应可跟"


# ---------------------------------------------------------------------------
# D3：待审申请不被取消，且能继续被批准
# ---------------------------------------------------------------------------
def test_primary_switch_keeps_pending_request_and_allows_approval(client):
    """待审申请不因主节点切换被取消；快照刷新后仍可被批准。"""
    d = _setup(client)
    join = client.post(
        "/api/follow/join",
        json={"leader_user_id": d["alice"]["id"], "group_ids": [d["group"]],
              "node_ids": [d["b_follow"]]},
        headers=d["bob_h"],
    )
    assert join.status_code == 200, join.text
    request_id = join.json()["pending"][0]["request_id"]

    _switch_primary(client, d, d["c"])

    # 申请仍在，且未变成 cancelled
    from app.db import SessionLocal
    from app.orm import FollowRequest
    from sqlalchemy import select

    async def read():
        async with SessionLocal() as s:
            row = await s.get(FollowRequest, request_id)
            return (row.status, row.leader_primary_node_id) if row else None

    state = client.portal.call(read)
    assert state is not None, "待审申请不应被删除"
    assert state[0] == "pending", f"待审申请不应被取消，实际 {state[0]}"
    assert state[1] == d["c"], "带单源快照应刷成新主节点 C"

    # 仍可被批准
    approve = client.post(
        f"/api/follow-channel/requests/{request_id}/approve", headers=d["alice_h"],
    )
    assert approve.status_code == 200, approve.text

    me = client.get("/api/follow/me", headers=d["bob_h"]).json()
    assert me["summary"]["follow_node_count"] == 1


def test_primary_switch_keeps_ai_pending_application(client):
    """AI 跟单待审申请在主节点切换后不被取消，带单源快照刷成新主节点。"""
    from tests.test_ai_follow_api import _setup as _ai_setup

    admin_h = _login(client, "admin")
    s = _ai_setup(client, admin_h, caps=["ai_strategy", "follow_leader"])
    bob_h = _login(client, "bob")
    join = client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    assert join.status_code == 200, join.text
    request_id = join.json()["pending"][0]["request_id"]

    switch = client.post(
        f"/api/nodes/{s['h_extra']}/primary", json={"is_primary": True}, headers=admin_h,
    )
    assert switch.status_code == 200, switch.text

    from app.db import SessionLocal
    from app.orm import AiFollowApplication
    from sqlalchemy import select

    async def read():
        async with SessionLocal() as s2:
            row = await s2.get(AiFollowApplication, request_id)
            return (row.status, row.leader_primary_node_id) if row else None

    state = client.portal.call(read)
    assert state is not None, "AI 待审申请不应被删除"
    assert state[0] == "pending", f"AI 待审申请不应被取消，实际 {state[0]}"
    assert state[1] == s["h_extra"], "带单源快照应刷成新主节点"


# ---------------------------------------------------------------------------
# D4：一键触发按语义复用迁移后的分组
# ---------------------------------------------------------------------------
def test_quick_trigger_reuses_migrated_group(client, monkeypatch):
    """A -> C 后用 C 触发：复用迁移后的分组，不新建平行分组。"""
    from app import trading_api
    from app.connections import manager

    admin_h = _login(client, "admin")
    a_primary = _mk_node(client, admin_h, "quick-A", 92001)
    c_node = _mk_node(client, admin_h, "quick-C", 92002, primary=False)

    headers = {"Authorization": _login(client, "admin")["Authorization"]}
    with monkeypatch.context() as mp:
        mp.setattr(manager, "is_node_online", lambda _node_id: True)

        async def _fake_process_signal(*_a, **_kw):
            return {"status": "accepted", "signal_id": "s", "groups": 1, "targets": 1}

        mp.setattr(trading_api, "process_signal", _fake_process_signal)

        body = {
            "node_id": a_primary, "strategy_type": "grid",
            "symbol": "XAUUSD", "volume": 0.01, "direction": "all",
            "price_lower": 1900.0, "price_upper": 2000.0,
            "grid_count": 10, "lot_per_grid": 0.01,
        }
        first = client.post("/api/trading/quick-trigger", json=body, headers=headers)
        assert first.status_code == 200, first.text
        first_group = first.json()["group_id"]
        first_strategy = first.json()["strategy_id"]

        # 切主节点：C 上任
        switch = client.post(
            f"/api/nodes/{c_node}/primary", json={"is_primary": True}, headers=admin_h,
        )
        assert switch.status_code == 200, switch.text

        body2 = {**body, "node_id": c_node}
        second = client.post("/api/trading/quick-trigger", json=body2, headers=headers)
        assert second.status_code == 200, second.text
        assert second.json()["group_id"] == first_group, "应复用迁移后的分组，而不是新建"
        assert second.json()["strategy_id"] == first_strategy, "应复用同一个策略"

    groups = client.get("/api/groups", headers=admin_h).json()
    matching = [g for g in groups if g["strategy_id"] == first_strategy]
    assert len(matching) == 1, f"不应出现平行分组，实际 {len(matching)}"
