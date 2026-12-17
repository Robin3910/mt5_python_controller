"""End-to-end API smoke test: login -> create node -> WS auth -> webhook -> trade_result.

Uses fakeredis (patched into RedisStore.from_url) and a SQLite test DB so it runs
without external services.
"""
import pathlib
import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from app.redis_store import RedisStore

_TEST_DB = pathlib.Path(__file__).resolve().parent / "_test_api.db"


@pytest.fixture
def client(monkeypatch):
    def fake_from_url(cls, url=None):
        return RedisStore(fakeredis.FakeAsyncRedis(decode_responses=True))

    reset_test_db(_TEST_DB)
    monkeypatch.setattr(RedisStore, "from_url", classmethod(fake_from_url))
    from app.main import app

    with TestClient(app) as c:
        yield c
    # 连接池由 app 的 lifespan 在自己的事件循环里释放，这里只清文件
    drop_test_db(_TEST_DB)


from tests.test_helpers import drop_test_db, reset_test_db, seed_default_filters


def _auth(client) -> dict:
    r = client.post("/api/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _node_token(client, headers) -> str:
    """获取全局节点接入令牌（启动期已自动生成）。"""
    r = client.get("/api/config/node-token", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_login_rejects_bad_credentials(client):
    r = client.post("/api/login", json={"username": "admin", "password": "wrong"})
    assert r.status_code == 401


def test_change_password(client):
    h = _auth(client)
    r = client.post(
        "/api/change-password",
        json={"current_password": "admin123", "new_password": "newpass99"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True

    # old password rejected
    r = client.post("/api/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 401

    # new password works
    r = client.post("/api/login", json={"username": "admin", "password": "newpass99"})
    assert r.status_code == 200, r.text


def test_change_password_rejects_wrong_current(client):
    h = _auth(client)
    r = client.post(
        "/api/change-password",
        json={"current_password": "wrong", "new_password": "newpass99"},
        headers=h,
    )
    assert r.status_code == 401


def test_change_password_requires_auth(client):
    r = client.post(
        "/api/change-password",
        json={"current_password": "admin123", "new_password": "newpass99"},
    )
    assert r.status_code == 401


def test_nodes_require_auth(client):
    assert client.get("/api/nodes").status_code == 401


def test_full_flow(client):
    h = _auth(client)
    token = _node_token(client, h)

    # 管理员预先创建节点（也可省略；node_client 首次登录会自动注册）
    r = client.post(
        "/api/nodes",
        json={
            "name": "node-1",
            "mt5_login": 5001,
            "filters": {
                "EURUSD": {
                    "follow_sync": True,
                    "follow_poll": True,
                    "lot_mode": "signal",
                    "poll_order": 0,
                }
            },
        },
        headers=h,
    )
    assert r.status_code == 201, r.text
    node_id = r.json()["node_id"]
    assert "token" not in r.json(), "POST /api/nodes 不应再返回每节点 token"

    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5001}})
        ack = ws.receive_json()
        assert ack["type"] == "auth_ok"
        assert ack["data"]["node_id"] == node_id
        assert "watch_symbols" in ack["data"]
        assert isinstance(ack["data"]["watch_symbols"], list)

        ws.send_json(
            {
                "type": "account",
                "data": {
                    "account": {"login": 5001, "balance": 1000, "equity": 1000},
                    "positions": [],
                    "prices": {"EURUSD": 1.0742},
                },
            }
        )

        ws.send_json({"type": "heartbeat", "data": {}})
        assert ws.receive_json()["type"] == "pong"
        preview = client.get(f"/api/nodes/{node_id}/deletion-preview", headers=h).json()
        assert "缺少 60 秒内的可读账户快照" in preview["blocked"][0]["reasons"]
        ws.send_json({"type": "account", "data": {
            "account": {"login": 5001, "balance": 1000, "equity": 1000},
            "positions": [], "orders": [], "prices": {"EURUSD": 1.0742},
        }})
        ws.send_json({"type": "heartbeat", "data": {}})
        assert ws.receive_json()["type"] == "pong"
        preview = client.get(f"/api/nodes/{node_id}/deletion-preview", headers=h).json()
        assert preview["blocked"] == []

        seed_default_filters(client)
        # 保存 filters 后应向在线节点推送 watch_symbols
        pushed = ws.receive_json()
        assert pushed["type"] == "watch_symbols"
        assert "EURUSD" in pushed["data"]["symbols"]

        # webhook signal -> sync dispatch -> node receives an open command
        r = client.post("/webhook", json={"action": "buy", "symbol": "EURUSD", "volume": 0.1})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "accepted"
        assert body["mode"] == "sync"

        cmd = ws.receive_json()
        assert cmd["cmd"] == "open"
        assert cmd["symbol"] == "EURUSD"
        assert cmd["action"] == "BUY"
        assert cmd["volume"] == 0.1

        # node acks the fill
        ws.send_json(
            {
                "type": "trade_result",
                "data": {"signal_id": cmd["signal_id"], "symbol": "EURUSD", "success": True, "order": 99},
            }
        )

    # node listing reflects the registered node
    r = client.get("/api/nodes", headers=h)
    assert r.status_code == 200
    assert any(n["node_id"] == node_id for n in r.json())


def test_duplicate_node_login_rejected(client):
    h = _auth(client)
    token = _node_token(client, h)
    r = client.post(
        "/api/nodes",
        json={"name": "dup", "mt5_login": 6001},
        headers=h,
    )
    assert r.status_code == 201, r.text

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 6001}})
        assert ws1.receive_json()["type"] == "auth_ok"

        # 同一 MT5 登录号的第二个连接应被拒绝，并带上原因
        with client.websocket_connect("/ws/node") as ws2:
            ws2.send_json({"type": "auth", "data": {"token": token, "mt5_login": 6001}})
            msg = ws2.receive_json()
            assert msg["type"] == "auth_fail"
            assert msg["data"]["reason"] == "already_online"

        # 首个连接仍然在线，可继续正常上报（探活 ping 可能先于 pong 到达，需消费掉）
        ws1.send_json({"type": "heartbeat", "data": {}})
        types = set()
        for _ in range(3):
            types.add(ws1.receive_json()["type"])
            if "pong" in types:
                break
        assert "pong" in types


