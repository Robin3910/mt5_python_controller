"""分组管理 API 与 strategy 信号端到端用例（fakeredis + SQLite，无需外部服务）。

覆盖三块：
1) /api/groups 的鉴权与 CRUD（含名称唯一、分发模式校验、成员校验、级联清理）；
2) /webhook 的 model 字段路由（缺省/normal 走原有按币种链路，strategy 走分组链路）；
3) strategy 信号端到端：分组下发 -> 节点收到带任务号魔术号的命令 -> 回报 ->
   /api/groups/{id}/signals 能看到主任务与各节点处理过程。
"""
import pathlib
import time

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.redis_store import RedisStore

_TEST_DB = pathlib.Path(__file__).resolve().parent / "_test_api.db"
@pytest.fixture
def client(monkeypatch):
    """每个用例一个全新 app + 全新 fakeredis（与 test_api.py 保持同一套引导方式）。"""
    def fake_from_url(cls, url=None):
        return RedisStore(fakeredis.FakeAsyncRedis(decode_responses=True))

    reset_test_db(_TEST_DB)
    monkeypatch.setattr(RedisStore, "from_url", classmethod(fake_from_url))
    from app.main import app

    with TestClient(app) as c:
        yield c
    # 连接池由 app 的 lifespan 在自己的事件循环里释放，这里只清文件
    drop_test_db(_TEST_DB)


