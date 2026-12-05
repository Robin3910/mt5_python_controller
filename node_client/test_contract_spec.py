"""合约规格标定与交叉校验的测试。

覆盖的真实事故（GTCGlobalSA 的 BTCUSD.C）：
- 券商手填 `trade_tick_value = 0.001`，隐含 1 手 = 0.1 BTC；
- 真实合约是 1 手 = 10 BTC（每 $1 波动 $10），差 100 倍；
- 于是以损定量按 $713.51/手 算出 3 手，实际一手止损要亏 $71,351。

修复靠三件事：
1. `order_calc_profit` 标定 tick_value（不依赖历史成交）；
2. contract_size 与 tick_value 交叉校验，规格自相矛盾时告警；
3. 保证金闸门在开仓前拦住开不出来的仓位。
"""
import math
from types import SimpleNamespace

import pytest

import contract_spec
import margin_guard
import mt5_client


# ---------------------------------------------------------------------------
# 交叉校验
# ---------------------------------------------------------------------------

def test_cross_check_passes_when_specs_agree():
    # 1 手 = 10 BTC，tick_size=0.01 → 每 tick 值 0.1 → 隐含 1 手 = 10 个标的
    spec = {
        "contract_size": 10.0,
        "tick_size": 0.01,
        "tick_value": 0.1,
        "tick_value_source": "calibrated",
    }
    result = contract_spec.cross_check_spec(spec)
    assert result["ok"] is True
    assert result["ratio"] == pytest.approx(1.0)


def test_cross_check_catches_100x_mismatch():
    """券商手填值差 100 倍时必须判为不一致。"""
    spec = {
        "contract_size": 10.0,
        "tick_size": 0.01,
        "tick_value": 0.001,   # 隐含 1 手 = 0.1 个标的，与 contract_size=10 差 100 倍
        "tick_value_source": "broker",
    }
    result = contract_spec.cross_check_spec(spec)
    assert result["ok"] is False
    assert "100 倍" in result["reason"]
    assert result["ratio"] == pytest.approx(0.01)


def test_cross_check_tolerates_small_rounding():
    """券商规格常有取整误差，差一点点不该报警。"""
    spec = {
        "contract_size": 100.0,
        "tick_size": 0.01,
        "tick_value": 1.005,   # 与 1.0 差 0.5%
    }
    assert contract_spec.cross_check_spec(spec)["ok"] is True


def test_cross_check_incomplete_spec_is_not_ok():
    result = contract_spec.cross_check_spec({"contract_size": 0, "tick_size": 0, "tick_value": 0})
    assert result["ok"] is False
    assert "不完整" in result["reason"]


def test_cross_check_handles_garbage_input():
    assert contract_spec.cross_check_spec(None)["ok"] is False
    assert contract_spec.cross_check_spec({"contract_size": "abc"})["ok"] is False


# ---------------------------------------------------------------------------
# 名义价值
# ---------------------------------------------------------------------------

def test_notional_per_lot_uses_contract_size():
    """BTCUSD.C：1 手 = 10 BTC，$44,000 时 1 手名义 $440,000。"""
    assert contract_spec.notional_per_lot(10.0, 44000.0) == pytest.approx(440000.0)
    # 0.01 手 = 0.1 BTC ≈ $4,400
    assert contract_spec.notional_per_lot(10.0, 44000.0) * 0.01 == pytest.approx(4400.0)


def test_notional_per_lot_guards_bad_input():
    assert contract_spec.notional_per_lot(0, 44000.0) == 0.0
    assert contract_spec.notional_per_lot(10.0, 0) == 0.0
    assert contract_spec.notional_per_lot(-1.0, 100.0) == 0.0


def test_notional_check_requires_matching_currency():
    """币种不同则名义价值不可换算（需要汇率），只报不可用。"""
    spec = {"contract_size": 10.0}
    out = contract_spec.notional_check(
        spec, price=44000.0, volume=0.01,
        account_currency="USD", symbol_currency="BTC",
    )
    assert out["notional_available"] is False
    assert out["notional"] == 0.0

    out2 = contract_spec.notional_check(
        spec, price=44000.0, volume=0.01,
        account_currency="USD", symbol_currency="USD",
    )
    assert out2["notional_available"] is True
    assert out2["notional"] == pytest.approx(4400.0)


# ---------------------------------------------------------------------------
# 保证金闸门
# ---------------------------------------------------------------------------