def test_hello_login_mismatch_disconnects(client):
    """hello 上报的终端账号与节点绑定账号不符时断开连接。"""
    h = _auth(client)
    token = _node_token(client, h)
    r = client.post("/api/nodes", json={"name": "mm", "mt5_login": 6101}, headers=h)
    assert r.status_code == 201, r.text

    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": token, "mt5_login": 6101}})
        assert ws.receive_json()["type"] == "auth_ok"

        ws.send_json({"type": "hello", "data": {"login": 9999, "server": "Demo"}})
        msg = ws.receive_json()
        assert msg["type"] == "auth_fail"
        assert msg["data"]["reason"] == "mt5_login_mismatch"


def test_account_login_mismatch_disconnects(client):
    """账户快照中的 login 与节点绑定不符时断开；空 login / 一致 login 不误杀。"""
    h = _auth(client)
    token = _node_token(client, h)
    r = client.post("/api/nodes", json={"name": "mm2", "mt5_login": 6102}, headers=h)
    assert r.status_code == 201, r.text

    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": token, "mt5_login": 6102}})
        assert ws.receive_json()["type"] == "auth_ok"

        # 空 login：放行
        ws.send_json({"type": "account", "data": {"account": {}, "positions": []}})
        ws.send_json({"type": "heartbeat", "data": {}})
        types = set()
        for _ in range(3):
            types.add(ws.receive_json()["type"])
            if "pong" in types:
                break
        assert "pong" in types

        # 一致 login：放行
        ws.send_json({
            "type": "account",
            "data": {"account": {"login": 6102, "balance": 100}, "positions": []},
        })
        ws.send_json({"type": "heartbeat", "data": {}})
        types = set()
        for _ in range(3):
            types.add(ws.receive_json()["type"])
            if "pong" in types:
                break
        assert "pong" in types

        # 漂移：拒绝
        ws.send_json({
            "type": "account",
            "data": {"account": {"login": 8888, "balance": 100}, "positions": []},
        })
        msg = ws.receive_json()
        assert msg["type"] == "auth_fail"
        assert msg["data"]["reason"] == "mt5_login_mismatch"


