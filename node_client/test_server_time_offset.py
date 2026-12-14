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


def test_broker_offset_follows_european_dst():
    from datetime import datetime, timezone
    import mt5_client as mc

    def at(text: str) -> float:
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()

    # 2026：3 月最后一个周日 = 3/29，10 月最后一个周日 = 10/25，01:00 UTC 切换
    assert mc.broker_offset_sec(at("2026-01-15T12:00:00")) == 2 * 3600
    assert mc.broker_offset_sec(at("2026-03-29T00:59:59")) == 2 * 3600
    assert mc.broker_offset_sec(at("2026-03-29T01:00:00")) == 3 * 3600
    assert mc.broker_offset_sec(at("2026-07-01T00:00:00")) == 3 * 3600
    assert mc.broker_offset_sec(at("2026-10-25T00:59:59")) == 3 * 3600
    assert mc.broker_offset_sec(at("2026-10-25T01:00:00")) == 2 * 3600
    assert mc.broker_offset_sec(at("2026-12-31T23:59:59")) == 2 * 3600


def test_last_sunday_utc():
    from datetime import datetime
    import mt5_client as mc

    assert mc._last_sunday_utc(2026, 3) == datetime(2026, 3, 29)
    assert mc._last_sunday_utc(2026, 10) == datetime(2026, 10, 25)
    assert mc._last_sunday_utc(2024, 3) == datetime(2024, 3, 31)


def test_server_time_offset_is_calendar_based_without_ticks(monkeypatch):
    """不再依赖 tick 报价：休市 / 刚重连也能给出确定偏移。"""
    from datetime import datetime, timezone
    import mt5_client as mc

    client = mc.MT5Client(1, "", "")
    summer = datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp()
    winter = datetime(2026, 1, 15, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(mc.time, "time", lambda: summer)
    assert client.server_time_offset_sec() == 3 * 3600
    monkeypatch.setattr(mc.time, "time", lambda: winter)
    assert client.server_time_offset_sec() == 2 * 3600
