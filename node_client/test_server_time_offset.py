"""券商 MT5 服务器时区偏移推断。"""
from mt5_client import infer_server_time_offset


def test_infer_offset_ic_markets_gmt3():
    now = 1786893918.8
    tick = now + 10796.18  # BTCUSD tick.time 比真实 UTC 快约 3 小时
    assert infer_server_time_offset([tick], now) == 3 * 3600


def test_infer_offset_skips_stale_weekend_fx():
    now = 1786893918.8
    stale = now - 39.47 * 3600  # 周日看到的周五收盘 EURUSD
    assert infer_server_time_offset([stale], now) is None


def test_infer_offset_utc_broker_is_zero():
    now = 1_000.0
    assert infer_server_time_offset([now + 2], now) == 0


def test_infer_offset_preserves_half_and_quarter_hour_timezones():
    now = 1_800_000_000
    for offset in [19800, 20700, -12600]:
        assert infer_server_time_offset([now + offset - 5], now) == offset


def test_infer_offset_uses_fresh_when_mixed_with_stale():
    now = 1_000.0
    stale = now - 20 * 3600
    fresh = now + 2 * 3600 + 30
    assert infer_server_time_offset([stale, fresh], now) == 2 * 3600


def test_infer_offset_empty():
    assert infer_server_time_offset([], 1_000.0) is None


def test_live_crypto_with_three_closed_markets_keeps_broker_time(monkeypatch):
    from types import SimpleNamespace
    import mt5_client as mc

    now = 1_800_000_000
    offset = 3 * 3600
    quotes = {symbol: now + offset - 4 * 3600 for symbol in mc._OFFSET_PROBE_SYMBOLS}
    quotes["BTCUSD"] = now + offset
    terminal = SimpleNamespace(
        symbol_info=lambda symbol: SimpleNamespace(visible=True),
        symbol_info_tick=lambda symbol: SimpleNamespace(time=quotes[symbol]),
        symbols_get=lambda: [],
    )
    monkeypatch.setattr(mc, "mt5", terminal)
    monkeypatch.setattr(mc.time, "time", lambda: now)
    client = mc.MT5Client(1, "", "")
    client.ensure = lambda: None
    # 首次读到的报价可能全是上次停盘留下的，先建立基线。
    assert client.server_time_offset_sec() is None
    now += 61
    quotes["BTCUSD"] = now + offset
    assert client.server_time_offset_sec() == offset
    now += 3600  # 所有市场暂停报价，不能把停盘时间误算成时区变化
    assert client.server_time_offset_sec() == offset
    now += 61
    quotes["BTCUSD"] = now + offset - 3600
    assert client.server_time_offset_sec() == offset - 3600


def test_clock_probe_recovers_on_suffix_symbol_after_closed_market(monkeypatch):
    from types import SimpleNamespace
    import mt5_client as mc

    now = 1_800_000_000
    tick = now - 5 * 3600
    instrument = SimpleNamespace(name="EURUSD.c", visible=True, custom=False, time=tick)
    monkeypatch.setattr(mc, "mt5", SimpleNamespace(
        symbol_info=lambda name: instrument if name == instrument.name else None,
        symbols_get=lambda: [instrument],
        symbol_info_tick=lambda name: SimpleNamespace(time=tick) if name == instrument.name else None,
    ))
    monkeypatch.setattr(mc.time, "time", lambda: now)
    client = mc.MT5Client(1, "", "")
    client.ensure = lambda: None
    assert client.server_time_offset_sec() is None
    now += 61
    assert client.server_time_offset_sec() is None
    now += 61
    tick = now
    assert client.server_time_offset_sec() == 0


def test_market_watch_recovers_while_preferred_symbols_remain_closed(monkeypatch):
    from types import SimpleNamespace
    import mt5_client as mc

    now = 1_800_000_000
    closed = now - 3600
    index = SimpleNamespace(name="INDEX.cash", visible=True, custom=False, time=now - 18000)
    terminal = SimpleNamespace(symbol_info=lambda name: SimpleNamespace(visible=True),
                               symbol_info_tick=lambda name: SimpleNamespace(time=closed),
                               symbols_get=lambda: [index])
    monkeypatch.setattr(mc, "mt5", terminal)
    monkeypatch.setattr(mc.time, "time", lambda: now)
    client = mc.MT5Client(1, "", "")
    client.ensure = lambda: None
    assert client.server_time_offset_sec() is None
    now += 61
    index.time = now - 18000
    assert client.server_time_offset_sec() == -18000