def test_account_snapshots_include_strategy_opening_methods(client, monkeypatch):
    from app.connections import manager
    from app.db import SessionLocal
    from app.orm import GroupSignalTask, GroupTaskDispatch
    from app.state import state

    headers = _auth(client)
    token = _node_token(client, headers)
    login = 6103
    r = client.post("/api/nodes", json={"name": "开仓方式节点", "mt5_login": login}, headers=headers)
    assert r.status_code == 201, r.text
    node_id = r.json()["node_id"]
    market = {"template_id": "tpl_2", "rules": [{"type": 3, "status": 1}]}
    limit = {"template_id": "tpl_2", "rules": [{"type": 3, "status": 1, "entry_mode": "limit"}]}
    grid = {"template_id": "tpl_3"}
    snapshots = [
        (node_id, 801, market), (node_id, 802, market), (node_id, 802, limit),
        (node_id, 803, grid), (node_id, 804, {"template_id": "tpl_1"}), ("nd_other", 802, grid),
    ]

    async def seed_tasks():
        async with SessionLocal() as s:
            tasks = [
                GroupSignalTask(signal_id=f"sig_{i}", group_id=f"grp_{i}", strategy_snapshot_json=snapshot)
                for i, (_, _, snapshot) in enumerate(snapshots)
            ]
            s.add_all(tasks)
            await s.flush()
            s.add_all([
                GroupTaskDispatch(
                    task_id=task.task_id, signal_id=task.signal_id, group_id=task.group_id,
                    node_id=owner_node, magic=magic, status="done",
                )
                for task, (owner_node, magic, _) in zip(tasks, snapshots)
            ])
            await s.commit()

    client.portal.call(seed_tasks)
    positions = [
        {"magic": magic, "ticket": i, "symbol": "XAUUSD", "volume": 0.1}
        for i, magic in enumerate([801, 802, 803, 804, 899, 0], start=1)
    ]
    orders = [{"magic": 802, "ticket": 100, "symbol": "XAUUSD", "volume": 0.2}]
    broadcasts = []

    async def capture(message):
        if message["type"] == "account":
            broadcasts.append(message["data"])

    monkeypatch.setattr(manager, "broadcast_admin", capture)
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": token, "mt5_login": login}})
        assert ws.receive_json()["type"] == "auth_ok"
        ws.send_json({"type": "account", "data": {
            "account": {"login": login}, "positions": positions, "orders": orders, "books_ok": True,
        }})
        ws.send_json({"type": "heartbeat", "data": {}})
        for _ in range(3):
            if ws.receive_json()["type"] == "pong":
                break
        else:
            pytest.fail("node did not acknowledge the heartbeat")

    assert len(broadcasts) == 1
    client.portal.call(state.store.save_account, node_id, {"positions": positions, "orders": orders})
    r = client.get(f"/api/nodes/{node_id}/account", headers=headers)
    assert r.status_code == 200, r.text

    for snapshot in [broadcasts[0], r.json()]:
        assert {row["magic"]: row.get("opening_method") for row in snapshot["positions"]} == {
            801: "trend_market", 802: "trend_limit", 803: "grid", 804: "ai", 899: None, 0: None,
        }
        assert snapshot["positions"][3]["ai_template"] == "tpl_1"
        assert snapshot["orders"][0]["opening_method"] == "trend_limit"


def test_invalid_global_token_rejected(client):
    """非法全局令牌：直接拒绝，不暴露节点是否存在。"""
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": "wrong-token", "mt5_login": 7001}})
        msg = ws.receive_json()
        assert msg["type"] == "auth_fail"
        assert msg["data"]["reason"] == "invalid_token"


def test_missing_mt5_login_rejected(client):
    h = _auth(client)
    token = _node_token(client, h)
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": token}})  # 缺 mt5_login
        msg = ws.receive_json()
        assert msg["type"] == "auth_fail"
        assert msg["data"]["reason"] == "missing_mt5_login"


from app.node_service import default_node_filters_from_global


def test_default_node_filters_from_global():
    cfg = default_node_filters_from_global(
        {
            "EURUSD": {"enabled": True},
            "xauusd.m": {"enabled": True},
            "bad": "not-a-dict",
        }
    )
    assert set(cfg.keys()) == {"EURUSD", "XAUUSD.M"}
    assert cfg["EURUSD"] == {
        "follow_sync": True,
        "follow_poll": True,
        "lot_mode": "fixed",
        "lot": 0.01,
        "poll_order": 0,
    }
    assert default_node_filters_from_global({}) == {}


def test_create_node_default_name_uses_seq_and_mt5_login(client):
    """名称留空时按「序号-mt5_login」生成，序号从 1 起随节点位置递增。"""
    h = _auth(client)

    r1 = client.post("/api/nodes", json={"mt5_login": 8101}, headers=h)
    assert r1.status_code == 201, r1.text
    assert r1.json()["name"] == "1-8101"

    r2 = client.post("/api/nodes", json={"name": "  ", "mt5_login": 8102}, headers=h)
    assert r2.status_code == 201, r2.text
    assert r2.json()["name"] == "2-8102"

    r3 = client.post(
        "/api/nodes", json={"name": "custom", "mt5_login": 8103}, headers=h,
    )
    assert r3.status_code == 201, r3.text
    assert r3.json()["name"] == "custom"

    r4 = client.post("/api/nodes", json={"mt5_login": 8104}, headers=h)
    assert r4.status_code == 201, r4.text
    assert r4.json()["name"] == "4-8104"


