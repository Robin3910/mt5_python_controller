"""**手动触发自动分组**：拆桶下发 + 逐分组结果。

背景：自动路由规则的匹配依赖**信号级**的周期与类型，而手动触发的信号体默认
不带这两个维度 → 维度缺失 = 不命中 → 「自动（按规则）」的分组在手动触发时
永远收不到信号。

本模块覆盖：

1. **纯函数层**：`derive_combo` / `plan_auto_dispatch` 的推导与占位语义；
2. **端到端**：手动触发能真正下发到自动分组，且**每个分组恰好一次**
   （重复下发 = 重复开仓）；
3. **回归**：`auto_mock=false`、CLOSE、直连分组不受影响。
"""
import pathlib

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.redis_store import RedisStore
from tests.test_helpers import (
    auth_headers,
    drop_test_db,
    reset_test_db,
    seed_default_filters,
)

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
    drop_test_db(_TEST_DB)


# ---------------------------------------------------------------------------
# 纯函数层：组合推导
# ---------------------------------------------------------------------------
def _rule(**over) -> dict:
    base = {
        "rule_id": "r1", "name": "测试规则", "enabled": True,
        "signal_types": [], "timeframes": [], "directions": [],
        "type_by_timeframe": {},
        "group_ids": ["g1"], "priority": 100,
    }
    base.update(over)
    return base


def test_derive_combo_flat_conditions():
    """扁平形态：tf 取 timeframes 首项，类型取 signal_types 首项。"""
    from app.signal_route_rules import derive_combo

    assert derive_combo(_rule(timeframes=["M15"], signal_types=["ob"])) == ("M15", "ob")


def test_derive_combo_empty_conditions():
    """条件全空 = 不限制 → 两个维度都留空。"""
    from app.signal_route_rules import derive_combo

    assert derive_combo(_rule()) == (None, None)


def test_derive_combo_expands_business_group():
    """业务分类「结构分析」必须展开成具体类型码 —— 分类本身不是类型码。

    直接把「结构分析」当 signal_type 填进信号，永远匹配不上规则。
    """
    from app.signal_route_rules import derive_combo

    tf, st = derive_combo(_rule(signal_types=["结构分析"]))
    assert tf is None
    assert st in ("ob", "fvg", "pdz")


def test_derive_combo_type_map():
    """映射形态：tf 必须是 map 的 key，类型取该 key 的白名单。"""
    from app.signal_route_rules import derive_combo

    assert derive_combo(_rule(type_by_timeframe={"M1": ["ob"]})) == ("M1", "ob")
    assert derive_combo(_rule(type_by_timeframe={"M1": ["fvg"], "M5": ["ob"]})) == ("M1", "fvg")


def test_derive_combo_type_map_empty_array_means_no_type():
    """白名单为空数组 = 该周期不限类型 → 类型留空（周期仍要带）。"""
    from app.signal_route_rules import derive_combo

    assert derive_combo(_rule(type_by_timeframe={"M1": []})) == ("M1", None)


# ---------------------------------------------------------------------------
# 纯函数层：预演与占位
# ---------------------------------------------------------------------------
def test_plan_buckets_are_disjoint():
    """**桶与桶之间不能有公共分组** —— 重复下发 = 重复开仓。"""
    from app.signal_route_rules import plan_auto_dispatch

    rules = [
        _rule(rule_id="r1", timeframes=["M15"], group_ids=["g1", "g2"], priority=10),
        _rule(rule_id="r2", timeframes=["M30"], group_ids=["g2", "g3"], priority=20),
    ]
    plan = plan_auto_dispatch(rules, ["g1", "g2", "g3"], "BUY")
    seen: set[str] = set()
    for bucket in plan.buckets:
        assert not (seen & set(bucket.group_ids))
        seen |= set(bucket.group_ids)
    assert seen == {"g1", "g2", "g3"}


def test_plan_priority_takes_group_first():
    """priority 小的规则先挑走分组。"""
    from app.signal_route_rules import plan_auto_dispatch

    rules = [
        _rule(rule_id="low", timeframes=["M15"], group_ids=["g1"], priority=900),
        _rule(rule_id="high", timeframes=["M30"], group_ids=["g1"], priority=1),
    ]
    plan = plan_auto_dispatch(rules, ["g1"], "BUY")
    assert len(plan.buckets) == 1
    assert plan.buckets[0].rule_id == "high"
    assert plan.buckets[0].timeframe == "M30"


def test_plan_direction_mismatch_leaves_group_unserved():
    """方向不符 → 不占位（留给后面的规则），没有规则能服务就是未覆盖。"""
    from app.signal_route_rules import plan_auto_dispatch

    rules = [_rule(directions=["BUY"], group_ids=["g1"])]
    plan = plan_auto_dispatch(rules, ["g1"], "SELL")
    assert plan.buckets == []
    assert plan.unserved[0][0] == "g1"
    assert "方向" in plan.unserved[0][1]