from tests.test_helpers import (
    auth_headers,
    drop_test_db,
    reset_test_db,
    seed_default_filters,
)
def _node_token(client, headers) -> str:
    r = client.get("/api/config/node-token", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _mk_node(client, headers, mt5_login: int, name: str | None = None) -> str:
    r = client.post(
        "/api/nodes", json={"name": name or f"node-{mt5_login}", "mt5_login": mt5_login},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()["node_id"]


def _wait_task_status(client, headers, group_id: str, expected: str, tries: int = 100) -> dict:
    """节点回报是异步落库，轮询等待主任务状态收口后再断言。"""
    page = {}
    for _ in range(tries):
        page = client.get(f"/api/groups/{group_id}/signals", headers=headers).json()
        if page["items"] and page["items"][0]["status"] == expected:
            return page
        time.sleep(0.02)
    return page


def _wait_dispatches_status(
    client, headers, group_id: str, allowed: set[str], tries: int = 150,
) -> dict:
    """等到最新主任务的全部子任务都进入 allowed 状态（主任务 running 时可能仍有 sent）。"""
    page = {}
    for _ in range(tries):
        page = client.get(f"/api/groups/{group_id}/signals", headers=headers).json()
        items = page.get("items") or []
        if items:
            ds = items[0].get("dispatches") or []
            if ds and all(d.get("status") in allowed for d in ds):
                return page
        time.sleep(0.02)
    return page


def _wait_dispatch_event(client, headers, group_id: str, dispatch_id: int,
                         event_type: str, tries: int = 100) -> dict | None:
    """节点上报是异步落库，轮询等待目标事件出现后再断言。"""
    url = f"/api/groups/{group_id}/dispatches/{dispatch_id}/events"
    for _ in range(tries):
        for event in client.get(url, headers=headers).json():
            if event["event_type"] == event_type:
                return event
        time.sleep(0.02)
    return None


def _mk_group(client, headers, *, symbol="XAUUSD", **body) -> dict:
    """建分组；默认自动绑定一条同品种策略（strategy 信号只进已绑策略的分组）。

    显式传 strategy_id=None 表示不绑定。
    """
    payload = {"name": "组一", "enabled": True, "dispatch_mode": "sync", "node_ids": []}
    payload.update(body)
    if "strategy_id" not in payload:
        sty = _mk_strategy(
            client, headers, name=f"策略-{payload['name']}", symbol=symbol,
        )
        payload["strategy_id"] = sty["strategy_id"]
    r = client.post("/api/groups", json=payload, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


# =====================================================================
# 1. 鉴权
# =====================================================================
def test_group_endpoints_require_auth(client):
    assert client.get("/api/groups").status_code == 401
    assert client.post("/api/groups", json={"name": "x"}).status_code == 401
    assert client.patch("/api/groups/grp_x", json={"name": "y"}).status_code == 401
    assert client.delete("/api/groups/grp_x").status_code == 401
    assert client.get("/api/groups/grp_x/signals").status_code == 401
    assert client.get("/api/groups/grp_x/limit-watch-logs").status_code == 401
    assert client.get("/api/groups/grp_x/dispatches/1/events").status_code == 401
    assert client.post("/api/groups/grp_x/close").status_code == 401


# =====================================================================
# 2. 新建分组
# =====================================================================
def test_create_group_response_shape(client):
    h = auth_headers(client)
    node_id = _mk_node(client, h, 5101, "节点A")

    g = _mk_group(client, h, name="黄金策略组", dispatch_mode="poll",
                  remark="测试组", node_ids=[node_id], strategy_id=None)

    assert g["group_id"].startswith("grp_")
    assert g["name"] == "黄金策略组"
    assert g["enabled"] is True
    assert g["dispatch_mode"] == "poll"
    assert g["signal_concurrent_enabled"] is False  # 信号并发默认关闭
    assert g["trend_risk_enabled"] is False  # 趋势风控默认关闭
    assert g["limit_watch_enabled"] is False  # 限价监听默认关闭
    assert g["limit_watch_keyword"] == "limit"
    assert g["remark"] == "测试组"
    assert g["node_count"] == 1
    assert g["online_node_count"] == 0     # 节点尚未建立 WS 连接
    assert g["signal_count"] == 0
    assert g["active_task_count"] == 0
    assert g["nodes"][0]["node_id"] == node_id
    assert g["nodes"][0]["name"] == "节点A"
    assert g["nodes"][0]["mt5_login"] == 5101
    assert g["nodes"][0]["status"] == "offline"
    assert g["nodes"][0]["sort_order"] == 0
    assert g["nodes"][0]["limit_watch_report"] is False  # 成员上报默认关闭
    assert g.get("strategy_id") in (None, "")
    assert g.get("strategy_name") in (None, "")


def _mk_strategy(client, headers, name: str = "测试策略", symbol: str = "XAUUSD") -> dict:
    from app.strategy_templates import TEMPLATE_1_ID
    r = client.post(
        "/api/strategies",
        json={"template_id": TEMPLATE_1_ID, "name": name, "symbol": symbol},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_create_group_with_strategy_binding(client):
    h = auth_headers(client)
    sty = _mk_strategy(client, h, name="黄金逆势")
    g = _mk_group(client, h, name="绑定策略组", strategy_id=sty["strategy_id"])
    assert g["strategy_id"] == sty["strategy_id"]
    assert g["strategy_name"] == "黄金逆势"


def test_create_group_unknown_strategy_returns_400(client):
    h = auth_headers(client)
    r = client.post(
        "/api/groups",
        json={"name": "坏策略组", "strategy_id": "sty_not_exist"},
        headers=h,
    )
    assert r.status_code == 400
    assert "策略不存在" in r.json()["detail"]


def test_strategy_one_to_one_binding(client):
    """同一策略不可绑定到两个分组。"""
    h = auth_headers(client)
    sty = _mk_strategy(client, h, name="独占策略")
    _mk_group(client, h, name="组A", strategy_id=sty["strategy_id"])
    r = client.post(
        "/api/groups",
        json={"name": "组B", "strategy_id": sty["strategy_id"]},
        headers=h,
    )
    assert r.status_code == 400
    assert "一对一" in r.json()["detail"]


def test_update_group_strategy_bind_and_unbind(client):
    h = auth_headers(client)
    sty = _mk_strategy(client, h, name="可换绑策略")
    g = _mk_group(client, h, name="换绑组")
    gid = g["group_id"]

    bound = client.patch(
        f"/api/groups/{gid}", json={"strategy_id": sty["strategy_id"]}, headers=h,
    )
    assert bound.status_code == 200, bound.text
    assert bound.json()["strategy_id"] == sty["strategy_id"]
    assert bound.json()["strategy_name"] == "可换绑策略"

    # 局部更新其它字段时，不应清掉策略绑定
    keep = client.patch(f"/api/groups/{gid}", json={"remark": "仍绑定"}, headers=h)
    assert keep.status_code == 200
    assert keep.json()["strategy_id"] == sty["strategy_id"]
    assert keep.json()["remark"] == "仍绑定"

    unbound = client.patch(f"/api/groups/{gid}", json={"strategy_id": None}, headers=h)
    assert unbound.status_code == 200, unbound.text
    assert unbound.json()["strategy_id"] in (None, "")


def test_delete_strategy_clears_group_binding(client):
    h = auth_headers(client)
    sty = _mk_strategy(client, h, name="将被删除")
    g = _mk_group(client, h, name="跟随解绑组", strategy_id=sty["strategy_id"])
    assert g["strategy_id"] == sty["strategy_id"]

    deleted = client.delete(f"/api/strategies/{sty['strategy_id']}", headers=h)
    assert deleted.status_code == 200, deleted.text

    refreshed = client.get(f"/api/groups/{g['group_id']}", headers=h)
    assert refreshed.status_code == 200
    assert refreshed.json()["strategy_id"] in (None, "")
def test_create_group_defaults_to_sync(client):
    h = auth_headers(client)
    g = _mk_group(client, h, name="默认模式组")
    assert g["dispatch_mode"] == "sync"
    assert g["node_count"] == 0


def test_create_group_duplicate_name_returns_409(client):
    h = auth_headers(client)
    _mk_group(client, h, name="重名组")
    r = client.post("/api/groups", json={"name": "重名组"}, headers=h)
    assert r.status_code == 409
    assert "已存在" in r.json()["detail"]


def test_create_group_invalid_dispatch_mode_returns_400(client):
    h = auth_headers(client)
    r = client.post(
        "/api/groups", json={"name": "非法模式组", "dispatch_mode": "random"}, headers=h,
    )
    assert r.status_code == 400
    assert "分发模式非法" in r.json()["detail"]


def test_create_group_unknown_node_returns_400(client):
    h = auth_headers(client)
    r = client.post(
        "/api/groups", json={"name": "野节点组", "node_ids": ["nd_missing"]}, headers=h,
    )
    assert r.status_code == 400
    assert "节点不存在" in r.json()["detail"]


def test_create_group_dedups_node_ids_and_keeps_order(client):
    h = auth_headers(client)
    a = _mk_node(client, h, 5111)
    b = _mk_node(client, h, 5112)

    g = _mk_group(client, h, name="去重组", node_ids=[b, a, b])
    assert [n["node_id"] for n in g["nodes"]] == [b, a]
    assert [n["sort_order"] for n in g["nodes"]] == [0, 1]


# =====================================================================
# 3. 查询与搜索
# =====================================================================
def test_list_and_search_groups(client):
    h = auth_headers(client)
    _mk_group(client, h, name="Alpha 策略")
    _mk_group(client, h, name="Beta 策略")

    all_groups = client.get("/api/groups", headers=h).json()
    assert [g["name"] for g in all_groups] == ["Alpha 策略", "Beta 策略"]

    hit = client.get("/api/groups", params={"q": "alpha"}, headers=h).json()
    assert [g["name"] for g in hit] == ["Alpha 策略"]

    assert client.get("/api/groups", params={"q": "无此组"}, headers=h).json() == []

def test_get_group_404(client):
    h = auth_headers(client)
    assert client.get("/api/groups/grp_missing", headers=h).status_code == 404
    assert client.get("/api/groups/grp_missing/signals", headers=h).status_code == 404


def test_group_signals_empty_page_shape(client):
    h = auth_headers(client)
    g = _mk_group(client, h, name="空信号组")
    r = client.get(f"/api/groups/{g['group_id']}/signals", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {"items": [], "total": 0, "page": 1, "page_size": 20}


# =====================================================================
# 4. 编辑 / 启停 / 删除
# =====================================================================
def test_update_group_fields(client):
    h = auth_headers(client)
    a = _mk_node(client, h, 5121)
    b = _mk_node(client, h, 5122)
    g = _mk_group(client, h, name="待改组", node_ids=[a])

    r = client.patch(
        f"/api/groups/{g['group_id']}",
        json={"name": "改后组", "enabled": False, "dispatch_mode": "poll",
              "remark": "改过了", "node_ids": [b, a]},
        headers=h,
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["name"] == "改后组"
    assert out["enabled"] is False
    assert out["dispatch_mode"] == "poll"
    assert out["remark"] == "改过了"
    assert [n["node_id"] for n in out["nodes"]] == [b, a]
def test_toggle_group_enabled(client):
    h = auth_headers(client)
    g = _mk_group(client, h, name="启停组")
    gid = g["group_id"]

    off = client.patch(f"/api/groups/{gid}", json={"enabled": False}, headers=h).json()
    assert off["enabled"] is False
    on = client.patch(f"/api/groups/{gid}", json={"enabled": True}, headers=h).json()
    assert on["enabled"] is True

def test_update_group_partial_keeps_other_fields(client):
    h = auth_headers(client)
    a = _mk_node(client, h, 5131)
    g = _mk_group(client, h, name="局部改组", dispatch_mode="poll",
                  remark="原备注", node_ids=[a])

    out = client.patch(
        f"/api/groups/{g['group_id']}", json={"name": "局部改组2"}, headers=h,
    ).json()
    assert out["dispatch_mode"] == "poll"
    assert out["remark"] == "原备注"
    assert [n["node_id"] for n in out["nodes"]] == [a]


def test_update_group_duplicate_name_returns_409(client):
    h = auth_headers(client)
    _mk_group(client, h, name="已存在组")
    g2 = _mk_group(client, h, name="另一个组")
    r = client.patch(
        f"/api/groups/{g2['group_id']}", json={"name": "已存在组"}, headers=h,
    )
    assert r.status_code == 409


def test_update_group_same_name_allowed(client):
    """改其它字段时带上自身原名，不应被唯一校验拦住。"""
    h = auth_headers(client)
    g = _mk_group(client, h, name="同名放行组")
    r = client.patch(
        f"/api/groups/{g['group_id']}",
        json={"name": "同名放行组", "dispatch_mode": "poll"}, headers=h,
    )
    assert r.status_code == 200, r.text
    assert r.json()["dispatch_mode"] == "poll"


def test_update_missing_group_returns_404(client):
    h = auth_headers(client)
    r = client.patch("/api/groups/grp_missing", json={"name": "x"}, headers=h)
    assert r.status_code == 404


def test_delete_group(client):
    h = auth_headers(client)
    gid = _mk_group(client, h, name="待删组")["group_id"]

    r = client.delete(f"/api/groups/{gid}", headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "deleted", "group_id": gid}
    assert client.get(f"/api/groups/{gid}", headers=h).status_code == 404
    assert client.delete(f"/api/groups/{gid}", headers=h).status_code == 404


def test_deleting_node_removes_it_from_groups(client):
    """节点被删除后应自动从分组成员中摘除，避免留下悬空成员。"""
    h = auth_headers(client)
    a = _mk_node(client, h, 5141)
    b = _mk_node(client, h, 5142)
    gid = _mk_group(client, h, name="级联组", node_ids=[a, b])["group_id"]

    from tests.test_ai_channel_deletion import online
    online(client, a)
    preview = client.get(f"/api/nodes/{a}/deletion-preview", headers=h).json()
    assert client.request("DELETE", f"/api/nodes/{a}", headers=h, json={"version": preview["version"]}).status_code == 200

    out = client.get(f"/api/groups/{gid}", headers=h).json()
    assert [n["node_id"] for n in out["nodes"]] == [b]
    assert out["node_count"] == 1


def test_group_audit_logged(client):
    h = auth_headers(client)
    gid = _mk_group(client, h, name="审计组")["group_id"]
    client.patch(f"/api/groups/{gid}", json={"enabled": False}, headers=h)
    client.delete(f"/api/groups/{gid}", headers=h)

    logs = client.get("/api/audits", params={"page_size": 50}, headers=h).json()["items"]
    actions = [x["action"] for x in logs if x["target"] == gid]
    assert {"create_group", "update_group", "delete_group"} <= set(actions)


# =====================================================================
# 5. Webhook model 字段路由
# =====================================================================
def test_missing_model_uses_normal_chain(client):
    """未带 model：保持项目原有默认行为（按币种分发）。"""
    seed_default_filters(client)
    r = client.post("/webhook", json={"action": "buy", "symbol": "EURUSD", "volume": 0.1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["model"] == "normal"
    assert body["mode"] == "sync"      # 走 Dispatcher，而非分组
    assert "groups" not in body


def test_explicit_normal_model_uses_normal_chain(client):
    seed_default_filters(client)
    r = client.post(
        "/webhook",
        json={"action": "buy", "symbol": "EURUSD", "volume": 0.1, "model": "normal"},
    )
    body = r.json()
    assert body["model"] == "normal"
    assert body["mode"] == "sync"


def test_model_is_case_insensitive(client):
    seed_default_filters(client)
    r = client.post(
        "/webhook",
        json={"action": "buy", "symbol": "EURUSD", "volume": 0.1, "model": "NORMAL"},
    )
    assert r.json()["model"] == "normal"


def test_invalid_model_returns_400(client):
    seed_default_filters(client)
    r = client.post(
        "/webhook",
        json={"action": "buy", "symbol": "EURUSD", "volume": 0.1, "model": "group"},
    )
    assert r.status_code == 400
    assert "invalid model" in r.json()["detail"]


def test_strategy_without_group_is_rejected(client):
    """strategy 信号但没有任何启用分组 -> 拒收，且不落到 normal 链路。"""
    seed_default_filters(client)
    r = client.post(
        "/webhook",
        json={"action": "buy", "symbol": "EURUSD", "volume": 0.1, "model": "strategy"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "rejected"
    assert body["model"] == "strategy"
    assert body["mode"] == "rejected"
    assert body["groups"] == 0
    assert "分组" in body["reason"]


def test_strategy_ignores_symbol_config(client):
    """规则隔离：品种完全没在中控台配置，strategy 信号仍进入分组链路。"""
    h = auth_headers(client)
    _mk_group(client, h, name="隔离验证组", symbol="USDJPY")
    r = client.post(
        "/webhook",
        json={"action": "buy", "symbol": "USDJPY", "volume": 0.1, "model": "strategy"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "accepted"
    assert body["mode"] == "group"      # 未被“品种未配置”拒收
    assert body["groups"] == 1
    assert body["targets"] == 0            # 组内无在线节点
    assert body["tasks"][0]["status"] == "skipped"


def test_normal_and_strategy_not_deduped_against_each_other(client):
    """去重指纹带 model：同一笔行情的两种模型信号互不误判为重复。"""
    h = auth_headers(client)
    seed_default_filters(client)
    _mk_group(client, h, name="去重验证组", symbol="EURUSD")
    payload = {"action": "buy", "symbol": "EURUSD", "volume": 0.1}

    first = client.post("/webhook", json=payload).json()
    assert first["status"] == "accepted"
    dup = client.post("/webhook", json=payload).json()
    assert dup["status"] == "duplicate"

    other = client.post("/webhook", json={**payload, "model": "strategy"}).json()
    assert other["status"] == "accepted"
    assert other["mode"] == "group"


def test_manual_signal_accepts_smc_data(client):
    """手动触发可以推 type=smc-data；没有进行中的任务时不写副本，也不当开仓信号。"""
    h = auth_headers(client)
    r = client.post(
        "/api/console/manual-signal",
        json={
            "type": "smc-data",
            "symbol": "XAUUSDT",
            "tf": "M5",
            "data": [
                {"type": "fvg", "side": 1, "price": 4300},
                {"type": "bad", "side": 1, "price": 1},
            ],
        },
        headers=h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "accepted"
    assert body["type"] == "smc-data"
    assert body["symbol"] == "XAUUSDT"
    assert body["tf"] == "M5"
    assert body["levels"] == 1
    assert body["dropped"] == 1
    assert body["tasks"] == 0
    assert "signal_id" not in body


def test_manual_smc_rejects_empty_or_bad_tf(client):
    h = auth_headers(client)
    empty = client.post(
        "/api/console/manual-signal",
        json={"type": "smc-data", "symbol": "XAUUSD", "tf": "M5", "data": []},
        headers=h,
    )
    assert empty.status_code == 400
    bad = client.post(
        "/api/console/manual-signal",
        json={"type": "smc-data", "symbol": "XAUUSD", "tf": "M7", "data": [
            {"type": "fvg", "side": 1, "price": 1},
        ]},
        headers=h,
    )
    assert bad.status_code == 400
    assert bad.json()["detail"].startswith("invalid smc-data:")


def test_manual_signal_supports_strategy_model(client):
    """中控台手动触发也能选择 strategy 模型，走同一套分组链路。"""
    h = auth_headers(client)
    _mk_group(client, h, name="手动触发组")
    r = client.post(
        "/api/console/manual-signal",
        json={"symbol": "XAUUSD", "action": "BUY", "volume": 0.1, "model": "strategy"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["model"] == "strategy"
    assert body["mode"] == "group"


def test_manual_signal_passes_sl_tp_and_comment(client):
    """手动触发的止损 / 止盈 / 备注按 Webhook 同名字段透传到分组主任务。"""
    h = auth_headers(client)
    gid = _mk_group(client, h, name="参数透传组")["group_id"]
    r = client.post(
        "/api/console/manual-signal",
        json={
            "symbol": "XAUUSD", "action": "SELL", "volume": 0.2, "model": "strategy",
            "stop_loss": 2600.5, "take_profit": 2500.5, "comment": "手动开仓",
        },
        headers=h,
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "accepted"

    task = client.get(f"/api/groups/{gid}/signals", headers=h).json()["items"][0]
    assert (task["action"], task["volume"]) == ("SELL", 0.2)
    assert (task["sl"], task["tp"]) == (2600.5, 2500.5)
    assert task["comment"] == "手动开仓"


def test_manual_signal_passes_entry_price_as_limit_price(client):
    """手动触发的入场价按 Webhook 的 limit_price 透传，限价开仓才触发得起来。"""
    from app.console_api import _build_signal_payload
    from app.models import ManualSignalRequest

    data = _build_signal_payload(ManualSignalRequest(
        symbol="XAUUSD", action="BUY", volume=0.1, model="strategy",
        stop_loss=2380.0, entry_price=2390.0,
    ))
    assert data["limit_price"] == 2390.0
    assert data["sl"] == 2380.0


def test_manual_signal_omits_entry_price_when_absent(client):
    """不填入场价时不带该键：市价策略的信号体保持与改动前一致。"""
    from app.console_api import _build_signal_payload
    from app.models import ManualSignalRequest

    data = _build_signal_payload(ManualSignalRequest(
        symbol="XAUUSD", action="BUY", volume=0.1, model="strategy",
    ))
    assert "limit_price" not in data


def test_manual_open_requires_volume(client):
    """开仓必须显式给手数，不静默回落到默认手数。"""
    h = auth_headers(client)
    _mk_group(client, h, name="手数校验组")
    r = client.post(
        "/api/console/manual-signal",
        json={"symbol": "XAUUSD", "action": "BUY", "model": "strategy"},
        headers=h,
    )
    assert r.status_code == 400
    assert "手数" in r.json()["detail"]


def test_manual_signal_rejects_unknown_action(client):
    h = auth_headers(client)
    r = client.post(
        "/api/console/manual-signal",
        json={"symbol": "XAUUSD", "action": "HOLD", "volume": 0.1},
        headers=h,
    )
    assert r.status_code == 400
    assert "动作非法" in r.json()["detail"]


def test_manual_close_requires_strategy_model(client):
    """CLOSE 只对 strategy 开放：normal 的 CLOSE 是全局按币种平仓，不从信号入口提供。"""
    h = auth_headers(client)
    seed_default_filters(client)
    r = client.post(
        "/api/console/manual-signal",
        json={"symbol": "XAUUSD", "action": "CLOSE"},
        headers=h,
    )
    assert r.status_code == 400
    assert "CLOSE" in r.json()["detail"]


def test_manual_close_goes_through_group_close(client):
    """strategy 的 CLOSE 走分组终止链路；无活动子任务时拒收且不新建主任务。"""
    h = auth_headers(client)
    gid = _mk_group(client, h, name="手动终止组")["group_id"]
    r = client.post(
        "/api/console/manual-signal",
        json={"symbol": "XAUUSD", "action": "CLOSE", "model": "strategy"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["model"] == "strategy"
    assert body["mode"] == "rejected"
    assert "无匹配任务" in body["reason"]
    assert client.get(f"/api/groups/{gid}/signals", headers=h).json()["total"] == 0


# =====================================================================
# 6. strategy 信号端到端
# =====================================================================
def test_strategy_end_to_end_sync(client):
    """分组 sync：两个在线节点各收到自己魔术号的开仓命令，回报后子任务收口。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5201, "节点甲")
    n2 = _mk_node(client, h, 5202, "节点乙")
    gid = _mk_group(client, h, name="端到端组", node_ids=[n1, n2])["group_id"]

    with client.websocket_connect("/ws/node") as ws1, \
            client.websocket_connect("/ws/node") as ws2:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5201}})
        assert ws1.receive_json()["type"] == "auth_ok"
        ws2.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5202}})
        assert ws2.receive_json()["type"] == "auth_ok"

        # 分组内节点已在线：列表中的在线数应为 2
        listed = client.get(f"/api/groups/{gid}", headers=h).json()
        assert listed["online_node_count"] == 2
        r = client.post(
            "/webhook",
            json={"action": "buy", "symbol": "XAUUSD", "volume": 0.2, "model": "strategy"},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "accepted"
        assert body["mode"] == "group"
        assert body["targets"] == 2
        task = body["tasks"][0]
        assert task["group_id"] == gid
        assert task["dispatch_mode"] == "sync"
        assert "magic" not in task  # 魔术号在各节点子任务上

        cmd1 = ws1.receive_json()
        cmd2 = ws2.receive_json()
        for cmd in (cmd1, cmd2):
            assert cmd["cmd"] == "strategy_start"
            assert cmd["entry"]["action"] == "BUY"
            assert cmd["entry"]["symbol"] == "XAUUSD"
            assert cmd["entry"]["volume"] == 0.2
            assert cmd["model"] == "strategy"
            assert cmd["group_id"] == gid
            assert cmd["task_id"] == task["task_id"]
            # MT5 下单用的魔术号即该节点子任务号换算值
            assert cmd["magic"] == Config.NODE_TASK_MAGIC_BASE + cmd["dispatch_id"]
            # 策略规则随命令下发，节点据此常驻加仓
            assert cmd["strategy"]["symbol"] == "XAUUSD"
        # 两个节点各持一个魔术号，互不共用
        assert cmd1["magic"] != cmd2["magic"]

        ws1.send_json({"type": "trade_result", "data": {
            "signal_id": cmd1["signal_id"], "magic": cmd1["magic"],
            "symbol": "XAUUSD", "success": True, "order": 7001, "price": 2400.5,
        }})
        ws2.send_json({"type": "trade_result", "data": {
            "signal_id": cmd2["signal_id"], "magic": cmd2["magic"],
            "symbol": "XAUUSD", "success": False, "error": "no money",
        }})
        # n1 首单成交进入 opened，主任务处于 running（策略仍在跑）
        _wait_task_status(client, h, gid, "running")

        # n1 上报持仓已全平 -> 一成一败，主任务收口为 partial
        ws1.send_json({"type": "strategy_finished", "data": {
            "task_id": task["task_id"], "magic": cmd1["magic"],
            "status": "done", "reason": "positions_cleared",
            "total_orders": 2, "total_volume": 0.42, "realized_profit": 8.0,
        }})
        page = _wait_task_status(client, h, gid, "partial")

    assert page["total"] == 1
    item = page["items"][0]
    assert item["task_id"] == task["task_id"]
    assert item["signal_id"] == body["signal_id"]
    assert item["group_name"] == "端到端组"
    assert item["symbol"] == "XAUUSD"
    assert item["action"] == "BUY"
    assert item["volume"] == 0.2
    assert item["dispatch_mode"] == "sync"
    assert item["node_count"] == 2
    assert set(item["node_ids"]) == {n1, n2}
    assert item["payload"]["cmd"] == "strategy_start"
    assert item["status"] == "partial"      # 一成一败
    assert item["total_orders"] == 2
    assert item["realized_profit"] == 8.0

    by_node = {d["node_id"]: d for d in item["dispatches"]}
    assert by_node[n1]["status"] == "done"
    assert by_node[n1]["node_name"] == "节点甲"
    assert by_node[n1]["order"] == 7001
    assert by_node[n1]["price"] == 2400.5
    assert by_node[n1]["finish_reason"] == "positions_cleared"
    assert by_node[n1]["magic"] == cmd1["magic"]
    assert by_node[n1]["symbol"] == "XAUUSD"
    assert by_node[n2]["status"] == "failed"
    assert by_node[n2]["error"] == "no money"
    assert by_node[n2]["magic"] == cmd2["magic"]

    # 分组列表的信号数随之增长
    assert client.get(f"/api/groups/{gid}", headers=h).json()["signal_count"] == 1
    assert client.get(f"/api/groups/{gid}", headers=h).json()["active_task_count"] == 0


def test_empty_account_snapshot_needs_two_rounds_to_reconcile(client):
    """可读的真空仓快照要连续两轮才对账收口，避免一轮残缺快照误平。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5288, "对账节点")
    gid = _mk_group(client, h, name="对账确认组", node_ids=[n1])["group_id"]

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5288}})
        assert ws1.receive_json()["type"] == "auth_ok"
        r = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        assert r.status_code == 200, r.text
        cmd = ws1.receive_json()
        assert cmd["cmd"] == "strategy_start"
        ws1.send_json({"type": "trade_result", "data": {
            "signal_id": cmd["signal_id"], "magic": cmd["magic"],
            "symbol": "XAUUSD", "success": True, "order": 8801, "price": 2401.0,
        }})
        _wait_task_status(client, h, gid, "running")

        empty = {
            "account": {"login": 5288, "balance": 1000, "equity": 1000},
            "positions": [],
            "orders": [],
            "quotes": {"XAUUSD": {"bid": 2400, "ask": 2401, "mid": 2400.5}},
            "prices": {"XAUUSD": 2400.5},
            "books_ok": True,
        }
        ws1.send_json({"type": "account", "data": empty})
        page = _wait_task_status(client, h, gid, "running", tries=20)
        assert page["items"][0]["status"] == "running"
        assert page["items"][0]["dispatches"][0]["status"] in ("sent", "opened", "running")

        ws1.send_json({"type": "account", "data": empty})
        page = _wait_task_status(client, h, gid, "done")
    assert page["items"][0]["status"] == "done"
    assert page["items"][0]["dispatches"][0]["finish_reason"] == "reconciled_no_position"


def test_unreadable_account_snapshot_does_not_reconcile(client):
    """books_ok=false 或空壳快照不得对账，哪怕连着上报。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5289, "不可读快照节点")
    gid = _mk_group(client, h, name="不可读对账组", node_ids=[n1])["group_id"]

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5289}})
        assert ws1.receive_json()["type"] == "auth_ok"
        r = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        assert r.status_code == 200, r.text
        cmd = ws1.receive_json()
        ws1.send_json({"type": "trade_result", "data": {
            "signal_id": cmd["signal_id"], "magic": cmd["magic"],
            "symbol": "XAUUSD", "success": True, "order": 8802, "price": 2401.0,
        }})
        _wait_task_status(client, h, gid, "running")

        from app.state import state
        positions = [{"ticket": 8802, "magic": cmd["magic"], "time": 1_800_007_200}]
        client.portal.call(state.store.save_account, n1, {
            "positions": positions, "orders": [], "server_time_offset": 7200,
        })
        for _ in range(3):
            ws1.send_json({"type": "account", "data": {
                "account": {"login": 5289, "balance": 1000},
                "positions": [],
                "orders": [],
                "books_ok": False,
                "server_time_offset": 10800,
            }})
        ws1.send_json({"type": "heartbeat", "data": {}})
        assert ws1.receive_json()["type"] == "pong"
        snapshot = client.portal.call(state.store.get_account, n1)
        assert snapshot["positions"][0]["time"] == positions[0]["time"]
        assert snapshot["server_time_offset"] == 7200
        page = _wait_task_status(client, h, gid, "running", tries=20)
    assert page["items"][0]["status"] == "running"


def test_snapshot_books_readable_rejects_empty_shell():
    from app.ws_gateway import _snapshot_books_readable

    assert _snapshot_books_readable({"books_ok": False, "account": {"login": 1}}) is False
    assert _snapshot_books_readable({
        "account": {}, "positions": [], "orders": [], "quotes": {}, "prices": {},
    }) is False
    assert _snapshot_books_readable({
        "account": {"login": 1, "balance": 10}, "positions": [], "orders": [],
    }) is True
    assert _snapshot_books_readable({
        "account": {"login": 1}, "positions": [{"magic": 31}], "books_ok": True,
    }) is True


def test_active_task_count_and_signals_status_filter(client):
    """分组列表展示进行中主任务数；signals?status=active 仅返回活跃主任务。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5271, "进行中节点")
    gid = _mk_group(client, h, name="进行中计数组", node_ids=[n1])["group_id"]

    listed = client.get("/api/groups", headers=h).json()
    hit = next(g for g in listed if g["group_id"] == gid)
    assert hit["active_task_count"] == 0
    assert hit["signal_count"] == 0

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5271}})
        assert ws1.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws1.receive_json()
        assert start["cmd"] == "strategy_start"
        ws1.send_json({"type": "trade_result", "data": {
            "signal_id": start["signal_id"], "magic": start["magic"],
            "symbol": "XAUUSD", "success": True, "order": 91001, "price": 2400.0,
        }})
        _wait_task_status(client, h, gid, "running")

        out = client.get(f"/api/groups/{gid}", headers=h).json()
        assert out["signal_count"] == 1
        assert out["active_task_count"] == 1

        active = client.get(
            f"/api/groups/{gid}/signals", params={"status": "active"}, headers=h,
        ).json()
        assert active["total"] == 1
        assert active["items"][0]["status"] == "running"

        all_page = client.get(f"/api/groups/{gid}/signals", headers=h).json()
        assert all_page["total"] == 1

        sid = active["items"][0]["signal_id"]
        by_id = client.get(
            f"/api/groups/{gid}/signals", params={"signal_id": sid}, headers=h,
        ).json()
        assert by_id["total"] == 1
        assert by_id["items"][0]["signal_id"] == sid
        miss = client.get(
            f"/api/groups/{gid}/signals", params={"signal_id": "sig_missing"}, headers=h,
        ).json()
        assert miss["total"] == 0

        bad = client.get(
            f"/api/groups/{gid}/signals", params={"status": "running"}, headers=h,
        )
        assert bad.status_code == 400

        ws1.send_json({"type": "strategy_finished", "data": {
            "task_id": start["task_id"], "magic": start["magic"],
            "status": "done", "reason": "positions_cleared",
            "total_orders": 1, "total_volume": 0.1, "realized_profit": 0.0,
        }})
        _wait_task_status(client, h, gid, "done")

    done_out = client.get(f"/api/groups/{gid}", headers=h).json()
    assert done_out["signal_count"] == 1
    assert done_out["active_task_count"] == 0
    active2 = client.get(
        f"/api/groups/{gid}/signals", params={"status": "active"}, headers=h,
    ).json()
    assert active2["total"] == 0
    assert active2["items"] == []


def test_dispatch_events_related_orders(client):
    """点击节点子任务可查关联订单：首单回报补事件 + strategy_progress 加仓事件 + 收口。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5251, "订单节点")
    gid = _mk_group(client, h, name="关联订单组", node_ids=[n1])["group_id"]

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5251}})
        assert ws1.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws1.receive_json()
        assert start["cmd"] == "strategy_start"
        did = start["dispatch_id"]

        ws1.send_json({"type": "trade_result", "data": {
            "signal_id": start["signal_id"], "magic": start["magic"],
            "symbol": "XAUUSD", "success": True, "order": 88001, "price": 2401.2,
        }})
        _wait_task_status(client, h, gid, "running")

        # trade_result 未写事件表时，接口仍应补出首单关联订单
        ev1 = client.get(f"/api/groups/{gid}/dispatches/{did}/events", headers=h)
        assert ev1.status_code == 200, ev1.text
        items = ev1.json()
        assert any(e["event_type"] == "open" and e["order_ticket"] == 88001 for e in items)

        ws1.send_json({"type": "strategy_progress", "data": {
            "task_id": start["task_id"], "dispatch_id": did, "magic": start["magic"],
            "event": "add_counter", "symbol": "XAUUSD", "action": "BUY",
            "phase": "running", "position_count": 2, "add_count": 1,
            "total_orders": 2, "total_volume": 0.2, "profit": 1.5,
            "last_order": {"ticket": 88002, "price": 2398.0, "volume": 0.1},
        }})
        time.sleep(0.05)

        ws1.send_json({"type": "strategy_finished", "data": {
            "task_id": start["task_id"], "magic": start["magic"],
            "status": "done", "reason": "positions_cleared",
            "total_orders": 2, "total_volume": 0.2, "realized_profit": 3.0,
        }})
        _wait_task_status(client, h, gid, "done")

    ev2 = client.get(f"/api/groups/{gid}/dispatches/{did}/events", headers=h)
    assert ev2.status_code == 200, ev2.text
    types = [e["event_type"] for e in ev2.json()]
    assert "open" in types
    assert "add_counter" in types
    assert "close_all" in types
    # 最新在前：收口 → 加仓 → 开仓
    assert types.index("close_all") < types.index("add_counter") < types.index("open")
    add = next(e for e in ev2.json() if e["event_type"] == "add_counter")
    assert add["order_ticket"] == 88002
    assert add["price"] == 2398.0

    assert client.get(f"/api/groups/{gid}/dispatches/999999/events", headers=h).status_code == 404
    assert client.get("/api/groups/grp_missing/dispatches/1/events", headers=h).status_code == 404


def test_dispatch_event_profit_overlays_live_position(client):
    """关联订单盈亏：仍在场票号读取账户快照浮盈，无票号事件保持落库快照。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5252, "浮盈节点")
    gid = _mk_group(client, h, name="浮盈覆盖组", node_ids=[n1])["group_id"]

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5252}})
        assert ws1.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws1.receive_json()
        assert start["cmd"] == "strategy_start"
        did = start["dispatch_id"]
        magic = start["magic"]

        ws1.send_json({"type": "strategy_progress", "data": {
            "task_id": start["task_id"], "dispatch_id": did, "magic": magic,
            "event": "open", "symbol": "XAUUSD", "action": "BUY",
            "phase": "running", "position_count": 1, "add_count": 0,
            "total_orders": 1, "total_volume": 0.1, "profit": 0.0,
            "last_order": {"ticket": 1936505848, "price": 4346.67, "volume": 0.1},
        }})
        ws1.send_json({"type": "strategy_progress", "data": {
            "task_id": start["task_id"], "dispatch_id": did, "magic": magic,
            "event": "error", "symbol": "XAUUSD", "action": "BUY",
            "phase": "running", "position_count": 1, "add_count": 0,
            "total_orders": 1, "total_volume": 0.1, "profit": -1.9,
            "message": "手动分散仓越过止盈，暂不开仓",
        }})

        opened = skipped = None
        for _ in range(40):
            frozen = client.get(f"/api/groups/{gid}/dispatches/{did}/events", headers=h)
            if frozen.status_code == 200:
                items = frozen.json()
                opened = next((e for e in items if e["event_type"] == "open"), None)
                skipped = next((e for e in items if e["event_type"] == "error"), None)
                if opened and skipped:
                    break
            time.sleep(0.05)
        assert opened is not None and skipped is not None
        assert opened["profit"] == 0.0
        assert skipped["order_ticket"] is None
        assert skipped["profit"] is None
        assert skipped["position_count"] is None
        assert skipped["total_volume"] is None

        ws1.send_json({"type": "account", "data": {
            "account": {"login": 5252, "balance": 1000, "equity": 994.75},
            "positions": [{
                "ticket": 1936505848, "symbol": "XAUUSD", "type": "BUY",
                "volume": 0.1, "magic": magic, "profit": -5.25,
            }],
            "orders": [],
            "quotes": {},
            "prices": {},
            "books_ok": True,
        }})

        live_open = None
        live_skip = None
        for _ in range(40):
            live = client.get(f"/api/groups/{gid}/dispatches/{did}/events", headers=h)
            if live.status_code == 200:
                items = live.json()
                live_open = next((e for e in items if e["event_type"] == "open"), None)
                live_skip = next((e for e in items if e["event_type"] == "error"), None)
                if live_open and live_open.get("profit") == -5.25:
                    break
            time.sleep(0.05)
        assert live_open is not None and live_skip is not None
        assert live_open["profit"] == -5.25
        assert live_skip["profit"] is None
        assert live_skip["order_ticket"] is None


def test_dispatch_event_profit_persists_after_finish(client):
    """信号收口后，关联订单盈亏保留各票号已实现值，不再回到开仓时的 0。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5253, "收口盈亏节点")
    gid = _mk_group(client, h, name="收口盈亏组", node_ids=[n1])["group_id"]

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5253}})
        assert ws1.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws1.receive_json()
        did = start["dispatch_id"]
        magic = start["magic"]
        ws1.send_json({"type": "strategy_progress", "data": {
            "task_id": start["task_id"], "dispatch_id": did, "magic": magic,
            "event": "open", "symbol": "XAUUSD", "action": "BUY",
            "phase": "running", "position_count": 1, "add_count": 0,
            "total_orders": 1, "total_volume": 0.1, "profit": 0.0,
            "last_order": {"ticket": 1936505848, "price": 4346.67, "volume": 0.1},
        }})
        ws1.send_json({"type": "strategy_progress", "data": {
            "task_id": start["task_id"], "dispatch_id": did, "magic": magic,
            "event": "add_manual", "symbol": "XAUUSD", "action": "BUY",
            "phase": "running", "position_count": 2, "add_count": 0,
            "total_orders": 2, "total_volume": 0.15, "profit": 0.0,
            "last_order": {"ticket": 1936514755, "price": 4343.49, "volume": 0.05},
        }})
        ws1.send_json({"type": "strategy_finished", "data": {
            "task_id": start["task_id"], "magic": magic,
            "status": "done", "reason": "positions_cleared",
            "total_orders": 2, "total_volume": 0.15, "realized_profit": -5.25,
            "order_profits": {"1936505848": -3.2, "1936514755": -2.05},
        }})
        _wait_task_status(client, h, gid, "done")

    items = []
    for _ in range(40):
        r = client.get(f"/api/groups/{gid}/dispatches/{did}/events", headers=h)
        if r.status_code == 200:
            items = r.json()
            if any(e["event_type"] == "close_all" for e in items):
                break
        time.sleep(0.05)
    opened = next(e for e in items if e["event_type"] == "open")
    manual = next(e for e in items if e["event_type"] == "add_manual")
    closed = next(e for e in items if e["event_type"] == "close_all")
    assert opened["profit"] == -3.2
    assert manual["profit"] == -2.05
    assert closed["profit"] == -5.25


def test_dispatch_event_keeps_open_reason_and_calc_detail(client):
    """节点上报的开单原因与计算依据要原样落库并回读，用于还原这一单为什么下。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5261, "原因节点")
    gid = _mk_group(client, h, name="开单原因组", node_ids=[n1])["group_id"]
    reason = (
        "逆势加仓 · 规则#0：BUY 基准价 2400 → 现价 2399，逆向偏离 100 点 ≥ 阈值 100 点；"
        "手数 = 首单 0.1 × 倍数 1.1 + 追加 0 = 0.11 手"
    )
    detail = {
        "kind": "add", "rule_type": 1, "rule_type_label": "逆势加仓", "rule_index": 0,
        "level_index": None, "batch": False, "direction": "BUY",
        "base_price": 2400.0, "price": 2399.0, "point": 0.01,
        "deviation": 100.0, "threshold": 100.0,
        "base_volume": 0.1, "lot_times": 1.1, "extra_lot": 0.0, "volume": 0.11,
        "volume_formula": "0.1 × 1.1 + 0 = 0.11",
        "position_count": 1, "add_count": 0, "next_position_no": 2,
        "limit_kind": "max_allow_num", "limit_value": 3,
    }

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5261}})
        assert ws1.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws1.receive_json()
        did = start["dispatch_id"]

        ws1.send_json({"type": "strategy_progress", "data": {
            "task_id": start["task_id"], "dispatch_id": did, "magic": start["magic"],
            "event": "add_counter", "symbol": "XAUUSD", "action": "BUY",
            "phase": "running", "position_count": 2, "add_count": 1,
            "total_orders": 2, "total_volume": 0.21,
            "last_order": {"ticket": 88010, "price": 2399.0, "volume": 0.11},
            "message": reason, "detail": detail,
        }})
        add = _wait_dispatch_event(client, h, gid, did, "add_counter")

    assert add is not None
    assert add["message"] == reason
    assert add["detail"] == detail


def test_dispatch_event_truncates_overlong_reason(client):
    """说明列是 VARCHAR(255)，超长文本必须截断而不是整条上报失败。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5262, "超长说明节点")
    gid = _mk_group(client, h, name="超长说明组", node_ids=[n1])["group_id"]

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5262}})
        assert ws1.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws1.receive_json()
        did = start["dispatch_id"]

        ws1.send_json({"type": "strategy_progress", "data": {
            "task_id": start["task_id"], "dispatch_id": did, "magic": start["magic"],
            "event": "add_trend", "symbol": "XAUUSD", "action": "BUY", "phase": "running",
            "message": "顺" * 400,
        }})
        add = _wait_dispatch_event(client, h, gid, did, "add_trend")

    assert add is not None
    assert len(add["message"]) == 255
    assert add["detail"] is None


def test_strategy_end_to_end_poll_only_one_node(client):
    """分组 poll：一条信号只交给组内一个节点，第二条交给下一个节点。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5211, "轮询甲")
    n2 = _mk_node(client, h, 5212, "轮询乙")
    gid = _mk_group(
        client, h, name="轮询端到端组", dispatch_mode="poll", node_ids=[n1, n2],
    )["group_id"]

    with client.websocket_connect("/ws/node") as ws1, \
            client.websocket_connect("/ws/node") as ws2:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5211}})
        assert ws1.receive_json()["type"] == "auth_ok"
        ws2.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5212}})
        assert ws2.receive_json()["type"] == "auth_ok"

        first = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        }).json()
        assert first["targets"] == 1
        cmd1 = ws1.receive_json()          # 队首节点领取
        assert cmd1["cmd"] == "strategy_start"

        # 节点互斥：领取者收口后其占位才放开（这里轮转到另一个节点，本不受阻）
        ws1.send_json({"type": "strategy_finished", "data": {
            "task_id": cmd1["task_id"], "magic": cmd1["magic"], "status": "done",
        }})
        _wait_task_status(client, h, gid, "done")

        second = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.3, "model": "strategy",
        }).json()
        assert second["targets"] == 1
        cmd2 = ws2.receive_json()          # 轮转到下一个节点
        assert cmd2["entry"]["volume"] == 0.3
        assert cmd2["task_id"] != cmd1["task_id"]

    page = client.get(f"/api/groups/{gid}/signals", headers=h).json()
    assert page["total"] == 2
    for item in page["items"]:
        assert item["dispatch_mode"] == "poll"
        assert item["node_count"] == 1     # 每条信号只下发一个节点
        assert len(item["dispatches"]) == 1