def test_auto_register_on_first_login(client):
    """node_client 用未注册的 mt5_login 登录时，后端按默认配置自动入库（默认禁用）。"""
    h = seed_default_filters(client)
    token = _node_token(client, h)

    # 库中不存在该 mt5_login
    nodes_before = client.get("/api/nodes", headers=h).json()
    assert not any(n["mt5_login"] == 8001 for n in nodes_before)

    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": token, "mt5_login": 8001}})
        ack = ws.receive_json()
        # 自动注册默认 enabled=false，入库后本轮鉴权仍拒绝接入
        assert ack["type"] == "auth_fail"
        assert ack["data"]["reason"] == "disabled"

    # 自动注册的节点应使用默认配置，并按中控台已有品种生成按币种配置
    r = client.get("/api/nodes", headers=h)
    created = next(n for n in r.json() if n["mt5_login"] == 8001)
    assert created["name"] == f"{len(nodes_before) + 1}-8001"
    assert created["enabled"] is False
    filters = created.get("filters") or {}
    assert set(filters.keys()) == {"EURUSD", "XAUUSD", "GBPUSD"}
    for sym in filters.values():
        assert sym["follow_sync"] is True
        assert sym["follow_poll"] is True
        assert sym["lot_mode"] == "fixed"
        assert sym["lot"] == 0.01
        assert sym["poll_order"] == 0


def test_create_node_duplicate_mt5_login_returns_409(client):
    h = _auth(client)
    r1 = client.post(
        "/api/nodes",
        json={"name": "first", "mt5_login": 9001},
        headers=h,
    )
    assert r1.status_code == 201

    r2 = client.post(
        "/api/nodes",
        json={"name": "dup", "mt5_login": 9001},
        headers=h,
    )
    assert r2.status_code == 409
    assert "9001" in r2.json()["detail"]


def test_list_nodes_search_by_name_and_mt5_login(client):
    h = _auth(client)
    client.post("/api/nodes", json={"name": "Alpha VPS", "mt5_login": 60108484}, headers=h)
    client.post("/api/nodes", json={"name": "Beta Server", "mt5_login": 70001234}, headers=h)

    by_name = client.get("/api/nodes", params={"q": "alpha"}, headers=h)
    assert by_name.status_code == 200
    assert len(by_name.json()) == 1
    assert by_name.json()[0]["name"] == "Alpha VPS"

    by_login = client.get("/api/nodes", params={"q": "1234"}, headers=h)
    assert by_login.status_code == 200
    assert len(by_login.json()) == 1
    assert by_login.json()[0]["mt5_login"] == 70001234

    empty = client.get("/api/nodes", params={"q": "missing-node"}, headers=h)
    assert empty.status_code == 200
    assert empty.json() == []


def test_list_nodes_survives_redis_account_failure(client, monkeypatch):
    """单个节点取账户快照失败（Redis 连接池打满）时，列表不能整个 500。

    生产事故：`GET /api/nodes` 偶发 500，堆栈是
    `redis.exceptions.MaxConnectionsError: Too many connections`
    抛在 `nodes.py` 的 `asyncio.gather(store.get_account(...))` 上。
    这里复现「部分节点取账户失败」，断言接口仍返回 200 且节点不丢失。
    """
    h = _auth(client)
    client.post("/api/nodes", json={"name": "Alpha VPS", "mt5_login": 60108484}, headers=h)
    client.post("/api/nodes", json={"name": "Beta Server", "mt5_login": 70001234}, headers=h)

    original_get_account = RedisStore.get_account
    calls = {"n": 0}

    async def flaky_get_account(self, node_id):
        calls["n"] += 1
        # 第一个节点取账户时抛连接池耗尽异常，模拟生产事故
        if calls["n"] == 1:
            raise redis.exceptions.MaxConnectionsError("Too many connections")
        return await original_get_account(self, node_id)

    monkeypatch.setattr(RedisStore, "get_account", flaky_get_account)

    r = client.get("/api/nodes", headers=h)
    assert r.status_code == 200, r.text
    names = {n["name"] for n in r.json()}
    assert names == {"Alpha VPS", "Beta Server"}
    # 账户快照取不到的节点降级为空：mt5_server 无来源、last_seen 为空
    assert all(n.get("mt5_login") for n in r.json())


def test_redis_pool_size_is_configurable():
    """连接池上限必须显式放大：redis-py 默认 100，单进程并发一高就会打满。"""
    from app.settings import settings

    assert settings.redis_max_connections >= 200
    # Redis 服务端 maxclients 远大于客户端池上限，瓶颈在客户端侧
    assert settings.redis_max_connections > 100

