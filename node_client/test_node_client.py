"""Tests for the node client protocol logic using a fake websocket + mock MT5."""
import asyncio
import json
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

import node_client as nc
from mt5_client import trade_allowed_from_terminal


def test_trade_allowed_from_terminal_is_the_algo_button():
    assert trade_allowed_from_terminal(None) is None
    assert trade_allowed_from_terminal(object()) is None
    assert trade_allowed_from_terminal(type("Info", (), {"trade_allowed": False})()) is False
    assert trade_allowed_from_terminal(type("Info", (), {"trade_allowed": 1})()) is True


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self._q: asyncio.Queue = asyncio.Queue()

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        return await self._q.get()

    def feed(self, obj: dict) -> None:
        self._q.put_nowait(json.dumps(obj))


def _node():
    n = nc.NodeClient()
    n.loop = asyncio.get_running_loop()
    return n


@pytest.mark.parametrize("offset", [0, 7200, -10800])
async def test_deals_wait_for_offset_and_retry_from_saved_cursor(tmp_path, monkeypatch, offset):
    node = _node()
    await node._exec(node.mt5.connect)
    ws = FakeWS()
    path = tmp_path / "cursor.json"
    cursor = nc.DealCursor(1, path)
    cursor.load()
    start = cursor.since_ts
    rows = [{"deal_id": 1, "time": start + 3600, "server_time_offset": 0},
            {"deal_id": 2, "time": start + 3601}]
    monkeypatch.setattr(node.mt5, "history_deals_since",
                        lambda since, floor: [r for r in rows if r["deal_id"] > floor])
    monkeypatch.setattr(node.mt5, "server_time_offset_sec", lambda: None)
    assert await node._collect_deals(ws, cursor) == 0
    assert not ws.sent
    resumed = nc.DealCursor(1, path)
    resumed.load()
    assert (resumed.since_ts, resumed.last_deal_id) == (start, 0)
    monkeypatch.setattr(node.mt5, "server_time_offset_sec", lambda: offset)
    assert await node._collect_deals(ws, resumed) == 2
    assert ws.sent[0]["data"]["account"]["server_time_offset"] == offset
    assert ws.sent[0]["data"]["deals"] == rows
    assert await node._collect_deals(ws, resumed) == 0


async def test_deals_with_individual_offsets_need_no_batch_offset(tmp_path, monkeypatch):
    node = _node()
    await node._exec(node.mt5.connect)
    ws = FakeWS()
    cursor = nc.DealCursor(1, tmp_path / "cursor.json")
    cursor.load()
    row = {"deal_id": 1, "time": cursor.since_ts + 7200, "server_time_offset": 0}
    monkeypatch.setattr(node.mt5, "history_deals_since", lambda since, floor: [row])
    monkeypatch.setattr(node.mt5, "server_time_offset_sec", lambda: None)
    assert await node._collect_deals(ws, cursor) == 1
    assert ws.sent[0]["data"]["deals"] == [row]
    assert cursor.last_deal_id == 1


async def test_authenticate_ok():
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()
    ws.feed({
        "type": "auth_ok",
        "data": {"node_id": "nd_x", "watch_symbols": ["btcust", "XAUUSD"]},
    })
    assert await n._authenticate(ws) is True
    assert ws.sent[0]["type"] == "auth"
    assert ws.sent[0]["data"]["token"] == "test-token"
    assert ws.sent[0]["data"]["mt5_login"] == 90000001
    assert any(m["type"] == "hello" for m in ws.sent)
    assert n.hub_symbols == {"BTCUST", "XAUUSD"}
    assert n.node_id == "nd_x"
    assert n.status_snapshot()["node_id"] == "nd_x"


def test_status_snapshot_includes_cached_algo_switch():
    n = nc.NodeClient()
    n.loop = None
    n._algo_trading_allowed = False
    assert n.status_snapshot()["algo_trading_allowed"] is False


@pytest.mark.parametrize(
    "connected, account", [(False, {}), (True, {}), (True, {"login": 54321}), (True, {"login": "bad"})],
)
async def test_dashboard_run_stops_before_hub_status_ws_or_trades(monkeypatch, connected, account):
    monkeypatch.setattr(nc.settings, "dashboard_expected_mt5_login", 90000001)
    n = _node()
    monkeypatch.setattr(n.mt5, "connect", lambda: connected)
    monkeypatch.setattr(n.mt5, "account_info", lambda: account)
    hub = MagicMock()
    ws = AsyncMock()
    trade = MagicMock()
    monkeypatch.setattr(n, "_ensure_hub", hub)
    monkeypatch.setattr(n, "_connect_loop", ws)
    monkeypatch.setattr(n.mt5, "place_market_order", trade)
    with pytest.raises(RuntimeError, match="面板启动失败"):
        await n.run()
    hub.assert_not_called()
    ws.assert_not_called()
    trade.assert_not_called()
    assert n._status_server is None