def test_node_busy_then_released_end_to_end(client):
    """组内节点互斥全链路：运行中的节点跳过本分组新信号，收口后重新可用。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5241, "互斥甲")
    gid = _mk_group(client, h, name="互斥端到端组", node_ids=[n1])["group_id"]

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5241}})
        assert ws1.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws1.receive_json()
        ws1.send_json({"type": "trade_result", "data": {
            "signal_id": start["signal_id"], "magic": start["magic"],
            "symbol": "XAUUSD", "success": True, "order": 1,
        }})
        _wait_task_status(client, h, gid, "running")

        # 该节点在本分组内已被占：第二条信号进得来但无节点可发
        # （手数换一个值，避开 5 秒内的重复信号去重）
        busy = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.2, "model": "strategy",
        }).json()
        assert busy["targets"] == 0
        assert busy["tasks"][0]["status"] == "skipped"
        assert "均有进行中的任务" in busy["tasks"][0]["reason"]

        # 收口后占位释放，同节点同品种重新接单
        ws1.send_json({"type": "strategy_finished", "data": {
            "task_id": start["task_id"], "magic": start["magic"], "status": "done",
        }})
        _wait_task_status(client, h, gid, "done")

        again = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.3, "model": "strategy",
        }).json()
        assert again["targets"] == 1
        resumed = ws1.receive_json()
        assert resumed["cmd"] == "strategy_start"
        assert resumed["magic"] != start["magic"]   # 新子任务 -> 新魔术号

        # 收尾：把最后这条也收口，避免退出时还有落库在途影响后续用例
        ws1.send_json({"type": "strategy_finished", "data": {
            "task_id": resumed["task_id"], "magic": resumed["magic"], "status": "done",
        }})
        _wait_task_status(client, h, gid, "done")


def test_strategy_close_terminates_running_task(client):
    """CLOSE 是终止指令：绕过互斥，让每个在跑节点平掉自己魔术号的持仓。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5221)
    n2 = _mk_node(client, h, 5222)
    gid = _mk_group(
        client, h, name="平仓端到端组", dispatch_mode="sync", node_ids=[n1, n2],
    )["group_id"]

    with client.websocket_connect("/ws/node") as ws1, \
            client.websocket_connect("/ws/node") as ws2:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5221}})
        assert ws1.receive_json()["type"] == "auth_ok"
        ws2.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5222}})
        assert ws2.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start1 = ws1.receive_json()
        start2 = ws2.receive_json()
        assert start1["cmd"] == "strategy_start"
        for ws, cmd in ((ws1, start1), (ws2, start2)):
            ws.send_json({"type": "trade_result", "data": {
                "signal_id": cmd["signal_id"], "magic": cmd["magic"],
                "symbol": "XAUUSD", "success": True, "order": 1,
            }})
        _wait_task_status(client, h, gid, "running")

        r = client.post("/webhook", json={
            "action": "close", "symbol": "XAUUSD", "model": "strategy",
        }).json()
        assert r["mode"] == "group_close"
        assert r["targets"] == 2            # 在跑的节点全部收到终止指令

        for ws, start in ((ws1, start1), (ws2, start2)):
            cmd = ws.receive_json()
            assert cmd["cmd"] == "strategy_stop"
            # 各节点收到的是自己那个魔术号，不是共用的
            assert cmd["magic"] == start["magic"]
            assert cmd["dispatch_id"] == start["dispatch_id"]
            assert cmd["group_id"] == gid
            assert cmd["model"] == "strategy"

    page = client.get(f"/api/groups/{gid}/signals", headers=h).json()
    assert page["total"] == 1               # CLOSE 不新建主任务
    assert page["items"][0]["action"] == "BUY"