def test_create_node_global_lot_requires_console_lot_enabled(client):
    h = _auth(client)
    client.put(
        "/api/config/filters",
        json={
            "EURUSD": {
                "enabled": True,
                "allow_buy": True,
                "allow_sell": True,
                "dispatch_mode": "sync",
                "position_scope": "symbol",
                "default_action": "pass",
                "lot_enabled": False,
                "lot": 0.01,
                "intervals": [],
            }
        },
        headers=h,
    )
    r = client.post(
        "/api/nodes",
        json={
            "name": "bad-lot",
            "mt5_login": 91001,
            "filters": {"EURUSD": {"lot_mode": "global", "follow_sync": True, "follow_poll": True}},
        },
        headers=h,
    )
    assert r.status_code == 400
    assert "未启用全局手数" in r.json()["detail"]


def test_disable_console_global_lot_blocked_when_node_follows(client):
    """中控台关闭全局手数时，若有节点仍跟随中控台则拒收。"""
    h = _auth(client)
    # 先启用全局手数，再创建跟随节点
    client.put(
        "/api/config/filters",
        json={
            "EURUSD": {
                "enabled": True,
                "allow_buy": True,
                "allow_sell": True,
                "dispatch_mode": "sync",
                "position_scope": "symbol",
                "default_action": "pass",
                "lot_enabled": True,
                "lot": 0.01,
                "intervals": [],
            }
        },
        headers=h,
    )
    created = client.post(
        "/api/nodes",
        json={
            "name": "follow-lot",
            "mt5_login": 91002,
            "filters": {"EURUSD": {"lot_mode": "global", "follow_sync": True, "follow_poll": True}},
        },
        headers=h,
    )
    assert created.status_code in (200, 201), created.text

    # 尝试关闭全局手数 → 应被拒
    r = client.put(
        "/api/config/filters",
        json={
            "EURUSD": {
                "enabled": True,
                "allow_buy": True,
                "allow_sell": True,
                "dispatch_mode": "sync",
                "position_scope": "symbol",
                "default_action": "pass",
                "lot_enabled": False,
                "lot": 0.01,
                "intervals": [],
            }
        },
        headers=h,
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "跟随中控台" in detail
    assert "无法关闭全局手数" in detail
    assert "follow-lot" in detail


# =====================================================================
# 中控台 AI 开仓准入（tpl_1）配置校验
# =====================================================================
def _symbol_filter(**extra) -> dict:
    base = {
        "enabled": True,
        "allow_buy": True,
        "allow_sell": True,
        "dispatch_mode": "sync",
        "position_scope": "symbol",
        "default_action": "pass",
        "lot_enabled": False,
        "lot": 0.01,
        "intervals": [],
    }
    base.update(extra)
    return base


def test_save_ai_entry_config_roundtrip(client):
    """含 ai_entry 的 filters 保存后能原样读回（不被归一化吞掉）。"""
    h = _auth(client)
    payload = {
        "XAUUSD": _symbol_filter(
            ai_entry={
                "enabled": True,
                "allow_buy": True,
                "allow_sell": False,
                "default_action": "block",
                "intervals": [{"low": 4000, "high": 4200, "allow": ["BUY"]}],
            }
        )
    }
    r = client.put("/api/config/filters", json=payload, headers=h)
    assert r.status_code == 200, r.text

    got = client.get("/api/config/filters", headers=h).json()
    ai = got["XAUUSD"]["ai_entry"]
    assert ai["enabled"] is True
    assert ai["allow_buy"] is True
    assert ai["allow_sell"] is False
    assert ai["default_action"] == "block"
    assert ai["intervals"] == [{"low": 4000, "high": 4200, "allow": ["BUY"]}]


def test_save_filters_accepts_missing_ai_entry(client):
    """存量配置（无 ai_entry）照常保存，不报错。"""
    h = _auth(client)
    r = client.put("/api/config/filters", json={"XAUUSD": _symbol_filter()}, headers=h)
    assert r.status_code == 200, r.text


def test_save_filters_rejects_ai_entry_bad_interval(client):
    h = _auth(client)
    r = client.put(
        "/api/config/filters",
        json={"XAUUSD": _symbol_filter(ai_entry={
            "enabled": True,
            "intervals": [{"low": 4200, "high": 4000, "allow": ["BUY"]}],
        })},
        headers=h,
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "XAUUSD" in detail
    assert "下限必须小于上限" in detail


def test_save_filters_rejects_ai_entry_empty_allow(client):
    h = _auth(client)
    r = client.put(
        "/api/config/filters",
        json={"XAUUSD": _symbol_filter(ai_entry={
            "enabled": True,
            "intervals": [{"low": 4000, "high": 4200, "allow": []}],
        })},
        headers=h,
    )
    assert r.status_code == 400
    assert "至少勾选一个允许方向" in r.json()["detail"]


def test_save_filters_rejects_ai_entry_bad_default_action(client):
    h = _auth(client)
    r = client.put(
        "/api/config/filters",
        json={"XAUUSD": _symbol_filter(ai_entry={
            "enabled": True, "default_action": "nope", "intervals": [],
        })},
        headers=h,
    )
    assert r.status_code == 400
    assert "默认动作非法" in r.json()["detail"]


def test_webhook_auth_requires_admin(client):
    assert client.get("/api/config/webhook-auth").status_code == 401


def test_webhook_auth_returns_env_token(client, monkeypatch):
    from app.settings import settings

    monkeypatch.setattr(settings, "enable_auth", True)
    monkeypatch.setattr(settings, "auth_token", "wh_secret")
    h = _auth(client)
    r = client.get("/api/config/webhook-auth", headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"enabled": True, "token": "wh_secret"}


def test_webhook_auth_switch_overrides_env(client, monkeypatch):
    """配置页关闭后，即使 ENABLE_AUTH 为真，/webhook 也不再校验 token。"""
    from app.settings import settings

    monkeypatch.setattr(settings, "enable_auth", True)
    monkeypatch.setattr(settings, "auth_token", "wh_secret")
    h = _auth(client)

    off = client.put("/api/config/webhook-auth", json={"enabled": False}, headers=h)
    assert off.status_code == 200, off.text
    assert off.json()["enabled"] is False
    opened = client.post("/webhook", json={"action": "buy", "symbol": "EURUSD"})
    assert opened.status_code == 200, opened.text

    on = client.put("/api/config/webhook-auth", json={"enabled": True}, headers=h)
    assert on.status_code == 200, on.text
    assert on.json()["enabled"] is True
    denied = client.post("/webhook", json={"action": "buy", "symbol": "EURUSD"})
    assert denied.status_code == 401
    assert denied.json()["detail"] == "invalid token"

    again = client.get("/api/config/webhook-auth", headers=h)
    assert again.json()["enabled"] is True


def test_consume_price_level_requires_admin(client):
    assert client.get("/api/config/consume-price-level").status_code == 401


def test_consume_price_level_defaults_to_env(client, monkeypatch):
    """未保存过时用 CONSUME_PRICE_LEVEL_ENABLED 作为默认值。"""
    from app.settings import settings

    monkeypatch.setattr(settings, "consume_price_level_enabled", False)
    h = _auth(client)
    r = client.get("/api/config/consume-price-level", headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"enabled": False}


def test_consume_price_level_switch_overrides_env(client, monkeypatch):
    """配置页保存后以数据库为准，覆盖环境变量的默认值。"""
    from app.settings import settings

    monkeypatch.setattr(settings, "consume_price_level_enabled", True)
    h = _auth(client)

    off = client.put("/api/config/consume-price-level", json={"enabled": False}, headers=h)
    assert off.status_code == 200, off.text
    assert off.json()["enabled"] is False

    again = client.get("/api/config/consume-price-level", headers=h)
    assert again.json()["enabled"] is False

    on = client.put("/api/config/consume-price-level", json={"enabled": True}, headers=h)
    assert on.status_code == 200, on.text
    assert on.json()["enabled"] is True


def test_node_token_rotate(client):
    """重置令牌后，旧令牌应失效，新令牌可用。"""
    h = _auth(client)
    old_token = _node_token(client, h)

    r = client.post("/api/config/node-token/rotate", headers=h)
    assert r.status_code == 200, r.text
    new_token = r.json()["token"]
    assert new_token != old_token

    # 旧令牌已失效
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": old_token, "mt5_login": 10001}})
        assert ws.receive_json()["data"]["reason"] == "invalid_token"

    # 新令牌可通过鉴权并触发自动注册（默认禁用，故本轮仍为 auth_fail/disabled）
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": new_token, "mt5_login": 10001}})
        ack = ws.receive_json()
        assert ack["type"] == "auth_fail"
        assert ack["data"]["reason"] == "disabled"
    nodes = client.get("/api/nodes", headers=h).json()
    assert any(n["mt5_login"] == 10001 and n["enabled"] is False for n in nodes)


def test_webhook_duplicate_suppressed(client):
    seed_default_filters(client)
    _auth(client)
    p = {"action": "sell", "symbol": "XAUUSD", "volume": 0.1}
    r1 = client.post("/webhook", json=p)
    assert r1.json()["status"] == "accepted"
    r2 = client.post("/webhook", json=p)
    assert r2.json()["status"] == "duplicate"


def test_webhook_rejects_unparseable(client):
    r = client.post("/webhook", json={"foo": "bar"})
    assert r.status_code == 400


def test_list_signal_events(client):
    h = seed_default_filters(client)
    payload = {"action": "buy", "symbol": "EURUSD", "volume": 0.1, "sl": 1.05}
    wh = client.post("/webhook", json=payload)
    assert wh.status_code == 200, wh.text

    r = client.get("/api/events/signals", headers=h, params={"page": 1, "page_size": 10})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] >= 1
    latest = body["items"][0]
    assert latest["symbol"] == "EURUSD"
    assert latest["action"] == "BUY"
    assert latest["parsed_ok"] is True
    assert '"action"' in (latest.get("raw_payload") or "")
    assert "buy" in (latest.get("raw_payload") or "").lower()


def test_2fa_login_flow(client):
    h = _auth(client)

    setup = client.post("/api/2fa/setup", headers=h)
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]

    import pyotp

    code = pyotp.TOTP(secret).now()
    confirm = client.post("/api/2fa/confirm", json={"totp_code": code}, headers=h)
    assert confirm.status_code == 200, confirm.text

    r1 = client.post("/api/login", json={"username": "admin", "password": "admin123"})
    assert r1.status_code == 200, r1.text
    body = r1.json()
    assert body["requires_2fa"] is True
    login_token = body["login_token"]

    code2 = pyotp.TOTP(secret).now()
    r2 = client.post("/api/login/2fa", json={"login_token": login_token, "totp_code": code2})
    assert r2.status_code == 200, r2.text
    assert r2.json()["token"]

    disable = client.post(
        "/api/2fa/disable",
        json={"password": "admin123", "totp_code": pyotp.TOTP(secret).now()},
        headers=h,
    )
    assert disable.status_code == 200, disable.text