def test_margin_gate_blocks_when_over_limit():
    """所需保证金超过可用保证金 40% 就该拦下。"""
    out = margin_guard.margin_gate(required_margin=5000.0, free_margin=10000.0)
    assert out["ok"] is False
    assert out["limit"] == pytest.approx(4000.0)
    assert out["ratio"] == pytest.approx(0.5)
    assert "保证金" in out["reason"]


def test_margin_gate_allows_under_limit():
    out = margin_guard.margin_gate(required_margin=3000.0, free_margin=10000.0)
    assert out["ok"] is True
    assert out["ratio"] == pytest.approx(0.3)


def test_margin_gate_passes_when_unreadable():
    """读不到保证金是「不知道」，不是「保证金不够」——放行。"""
    assert margin_guard.margin_gate(None, 10000.0)["ok"] is True
    assert margin_guard.margin_gate(5000.0, None)["ok"] is True
    assert margin_guard.margin_gate(None, None)["ok"] is True


def test_margin_gate_blocks_zero_free_margin():
    out = margin_guard.margin_gate(required_margin=1.0, free_margin=0.0)
    assert out["ok"] is False
    assert "可用保证金" in out["reason"]


def test_margin_gate_threshold_is_forty_percent():
    assert margin_guard.DEFAULT_MARGIN_RATIO == 0.40
    # 刚好 40% 放行，超过一点点就拦
    assert margin_guard.margin_gate(4000.0, 10000.0)["ok"] is True
    assert margin_guard.margin_gate(4001.0, 10000.0)["ok"] is False


def test_scale_down_to_margin_respects_step_and_min():
    # 需 5000，占可用 10000 的 50% → 上限 4000 → 手数压到 0.8 倍
    scaled = margin_guard.scale_down_to_margin(
        3.0, required_margin=5000.0, free_margin=10000.0,
        volume_step=0.01, volume_min=0.01,
    )
    assert scaled == pytest.approx(2.4)
    # 压到不足最小手数 → 0（宁可不按这个数开）
    assert margin_guard.scale_down_to_margin(
        0.02, required_margin=5000.0, free_margin=1000.0,
        volume_step=0.01, volume_min=0.01,
    ) == 0.0


def test_scale_down_keeps_lot_when_within_limit():
    assert margin_guard.scale_down_to_margin(
        3.0, required_margin=1000.0, free_margin=10000.0,
    ) == 3.0


# ---------------------------------------------------------------------------
# order_calc_profit 标定
# ---------------------------------------------------------------------------

class _FakeMT5:
    """最小可用的 MetaTrader5 替身，只实现标定用到的几个调用。"""

    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1

    def __init__(self, *, profit=None, tick=(44000.0, 44000.1)):
        self._profit = profit
        self._tick = tick
        self.calls: list[tuple] = []
        self.last_error_code = 0

    def symbol_info(self, _sym):
        return SimpleNamespace(
            point=0.01, digits=2,
            trade_tick_size=0.01, trade_tick_value=0.001,
            trade_contract_size=10.0,
            volume_min=0.01, volume_step=0.01, volume_max=100.0,
            trade_stops_level=0, currency="USD", visible=True,
        )

    def symbol_info_tick(self, _sym):
        return SimpleNamespace(ask=self._tick[0], bid=self._tick[1])

    def order_calc_profit(self, action, sym, volume, p_open, p_close):
        self.calls.append((action, sym, volume, p_open, p_close))
        if self._profit is None:
            return None
        return self._profit

    def last_error(self):
        return self.last_error_code


def _client_with(fake) -> mt5_client.MT5Client:
    client = mt5_client.MT5Client(1, "", "Demo")
    client.ensure = lambda: None
    client.resolve_symbol = lambda symbol: symbol
    return client


def test_symbol_spec_calibrates_tick_value_from_order_calc_profit(monkeypatch):
    """1 手、1 个 tick 赚 0.1 → 每手每 tick 值 0.1（不是券商填的 0.001）。"""
    fake = _FakeMT5(profit=0.1)
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)

    spec = client.symbol_spec("BTCUSD.C")

    assert spec["tick_value_source"] == "calibrated"
    assert spec["tick_value"] == pytest.approx(0.1)
    assert spec["contract_size"] == pytest.approx(10.0)
    # 标定用的是 1 手、1 个 tick
    action, sym, volume, p_open, p_close = fake.calls[0]
    assert volume == 1.0
    assert p_close - p_open == pytest.approx(0.01)


