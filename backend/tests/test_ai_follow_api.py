"""AI 交易（ai_follow）端到端用例（fakeredis + SQLite，无需外部服务）。

覆盖这条链路的关键保证：
- **机器人准入 = ai_strategy 且 follow_leader**（两个能力都要）；
- **分组开关 accept_ai_follow 默认关闭**，不开放的分组不进广场、也写不进跟单关系；
- **市场互斥**：带单 tab 加不进 tpl_1 分组，AI tab 加不进 tpl_2/tpl_3 分组；
- 移出跟单默认**不停止在跑任务**（close_tasks 默认 false）；
- 跟单员能力不足 / 分组未开放时，仍可自行移出（清理不需要能力）。
"""
import pathlib

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.redis_store import RedisStore
from tests.test_helpers import approve_follow_requests
from tests.test_helpers import auth_headers, drop_test_db, reset_test_db

# 与 conftest 的 MYSQL_DSN 指向同一个库：全部 API 用例共用，必须复用同一个路径
_TEST_DB = pathlib.Path(__file__).resolve().parent / "_test_api.db"
_PWD = "pass1234"
CAP_AI = "ai_strategy"
CAP_LEADER = "follow_leader"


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


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _login(client, username: str) -> dict:
    if username == "admin":
        return auth_headers(client)
    r = client.post("/api/login", json={"username": username, "password": _PWD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _approve_pending(client, headers, request_ids=None):
    """为测试后续运行行为建立已审核前置条件。"""
    response = client.get("/api/ai-channel/requests", params={"page_size": 100}, headers=headers)
    if response.status_code == 403:
        return
    assert response.status_code == 200, response.text
    for request_id in response.json()["all_pending_request_ids"] if request_ids is None else request_ids:
        approved = client.post(f"/api/ai-channel/requests/{request_id}/approve", headers=headers)
        assert approved.status_code == 200, approved.text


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
        "/api/roles",
        json={"code": code, "name": name, "menus": menus, "capabilities": caps},
        headers=admin_h,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _bind_role(client, admin_h, user_id: int, role_id: int) -> None:
    r = client.put(f"/api/users/{user_id}/roles", json={"role_ids": [role_id]}, headers=admin_h)
    assert r.status_code == 200, r.text


def _mk_ai_strategy(client, h, name: str, symbol: str = "XAUUSD") -> str:
    """建一个 AI 智能加仓策略（tpl_1）；需要 ai_strategy 能力。"""
    r = client.post(
        "/api/strategies",
        json={"name": name, "template_id": "tpl_1", "symbol": symbol},
        headers=h,
    )
    assert r.status_code == 201, r.text
    return r.json()["strategy_id"]


def _mk_trend_strategy(client, h, name: str, symbol: str = "EURUSD") -> str:
    """建一个趋势策略（tpl_2，即「开仓策略」）；模版默认规则合法，不用显式给 rules。"""
    r = client.post(
        "/api/strategies",
        json={"name": name, "template_id": "tpl_2", "symbol": symbol},
        headers=h,
    )
    assert r.status_code == 201, r.text
    return r.json()["strategy_id"]


def _mk_grid_strategy(client, h, name: str, symbol: str = "EURUSD") -> str:
    """建一个网格策略（tpl_3）；模版默认规则不合法，必须显式给一条可用规则。"""
    r = client.post(
        "/api/strategies",
        json={
            "name": name, "template_id": "tpl_3", "symbol": symbol,
            "rules": [{
                "type": 4, "status": 1, "action": "all",
                "price_lower": 1.0, "price_upper": 1.1,
                "grid_count": 10, "grid_mode": "arithmetic",
                "grid_side": "long", "lot_per_grid": 0.01,
                "total_lot_limit": 0.0, "trigger_price": 0.0,
                "stop_lower": 0.0, "stop_upper": 0.0,
                "close_on_stop": True,
                "trailing_up": False, "trailing_max": 0,
            }],
        },
        headers=h,
    )
    assert r.status_code == 201, r.text
    return r.json()["strategy_id"]


def _mk_group(client, h, node_ids: list[str], name: str, strategy_id: str = "",
              accept_ai_follow: bool = False) -> str:
    payload = {"name": name, "node_ids": node_ids}
    if strategy_id:
        payload["strategy_id"] = strategy_id
    payload["accept_ai_follow"] = accept_ai_follow
    r = client.post("/api/groups", json=payload, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["group_id"]


def _setup(client, admin_h, *, caps: list[str], ai_group: bool = True,
           open_ai: bool = True, suffix: str = "") -> dict:
    """建主人（host）+ 跟单员（bob），返回关键 id。

    caps: 主人持有的能力列表（决定能否进广场）
    ai_group: 是否给主人建一个 tpl_1 分组
    open_ai: 该 tpl_1 分组是否开放 AI 跟单
    suffix: 用户名后缀（同一次用例里建多组时避免重名）
    """
    host = _mk_user(client, admin_h, f"robot{suffix}")
    bob = _mk_user(client, admin_h, f"bob{suffix}")

    host_role = _make_role(
        client, admin_h, f"hostrole{suffix}", f"机器人主人{suffix}",
        ["ai_trade", "follow", "groups", "strategies"], caps,
    )
    bob_role = _make_role(
        client, admin_h, f"bobrole{suffix}", f"跟单员{suffix}",
        ["ai_trade", "follow", "groups", "strategies"], [],
    )
    _bind_role(client, admin_h, host["id"], host_role["id"])
    _bind_role(client, admin_h, bob["id"], bob_role["id"])

    base = 90001 + (int(suffix) * 10 if suffix.isdigit() else 0)
    h_primary = _mk_node(client, admin_h, f"host-primary{suffix}", base + 1)
    h_extra = _mk_node(client, admin_h, f"host-extra{suffix}", base + 2, primary=False)
    b_primary = _mk_node(client, admin_h, f"bob-primary{suffix}", base + 3)
    b_follow = _mk_node(client, admin_h, f"bob-follow{suffix}", base + 4, primary=False)
    assert _assign(client, admin_h, host["id"], [h_primary, h_extra]).status_code == 200
    assert _assign(client, admin_h, bob["id"], [b_primary, b_follow]).status_code == 200

    host_h = _login(client, f"robot{suffix}")
    ai_group_id = ""
    if ai_group:
        sid = _mk_ai_strategy(client, host_h, "host-ai")
        ai_group_id = _mk_group(
            client, host_h, [h_primary], "host-ai组", strategy_id=sid,
            accept_ai_follow=open_ai,
        )
    return {
        "host": host, "bob": bob, "host_h": host_h,
        "h_primary": h_primary, "h_extra": h_extra,
        "b_primary": b_primary, "b_follow": b_follow,
        "ai_group_id": ai_group_id,
    }


# ---------------------------------------------------------------------------
# 机器人准入：两个能力都要
# ---------------------------------------------------------------------------
def test_ai_trade_menu_registered():
    """【AI 交易】菜单码进了注册表，且对普通用户可分配（默认进普通用户角色）。"""
    from app import permissions

    assert permissions.MENU_AI_TRADE == "ai_trade"
    assert permissions.MENU_AI_TRADE in permissions.ALL_MENU_CODES
    assert permissions.MENU_AI_TRADE in permissions.ASSIGNABLE_MENU_CODES
    assert permissions.MENU_AI_TRADE in permissions.DEFAULT_USER_MENUS


def test_can_host_ai_robot_requires_both_capabilities():
    """机器人准入 = ai_strategy **且** follow_leader，两个都要。"""
    from app import permissions

    def p(caps):
        return permissions.Principal(
            user_id=1, username="u", is_admin=False,
            menus=frozenset(), capabilities=frozenset(caps),
        )

    assert permissions.can_host_ai_robot(p([CAP_AI, CAP_LEADER])) is True
    assert permissions.can_host_ai_robot(p([CAP_AI])) is False
    assert permissions.can_host_ai_robot(p([CAP_LEADER])) is False
    assert permissions.can_host_ai_robot(p([])) is False
    # 管理员放行
    admin = permissions.Principal(
        user_id=1, username="u", is_admin=True, menus=frozenset(),
        capabilities=frozenset(),
    )
    assert permissions.can_host_ai_robot(admin) is True


def test_robot_requires_both_capabilities(client):
    """只持一个能力的主人不进广场；两个都有才进。"""
    admin_h = _login(client, "admin")

    # 只持 ai_strategy
    _setup(client, admin_h, caps=[CAP_AI], ai_group=False)
    bob_h = _login(client, "bob")
    r = client.get("/api/ai-follow/robots", headers=bob_h)
    assert r.status_code == 200, r.text
    assert [x["username"] for x in r.json()["robots"]] == [], "只有 ai_strategy 不够"

    # 只持 follow_leader
    _setup(client, admin_h, caps=[CAP_LEADER], ai_group=False, suffix="2")
    r = client.get("/api/ai-follow/robots", headers=bob_h)
    assert r.status_code == 200, r.text
    assert [x["username"] for x in r.json()["robots"]] == [], "只有 follow_leader 不够"


def test_robot_with_both_capabilities_appears(client):
    """两个能力都有 + 有已开放 AI 跟单的 tpl_1 分组 -> 进广场。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")
    r = client.get("/api/ai-follow/robots", headers=bob_h)
    assert r.status_code == 200, r.text
    robots = r.json()["robots"]
    assert [x["username"] for x in robots] == ["robot"]
    assert robots[0]["ai_group_count"] == 1


# ---------------------------------------------------------------------------
# 分组开关 accept_ai_follow（默认关）
# ---------------------------------------------------------------------------
def test_ai_group_not_open_by_default(client):
    """accept_ai_follow 默认关闭 -> 分组不进广场。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER], open_ai=False)
    bob_h = _login(client, "bob")
    r = client.get("/api/ai-follow/robots", headers=bob_h)
    assert r.status_code == 200, r.text
    assert r.json()["robots"] == [], "未开放 AI 跟单的分组不进广场"


def test_ai_group_default_flag_is_false(client):
    """新建分组的 accept_ai_follow 默认为 false（显式开关，默认关）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER], ai_group=False)
    gid = _mk_group(client, s["host_h"], [s["h_primary"]], "普通分组")
    r = client.get(f"/api/groups/{gid}", headers=admin_h)
    assert r.status_code == 200, r.text
    assert r.json()["accept_ai_follow"] is False


def test_accept_ai_follow_toggle_persists(client):
    """打开 accept_ai_follow 后，分组进广场（验证缓存 dict 同步写入）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER], open_ai=False)
    gid = s["ai_group_id"]

    r = client.patch(
        f"/api/groups/{gid}", json={"accept_ai_follow": True}, headers=admin_h,
    )
    assert r.status_code == 200, r.text
    assert r.json()["accept_ai_follow"] is True

    bob_h = _login(client, "bob")
    r2 = client.get("/api/ai-follow/robots", headers=bob_h)
    assert r2.status_code == 200, r2.text
    assert [x["username"] for x in r2.json()["robots"]] == ["robot"], "开放后应进广场"