def test_set_primary_node_single_owner(client):
    """同一所有者名下：设置主节点、换主节点、取消主节点。"""
    h = _auth(client)

    # 建两个节点，都归管理员名下（owner_user_id 为空）
    r1 = client.post("/api/nodes", json={"name": "p-1", "mt5_login": 71001}, headers=h)
    assert r1.status_code == 201, r1.text
    n1 = r1.json()["node_id"]
    r2 = client.post("/api/nodes", json={"name": "p-2", "mt5_login": 71002}, headers=h)
    assert r2.status_code == 201, r2.text
    n2 = r2.json()["node_id"]

    # 初始都不是主节点
    listing = client.get("/api/nodes", headers=h).json()
    by_id = {n["node_id"]: n for n in listing}
    assert by_id[n1]["is_primary"] is False
    assert by_id[n2]["is_primary"] is False

    # 设 n1 为主节点
    set1 = client.post(f"/api/nodes/{n1}/primary", json={"is_primary": True}, headers=h)
    assert set1.status_code == 200, set1.text
    assert set1.json()["is_primary"] is True

    listing = client.get("/api/nodes", headers=h).json()
    by_id = {n["node_id"]: n for n in listing}
    assert by_id[n1]["is_primary"] is True
    assert by_id[n2]["is_primary"] is False

    # 把主节点切到 n2：n1 的标记自动清掉，n2 变成主节点
    set2 = client.post(f"/api/nodes/{n2}/primary", json={"is_primary": True}, headers=h)
    assert set2.status_code == 200, set2.text
    assert set2.json()["is_primary"] is True

    listing = client.get("/api/nodes", headers=h).json()
    by_id = {n["node_id"]: n for n in listing}
    assert by_id[n1]["is_primary"] is False
    assert by_id[n2]["is_primary"] is True

    # 取消 n2 的主节点标记
    off = client.post(f"/api/nodes/{n2}/primary", json={"is_primary": False}, headers=h)
    assert off.status_code == 200, off.text
    assert off.json()["is_primary"] is False
    listing = client.get("/api/nodes", headers=h).json()
    by_id = {n["node_id"]: n for n in listing}
    assert by_id[n1]["is_primary"] is False
    assert by_id[n2]["is_primary"] is False


