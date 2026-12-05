"""自动自跟单：非主节点自动跟随本人带单源分组（免申请免审核）。

覆盖这条链路的关键保证：
- 节点开通即自动跟上（T1），新建带单源分组即自动跟上（T2），换主节点后补建（T3）；
- **主节点永不参与**（红线 1：主节点是带单源，跟自己的单会信号回流）；
- 人工移除过 / 拒绝过的组合**不自动复活**（红线 2）；
- 已是该分组 owner 成员的非主节点**不建关系**（它本来就在 participant_ids 里，
  天然收得到信号）；
- 用户永远能自行退出（红线 3：不依赖任何全局开关）；
- 幂等：重复对账不产生重复行；
- 管理员止血阀（auto_follow_own_groups）关掉后完全不建关系。

测试装置约定
------------
`_setup` 里先把 alice 的自动跟单**关掉**（管理员止血阀），再搭好节点与分组。
这样每个用例都能精确控制「什么时候开自动跟单」，避免建分组时（T2）就
抢先建好关系、把待验证的路径吃掉。开启用 `_enable(client, admin_h, alice)`。
"""
import pathlib

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.redis_store import RedisStore
from tests.test_helpers import auth_headers, drop_test_db, reset_test_db

# 与 conftest 的 MYSQL_DSN 指向同一个库：全部 API 用例共用，必须复用同一个路径
_TEST_DB = pathlib.Path(__file__).resolve().parent / "_test_api.db"
_PWD = "pass1234"
CAP = "follow_leader"


@pytest.fixture
def client(monkeypatch):
    def fake_from_url(cls, url=None):
        return RedisStore(fakeredis.FakeAsyncRedis(decode_responses=True))

    reset_test_db(_TEST_DB)
    monkeypatch.setattr(RedisStore, "from_url", classmethod(fake_from_url))
    from app.main import app

    with TestClient(app) as c:
        yield c
    drop_test_db(_TEST_DB)