def test_manual_close_dispatch_stops_one_node(client):
    """分组信号页手动平仓：只向指定子任务下发 strategy_stop。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5241)
    n2 = _mk_node(client, h, 5242)
    gid = _mk_group(
        client, h, name="手动单节点平仓组", dispatch_mode="sync", node_ids=[n1, n2],
    )["group_id"]

    with client.websocket_connect("/ws/node") as ws1, \
            client.websocket_connect("/ws/node") as ws2:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5241}})
        assert ws1.receive_json()["type"] == "auth_ok"
        ws2.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5242}})
        assert ws2.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start1 = ws1.receive_json()
        start2 = ws2.receive_json()
        for ws, cmd in ((ws1, start1), (ws2, start2)):
            ws.send_json({"type": "trade_result", "data": {
                "signal_id": cmd["signal_id"], "magic": cmd["magic"],
                "symbol": "XAUUSD", "success": True, "order": 1,
            }})
        _wait_task_status(client, h, gid, "running")
        page = _wait_dispatches_status(client, h, gid, {"opened", "running"})
        d1 = next(x for x in page["items"][0]["dispatches"] if x["node_id"] == n1)
        d2 = next(x for x in page["items"][0]["dispatches"] if x["node_id"] == n2)

        r = client.post(f"/api/groups/{gid}/dispatches/{d1['id']}/close", headers=h)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "closing"
        assert body["dispatch_id"] == d1["id"]
        assert body["node_id"] == n1

        stop = ws1.receive_json()
        assert stop["cmd"] == "strategy_stop"
        assert stop["dispatch_id"] == d1["id"]
        assert stop["magic"] == start1["magic"]
        assert stop["reason"] == "manual_close"

        page2 = client.get(f"/api/groups/{gid}/signals", headers=h).json()
        by_id = {x["id"]: x for x in page2["items"][0]["dispatches"]}
        assert by_id[d1["id"]]["status"] == "closing"
        assert by_id[d2["id"]]["status"] in ("opened", "running")
        assert by_id[d2["id"]]["status"] != "closing"

        # 收口两端，避免污染后续用例
        for ws, start, did in (
            (ws1, start1, d1["id"]),
            (ws2, start2, d2["id"]),
        ):
            ws.send_json({"type": "strategy_finished", "data": {
                "task_id": start["task_id"], "dispatch_id": did,
                "magic": start["magic"], "status": "done",
            }})
        _wait_task_status(client, h, gid, "done")

        again = client.post(f"/api/groups/{gid}/dispatches/{d1['id']}/close", headers=h)
        assert again.status_code == 400
        assert "已结束" in again.json()["detail"]


def test_manual_close_group_stops_all_running_subs(client):
    """分组列表一键平仓：该分组全部未收口子任务收到 strategy_stop。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5251)
    n2 = _mk_node(client, h, 5252)
    gid = _mk_group(
        client, h, name="分组一键平仓组", dispatch_mode="sync", node_ids=[n1, n2],
    )["group_id"]

    with client.websocket_connect("/ws/node") as ws1, \
            client.websocket_connect("/ws/node") as ws2:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5251}})
        assert ws1.receive_json()["type"] == "auth_ok"
        ws2.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5252}})
        assert ws2.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start1 = ws1.receive_json()
        start2 = ws2.receive_json()
        for ws, cmd in ((ws1, start1), (ws2, start2)):
            ws.send_json({"type": "trade_result", "data": {
                "signal_id": cmd["signal_id"], "magic": cmd["magic"],
                "symbol": "XAUUSD", "success": True, "order": 1,
            }})
        _wait_task_status(client, h, gid, "running")
        _wait_dispatches_status(client, h, gid, {"opened", "running"})

        r = client.post(f"/api/groups/{gid}/close", headers=h)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "closing"
        assert body["targets"] == 2
        assert body["group_id"] == gid

        for ws, start in ((ws1, start1), (ws2, start2)):
            cmd = ws.receive_json()
            assert cmd["cmd"] == "strategy_stop"
            assert cmd["reason"] == "manual_close_group"
            assert cmd["magic"] == start["magic"]
            assert cmd["dispatch_id"] == start["dispatch_id"]

        page = client.get(f"/api/groups/{gid}/signals", headers=h).json()
        statuses = {x["id"]: x["status"] for x in page["items"][0]["dispatches"]}
        assert set(statuses.values()) == {"closing"}

        audits = client.get("/api/audits", params={"page_size": 50}, headers=h).json()["items"]
        assert any(a["action"] == "close_group" and a["target"] == gid for a in audits)

        for ws, start in ((ws1, start1), (ws2, start2)):
            ws.send_json({"type": "strategy_finished", "data": {
                "task_id": start["task_id"], "dispatch_id": start["dispatch_id"],
                "magic": start["magic"], "status": "done",
            }})
        _wait_task_status(client, h, gid, "done")