def test_set_primary_node_requires_auth(client):
    """设置主节点需要登录；不存在的节点返回 404。"""
    _h = client.post("/api/login", json={"username": "admin", "password": "admin123"}).json()["token"]
    h = {"Authorization": f"Bearer {_h}"}
    r1 = client.post("/api/nodes", json={"name": "anon", "mt5_login": 72001}, headers=h)
    assert r1.status_code == 201, r1.text
    nid = r1.json()["node_id"]
    unauth = client.post(f"/api/nodes/{nid}/primary", json={"is_primary": True})
    assert unauth.status_code == 401
    nf = client.post("/api/nodes/not-exist/primary", json={"is_primary": True}, headers=h)
    assert nf.status_code == 404


def test_set_primary_node_audit(client):
    """设置主节点会写审计记录，且同 owner 转移时自动清掉旧主节点标记。"""
    h = _auth(client)
    r1 = client.post("/api/nodes", json={"name": "aud-1", "mt5_login": 73001}, headers=h)
    nid = r1.json()["node_id"]
    set_p = client.post(f"/api/nodes/{nid}/primary", json={"is_primary": True}, headers=h)
    assert set_p.status_code == 200, set_p.text

    # 取最近的审计记录，看是否含 set_primary_node
    audits = client.get(
        "/api/audits", headers=h, params={"page": 1, "page_size": 20, "category": "node"},
    )
    assert audits.status_code == 200, audits.text
    actions = [a["action"] for a in audits.json()["items"]]
    assert any(a.endswith("set_primary_node") for a in actions), audits.text