def _login(client, username: str) -> dict:
    if username == "admin":
        return auth_headers(client)
    r = client.post("/api/login", json={"username": username, "password": _PWD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _mk_user(client, h, username: str) -> dict:
    r = client.post("/api/users", json={"username": username, "password": _PWD}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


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


def _make_role(client, admin_h, code: str, name: str, menus: list[str], caps: list[str]) -> dict:
    r = client.post(
        "/api/roles", json={"code": code, "name": name, "menus": menus, "capabilities": caps},
        headers=admin_h,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _bind_role(client, admin_h, user_id: int, role_id: int) -> None:
    r = client.put(f"/api/users/{user_id}/roles", json={"role_ids": [role_id]}, headers=admin_h)
    assert r.status_code == 200, r.text


def _mk_strategy(client, h, name: str, template_id: str = "tpl_2", symbol: str = "XAUUSD") -> str:
    """建策略；一个策略只能绑一个分组，所以每个分组要各自的策略。"""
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


def _mk_group(client, h, node_ids: list[str], name: str, strategy_id: str | None = None) -> str:
    payload: dict = {"name": name, "node_ids": node_ids}
    if strategy_id:
        payload["strategy_id"] = strategy_id
    r = client.post("/api/groups", json=payload, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["group_id"]


class Ctx:
    """一次测试装置：alice（带单员）名下 1 主节点 + 2 非主节点 + 1 带单源分组。"""

    def __init__(self, client):
        self.client = client
        self.admin_h = _login(client, "admin")
        self.alice = _mk_user(client, self.admin_h, "alice")
        leader_role = _make_role(client, self.admin_h, "leader", "带单员",
                                 ["follow", "trading", "groups"], [CAP])
        _bind_role(client, self.admin_h, self.alice["id"], leader_role["id"])

        # 新用户默认**开**自动跟单。这里先关掉，再搭节点与分组 ——
        # 否则建分组时（T2）就会抢先建好关系，把待验证的路径吃掉。
        self.set_auto_follow(False)

        self.primary = _mk_node(client, self.admin_h, "alice-primary", 91001)
        self.extra1 = _mk_node(client, self.admin_h, "alice-extra-1", 91002, primary=False)
        self.extra2 = _mk_node(client, self.admin_h, "alice-extra-2", 91003, primary=False)
        assert _assign(client, self.admin_h, self.alice["id"],
                       [self.primary, self.extra1, self.extra2], True).status_code == 200

        self.alice_h = _login(client, "alice")
        self.strategy_id = _mk_strategy(client, self.alice_h, "alice-趋势")
        # 分组只含主节点 -> 带单源分组；两个非主节点**不在**分组里
        self.group = _mk_group(client, self.alice_h, [self.primary], "alice-带单组", self.strategy_id)
        assert not self.relations(), "自动跟单关着时不应有关系"

    # -- 开关 --
    def set_auto_follow(self, enabled: bool):
        r = self.client.patch("/api/follow/auto-follow",
                              json={"user_id": self.alice["id"], "enabled": enabled},
                              headers=self.admin_h)
        assert r.status_code == 200, r.text
        return r

    def enable(self):
        self.set_auto_follow(True)

    # -- 动作 --
    def reconcile(self):
        r = self.client.post("/api/follow/auto-reconcile", json={}, headers=self.alice_h)
        assert r.status_code == 200, r.text
        return r.json()

    def relations(self) -> list[tuple[str, str]]:
        """读生效关系表 [(group_id, node_id)]。"""
        async def read():
            from sqlalchemy import select
            from app.db import SessionLocal
            from app.orm import GroupFollowerNode
            async with SessionLocal() as session:
                rows = await session.execute(select(
                    GroupFollowerNode.group_id, GroupFollowerNode.node_id))
                return [(a, b) for a, b in rows.all()]
        return self.client.portal.call(read)

    def requests(self) -> list[tuple[str, str, str]]:
        """读申请单 [(group_id, node_id, status)]。"""
        async def read():
            from sqlalchemy import select
            from app.db import SessionLocal
            from app.orm import FollowRequest
            async with SessionLocal() as session:
                rows = await session.execute(select(
                    FollowRequest.group_id, FollowRequest.node_id, FollowRequest.status))
                return [(a, b, c) for a, b, c in rows.all()]
        return self.client.portal.call(read)


@pytest.fixture
def ctx(client):
    return Ctx(client)


# ---------------------------------------------------------------------------
# 对账：非主节点自动进入本人带单源分组
# ---------------------------------------------------------------------------
def test_non_primary_node_auto_follows_own_leader_group(ctx):
    """非主节点自动成为本人带单源分组的跟单成员，无需申请与审核。"""
    assert (ctx.group, ctx.extra1) not in ctx.relations()

    ctx.enable()
    result = ctx.reconcile()
    assert len(result["adopted"]) == 2, "两个非主节点都应被拉进带单源分组"

    rels = ctx.relations()
    assert (ctx.group, ctx.extra1) in rels
    assert (ctx.group, ctx.extra2) in rels
    # 申请单也要落一行（approved），否则带单员无法移除它
    reqs = ctx.requests()
    assert (ctx.group, ctx.extra1, "approved") in reqs
    assert (ctx.group, ctx.extra2, "approved") in reqs


def test_primary_node_never_auto_follows(ctx):
    """红线 1：主节点永不参与自动跟单（它是带单源）。"""
    ctx.enable()
    ctx.reconcile()

    rels = ctx.relations()
    assert rels, "非主节点应建立关系"
    assert all(nid != ctx.primary for _gid, nid in rels), "主节点不应出现在跟单关系里"


def test_auto_follow_skips_owner_member_of_group(ctx):
    """已在该分组里的非主节点不建跟单关系（它本来就在 participant_ids 里）。"""
    ctx.enable()
    # 新建一个含主节点 + extra1 的分组 -> extra1 是该分组的 owner 成员
    # （一个策略只能绑一个分组，所以另建一个策略）
    strategy2 = _mk_strategy(ctx.client, ctx.alice_h, "alice-趋势2")
    g = _mk_group(ctx.client, ctx.alice_h, [ctx.primary, ctx.extra1], "alice-带单组2", strategy2)

    ctx.reconcile()

    rels = ctx.relations()
    assert (g, ctx.extra1) not in rels, "已是该分组自有成员的节点不该再建跟单关系"
    assert (ctx.group, ctx.extra1) in rels, "另一个分组里的 extra1 仍应建立关系"


def test_auto_follow_is_idempotent(ctx):
    """重复对账不产生重复行。"""
    ctx.enable()
    ctx.reconcile()
    first = ctx.relations()
    assert first, "第一次对账应建立关系"

    result = ctx.reconcile()
    assert result["adopted"] == [], "第二次对账不应再建立关系"
    assert ctx.relations() == first


def test_stopped_node_is_not_auto_followed(ctx):
    """停用的节点不参与自动跟单。"""
    off = ctx.client.patch(f"/api/nodes/{ctx.extra1}", json={"enabled": False},
                           headers=ctx.admin_h)
    assert off.status_code == 200, off.text

    ctx.enable()
    ctx.reconcile()

    rels = ctx.relations()
    assert (ctx.group, ctx.extra1) not in rels, "停用节点不应被自动拉入"
    assert (ctx.group, ctx.extra2) in rels, "其它非主节点不受影响"


# ---------------------------------------------------------------------------
# 红线 2：人工介入过的组合不自动复活
# ---------------------------------------------------------------------------
def test_manually_removed_relation_is_not_revived(ctx):
    """用户手动移出跟单后，自动对账不得重建该关系。"""
    ctx.enable()
    ctx.reconcile()
    assert (ctx.group, ctx.extra1) in ctx.relations()

    leave = ctx.client.post("/api/follow/leave", json={
        "leader_user_id": ctx.alice["id"], "group_ids": [ctx.group], "node_ids": [ctx.extra1],
    }, headers=ctx.alice_h)
    assert leave.status_code == 200, leave.text
    assert (ctx.group, ctx.extra1) not in ctx.relations()

    ctx.reconcile()
    rels = ctx.relations()
    assert (ctx.group, ctx.extra1) not in rels, "手动移出过的组合不应被自动复活"
    assert (ctx.group, ctx.extra2) in rels, "其它节点不受影响"


def test_leader_removed_member_is_not_revived(ctx):
    """带单员在频道页移除成员后，自动对账不得重建该关系。"""
    ctx.enable()
    ctx.reconcile()
    assert (ctx.group, ctx.extra1) in ctx.relations()

    reviewed = ctx.client.get("/api/follow-channel/requests", params={"status": "reviewed"},
                              headers=ctx.alice_h).json()
    request_id = next(
        r["request_id"] for applicant in reviewed["applicants"] for r in applicant["nodes"]
        if r["node_id"] == ctx.extra1
    )
    rm = ctx.client.post("/api/follow-channel/members/remove",
                         json={"request_ids": [request_id]}, headers=ctx.alice_h)
    assert rm.status_code == 200, rm.text
    assert (ctx.group, ctx.extra1) not in ctx.relations()

    ctx.reconcile()
    rels = ctx.relations()
    assert (ctx.group, ctx.extra1) not in rels, "带单员移除过的组合不应被自动复活"


def test_rejected_request_is_not_revived(ctx):
    """被拒绝过的组合不自动复活。"""
    # 手工申请后拒绝（此时自动跟单是关的，手工申请走正常路径）
    apply_r = ctx.client.post("/api/follow/join", json={
        "leader_user_id": ctx.alice["id"], "group_ids": [ctx.group], "node_ids": [ctx.extra1],
    }, headers=ctx.alice_h)
    assert apply_r.status_code == 200, apply_r.text
    assert apply_r.json()["pending"], "手工申请应产生一条待审申请单"
    request_id = apply_r.json()["pending"][0]["request_id"]
    reject = ctx.client.post(f"/api/follow-channel/requests/{request_id}/reject",
                             json={"reason": "暂不接收"}, headers=ctx.alice_h)
    assert reject.status_code == 200, reject.text

    ctx.enable()
    ctx.reconcile()
    rels = ctx.relations()
    assert (ctx.group, ctx.extra1) not in rels, "被拒绝过的组合不应被自动复活"
    assert (ctx.group, ctx.extra2) in rels, "其它节点不受影响"


def test_pending_request_is_auto_approved(ctx):
    """待审的手工申请被自动批准（自跟单不用自己审自己）。"""
    apply_r = ctx.client.post("/api/follow/join", json={
        "leader_user_id": ctx.alice["id"], "group_ids": [ctx.group], "node_ids": [ctx.extra1],
    }, headers=ctx.alice_h)
    assert apply_r.status_code == 200, apply_r.text
    request_id = apply_r.json()["pending"][0]["request_id"]
    assert (ctx.group, ctx.extra1) not in ctx.relations(), "待审时不该有生效关系"

    ctx.enable()
    ctx.reconcile()

    assert (ctx.group, ctx.extra1) in ctx.relations(), "待审申请应被自动批准"
    assert (ctx.group, ctx.extra1, "approved") in ctx.requests()
    assert request_id is not None


# ---------------------------------------------------------------------------
# 管理员止血阀
# ---------------------------------------------------------------------------
def test_admin_can_disable_auto_follow(ctx):
    """管理员关掉开关后，对账不建立任何关系。"""
    ctx.enable()
    ctx.set_auto_follow(False)

    result = ctx.reconcile()
    assert result["adopted"] == []
    assert ctx.relations() == []


def test_normal_user_cannot_toggle_auto_follow(ctx):
    """普通用户没有这个入口（功能是固有行为，不需要用户设置）。"""
    r = ctx.client.patch("/api/follow/auto-follow",
                         json={"user_id": ctx.alice["id"], "enabled": False},
                         headers=ctx.alice_h)
    assert r.status_code == 403, r.text


def test_normal_user_cannot_reconcile_other_user(client, ctx):
    """普通用户只能对账自己的自动跟单。"""
    bob = _mk_user(client, ctx.admin_h, "bob")
    bob_h = _login(client, "bob")

    r = client.post("/api/follow/auto-reconcile", json={"user_id": ctx.alice["id"]},
                    headers=bob_h)
    assert r.status_code == 403, r.text


# ---------------------------------------------------------------------------
# T1 / T2 / T3 触发点
# ---------------------------------------------------------------------------
def test_t1_node_enabled_triggers_auto_follow(ctx):
    """T1：节点从停用变可用时，自动跟上本人带单源分组。"""
    ctx.enable()
    off = ctx.client.patch(f"/api/nodes/{ctx.extra1}", json={"enabled": False},
                           headers=ctx.admin_h)
    assert off.status_code == 200, off.text
    assert (ctx.group, ctx.extra1) not in ctx.relations()

    on = ctx.client.patch(f"/api/nodes/{ctx.extra1}", json={"enabled": True},
                          headers=ctx.admin_h)
    assert on.status_code == 200, on.text
    assert (ctx.group, ctx.extra1) in ctx.relations(), "节点可用后应自动跟上"


def test_t2_new_leader_group_pulls_in_non_primary_nodes(ctx):
    """T2：新建带单源分组后，已有非主节点自动进入。"""
    ctx.enable()
    strategy2 = _mk_strategy(ctx.client, ctx.alice_h, "alice-趋势3")
    g = _mk_group(ctx.client, ctx.alice_h, [ctx.primary], "alice-带单组3", strategy2)

    rels = ctx.relations()
    assert (g, ctx.extra1) in rels, "新建带单源分组后非主节点应自动进入"
    assert (g, ctx.extra2) in rels


def test_t3_switch_primary_keeps_old_relations(ctx):
    """T3：主节点切换后，既有跟单关系保留（既有语义）。"""
    ctx.enable()
    ctx.reconcile()
    assert (ctx.group, ctx.extra1) in ctx.relations()

    p = ctx.client.post(f"/api/nodes/{ctx.extra1}/primary", json={"is_primary": True},
                        headers=ctx.admin_h)
    assert p.status_code == 200, p.text

    rels = ctx.relations()
    assert (ctx.group, ctx.extra1) in rels, "主节点切换保留既有跟单关系"
    assert (ctx.group, ctx.extra2) in rels, "其余非主节点仍应跟新主节点的带单源分组"