async def test_dashboard_run_allows_matching_account(monkeypatch):
    monkeypatch.setattr(nc.settings, "dashboard_expected_mt5_login", 90000001)
    n = _node()
    hub = MagicMock()
    ws = AsyncMock()
    monkeypatch.setattr(n, "_ensure_hub", hub)
    monkeypatch.setattr(n, "_connect_loop", ws)
    await n.run()
    hub.assert_called_once()
    ws.assert_awaited_once()


def test_dashboard_constructor_cannot_switch_to_another_account(monkeypatch):
    monkeypatch.setattr(nc.settings, "dashboard_expected_mt5_login", 12345)
    with pytest.raises(RuntimeError, match="已授权账号"):
        nc.NodeClient(mt5_login=54321)


async def test_independent_connection_failure_keeps_existing_retry_behavior(monkeypatch):
    n = _node()
    monkeypatch.setattr(n.mt5, "connect", lambda: False)
    await n._connect_mt5()
    n._mt5_executor.shutdown(wait=False)


async def test_authenticate_reports_client_version():
    """后台靠鉴权首包里的 client_version 展示各节点实际运行版本。"""
    from version import get_version

    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()
    ws.feed({"type": "auth_ok", "data": {"node_id": "nd_x"}})
    assert await n._authenticate(ws) is True
    assert ws.sent[0]["data"]["client_version"] == get_version()


async def test_effective_watchlist_unions_sources():
    n = _node()
    n.apply_hub_symbols(["BTCUST"])
    wl = n.effective_watchlist([{"symbol": "AUDUSD"}])
    assert "BTCUST" in wl
    assert "AUDUSD" in wl
    assert "EURUSD" in wl  # from default WATCH_SYMBOLS in test env


async def test_snapshot_includes_hub_symbols():
    n = _node()
    await n._exec(n.mt5.connect)
    n.apply_hub_symbols(["BTCUST"])
    snap = await n._snapshot()
    assert "BTCUST" in snap["prices"]
    assert "EURUSD" in snap["prices"]


async def test_handle_watch_symbols_updates():
    n = _node()
    ws = FakeWS()
    await n._handle(ws, {"type": "watch_symbols", "data": {"symbols": ["btcust", "ethusd"]}})
    assert n.hub_symbols == {"BTCUST", "ETHUSD"}


async def test_authenticate_fail():
    n = _node()
    ws = FakeWS()
    ws.feed({"type": "auth_fail", "data": {"reason": "invalid_token"}})
    assert await n._authenticate(ws) is False


async def test_open_emits_trade_result():
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()
    await n._handle(
        ws,
        {"cmd": "open", "signal_id": "s1", "action": "BUY", "symbol": "EURUSD",
         "volume": 0.1, "stop_loss": None, "take_profit": None, "comment": "", "magic": None},
    )
    tr = [m for m in ws.sent if m["type"] == "trade_result"]
    assert tr and tr[0]["data"]["success"] is True
    assert tr[0]["data"]["signal_id"] == "s1"
    assert tr[0]["data"]["symbol"] == "EURUSD"
    assert len(n.mt5.positions()) == 1


async def test_close_symbol_clears_position():
    n = _node()
    await n._exec(n.mt5.connect)
    await n._exec(n.mt5.place_market_order, "EURUSD", "BUY", 0.1)
    ws = FakeWS()
    await n._handle(
        ws,
        {"cmd": "close", "signal_id": "c1", "close_target": "symbol", "close_symbol": "EURUSD"},
    )
    tr = [m for m in ws.sent if m["type"] == "trade_result"][0]
    assert tr["data"]["success"] is True
    assert tr["data"]["symbol"] == "EURUSD"
    assert tr["data"]["action"] == "CLOSE"
    assert tr["data"]["detail"]
    assert len(n.mt5.positions()) == 0