# ---------------------------------------------------------------------------
# 加入 AI 跟单
# ---------------------------------------------------------------------------
def test_join_ai_follow_succeeds(client):
    """正常加入：节点是自己的、非主节点、分组已开放。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")
    r = client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    _approve_pending(client, s["host_h"])
    assert r.status_code == 200, r.text
    assert r.json()["joined"] == []
    assert len(r.json()["pending"]) == 1

    # 我的 AI 跟单里能看到
    m = client.get("/api/ai-follow/me", headers=bob_h)
    assert m.status_code == 200, m.text
    following = m.json()["following"]
    assert len(following) == 1
    assert following[0]["robot"]["username"] == "robot"


def test_join_ai_follow_rejects_unopened_group(client):
    """未开放 AI 跟单的分组写不进关系（开关在**写入侧**校验）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER], open_ai=False)
    bob_h = _login(client, "bob")
    r = client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    _approve_pending(client, s["host_h"])
    assert r.status_code == 400, r.text


def test_join_ai_follow_rejects_grid_group(client):
    """AI tab 加不进 tpl_3 分组（市场互斥）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER], ai_group=False)
    sid = _mk_grid_strategy(client, s["host_h"], "host-grid")
    gid = _mk_group(client, s["host_h"], [s["h_primary"]], "host-grid组", strategy_id=sid)
    bob_h = _login(client, "bob")
    r = client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [gid],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    _approve_pending(client, s["host_h"])
    assert r.status_code == 400, r.text


def test_follow_tab_rejects_ai_group(client):
    """带单 tab 加不进 tpl_1 分组（两个市场互斥）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")
    r = client.post(
        "/api/follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    approve_follow_requests(client)
    assert r.status_code == 400, r.text


def test_join_ai_follow_allows_primary_after_approval(client):
    """AI 主节点可申请，审核通过后生效。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")
    r = client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_primary"]],
        },
        headers=bob_h,
    )
    _approve_pending(client, s["host_h"])
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# 移出 AI 跟单
# ---------------------------------------------------------------------------
def test_leave_ai_follow_works(client):
    """移出：关系解除。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")
    client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    _approve_pending(client, s["host_h"])
    r = client.post(
        "/api/ai-follow/leave",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["removed"]) == 1

    m = client.get("/api/ai-follow/me", headers=bob_h)
    assert m.json()["following"] == []


def test_leave_ai_follow_default_keeps_running_tasks(client):
    """close_tasks 默认 false -> 在跑任务不停止（移出后仍继续运行至结束）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")
    client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    _approve_pending(client, s["host_h"])
    r = client.post(
        "/api/ai-follow/leave",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # 没有进行中任务时不会有 closing/forced，也不会误报 warning
    assert body["closing"] == []
    assert body["forced"] == []


def test_leave_ai_follow_works_after_capability_revoked(client):
    """主人被撤销能力后，跟单员仍能自行移出（清理不需要能力）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")
    client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    _approve_pending(client, s["host_h"])
    # 撤销能力
    roles = client.get("/api/roles", headers=admin_h).json()
    role = next(r for r in roles if r["code"] == "hostrole")
    client.put(
        f"/api/roles/{role['id']}/capabilities",
        json={"capabilities": []}, headers=admin_h,
    )
    r = client.post(
        "/api/ai-follow/leave",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    assert r.status_code == 200, r.text
    m = client.get("/api/ai-follow/me", headers=bob_h)
    assert m.json()["following"] == []


# ---------------------------------------------------------------------------
# 机器人详情
# ---------------------------------------------------------------------------
def test_robot_detail_returns_groups_and_my_nodes(client):
    """详情：可开放的 AI 分组 + 我的可跟单节点。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")
    r = client.get(f"/api/ai-follow/robots/{s['host']['id']}", headers=bob_h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["robot"]["username"] == "robot"
    assert len(body["groups"]) == 1
    assert body["groups"][0]["group_id"] == s["ai_group_id"]
    # AI 不支持信号并发
    assert body["groups"][0]["signal_concurrent_enabled"] is False
    assert body["groups"][0]["concurrent_unavailable_reason"]
    # 我的可跟单节点：只有非主节点
    assert {n["node_id"] for n in body["my_nodes"]} == {s["b_primary"], s["b_follow"]}


def test_robot_detail_404_when_not_host(client):
    """不具备机器人资格的用户，详情 404（不泄露存在性）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")
    r = client.get(f"/api/ai-follow/robots/{s['bob']['id']}", headers=bob_h)
    assert r.status_code == 404, r.text


# ---------------------------------------------------------------------------
# 已跟标记必须按分组维度（跨市场不串）
# ---------------------------------------------------------------------------
def test_detail_my_follow_node_ids_are_group_scoped(client):
    """my_follow_node_ids 是**分组维度**的：跟了开仓策略分组 ≠ 跟了 AI 分组。

    前端「已跟过」标记直接读这个字段 —— 如果它跨市场串了，
    客户只跟了 tpl_2 开仓策略分组时，AI 分组上也会显示「已跟过」（误导）。
    """
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    # 主人再开一个 tpl_2「开仓策略」分组（带单市场，非 AI 市场）
    sid = _mk_trend_strategy(client, s["host_h"], "host-trend")
    trend_gid = _mk_group(client, s["host_h"], [s["h_primary"]], "host-trend组", strategy_id=sid)

    # 客户只跟**开仓策略分组**（带单 tab）
    r = client.post(
        "/api/follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [trend_gid],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    approve_follow_requests(client)
    assert r.status_code == 200, r.text

    # AI 详情里，该节点**没有**跟任何 AI 分组
    d = client.get(f"/api/ai-follow/robots/{s['host']['id']}", headers=bob_h)
    assert d.status_code == 200, d.text
    ai_groups = d.json()["groups"]
    assert [g["group_id"] for g in ai_groups] == [s["ai_group_id"]]
    assert ai_groups[0]["my_follow_node_ids"] == [], "跟了开仓策略分组不代表跟了 AI 分组"


def test_detail_my_follow_node_ids_reflects_own_group(client):
    """真正跟了 AI 分组时，该分组的 my_follow_node_ids 才有值。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    r = client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    _approve_pending(client, s["host_h"])
    assert r.status_code == 200, r.text

    d = client.get(f"/api/ai-follow/robots/{s['host']['id']}", headers=bob_h)
    assert d.status_code == 200, d.text
    ai_groups = d.json()["groups"]
    assert ai_groups[0]["my_follow_node_ids"] == [s["b_follow"]]


# ---------------------------------------------------------------------------
# 「已跟」计数必须按市场隔离（本市场内我已跟的分组/节点数）
# ---------------------------------------------------------------------------
def test_ai_robot_list_my_follow_count_excludes_follow_market(client):
    """【AI 广场】只跟了开仓策略分组 -> 机器人卡片**不得**显示「已跟」。

    这是用户报的现象：跟了带单员A 的**开仓策略**（tpl_2），没跟他的
    **AI 交易策略**（tpl_1），但 AI 交易界面显示「已跟」。

    根因：两个市场共用同一张 `group_follower_node` 关系表，而广场的
    `my_follow_node_count` 直接数了**全部**关系，没有按市场过滤。
    """
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    # 主人再开一个 tpl_2「开仓策略」分组（带单市场，非 AI 市场）
    sid = _mk_trend_strategy(client, s["host_h"], "host-trend")
    trend_gid = _mk_group(client, s["host_h"], [s["h_primary"]], "host-trend组", strategy_id=sid)

    # 客户只跟**开仓策略分组**（带单 tab）
    r = client.post(
        "/api/follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [trend_gid],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    approve_follow_requests(client)
    assert r.status_code == 200, r.text

    # AI 广场：机器人卡片必须是「未跟」
    r = client.get("/api/ai-follow/robots", headers=bob_h)
    assert r.status_code == 200, r.text
    robot = next(x for x in r.json()["robots"] if x["leader_user_id"] == s["host"]["id"])
    assert robot["my_follow_node_count"] == 0, "跟了开仓策略分组不代表跟了 AI 分组"
    assert robot["my_follow_group_count"] == 0, "开仓策略分组不计入 AI 市场的已跟分组数"


def test_ai_robot_detail_my_follow_count_excludes_follow_market(client):
    """【AI 详情】同样按市场隔离：只跟开仓策略分组时计数为 0。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    sid = _mk_trend_strategy(client, s["host_h"], "host-trend")
    trend_gid = _mk_group(client, s["host_h"], [s["h_primary"]], "host-trend组", strategy_id=sid)

    assert client.post(
        "/api/follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [trend_gid],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    approve_follow_requests(client)

    d = client.get(f"/api/ai-follow/robots/{s['host']['id']}", headers=bob_h)
    assert d.status_code == 200, d.text
    robot = d.json()["robot"]
    assert robot["my_follow_node_count"] == 0
    assert robot["my_follow_group_count"] == 0


def test_ai_my_follow_counts_only_ai_market(client):
    """【我的 AI 跟单】的 leader 计数只算 AI 市场（两个市场都跟时不被带单市场撑大）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    sid = _mk_trend_strategy(client, s["host_h"], "host-trend")
    trend_gid = _mk_group(client, s["host_h"], [s["h_primary"]], "host-trend组", strategy_id=sid)

    # 两个市场都跟（同一个节点）
    assert client.post(
        "/api/follow/join",
        json={"leader_user_id": s["host"]["id"], "group_ids": [trend_gid],
              "node_ids": [s["b_follow"]]},
        headers=bob_h,
    ).status_code == 200
    approve_follow_requests(client)
    assert client.post(
        "/api/ai-follow/join",
        json={"leader_user_id": s["host"]["id"], "group_ids": [s["ai_group_id"]],
              "node_ids": [s["b_follow"]]},
        headers=bob_h,
    ).status_code == 200
    _approve_pending(client, s["host_h"])

    m = client.get("/api/ai-follow/me", headers=bob_h)
    assert m.status_code == 200, m.text
    body = m.json()
    robot = body["following"][0]["robot"]
    assert robot["my_follow_group_count"] == 1, "AI 侧只有 1 个分组"
    assert robot["my_follow_node_count"] == 1, "AI 侧只有 1 个跟单节点"
    assert body["summary"]["follow_node_count"] == 1


def test_ai_robot_list_my_follow_count_reflects_own_market(client):
    """真正跟了 AI 分组时，AI 广场的计数必须 > 0（别把正常场景一起改没了）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    assert client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    _approve_pending(client, s["host_h"])

    r = client.get("/api/ai-follow/robots", headers=bob_h)
    robot = next(x for x in r.json()["robots"] if x["leader_user_id"] == s["host"]["id"])
    assert robot["my_follow_node_count"] == 1
    assert robot["my_follow_group_count"] == 1

    d = client.get(f"/api/ai-follow/robots/{s['host']['id']}", headers=bob_h)
    assert d.json()["robot"]["my_follow_node_count"] == 1


# ---------------------------------------------------------------------------
# 市场隔离：移出与「我的跟单」都不能跨市场
# ---------------------------------------------------------------------------
def test_ai_me_excludes_follow_market_groups(client):
    """【我的 AI 跟单】只显示 AI 市场（tpl_1）的分组。

    带单市场（tpl_2）的分组归【带单】tab —— 在 AI tab 显示会让跟单员以为
    自己在跟 AI 机器人，实际跟的是开仓策略分组（而且移出会移错组）。
    """
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    # 主人再开一个 tpl_2「开仓策略」分组（带单市场，非 AI 市场）
    sid = _mk_trend_strategy(client, s["host_h"], "host-trend")
    trend_gid = _mk_group(client, s["host_h"], [s["h_primary"]], "host-trend组", strategy_id=sid)

    # 客户跟**开仓策略分组**（带单 tab），并跟 AI 分组（AI tab）
    assert client.post(
        "/api/follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [trend_gid],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    approve_follow_requests(client)
    assert client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    _approve_pending(client, s["host_h"])

    m = client.get("/api/ai-follow/me", headers=bob_h)
    assert m.status_code == 200, m.text
    body = m.json()
    gids = [g["group_id"] for f in body["following"] for g in f["groups"]]
    assert gids == [s["ai_group_id"]], "AI tab 不应出现带单市场的分组"
    # 计数口径也只算 AI 市场的关系
    assert body["summary"]["follow_node_count"] == 1


def test_leave_across_market_is_skipped_and_relation_kept(client):
    """在【带单】tab 移出 AI 分组 -> 跳过，**关系不被删除**。

    两个市场共用同一张关系表，「移出」是按 (group_id, node_id) 删的。
    不做市场校验的话，在带单 tab 移出会连带删掉 AI 市场的关系 ——
    跟单员在 AI tab 还自以为在跟。
    """
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    assert client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    _approve_pending(client, s["host_h"])

    # 在带单 tab 移出 AI 分组
    r = client.post(
        "/api/follow/leave",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed"] == [], "跨市场分组不应被移出"
    assert len(body["skipped"]) == 1
    assert body["skipped"][0]["group_id"] == s["ai_group_id"]
    assert body["skipped"][0]["reason"]

    # 关系仍在（AI tab 仍看得到）
    m = client.get("/api/ai-follow/me", headers=bob_h)
    assert m.json()["following"], "关系不应被跨市场移出删掉"


def test_leave_ai_across_market_is_skipped_and_relation_kept(client):
    """在【AI 交易】tab 移出带单市场分组 -> 跳过，**关系不被删除**。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    sid = _mk_trend_strategy(client, s["host_h"], "host-trend")
    trend_gid = _mk_group(client, s["host_h"], [s["h_primary"]], "host-trend组", strategy_id=sid)

    assert client.post(
        "/api/follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [trend_gid],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    approve_follow_requests(client)

    r = client.post(
        "/api/ai-follow/leave",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [trend_gid],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed"] == [], "跨市场分组不应被移出"
    assert len(body["skipped"]) == 1
    assert body["skipped"][0]["group_id"] == trend_gid

    # 关系仍在（带单 tab 仍看得到）
    m = client.get("/api/follow/me", headers=bob_h)
    gids = [g["group_id"] for f in m.json()["following"] for g in f["groups"]]
    assert trend_gid in gids, "关系不应被跨市场移出删掉"


def test_leave_same_market_still_works(client):
    """同市场移出不受影响（市场校验不能误伤正常移出）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    assert client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    _approve_pending(client, s["host_h"])

    r = client.post(
        "/api/ai-follow/leave",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["removed"]) == 1
    assert body["skipped"] == []
    assert client.get("/api/ai-follow/me", headers=bob_h).json()["following"] == []


# ---------------------------------------------------------------------------
# 近 7 日收益序列（柱状图数据源）
# ---------------------------------------------------------------------------
# 与带单页**同一个** `deal_stats.daily_net_profit`、同一个主节点口径 ——
# 两个市场各算一次必然漂移（「同一节点在带单页与 AI 页收益不同」），
# 所以这里重点卡住两件事：合计与绩效一致、且与带单页口径相同。


def _seed_deal(node_id: str, deal_id: int, *, profit: float, equity: float,
               position_id: int = 1, at: int | None = None,
               entry_type: str = "OUT") -> None:
    """往 mt5_deal 插一笔成交（绩效口径测试用）。

    走 `deal_store.save_deals`（节点上报的同一条路径），而不是直接 ORM：
    免得测试绕过归一化（_normalize）造出线上不可能出现的数据。
    `at` 指定成交时间（Unix 秒），日序列测试要往特定自然日里放成交。

    本文件的 `client` fixture 是**同步** TestClient，主线程此刻没有 event loop，
    所以借 TestClient 自己那个 portal 把协程丢进去跑（同一线程、同一 loop）。
    """
    import time

    from anyio.from_thread import start_blocking_portal

    async def _go():
        from app import deal_store
        await deal_store.save_deals(
            node_id,
            [{
                "deal_id": deal_id,
                "position_id": position_id,
                "symbol": "XAUUSD",
                "entry_type": entry_type,
                "direction": "SELL",
                "volume": 0.1,
                "price": 3300.0,
                "profit": profit,
                "swap": 0.0,
                "commission": 0.0,
                "time": int(at if at is not None else time.time()),
            }],
            account={"balance": equity, "equity": equity},
        )

    with start_blocking_portal() as portal:
        portal.call(_go)


def _day_start_utc8(offset_days: int = 0) -> int:
    """UTC+8 的某个自然日 00:00（Unix 秒）。offset_days=0 表示今天。"""
    import time

    day = 86400
    offset = 8 * 3600
    now = int(time.time())
    today = ((now + offset) // day) * day - offset
    return today - offset_days * day


# ---------------------------------------------------------------------------
# 市场隔离：AI 界面不得混入带单市场（tpl_2 / tpl_3）的分组
# ---------------------------------------------------------------------------
def test_ai_me_marks_group_market(client):
    """`/api/ai-follow/me` 的分组必须带 `market`（前端据此隔离两个市场）。

    口径与带单侧的 `FollowMyGroup.market` 一致：`ai` / `follow` / `unknown`。
    前端不再需要按分组名猜测模版。

    注意：已知模版的带单分组（tpl_2 / tpl_3）在后端就被**整条排除**了
    （`ai_group_ids` 过滤），所以响应里只可能看到 `ai` 与 `unknown`。
    """
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    assert client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    _approve_pending(client, s["host_h"])

    body = client.get("/api/ai-follow/me", headers=bob_h).json()
    markets = {
        g["group_id"]: g.get("market")
        for entry in body["following"] for g in entry["groups"]
    }
    assert markets.get(s["ai_group_id"]) == "ai", "tpl_1 分组必须标 ai"
    # 带单市场分组被后端整条排除，不会出现 market='follow'
    assert all(m != "follow" for m in markets.values()), "带单市场分组不应出现在 AI 界面"


def test_ai_me_excludes_follow_market_groups(client):
    """带单市场（tpl_2 / tpl_3）的分组**不得**出现在 AI 界面里。

    两个市场共用同一张 `group_follower_node` 关系表；「自动自跟单」会把
    本人的非主节点挂到自己的带单分组上 —— 不按市场隔离的话，管理员在
    【AI 交易】的【运行中】里会看到 grid / trend_market / trend_limit 的分组
    （见 issue：管理员【运行中】tab 混入了 tpl_2 / tpl_3 的内容）。
    """
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    trend_sid = _mk_trend_strategy(client, s["host_h"], "host-trend")
    trend_gid = _mk_group(client, s["host_h"], [s["h_primary"]], "host-trend组", strategy_id=trend_sid)

    assert client.post(
        "/api/ai-follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [s["ai_group_id"]],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    _approve_pending(client, s["host_h"])
    assert client.post(
        "/api/follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [trend_gid],
            "node_ids": [s["b_primary"]],
        },
        headers=bob_h,
    ).status_code == 200
    approve_follow_requests(client)

    body = client.get("/api/ai-follow/me", headers=bob_h).json()
    gids = {g["group_id"] for entry in body["following"] for g in entry["groups"]}
    assert s["ai_group_id"] in gids, "AI 分组必须在"
    assert trend_gid not in gids, "带单市场分组不得出现在 AI 界面"
    # 关系仍在（带单 tab 仍看得到，跟单员可自行移出）
    follow_body = client.get("/api/follow/me", headers=bob_h).json()
    follow_gids = {g["group_id"] for f in follow_body["following"] for g in f["groups"]}
    assert trend_gid in follow_gids, "关系不应被市场隔离删掉"


def test_ai_me_market_survives_strategy_cache_miss(client):
    """Redis 策略缓存缺项时，市场判定仍必须正确（回源补齐模版）。

    缓存缺项 -> 模版退化成空串 -> 「模版未知」-> 两个市场都收 ->
    带单分组串进 AI 界面。这条用例锁住回源补齐这条线。
    """
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    trend_sid = _mk_trend_strategy(client, s["host_h"], "host-trend")
    trend_gid = _mk_group(client, s["host_h"], [s["h_primary"]], "host-trend组", strategy_id=trend_sid)

    assert client.post(
        "/api/follow/join",
        json={
            "leader_user_id": s["host"]["id"],
            "group_ids": [trend_gid],
            "node_ids": [s["b_follow"]],
        },
        headers=bob_h,
    ).status_code == 200
    approve_follow_requests(client)

    # 掉缓存：模拟 Redis 策略缓存缺项（重启 / 缓存淘汰）
    from anyio.from_thread import start_blocking_portal

    async def _drop():
        from app.state import state
        await state.store.delete_strategy(trend_sid)

    with start_blocking_portal() as portal:
        portal.call(_drop)

    body = client.get("/api/ai-follow/me", headers=bob_h).json()
    gids = {g["group_id"] for entry in body["following"] for g in entry["groups"]}
    assert trend_gid not in gids, "缓存缺项时带单分组也不得串进 AI 界面"


def test_ai_robot_detail_daily_profit_matches_7d_total(client):
    """7 根柱子的和 === 7d 窗口的 total_profit（口径一致红线）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    # 今天 +90，昨天 -40，前天 +70；副节点 +999 不得混入
    _seed_deal(s["h_primary"], 8101, profit=90.0, equity=20000.0,
               position_id=1, at=_day_start_utc8(0) + 3600)
    _seed_deal(s["h_primary"], 8102, profit=-40.0, equity=20000.0,
               position_id=2, at=_day_start_utc8(1) + 3600)
    _seed_deal(s["h_primary"], 8103, profit=70.0, equity=20000.0,
               position_id=3, at=_day_start_utc8(2) + 3600)
    _seed_deal(s["h_extra"], 8104, profit=999.0, equity=20000.0,
               position_id=4, at=_day_start_utc8(0) + 3600)

    r = client.get(
        f"/api/ai-follow/robots/{s['host']['id']}",
        params={"window": "7d"},
        headers=bob_h,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    daily = data["daily_profit"]

    assert len(daily) == 7, f"必须是 7 个点（没有成交的日子也要占位），实际 {len(daily)}"
    total = sum(p["profit"] for p in daily)
    assert total == pytest.approx(120.0), (
        f"只应含主节点三笔（90 - 40 + 70），副节点不得混入，实际 {total}"
    )
    assert total == pytest.approx(data["robot"]["performance"]["total_profit"]), (
        "柱状图合计必须等于 7d 窗口累计收益"
    )
    assert daily[-1]["profit"] == pytest.approx(90.0)
    assert daily[-2]["profit"] == pytest.approx(-40.0)
    assert daily[-3]["profit"] == pytest.approx(70.0)
    assert [p["profit"] for p in daily[:4]] == [0.0, 0.0, 0.0, 0.0]


def test_ai_robot_detail_daily_profit_excludes_open_entries(client):
    """开仓（IN）不计入日收益 —— 与 deal_stats 的出场类口径一致。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    _seed_deal(s["h_primary"], 8201, profit=77.0, equity=20000.0,
               position_id=1, entry_type="IN")

    r = client.get(
        f"/api/ai-follow/robots/{s['host']['id']}",
        params={"window": "7d"},
        headers=bob_h,
    )
    assert r.status_code == 200, r.text
    daily = r.json()["daily_profit"]
    assert sum(p["profit"] for p in daily) == pytest.approx(0.0), (
        "开仓成交不应计入已实现收益"
    )


def test_ai_robot_detail_daily_profit_without_data_is_placeholder(client):
    """无成交 -> 仍然是 7 个 0 值占位点（前端据此显示空图而不是报错）。"""
    admin_h = _login(client, "admin")
    s = _setup(client, admin_h, caps=[CAP_AI, CAP_LEADER])
    bob_h = _login(client, "bob")

    r = client.get(
        f"/api/ai-follow/robots/{s['host']['id']}",
        params={"window": "7d"},
        headers=bob_h,
    )
    assert r.status_code == 200, r.text
    daily = r.json()["daily_profit"]
    assert len(daily) == 7
    assert all(p["profit"] == 0.0 and p["deals"] == 0 for p in daily)
