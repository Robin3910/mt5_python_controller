"""节点侧跨券商品种解析：别名组、粘性绑定、歧义拒绝与按组平仓。"""
from types import SimpleNamespace

import mt5_client as mc


def _client() -> mc.MT5Client:
    client = mc.MT5Client(42, "", "S1", path=r"C:\MT5\terminal64.exe")
    client.connected = True
    return client


class _FakeMt5:
    def __init__(self, names: set[str]):
        self.names = set(names)

    def symbol_info(self, name: str):
        return SimpleNamespace(visible=True) if name in self.names else None

    def symbol_select(self, name: str, visible: bool = True) -> bool:
        return True

    def symbols_get(self):
        return [SimpleNamespace(name=name) for name in sorted(self.names)]


def _configure(client: mc.MT5Client, monkeypatch, names: set[str], aliases: list[str]):
    monkeypatch.setattr(mc, "mt5", _FakeMt5(names))
    client.connected = True
    client.apply_symbol_groups({
        "groups": [{"canonical": "BTCUSD", "aliases": aliases}],
    })


def test_resolve_alias_when_broker_only_has_btcust(monkeypatch):
    client = _client()
    _configure(client, monkeypatch, {"BTCUST"}, ["BTCUST"])

    assert client.resolve_symbol("BTCUSD") == "BTCUST"
    assert client.symbol_bindings() == {"BTCUSD": "BTCUST"}


def test_sticky_binding_survives_newly_added_exact_symbol(monkeypatch):
    client = _client()
    _configure(client, monkeypatch, {"BTCUST"}, ["BTCUST"])
    assert client.resolve_symbol("BTCUSD") == "BTCUST"

    # 券商后来补齐了 BTCUSD，已绑定持仓仍走 BTCUST，避免平仓目标漂移。
    monkeypatch.setattr(mc, "mt5", _FakeMt5({"BTCUST", "BTCUSD"}))
    assert client.resolve_symbol("BTCUSD") == "BTCUST"
    assert client.symbol_bindings() == {"BTCUSD": "BTCUST"}


def test_binding_restored_from_hub(monkeypatch):
    client = _client()
    _configure(client, monkeypatch, {"BTCUST", "BTCUSD"}, ["BTCUST"])
    client.apply_symbol_bindings({"BTCUSD": "BTCUST"})

    assert client.resolve_symbol("BTCUSD") == "BTCUST"


def test_hub_bindings_merge_with_local(monkeypatch):
    client = _client()
    _configure(client, monkeypatch, {"BTCUST"}, ["BTCUST"])
    assert client.resolve_symbol("BTCUSD") == "BTCUST"

    client.apply_symbol_bindings({"ETHUSD": "ETHUSDT"})

    assert client.symbol_bindings() == {
        "BTCUSD": "BTCUST",
        "ETHUSD": "ETHUSDT",
    }


def test_exact_symbol_preferred_when_both_exist(monkeypatch):
    client = _client()
    _configure(client, monkeypatch, {"BTCUST", "BTCUSD"}, ["BTCUST"])

    assert client.resolve_symbol("BTCUSD") == "BTCUSD"
    assert client.symbol_bindings() == {"BTCUSD": "BTCUSD"}


def test_ambiguous_alias_group_refuses_to_guess(monkeypatch):
    client = _client()
    _configure(client, monkeypatch, {"BTCUST", "BTCUSDT"}, ["BTCUST", "BTCUSDT"])

    assert client.resolve_symbol("BTCUSD") is None
    assert client.symbol_bindings() == {}


def test_reverse_direction_alias(monkeypatch):
    """带单是 BTCUST、本券商只有 BTCUSD 时也应按同组切换。"""
    client = _client()
    _configure(client, monkeypatch, {"BTCUSD"}, ["BTCUST"])

    assert client.resolve_symbol("BTCUST") == "BTCUSD"
    assert client.symbol_bindings() == {"BTCUSD": "BTCUSD"}


def test_inventory_reports_only_configured_alias_members(monkeypatch):
    client = _client()
    _configure(client, monkeypatch, {"BTCUST", "ETHUSD"}, ["BTCUST"])

    assert client.symbol_inventory() == {"BTCUSD": ["BTCUST"]}


def test_legacy_prefix_fallback_without_alias_group(monkeypatch):
    client = _client()
    monkeypatch.setattr(mc, "mt5", _FakeMt5({"BTCUSDT"}))
    client.connected = True

    assert client.resolve_symbol("BTCUSD") == "BTCUSDT"


def test_close_symbol_closes_all_alias_members(monkeypatch):
    client = _client()
    client.apply_symbol_groups({
        "groups": [{"canonical": "BTCUSD", "aliases": ["BTCUST"]}],
    })
    positions = [
        {"ticket": 11, "symbol": "BTCUST", "type": "BUY", "volume": 0.1, "magic": 1},
        {"ticket": 22, "symbol": "BTCUSD", "type": "BUY", "volume": 0.1, "magic": 1},
        {"ticket": 33, "symbol": "ETHUSD", "type": "BUY", "volume": 0.1, "magic": 1},
    ]
    client.pending_orders = lambda: []
    client.positions = lambda: list(positions)
    client.close_position = lambda pos, **kw: {
        "success": True, "ticket": pos["ticket"], "symbol": pos["symbol"], "action": "CLOSE",
    }

    res = client.close_symbol("BTCUSD")

    assert res["success"] is True
    assert sorted(r["ticket"] for r in res["results"]) == [11, 22]


def test_close_symbol_uses_binding_after_group_removed(monkeypatch):
    client = _client()
    _configure(client, monkeypatch, {"BTCUST"}, ["BTCUST"])
    assert client.resolve_symbol("BTCUSD") == "BTCUST"
    client.apply_symbol_groups({"groups": []})
    positions = [
        {"ticket": 11, "symbol": "BTCUST", "type": "BUY", "volume": 0.1, "magic": 1},
        {"ticket": 22, "symbol": "ETHUSD", "type": "BUY", "volume": 0.1, "magic": 1},
    ]
    client.pending_orders = lambda: []
    client.positions = lambda: list(positions)
    client.close_position = lambda pos, **kw: {
        "success": True, "ticket": pos["ticket"], "symbol": pos["symbol"], "action": "CLOSE",
    }

    res = client.close_symbol("BTCUSD")

    assert res["success"] is True
    assert [r["ticket"] for r in res["results"]] == [11]