async def test_close_ticket_includes_symbol():
    n = _node()
    await n._exec(n.mt5.connect)
    await n._exec(n.mt5.place_market_order, "EURUSD", "BUY", 0.1)
    ticket = n.mt5.positions()[0]["ticket"]
    ws = FakeWS()
    await n._handle(
        ws,
        {"cmd": "close", "signal_id": "c2", "close_target": "ticket", "close_ticket": ticket},
    )
    tr = [m for m in ws.sent if m["type"] == "trade_result"][0]
    assert tr["data"]["success"] is True
    assert tr["data"]["symbol"] == "EURUSD"
    assert tr["data"]["action"] == "CLOSE"
    assert str(ticket) in tr["data"]["detail"]


class _StopRecorder:
    def __init__(self) -> None:
        self.done = False
        self.reasons: list[str] = []
        self.cancel_batches: list[list[str]] = []

    def request_stop(self, reason: str = "stop_command", *, detail=None) -> None:
        self.reasons.append(reason)

    def request_cancel_pending(self, *, reason: str = "leader_cancelled") -> None:
        self.reasons.append(reason)

    def request_cancel_batches(self, *, comments: list[str], reason: str = "leader_partial_cancel") -> None:
        self.cancel_batches.append(list(comments))
        self.reasons.append(reason)


async def test_strategy_cancel_pending_dispatches_partial_batches():
    """部分撤单指令只撤指定档位，不触发全撤收口。"""
    n = _node()
    runner = _StopRecorder()
    n.runners[7] = runner

    await n._handle(FakeWS(), {
        "cmd": "strategy_cancel_pending", "task_id": 7,
        "magic": 900000007, "group_id": "g1", "signal_id": "s1",
        "partial": True, "cancel_comments": ["R3B1", "R3B2"],
        "reason": "leader_partial_cancel",
    })

    assert runner.cancel_batches == [["R3B1", "R3B2"]]
    assert runner.reasons == ["leader_partial_cancel"]


async def test_strategy_cancel_pending_without_partial_falls_back_to_full_cancel():
    """没有 partial/cancel_comments 时走原有全撤 + 收口路径。"""
    n = _node()
    runner = _StopRecorder()
    n.runners[7] = runner

    await n._handle(FakeWS(), {
        "cmd": "strategy_cancel_pending", "task_id": 7,
        "reason": "leader_cancelled",
    })

    assert runner.cancel_batches == []
    assert runner.reasons == ["leader_cancelled"]


async def test_close_all_stops_strategy_runners():
    """账户级全平必须先停监控，否则网格/限价会在清仓后又补仓。"""
    n = _node()
    await n._exec(n.mt5.connect)
    live = _StopRecorder()
    finished = _StopRecorder()
    finished.done = True
    n.runners[1] = live
    n.runners[2] = finished
    ws = FakeWS()
    await n._handle(ws, {"cmd": "close", "signal_id": "c3", "close_target": "all"})
    assert live.reasons == ["manual_close_all"]
    assert finished.reasons == []
    assert [m["type"] for m in ws.sent] == ["trade_result"]


async def test_close_symbol_does_not_stop_strategy_runners():
    n = _node()
    await n._exec(n.mt5.connect)
    rec = _StopRecorder()
    n.runners[1] = rec
    ws = FakeWS()
    await n._handle(
        ws,
        {"cmd": "close", "signal_id": "c4", "close_target": "symbol", "close_symbol": "EURUSD"},
    )
    assert rec.reasons == []


async def test_strategy_stop_without_runner_closes_by_magic():
    """服务端补发的终止指令：本地没有监控时按魔术号平掉残留持仓并回报。"""
    n = _node()
    await n._exec(n.mt5.connect)
    await n._exec(
        n.mt5.place_market_order, "XAUUSD", "BUY", 0.1, None, None, "", 900000123,
    )
    ws = FakeWS()

    await n._handle(ws, {
        "cmd": "strategy_stop", "task_id": 123, "magic": 900000123,
        "group_id": "g1", "signal_id": "s1", "symbol": "XAUUSD",
        "reason": "close_signal",
    })

    assert n.mt5.positions_by_magic(900000123) == []
    fin = [m for m in ws.sent if m["type"] == "strategy_finished"]
    assert len(fin) == 1
    assert fin[0]["data"]["status"] == "done"
    assert fin[0]["data"]["task_id"] == 123
    # 不回传累计单量，避免把服务端已有统计覆盖成 0
    assert "total_orders" not in fin[0]["data"]


async def test_strategy_stop_without_magic_is_ignored():
    """没有魔术号无从定位持仓，忽略而不是误平其它单。"""
    n = _node()
    await n._exec(n.mt5.connect)
    await n._exec(n.mt5.place_market_order, "EURUSD", "BUY", 0.1)
    ws = FakeWS()

    await n._handle(ws, {"cmd": "strategy_stop", "task_id": 404})

    assert len(n.mt5.positions()) == 1
    assert ws.sent == []