def test_manual_close_group_skipped_when_idle(client):
    h = auth_headers(client)
    n1 = _mk_node(client, h, 5253)
    gid = _mk_group(client, h, name="空闲一键平仓组", node_ids=[n1])["group_id"]
    r = client.post(f"/api/groups/{gid}/close", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "skipped"
    assert body["targets"] == 0


def test_manual_close_group_404(client):
    h = auth_headers(client)
    r = client.post("/api/groups/grp_missing/close", headers=h)
    assert r.status_code == 404


def test_disabled_group_receives_nothing(client):
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5231)
    n2 = _mk_node(client, h, 5232)
    on_gid = _mk_group(client, h, name="在用组", node_ids=[n1])["group_id"]
    off_gid = _mk_group(
        client, h, name="停用组", enabled=False, node_ids=[n2],
    )["group_id"]
    with client.websocket_connect("/ws/node") as ws1, \
            client.websocket_connect("/ws/node") as ws2:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5231}})
        assert ws1.receive_json()["type"] == "auth_ok"
        ws2.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5232}})
        assert ws2.receive_json()["type"] == "auth_ok"

        r = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        }).json()
        assert r["groups"] == 1
        assert r["targets"] == 1
        assert ws1.receive_json()["cmd"] == "strategy_start"

    assert client.get(f"/api/groups/{on_gid}/signals", headers=h).json()["total"] == 1
    assert client.get(f"/api/groups/{off_gid}/signals", headers=h).json()["total"] == 0