def test_assign_node_promotes_primary_for_first_node(client):
    """管理员把节点分配给某用户时，若该用户此前名下没有任何主节点，
    则这个新分配的节点自动升级为主节点；不会顶替已存在的主节点。"""
    h = _auth(client)

    # 建两个节点，初始都归管理员名下（owner_user_id 为空）
    r1 = client.post("/api/nodes", json={"name": "auto-1", "mt5_login": 73001}, headers=h)
    assert r1.status_code == 201, r1.text
    n1 = r1.json()["node_id"]
    r2 = client.post("/api/nodes", json={"name": "auto-2", "mt5_login": 73002}, headers=h)
    assert r2.status_code == 201, r2.text
    n2 = r2.json()["node_id"]

    # 准备一个普通用户
    ru = client.post(
        "/api/users",
        json={"username": "auto_user", "password": "p@ssw0rd-1"},
        headers=h,
    )
    assert ru.status_code == 201, ru.text
    uid = ru.json()["id"]

    # 场景 1：把第一个节点分配给用户 → 用户原本无主节点 → 自动升级为主
    a1 = client.put(
        f"/api/users/{uid}/nodes", json={"node_ids": [n1], "confirm": True}, headers=h,
    )
    assert a1.status_code == 200, a1.text
    listing = {n["node_id"]: n for n in client.get("/api/nodes", headers=h).json()}
    assert listing[n1]["is_primary"] is True, "首节点分配时应自动升级为主"
    assert listing[n1]["owner_user_id"] == uid

    # 场景 2：再分配第二个节点给同一用户 → 已存在主节点 → 新节点不应抢占
    a2 = client.put(
        f"/api/users/{uid}/nodes", json={"node_ids": [n1, n2], "confirm": True}, headers=h,
    )
    assert a2.status_code == 200, a2.text
    listing = {n["node_id"]: n for n in client.get("/api/nodes", headers=h).json()}
    assert listing[n1]["is_primary"] is True, "原主节点保持不变"
    assert listing[n2]["is_primary"] is False, "新节点不应顶替原主节点"

    # 场景 3：把第二个节点从该用户收回（回到管理员名下）→ 不应被升为主
    a3 = client.put(
        f"/api/users/{uid}/nodes", json={"node_ids": [n1], "confirm": True}, headers=h,
    )
    assert a3.status_code == 200, a3.text
    listing = {n["node_id"]: n for n in client.get("/api/nodes", headers=h).json()}
    assert listing[n2]["is_primary"] is False, "回收回管理员名下不应升主"
    assert listing[n2]["owner_user_id"] == client.get("/api/me", headers=h).json()["user_id"]


def test_symbol_groups_config_roundtrip(client):
    h = _auth(client)
    r = client.get("/api/config/symbol-groups", headers=h)
    assert r.status_code == 200, r.text

    payload = {"groups": [{"canonical": "BTCUSD", "aliases": ["BTCUST"]}]}
    r = client.put("/api/config/symbol-groups", json=payload, headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == payload
    assert client.get("/api/config/symbol-groups", headers=h).json() == payload

    # 同一代码不能同时属于两个别名组。
    bad = {"groups": [
        {"canonical": "BTCUSD", "aliases": ["BTCUST"]},
        {"canonical": "BTCUSDT", "aliases": ["BTCUST"]},
    ]}
    r = client.put("/api/config/symbol-groups", json=bad, headers=h)
    assert r.status_code == 400

    from app import symbol_aliases
    symbol_aliases.configure([])
