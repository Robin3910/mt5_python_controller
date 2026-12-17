"""跨券商品种别名组：配置校验与分发规则接入。"""
import pytest

from app import group_rules, rules, symbol_aliases


@pytest.fixture(autouse=True)
def _reset_aliases():
    symbol_aliases.configure([])
    yield
    symbol_aliases.configure([])


def _configure_btc():
    symbol_aliases.configure({
        "groups": [{"canonical": "BTCUSD", "aliases": ["BTCUST", "BTC/USD.m"]}],
    })


def test_normalize_and_group_members():
    cfg = symbol_aliases.configure({
        "groups": [{"canonical": "btc/usd", "aliases": ["BTCUST"]}],
    })
    assert cfg == {"groups": [{"canonical": "BTCUSD", "aliases": ["BTCUST"]}]}
    assert symbol_aliases.canonical_symbol("BTCUST") == "BTCUSD"
    assert symbol_aliases.members_for("BTCUST") == ("BTCUSD", "BTCUST")


def test_same_symbol_uses_explicit_group():
    _configure_btc()
    assert symbol_aliases.same_symbol("BTCUSD", "BTCUST")
    assert not symbol_aliases.same_symbol("BTCUSD", "ETHUSD")


def test_cross_group_duplicate_is_rejected():
    with pytest.raises(ValueError):
        symbol_aliases.configure({
            "groups": [
                {"canonical": "BTCUSD", "aliases": ["BTCUST"]},
                {"canonical": "BTCUSDT", "aliases": ["BTCUST"]},
            ],
        })


def test_rules_symbol_match_understands_alias_group():
    _configure_btc()
    assert rules.symbol_match("BTCUSD", "BTCUST")
    assert rules.symbol_match("XAUUSD", "XAUUSD.m")  # 历史前缀兼容不丢


def test_node_symbol_config_matches_alias():
    _configure_btc()
    node = {"filters": {"BTCUST": {"lot_mode": "fixed", "lot": 0.2}}}
    assert rules.node_has_symbol_config(node, "BTCUSD")
    assert rules.resolve_volume(node, 0.5, {}, "BTCUSD") == 0.2


def test_position_gate_blocks_across_aliases():
    _configure_btc()
    ok, reason = rules.position_gate(
        "BUY", False, [{"symbol": "BTCUST"}], "BTCUSD", "symbol",
    )
    assert ok is False
    assert reason is not None and "BTCUSD" in reason


def test_group_rules_symbol_match_understands_alias_group():
    _configure_btc()
    assert group_rules.symbol_match("BTCUSD", "BTCUST")