async def test_snapshot_shape():
    n = _node()
    await n._exec(n.mt5.connect)
    snap = await n._snapshot()
    # orders 是限价开仓的存活凭据：服务端对账少了它会在挂单成交前就收口任务
    assert set(snap.keys()) == {
        "account", "positions", "orders", "cancelled_orders", "prices", "quotes",
        "server_time_offset", "books_ok", "mt5_link", "mt5_link_at",
    }
    assert snap["orders"] == []
    assert snap["cancelled_orders"] == []
    assert snap["books_ok"] is True
    assert snap["server_time_offset"] == 0
    assert "EURUSD" in snap["prices"]
    assert "EURUSD" in snap["quotes"]
    assert set(snap["quotes"]["EURUSD"].keys()) == {"bid", "ask", "mid", "change"}
    assert snap["account"]["login"]
    # 链路状态随快照一起上报：服务端据此知道断联，不必等子任务失败才发现
    assert snap["mt5_link"] == "online"


async def test_snapshot_unreadable_positions_returns_none():
    """持仓读失败不得上报空仓，否则服务端会把任务误收口。"""
    n = _node()
    await n._exec(n.mt5.connect)

    def boom():
        raise RuntimeError("IPC timeout")

    n.mt5.positions = boom
    assert await n._snapshot() is None


async def test_snapshot_unreadable_orders_returns_none():
    n = _node()
    await n._exec(n.mt5.connect)

    def boom():
        raise RuntimeError("orders_get failed")

    n.mt5.pending_orders = boom
    assert await n._snapshot() is None