def test_symbol_spec_falls_back_to_broker_value_when_calibration_fails(monkeypatch):
    """标定失败（断连/休市）退回券商值，并标出来源供调用方告警。"""
    fake = _FakeMT5(profit=None)
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)

    spec = client.symbol_spec("BTCUSD.C")

    assert spec["tick_value_source"] == "broker"
    assert spec["tick_value"] == pytest.approx(0.001)


def test_symbol_spec_flags_cross_check_failure(monkeypatch):
    """退回券商值且与 contract_size 矛盾时，交叉校验必须报出来。"""
    fake = _FakeMT5(profit=None)
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)

    spec = client.symbol_spec("BTCUSD.C")

    assert spec["cross_check_ok"] is False
    assert spec["cross_check_reason"]


def test_symbol_spec_cross_check_ok_after_calibration(monkeypatch):
    fake = _FakeMT5(profit=0.1)
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)

    spec = client.symbol_spec("BTCUSD.C")

    assert spec["cross_check_ok"] is True


def test_calibrated_tick_value_scales_lot_size_by_100x(monkeypatch):
    """回归防护：标定后每手止损亏损放大 100 倍，手数相应缩小 100 倍。

    真实事故的算式：止损距离 7135.1，tick_size 0.01。
    - 券商填的 tick_value=0.001 → 每手亏 713.51 → 5000/713.51 = 3 手
    - 标定后的 tick_value=0.1  → 每手亏 71351 → 5000/71351 = 0.07 手
    """
    fake = _FakeMT5(profit=0.1)
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)
    spec = client.symbol_spec("BTCUSD.C")

    sl_distance = 7135.1
    broker_loss = sl_distance / spec["tick_size"] * 0.001
    calibrated_loss = sl_distance / spec["tick_size"] * spec["tick_value"]
    assert broker_loss == pytest.approx(713.51)
    assert calibrated_loss == pytest.approx(71351.0)
    assert calibrated_loss / broker_loss == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# calc_margin
# ---------------------------------------------------------------------------

def test_calc_margin_returns_none_when_unavailable(monkeypatch):
    fake = _FakeMT5(profit=0.1)
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)

    # 没有 order_calc_margin 的终端 → None（不是 0）
    assert client.calc_margin("BTCUSD.C", "BUY", 0.01) is None


def test_calc_margin_uses_order_calc_margin(monkeypatch):
    fake = _FakeMT5(profit=0.1)
    fake.order_calc_margin = lambda action, sym, volume, price: 123.45
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)

    assert client.calc_margin("BTCUSD.C", "BUY", 0.01) == pytest.approx(123.45)


def test_calc_margin_rejects_bad_volume(monkeypatch):
    fake = _FakeMT5(profit=0.1)
    fake.order_calc_margin = lambda action, sym, volume, price: 1.0
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)

    assert client.calc_margin("BTCUSD.C", "BUY", 0) is None
    assert client.calc_margin("BTCUSD.C", "BUY", -1) is None


def test_calc_margin_returns_none_when_terminal_reports_none(monkeypatch):
    fake = _FakeMT5(profit=0.1)
    fake.order_calc_margin = lambda action, sym, volume, price: None
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)

    assert client.calc_margin("BTCUSD.C", "BUY", 0.01) is None


def test_calc_margin_rejects_non_finite(monkeypatch):
    fake = _FakeMT5(profit=0.1)
    fake.order_calc_margin = lambda action, sym, volume, price: float("nan")
    monkeypatch.setattr(mt5_client, "mt5", fake)
    client = _client_with(fake)

    assert client.calc_margin("BTCUSD.C", "BUY", 0.01) is None


def test_margin_gate_math_is_consistent():
    """闸门阈值与缩手数用的是同一个 40%。"""
    free = 10000.0
    req = 5000.0
    out = margin_guard.margin_gate(req, free)
    assert out["ok"] is False
    assert out["limit"] == pytest.approx(free * margin_guard.DEFAULT_MARGIN_RATIO)
    scaled = margin_guard.scale_down_to_margin(
        3.0, req, free, volume_step=0.01, volume_min=0.01,
    )
    # 缩完之后占用刚好落在上限内
    assert scaled * (req / 3.0) <= out["limit"] + 1e-6
    assert math.isclose(scaled, 2.4)