def test_strategy_skips_disabled_node_in_group(client):
    """成员节点被禁用后不再参与分组下发（有效节点 = 已启用 + 在线）。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5241)
    n2 = _mk_node(client, h, 5242)
    gid = _mk_group(client, h, name="禁用成员组", node_ids=[n1, n2])["group_id"]

    with client.websocket_connect("/ws/node") as ws1, \
            client.websocket_connect("/ws/node") as ws2:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5241}})
        assert ws1.receive_json()["type"] == "auth_ok"
        ws2.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5242}})
        assert ws2.receive_json()["type"] == "auth_ok"

        # 连接保持在线，但把 n2 禁用：在线不等于有效
        assert client.patch(
            f"/api/nodes/{n2}", json={"enabled": False}, headers=h,
        ).status_code == 200
        assert client.get(f"/api/groups/{gid}", headers=h).json()["online_node_count"] == 1

        r = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        }).json()
        assert r["targets"] == 1
        assert ws1.receive_json()["cmd"] == "strategy_start"

    page = client.get(f"/api/groups/{gid}/signals", headers=h).json()
    assert page["items"][0]["node_ids"] == [n1]


def test_strategy_signal_appears_in_events_with_model(client):
    """信号事件流应带上处理模型，便于在事件页区分两条链路。"""
    h = auth_headers(client)
    _mk_group(client, h, name="事件流组")
    client.post("/webhook", json={
        "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
    })

    items = client.get(
        "/api/events/signals", params={"page_size": 20}, headers=h,
    ).json()["items"]
    strategy = [x for x in items if x["model"] == "strategy"]
    assert len(strategy) == 1
    assert strategy[0]["symbol"] == "XAUUSD"
    assert strategy[0]["dispatch_mode"] == "group"


def test_purge_trade_logs_clears_tables_keeps_config(client):
    """清空交易记录：运行表清空（含限价监听日志），分组/策略配置与审计保留。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5261, "清空节点")
    g = _mk_group(client, h, name="清空交易记录组", node_ids=[n1])
    gid = g["group_id"]
    strategy_id = g["strategy_id"]

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5261}})
        assert ws1.receive_json()["type"] == "auth_ok"
        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws1.receive_json()
        ws1.send_json({"type": "trade_result", "data": {
            "signal_id": start["signal_id"], "magic": start["magic"],
            "symbol": "XAUUSD", "success": True, "order": 99001, "price": 2400.0,
        }})
        _wait_task_status(client, h, gid, "running")
        ws1.send_json({"type": "strategy_finished", "data": {
            "task_id": start["task_id"], "magic": start["magic"], "status": "done",
        }})
        _wait_task_status(client, h, gid, "done")

    assert client.get(f"/api/groups/{gid}/signals", headers=h).json()["total"] >= 1
    assert client.get("/api/events/signals", headers=h).json()["total"] >= 1

    assert client.post("/api/console/purge-trade-logs", json={}).status_code == 401
    bad = client.post(
        "/api/console/purge-trade-logs", json={"confirm": "wrong"}, headers=h,
    )
    assert bad.status_code == 400

    ok = client.post(
        "/api/console/purge-trade-logs",
        json={"confirm": "清空交易记录"},
        headers=h,
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["total_deleted"] >= 1
    assert body["deleted"]["signal_history"] >= 1
    assert body["deleted"]["group_signal_task"] >= 1
    assert "limit_watch_log" in body["deleted"]

    assert client.get(f"/api/groups/{gid}/signals", headers=h).json()["total"] == 0
    assert client.get("/api/events/signals", headers=h).json()["total"] == 0
    # 配置保留
    assert client.get(f"/api/groups/{gid}", headers=h).status_code == 200
    assert client.get(f"/api/strategies/{strategy_id}", headers=h).status_code == 200
    assert client.get(f"/api/nodes/{n1}", headers=h).status_code == 200
    # 操作本身写入审计
    audits = client.get("/api/audits", params={"page_size": 50}, headers=h).json()["items"]
    assert any(a["action"] == "purge_trade_logs" for a in audits)


# =====================================================================
# 7. 分组趋势风控
# =====================================================================
def _rising_bars(count: int = 200, start: float = 100.0, step: float = 1.0) -> list[dict]:
    closes = [start + i * step for i in range(count)]
    return [
        {"time": 1_700_000_000 + i * 900, "open": c, "high": c + 0.5, "low": c - 0.5, "close": c}
        for i, c in enumerate(closes)
    ]


def _falling_bars(count: int = 200, start: float = 300.0, step: float = 1.0) -> list[dict]:
    closes = [start - i * step for i in range(count)]
    return [
        {"time": 1_700_000_000 + i * 900, "open": c, "high": c + 0.5, "low": c - 0.5, "close": c}
        for i, c in enumerate(closes)
    ]


def _stub_probe(monkeypatch, *, bars=None, error: str | None = None) -> list[dict]:
    """用固定 K 线替代向节点问行情；收集 fetch 参数便于断言。"""
    from app import market_probe

    market_probe.reset()
    calls: list[dict] = []

    async def fake_fetch(node_id, symbol, timeframe, count):
        calls.append({
            "node_id": node_id, "symbol": symbol,
            "timeframe": timeframe, "count": count,
        })
        if error:
            raise market_probe.ProbeError(error)
        quote_mid = float((bars or [{}])[-1].get("close") or 100.0)
        return {
            "symbol": symbol, "timeframe": timeframe,
            "bars": bars or [], "quote": {"mid": quote_mid},
            "fetched_at": time.time(), "cached": False,
        }

    monkeypatch.setattr(market_probe, "fetch", fake_fetch)
    return calls


def test_patch_group_trend_risk_enabled(client):
    h = auth_headers(client)
    gid = _mk_group(client, h, name="趋势风控开关组", strategy_id=None)["group_id"]
    assert client.get(f"/api/groups/{gid}", headers=h).json()["trend_risk_enabled"] is False

    r = client.patch(f"/api/groups/{gid}", json={"trend_risk_enabled": True}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["trend_risk_enabled"] is True
    assert client.get(f"/api/groups/{gid}", headers=h).json()["trend_risk_enabled"] is True


def test_signal_concurrent_defaults_off_and_is_audited(client):
    """信号并发默认关闭；打开后写入操作审计的前后快照（需绑定趋势策略）。"""
    h = auth_headers(client)
    sty = _mk_trend_strategy(client, h, name="并发审计趋势")
    g = _mk_group(client, h, name="并发默认关组", strategy_id=sty["strategy_id"])
    gid = g["group_id"]
    assert g["signal_concurrent_enabled"] is False

    r = client.patch(
        f"/api/groups/{gid}", json={"signal_concurrent_enabled": True}, headers=h,
    )
    assert r.status_code == 200, r.text
    assert r.json()["signal_concurrent_enabled"] is True

    logs = client.get("/api/audits", params={"page_size": 50}, headers=h).json()["items"]
    upd = next(x for x in logs if x["action"] == "update_group" and x["target"] == gid)
    assert upd["before"]["signal_concurrent_enabled"] is False
    assert upd["after"]["signal_concurrent_enabled"] is True


def test_poll_mode_forces_signal_concurrent_off(client):
    """轮询创建或改成轮询时，信号并发一律存成关闭。"""
    h = auth_headers(client)
    created = _mk_group(
        client, h, name="轮询清并发组", strategy_id=None,
        dispatch_mode="poll", signal_concurrent_enabled=True,
    )
    assert created["dispatch_mode"] == "poll"
    assert created["signal_concurrent_enabled"] is False

    gid = _mk_group(
        client, h, name="切轮询关并发组",
        strategy_id=_mk_trend_strategy(client, h, name="轮询并发趋势")["strategy_id"],
        signal_concurrent_enabled=True,
    )["group_id"]
    assert client.get(f"/api/groups/{gid}", headers=h).json()["signal_concurrent_enabled"] is True
    out = client.patch(
        f"/api/groups/{gid}", json={"dispatch_mode": "poll"}, headers=h,
    ).json()
    assert out["dispatch_mode"] == "poll"
    assert out["signal_concurrent_enabled"] is False


def _mk_grid_strategy(client, headers, name: str = "网格策略实例", symbol: str = "XAUUSD") -> dict:
    from app.strategy_templates import RULE_TYPE_GRID, TEMPLATE_3_ID
    r = client.post(
        "/api/strategies",
        json={
            "template_id": TEMPLATE_3_ID, "name": name, "symbol": symbol,
            "rules": [{
                "type": RULE_TYPE_GRID, "status": 1,
                "price_lower": 100.0, "price_upper": 110.0,
                "grid_count": 10, "grid_mode": "arithmetic",
                "grid_side": "long", "lot_per_grid": 0.01,
            }],
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_signal_concurrent_only_for_grid_or_trend_strategy(client):
    """信号并发只允许绑定网格 / 趋势策略的分组：未绑定与加仓策略一律 400。"""
    h = auth_headers(client)

    gid = _mk_group(client, h, name="无策略并发组", strategy_id=None)["group_id"]
    r = client.patch(
        f"/api/groups/{gid}", json={"signal_concurrent_enabled": True}, headers=h,
    )
    assert r.status_code == 400
    assert "信号并发" in r.json()["detail"]

    plain = _mk_strategy(client, h, name="加仓策略实例")
    r = client.post(
        "/api/groups",
        json={
            "name": "加仓并发组", "strategy_id": plain["strategy_id"],
            "signal_concurrent_enabled": True,
        },
        headers=h,
    )
    assert r.status_code == 400
    assert "信号并发" in r.json()["detail"]

    gid2 = _mk_group(client, h, name="加仓补开组", strategy_id=plain["strategy_id"])["group_id"]
    r = client.patch(
        f"/api/groups/{gid2}", json={"signal_concurrent_enabled": True}, headers=h,
    )
    assert r.status_code == 400
    assert "信号并发" in r.json()["detail"]

    grid = _mk_grid_strategy(client, h, name="可并发网格")
    g = _mk_group(
        client, h, name="网格并发组", strategy_id=grid["strategy_id"],
        signal_concurrent_enabled=True,
    )
    assert g["signal_concurrent_enabled"] is True

    trend = _mk_trend_strategy(client, h, name="可并发趋势")
    g = _mk_group(
        client, h, name="趋势并发组", strategy_id=trend["strategy_id"],
        signal_concurrent_enabled=True,
    )
    assert g["signal_concurrent_enabled"] is True


def test_signal_concurrent_auto_off_when_rebound_off_grid_trend(client):
    """已开并发的分组换绑到加仓策略时自动关闭；换绑同时显式要求打开则 400。"""
    h = auth_headers(client)
    trend = _mk_trend_strategy(client, h, name="待换绑趋势")
    plain = _mk_strategy(client, h, name="换入加仓策略")
    gid = _mk_group(
        client, h, name="换绑关并发组", strategy_id=trend["strategy_id"],
        signal_concurrent_enabled=True,
    )["group_id"]

    out = client.patch(
        f"/api/groups/{gid}", json={"strategy_id": plain["strategy_id"]}, headers=h,
    )
    assert out.status_code == 200, out.text
    assert out.json()["signal_concurrent_enabled"] is False

    r = client.patch(
        f"/api/groups/{gid}",
        json={"strategy_id": trend["strategy_id"], "signal_concurrent_enabled": True},
        headers=h,
    )
    assert r.status_code == 200, r.text
    assert r.json()["signal_concurrent_enabled"] is True

    r = client.patch(
        f"/api/groups/{gid}",
        json={"strategy_id": plain["strategy_id"], "signal_concurrent_enabled": True},
        headers=h,
    )
    assert r.status_code == 400
    assert "信号并发" in r.json()["detail"]


def _mk_trend_strategy(client, headers, name: str = "趋势策略实例", symbol: str = "XAUUSD") -> dict:
    from app.strategy_templates import TEMPLATE_2_ID
    r = client.post(
        "/api/strategies",
        json={"template_id": TEMPLATE_2_ID, "name": name, "symbol": symbol},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_patch_group_limit_watch_only_for_trend_strategy(client):
    h = auth_headers(client)
    gid = _mk_group(client, h, name="非趋势监听组")["group_id"]
    r = client.patch(f"/api/groups/{gid}", json={"limit_watch_enabled": True}, headers=h)
    assert r.status_code == 400
    assert "趋势策略" in r.json()["detail"]

    sty = _mk_trend_strategy(client, h, name="可监听趋势")
    gid2 = _mk_group(client, h, name="趋势监听组", strategy_id=sty["strategy_id"])["group_id"]
    r = client.patch(
        f"/api/groups/{gid2}",
        json={"limit_watch_enabled": True, "limit_watch_keyword": "  SIGNAL  "},
        headers=h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["limit_watch_enabled"] is True
    assert body["limit_watch_keyword"] == "SIGNAL"

    empty = client.patch(
        f"/api/groups/{gid2}", json={"limit_watch_keyword": "  "}, headers=h,
    )
    assert empty.status_code == 200
    assert empty.json()["limit_watch_keyword"] == ""


def test_limit_watch_auto_off_when_unbinding_trend(client):
    h = auth_headers(client)
    sty = _mk_trend_strategy(client, h, name="将被换绑")
    gid = _mk_group(client, h, name="换绑关监听", strategy_id=sty["strategy_id"])["group_id"]
    assert client.patch(
        f"/api/groups/{gid}", json={"limit_watch_enabled": True}, headers=h,
    ).status_code == 200
    other = _mk_strategy(client, h, name="模版一策略")
    r = client.patch(
        f"/api/groups/{gid}", json={"strategy_id": other["strategy_id"]}, headers=h,
    )
    assert r.status_code == 200, r.text
    assert r.json()["limit_watch_enabled"] is False


def test_member_limit_watch_report_switch(client):
    """成员上报默认关；显式列表打开；替换成员时新节点默认关、留下的保留；非趋势清掉。"""
    h = auth_headers(client)
    a = _mk_node(client, h, 5411, "上报甲")
    b = _mk_node(client, h, 5412, "上报乙")
    c = _mk_node(client, h, 5413, "上报丙")
    sty = _mk_trend_strategy(client, h, name="上报趋势")
    created = _mk_group(
        client, h, name="上报开关组", strategy_id=sty["strategy_id"],
        node_ids=[a, b], limit_watch_enabled=True, limit_watch_node_ids=[a],
    )
    gid = created["group_id"]
    by_id = {n["node_id"]: n for n in created["nodes"]}
    assert by_id[a]["limit_watch_report"] is True
    assert by_id[b]["limit_watch_report"] is False

    kept = client.patch(f"/api/groups/{gid}", json={"node_ids": [a, c]}, headers=h)
    assert kept.status_code == 200, kept.text
    by_id = {n["node_id"]: n for n in kept.json()["nodes"]}
    assert [n["node_id"] for n in kept.json()["nodes"]] == [a, c]
    assert by_id[a]["limit_watch_report"] is True
    assert by_id[c]["limit_watch_report"] is False

    named = client.patch(f"/api/groups/{gid}", json={"remark": "只改备注"}, headers=h)
    assert named.status_code == 200
    by_id = {n["node_id"]: n for n in named.json()["nodes"]}
    assert by_id[a]["limit_watch_report"] is True
    assert by_id[c]["limit_watch_report"] is False

    flipped = client.patch(
        f"/api/groups/{gid}",
        json={"limit_watch_node_ids": [c]},
        headers=h,
    )
    assert flipped.status_code == 200, flipped.text
    by_id = {n["node_id"]: n for n in flipped.json()["nodes"]}
    assert by_id[a]["limit_watch_report"] is False
    assert by_id[c]["limit_watch_report"] is True

    plain = _mk_strategy(client, h, name="非趋势清空上报")
    cleared = client.patch(
        f"/api/groups/{gid}", json={"strategy_id": plain["strategy_id"]}, headers=h,
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["limit_watch_enabled"] is False
    assert all(n["limit_watch_report"] is False for n in cleared.json()["nodes"])


def test_limit_watch_logs_rejected_appear_in_group_list(client):
    """不合格触发单落库监听日志，分组列表与分页接口都能读到。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5291, "监听日志节点")
    sty = _mk_trend_strategy(client, h, name="监听日志趋势")
    g = _mk_group(
        client, h, name="监听日志组", strategy_id=sty["strategy_id"],
        node_ids=[n1], limit_watch_enabled=True, limit_watch_node_ids=[n1],
    )
    gid = g["group_id"]
    assert g["limit_watch_enabled"] is True
    assert g["limit_watch_logs"] == []
    assert client.get("/api/groups/grp_missing/limit-watch-logs", headers=h).status_code == 404
    empty = client.get(f"/api/groups/{gid}/limit-watch-logs", headers=h)
    assert empty.status_code == 200
    assert empty.json()["total"] == 0

    items = []
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5291}})
        assert ws.receive_json()["type"] == "auth_ok"
        ws.send_json({"type": "account", "data": {
            "account": {"login": 5291, "balance": 1000, "equity": 1000},
            "positions": [],
            "orders": [{
                "ticket": 77001,
                "symbol": "XAUUSD",
                "type": "BUY",
                "pending_kind": "limit",
                "volume": 0.1,
                "price_open": 2390.0,
                "sl": 0,
                "tp": 0,
                "magic": 0,
                "comment": "open limit here",
            }],
        }})
        for _ in range(80):
            page = client.get(f"/api/groups/{gid}/limit-watch-logs", headers=h).json()
            items = page.get("items") or []
            if items:
                break
            time.sleep(0.03)
    assert items, "expected rejected limit_watch log"
    assert items[0]["event"] == "rejected"
    assert "止损" in (items[0].get("message") or "")

    listed = client.get("/api/groups", headers=h).json()
    hit = next(x for x in listed if x["group_id"] == gid)
    assert hit["limit_watch_logs"]
    assert hit["limit_watch_logs"][0]["event"] == "rejected"


def test_trend_risk_off_does_not_probe(client, monkeypatch):
    """开关关闭时开仓不受趋势门禁影响，也不去问节点行情。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5301)
    gid = _mk_group(
        client, h, name="风控关闭组", node_ids=[n1], trend_risk_enabled=False,
    )["group_id"]
    calls = _stub_probe(monkeypatch, bars=_rising_bars())

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5301}})
        assert ws1.receive_json()["type"] == "auth_ok"
        r = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        assert r.status_code == 200, r.text
        assert ws1.receive_json()["cmd"] == "strategy_start"

    assert calls == []
    page = client.get(f"/api/groups/{gid}/signals", headers=h).json()
    assert page["items"][0]["dispatches"][0]["status"] in ("sent", "opened", "running")


def test_trend_risk_allows_buy_on_bullish(client, monkeypatch):
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5302)
    _mk_group(client, h, name="顺势放行组", node_ids=[n1], trend_risk_enabled=True)
    calls = _stub_probe(monkeypatch, bars=_rising_bars())

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5302}})
        assert ws1.receive_json()["type"] == "auth_ok"
        r = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        assert r.status_code == 200, r.text
        assert ws1.receive_json()["cmd"] == "strategy_start"

    assert len(calls) == 1
    assert calls[0]["symbol"] == "XAUUSD"
    assert calls[0]["node_id"]