async def test_reporter_sends_degraded_snapshot_when_books_unreadable(monkeypatch):
    """账本读不到时要发降级快照，而不是什么都不发。

    断联时 positions/orders 恰恰读不到。不发就没法让服务端既收到
    「断联了」这个事实，节点的在线 TTL 也会断掉。
    降级快照带 books_ok=False，服务端会保留上次快照并跳过对账，
    不会把「读不到」当成「已平完」而错误收口任务。
    """
    n = _node()
    ws = FakeWS()
    n._check_login = lambda acct: None  # type: ignore[method-assign]

    async def fake_snap():
        return None

    n._snapshot = fake_snap  # type: ignore[method-assign]

    async def stop(_delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(nc.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await n._reporter(ws)

    accounts = [m for m in ws.sent if m["type"] == "account"]
    assert len(accounts) == 1
    data = accounts[0]["data"]
    assert data["books_ok"] is False
    assert data["mt5_link"] == "online"
    # 账本字段必须为空，不能伪装成「读到了空仓」
    assert data["positions"] == []
    assert data["orders"] == []


async def test_books_watch_resends_snapshot_when_orders_change(monkeypatch):
    """挂单集合一变就立刻补报快照 —— 缩短「主节点撤单 -> 跟单撤单」的延迟。

    常规上报间隔默认 5 秒；只靠它，主节点撤单后跟单节点的挂单最多要在盘上
    多留 5 秒。books_watch 用亚秒粒度盯挂单集合，变了就补发一份快照，
    并且走 fast 模式（增量撤单采集 + 跳过报价读取）。
    """
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()
    n._check_login = lambda acct: None  # type: ignore[method-assign]

    state = {"orders": [{"ticket": 11, "magic": 5}]}
    reads = {"n": 0}

    def pending_orders():
        """首轮读到 1 张挂单，之后读到 0 张（模拟用户撤单）。"""
        reads["n"] += 1
        return list(state["orders"]) if reads["n"] == 1 else []

    n.mt5.pending_orders = pending_orders

    fast_seen: list[bool] = []

    async def fake_snap(*, fast: bool = False):
        fast_seen.append(fast)
        return {
            "account": {"login": 90000001}, "positions": [], "orders": [],
            "quotes": {}, "prices": {}, "books_ok": True, "mt5_link": "online",
            "cancelled_orders": [],
        }

    n._snapshot = fake_snap  # type: ignore[method-assign]

    calls = {"n": 0}
    real_sleep = asyncio.sleep

    async def sleep_and_count(delay):
        calls["n"] += 1
        if calls["n"] > 3:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(nc.asyncio, "sleep", sleep_and_count)
    monkeypatch.setattr(nc.settings, "books_watch_interval", 0.2)
    with pytest.raises(asyncio.CancelledError):
        await n._books_watch(ws)

    accounts = [m for m in ws.sent if m["type"] == "account"]
    # 首轮只建基线（不补报），第二轮检测到变化才补报
    assert len(accounts) == 1, f"应补报 1 份快照，实际 {len(accounts)}"
    # 补报必须走 fast 模式：增量撤单采集 + 跳过报价读取，才能压低延迟
    assert fast_seen == [True], f"补报应走 fast 模式，实际 {fast_seen}"


async def test_books_watch_does_not_resend_when_read_fails(monkeypatch):
    """读挂单失败时不得补报：读不到不等于变了。

    补发空账本快照会让服务端把「没读到」当成「已平光」而错误收口任务。
    """
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()
    n._check_login = lambda acct: None  # type: ignore[method-assign]

    def boom():
        raise RuntimeError("orders_get failed")

    n.mt5.pending_orders = boom

    async def stop(_delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(nc.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await n._books_watch(ws)

    assert [m for m in ws.sent if m["type"] == "account"] == []


async def test_fast_snapshot_uses_incremental_cancel_read():
    """fast 补报：撤单采集必须走增量游标（back_sec=0），不回溯整个订单历史。

    不这么做的话，秒级补报每次都要重读几万条历史订单 —— 「主节点一撤、
    跟单马上撤」就卡在采集耗时上了。
    """
    n = _node()
    await n._exec(n.mt5.connect)
    calls: list[tuple] = []

    def cancelled_orders_since(since_ts, *, back_sec=None):
        calls.append((since_ts, back_sec))
        return []

    n.mt5.cancelled_orders_since = cancelled_orders_since

    await n._snapshot(fast=True)
    assert calls, "fast 快照应读取撤单历史"
    # 首次采集还没有游标 -> 走宽窗口（back_sec=None）
    assert calls[-1][1] is None, "首次采集应走宽窗口，保证不漏"

    # 建立游标后再采一次 -> 增量模式，不回溯
    n._cancelled_cursor = time.time() - 10
    await n._snapshot(fast=True)
    assert calls[-1][1] == 0, f"增量采集不应回溯历史，实际 back_sec={calls[-1][1]}"


async def test_incremental_cancel_advances_cursor_and_dedups():
    """增量采集：同一条撤单不重复上报，游标随最新撤单时间推进。"""
    n = _node()
    await n._exec(n.mt5.connect)
    rows = [
        {"ticket": 11, "magic": 5, "comment": "R3B1", "time": 1000.0},
        {"ticket": 12, "magic": 5, "comment": "R3B2", "time": 1010.0},
    ]
    n.mt5.cancelled_orders_since = lambda since_ts, **kw: list(rows)

    n._cancelled_cursor = 900.0
    fresh = await n._new_cancelled_orders(incremental=True)
    assert [r["ticket"] for r in fresh] == [11, 12]
    assert n._cancelled_cursor == 1010.0, "游标应推进到最新撤单时间"

    # 再采一次：已上报过的不再重复上报
    fresh2 = await n._new_cancelled_orders(incremental=True)
    assert fresh2 == [], f"同一批撤单不应重复上报，实际 {fresh2}"


async def test_cancel_history_uses_broker_clock_on_cold_start_and_rollback(monkeypatch):
    node = _node()
    await node._exec(node.mt5.connect)
    now = 1_800_000_000
    monkeypatch.setattr(nc.time, "time", lambda: now)
    offset = -8 * 3600
    monkeypatch.setattr(node.mt5, "server_time_offset_sec", lambda: offset)
    records = [{"ticket": 1, "time": now + offset}]

    def read(since, *, back_sec=None):
        start = since - (5 * 3600 if back_sec is None else back_sec)
        return [r for r in records if r["time"] >= start]

    monkeypatch.setattr(node.mt5, "cancelled_orders_since", read)
    assert [r["ticket"] for r in (await node._snapshot(fast=True))["cancelled_orders"]] == [1]
    offset -= 3600
    now += 60
    records.append({"ticket": 2, "time": now + offset})
    assert [r["ticket"] for r in (await node._snapshot(fast=True))["cancelled_orders"]] == [2]
    now += 60
    records.append({"ticket": 3, "time": now + offset})
    assert [r["ticket"] for r in (await node._snapshot(fast=True))["cancelled_orders"]] == [3]


async def test_fast_snapshot_keeps_previous_quotes():
    """fast 补报不读 quotes，但要把上一份报价带上，不能让服务端把报价清空。"""
    n = _node()
    await n._exec(n.mt5.connect)
    full = await n._snapshot()
    assert full["quotes"], "完整快照应带报价"

    fast = await n._snapshot(fast=True)
    assert fast["quotes"] == full["quotes"], "fast 快照应沿用上一份报价"
    assert fast["prices"] == full["prices"]


async def test_check_login_allows_match_and_empty():
    n = _node()
    n._check_login({"login": 90000001})
    n._check_login({})
    n._check_login({"login": None})


async def test_check_login_rejects_mismatch():
    n = _node()
    try:
        n._check_login({"login": 11111})
        assert False, "expected LoginMismatchError"
    except nc.LoginMismatchError as e:
        assert "11111" in str(e)
        assert "90000001" in str(e)


async def test_open_blocked_when_terminal_switched():
    n = _node()
    await n._exec(n.mt5.connect)
    n.mt5.login = 11111  # 模拟终端换号
    ws = FakeWS()
    try:
        await n._handle(
            ws,
            {"cmd": "open", "signal_id": "s1", "action": "BUY", "symbol": "EURUSD",
             "volume": 0.1, "stop_loss": None, "take_profit": None, "comment": "", "magic": None},
        )
        assert False, "expected LoginMismatchError"
    except nc.LoginMismatchError:
        pass
    tr = [m for m in ws.sent if m["type"] == "trade_result"]
    assert tr and tr[0]["data"]["success"] is False
    assert tr[0]["data"]["signal_id"] == "s1"
    assert len(n.mt5.positions()) == 0


async def _wait_positions(n, magic, expect, tries=100):
    """等策略执行体把单子下出去（下单走线程池，需要真实等待）。"""
    for _ in range(tries):
        await asyncio.sleep(0.01)
        if len(n.mt5.positions_by_magic(magic)) == expect:
            return True
    return False


def _strategy_cmd(**over):
    cmd = {
        "cmd": "strategy_start", "signal_id": "s9", "task_id": 7, "magic": 900000007,
        "group_id": "g1", "model": "strategy",
        "entry": {"action": "BUY", "symbol": "EURUSD", "volume": 0.1},
        "strategy": {"rules": []}, "report_interval": 5,
    }
    cmd.update(over)
    return cmd


async def test_strategy_start_wires_hub_and_places_first_order():
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()

    await n._handle(ws, _strategy_cmd())

    assert 7 in n.runners
    assert n.hub is not None
    assert await _wait_positions(n, 900000007, 1)
    tr = [m for m in ws.sent if m["type"] == "trade_result"]
    assert tr and tr[0]["data"]["magic"] == 900000007
    n._cancel_runners()
    await n.hub.close()


async def test_strategy_resume_does_not_reopen():
    n = _node()
    await n._exec(n.mt5.connect)
    await n._exec(n.mt5.place_market_order, "EURUSD", "BUY", 0.1, None, None, "", 900000007)
    ws = FakeWS()

    await n._handle(ws, _strategy_cmd(cmd="strategy_resume"))
    await asyncio.sleep(0.05)

    assert len(n.mt5.positions_by_magic(900000007)) == 1  # 不重复下首单
    assert not [m for m in ws.sent if m["type"] == "trade_result"]
    resumed = [
        m for m in ws.sent
        if m["type"] == "strategy_progress" and m["data"]["event"] == "resume"
    ]
    assert resumed
    n._cancel_runners()
    await n.hub.close()


async def test_strategy_stop_closes_magic_positions():
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()
    await n._handle(ws, _strategy_cmd())
    assert await _wait_positions(n, 900000007, 1)

    await n._handle(ws, {"cmd": "strategy_stop", "task_id": 7, "reason": "close_signal"})
    assert await _wait_positions(n, 900000007, 0)

    fin = [m for m in ws.sent if m["type"] == "strategy_finished"]
    assert fin and fin[0]["data"]["reason"] == "close_signal"
    await n.hub.close()


async def test_exec_serializes_mt5_calls():
    """MT5 API 非线程安全：并发提交的调用必须排队，否则风控清仓与策略收口
    会同时对同一批持仓发单，后到的那笔被券商拒掉而误报平仓失败。"""
    n = _node()
    running = 0
    peak = 0
    guard = threading.Lock()

    def blocking() -> bool:
        nonlocal running, peak
        with guard:
            running += 1
            peak = max(peak, running)
        time.sleep(0.02)
        with guard:
            running -= 1
        return True

    try:
        await asyncio.gather(*(n._exec(blocking) for _ in range(5)))
    finally:
        n._mt5_executor.shutdown(wait=False)
    assert peak == 1


async def _probe(n, ws, **over) -> dict:
    """发一条行情探针命令并取回结果数据。

    探针在接收循环里是后台任务，所以这里要等到回包出现，而不是假定
    `_handle` 返回时结果已经写进 ws.sent。
    """
    cmd = {"cmd": "market_probe", "req_id": "r1", "symbol": "EURUSD",
           "timeframe": "M15", "count": 60}
    cmd.update(over)
    before = sum(1 for m in ws.sent if m["type"] == "market_probe_result")
    await n._handle(ws, cmd)
    for _ in range(200):
        results = [m for m in ws.sent if m["type"] == "market_probe_result"]
        if len(results) > before:
            return results[-1]["data"]
        await asyncio.sleep(0.01)
    assert False, "探针必须回包，否则服务端只能干等到超时"


async def test_market_probe_returns_bars_and_quote():
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()

    data = await _probe(n, ws)

    assert data["req_id"] == "r1"  # 服务端靠 req_id 配对等待者
    assert data["symbol"] == "EURUSD"
    assert data["timeframe"] == "M15"
    assert "error" not in data
    assert len(data["bars"]) == 60
    assert set(data["bars"][0]) == {"time", "open", "high", "low", "close"}
    assert data["quote"]["mid"] > 0


async def test_market_probe_normalizes_symbol_case():
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()

    data = await _probe(n, ws, symbol="eurusd", timeframe="m15")

    assert data["symbol"] == "EURUSD"
    assert data["timeframe"] == "M15"
    assert data["bars"]


async def test_market_probe_caps_bar_count():
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()

    data = await _probe(n, ws, count=99999)

    assert len(data["bars"]) == nc.MAX_PROBE_BARS


async def test_market_probe_caps_monthly_bars():
    """月线不能按全局 1000 根上限去要：终端补历史会卡住并拖垮会话。"""
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()

    data = await _probe(n, ws, timeframe="MN", count=99999)

    assert "error" not in data
    assert len(data["bars"]) == nc.PROBE_BAR_CAPS["MN"]


async def test_market_probe_does_not_block_receiver():
    """探针进行中接收循环仍须能处理其它消息（否则心跳应答会被堵住）。"""
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()
    # MT5 在专用线程里跑，跨线程同步用 threading.Event
    started = threading.Event()
    release = threading.Event()

    def slow_bars(*_a, **_kw):
        started.set()
        release.wait(timeout=5)
        return [{"time": 1.0, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0}]

    n.mt5.closed_bars = slow_bars
    handle_task = asyncio.create_task(n._handle(ws, {
        "cmd": "market_probe", "req_id": "slow", "symbol": "EURUSD",
        "timeframe": "M15", "count": 10,
    }))
    # _handle 应立刻返回（探针已丢到后台），不能等 MT5 读完
    await asyncio.wait_for(handle_task, timeout=0.5)
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    else:
        assert False, "探针应已进入 MT5 线程"
    # 接收循环此时空闲；再派一条 ping 不应被探针堵住
    await asyncio.wait_for(n._handle(ws, {"type": "ping"}), timeout=0.5)
    release.set()
    for _ in range(200):
        if any(m.get("type") == "market_probe_result" for m in ws.sent):
            break
        await asyncio.sleep(0.01)
    else:
        assert False, "慢探针最终仍须回包"


async def test_market_probe_reports_empty_history():
    """周期无效 / 历史缺失时要给出原因，而不是回一份空 K 线让面板显示空白。"""
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()

    data = await _probe(n, ws, timeframe="M7")

    assert "无可用 K 线" in data["error"]
    assert "bars" not in data


async def test_market_probe_requires_symbol():
    n = _node()
    ws = FakeWS()

    data = await _probe(n, ws, symbol="  ")

    assert data["error"] == "缺少品种"


async def test_market_probe_returns_symbol_spec():
    """探针附带合约规格，后台才能把价格距离折成金额（网格试算）。"""
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()

    data = await _probe(n, ws)

    spec = data["spec"]
    assert spec["tick_size"] > 0
    assert spec["tick_value"] > 0
    assert spec["volume_min"] > 0
    assert spec["volume_step"] > 0


async def test_market_probe_spec_failure_keeps_bars():
    """规格读不到只省略 spec：探针失败会让 strategy 的趋势风控 fail-closed 拦开仓。"""
    n = _node()
    await n._exec(n.mt5.connect)

    def boom(*_a, **_kw):
        raise RuntimeError("no symbol info")

    n.mt5.symbol_spec = boom
    ws = FakeWS()

    data = await _probe(n, ws)

    assert "error" not in data
    assert data["bars"]
    assert "spec" not in data


async def test_market_probe_survives_terminal_error():
    """读 K 线抛错不能让会话断掉：回一条带原因的结果即可。"""
    n = _node()
    await n._exec(n.mt5.connect)

    def boom(*_a, **_kw):
        raise RuntimeError("terminal unavailable")

    n.mt5.closed_bars = boom
    ws = FakeWS()

    data = await _probe(n, ws)

    assert "读取行情失败" in data["error"]
    assert "terminal unavailable" in data["error"]


async def test_handle_server_login_mismatch():
    n = _node()
    ws = FakeWS()
    try:
        await n._handle(
            ws,
            {"type": "auth_fail", "data": {"reason": "mt5_login_mismatch", "message": "换号"}},
        )
        assert False, "expected LoginMismatchError"
    except nc.LoginMismatchError as e:
        assert "换号" in str(e)


async def test_cancel_pending_removes_order():
    n = _node()
    await n._exec(n.mt5.connect)
    placed = await n._exec(
        n.mt5.place_pending_order,
        "EURUSD", "BUY", 0.1, 1.05, 1.04, None, "open limit", None,
    )
    assert placed.get("success")
    ticket = placed["order"]
    assert n.mt5.pending_orders()
    ws = FakeWS()
    await n._handle(ws, {"cmd": "cancel_pending", "req_id": "c1", "ticket": ticket})
    assert n.mt5.pending_orders() == []
    msg = [m for m in ws.sent if m["type"] == "cancel_pending_result"][0]
    assert msg["data"]["success"] is True
    assert msg["data"]["req_id"] == "c1"
    assert msg["data"]["ticket"] == ticket


async def test_strategy_smc_reaches_running_task():
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()
    await n._handle(ws, _strategy_cmd())
    await asyncio.sleep(0.05)

    await n._handle(ws, {
        "cmd": "strategy_smc", "task_id": 7,
        "smc": {"symbol": "EURUSD", "tf": "M5", "levels": [], "received_at": 1},
    })

    assert n.runners[7]._smc["tf"] == "M5"
    n._cancel_runners()
    await n.hub.close()


async def test_cancel_pending_missing_ticket():
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()
    await n._handle(ws, {"cmd": "cancel_pending", "req_id": "c2"})
    msg = [m for m in ws.sent if m["type"] == "cancel_pending_result"][0]
    assert msg["data"]["success"] is False
    assert "订单号" in msg["data"]["error"]


async def test_cancel_pending_all_clears_orders_and_reports_remaining():
    n = _node()
    await n._exec(n.mt5.connect)
    placed = await n._exec(
        n.mt5.place_pending_order,
        "EURUSD", "BUY", 0.1, 1.05, 1.04, None, "a", None,
    )
    assert placed.get("success")
    placed2 = await n._exec(
        n.mt5.place_pending_order,
        "EURUSD", "SELL", 0.1, 1.10, 1.11, None, "b", None,
    )
    assert placed2.get("success")
    assert len(n.mt5.pending_orders()) == 2

    ws = FakeWS()
    await n._handle(ws, {"cmd": "cancel_pending_all", "req_id": "ca1", "scope": "all"})

    msg = [m for m in ws.sent if m["type"] == "cancel_pending_all_result"][0]
    data = msg["data"]
    assert data["success"] is True
    assert data["req_id"] == "ca1"
    assert data["cancelled"] == 2
    assert data["remaining"] == 0
    assert n.mt5.pending_orders() == []


async def test_cancel_pending_all_on_old_client_reports_upgrade_hint():
    """老版本节点没有该方法：回明确错误，服务端据此提示升级而不是静默卡住。"""
    n = _node()
    await n._exec(n.mt5.connect)
    ws = FakeWS()

    class _OldClient:
        """模拟旧客户端：只有旧接口，没有 cancel_pending_all。"""
        def __getattr__(self, name):
            raise AttributeError(name)

        def __getattribute__(self, name):
            if name == "cancel_pending_all":
                raise AttributeError(name)
            return object.__getattribute__(self, name)

    n.mt5 = _OldClient()
    await n._handle(ws, {"cmd": "cancel_pending_all", "req_id": "ca2"})

    msg = [m for m in ws.sent if m["type"] == "cancel_pending_all_result"][0]
    assert msg["data"]["success"] is False
    assert msg["data"]["req_id"] == "ca2"
    assert "版本" in msg["data"]["error"]