def test_plan_disabled_rule_is_skipped():
    from app.signal_route_rules import plan_auto_dispatch

    rules = [_rule(enabled=False, group_ids=["g1"])]
    plan = plan_auto_dispatch(rules, ["g1"], "BUY")
    assert plan.buckets == []
    assert plan.unserved[0][0] == "g1"


def test_plan_without_rules_reports_no_rule():
    from app.signal_route_rules import plan_auto_dispatch

    plan = plan_auto_dispatch([], ["g1"], "BUY")
    assert plan.buckets == []
    assert "没有可用的自动路由规则" in plan.unserved[0][1]


def test_plan_only_covers_candidates():
    """规则里的分组不在候选集里 → 不该被它服务。"""
    from app.signal_route_rules import plan_auto_dispatch

    rules = [_rule(group_ids=["g1", "g9"])]
    plan = plan_auto_dispatch(rules, ["g1"], "BUY")
    assert plan.buckets[0].group_ids == ["g1"]
    assert plan.unserved == []


# ---------------------------------------------------------------------------
# 端到端
# ---------------------------------------------------------------------------
def _mk_strategy(client, headers, name: str, symbol: str = "XAUUSD") -> dict:
    from app.strategy_templates import TEMPLATE_1_ID
    r = client.post(
        "/api/strategies",
        json={"template_id": TEMPLATE_1_ID, "name": name, "symbol": symbol},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _mk_group(client, headers, *, name: str, symbol: str = "XAUUSD", **body) -> dict:
    payload = {"name": name, "enabled": True, "dispatch_mode": "sync", "node_ids": []}
    payload.update(body)
    if "strategy_id" not in payload:
        sty = _mk_strategy(client, headers, name=f"策略-{name}", symbol=symbol)
        payload["strategy_id"] = sty["strategy_id"]
    r = client.post("/api/groups", json=payload, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def _make_auto(client, headers, *, name: str, **rule_body) -> dict:
    """建一个自动分组并配一条指向它的自动路由规则。"""
    g = _mk_group(client, headers, name=name)
    client.patch(
        f"/api/groups/{g['group_id']}", json={"signal_source": "auto"}, headers=headers,
    )
    payload = {"name": f"规则-{name}", "group_ids": [g["group_id"]]}
    payload.update(rule_body)
    r = client.post("/api/signal-center/route-rules", json=payload, headers=headers)
    assert r.status_code == 200, r.text
    return g


def _manual(client, headers, **body) -> dict:
    payload = {"symbol": "XAUUSD", "action": "BUY", "volume": 0.1, "model": "strategy"}
    payload.update(body)
    r = client.post("/api/console/manual-signal", json=payload, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_manual_trigger_reaches_auto_group(client):
    """**手动触发能下发到「自动（按规则）」的分组** —— 本次改动的核心。"""
    h = auth_headers(client)
    seed_default_filters(client)
    g = _make_auto(client, h, name="自动组", signal_types=["ob"], timeframes=["M15"])

    body = _manual(client, h)
    assert body["status"] == "accepted", body
    plan = {p["group_id"]: p for p in body["plan"]}
    assert g["group_id"] in plan
    assert plan[g["group_id"]]["action"] == "sent"
    assert plan[g["group_id"]]["mode"] == "auto"


def test_manual_trigger_splits_into_multiple_buckets(client):
    """两个自动分组要求不同的 tf → 拆成两条信号，各自命中。"""
    h = auth_headers(client)
    seed_default_filters(client)
    g1 = _make_auto(client, h, name="M15组", signal_types=["ob"], timeframes=["M15"])
    g2 = _make_auto(client, h, name="M30组", signal_types=["fvg"], timeframes=["M30"])

    body = _manual(client, h)
    assert body["status"] == "accepted", body
    assert len(body["buckets"]) == 2, body["buckets"]

    plan = {p["group_id"]: p for p in body["plan"]}
    assert plan[g1["group_id"]]["action"] == "sent"
    assert plan[g2["group_id"]]["action"] == "sent"
    assert plan[g1["group_id"]]["tf"] == "M15"
    assert plan[g2["group_id"]]["tf"] == "M30"


def test_manual_trigger_group_ids_do_not_overlap(client):
    """**每个分组在本次触发里只出现一次** —— 重复下发 = 重复开仓。"""
    h = auth_headers(client)
    seed_default_filters(client)
    _make_auto(client, h, name="M15组", signal_types=["ob"], timeframes=["M15"])
    _make_auto(client, h, name="M30组", signal_types=["fvg"], timeframes=["M30"])

    body = _manual(client, h)
    gids = [p["group_id"] for p in body["plan"]]
    assert len(gids) == len(set(gids))

    # 桶之间也不能有公共分组
    all_gids: list[str] = []
    for bucket in body["buckets"]:
        all_gids.extend(bucket["group_ids"])
    assert len(all_gids) == len(set(all_gids))


def test_manual_trigger_direct_group_still_works(client):
    """直连分组照旧收到信号（零行为变化）。"""
    h = auth_headers(client)
    seed_default_filters(client)
    g = _mk_group(client, h, name="直连组")

    body = _manual(client, h)
    assert body["status"] == "accepted", body
    plan = {p["group_id"]: p for p in body["plan"]}
    assert plan[g["group_id"]]["action"] == "sent"
    assert plan[g["group_id"]]["mode"] == "direct"


def test_manual_trigger_mixed_direct_and_auto(client):
    """直连 + 自动同时在场 → 直连走自己的桶，自动走规则桶，互不干扰。"""
    h = auth_headers(client)
    seed_default_filters(client)
    direct = _mk_group(client, h, name="直连组")
    auto = _make_auto(client, h, name="自动组", signal_types=["ob"], timeframes=["M15"])

    body = _manual(client, h)
    plan = {p["group_id"]: p for p in body["plan"]}
    assert plan[direct["group_id"]]["mode"] == "direct"
    assert plan[auto["group_id"]]["mode"] == "auto"
    assert plan[direct["group_id"]]["action"] == "sent"
    assert plan[auto["group_id"]]["action"] == "sent"


def test_manual_trigger_auto_group_without_rule_is_reported(client):
    """自动分组没有可用规则 → 明确报出原因，不是「静默没发」。"""
    h = auth_headers(client)
    seed_default_filters(client)
    g = _mk_group(client, h, name="无规则自动组")
    client.patch(
        f"/api/groups/{g['group_id']}", json={"signal_source": "auto"}, headers=h,
    )

    body = _manual(client, h)
    plan = {p["group_id"]: p for p in body["plan"]}
    assert plan[g["group_id"]]["action"] == "skipped"
    assert "规则" in (plan[g["group_id"]]["reason"] or "")


def test_manual_trigger_direction_mismatch_is_reported(client):
    """规则只收 BUY，本次触发 SELL → 该分组明确报出原因。"""
    h = auth_headers(client)
    seed_default_filters(client)
    g = _make_auto(client, h, name="只多组", signal_types=["ob"], directions=["BUY"])

    body = _manual(client, h, action="SELL")
    plan = {p["group_id"]: p for p in body["plan"]}
    assert plan[g["group_id"]]["action"] == "skipped"
    assert "方向" in (plan[g["group_id"]]["reason"] or "")


def test_manual_trigger_auto_mock_off_keeps_old_behavior(client):
    """auto_mock=false → 自动分组不接收（与改动前一致）。"""
    h = auth_headers(client)
    seed_default_filters(client)
    g = _make_auto(client, h, name="自动组", signal_types=["ob"], timeframes=["M15"])

    body = _manual(client, h, auto_mock=False)
    # 旧行为：没有 plan，自动分组拿不到信号
    assert not body.get("plan")
    assert body.get("groups", 0) == 0
    assert g["group_id"] not in (body.get("auto_groups") or [])


def test_manual_trigger_close_is_unchanged(client):
    """CLOSE 不参与拆分（平仓在规则判定之前就返回了）。"""
    h = auth_headers(client)
    seed_default_filters(client)
    _make_auto(client, h, name="自动组", signal_types=["ob"], timeframes=["M15"])

    body = _manual(client, h, action="CLOSE", volume=None)
    # CLOSE 没有进行中的任务 → 拒收 / 无匹配，行为与改动前一致
    assert body["status"] in ("rejected", "accepted")
    assert not body.get("plan")


def test_manual_trigger_type_map_group_is_reached(client):
    """映射形态规则（M1 只收 OB）也能被手动触发命中。"""
    h = auth_headers(client)
    seed_default_filters(client)
    g = _make_auto(client, h, name="映射组", type_by_timeframe={"M1": ["ob"]})

    body = _manual(client, h)
    plan = {p["group_id"]: p for p in body["plan"]}
    assert plan[g["group_id"]]["action"] == "sent"
    assert plan[g["group_id"]]["tf"] == "M1"
    assert plan[g["group_id"]]["signal_type"] == "ob"


def test_manual_trigger_response_keeps_legacy_shape(client):
    """**响应保持与单条信号同构** —— `tasks` / `mode` / `auto_groups` 不能丢。

    前端「未下发原因」提示读 `tasks[].reason`，其它调用方（交易页、
    权限用例）读 `mode` 与 `auto_groups`。
    """
    h = auth_headers(client)
    seed_default_filters(client)
    _make_auto(client, h, name="自动组", signal_types=["ob"], timeframes=["M15"])

    body = _manual(client, h)
    assert body["model"] == "strategy"
    assert body["mode"] == "group"
    assert isinstance(body["tasks"], list)
    assert isinstance(body["auto_groups"], list)
    # tasks 里带 group_id（与单条信号同构）
    assert all("group_id" in t for t in body["tasks"])