def test_trend_risk_blocks_buy_on_bearish(client, monkeypatch):
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5303)
    gid = _mk_group(
        client, h, name="逆势拦截组", node_ids=[n1], trend_risk_enabled=True,
    )["group_id"]
    _stub_probe(monkeypatch, bars=_falling_bars())

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5303}})
        assert ws1.receive_json()["type"] == "auth_ok"
        r = client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["tasks"][0]["status"] == "skipped"
        assert "趋势风控" in (body["tasks"][0].get("reason") or "")
        assert "均有进行中的任务" not in (body["tasks"][0].get("reason") or "")

    page = client.get(f"/api/groups/{gid}/signals", headers=h).json()
    assert page["total"] == 1
    item = page["items"][0]
    assert "趋势风控" in (item.get("skip_reason") or "")
    assert "均有进行中的任务" not in (item.get("skip_reason") or "")
    d = item["dispatches"][0]
    assert d["status"] == "skipped"
    assert "趋势风控" in (d.get("skip_reason") or "")
    assert "BUY" in (d.get("skip_reason") or "")


def test_trend_risk_blocks_on_probe_error(client, monkeypatch):
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5304)
    gid = _mk_group(
        client, h, name="探针失败组", node_ids=[n1], trend_risk_enabled=True,
    )["group_id"]
    _stub_probe(monkeypatch, error="节点当前离线，无法读取行情")

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5304}})
        assert ws1.receive_json()["type"] == "auth_ok"
        r = client.post("/webhook", json={
            "action": "sell", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert "趋势风控" in (body["tasks"][0].get("reason") or "")
        assert "读取行情失败" in (body["tasks"][0].get("reason") or "")

    item = client.get(f"/api/groups/{gid}/signals", headers=h).json()["items"][0]
    assert "读取行情失败" in (item.get("skip_reason") or "")
    assert "均有进行中的任务" not in (item.get("skip_reason") or "")
    d = item["dispatches"][0]
    assert d["status"] == "skipped"
    assert "读取行情失败" in (d.get("skip_reason") or "")


def test_trend_risk_close_bypasses_gate(client, monkeypatch):
    """CLOSE 绕过趋势风控：即使探针失败也能下发 strategy_stop。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5305)
    gid = _mk_group(
        client, h, name="CLOSE绕过组", node_ids=[n1], trend_risk_enabled=True,
    )["group_id"]
    # 开仓阶段顺势放行
    _stub_probe(monkeypatch, bars=_rising_bars())

    with client.websocket_connect("/ws/node") as ws1:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5305}})
        assert ws1.receive_json()["type"] == "auth_ok"
        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws1.receive_json()
        assert start["cmd"] == "strategy_start"
        ws1.send_json({"type": "trade_result", "data": {
            "signal_id": start["signal_id"], "magic": start["magic"],
            "symbol": "XAUUSD", "success": True, "order": 1,
        }})
        _wait_task_status(client, h, gid, "running")

        # 之后探针一律失败：CLOSE 仍须能停
        _stub_probe(monkeypatch, error="故意失败")
        client.post("/webhook", json={
            "action": "close", "symbol": "XAUUSD", "model": "strategy",
        })
        stop = ws1.receive_json()
        assert stop["cmd"] == "strategy_stop"
        assert stop["dispatch_id"] == start["dispatch_id"]


def test_close_node_all_stops_strategy_then_sends_close(client):
    """总览全平：先对该节点所有策略子任务下发 strategy_stop，再下发 close。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5281)
    n2 = _mk_node(client, h, 5282)
    gid = _mk_group(
        client, h, name="全平终止组", dispatch_mode="sync", node_ids=[n1, n2],
    )["group_id"]

    with client.websocket_connect("/ws/node") as ws1, \
            client.websocket_connect("/ws/node") as ws2:
        ws1.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5281}})
        assert ws1.receive_json()["type"] == "auth_ok"
        ws2.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5282}})
        assert ws2.receive_json()["type"] == "auth_ok"

        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start1 = ws1.receive_json()
        start2 = ws2.receive_json()
        for ws, cmd in ((ws1, start1), (ws2, start2)):
            ws.send_json({"type": "trade_result", "data": {
                "signal_id": cmd["signal_id"], "magic": cmd["magic"],
                "symbol": "XAUUSD", "success": True, "order": 1,
            }})
        _wait_task_status(client, h, gid, "running")

        r = client.post(f"/api/nodes/{n1}/close", json={"target": "all"}, headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["strategies"]["stopped"] == 1
        assert r.json()["strategies"]["forced"] == 0

        got = [ws1.receive_json(), ws1.receive_json()]
        cmds = [m.get("cmd") for m in got]
        assert cmds == ["strategy_stop", "close"]
        assert got[0]["reason"] == "manual_close_all"
        assert got[0]["magic"] == start1["magic"]
        assert got[1]["close_target"] == "all"

        page = client.get(f"/api/groups/{gid}/signals", headers=h).json()
        by_node = {x["node_id"]: x for x in page["items"][0]["dispatches"]}
        assert by_node[n1]["status"] == "closing"
        assert by_node[n2]["status"] in ("opened", "running")

        for ws, start in ((ws1, start1), (ws2, start2)):
            ws.send_json({"type": "strategy_finished", "data": {
                "task_id": start["task_id"], "magic": start["magic"], "status": "done",
            }})


def test_close_node_ticket_does_not_stop_strategy(client):
    """按订单平仓不能顺带停掉该节点上的策略任务。"""
    h = auth_headers(client)
    token = _node_token(client, h)
    n1 = _mk_node(client, h, 5283)
    gid = _mk_group(client, h, name="单票平仓组", node_ids=[n1])["group_id"]

    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": token, "mt5_login": 5283}})
        assert ws.receive_json()["type"] == "auth_ok"
        client.post("/webhook", json={
            "action": "buy", "symbol": "XAUUSD", "volume": 0.1, "model": "strategy",
        })
        start = ws.receive_json()
        ws.send_json({"type": "trade_result", "data": {
            "signal_id": start["signal_id"], "magic": start["magic"],
            "symbol": "XAUUSD", "success": True, "order": 1,
        }})
        _wait_task_status(client, h, gid, "running")

        r = client.post(
            f"/api/nodes/{n1}/close",
            json={"target": "ticket", "ticket": 42},
            headers=h,
        )
        assert r.status_code == 200, r.text
        assert r.json()["strategies"]["total"] == 0
        cmd = ws.receive_json()
        assert cmd["cmd"] == "close"
        assert cmd["close_target"] == "ticket"

        page = client.get(f"/api/groups/{gid}/signals", headers=h).json()
        assert page["items"][0]["dispatches"][0]["status"] in ("opened", "running")

