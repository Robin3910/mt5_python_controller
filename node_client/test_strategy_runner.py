"""策略执行器单测：事件驱动下的首单、加仓、收口与恢复。

用真实 Subscription 配一个只提供订阅契约的事件源替身，事件由测试直接投递，
既覆盖事件合并逻辑，又不必等采样定时器。
"""
import asyncio

import pytest

import market_hub as mh
import grid_trading
import manual_scatter
import signal_pl
from mock_mt5 import MockMT5Client
from strategy_runner import StrategyRunner, _trade_error_text

MAGIC = 900000001


class FakeHub:
    """事件源替身：只实现 subscribe / unsubscribe / bar_metric / bar_range_pair 契约。"""

    def __init__(self) -> None:
        self.sub: mh.Subscription | None = None
        self.unsubscribed = False
        self.metrics: dict[tuple[str, str], float] = {}
        self.metric_calls: list[tuple[str, str, str]] = []
        # (周期) -> (基线波幅, 实时波幅)
        self.range_pairs: dict[str, tuple[float, float]] = {}
        self.range_pair_calls: list[tuple[str, str, float]] = []

    def subscribe(self, *, symbol, magic, direction, hold_when_empty=False,
                  track_orders=False) -> mh.Subscription:
        self.sub = mh.Subscription(
            symbol=symbol, magic=magic, direction=direction,
            hold_when_empty=bool(hold_when_empty),
            track_orders=bool(track_orders),
        )
        return self.sub

    def unsubscribe(self, sub) -> None:
        self.unsubscribed = True
        sub.close()

    async def bar_metric(self, symbol: str, timeframe: str, metric: str) -> float:
        self.metric_calls.append((symbol, timeframe, metric))
        return self.metrics.get((timeframe, metric), 0.0)

    async def bar_range_pair(
        self, symbol: str, timeframe: str, *, refresh: float = 5.0,
    ) -> tuple[float, float]:
        self.range_pair_calls.append((symbol, timeframe, refresh))
        return self.range_pairs.get(timeframe, (0.0, 0.0))


def counter_rule(**over) -> dict:
    rule = {
        "type": 1, "status": 1, "action": "all",
        "point": 100.0, "lot_times": 1.0, "extra_lot": 0.0,
        "max_allow_num": 3, "batch_enabled": False, "batch_levels": [],
    }
    rule.update(over)
    return rule


def _runner(sent: list, *, mt5=None, strategy=None, runtime=None) -> tuple[StrategyRunner, FakeHub]:
    hub = FakeHub()

    async def send(payload: dict) -> None:
        sent.append(payload)

    async def _exec(fn, *args):
        return fn(*args)

    runner = StrategyRunner(
        task_id=1, magic=MAGIC, group_id="g1", signal_id="s1",
        entry={"action": "BUY", "symbol": "XAUUSD", "volume": 0.1},
        strategy=strategy or {"rules": [counter_rule()]},
        mt5=mt5 or MockMT5Client(),
        hub=hub, exec_fn=_exec, send_fn=send, report_interval=1.0,
        runtime=runtime,
    )
    return runner, hub


async def _settle(times: int = 5) -> None:
    """把控制权让给 runner 协程，直到它重新等在事件上。"""
    for _ in range(times):
        await asyncio.sleep(0)


def _of_type(sent: list, mtype: str) -> list[dict]:
    return [m["data"] for m in sent if m["type"] == mtype]


def _progress(sent: list, event: str) -> list[dict]:
    return [d for d in _of_type(sent, "strategy_progress") if d["event"] == event]


async def test_first_order_reports_trade_result_and_open():
    sent: list = []
    runner, hub = _runner(sent)
    runner.start()
    await _settle()

    trade = _of_type(sent, "trade_result")
    assert trade and trade[0]["success"] is True
    assert trade[0]["magic"] == MAGIC
    assert trade[0]["task_id"] == 1

    opened = _progress(sent, "open")
    assert opened and opened[0]["phase"] == "opened"
    assert opened[0]["total_orders"] == 1
    assert hub.sub is not None
    runner.cancel()


async def test_first_order_failure_ends_without_finished():
    class FailingMT5(MockMT5Client):
        def place_market_order(self, *a, **kw):
            return {"success": False, "error": "no money"}

    sent: list = []
    runner, hub = _runner(sent, mt5=FailingMT5())
    runner.start()
    await _settle()

    trade = _of_type(sent, "trade_result")
    assert trade and trade[0]["success"] is False
    assert not _of_type(sent, "strategy_finished")  # 首单失败靠 trade_result 收口
    assert runner.done
    assert hub.unsubscribed is True


async def test_gone_event_finishes_task():
    sent: list = []
    runner, hub = _runner(sent)
    runner.start()
    await _settle()

    hub.sub.offer(mh.MarketEvent(kind=mh.GONE, symbol="XAUUSD", magic=MAGIC))
    await _settle()

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    # 无出场成交历史时仍退回默认码
    assert finished[0]["reason"] == "positions_cleared"
    assert runner.done


async def test_gone_event_does_not_finish_task_when_link_untrusted():
    """断联时的空仓是假象：GONE 到达时账本不可信就不能收口。

    断联时 positions_get 会**成功**返回空集合，hub 可能据此派发 GONE。
    此刻终端与券商没连着，终端里活着的仓位只是读不到 —— 收口就把它变成
    没人管的孤儿仓。宁可多等几轮。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.connected = True
    mt5.link_connected = True
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle(10)
    assert mt5.positions_by_magic(MAGIC), "首单没有成交"

    # 断联：终端里活着的仓位读不到了（positions_get 成功返回空集合）
    mt5.link_connected = False
    hub.sub.offer(mh.MarketEvent(kind=mh.GONE, symbol="XAUUSD", magic=MAGIC))
    await _settle(10)

    assert not _of_type(sent, "strategy_finished")
    assert not runner.done

    # 链路恢复后，同样的 GONE 照常收口（防护不能把规则改废）
    mt5.link_connected = True
    hub.sub.offer(mh.MarketEvent(kind=mh.GONE, symbol="XAUUSD", magic=MAGIC))
    await _settle(10)

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    assert runner.done


async def test_gone_event_reports_stop_loss_reason_from_deals():
    """被动全平：从成交历史识别止损打掉，不再只报 positions_cleared。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    # 终端止损打掉：持仓清空并留下 DEAL_REASON_SL 出场记录
    mt5.clear_by_magic_with_reason(MAGIC, reason=4)
    hub.sub.offer(mh.MarketEvent(kind=mh.GONE, symbol="XAUUSD", magic=MAGIC))
    await _settle()

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    assert finished[0]["reason"].startswith("止损打掉")
    assert finished[0]["detail"]["kind"] == "close_reason"
    assert finished[0]["detail"]["sl"] >= 1
    assert runner.done


async def test_gone_keeps_explicit_stop_reason():
    """主动 stop 已写过原因时，不被成交历史覆盖。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    runner.request_stop("账户风控·净值下限：净值 900 < 1000；动作 全部平仓")
    mt5.clear_by_magic_with_reason(MAGIC, reason=4)
    hub.sub.offer(mh.MarketEvent(kind=mh.GONE, symbol="XAUUSD", magic=MAGIC))
    await _settle(10)

    finished = _of_type(sent, "strategy_finished")
    assert finished
    assert "账户风控" in finished[0]["reason"]
    assert "止损打掉" not in finished[0]["reason"]
    runner.cancel()
    assert hub.unsubscribed is True


async def test_stale_event_does_not_finish_task():
    """读不到持仓时绝不能判定任务完成。"""
    sent: list = []
    runner, hub = _runner(sent)
    runner.start()
    await _settle()

    hub.sub.offer(mh.MarketEvent(kind=mh.STALE, symbol="XAUUSD", magic=MAGIC))
    await _settle()

    assert not _of_type(sent, "strategy_finished")
    assert not runner.done
    runner.cancel()


async def test_tick_beyond_threshold_adds_position():
    """现价还没到阈值时只挂一张限价；穿过挂单价后这一档成交，再挂下一张。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 1
    open_px = held[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=open_px, point=0.01,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    assert orders[0]["price_open"] == open_px - 1.0
    assert orders[0]["comment"] == "R1D100"
    assert runner.add_count == 0
    assert len(mt5.positions_by_magic(MAGIC)) == 1
    assert _progress(sent, "cnt_limit")

    mt5.prices_map["XAUUSD"] = open_px - 1.5
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px - 1.5, point=0.01,
    ))
    await _settle()

    assert runner.add_counts[1] == 1
    assert _progress(sent, "add_counter")
    assert len(mt5.positions_by_magic(MAGIC)) == 2
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1
    runner.cancel()


async def test_counter_does_not_use_trend_add_as_anchor():
    """复现用户反馈：先顺势加仓后，不得在顺势仓回撤点误触发逆势；须跌破首仓再计阈值。"""
    sent: list = []
    mt5 = MockMT5Client()
    strategy = {
        "rules": [
            counter_rule(point=100.0, lot_times=1.0, max_allow_num=5),
            {
                "type": 2, "status": 1, "action": "all",
                "point": 100.0, "lot_times": 1.0, "extra_lot": 0.0,
                "max_allow_num": 10, "batch_enabled": False, "batch_levels": [],
            },
        ],
    }
    runner, hub = _runner(sent, mt5=mt5, strategy=strategy)
    runner.start()
    await _settle()

    first_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    trend_px = first_px + 1.0  # 100 点（point=0.01）

    # 顺势：报价抬到更高价再投递，Mock 成交价才会与判定价一致
    mt5.prices_map["XAUUSD"] = trend_px
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=trend_px, point=0.01,
    ))
    await _settle()
    assert runner.add_count == 1
    assert _progress(sent, "add_trend")
    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 2
    assert max(p["price_open"] for p in held) == trend_px

    # 逆势限价锚在首仓，不跟着顺势仓上移
    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    assert orders[0]["price_open"] == first_px - 1.0
    placed = _progress(sent, "cnt_limit")
    assert placed and placed[-1]["detail"]["base_price"] == first_px

    # 从顺势仓回撤约 100 点，但仍高于首仓——限价还挂在首仓下方，不得成交
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=trend_px - 1.0, point=0.01,
    ))
    await _settle()
    assert runner.add_count == 1
    assert not _progress(sent, "add_counter")
    assert mt5.pending_orders_by_magic(MAGIC)[0]["price_open"] == first_px - 1.0

    # 现价穿过首仓下方的挂单价，这一档才成交
    mt5.prices_map["XAUUSD"] = first_px - 1.5
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=first_px - 1.5, point=0.01,
    ))
    await _settle()
    assert runner.add_count == 2
    assert runner.add_counts[1] == 1
    assert _progress(sent, "add_counter")
    runner.cancel()


async def test_add_reports_reason_detail_and_compact_mt5_comment():
    """逆势限价单要能还原挂单原因：上报带说明与计算依据，MT5 备注带紧凑编码。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"], point=0.01,
    ))
    await _settle()

    add = _progress(sent, "cnt_limit")[0]
    assert "逆势加仓" in add["message"] and "挂出限价" in add["message"]
    assert "阈值 100 点" in add["message"]
    detail = add["detail"]
    assert detail["kind"] == "counter_limit"
    assert detail["threshold"] == 100.0 and detail["deviation"] == 100.0
    assert detail["limit_price"] == held[0]["price_open"] - 1.0
    assert detail["volume_formula"] == "0.1 × 1 + 0 = 0.1"

    pending = mt5.pending_orders_by_magic(MAGIC)[0]
    assert pending["comment"] == "R1D100"
    runner.cancel()


async def test_atr_level_prefetches_metric_and_adds():
    """ATR 档位：判定前先取行情指标，按折算距离挂限价；指标变了只改这一张。"""
    sent: list = []
    mt5 = MockMT5Client()
    strategy = {"rules": [counter_rule(
        batch_enabled=True, batch_count=1, total_lot_limit=10,
        batch_levels=[{
            "pos_from": 1, "pos_to": 10, "calc_type": "atr", "timeframe": "M5",
            "lot_times": 1.0, "extra_lot": 0.0,
        }],
    )]}
    runner, hub = _runner(sent, mt5=mt5, strategy=strategy)
    hub.metrics[("M5", "atr")] = 1.0          # 1.0 / 0.01 = 100 点
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    open_px = held[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=open_px, point=0.01,
    ))
    await _settle()

    assert hub.metric_calls == [("XAUUSD", "M5", "atr")]
    assert runner.add_count == 0
    add = _progress(sent, "cnt_limit")[0]
    assert "ATR(M5,14)" in add["message"]
    assert add["detail"]["calc_type"] == "atr"
    pending = mt5.pending_orders_by_magic(MAGIC)
    assert len(pending) == 1
    assert pending[0]["price_open"] == open_px - 1.0
    assert pending[0]["comment"] == "R1L0A100"
    ticket = pending[0]["ticket"]

    hub.metrics[("M5", "atr")] = 1.5
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)), price=open_px, point=0.01,
    ))
    await _settle()

    pending = mt5.pending_orders_by_magic(MAGIC)
    assert len(pending) == 1
    assert pending[0]["ticket"] == ticket
    assert pending[0]["price_open"] == open_px - 1.5
    assert _progress(sent, "cnt_limit_mod")
    assert runner.add_count == 0
    runner.cancel()


async def test_counter_limit_markets_when_price_already_through():
    """挂单价已经在现价错误一侧时，本档市价成交，不留限价单。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    mt5.prices_map["XAUUSD"] = open_px - 2.0
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px - 2.0, point=0.01,
    ))
    await _settle()

    assert runner.add_counts[1] == 1
    assert mt5.pending_orders_by_magic(MAGIC) == []
    assert "改为市价" in _progress(sent, "add_counter")[0]["message"]
    runner.cancel()


async def test_counter_limit_markets_when_inside_stops_level():
    sent: list = []
    mt5 = MockMT5Client()
    mt5.stops_level = 500
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()

    assert runner.add_counts[1] == 1
    assert mt5.pending_orders_by_magic(MAGIC) == []
    runner.cancel()


async def test_gone_cancels_counter_limit_before_finish():
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    mt5._positions = [p for p in mt5._positions if int(p.get("magic") or 0) != MAGIC]
    hub.sub.offer(mh.MarketEvent(kind=mh.GONE, symbol="XAUUSD", magic=MAGIC))
    await _settle()

    assert mt5.pending_orders_by_magic(MAGIC) == []
    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    runner.cancel()


# ------------------------------------------------------------------
# 模版1「AI智能加仓」（tpl_1）专属规则：没持仓就自动结束任务并清理挂单
#
# 这条规则只有 tpl_1 有：它的加仓是在现有持仓上叠的，没有持仓时加仓
# 无从谈起，继续挂着只会留下一堆没人管的挂单。网格（tpl_3）空仓是正常
# 运行态，以损定量（tpl_2）的限价开仓在成交前本来就没有持仓。
# ------------------------------------------------------------------

def _tpl1_runner(sent: list, *, mt5=None, template_id: str = "tpl_1"):
    return _runner(
        sent, mt5=mt5,
        strategy={"template_id": template_id, "rules": [counter_rule()]},
    )


@pytest.mark.parametrize("template_id", ["tpl_1", "tpl_2"])
async def test_first_order_reports_requested_balance_snapshot(template_id):
    sent = []
    mt5 = MockMT5Client()
    mt5.balance = 1200.25
    runner, _ = _tpl1_runner(sent, mt5=mt5, template_id=template_id)
    runner.entry["capture_balance_before_open"] = True
    assert await runner._open_first()
    report, = _of_type(sent, "trade_result")
    assert report["balance_before_open"] == 1200.25
    assert report["deal"] == mt5.history_deals_since(0)[0]["deal_id"]


async def test_tpl1_subscribes_with_finish_on_empty():
    """只有 tpl_1 才让 hub 在「从未见过持仓」时也派发 GONE。"""
    sent: list = []
    runner, hub = _tpl1_runner(sent)
    assert runner.is_ai_add_on is True
    runner.start()
    await _settle()
    assert hub.sub is not None
    assert hub.sub.finish_on_empty is True
    runner.cancel()


async def test_other_templates_do_not_subscribe_with_finish_on_empty():
    """其它模版不能被这条规则带上：网格空仓是常态，限价开仓本来就没持仓。"""
    sent: list = []
    runner, hub = _tpl1_runner(sent, template_id="tpl_9")
    assert runner.is_ai_add_on is False
    runner.start()
    await _settle()
    assert hub.sub.finish_on_empty is False
    runner.cancel()


async def test_tpl1_finishes_when_position_disappears():
    """持仓归零 → 任务自动收口，并把盘上的逆势限价挂单撤掉。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _tpl1_runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    # 持仓被止损打掉：hub 派发 GONE
    mt5.clear_by_magic_with_reason(MAGIC, reason=4)
    hub.sub.offer(mh.MarketEvent(kind=mh.GONE, symbol="XAUUSD", magic=MAGIC))
    await _settle()

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    # 挂单必须一起撤掉：留在盘上就是没人管的孤儿单
    assert mt5.pending_orders_by_magic(MAGIC) == []
    assert runner.done


async def test_tpl1_finishes_on_empty_tick_without_gone():
    """没有 GONE、只是读到空仓时也要收口（自己数连续空仓轮数）。

    hub 的 GONE 只在「见过持仓」之后才派发；这里直接投空仓事件，
    保证「没持仓就结束任务」这条规则不依赖 hub 的具体事件序列。
    """
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _tpl1_runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    # 持仓没了，连着两拍读到空仓 → 收口
    for _ in range(2):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=(), price=open_px, point=0.01,
        ))
        await _settle()

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    assert mt5.pending_orders_by_magic(MAGIC) == []


async def test_tpl1_needs_two_empty_rounds():
    """单拍读到空仓不收口：MT5 偶发返回不完整持仓时要能自愈。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _tpl1_runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()

    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=(), price=open_px, point=0.01,
    ))
    await _settle()

    assert not _of_type(sent, "strategy_finished")
    assert not runner.done
    runner.cancel()


async def test_tpl1_resume_without_position_finishes_and_cleans_orders():
    """重连恢复时持仓早已被平掉：任务要自己收口，并把残留挂单撤掉。

    这是本规则最主要的价值：hub 只有在「见过持仓」之后才会派发 GONE，
    持仓在节点离线期间被平掉的话它永远观察不到，任务会一直挂着，
    挂单也会一直留在盘上。
    """
    sent: list = []
    mt5 = MockMT5Client()
    # 节点离线期间挂出的逆势限价，重连后还在盘上
    mt5.place_pending_order(
        "XAUUSD", "BUY", 0.1, 100.0, comment="R1D100", magic=MAGIC,
    )
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    runner, hub = _tpl1_runner(sent, mt5=mt5)
    runner.start(resume=True)
    await _settle()

    # 恢复后读到空仓：连续两轮才收口
    for _ in range(2):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=(), price=100.0, point=0.01,
        ))
        await _settle()

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    assert mt5.pending_orders_by_magic(MAGIC) == []
    assert runner.done


async def test_tpl1_resume_with_position_does_not_finish():
    """恢复时持仓还在：绝不能误判成「已平光」。"""
    sent: list = []
    mt5 = MockMT5Client()
    opened = mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="S1", magic=MAGIC)
    runner, hub = _tpl1_runner(sent, mt5=mt5)
    runner.start(resume=True)
    await _settle()

    for _ in range(3):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=opened["price"], point=0.01,
        ))
        await _settle()

    assert not _of_type(sent, "strategy_finished")
    assert not runner.done
    runner.cancel()


async def test_non_tpl1_empty_positions_does_not_finish():
    """没带模版1 标识的加仓任务不能被这条规则收口。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    assert runner.is_ai_add_on is False
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()

    for _ in range(3):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=(), price=open_px, point=0.01,
        ))
        await _settle()

    assert not _of_type(sent, "strategy_finished")
    assert not runner.done
    runner.cancel()


async def test_grid_still_holds_when_empty():
    """网格（tpl_3）空仓是正常运行态，不能被模版1 的规则带走。"""
    sent: list = []
    runner, hub, _ = _grid_runner(sent)
    runner.start()
    await _settle()

    for _ in range(3):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=(), price=GRID_PRICE, point=0.01,
        ))
        await _settle()

    assert not _of_type(sent, "strategy_finished")
    assert not runner.done
    runner.cancel()


async def test_limit_entry_waits_for_fill_without_finishing():
    """以损定量（tpl_2）的限价开仓：成交前本来就没有持仓，不能收口。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    for _ in range(3):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=(), price=LIMIT_PRICE, point=0.01,
            orders=tuple(mt5.pending_orders_by_magic(MAGIC)),
        ))
        await _settle()

    assert not _of_type(sent, "strategy_finished")
    assert not runner.done
    runner.cancel()


async def test_resume_adopts_existing_counter_limit():
    """重连认领已有的逆势限价，不另挂第二张。"""
    sent: list = []
    mt5 = MockMT5Client()
    opened = mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="S1", magic=MAGIC)
    open_px = opened["price"]
    pending = mt5.place_pending_order(
        "XAUUSD", "BUY", 0.1, open_px - 1.0, comment="R1D100", magic=MAGIC,
    )
    runner, hub = _runner(sent, mt5=mt5)
    runner.start(resume=True)
    await _settle()

    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    assert orders[0]["ticket"] == pending["order"]
    assert not _progress(sent, "cnt_limit")
    runner.cancel()


async def test_disabling_counter_rule_cancels_resting_limit():
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()
    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    assert runner.apply_strategy({"rules": [counter_rule(status=0)]}) is True
    await _settle()
    assert mt5.pending_orders_by_magic(MAGIC) == []
    assert _progress(sent, "cnt_limit_off")
    runner.cancel()


async def test_hot_push_expands_limit_places_next_level_without_price_trigger():
    """扩容后立刻续挂下一档，不等价格走到阈值。

    逆势那一档限价单是**已经挂在盘上的**：扩容后如果不等下一次触发，
    用户会以为配置没生效，而挂在盘上的那张单还会按旧参数成交。
    """
    sent: list = []
    mt5 = MockMT5Client()
    strategy = {"rules": [counter_rule(
        batch_enabled=True, total_lot_limit=3,
        batch_levels=[
            {"pos_from": 1, "pos_to": 3, "calc_type": "point", "point": 100.0,
             "lot_times": 1.0, "extra_lot": 0.0},
        ],
    )]}
    runner, hub = _runner(sent, mt5=mt5, strategy=strategy)
    runner.start()
    await _settle()
    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    # 节点已开到第 3 笔 → 下一档落在扩容后新增的第 2 档（间距 200 点）
    extra = [
        mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="R1D100", magic=MAGIC)
        for _ in range(3)
    ]
    # 这三笔是「历史已成交的加仓」，别让节点把它们当新成交再记一次
    runner._counter_seen.update(int(o["order"]) for o in extra)
    runner.add_counts[1] = 3

    runner.apply_strategy({"rules": [counter_rule(
        batch_enabled=True, total_lot_limit=5,
        batch_levels=[
            {"pos_from": 1, "pos_to": 3, "calc_type": "point", "point": 100.0,
             "lot_times": 1.0, "extra_lot": 0.0},
            {"pos_from": 4, "pos_to": 5, "calc_type": "point", "point": 200.0,
             "lot_times": 1.0, "extra_lot": 0.0},
        ],
    )]})
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1, "仍然只保留一张逆势限价单"
    # 档位变了 → 挂单价跟着变（新档间距 200 点）
    assert orders[0]["price_open"] == pytest.approx(open_px - 2.0, abs=0.02)
    runner.cancel()


async def test_hot_push_shrinks_limit_cancels_resting_limit():
    """缩容到已开笔数以下：在途逆势限价单要撤掉（不再新增批次）。"""
    sent: list = []
    mt5 = MockMT5Client()
    strategy = {"rules": [counter_rule(batch_enabled=True, total_lot_limit=5, batch_levels=[
        {"pos_from": 1, "pos_to": 5, "calc_type": "point", "point": 100.0,
         "lot_times": 1.0, "extra_lot": 0.0},
    ])]}
    runner, hub = _runner(sent, mt5=mt5, strategy=strategy)
    runner.start()
    await _settle()
    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=open_px, point=0.01,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    # 节点已开到第 3 笔（真实持仓），上限缩到 2 → 不再新增批次
    extra = [
        mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="R1D100", magic=MAGIC)
        for _ in range(3)
    ]
    runner._counter_seen.update(int(o["order"]) for o in extra)
    runner.add_counts[1] = 3
    runner.apply_strategy({"rules": [counter_rule(batch_enabled=True, total_lot_limit=2, batch_levels=[
        {"pos_from": 1, "pos_to": 2, "calc_type": "point", "point": 100.0,
         "lot_times": 1.0, "extra_lot": 0.0},
    ])]})
    await _settle()

    assert mt5.pending_orders_by_magic(MAGIC) == [], "上限低于已开笔数，在途单要撤掉"
    assert _progress(sent, "cnt_limit_off"), "撤单要留痕，说明为什么不再加"
    runner.cancel()


async def test_trend_add_does_not_place_counter_limit():
    sent: list = []
    mt5 = MockMT5Client()
    strategy = {"rules": [counter_rule(type=2, point=100.0, lot_times=1.0, max_allow_num=3)]}
    runner, hub = _runner(sent, mt5=mt5, strategy=strategy)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    trend_px = open_px + 1.0
    mt5.prices_map["XAUUSD"] = trend_px
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=trend_px, point=0.01,
    ))
    await _settle()

    assert _progress(sent, "add_trend")
    assert mt5.pending_orders_by_magic(MAGIC) == []
    assert runner.add_counts[2] == 1
    runner.cancel()


async def test_point_levels_never_read_bars():
    """全是点数档位时不该触碰 K 线接口。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"] - 1.0, point=0.01,
    ))
    await _settle()

    assert hub.metric_calls == []
    runner.cancel()


async def test_first_order_reports_open_reason_and_detail():
    sent: list = []
    strategy = {
        "strategy_id": "sty_1", "name": "黄金逆势", "template_id": "t1",
        "rules": [counter_rule(), counter_rule(status=0)],
    }
    runner, hub = _runner(sent, strategy=strategy)
    runner.start()
    await _settle()

    opened = _progress(sent, "open")[0]
    assert "策略信号首单：BUY XAUUSD 0.1 手" in opened["message"]
    assert "黄金逆势" in opened["message"]
    detail = opened["detail"]
    assert detail["kind"] == "open"
    assert detail["strategy_name"] == "黄金逆势"
    assert (detail["rule_count"], detail["enabled_rule_count"]) == (2, 1)
    runner.cancel()


async def test_first_order_keeps_signal_comment_in_mt5():
    """信号自带备注要原样进 MT5，不能被任务编码覆盖。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, _ = _runner(sent, mt5=mt5)
    runner.entry["comment"] = "手动开仓"
    runner.start()
    await _settle()

    assert mt5.positions_by_magic(MAGIC)[0]["comment"] == "手动开仓"
    runner.cancel()


async def test_first_order_falls_back_to_task_comment():
    sent: list = []
    mt5 = MockMT5Client()
    runner, _ = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    assert mt5.positions_by_magic(MAGIC)[0]["comment"] == "S1"
    runner.cancel()


async def test_tick_within_threshold_does_not_add():
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"] - 0.2, point=0.01,
    ))
    await _settle()

    assert runner.add_count == 0
    assert len(mt5.positions_by_magic(MAGIC)) == 1
    runner.cancel()


async def test_tick_without_decision_reports_heartbeat():
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()
    sent.clear()
    runner._last_report = 0.0  # 上报间隔下限是 1 秒，这里直接越过节流

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"], point=0.01,
    ))
    await _settle()

    beats = _progress(sent, "heartbeat")
    assert beats and beats[0]["position_count"] == 1
    runner.cancel()


async def test_resume_skips_first_order_and_seeds_counters():
    sent: list = []
    mt5 = MockMT5Client()
    mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="S1", magic=MAGIC)
    mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="R1D100", magic=MAGIC)
    mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="R2L0D80", magic=MAGIC)

    runner, hub = _runner(sent, mt5=mt5)
    runner.start(resume=True)
    await _settle()
    assert not _of_type(sent, "trade_result")
    assert _progress(sent, "resume")

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"], point=0.01,
    ))
    await _settle()

    assert runner.add_count == 2
    assert runner.add_counts[1] == 1
    assert runner.add_counts[2] == 1
    assert runner.total_orders == 3
    assert runner.total_volume == 0.3
    runner.cancel()


async def test_resumed_runner_respects_max_allow_num():
    """恢复后计数已重建，达到次数上限就不再加仓。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="S1", magic=MAGIC)
    for _ in range(3):  # 3 次逆势加仓，已达 max_allow_num=3
        mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="R1D100", magic=MAGIC)

    runner, hub = _runner(sent, mt5=mt5)
    runner.start(resume=True)
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"] - 5.0, point=0.01,
    ))
    await _settle()

    assert runner.add_count == 3
    assert runner.add_counts[1] == 3
    assert len(mt5.positions_by_magic(MAGIC)) == 4
    runner.cancel()


async def test_counter_batch_full_does_not_block_trend_batch():
    """逆势加仓笔数加满后，顺势仍可按自己的上限继续加。"""
    sent: list = []
    mt5 = MockMT5Client()
    strategy = {"rules": [
        {
            "type": 1, "status": 1, "action": "all",
            "point": 100, "lot_times": 1.1, "extra_lot": 0.0,
            "max_allow_num": 10, "batch_enabled": True, "batch_action": "all",
            "total_lot_limit": 2,
            "batch_levels": [{
                "pos_from": 1, "pos_to": 2, "calc_type": "point",
                "point": 100, "lot_times": 1.1, "extra_lot": 0,
            }],
        },
        {
            "type": 2, "status": 1, "action": "all",
            "point": 100, "lot_times": 0.8, "extra_lot": 0.0,
            "max_allow_num": 10, "batch_enabled": True, "batch_action": "all",
            "total_lot_limit": 3,
            "batch_levels": [{
                "pos_from": 1, "pos_to": 3, "calc_type": "point",
                "point": 100, "lot_times": 0.8, "extra_lot": 0,
            }],
        },
    ]}
    runner, hub = _runner(sent, mt5=mt5, strategy=strategy)
    runner.start()
    await _settle()

    first_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    for step in (1.0, 2.0):
        px = first_px - step
        mt5.prices_map["XAUUSD"] = px
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=px, point=0.01,
        ))
        await _settle()
    assert runner.add_counts[1] == 2
    assert runner.add_counts[2] == 0

    deeper = first_px - 5.0
    mt5.prices_map["XAUUSD"] = deeper
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=deeper, point=0.01,
    ))
    await _settle()
    assert runner.add_counts[1] == 2

    latest = max(p["price_open"] for p in mt5.positions_by_magic(MAGIC))
    trend_px = latest + 1.0
    mt5.prices_map["XAUUSD"] = trend_px
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=trend_px, point=0.01,
    ))
    await _settle()
    assert runner.add_counts[2] == 1
    runner.cancel()


async def test_stop_request_closes_positions_and_finishes():
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()
    assert len(mt5.positions_by_magic(MAGIC)) == 1
    # 给持仓打上浮盈，收口时应作为已实现盈亏上报（不能再写死 0）
    ticket = 0
    for p in mt5._positions:
        if int(p.get("magic") or 0) == MAGIC:
            p["profit"] = 12.5
            ticket = int(p.get("ticket") or 0)

    runner.request_stop("close_signal")
    await _settle()

    assert mt5.positions_by_magic(MAGIC) == []
    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    assert finished[0]["reason"] == "close_signal"
    assert finished[0]["realized_profit"] == 12.5
    assert ticket > 0
    assert finished[0]["order_profits"][str(ticket)] == 12.5
    assert runner.done


async def test_stop_request_forwards_account_risk_detail():
    """账户风控停策略时，结束原因与触发参数要一并上报，供后台展示。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, _hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    detail = {
        "kind": "account_risk",
        "rule": "lot_pl_tiers",
        "rule_label": "手数分档盈亏",
        "min_lot": 0.5,
        "pl_amount": 20,
        "current_lot": 0.6,
        "current_pl": 26.4,
    }
    reason = "账户风控·手数分档盈亏：分档#2 总手数 0.6>=0.5 且盈亏 26.40 达 20；动作 全部平仓"
    runner.request_stop(reason, detail=detail)
    await _settle()

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["reason"] == reason
    assert finished[0]["detail"] == detail


async def test_add_failure_reports_error_and_keeps_running():
    class HalfFailingMT5(MockMT5Client):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def place_market_order(self, *a, **kw):
            self.calls += 1
            if self.calls == 1:
                return super().place_market_order(*a, **kw)
            return {"success": False, "error": "requote"}

        def place_pending_order(self, *a, **kw):
            return {"success": False, "error": "requote"}

    sent: list = []
    mt5 = HalfFailingMT5()
    runner, hub = _runner(sent, mt5=mt5)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"] - 1.0, point=0.01,
    ))
    await _settle()

    errors = _progress(sent, "error")
    assert errors and "requote" in errors[0]["message"]
    assert runner.add_count == 0
    assert not runner.done
    runner.cancel()


async def test_cancel_does_not_report_finished():
    """断线只取消本地循环，持仓还在，不能上报结束。"""
    sent: list = []
    runner, hub = _runner(sent)
    runner.start()
    await _settle()

    runner.cancel()
    await _settle()

    assert not _of_type(sent, "strategy_finished")
    assert runner.done
    assert hub.unsubscribed is True


async def test_subscription_close_exits_monitor_quietly():
    sent: list = []
    runner, hub = _runner(sent)
    runner.start()
    await _settle()

    hub.sub.close()
    await _settle()

    assert not _of_type(sent, "strategy_finished")
    assert runner.done


# ---------------------------------------------------------------------------
# 以损定量趋势单（策略模版2）
#
# mock 的黄金规格：point=tick_size=0.01、tick_value=1.0，即一手一美元价差值 100。
# 测试统一把中间价钉在 2400、止损放 2397；mock 的点差是 0.12，于是 bid=2399.94、
# ask=2400.06，多单按触发侧 bid 算止损距离 2.94（一手亏 294）-> 总手数 1.02。
# mock 的市价单固定按中间价 2400 成交，底仓成交后阶梯会重锚到 2400（距离 2.88）。
# ---------------------------------------------------------------------------

ENTRY_PRICE = 2400.0
STOP_LOSS = 2397.0
TOTAL_LOT = 1.02
# 成交后（底仓按 mid 2400 成交）精确重算的止损与阶梯止盈：
#   总手数 1.02 → 止损距 = 300×0.01/(1.02×1) = 2.941 → 止损价 2400−2.94 = 2397.06
#   满档加权系数 = 0.3 + 0.36×1.5 = 0.84 → 止盈跨度 = 300×2.5×0.01/0.84 = 8.929
#   两档等分 → 2404.46 / 2408.93；满档「已平 + 浮盈」= 750 = 300×2.5
PRECISE_SL = 2397.06
PRECISE_LADDER = [2404.46, 2408.93]
# 旧口径（止损距 × 盈亏比）留下的阶梯，只在「未触发精确改单」时才会看到
LADDER = [2403.6, 2407.2]


def risk_rule(**over) -> dict:
    rule = {
        "type": 3, "status": 1, "action": "all",
        "risk_amount": 300.0, "rr_ratio": 2.5, "base_ratio": 30.0,
        "add_batches": 2, "max_total_lot": 0.0,
        "breakeven_enabled": False, "breakeven_times": 1.0, "breakeven_mode": "once",
    }
    rule.update(over)
    return rule


def _risk_runner(sent: list, *, mt5=None, stop_loss=STOP_LOSS, entry_price=0.0,
                 **rule_over) -> tuple[StrategyRunner, FakeHub, MockMT5Client]:
    client = mt5 or MockMT5Client()
    client.prices_map["XAUUSD"] = ENTRY_PRICE
    hub = FakeHub()

    async def send(payload: dict) -> None:
        sent.append(payload)

    async def _exec(fn, *args):
        return fn(*args)

    entry = {"action": "BUY", "symbol": "XAUUSD", "volume": 0.1, "stop_loss": stop_loss}
    if entry_price:
        entry["entry_price"] = entry_price
    runner = StrategyRunner(
        task_id=1, magic=MAGIC, group_id="g1", signal_id="s1",
        # volume 故意给一个不该被采用的值：模版2 的手数只由风险金额决定
        entry=entry,
        strategy={"name": "BTC以损定量", "template_id": "tpl_2",
                  "rules": [risk_rule(**rule_over)]},
        mt5=client, hub=hub, exec_fn=_exec, send_fn=send, report_interval=1.0,
    )
    return runner, hub, client


def _tick(hub: FakeHub, positions, price: float, orders=()) -> None:
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(positions), price=price, point=0.01,
        orders=tuple(orders),
    ))


async def test_risk_sized_base_order_ignores_signal_volume():
    """底仓手数来自「风险金额 ÷ 每手止损亏损」，与信号 volume 无关。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    # 总手数 1.02，底仓 30%；开仓时底仓 + 2 分散仓一次打齐
    assert len(held) == 3
    assert held[0]["volume"] == 0.3
    assert held[0]["volume"] != 0.1
    assert runner.risk_sized is True
    runner.cancel()


async def test_risk_sized_base_has_no_tp_distribute_climbs_the_ladder():
    """底仓 TP=0；分散仓共用信号止损，按等分阶梯逐档挂止盈。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert held[0]["sl"] == STOP_LOSS
    assert not held[0].get("tp")
    assert [p["sl"] for p in held[1:]] == [STOP_LOSS, STOP_LOSS]
    assert [p["tp"] for p in held[1:]] == LADDER
    runner.cancel()


async def test_risk_sized_distribute_lots_are_equal():
    """分散仓严格等手数，余量不并到末笔。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, add_batches=4)
    runner.start()
    await _settle()

    volumes = [p["volume"] for p in mt5.positions_by_magic(MAGIC)[1:]]
    assert len(volumes) == 4
    assert len(set(volumes)) == 1
    runner.cancel()


async def test_risk_sized_open_reports_lot_formula():
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent)
    runner.start()
    await _settle()

    opened = _progress(sent, "open")[0]
    assert "以损定量" in opened["message"]
    assert "底仓 30%" in opened["message"]
    detail = opened["detail"]
    assert detail["kind"] == "open"
    assert detail["total_lot"] == TOTAL_LOT
    assert detail["risk_amount"] == 300.0
    assert detail["risk_used"] <= 300.0
    assert detail["stop_loss"] == STOP_LOSS
    assert detail["tp_step"] == 3.6
    assert detail["order_count"] == 3
    assert len(detail["batches"]) == 3      # 底仓 + 2 分散
    assert runner.add_count == 2
    runner.cancel()


async def test_risk_sized_without_stop_loss_fails_fast():
    """算不出手数就不该下单，直接收口让服务端看到失败原因。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, stop_loss=0.0)
    runner.start()
    await _settle()

    assert mt5.positions_by_magic(MAGIC) == []
    assert not _of_type(sent, "trade_result")
    errors = _progress(sent, "error")
    assert errors and "止损价" in errors[0]["message"]
    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "failed"
    assert runner.done


async def test_risk_sized_stop_on_wrong_side_fails_fast():
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, stop_loss=2403.0)
    runner.start()
    await _settle()

    errors = _progress(sent, "error")
    assert errors and "不利方向" in errors[0]["message"]
    assert runner.done


async def test_risk_sized_opens_all_distribute_immediately():
    """分散仓不再等回撤/突破，开仓时与底仓一并市价打出。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 3
    assert round(sum(p["volume"] for p in held), 2) == TOTAL_LOT
    assert runner.add_count == 2
    distribute = _progress(sent, "add_trend")
    assert len(distribute) == 2
    assert all("分散仓" in e["message"] for e in distribute)
    runner.cancel()


async def test_risk_sized_distribute_shares_the_same_stop():
    """分散仓沿用同一止损，总风险因此保持不变。

    精确改单在「全部成交后的下一拍行情」触发，所以先喂一拍行情再断言。
    """
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    _tick(hub, held, ENTRY_PRICE)
    await _settle()

    for pos, tp in zip(mt5.positions_by_magic(MAGIC)[1:], PRECISE_LADDER):
        assert pos["sl"] == PRECISE_SL
        assert pos["tp"] == tp
        assert pos["comment"].startswith("R3B")
    runner.cancel()


async def test_risk_sized_market_rewrites_sl_tp_after_all_fills():
    """市价开仓：全部成交后改一次单，止损与阶梯止盈都落到精确值。

    回归点：改单调用曾写成 `self._mt5.modify_position`，而 MT5 客户端只有
    `modify_position_sl`。属性查找直接抛 AttributeError，分散仓止盈一条都
    没改成——盘上留的还是「止损距 × 盈亏比」的旧阶梯，满档总盈利远达不到
    risk_amount × rr_ratio。这里断言改单真的落到了每一笔分散仓上。
    """
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 3, "底仓 + 2 分散仓应全部成交"

    # 精确改单在「全部成交后的下一拍行情」触发
    _tick(hub, held, ENTRY_PRICE)
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    # 精确改单后：止损按总手数反推，阶梯止盈按满档加权系数铺开
    assert [p["sl"] for p in held] == [PRECISE_SL] * 3
    assert [p["tp"] for p in held[1:]] == PRECISE_LADDER
    assert not held[0].get("tp"), "底仓不设止盈"

    # 满档「分散仓已平 + 底仓浮盈」= risk_amount × rr_ratio
    # 阶梯止盈价按品种最小价位取整，尾数会有分级舍入误差（这里 ≤ 0.1U）
    base_lot = held[0]["volume"]
    dist_lots = [p["volume"] for p in held[1:]]
    levels = len(dist_lots)
    profit = base_lot * (PRECISE_LADDER[-1] - ENTRY_PRICE) / 0.01 * 1.0
    for i, lot in enumerate(dist_lots, start=1):
        profit += lot * (PRECISE_LADDER[i - 1] - ENTRY_PRICE) / 0.01 * 1.0
    assert abs(profit - 300 * 2.5) < 0.1

    # 满损 = risk_amount（止损价按最小价位取整，尾数有分级舍入误差）
    total_lot = sum(p["volume"] for p in held)
    loss = total_lot * (ENTRY_PRICE - PRECISE_SL) / 0.01 * 1.0
    assert abs(loss - 300) < 0.5
    runner.cancel()


async def test_risk_sized_market_modify_survives_single_ticket_failure():
    """单笔改单失败不能带崩整个 runner，也不能影响其它档的止盈。"""
    class FlakyMT5(MockMT5Client):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.failed = False

        def modify_position_sl(self, ticket, sl, tp=None):
            if not self.failed:
                self.failed = True
                raise RuntimeError("broker hiccup")
            return super().modify_position_sl(ticket, sl, tp)

    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, mt5=FlakyMT5())
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 3
    _tick(hub, held, ENTRY_PRICE)
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    # 第一笔改单抛异常，第二笔仍要改成功
    assert held[2]["tp"] == PRECISE_LADDER[1]
    runner.cancel()


async def test_risk_sized_no_distribute_puts_everything_in_base():
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, add_batches=0)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 1
    assert held[0]["volume"] == TOTAL_LOT
    assert not held[0].get("tp")
    runner.cancel()


async def test_risk_sized_breakeven_moves_stop_to_average_price():
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, breakeven_enabled=True, breakeven_times=1.0)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    _tick(hub, held, 2403.0)      # 浮盈 300 点 = 止损距离 × 1
    await _settle()

    moved = _progress(sent, "breakeven")
    assert moved and "保本触发" in moved[0]["message"]
    assert mt5.positions_by_magic(MAGIC)[0]["sl"] == ENTRY_PRICE
    # 保本改单不能顺手抹掉已挂的止盈（分散仓）
    assert mt5.positions_by_magic(MAGIC)[1]["tp"] == PRECISE_LADDER[0]
    runner.cancel()


async def test_risk_sized_breakeven_failure_includes_broker_comment():
    """改止损被拒时，进度里要带券商 comment / retcode，而不是笼统的 modify_sl_failed。"""
    class RejectSL(MockMT5Client):
        def modify_position_sl(self, ticket, sl, tp=None):
            return {
                "success": False,
                "ticket": int(ticket),
                "retcode": 10016,
                "error": "Invalid stops",
            }

    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, mt5=RejectSL(), breakeven_enabled=True, breakeven_times=1.0,
    )
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    _tick(hub, held, 2403.0)
    await _settle()

    errors = _progress(sent, "error")
    assert errors
    msg = errors[0]["message"]
    assert "保本止损设置失败" in msg
    assert "Invalid stops" in msg
    assert "10016" in msg
    assert errors[0]["detail"]["error"] == "Invalid stops (10016)"
    assert mt5.positions_by_magic(MAGIC)[0]["sl"] == STOP_LOSS
    runner.cancel()


def test_trade_error_text_prefers_broker_comment_and_partial_count():
    assert _trade_error_text({"success": False, "error": "Invalid stops", "retcode": 10016}) == (
        "Invalid stops (10016)"
    )
    mixed = {
        "success": False,
        "results": [
            {"success": True, "ticket": 1},
            {"success": False, "ticket": 2, "error": "Invalid request", "retcode": 10013},
        ],
    }
    assert _trade_error_text(mixed) == "1/2 笔失败：Invalid request (10013)"
    assert _trade_error_text({}) == "改单失败"


async def test_risk_sized_breakeven_only_triggers_once():
    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, breakeven_enabled=True, breakeven_times=1.0, breakeven_mode="once",
    )
    runner.start()
    await _settle()

    for _ in range(3):
        _tick(hub, mt5.positions_by_magic(MAGIC), 2404.0)
        await _settle()

    assert len(_progress(sent, "breakeven")) == 1
    runner.cancel()


async def test_risk_sized_breakeven_once_does_not_rearm_after_sl_reset():
    """按次：即便止损被拉回原位，也不再二次保本。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, breakeven_enabled=True, breakeven_times=1.0, breakeven_mode="once",
    )
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    _tick(hub, held, 2403.0)
    await _settle()
    assert len(_progress(sent, "breakeven")) == 1

    for pos in mt5.positions_by_magic(MAGIC):
        mt5.modify_position_sl(int(pos["ticket"]), STOP_LOSS)
    _tick(hub, mt5.positions_by_magic(MAGIC), 2403.0)
    await _settle()

    assert len(_progress(sent, "breakeven")) == 1
    runner.cancel()


async def test_risk_sized_breakeven_loop_can_rearm_after_sl_reset():
    """循环：止损被拉回后，浮盈再次达标会再移一次。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, breakeven_enabled=True, breakeven_times=1.0, breakeven_mode="loop",
    )
    runner.start()
    await _settle()

    _tick(hub, mt5.positions_by_magic(MAGIC), 2403.0)
    await _settle()
    assert len(_progress(sent, "breakeven")) == 1

    for pos in mt5.positions_by_magic(MAGIC):
        mt5.modify_position_sl(int(pos["ticket"]), STOP_LOSS)
    _tick(hub, mt5.positions_by_magic(MAGIC), 2403.0)
    await _settle()

    assert len(_progress(sent, "breakeven")) == 2
    assert mt5.positions_by_magic(MAGIC)[0]["sl"] == ENTRY_PRICE
    runner.cancel()


async def test_risk_sized_breakeven_waits_for_threshold():
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, breakeven_enabled=True, breakeven_times=1.0)
    runner.start()
    await _settle()

    _tick(hub, mt5.positions_by_magic(MAGIC), 2402.0)   # 浮盈 200 点，未达 300
    await _settle()

    assert not _progress(sent, "breakeven")
    # 止损已被精确改单重算过（按总手数反推），不是信号给的原始止损
    assert mt5.positions_by_magic(MAGIC)[0]["sl"] == PRECISE_SL
    runner.cancel()


async def test_risk_sized_breakeven_disabled_never_moves_stop():
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, breakeven_enabled=False)
    runner.start()
    await _settle()

    _tick(hub, mt5.positions_by_magic(MAGIC), 2450.0)
    await _settle()

    assert not _progress(sent, "breakeven")
    assert mt5.positions_by_magic(MAGIC)[0]["sl"] == PRECISE_SL
    runner.cancel()


async def test_risk_sized_resume_fills_remaining_distribute():
    """恢复后用持仓还原计划，立刻补开尚未打出的分散仓。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.prices_map["XAUUSD"] = ENTRY_PRICE
    mt5.place_market_order("XAUUSD", "BUY", 0.29, STOP_LOSS, None, "S1", MAGIC)

    runner, hub, mt5 = _risk_runner(sent, mt5=mt5)
    runner.start(resume=True)
    await _settle()
    assert not _of_type(sent, "trade_result")

    _tick(hub, mt5.positions_by_magic(MAGIC), ENTRY_PRICE)
    await _settle()

    assert len(mt5.positions_by_magic(MAGIC)) == 3
    assert runner.add_count == 2
    runner.cancel()


async def test_risk_sized_resume_does_not_reopen_tpd_distribute():
    """中间档止盈离场后重连：按 R3B 备注认已开完，不得再开同档分散仓。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent)
    runner.start()
    await _settle()
    before = mt5.positions_by_magic(MAGIC)
    assert len(before) == 3
    runner.cancel()
    await _settle()

    # 平掉第一档分散仓（模拟阶梯 TP），只剩底仓 + R3B2
    first_dist = next(p for p in before if p.get("comment") == "R3B1")
    mt5.close_ticket(first_dist["ticket"])
    remaining = mt5.positions_by_magic(MAGIC)
    assert [p.get("comment") for p in remaining] == ["S1", "R3B2"]

    sent2: list = []
    resumed, hub2, _ = _risk_runner(sent2, mt5=mt5)
    resumed.start(resume=True)
    await _settle()
    _tick(hub2, remaining, ENTRY_PRICE)
    await _settle(10)

    after = mt5.positions_by_magic(MAGIC)
    assert [p.get("comment") for p in after] == ["S1", "R3B2"]
    assert sum(1 for p in after if p.get("comment") == "R3B2") == 1
    assert resumed.total_orders >= 3
    resumed.cancel()


async def test_risk_sized_stop_aborts_distribute_burst():
    """分散仓 burst 期间收到 stop：停手不再开后续档，再平掉已开仓。"""
    sent: list = []

    class StopAfterBaseMT5(MockMT5Client):
        def __init__(self) -> None:
            super().__init__()
            self.opens = 0
            self.runner: StrategyRunner | None = None

        def place_market_order(self, symbol, action, volume, sl=None, tp=None,
                               comment="", magic=None, max_retry=3) -> dict:
            res = super().place_market_order(
                symbol, action, volume, sl, tp, comment, magic, max_retry,
            )
            self.opens += 1
            # 底仓成交后立刻请求终止，后续分散仓应被跳过
            if self.opens == 1 and self.runner is not None:
                self.runner.request_stop("close_signal")
            return res

    mt5 = StopAfterBaseMT5()
    runner, hub, mt5 = _risk_runner(sent, mt5=mt5, add_batches=4)
    mt5.runner = runner
    runner.start()
    await _settle(20)

    # 不应把 1+4 全开完；stop 后应收口并清空该魔术号持仓
    assert mt5.opens == 1
    assert mt5.positions_by_magic(MAGIC) == []
    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    assert finished[0]["reason"] == "close_signal"


async def test_risk_sized_resume_degrades_when_stop_already_moved():
    """止损已被保本挪走时无法还原计划，降级为只监控，不再补开也不再动止损。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.prices_map["XAUUSD"] = ENTRY_PRICE
    # 止损已挪到开仓价（保本后的状态）
    mt5.place_market_order("XAUUSD", "BUY", 0.29, ENTRY_PRICE, None, "S1", MAGIC)

    runner, hub, mt5 = _risk_runner(sent, mt5=mt5, breakeven_enabled=True)
    runner.start(resume=True)
    await _settle()

    _tick(hub, mt5.positions_by_magic(MAGIC), 2399.5)
    await _settle()

    assert len(mt5.positions_by_magic(MAGIC)) == 1
    assert not _progress(sent, "breakeven")
    assert not runner.done          # 仍在监控，等持仓归零才收口
    runner.cancel()


async def test_risk_sized_distribute_failure_reports_error_and_keeps_running():
    class BaseOnlyMT5(MockMT5Client):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def place_market_order(self, *a, **kw):
            self.calls += 1
            if self.calls == 1:
                return super().place_market_order(*a, **kw)
            return {"success": False, "error": "requote"}

    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, mt5=BaseOnlyMT5())
    runner.start()
    await _settle()

    errors = _progress(sent, "error")
    assert errors and "分散仓失败" in errors[0]["message"]
    assert runner.add_count == 0
    assert len(mt5.positions_by_magic(MAGIC)) == 1
    assert not runner.done
    runner.cancel()


async def test_risk_sized_never_evaluates_add_on_rules():
    """模版2 走独立执行路径，不该触碰加仓判定，也不该读 K 线。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent)
    runner.start()
    await _settle()

    _tick(hub, mt5.positions_by_magic(MAGIC), 2399.5)
    await _settle()

    assert hub.metric_calls == []
    assert not _progress(sent, "add_counter")
    runner.cancel()


# ---------------------------------------------------------------------------
# 保证金闸门
#
# 真实事故：GTCGlobalSA 的 BTCUSD.C 合约是 1 手 = 10 BTC，按风险反推出的 3 手
# 需要巨额保证金，账户余额只有 $6,715 → 3,531 次 `No money` 重试 → 强制平仓，
# 实亏 $6,201（而「计划风险」只有 $5,000）。
#
# 闸门的作用：开仓前就发现这笔开不出来，直接拒单并说明原因。
# ---------------------------------------------------------------------------

class _MarginMT5(MockMT5Client):
    """可指定保证金与可用保证金的 mock。"""

    def __init__(self, *, margin_per_lot=0.0, free_margin=100000.0):
        super().__init__()
        self.margin_per_lot = margin_per_lot
        self.free_margin = free_margin
        self.margin_calls: list[float] = []

    def calc_margin(self, symbol, action, volume):
        self.margin_calls.append(volume)
        return self.margin_per_lot * float(volume)

    def account_info(self) -> dict:
        info = super().account_info()
        info["free_margin"] = self.free_margin
        return info


async def test_margin_gate_scales_lot_down_to_fit_limit():
    """保证金超限但缩得动 → 压手数放行（风险更小，是保守方向）。

    总手数 1.02，每手保证金 5000 → 需 5100；可用 10000 → 上限 4000。
    缩到 4000/5000 = 0.8 倍 → 0.8 手，缩完刚好落进上限内。
    """
    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, mt5=_MarginMT5(margin_per_lot=5000.0, free_margin=10000.0),
    )
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert held, "缩手数后应该还能开出来"
    total = sum(p["volume"] for p in held)
    assert total == pytest.approx(0.8), f"总手数应被压到 0.8，实际 {total}"
    # 缩手数不会放大风险
    assert total < TOTAL_LOT
    assert not _progress(sent, "error")
    runner.cancel()


async def test_margin_gate_allows_open_within_limit():
    """保证金在上限内 → 正常开仓，手数不被改。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, mt5=_MarginMT5(margin_per_lot=100.0, free_margin=100000.0),
    )
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 3
    assert sum(p["volume"] for p in held) == pytest.approx(TOTAL_LOT)
    assert not _progress(sent, "error")
    runner.cancel()


async def test_margin_gate_passes_when_margin_unreadable():
    """读不到保证金 → 放行（算不出 ≠ 保证金不够）。"""
    class NoMarginMT5(MockMT5Client):
        def calc_margin(self, symbol, action, volume):
            return None

    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, mt5=NoMarginMT5())
    runner.start()
    await _settle()

    assert len(mt5.positions_by_magic(MAGIC)) == 3
    assert not _progress(sent, "error")
    runner.cancel()


async def test_margin_gate_rejects_when_scale_below_min_lot():
    """缩手数会低于最小手数 → 直接拒单，不要开出不合法的仓位。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, mt5=_MarginMT5(margin_per_lot=100000.0, free_margin=100.0),
    )
    runner.start()
    await _settle()

    assert mt5.positions_by_magic(MAGIC) == []
    errors = _progress(sent, "error")
    assert errors and "保证金" in errors[0]["message"]
    detail = errors[0].get("detail") or {}
    assert detail.get("kind") == "risk_sized_margin_reject"

    finished = _of_type(sent, "strategy_finished")
    assert finished and "margin_rejected" in finished[0]["reason"]
    runner.cancel()


async def test_margin_gate_scaled_market_keeps_sl_distance_conservative():
    """缩手数后，市价成交下一拍重算 SL/TP 不得按原 risk_amount 把止损拉远。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, mt5=_MarginMT5(margin_per_lot=5000.0, free_margin=10000.0),
    )
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert sum(p["volume"] for p in held) == pytest.approx(0.8)
    _tick(hub, held, ENTRY_PRICE)
    await _settle()

    after = mt5.positions_by_magic(MAGIC)
    # 缩手前计划止损距 2.94（PRECISE_SL=2397.06）；若误用原 risk_amount=300 / 0.8 会拉宽到 2396.25
    assert all(p["sl"] == pytest.approx(PRECISE_SL, abs=0.02) for p in after)
    assert all(p["sl"] >= STOP_LOSS for p in after)
    runner.cancel()


async def test_margin_gate_scaled_limit_keeps_sl_distance_conservative():
    """限价模式下缩手数后，精确重算不得按原 risk_amount 把止损拉远。"""
    sent: list = []
    # total_lot=0.29 * 50000 = 14500 > 4000 → 压到 0.08 手
    runner, hub, mt5 = _risk_runner(
        sent,
        mt5=_MarginMT5(margin_per_lot=50000.0, free_margin=10000.0),
        stop_loss=2380.0,
        entry_price=2390.0,
        entry_mode="limit",
    )
    runner.start()
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert orders
    assert sum(o["volume"] for o in orders) == pytest.approx(0.08)
    # 止损保持信号原距（2380.0），绝不能按 300 / 0.08 拉宽到 2352.5
    assert all(o["sl"] == pytest.approx(2380.0, abs=0.02) for o in orders)
    runner.cancel()


async def test_margin_gate_rejects_negative_free_margin():
    """可用保证金为负数时必须拒单，不得放行开仓。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, mt5=_MarginMT5(margin_per_lot=100.0, free_margin=-500.0),
    )
    runner.start()
    await _settle()

    assert mt5.positions_by_magic(MAGIC) == []
    errors = _progress(sent, "error")
    assert errors and "可用保证金" in errors[0]["message"]
    finished = _of_type(sent, "strategy_finished")
    assert finished and "margin_rejected" in finished[0]["reason"]
    runner.cancel()


async def test_zero_base_single_distribute_opens_without_crashing():
    """base_ratio=0 且只有 1 笔分散仓时，首单成交后描述与监控不得因 IndexError 崩溃。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent, base_ratio=0.0, add_batches=1)
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 1
    assert held[0]["comment"] == "R3B1"
    assert not _progress(sent, "error")
    assert not runner.done
    opened = _progress(sent, "open")
    assert opened and "分散仓" in opened[0]["message"]
    runner.cancel()


async def test_risk_sized_resume_respects_scaled_positions_and_margin_gate():
    """重启恢复：1) 已缩手小持仓不补开原计划大单；2) 未缩手但保证金不足时拦住补开。"""
    # 场景 1：原计划底仓 0.30 手，盘上只有曾缩手的 0.10 手 S1
    sent1: list = []
    mt5_1 = MockMT5Client()
    mt5_1.prices_map["XAUUSD"] = ENTRY_PRICE
    mt5_1.place_market_order("XAUUSD", "BUY", 0.10, STOP_LOSS, None, "S1", MAGIC)
    runner1, hub1, mt5_1 = _risk_runner(sent1, mt5=mt5_1)
    runner1.start(resume=True)
    await _settle()
    _tick(hub1, mt5_1.positions_by_magic(MAGIC), ENTRY_PRICE)
    await _settle()

    after1 = mt5_1.positions_by_magic(MAGIC)
    assert len(after1) == 1
    assert after1[0]["sl"] == STOP_LOSS
    runner1.cancel()

    # 场景 2：未缩手底仓 0.30 手，但恢复时可用保证金不足以补开剩余 0.72 手
    sent2: list = []
    mt5_2 = _MarginMT5(margin_per_lot=5000.0, free_margin=1000.0)
    mt5_2.prices_map["XAUUSD"] = ENTRY_PRICE
    mt5_2.place_market_order("XAUUSD", "BUY", 0.30, STOP_LOSS, None, "S1", MAGIC)
    runner2, hub2, mt5_2 = _risk_runner(sent2, mt5=mt5_2)
    runner2.start(resume=True)
    await _settle()
    _tick(hub2, mt5_2.positions_by_magic(MAGIC), ENTRY_PRICE)
    await _settle()

    after2 = mt5_2.positions_by_magic(MAGIC)
    assert len(after2) == 1
    assert after2[0]["sl"] == STOP_LOSS
    assert not runner2.done
    runner2.cancel()


# ---------------------------------------------------------------------------
# 限价开仓（模版2 · entry_mode=limit）
#
# 现价钉在 2400，限价挂 2390、止损 2380：BUY LIMIT 挂在现价下方等回落，
# mock 不会自动成交，正好用来验证「挂单在途」这段状态。
# ---------------------------------------------------------------------------

LIMIT_PRICE = 2390.0
LIMIT_STOP = 2380.0


def _limit_runner(sent: list, *, mt5=None, **rule_over):
    return _risk_runner(
        sent, mt5=mt5, stop_loss=LIMIT_STOP, entry_price=LIMIT_PRICE,
        entry_mode="limit", **rule_over,
    )


async def test_limit_entry_places_pending_orders_not_positions():
    """限价开仓：底仓与分散仓一次全挂上，一笔持仓都不该有。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    assert mt5.positions_by_magic(MAGIC) == []
    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 3                      # 底仓 + 2 分散仓
    assert all(o["pending_kind"] == "limit" for o in orders)
    assert runner.limit_entry is True
    runner.cancel()


async def test_limit_orders_stack_at_entry_price():
    """底仓与分散仓全部挂在信号入场价，不朝止损方向铺开。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    prices = [o["price_open"] for o in mt5.pending_orders_by_magic(MAGIC)]
    assert prices == [LIMIT_PRICE] * 3
    runner.cancel()


async def test_limit_orders_share_signal_stop_and_ladder_tp():
    """限价挂单带精确止损与阶梯止盈：止损按总手数重算，止盈按满档加权系数铺开。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    # 止损按总手数精确重算：300×0.01/(0.29×1) = 10.345 → 2390−10.34 = 2379.66
    assert all(o["sl"] == 2379.66 for o in orders)
    assert not orders[0]["tp"]                   # 底仓不设止盈
    # 止盈跨度 = 300×2.5×0.01/(0.09+0.1×1.5) = 19.65，两档等分
    assert [o["tp"] for o in orders[1:]] == [2405.62, 2421.25]
    assert all(o["tp"] > LIMIT_PRICE for o in orders[1:])
    runner.cancel()


async def test_limit_trade_result_marks_pending():
    """回报要带 pending，否则服务端会把「挂上了」当成「成交了」记进持仓数。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    results = _of_type(sent, "trade_result")
    assert results and results[0]["success"] is True
    assert results[0]["pending"] is True
    runner.cancel()


async def test_limit_not_opened_until_filled():
    """挂单未成交前 _opened 保持 False：一旦挂单被撤，空仓不该被当成「开过又平光」。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    assert runner._opened is False
    orders = mt5.pending_orders_by_magic(MAGIC)
    _tick(hub, [], LIMIT_PRICE + 5, orders=orders)
    await _settle()

    assert runner.done is False
    runner.cancel()


async def test_limit_gone_before_fill_does_not_finish():
    """挂单在途期间即便收到 GONE 也不能收口——首单还没成交过。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    hub.sub.offer(mh.MarketEvent(kind=mh.GONE, symbol="XAUUSD", magic=MAGIC))
    await _settle()

    assert runner.done is False
    assert not _of_type(sent, "strategy_finished")
    runner.cancel()


async def test_limit_fill_marks_opened_and_reports_event():
    """挂单成交那一刻才算真正进场，单独记一笔事件供后台追溯等待时长。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    # 价格回落到挂单价，mock 自动撮合
    mt5.prices_map["XAUUSD"] = LIMIT_PRICE - 5
    held = mt5.positions_by_magic(MAGIC)
    assert held                                   # 至少底仓已成交
    _tick(hub, held, LIMIT_PRICE - 5, orders=mt5.pending_orders_by_magic(MAGIC))
    await _settle()

    assert runner._opened is True
    filled = [
        e for e in _progress(sent, "open")
        if (e.get("detail") or {}).get("kind") == "risk_sized_limit_filled"
    ]
    assert filled and "限价单成交" in filled[0]["message"]
    runner.cancel()


async def test_limit_finishes_after_fill_then_close():
    """成交后再全平，收口链路与市价模式一致。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    mt5.prices_map["XAUUSD"] = LIMIT_PRICE - 5
    held = mt5.positions_by_magic(MAGIC)
    _tick(hub, held, LIMIT_PRICE - 5)
    await _settle()
    assert runner._opened is True

    mt5.close_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(kind=mh.GONE, symbol="XAUUSD", magic=MAGIC))
    await _settle()

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"


async def test_limit_stop_cancels_resting_orders():
    """终止时必须连挂单一起撤：留在盘上的限价单收口后就没人监控了。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 3

    runner.request_stop("close_signal")
    await _settle()

    assert mt5.pending_orders_by_magic(MAGIC) == []
    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"


async def test_limit_reports_pending_order_count():
    """在途挂单笔数要上报，后台才看得出任务是在等成交而不是空转。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    opened = _progress(sent, "open")[0]
    assert opened["pending_orders"] >= 1
    assert opened["position_count"] == 0
    runner.cancel()


async def test_limit_sizing_uses_single_stop_distance():
    """限价手数按入场价到止损价的单值距离反推，与市价同一口径。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    detail = _progress(sent, "open")[0]["detail"]
    assert detail["entry_mode"] == "limit"
    assert detail["risk_used"] <= 300.0
    sl_span = abs(LIMIT_PRICE - LIMIT_STOP)
    assert detail["loss_per_lot"] == sl_span / 0.01
    orders = mt5.pending_orders_by_magic(MAGIC)
    worst = sum(
        o["volume"] * abs(o["price_open"] - LIMIT_STOP) for o in orders
    ) / 0.01
    assert worst <= 300.0 + 1e-6
    runner.cancel()


async def test_limit_without_entry_price_fails_fast():
    """限价模式缺入场价：算不出挂在哪，直接收口而不是退回市价。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(
        sent, stop_loss=LIMIT_STOP, entry_mode="limit",
    )
    runner.start()
    await _settle()

    assert mt5.pending_orders_by_magic(MAGIC) == []
    assert mt5.positions_by_magic(MAGIC) == []
    errors = _progress(sent, "error")
    assert errors and "入场价" in errors[0]["message"]
    assert runner.done


async def test_market_mode_places_no_pending_orders():
    """市价模式一张挂单都不该有，挂单能力只对显式配置的策略开放。"""
    sent: list = []
    runner, hub, mt5 = _risk_runner(sent)
    runner.start()
    await _settle()

    assert mt5.pending_orders_by_magic(MAGIC) == []
    assert len(mt5.positions_by_magic(MAGIC)) == 3
    assert runner.limit_entry is False


async def test_limit_cancel_pending_done_keeps_positions_when_filled():
    """主节点撤单同步：撤剩余挂单、保留已成交持仓，按 done 收口。

    用「只成交了底仓」的场景：mock 撮合一部分限价单后，剩下的挂单由
    `request_cancel_pending` 撤掉，持仓原样保留，收口状态必须是 done 且
    residual=0（残留持仓是「部分成交保留下来的」，不是「该平的没平掉」）。
    """
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()
    mt5.auto_fill_pending = False
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 3

    # 只让底仓成交（其余挂单保留），模拟「部分成交」后主节点撤单
    base_ticket = min(
        mt5.pending_orders_by_magic(MAGIC), key=lambda o: o["ticket"],
    )["ticket"]
    assert mt5.fill_pending_order(base_ticket) is True
    assert mt5.positions_by_magic(MAGIC), "前置：底仓已成交"
    runner.request_cancel_pending(reason="leader_cancelled")
    await _settle(10)

    assert runner.done is True
    assert mt5.pending_orders_by_magic(MAGIC) == [], "剩余挂单必须撤掉"
    assert mt5.positions_by_magic(MAGIC), "已成交的持仓必须保留，不能平掉"
    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    assert finished[0]["residual_positions"] == 0
    assert finished[0]["reason"] == "leader_cancelled"
    assert hub.unsubscribed is True


async def test_limit_cancel_pending_without_fill_finishes_done():
    """一笔都没成交时撤单：撤掉全部挂单，空仓按 done 收口。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    runner.request_cancel_pending()
    await _settle(10)

    assert runner.done is True
    assert mt5.pending_orders_by_magic(MAGIC) == []
    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"


async def test_limit_partial_cancel_removes_only_target_batch_and_continues():
    """部分撤单：只撤指定档位，任务继续跑，也不改持仓。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    before = mt5.pending_orders_by_magic(MAGIC)
    assert len(before) >= 3
    target = before[1]["comment"]  # 通常是 R3B1
    runner.request_cancel_batches(comments=[target], reason="leader_partial_cancel")
    await _settle(10)

    left_comments = [o["comment"] for o in mt5.pending_orders_by_magic(MAGIC)]
    assert target not in left_comments, "目标档位必须被撤掉"
    assert len(left_comments) == len(before) - 1, "只撤目标档位，其余保留"
    assert runner.done is False, "部分撤单不得收口任务"
    assert not _of_type(sent, "strategy_finished"), "部分撤单不上报终态"
    runner.cancel()


async def test_limit_partial_cancel_matches_base_order_by_normalized_key():
    """回归：主节点撤**底仓**时，服务端下发的是归一化档位键 `R3B0`，
    但跟单节点底仓挂单的真实备注是 `S{task_id}`（两个节点 task_id 不同）。

    节点侧若按原始备注精确比对，`'S800758' in {'R3B0'}` 永远不成立 ——
    撤单指令会「匹配不到任何挂单」而被当成已完成，**底仓撤不掉**。
    这里验证节点侧也要用同一套归一化口径。
    """
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    before = mt5.pending_orders_by_magic(MAGIC)
    assert len(before) >= 3

    # 把某一档的备注改成底仓形态 `S{task_id}`（跨节点 task_id 不同）
    base = before[0]
    base["comment"] = f"S{runner.task_id}"
    target = base["comment"]

    # 服务端下发的是归一化键 `R3B0`
    runner.request_cancel_batches(comments=["R3B0"], reason="leader_partial_cancel")
    await _settle(10)

    left_comments = [o["comment"] for o in mt5.pending_orders_by_magic(MAGIC)]
    assert target not in left_comments, (
        f"归一化键 R3B0 必须能配到底仓备注 {target}，实际剩余 {left_comments}"
    )
    assert len(left_comments) == len(before) - 1, "只撤目标档位，其余保留"
    assert runner.done is False, "部分撤单不得收口任务"
    runner.cancel()


async def test_limit_partial_cancel_is_idempotent_when_batch_already_filled():
    """目标档位已成交（不在挂单里）时视为完成，不重复撤、不收口。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    runner.request_cancel_batches(comments=["R3B999"], reason="leader_partial_cancel")
    await _settle(10)
    assert runner.done is False
    assert not _of_type(sent, "strategy_finished")
    runner.cancel()


async def test_cancel_pending_ignored_after_finished():
    """已收口的任务再收到撤单指令：不重复上报收口。"""
    sent: list = []
    runner, hub, mt5 = _limit_runner(sent)
    runner.start()
    await _settle()

    runner.request_cancel_pending()
    await _settle(10)
    count = len(_of_type(sent, "strategy_finished"))

    runner.request_cancel_pending()
    await _settle(10)
    assert len(_of_type(sent, "strategy_finished")) == count
    runner.cancel()


async def test_add_on_strategy_is_not_treated_as_risk_sized():
    """模版1 的执行路径不受新分支影响。"""
    sent: list = []
    runner, _ = _runner(sent)
    assert runner.risk_sized is False


# ---------------------------------------------------------------------------
# 模版3：网格交易
# ---------------------------------------------------------------------------

GRID_LOWER = 2300.0
GRID_UPPER = 2400.0
GRID_PRICE = 2350.0


def grid_rule(**over) -> dict:
    rule = {
        "type": 4, "status": 1, "action": "all",
        "price_lower": GRID_LOWER, "price_upper": GRID_UPPER,
        "grid_count": 10, "grid_mode": "arithmetic",
        "grid_side": "long", "lot_per_grid": 0.01,
        "total_lot_limit": 0.0, "trigger_price": 0.0,
        "stop_lower": 0.0, "stop_upper": 0.0,
        "close_on_stop": True,
    }
    rule.update(over)
    return rule


def _grid_runner(sent: list, *, mt5=None, **rule_over):
    client = mt5 or MockMT5Client()
    client.prices_map["XAUUSD"] = GRID_PRICE
    # 挂单网格的出场靠券商端止盈：出场价写在挂单的止盈上，成交后到价自动平仓。
    # 不打开它就验不到「网格吃差价」这条主链路。
    client.auto_settle_sl_tp = True
    hub = FakeHub()

    async def send(payload: dict) -> None:
        sent.append(payload)

    async def _exec(fn, *args):
        return fn(*args)

    runner = StrategyRunner(
        task_id=1, magic=MAGIC, group_id="g1", signal_id="s1",
        entry={"action": "BUY", "symbol": "XAUUSD", "volume": 0.1},
        strategy={"name": "金网格", "template_id": "tpl_3",
                  "rules": [grid_rule(**rule_over)]},
        mt5=client, hub=hub, exec_fn=_exec, send_fn=send, report_interval=1.0,
    )
    return runner, hub, client


async def test_grid_mode_and_hold_when_empty_subscribe():
    sent: list = []
    runner, hub, _ = _grid_runner(sent)
    assert runner.is_grid is True
    assert runner.risk_sized is False
    runner.start()
    await _settle()
    assert hub.sub is not None
    assert hub.sub.hold_when_empty is True
    runner.cancel()


async def test_grid_places_pending_orders_below_price():
    """挂单网格启动：现价下方的格位挂 BUY LIMIT，出场价写在止盈上。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent)
    runner.start()
    await _settle()

    opened = _progress(sent, "open")
    assert opened
    assert opened[0]["detail"]["kind"] == "grid_plan"
    # 2350 在 2300~2400、10 格（间距 10）时，入场价低于现价的格都可挂；
    # 入场价正好等于现价的那一格（2350）挂上即成交，不留在盘上
    assert opened[0]["detail"]["placed_levels"] == [0, 1, 2, 3, 4, 5]

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 5
    for order in orders:
        # 每张单都带出场价（出场价 = 入场价 + 一格）
        assert order["tp"] > order["price_open"]
        assert order["comment"].startswith("G4L")
    # 入场价正好等于现价的那一格（2350）挂上即成交，其余还在盘上等
    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 1
    assert held[0]["price_open"] == 2350.0
    assert not runner.done
    runner.cancel()


async def test_grid_pending_orders_carry_exit_price():
    """每一格吃的差价 = 出场价 - 入场价，正好一格。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent)
    runner.start()
    await _settle()

    plan = runner._grid_plan
    for order in mt5.pending_orders_by_magic(MAGIC):
        level = grid_trading.parse_grid_comment(order["comment"])
        assert level is not None
        assert order["price_open"] == grid_trading.entry_price(plan, level)
        assert order["tp"] == grid_trading.exit_price(plan, level)
    runner.cancel()


async def test_grid_empty_positions_do_not_finish():
    """空仓不收口：投递空持仓事件后任务继续存活。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent)
    runner.start()
    await _settle()

    _tick(hub, [], GRID_PRICE, mt5.pending_orders_by_magic(MAGIC))
    await _settle()
    assert not _of_type(sent, "strategy_finished")
    assert not runner.done
    runner.cancel()


async def test_grid_fill_moves_pending_to_holding():
    """挂单成交：这一格从「在途」转成「持仓」，出场交给券商止盈。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(
        sent, grid_count=4, price_lower=100.0, price_upper=110.0,
    )
    mt5.prices_map["XAUUSD"] = 106.0
    runner.start()
    await _settle()

    # 106 时挂入场价低于现价的格：100 / 102.5 / 105
    plan = runner._grid_plan
    assert set(plan.pending) == {0, 1, 2}

    # 跌到 99 → 挂在 100 的那张单成交（BUY LIMIT 要 ask ≤ 挂单价才成交）
    mt5.prices_map["XAUUSD"] = 99.0
    positions = mt5.positions_by_magic(MAGIC)
    assert positions, "跌到入场价时挂单应成交"
    _tick(hub, positions, 99.0, mt5.pending_orders_by_magic(MAGIC))
    await _settle()

    assert plan.holdings, "成交后这一格应转入持仓映射"
    assert 0 not in plan.pending, "成交后不应还在途"
    fills = _progress(sent, "grid_add")
    assert fills
    assert fills[0]["detail"]["kind"] == "grid_fill"
    # 成交的持仓带着出场价（券商端止盈）
    filled = positions[0]
    assert filled["tp"] > filled["price_open"]
    runner.cancel()


async def test_grid_broker_tp_closes_level():
    """价格涨到出场价：券商端止盈平掉这一格，节点只观察结果。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(
        sent, grid_count=4, price_lower=100.0, price_upper=110.0,
    )
    mt5.prices_map["XAUUSD"] = 106.0
    runner.start()
    await _settle()

    mt5.prices_map["XAUUSD"] = 99.0
    positions = mt5.positions_by_magic(MAGIC)
    assert positions
    _tick(hub, positions, 99.0, mt5.pending_orders_by_magic(MAGIC))
    await _settle()

    # 涨到格 0 的出场价 102.5 → 券商止盈
    mt5.prices_map["XAUUSD"] = 103.0
    remaining = mt5.positions_by_magic(MAGIC)
    _tick(hub, remaining, 103.0, mt5.pending_orders_by_magic(MAGIC))
    await _settle()

    plan = runner._grid_plan
    assert 0 not in plan.holdings, "止盈后这一格应从持仓映射摘掉"
    closes = _progress(sent, "close_partial")
    assert closes
    assert "止盈" in closes[0]["message"]
    runner.cancel()


async def test_grid_stop_lower_terminates_and_closes():
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent, stop_lower=2290.0, close_on_stop=True)
    runner.start()
    await _settle()
    assert mt5.pending_orders_by_magic(MAGIC)

    _tick(hub, mt5.positions_by_magic(MAGIC), 2285.0,
          mt5.pending_orders_by_magic(MAGIC))
    await _settle(10)

    finished = _of_type(sent, "strategy_finished")
    assert finished
    assert finished[0]["status"] == "done"
    assert mt5.positions_by_magic(MAGIC) == []
    # 收口前盘上的挂单必须撤干净
    assert mt5.pending_orders_by_magic(MAGIC) == []


async def test_grid_breakout_without_trailing_keeps_range():
    """没开追踪时突破上限只是无格可卖，网格区间保持不变。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(
        sent, grid_count=4,
        price_lower=100.0, price_upper=110.0,
    )
    mt5.prices_map["XAUUSD"] = 106.0
    runner.start()
    await _settle()

    _tick(hub, mt5.positions_by_magic(MAGIC), 111.0)
    await _settle()

    assert not _progress(sent, "grid_shift")
    assert runner._grid_plan.levels[-1] == 110.0
    runner.cancel()


async def test_grid_trailing_up_shifts_range_on_breakout():
    """开了向上追踪：突破上限不停机，网格整体上移一格继续跑。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(
        sent, grid_count=4,
        price_lower=100.0, price_upper=110.0, trailing_up=True,
        stop_lower=95.0,
    )
    mt5.prices_map["XAUUSD"] = 106.0
    runner.start()
    await _settle()

    _tick(hub, mt5.positions_by_magic(MAGIC), 111.0)
    await _settle()

    shifts = _progress(sent, "grid_shift")
    assert shifts
    detail = shifts[0]["detail"]
    assert detail["kind"] == "grid_shift"
    assert detail["steps"] == 1
    assert detail["price_lower"] == 102.5
    assert detail["price_upper"] == 112.5
    assert detail["stop_lower"] == 97.5      # 止损同步上移
    assert not runner.done
    runner.cancel()


async def test_grid_trailing_cancels_and_replaces_pending():
    """平移：旧格线的挂单要撤掉，按新格线重挂（挂单价与出场价得对上）。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(
        sent, grid_count=4, price_lower=100.0, price_upper=110.0,
        trailing_up=True, stop_lower=95.0,
    )
    mt5.prices_map["XAUUSD"] = 106.0
    runner.start()
    await _settle()

    # 106 时能挂入场价低于 106 的格：100 / 102.5 / 105
    before = mt5.pending_orders_by_magic(MAGIC)
    assert {o["price_open"] for o in before} == {100.0, 102.5, 105.0}

    _tick(hub, mt5.positions_by_magic(MAGIC), 111.0,
          mt5.pending_orders_by_magic(MAGIC))
    await _settle(10)

    shifts = _progress(sent, "grid_shift")
    assert shifts
    plan = runner._grid_plan
    assert plan.levels[-1] == 112.5
    # 平移后盘上的单必须全按新格线：旧价位一张都不留
    after = mt5.pending_orders_by_magic(MAGIC)
    for order in after:
        assert order["price_open"] in plan.levels
        # 出场价也跟着新格线走，两条线始终是相邻的两条
        assert order["tp"] in plan.levels
    runner.cancel()


async def test_grid_pending_orders_carry_stop_price():
    """挂单上带着终止价当止损：成交即武装，节点断线期间网格仍受保护。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent, stop_lower=2280.0)
    runner.start()
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert orders
    for order in orders:
        # 多头：终止价（stop_lower）在入场价的亏损侧
        assert order["sl"] == 2280.0
        assert order["sl"] < order["price_open"]
    runner.cancel()


async def test_grid_pending_orders_have_no_stop_when_not_closing():
    """「停止但保留持仓」的配置不能挂止损——那等于让券商替用户平仓。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent, stop_lower=2280.0, close_on_stop=False)
    runner.start()
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert orders
    for order in orders:
        assert order["sl"] == 0.0
    runner.cancel()


async def test_grid_stop_price_aligns_positions_after_trailing():
    """平移后终止价跟着移动，已成交持仓的止损要一起改。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(
        sent, grid_count=4, price_lower=100.0, price_upper=110.0,
        trailing_up=True, stop_lower=95.0,
    )
    mt5.prices_map["XAUUSD"] = 106.0
    runner.start()
    await _settle()

    # 105 格成交：让价格走到 105 让那一格挂上并成交
    mt5.prices_map["XAUUSD"] = 105.0
    held = mt5.positions_by_magic(MAGIC)
    assert held, "应有一格成交"
    assert held[0]["sl"] == 95.0

    # 突破上限 → 网格上移一格，终止价 95 → 97.5
    mt5.prices_map["XAUUSD"] = 111.0
    _tick(hub, mt5.positions_by_magic(MAGIC), 111.0,
          mt5.pending_orders_by_magic(MAGIC))
    await _settle(10)

    plan = runner._grid_plan
    assert plan is not None
    assert plan.stop_lower == 97.5
    # 持仓的止损要跟着新终止价走，不能还守着老价
    for pos in mt5.positions_by_magic(MAGIC):
        assert pos["sl"] == 97.5
    runner.cancel()


async def test_grid_broker_stop_hit_terminates_grid():
    """券商端止损平掉某一格 → 整网该收，不能继续挂着单跑。

    复现断线窗口：节点离线期间价格击穿终止价，券商按持仓上的止损把它平掉；
    价格随后回升。节点重连后只看到「这一格没了」+ 出场原因是止损——
    没有这层识别，网格会带着已被平掉的仓位继续跑。
    """
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent, stop_lower=2290.0)
    mt5.prices_map["XAUUSD"] = 2300.0
    runner.start()
    await _settle()

    # 第一拍：让节点看到成交，持仓进入格位映射
    _tick(hub, mt5.positions_by_magic(MAGIC), 2300.0,
          mt5.pending_orders_by_magic(MAGIC))
    await _settle(10)
    held = mt5.positions_by_magic(MAGIC)
    assert held, "应有一格成交"
    assert held[0]["sl"] == 2290.0

    # 价格击穿终止价 → 券商按持仓上的止损平掉这一格
    mt5.prices_map["XAUUSD"] = 2285.0
    assert mt5.positions_by_magic(MAGIC) == []
    # 价格随后回升到终止价之上：节点侧的「现价触达终止价」判定不会触发，
    # 只有「出场原因是券商止损」这条路径能认出网格该收了
    mt5.prices_map["XAUUSD"] = 2305.0
    _tick(hub, mt5.positions_by_magic(MAGIC), 2305.0,
          mt5.pending_orders_by_magic(MAGIC))
    await _settle(10)

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    assert "终止价" in finished[0]["reason"]
    # 盘上不能残留挂单
    assert mt5.pending_orders_by_magic(MAGIC) == []


async def test_grid_replaces_cancelled_pending():
    """挂单被撤后要补挂回去——撤掉的那一格不能就空着。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent)
    runner.start()
    await _settle()

    before = {o["ticket"] for o in mt5.pending_orders_by_magic(MAGIC)}
    assert before

    # 券商撤掉一张挂单：下一轮事件里它既不在盘上也不在持仓里
    victim = sorted(before)[0]
    mt5.cancel_order(victim)
    _tick(hub, [], GRID_PRICE, mt5.pending_orders_by_magic(MAGIC))
    await _settle(10)

    after = {o["ticket"] for o in mt5.pending_orders_by_magic(MAGIC)}
    assert victim not in after, "被撤的单不该还在盘上"
    assert after, "撤掉后应补挂回来"
    runner.cancel()


async def test_grid_disabled_rule_fails_closed():
    """tpl_3 的网格规则被关掉时直接失败，不能回退成用信号手数开普通市价单。"""
    sent: list = []
    runner, _hub, mt5 = _grid_runner(sent, status=0)
    assert runner.is_grid is False
    runner.start()
    await _settle()

    assert mt5.positions_by_magic(MAGIC) == []
    assert not _of_type(sent, "trade_result")
    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "failed"
    assert "strategy_rule_missing" in finished[0]["reason"]


async def test_grid_rejects_netting_account():
    """净持仓账户会把同品种仓位合并，逐格 ticket 的模型不成立，必须拒绝启动。"""
    sent: list = []
    client = MockMT5Client()
    client.margin_mode = "netting"
    runner, _hub, mt5 = _grid_runner(sent, mt5=client)
    runner.start()
    await _settle()

    assert mt5.positions_by_magic(MAGIC) == []
    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "failed"
    assert "hedging" in finished[0]["reason"]


async def test_grid_close_on_stop_false_detaches_with_positions():
    """不清仓的配置只停止交易；持仓还在就不能报终态，否则占位被放掉没人管。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent, stop_lower=2290.0, close_on_stop=False)
    runner.start()
    await _settle()
    # 先让一格成交，才有持仓可留
    mt5.prices_map["XAUUSD"] = 2300.0
    held = mt5.positions_by_magic(MAGIC)
    assert held

    _tick(hub, held, 2285.0, mt5.pending_orders_by_magic(MAGIC))
    await _settle(10)

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "detached"
    assert finished[0]["residual_positions"] == len(held)
    # 持仓原样保留，网格也不再交易
    assert len(mt5.positions_by_magic(MAGIC)) == len(held)
    assert not runner.done

    # 持仓被外部平光后才真正收口
    mt5.close_by_magic(MAGIC)
    _tick(hub, [], 2280.0)
    await _settle(10)
    assert [f for f in _of_type(sent, "strategy_finished") if f["status"] == "done"]


async def test_grid_close_on_stop_false_cancels_pending_orders():
    """「停止但保留持仓」：网格不跑了，盘上的入场挂单必须撤掉。

    留着它们等于网格还在跑——价格回来还会成交出新仓，而配置说了不清仓。
    """
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent, stop_lower=2290.0, close_on_stop=False)
    runner.start()
    await _settle()

    # 2350 这一格已成交（入场价正好等于现价），其余格位还在盘上等成交
    held = mt5.positions_by_magic(MAGIC)
    assert held
    assert mt5.pending_orders_by_magic(MAGIC), "应还有在途挂单"

    # 价格跌破终止价。挂单还没成交就被撤掉——不能等它们成交成新仓。
    _tick(hub, held, 2285.0, mt5.pending_orders_by_magic(MAGIC))
    await _settle(10)

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "detached"
    # 持仓原样保留，但挂单一张都不留
    assert len(mt5.positions_by_magic(MAGIC)) == len(held)
    assert mt5.pending_orders_by_magic(MAGIC) == []


async def test_stop_with_residual_positions_reports_non_terminal():
    """平不干净时上报 stop_failed 并继续重试，不能当成已收口。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(sent)
    runner.start()
    await _settle()
    # 先让一格成交，才有持仓可留
    mt5.prices_map["XAUUSD"] = 2299.0
    assert mt5.positions_by_magic(MAGIC)

    real_close_by_magic = mt5.close_by_magic
    mt5.close_by_magic = lambda magic: {"success": False, "error": "market closed"}
    runner.request_stop("stop_command")
    await _settle(10)

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "stop_failed"
    assert finished[0]["residual_positions"] > 0
    assert not runner.done

    # 券商恢复后下一轮重试就能真正收口
    mt5.close_by_magic = real_close_by_magic
    hub.sub.wake()
    await _settle(10)
    assert [f for f in _of_type(sent, "strategy_finished") if f["status"] == "done"]
    assert mt5.positions_by_magic(MAGIC) == []


async def test_runner_crash_with_open_positions_reports_faulted():
    """崩溃时持仓还在：报非终态 faulted，别让服务端把占位放掉。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(
        sent, grid_count=4, price_lower=100.0, price_upper=110.0,
    )
    mt5.prices_map["XAUUSD"] = 106.0
    runner.start()
    await _settle()

    # 跌到 99 → 挂在 100 / 102.5 / 105 的三张单成交
    mt5.prices_map["XAUUSD"] = 99.0
    held = mt5.positions_by_magic(MAGIC)
    assert len(held) == 3
    _tick(hub, held, 99.0, mt5.pending_orders_by_magic(MAGIC))
    await _settle()

    def boom(*_args, **_kwargs):
        raise RuntimeError("terminal gone")

    # 读品种规格时终端崩了：持仓还在，不能报终态
    mt5.symbol_spec = boom
    runner._grid_spec = None      # 清掉缓存，逼它重新读一次
    _tick(hub, held, 99.5, mt5.pending_orders_by_magic(MAGIC))
    await _settle(10)

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "faulted"
    assert finished[0]["residual_positions"] == 3
    assert len(mt5.positions_by_magic(MAGIC)) == 3


async def test_grid_resume_prefers_runtime_levels_over_price_guess():
    """有 runtime 时按落库网格线还原，不按现价重新猜平移量。"""
    sent: list = []
    client = MockMT5Client()
    # 绝对格位 4（相对 3 + shift 1）：区间已上移到 [102.5, 112.5]
    client.place_market_order("XAUUSD", "BUY", 0.01, None, None, "G4L4", MAGIC)
    runtime = {
        "triggered": True,
        "shift_count": 1,
        "levels": [102.5, 105.0, 107.5, 110.0, 112.5],
        "stop_lower": 97.5,
        "stop_upper": 0.0,
        "side": "BUY",
        "lot_per_grid": 0.01,
    }
    runner, hub, mt5 = _grid_runner(
        sent, mt5=client, grid_count=4,
        price_lower=100.0, price_upper=110.0, trailing_up=True, stop_lower=95.0,
    )
    runner._resume_runtime = runtime
    # 现价仍在原区间内：若走猜测路径不会平移；有 runtime 必须还原到 shift=1
    mt5.prices_map["XAUUSD"] = 106.0

    runner.start(resume=True)
    await _settle()
    _tick(hub, mt5.positions_by_magic(MAGIC), 106.0)
    await _settle(10)

    assert runner._grid_plan is not None
    assert runner._grid_plan.shift_count == 1
    assert runner._grid_plan.levels[0] == 102.5
    assert runner._grid_plan.levels[-1] == 112.5
    assert 3 in runner._grid_plan.holdings  # 绝对 4 → 相对 3
    runtime = runner._grid_runtime_payload()
    assert runtime is not None
    assert runtime["shift_count"] == 1
    assert runtime["levels"][0] == 102.5
    runner.cancel()


async def test_grid_resume_terminates_when_price_already_past_stop():
    """恢复时现价已跌破止损：第一轮事件就要收口，不能等下一次穿越。"""
    sent: list = []
    client = MockMT5Client()
    client.place_market_order("XAUUSD", "BUY", 0.01, None, None, "G4L5", MAGIC)
    runner, hub, mt5 = _grid_runner(sent, mt5=client, stop_lower=2290.0)
    mt5.prices_map["XAUUSD"] = 2285.0

    runner.start(resume=True)
    await _settle()
    _tick(hub, mt5.positions_by_magic(MAGIC), 2285.0)
    await _settle(10)

    finished = _of_type(sent, "strategy_finished")
    assert finished and finished[0]["status"] == "done"
    assert "止损" in finished[0]["reason"]
    assert mt5.positions_by_magic(MAGIC) == []


async def test_grid_trailing_comment_carries_absolute_level():
    """平移后新挂的格位备注记绝对格位号，重连才对得上原来那一格。"""
    sent: list = []
    runner, hub, mt5 = _grid_runner(
        sent, grid_count=4,
        price_lower=100.0, price_upper=110.0, trailing_up=True,
    )
    mt5.prices_map["XAUUSD"] = 106.0
    runner.start()
    await _settle()

    _tick(hub, [], 111.0)
    await _settle()
    assert runner._grid_plan.shift_count == 1

    # 新区间 [102.5, 112.5]：平移后重挂的单按绝对格位编号
    plan = runner._grid_plan
    for order in mt5.pending_orders_by_magic(MAGIC):
        level = grid_trading.parse_grid_comment(order["comment"])
        assert level is not None
        # 相对格位 + 平移格数 = 绝对格位
        assert level == plan.absolute_index(plan.relative_index(level))
        assert order["comment"] == grid_trading.grid_comment(level)
    runner.cancel()


OTHER_MAGIC = 900000002


def _addon_pl_rule(**over) -> dict:
    rule = counter_rule()
    rule["float_pl_ratio"] = {
        "enabled": False, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
    }
    rule["lot_pl_tiers"] = {
        "enabled": False, "batch_count": 2, "close_action": "all",
        "tiers": [
            {"min_lot": 0.1, "pl_amount": 50.0},
            {"min_lot": 0.5, "pl_amount": 100.0},
        ],
    }
    rule.update(over)
    return rule


async def test_open_and_add_attach_tp_sl_on_the_order():
    """开仓和加仓的市价单发出时就要带上共同止盈止损，不能等下一拍改单。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(
            float_pl_ratio={
                "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
            },
            lot_pl_tiers=_lot_tiers(),
        )]},
    )
    runner.start()
    await _settle()

    first = mt5.positions_by_magic(MAGIC)[0]
    # 成交按报价中间价 2330；止损止盈按开仓侧卖价预估后直接写进市价单
    assert first["sl"] == 2130.06
    assert first["tp"] == 2331.06

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"], point=0.01,
    ))
    await _settle()

    pending = mt5.pending_orders_by_magic(MAGIC)
    assert len(pending) == 1
    assert pending[0]["ticket"] != first["ticket"]
    # 逆势限价挂单不写止损止盈：限价成交后由 _lot_sltp_sync 按真实持仓重算
    assert pending[0]["sl"] == 0
    assert pending[0]["tp"] == 0
    assert len(mt5.positions_by_magic(MAGIC)) == 1
    runner.cancel()


async def test_counter_limit_fills_and_stops_are_written_afterwards():
    """逆势限价裸单成交后，持仓上必须被补上止损止盈。

    挂单不写止损止盈（限价会被推到现价下方很深，按现价算的止损可能落到入场价
    上方而被券商拒单），风险控制只能靠成交后的重算改单补上。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(
            float_pl_ratio={
                "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
            },
            lot_pl_tiers=_lot_tiers(),
        )]},
    )
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"], point=0.01,
    ))
    await _settle()

    pending = mt5.pending_orders_by_magic(MAGIC)
    assert len(pending) == 1
    assert pending[0]["sl"] == 0
    assert pending[0]["tp"] == 0

    # 价格压到挂单价下方，限价成交
    fill_px = pending[0]["price_open"]
    mt5.prices_map["XAUUSD"] = fill_px - 0.5
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=fill_px - 0.5, point=0.01,
    ))
    await _settle()

    filled = mt5.positions_by_magic(MAGIC)
    assert len(filled) == 2
    # 成交的那一笔必须已经被补上止损止盈
    for pos in filled:
        assert pos["sl"], f"ticket {pos['ticket']} 没有止损"
        assert pos["tp"], f"ticket {pos['ticket']} 没有止盈"
    runner.cancel()


async def test_legacy_counter_limit_with_stops_gets_them_cleared():
    """升级前挂的老单还带着止损止盈时，要顺手清掉。

    那种止损是按现价算的，限价被推远后可能落到入场价上方，券商会直接拒单。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(
            float_pl_ratio={
                "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
            },
            lot_pl_tiers=_lot_tiers(),
        )]},
    )
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=held[0]["price_open"], point=0.01,
    ))
    await _settle()

    pending = mt5.pending_orders_by_magic(MAGIC)
    assert len(pending) == 1
    # 模拟升级前挂的老单：带上了止损止盈
    pending[0]["sl"] = 2200.0
    pending[0]["tp"] = 2400.0

    # 再来一拍，节点要对齐这张单
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)),
        price=held[0]["price_open"], point=0.01,
    ))
    await _settle()

    cleaned = mt5.pending_orders_by_magic(MAGIC)
    assert len(cleaned) == 1
    assert cleaned[0]["sl"] == 0
    assert cleaned[0]["tp"] == 0
    runner.cancel()


async def test_signal_float_pl_writes_stop_not_market_close():
    """盈亏比按 |比例| × 余额写成止损，浮亏本身不平仓，其它魔术号不动。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(float_pl_ratio={
            "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
        })]},
    )
    runner.start()
    await _settle()

    mt5.place_market_order("XAUUSD", "BUY", 0.2, magic=OTHER_MAGIC)
    for p in mt5._positions:
        if int(p.get("magic") or 0) == MAGIC:
            p["profit"] = -2000.0

    held = [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC]
    open_px = held[0]["price_open"]
    _tick(hub, held, open_px)
    await _settle()

    # 亏损金额 10000*20% = 2000；0.1 手每美元 10，止损距离 200
    pos = mt5.positions_by_magic(MAGIC)[0]
    assert pos["sl"] == open_px - 200
    assert pos["tp"] == 0
    assert mt5.positions_by_magic(OTHER_MAGIC)[0]["sl"] == 0
    assert not _of_type(sent, "strategy_finished")
    runner.cancel()


async def test_signal_stop_recalculates_on_open_not_on_close():
    """新开一单才重算止损；手动平掉一单后，剩下的单保持上一次止损价。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(float_pl_ratio={
            "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
        })]},
    )
    runner.start()
    await _settle()
    held = [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC]
    open_px = held[0]["price_open"]
    _tick(hub, held, open_px)
    await _settle()
    assert mt5.positions_by_magic(MAGIC)[0]["sl"] == open_px - 200

    opened = mt5.place_market_order("XAUUSD", "BUY", 0.1, magic=MAGIC)
    _tick(hub, [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC], open_px)
    await _settle()
    assert {p["sl"] for p in mt5.positions_by_magic(MAGIC)} == {open_px - 100}

    assert mt5.close_ticket(opened["order"])["success"] is True
    _tick(hub, [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC], open_px)
    await _settle()
    left = mt5.positions_by_magic(MAGIC)
    assert len(left) == 1
    assert left[0]["sl"] == open_px - 100
    runner.cancel()


def _lot_tiers(**over) -> dict:
    """两档分档：0.05 手 → 10，0.5 手 → 20。

    批次2 的门槛取 0.5：0.1 手的首单仍命中批次1（这些用例关心的是
    「批次1 的金额怎么用」）；跨档的行为由 `test_signal_lot_pl_*` 单独覆盖。
    """
    tiers = {
        "enabled": True, "batch_count": 2, "close_action": "all",
        "tiers": [
            {"min_lot": 0.05, "pl_amount": 10.0},
            {"min_lot": 0.5, "pl_amount": 20.0},
        ],
    }
    tiers.update(over)
    return tiers


async def test_signal_lot_pl_writes_batch1_stops_and_ignores_price_ticks():
    """批次1金额只写止盈；没开盈亏比时不写止损。报价波动不平仓，手数变化才重算。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(lot_pl_tiers=_lot_tiers())]},
    )
    runner.start()
    await _settle()
    held = [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC]
    open_px = held[0]["price_open"]
    _tick(hub, held, open_px)
    await _settle()

    # D = 10 / ((1/0.01) * 0.1) = 1，不用批次2的 20
    pos = mt5.positions_by_magic(MAGIC)[0]
    assert pos["tp"] == open_px + 1
    assert pos["sl"] == 0
    assert not _of_type(sent, "strategy_finished")

    _tick(hub, [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC], open_px + 0.2)
    await _settle()
    pos = mt5.positions_by_magic(MAGIC)[0]
    assert pos["tp"] == open_px + 1
    assert len(mt5.positions_by_magic(MAGIC)) == 1

    live = next(p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC)
    live["volume"] = 0.2
    _tick(hub, [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC], open_px)
    await _settle()
    pos = mt5.positions_by_magic(MAGIC)[0]
    assert pos["tp"] == open_px + 0.5
    assert pos["sl"] == 0
    noted = _progress(sent, "signal_pl")
    assert noted and noted[-1]["detail"]["amount"] == 10.0
    assert noted[-1]["detail"]["tier_index"] == 0
    runner.cancel()


async def test_signal_take_profit_starts_only_after_min_lot():
    """总手数没到批次1门槛时不写止盈；加仓达标后才算。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(lot_pl_tiers=_lot_tiers(
            tiers=[
                {"min_lot": 0.2, "pl_amount": 10.0},
                {"min_lot": 0.5, "pl_amount": 20.0},
            ],
        ))]},
    )
    runner.start()
    await _settle()
    held = [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC]
    open_px = held[0]["price_open"]
    _tick(hub, held, open_px)
    await _settle()
    assert mt5.positions_by_magic(MAGIC)[0]["tp"] == 0

    mt5.place_market_order("XAUUSD", "BUY", 0.1, magic=MAGIC)
    _tick(hub, [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC], open_px)
    await _settle()
    assert {p["tp"] for p in mt5.positions_by_magic(MAGIC)} == {open_px + 0.5}
    runner.cancel()


async def test_signal_lot_pl_buy_side_keeps_sell():
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(lot_pl_tiers=_lot_tiers(
            batch_count=1, close_action="buy",
            tiers=[{"min_lot": 0.1, "pl_amount": 10.0}],
        ))]},
    )
    runner.start()
    await _settle()
    mt5.place_market_order("XAUUSD", "SELL", 0.1, magic=MAGIC)
    held = [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC]
    _tick(hub, held, held[0]["price_open"])
    await _settle()

    left = mt5.positions_by_magic(MAGIC)
    assert len(left) == 2
    buy = next(p for p in left if p["type"] == "BUY")
    sell = next(p for p in left if p["type"] == "SELL")
    assert buy["tp"] == buy["price_open"] + 1
    assert sell["tp"] == 0
    assert sell["sl"] == 0
    assert not _of_type(sent, "strategy_finished")
    runner.cancel()


async def test_signal_lot_pl_crossed_price_market_closes():
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(lot_pl_tiers=_lot_tiers())]},
    )
    runner.start()
    await _settle()
    held = [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC]
    _tick(hub, held, held[0]["price_open"] + 2)
    await _settle()

    assert mt5.positions_by_magic(MAGIC) == []
    finished = _of_type(sent, "strategy_finished")
    assert finished and "越过共同止盈" in finished[0]["reason"]


async def test_signal_lot_pl_skips_manual_scatter_orders():
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(
        sent, mt5=mt5,
        strategy={"rules": [_addon_pl_rule(lot_pl_tiers=_lot_tiers())]},
    )
    runner.start()
    await _settle()
    mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="M1", magic=MAGIC)
    held = [p for p in mt5._positions if int(p.get("magic") or 0) == MAGIC]
    _tick(hub, held, held[0]["price_open"])
    await _settle()

    left = mt5.positions_by_magic(MAGIC)
    addon = next(p for p in left if not str(p.get("comment") or "").startswith("M"))
    manual = next(p for p in left if str(p.get("comment") or "").startswith("M"))
    assert addon["tp"] == addon["price_open"] + 1
    assert manual["tp"] == 0
    assert manual["sl"] == 0
    runner.cancel()


def _smc_strategy() -> dict:
    return {"rules": [counter_rule(
        batch_enabled=True, batch_action="all", batch_count=1, total_lot_limit=4,
        max_allow_num=10,
        batch_levels=[{
            "pos_from": 1, "pos_to": 4, "calc_type": "fvg", "timeframe": "M5",
            "lot_times": 1.0, "extra_lot": 0, "point": 0,
        }],
    )]}


def _smc_feed(price: float = 2390.0) -> dict:
    return {
        "symbol": "XAUUSDT", "tf": "M5", "received_at": 10.0,
        "levels": [{"type": "fvg", "side": 1, "price": price}],
    }


async def test_smc_waits_for_data_then_touches_once():
    """没有推送时不挂单；推送后先挂限价，成交后同一条记录被覆写也不再用。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy=_smc_strategy())
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    _tick(hub, held, 2400.0)
    await _settle()
    assert runner.add_count == 0
    assert mt5.pending_orders_by_magic(MAGIC) == []

    assert runner.apply_smc(_smc_feed()) is True
    await _settle()
    pending = mt5.pending_orders_by_magic(MAGIC)
    assert len(pending) == 1
    assert pending[0]["price_open"] == 2390.0
    assert pending[0]["comment"].startswith("R1L0F")
    assert runner.add_count == 0
    assert "smc_used" not in (_progress(sent, "cnt_limit")[-1].get("runtime") or {})

    mt5.prices_map["XAUUSD"] = 2389.0
    _tick(hub, mt5.positions_by_magic(MAGIC), 2389.0)
    await _settle()
    assert runner.add_count == 1
    added = next(p for p in mt5.positions_by_magic(MAGIC) if str(p["comment"]).startswith("R1"))
    assert added["comment"].startswith("R1L0F")
    assert len(added["comment"]) == len("R1L0F") + 8
    runtime = _progress(sent, "add_counter")[-1]["runtime"]["smc_used"]
    assert runtime == [added["comment"][-8:]]

    runner.apply_smc(_smc_feed())
    await _settle()
    _tick(hub, mt5.positions_by_magic(MAGIC), 2380.0)
    await _settle()
    assert runner.add_count == 1
    assert len(mt5.positions_by_magic(MAGIC)) == 2
    runner.cancel()


async def test_smc_resume_skips_level_already_on_comment_or_runtime():
    """重连后备注和 runtime 里的已用记录都要认，避免同一价位再加一次。"""
    from strategy_rules import smc_record_key

    sent: list = []
    mt5 = MockMT5Client()
    mt5.prices_map["XAUUSD"] = 2400.0
    key = smc_record_key("XAUUSDT", "M5", "fvg", 1, 2390.0)
    mt5.place_market_order("XAUUSD", "BUY", 0.1, comment="OPEN", magic=MAGIC)
    mt5.place_market_order("XAUUSD", "BUY", 0.1, comment=f"R1L0F{key}", magic=MAGIC)

    runner, hub = _runner(
        sent, mt5=mt5, strategy=_smc_strategy(),
        runtime={"smc_used": ["aaaaaaaa"]},
    )
    runner.apply_smc(_smc_feed())
    runner.start(resume=True)
    await _settle()

    _tick(hub, mt5.positions_by_magic(MAGIC), 2380.0)
    await _settle()
    assert runner.add_count == 1
    assert key in runner._smc_used
    assert "aaaaaaaa" in runner._smc_used
    assert len(mt5.positions_by_magic(MAGIC)) == 2
    runner.cancel()


# --------------------------- 波幅纳入当前 K 线 ---------------------------
def _range_live_strategy(**level_over) -> dict:
    """逆势 + 波幅档位，可选开启「纳入当前 K 线波幅」。"""
    level = {
        "pos_from": 1, "pos_to": 4, "calc_type": "range", "timeframe": "M5",
        "range_include_live": True, "range_live_cap": 1000.0,
        "range_live_refresh": 5,
        "lot_times": 1.0, "extra_lot": 0.0,
    }
    level.update(level_over)
    return {"rules": [counter_rule(
        batch_enabled=True, batch_count=1, total_lot_limit=4, batch_levels=[level],
    )]}


async def test_range_live_reads_via_range_pair_not_bar_metric():
    """开了实时口径的档位，基线与实时必须同源：只走 bar_range_pair。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5, strategy=_range_live_strategy())
    hub.range_pairs["M5"] = (30.0, 60.0)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    _tick(hub, mt5.positions_by_magic(MAGIC), open_px)
    await _settle()

    assert hub.range_pair_calls == [("XAUUSD", "M5", 5.0)]
    # 不该再走只读已收盘的旧路径
    assert hub.metric_calls == []


async def test_range_live_limit_is_pushed_farther():
    """急跌时实时波幅变大，逆势限价被推到更远处。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5, strategy=_range_live_strategy())
    hub.range_pairs["M5"] = (30.0, 60.0)     # 基线 3000 点，实时 6000 点
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    _tick(hub, mt5.positions_by_magic(MAGIC), open_px)
    await _settle()

    pending = mt5.pending_orders_by_magic(MAGIC)
    assert len(pending) == 1
    # 间距取实时 60.0 → 6000 点 → 挂单价 = 锚点 - 60.0
    assert pending[0]["price_open"] == round(open_px - 60.0, 2)


async def test_range_live_limit_without_live_data_uses_baseline():
    """没读到实时值时退回基线，挂单价与未开启时一致。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5, strategy=_range_live_strategy())
    hub.range_pairs["M5"] = (30.0, 0.0)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    _tick(hub, mt5.positions_by_magic(MAGIC), open_px)
    await _settle()

    pending = mt5.pending_orders_by_magic(MAGIC)
    assert len(pending) == 1
    assert pending[0]["price_open"] == round(open_px - 30.0, 2)


async def test_range_live_reports_breakdown_in_progress_detail():
    """后台要能看到「基线 → 实时 → 生效」的明细。"""
    sent: list = []
    mt5 = MockMT5Client()
    runner, hub = _runner(sent, mt5=mt5, strategy=_range_live_strategy())
    hub.range_pairs["M5"] = (30.0, 60.0)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    _tick(hub, mt5.positions_by_magic(MAGIC), open_px)
    await _settle()

    placed = _progress(sent, "cnt_limit")
    assert placed
    detail = placed[-1]["detail"]
    assert detail["baseline_range"] == 30.0
    assert detail["live_range"] == 60.0
    assert detail["effective_range"] == 60.0
    assert detail["range_live_adapted"] is True


async def test_range_live_is_disabled_for_trend_rule():
    """顺势不启用自适应：也不会去读实时口径。"""
    sent: list = []
    mt5 = MockMT5Client()
    level = {
        "pos_from": 1, "pos_to": 4, "calc_type": "range", "timeframe": "M5",
        "range_include_live": True, "range_live_cap": 1000.0,
        "range_live_refresh": 5, "lot_times": 1.0, "extra_lot": 0.0,
    }
    strategy = {"rules": [counter_rule(
        type=2, batch_enabled=True, batch_count=1, total_lot_limit=4,
        batch_levels=[level],
    )]}
    runner, hub = _runner(sent, mt5=mt5, strategy=strategy)
    hub.range_pairs["M5"] = (30.0, 60.0)
    runner.start()
    await _settle()

    open_px = mt5.positions_by_magic(MAGIC)[0]["price_open"]
    _tick(hub, mt5.positions_by_magic(MAGIC), open_px)
    await _settle()

    assert hub.range_pair_calls == []
    # 顺势不挂逆势限价
    assert mt5.pending_orders_by_magic(MAGIC) == []


# --------------------------- 指定价档位（price level） ---------------------------
def _price_level_rule(**over) -> dict:
    """逆势 + 单档指定价：入场 2399、止盈参考价 2410、自有止损 2390。"""
    rule = counter_rule(
        batch_enabled=True, batch_count=1, total_lot_limit=3,
        batch_levels=[{
            "pos_from": 1, "pos_to": 3, "calc_type": "price",
            "price": 2399.0, "price_tp": 2410.0, "price_sl": 2390.0,
            "lot_times": 1.0, "extra_lot": 0.0,
        }],
        lot_pl_tiers={
            "enabled": True,
            "tiers": [
                {"min_lot": 0.1, "pl_amount": 500.0},
                {"min_lot": 0.5, "pl_amount": 800.0},
            ],
        },
    )
    rule.update(over)
    return rule


async def test_price_level_places_pending_at_the_designated_price():
    """命中指定价档位 → 挂一张限价：价格正好是指定价、带自有 SL、无 TP、备注 R1L0X。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    order = orders[0]
    assert order["price_open"] == 2399.0          # 挂单价 = 指定价
    assert order["sl"] == 2390.0                  # 自有止损写进挂单
    assert order["tp"] == 0.0                    # 不写止盈：出场跟大部队阶梯止盈
    assert order["comment"] == "R1L0X"           # 指定价档位的备注
    assert order["pending_kind"] == "limit"      # 现价 2400 在入场价上方 → 等回落
    runner.cancel()


async def test_price_level_volume_is_derived_from_tier1_target():
    """手数按阶梯止盈 1 的目标金额反推：500 / 每手止盈（11 点 = 1100 跳 × $1）。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    # 首单 0.1 手 @2400 → 到止盈参考价 2410 时浮盈 100 美元，抵扣目标：
    # (500 − 100) / 每手止盈 1100 = 0.3636… → 向上取整到 0.01 = 0.37
    assert orders[0]["volume"] == 0.37
    runner.cancel()


async def test_price_level_volume_ignores_lot_times_and_extra_lot():
    """指定价档位的手数不看「倍数 / 手数」——它们对它无效。

    手数只由「阶梯止盈 1 的目标金额」反推。把倍数调到 5、追加手数调到 3，
    挂出来的单手数必须一模一样（前端也不展示这两个字段）。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    rule["batch_levels"] = [{
        "pos_from": 1, "pos_to": 3, "calc_type": "price",
        "price": 2399.0, "price_tp": 2410.0, "price_sl": 2390.0,
        "lot_times": 5.0, "extra_lot": 3.0,
    }]
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    # 与 test_price_level_volume_is_derived_from_tier1_target 同样的 0.37
    assert orders[0]["volume"] == 0.37
    runner.cancel()


async def test_price_level_skips_when_price_sits_on_entry():
    """现价正好压在入场价上 → 限价单与止损单都挂不上 → 本拍不挂。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2399.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2399.0, point=0.01,
        bid=2399.0, ask=2399.0,
    ))
    await _settle()

    assert mt5.pending_orders_by_magic(MAGIC) == []
    runner.cancel()


async def test_price_level_drops_invalid_own_stop_loss():
    """自有止损落在入场价的反方向之外 → 券商会拒单 → 不带 SL 挂单。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    rule["batch_levels"][0]["price_sl"] = 2405.0    # 多单的 SL 必须低于入场价
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    assert orders[0]["sl"] == 0.0                  # 不带 SL，但单挂上去了
    assert orders[0]["price_open"] == 2399.0
    runner.cancel()


async def test_price_level_fill_is_counted_and_keeps_rule_open():
    """指定价挂单成交 → 记一笔加仓，但不收口（它不是最后一仓）。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    # 模拟成交：挂单变成持仓
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()

    # 再来一拍，成交才会被节点看到并记账
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    assert any(p["comment"] == "R1L0X" for p in held)
    # 记账了：加仓次数 +1（首单不算加仓）
    assert runner.add_counts[1] == 1
    # **不收口**：指定价的加仓不是最后一仓
    assert runner._add_closed(1) is False
    runner.cancel()


async def test_price_level_pending_is_not_duplicated_on_next_tick():
    """下一拍不会重复挂同一张指定价单。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1
    runner.cancel()


async def test_legacy_price_level_still_uses_counter_limit_path():
    """存量配置（没填止盈参考价）继续走老口径：挂逆势限价，备注仍是 P。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = counter_rule(
        batch_enabled=True, batch_count=1, total_lot_limit=3,
        batch_levels=[{
            "pos_from": 1, "pos_to": 3, "calc_type": "price",
            "price": 2399.0, "lot_times": 1.0, "extra_lot": 0.0,
        }],
    )
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    assert orders[0]["price_open"] == 2399.0
    assert orders[0]["comment"] != "R1L0X"         # 旧的 P 备注
    assert orders[0]["sl"] == 0.0                  # 旧口径挂单不带止损
    runner.cancel()


async def test_switch_point_level_to_price_level_keeps_one_pending():
    """热推把第一档从「点数加仓」改成「指定价加仓」→ 只保留指定价那张单。

    两条加仓路径互斥：指定价靠挂单到指定价成交，逆势限价靠「挂单价被推远」
    触发。用户把档位改成指定价后，原来那张点数限价单还挂在盘上——指定价路径
    只认 `R1L0X` 备注，看不见那张旧单 → 不撤就会两张单同时在场，
    各自成交一次，同一档被加仓两次、手数被算两次。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    point_rule = counter_rule(
        batch_enabled=True, batch_count=1, total_lot_limit=3,
        batch_levels=[{
            "pos_from": 1, "pos_to": 3, "calc_type": "point", "point": 100.0,
            "lot_times": 1.0, "extra_lot": 0.0,
        }],
    )
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [point_rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    assert orders[0]["comment"] == "R1L0D100"       # 点数限价已挂上

    # 热推：同一档改成指定价（填了止盈参考价 → 走指定价档位路径）
    price_rule = counter_rule(
        batch_enabled=True, batch_count=1, total_lot_limit=3,
        batch_levels=[{
            "pos_from": 1, "pos_to": 3, "calc_type": "price",
            "price": 2399.0, "price_tp": 2410.0, "price_sl": 2390.0,
            "lot_times": 1.0, "extra_lot": 0.0,
        }],
        lot_pl_tiers={
            "enabled": True,
            "tiers": [{"min_lot": 0.1, "pl_amount": 500.0}],
        },
    )
    runner.apply_strategy({"rules": [price_rule]})
    await _settle()

    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1, f"同一档只允许一张在途单，实际 {len(orders)} 张"
    assert orders[0]["comment"] == "R1L0X"         # 点数那张已被撤掉
    assert orders[0]["price_open"] == 2399.0
    assert _progress(sent, "cnt_limit_off")        # 撤单有事件，前端能看到
    runner.cancel()


async def test_switch_price_level_to_point_level_keeps_one_pending():
    """反向切换（指定价 → 点数）：旧的指定价单要撤掉，只留逆势限价那张。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    price_rule = counter_rule(
        batch_enabled=True, batch_count=1, total_lot_limit=3,
        batch_levels=[{
            "pos_from": 1, "pos_to": 3, "calc_type": "price",
            "price": 2399.0, "price_tp": 2410.0, "price_sl": 2390.0,
            "lot_times": 1.0, "extra_lot": 0.0,
        }],
        lot_pl_tiers={
            "enabled": True,
            "tiers": [{"min_lot": 0.1, "pl_amount": 500.0}],
        },
    )
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [price_rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    assert orders[0]["comment"] == "R1L0X"

    point_rule = counter_rule(
        batch_enabled=True, batch_count=1, total_lot_limit=3,
        batch_levels=[{
            "pos_from": 1, "pos_to": 3, "calc_type": "point", "point": 100.0,
            "lot_times": 1.0, "extra_lot": 0.0,
        }],
    )
    runner.apply_strategy({"rules": [point_rule]})
    await _settle()

    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(mt5.positions_by_magic(MAGIC)), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1, f"同一档只允许一张在途单，实际 {len(orders)} 张"
    assert orders[0]["comment"] != "R1L0X"         # 指定价那张已被撤掉
    runner.cancel()


async def test_switch_first_batch_first_position_leaves_one_pending():
    """现场复现场景：开完第0仓、首个逆势限价单未成交时，把**首档**改成指定价。

    现场观察到的现象是「出现 2 个挂单：一个点数加仓、一个指定价加仓」，
    而且**只在首批的第一仓出现**，其它批次不会。原因是两条加仓路径互斥：

    - 点数逆势加仓挂的是 `R1L0D…`（`_align_counter_order` 挂的逆势限价）；
    - 指定价加仓挂的是 `R1L0X`（`_sync_price_level` 挂的指定价单）。

    改档位后 `_sync_price_level` 只认 `R1L0X`，看不见盘上那张 `R1L0D…`，
    不主动撤就会两张单同时在场，各自成交一次 → 同一档被加仓两次。

    「只有首批的第一仓」是这个现象的判别特征：只有当改的那一档**正好是
    下一档要加的档位**（第 0 仓已开、已加 0 笔 → 下一笔就是第 1 档）时，
    两条路径才会同时对同一档生效；改后面的档位时逆势限价路径照旧，
    指定价路径根本不会触发，所以看不出问题。

    这里同时覆盖「行情静止、只靠 WAKE 生效」——现场改配置常常是盘口不动的
    时候，改完等不到下一口价，必须靠 WAKE 立刻对齐。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    tiers = {
        "enabled": True,
        "tiers": [{"min_lot": 0.1, "pl_amount": 500.0}],
    }
    point_rule = counter_rule(
        batch_enabled=True, batch_count=2, total_lot_limit=3,
        batch_levels=[
            {"pos_from": 1, "pos_to": 1, "calc_type": "point", "point": 100.0,
             "lot_times": 1.0, "extra_lot": 0.0},
            {"pos_from": 2, "pos_to": 3, "calc_type": "point", "point": 100.0,
             "lot_times": 1.0, "extra_lot": 0.0},
        ],
        lot_pl_tiers=tiers,
    )
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [point_rule]})
    runner.start()
    await _settle()

    # 触发信号：开完第0仓，挂上第一个逆势限价单（未成交）
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    assert orders[0]["comment"] == "R1L0D100"      # 首档的点数逆势限价

    # 把首档（第一批的第一仓）改成指定价加仓
    price_rule = counter_rule(
        batch_enabled=True, batch_count=2, total_lot_limit=3,
        batch_levels=[
            {"pos_from": 1, "pos_to": 1, "calc_type": "price",
             "price": 2399.0, "price_tp": 2410.0, "price_sl": 2390.0,
             "lot_times": 1.0, "extra_lot": 0.0},
            {"pos_from": 2, "pos_to": 3, "calc_type": "point", "point": 100.0,
             "lot_times": 1.0, "extra_lot": 0.0},
        ],
        lot_pl_tiers=tiers,
    )
    runner.apply_strategy({"rules": [price_rule]})
    await _settle()

    # 行情静止（不再喂 tick）：只靠 WAKE 也要立刻对齐
    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1, (
        f"改档后同一档只允许一张在途单，实际 {len(orders)} 张："
        f"{[o['comment'] for o in orders]}"
    )
    assert orders[0]["comment"] == "R1L0X"        # 点数那张已撤，只剩指定价
    assert _progress(sent, "cnt_limit_off")       # 撤单有事件，前端能看到
    runner.cancel()


async def test_price_level_position_follows_common_take_profit():
    """指定价仓成交后，按「指定价算止盈」的分支出场（TP 写进持仓）。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    rule["lot_pl_tiers"] = {
        "enabled": True, "batch_count": 2, "close_action": "all",
        "tiers": [
            {"min_lot": 0.1, "pl_amount": 10.0},
            {"min_lot": 0.5, "pl_amount": 20.0},
        ],
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    # 成交 → 持仓
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    # 止盈按「该方向当前手数命中的档位金额」反推，不再有「指定价绝对价分支」。
    # 本例档位是 {0.05 → 10, 0.5 → 20}：成交后总手数 0.11 → 命中批次1（10）。
    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    book = [
        {"type": p["type"], "volume": p["volume"], "price_open": p["price_open"]}
        for p in mt5.positions_by_magic(MAGIC)
    ]
    total = sum(p["volume"] for p in book)
    weighted = sum(p["volume"] * p["price_open"] for p in book) / total
    expected = weighted + 10.0 / ((1 / 0.01) * total)
    assert abs(price_pos["tp"] - expected) < 0.02
    # 存量仓位的止盈也是同一个价（它们一起参与重算）
    first_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] != "R1L0X")
    assert abs(first_pos["tp"] - expected) < 0.02
    runner.cancel()


async def test_price_level_take_profit_branch_yields_tier1_amount():
    """打到共同止盈价时，全场合计盈亏正好等于命中档位的目标金额。

    这是「止盈价 = 加权均价 ± 金额 / (k × 总手数)」的定义式：
    打到那个价时，全场合计盈亏 == 那个金额（命中批次1 就是 tier1 金额）。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    # 到共同止盈价时，全场合计盈亏 ≈ 命中档位的金额 500
    # （手数向上取整到 0.01 带来的残差：0.37 vs 精确的 0.3636…）
    book = [
        {"type": p["type"], "volume": p["volume"], "price_open": p["price_open"]}
        for p in mt5.positions_by_magic(MAGIC)
    ]
    tp = mt5.positions_by_magic(MAGIC)[0]["tp"]
    total_pl = manual_scatter.projected_profit(book, tp, 0.01, 1.0)
    assert 495.0 < total_pl < 515.0
    runner.cancel()


async def test_price_level_position_is_included_in_common_take_profit_volume():
    """指定价仓的手数要进共同止盈的计算（加权均价 / 总手数都算它）。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    rule["lot_pl_tiers"] = {
        "enabled": True, "batch_count": 2, "close_action": "all",
        "tiers": [
            {"min_lot": 0.1, "pl_amount": 500.0},
            {"min_lot": 0.5, "pl_amount": 800.0},
        ],
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    assert price_pos["volume"] == 0.37
    # 止盈按「成交后该方向总手数命中的档位金额」反推：
    # 总手数 0.47 → 命中批次1（门槛 0.1，金额 500）
    book = [
        {"type": p["type"], "volume": p["volume"], "price_open": p["price_open"]}
        for p in mt5.positions_by_magic(MAGIC)
    ]
    total = sum(p["volume"] for p in book)
    weighted = sum(p["volume"] * p["price_open"] for p in book) / total
    expected = weighted + 500.0 / ((1 / 0.01) * total)
    assert abs(price_pos["tp"] - expected) < 0.02
    # 存量仓位的止盈是同一个价（一起参与重算）
    first_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] != "R1L0X")
    assert abs(first_pos["tp"] - expected) < 0.02
    # 自有止损仍在（挂单时写进去的）
    assert price_pos["sl"] == 2390.0
    runner.cancel()


async def test_price_level_fill_record_persists_to_runtime():
    """已成交的指定价档位要落库（重连后据此还原自有止损）。

    **不再有「止盈分支」**：止盈金额按「当前手数命中的档位」算，止盈价是
    重算出来的，不需要落库。runtime 里保留的是这一笔的档位参数。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    payload = runner._manual_runtime_payload()
    assert payload.get("price_tp_override") is None
    filled = payload["price_filled"]
    assert len(filled) == 1
    assert filled[0]["own_sl"] == 2390.0
    runner.cancel()


async def test_price_level_take_profit_follows_close_action():
    """`close_action` 只说「止盈时平哪一侧」：只平空单时，多单侧不写止盈。

    现在**没有**「按指定价算止盈」的分支了，所以 `close_action` 对多空两侧
    一视同仁 —— 只平空单时，多单侧的仓位（含指定价那笔）不写止盈。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    rule["lot_pl_tiers"] = {
        "enabled": True, "batch_count": 2, "close_action": "sell",
        "tiers": [
            {"min_lot": 0.1, "pl_amount": 500.0},
            {"min_lot": 0.5, "pl_amount": 800.0},
        ],
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    # 多单侧不在平仓范围内 → 不写止盈
    for p in mt5.positions_by_magic(MAGIC):
        if p["type"] == "BUY":
            assert p["tp"] == 0
    runner.cancel()


async def test_price_level_take_profit_is_scoped_per_side():
    """多空两侧各自按自己的手数选档位、算止盈，互不影响。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    # 塞一笔空单进去：它不该被多单侧的止盈影响
    mt5._positions.append({
        "ticket": 9999, "magic": MAGIC, "symbol": "XAUUSD", "type": "SELL",
        "volume": 0.2, "price_open": 2401.0, "price_current": 2400.0,
        "sl": 0.0, "tp": 0.0, "profit": 0.0, "comment": "SELL1",
    })
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    positions = mt5.positions_by_magic(MAGIC)
    buy = [p for p in positions if p["type"] == "BUY"]
    sell = [p for p in positions if p["type"] == "SELL"]
    # 多单侧：总手数 0.47 → 命中批次1（金额 500）
    total = sum(p["volume"] for p in buy)
    weighted = sum(p["volume"] * p["price_open"] for p in buy) / total
    expected_buy = weighted + 500.0 / ((1 / 0.01) * total)
    for p in buy:
        assert abs(p["tp"] - expected_buy) < 0.02
    # 空单侧：总手数 0.2 → 命中批次1（金额 500）
    # 2401 − 500/((1/0.01)×0.2) = 2401 − 25 = 2376
    for p in sell:
        assert abs(p["tp"] - 2376.0) < 0.02
    runner.cancel()


async def test_other_add_keeps_the_common_take_profit_formula():
    """其它类型的加仓进来后，止盈仍按「加权均价 + 命中档位金额」算。

    指定价那笔**一起参与重算**（它不是手动仓，不会被排除）。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    # 加一条顺势规则：价格上行 200 点（= 2.0 美元）才顺势加仓，
    # 这样指定价档位成交的那一拍它不会抢跑。
    trend = {
        "type": 2, "status": 1, "action": "all",
        "point": 200.0, "lot_times": 1.0, "extra_lot": 0.0,
        "max_allow_num": 10, "batch_enabled": False, "batch_levels": [],
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule, trend]})
    runner.start()
    await _settle()

    def tick(price):
        mt5.prices_map["XAUUSD"] = price
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=price, point=0.01, bid=price - 0.5, ask=price + 0.5,
        ))

    tick(2400.0)
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    tick(2400.0)
    await _settle()
    for p in mt5.positions_by_magic(MAGIC):
        assert p["tp"] != 0

    # 价格上行 → 顺势加仓（其它类型）
    for _ in range(4):
        tick(2402.0)
        await _settle()

    # 止盈点按加权均价 + 命中档位金额反推：指定价那笔一起参与
    positions = mt5.positions_by_magic(MAGIC)
    assert len(positions) == 3
    total = sum(p["volume"] for p in positions)
    weighted = sum(p["volume"] * p["price_open"] for p in positions) / total
    # 金额按「当前总手数命中的档位」取（手数涨上来了，命中的档位可能变了）
    amount = signal_pl.tier_amount_for_lot(rule["lot_pl_tiers"], total)
    assert amount is not None
    expected = weighted + amount / ((1 / 0.01) * total)
    for p in positions:
        assert abs(p["tp"] - expected) < 0.02
    runner.cancel()


async def test_price_level_pending_is_cancelled_when_ladder_tp_hits():
    """阶梯止盈先到 → 在途的指定价挂单要在市价平仓前被撤掉。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    rule["lot_pl_tiers"] = {
        "enabled": True, "batch_count": 2, "close_action": "all",
        "tiers": [
            {"min_lot": 0.1, "pl_amount": 10.0},
            {"min_lot": 0.5, "pl_amount": 20.0},
        ],
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    assert len(mt5.pending_orders_by_magic(MAGIC)) == 1

    # 价格冲过共同止盈（首单 0.1 手 @2400，10 美元 → TP = 2401）
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2402.0, point=0.01,
        bid=2401.5, ask=2402.5,
    ))
    await _settle()

    # 持仓被平掉了，指定价挂单也不该留在盘上
    assert mt5.pending_orders_by_magic(MAGIC) == []
    runner.cancel()


async def test_price_level_keeps_own_stop_loss_when_it_is_nearer():
    """两道止损并存时取更近的那道：自有止损更近 → 保留自有止损，不被共同止损覆盖。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    # 自有止损 2390（近）vs 共同止损（远）
    rule["float_pl_ratio"] = {
        "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    # 自有止损 2390 更近 → 保留它
    assert price_pos["sl"] == 2390.0
    runner.cancel()


async def test_price_level_takes_common_stop_loss_when_it_is_nearer():
    """共同止损更近 → 改单把共同止损写上去（更近的那道先生效）。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    # 自有止损 2399.9（远）vs 共同止损（近）
    rule["batch_levels"][0]["price_sl"] = 2399.9
    rule["float_pl_ratio"] = {
        "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    # 共同止损更近 → 写共同止损（不是 2399.9）
    assert price_pos["sl"] != 2399.9
    assert price_pos["sl"] > 0
    runner.cancel()


async def test_price_level_own_stop_loss_fill_recalculates_and_keeps_running():
    """自有止损被打掉 → 剩余仓位按新加权均价 + tier1 重算 TP/SL，且**不收口**。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    rule["lot_pl_tiers"] = {
        "enabled": True, "batch_count": 2, "close_action": "all",
        "tiers": [
            {"min_lot": 0.1, "pl_amount": 500.0},
            {"min_lot": 0.5, "pl_amount": 800.0},
        ],
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    assert price_pos["sl"] == 2390.0
    tp_before = price_pos["tp"]

    # 自有止损被打掉：这一笔被平掉，剩下首单 0.1 手 @2400
    assert mt5.close_ticket(price_pos["ticket"])["success"] is True
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    left = mt5.positions_by_magic(MAGIC)
    # **不收口**：剩余仓位继续跑
    assert len(left) == 1
    assert not _of_type(sent, "strategy_finished")
    # 剩余仓位的 TP 按新的仓位构成重算（只剩 0.1 手 @2400 → D = 500/(100×0.1) = 50）
    assert left[0]["tp"] == 2400.0 + 50.0
    assert left[0]["tp"] != tp_before
    runner.cancel()


async def test_price_level_respects_add_count_limit():
    """加仓笔数已到上限 → 不再挂指定价单（档位区间比上限宽也不能超挂）。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule(total_lot_limit=1)
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    # 已加 1 笔 = 上限 1 → 不再挂新的指定价单
    assert mt5.pending_orders_by_magic(MAGIC) == []
    runner.cancel()


async def test_price_level_runtime_persists_pending_and_filled():
    """在途挂单与已成交持仓都要落进 runtime（重连后据此还原）。"""
    import json

    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    payload = runner._manual_runtime_payload()
    assert payload is not None
    # 能 JSON 序列化（runtime 要发到服务端）
    json.dumps(payload)
    assert payload["price_pending"][0]["ticket"] == ticket
    assert payload["price_pending"][0]["level_index"] == 0

    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    payload = runner._manual_runtime_payload()
    json.dumps(payload)
    assert payload["price_filled"][0]["own_sl"] == 2390.0
    runner.cancel()


def test_price_level_runtime_is_restored_on_resume():
    """重连：runtime 里的在途挂单 / 已成交持仓要还原进内存态。"""
    sent: list = []
    runtime = {
        "price_pending": [{
            "ticket": 77, "type": "BUY", "volume": 0.37, "entry": 2399.0,
            "tp_ref": 2410.0, "own_sl": 2390.0, "kind": "limit",
            "level_index": 0, "comment": "R1L0X", "time": 1.0,
        }],
        "price_filled": [{
            "ticket": 88, "level_index": 1, "entry": 2398.0, "tp_ref": 2410.0,
            "own_sl": 2390.0, "volume": 0.2, "comment": "R1L1X",
        }],
    }
    runner, _hub = _runner(sent, runtime=runtime)
    assert runner._price_pending[77]["entry"] == 2399.0
    assert runner._price_filled[88]["own_sl"] == 2390.0
    # 已成交的档位 → 热推回执要判「锁定」
    assert runner._price_locked_levels() == {(1, 1)}


async def test_price_level_hot_push_is_locked_after_fill():
    """成交后热推改指定价 → 回执判 locked，生效配置保留旧值。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    # 热推：改指定价与自有止损
    rule = _price_level_rule()
    rule["batch_levels"] = [{
        "pos_from": 1, "pos_to": 3, "calc_type": "price",
        "price": 2395.0, "price_tp": 2410.0, "price_sl": 2380.0,
        "lot_times": 1.0, "extra_lot": 0.0,
    }]
    outcome = runner.apply_strategy_detailed({"rules": [rule]})
    assert outcome["result"] == "partial"
    locked = [f for f in outcome["fields"] if f["status"] == "locked"]
    assert locked, "已成交的指定价档位应判锁定"
    assert all(f["exec"] == "locked_by_price_level" for f in locked)
    # 生效配置保留旧值（已开仓位不受影响）
    level = runner.strategy["rules"][0]["batch_levels"][0]
    assert level["price"] == 2399.0
    assert level["price_sl"] == 2390.0
    runner.cancel()


async def test_tier1_hot_push_recalculates_take_profit_after_price_level_fill():
    """指定价成交后改阶梯止盈 tier1 → 共同止盈要按新金额重算并改单。

    改了 tier1 就等于改了「按加权均价反推的距离」：止盈点必须跟着动，
    否则用户改完配置发现止盈价没变，等于没生效。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    def tick(price=2400.0):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=price, point=0.01, bid=price - 0.5, ask=price + 0.5,
        ))

    tick()
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    tick()
    await _settle()

    positions = mt5.positions_by_magic(MAGIC)
    assert len(positions) == 2
    old_tp = {p["tp"] for p in positions}
    # 成交后总手数 0.47 → 命中批次1（金额 500）
    total0 = sum(p["volume"] for p in positions)
    weighted0 = sum(p["volume"] * p["price_open"] for p in positions) / total0
    assert abs(positions[0]["tp"] - (weighted0 + 500.0 / ((1 / 0.01) * total0))) < 0.02

    # 热推：tier1 从 500 改成 1000
    rule = _price_level_rule()
    rule["lot_pl_tiers"] = {
        "enabled": True, "batch_count": 2, "close_action": "all",
        "tiers": [
            {"min_lot": 0.1, "pl_amount": 1000.0},
            {"min_lot": 0.5, "pl_amount": 800.0},
        ],
    }
    runner.apply_strategy({"rules": [rule]})
    await _settle()
    tick()
    await _settle()

    positions = mt5.positions_by_magic(MAGIC)
    new_tp = {p["tp"] for p in positions}
    assert new_tp != old_tp, "改了 tier1 后止盈价必须重算"
    # 新止盈 = 加权均价 + 1000 / ((1/0.01) × 总手数)
    total = sum(p["volume"] for p in positions)
    weighted = sum(p["volume"] * p["price_open"] for p in positions) / total
    expected = weighted + 1000.0 / ((1 / 0.01) * total)
    for p in positions:
        assert abs(p["tp"] - expected) < 0.02
    runner.cancel()


async def test_unrelated_hot_push_keeps_the_take_profit_price():
    """改的字段不影响命中的档位 → 止盈价不动。

    改 `min_lot` 门槛：当前手数仍然命中同一个档位、同一���金额 → 止盈价不动。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    def tick(price=2400.0):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=price, point=0.01, bid=price - 0.5, ask=price + 0.5,
        ))

    tick()
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    tick()
    await _settle()
    before = {p["tp"] for p in mt5.positions_by_magic(MAGIC)}

    # 热推：只改 tier1 的手数门槛（min_lot），金额不动
    rule = _price_level_rule()
    rule["lot_pl_tiers"] = {
        "enabled": True, "batch_count": 2, "close_action": "all",
        "tiers": [
            {"min_lot": 0.2, "pl_amount": 500.0},
            {"min_lot": 0.5, "pl_amount": 800.0},
        ],
    }
    runner.apply_strategy({"rules": [rule]})
    await _settle()
    tick()
    await _settle()

    # 命中的还是同一个档位、同一份金额 → 止盈价不变
    after = {p["tp"] for p in mt5.positions_by_magic(MAGIC)}
    assert after == before
    runner.cancel()


async def test_tier2_change_moves_the_take_profit_when_it_is_the_hit_tier():
    """改 tier2 → 命中 tier2 时止盈价跟着变（批次 2 现在是活配置）。

    只有当当前手数**命中**的是 tier2 时才有影响；没命中就一动不动。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    def tick(price=2400.0):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=price, point=0.01, bid=price - 0.5, ask=price + 0.5,
        ))

    tick()
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    tick()
    await _settle()

    before = {p["tp"] for p in mt5.positions_by_magic(MAGIC)}

    # 把批次 2 的门槛压到当前手数以下 → 命中批次 2；金额也改掉
    rule = _price_level_rule()
    rule["lot_pl_tiers"] = {
        "enabled": True, "batch_count": 2, "close_action": "all",
        "tiers": [
            {"min_lot": 0.1, "pl_amount": 500.0},
            {"min_lot": 0.4, "pl_amount": 999.0},   # 改成命中批次 2
        ],
    }
    runner.apply_strategy({"rules": [rule]})
    await _settle()
    tick()
    await _settle()

    positions = mt5.positions_by_magic(MAGIC)
    total = sum(p["volume"] for p in positions)
    weighted = sum(p["volume"] * p["price_open"] for p in positions) / total
    expected = weighted + 999.0 / ((1 / 0.01) * total)
    for p in positions:
        assert abs(p["tp"] - expected) < 0.02
    assert {p["tp"] for p in positions} != before
    runner.cancel()


async def test_runtime_payload_has_no_price_tp_override():
    """runtime 里不再有「止盈分支」字段（止盈价是重算出来的，不需要落库）。"""
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    payload = runner._manual_runtime_payload()
    assert "price_tp_override" not in payload
    assert "price_tp_override_tier" not in payload
    runner.cancel()


async def test_pending_price_level_records_the_tier_used_for_volume():
    """在途挂单要记下「反推手数用的 tier1 金额」。

    中间热推改过 tier1 的话，挂在盘上的这张单手数是按**旧**金额算的；
    成交后立起的分支代表的是旧金额 —— 记下来才不会记错。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [_price_level_rule()]})
    runner.start()
    await _settle()

    held = mt5.positions_by_magic(MAGIC)
    hub.sub.offer(mh.MarketEvent(
        kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
        positions=tuple(held), price=2400.0, point=0.01,
        bid=2399.5, ask=2400.5,
    ))
    await _settle()

    orders = mt5.pending_orders_by_magic(MAGIC)
    assert len(orders) == 1
    pending = runner._price_pending[orders[0]["ticket"]]
    assert pending["tier_amount"] == 500.0
    runner.cancel()


async def test_sl_ratio_hot_push_moves_the_price_level_stop_loss():
    """指定价成交后改止损盈亏比 → 指定价那笔的止损也要跟着变。

    共同止损金额 = 盈亏比% × 余额，距离按含指定价仓的加权均价与总手数反推。
    比例一改，共同止损就动；指定价那笔参与其中，止损必须一起重写——
    否则它停在旧比例算出来的价位上，等于「改了配置没生效」。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    # 自有止损设得很远（2399.9）→ 共同止损更近 → 指定价那笔带共同止损
    rule["batch_levels"][0]["price_sl"] = 2399.9
    rule["float_pl_ratio"] = {
        "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    def tick(price=2400.0):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=price, point=0.01, bid=price - 0.5, ask=price + 0.5,
        ))

    tick()
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    tick()
    await _settle()

    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    old_sl = price_pos["sl"]
    assert old_sl > 0 and old_sl != 2399.9, "此时应带的是共同止损"

    # 热推：盈亏比 20% → 40%（亏损金额翻倍 → 止损距离翻倍 → 更远）
    rule["float_pl_ratio"] = {
        "enabled": True, "ratio": -40, "monitor_mode": "loop", "max_times": 1,
    }
    runner.apply_strategy({"rules": [rule]})
    await _settle()
    tick()
    await _settle()

    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    assert price_pos["sl"] != old_sl, "改了盈亏比后指定价的止损必须跟着变"
    # 新止损 = 加权均价 − 4000 / ((1/0.01) × 总手数)
    positions = mt5.positions_by_magic(MAGIC)
    total = sum(p["volume"] for p in positions)
    weighted = sum(p["volume"] * p["price_open"] for p in positions) / total
    expected = weighted - 4000.0 / ((1 / 0.01) * total)
    assert abs(price_pos["sl"] - expected) < 0.02
    runner.cancel()


async def test_sl_ratio_change_keeps_the_configured_own_stop_loss():
    """配了合法自有止损时 → 仍然用自有止损那道（更近的那道），不受盈亏比影响。

    自有止损（2390）与共同止损（远）并存 → 取更近的 = 自有止损。
    改盈亏比不改变这个判断：自有止损没变近，仍是更近的那道。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()   # price_sl = 2390（多单，低于入场价 2399 → 合法）
    rule["float_pl_ratio"] = {
        "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    def tick(price=2400.0):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=price, point=0.01, bid=price - 0.5, ask=price + 0.5,
        ))

    tick()
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    tick()
    await _settle()

    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    assert price_pos["sl"] == 2390.0, "自有止损更近 → 保留自有止损"

    # 热推：盈亏比 20% → 40%
    rule["float_pl_ratio"] = {
        "enabled": True, "ratio": -40, "monitor_mode": "loop", "max_times": 1,
    }
    runner.apply_strategy({"rules": [rule]})
    await _settle()
    tick()
    await _settle()

    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    assert price_pos["sl"] == 2390.0, "自有止损仍更近 → 仍是它"
    runner.cancel()


async def test_price_level_stop_loss_switches_both_ways_idempotently():
    """两道止损「取更近的那道」要能来回切，不能粘住上一轮的值。

    自有止损更近 → 写自有止损；共同止损更近 → 写共同止损；
    再切回自有止损更近 → 要真的写回自有止损（不能沿用上一轮的共同止损）。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    rule["float_pl_ratio"] = {
        "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    def tick(price=2400.0):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=price, point=0.01, bid=price - 0.5, ask=price + 0.5,
        ))

    def price_sl() -> float:
        pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
        return pos["sl"]

    async def push_ratio(ratio: int) -> None:
        rule["float_pl_ratio"] = {
            "enabled": True, "ratio": ratio,
            "monitor_mode": "loop", "max_times": 1,
        }
        runner.apply_strategy({"rules": [rule]})
        await _settle()
        tick()
        await _settle()

    tick()
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    tick()
    await _settle()

    assert price_sl() == 2390.0, "自有止损更近 → 写自有止损"
    await push_ratio(-1)            # 共同止损更近
    common_sl = price_sl()
    assert common_sl != 2390.0, "共同止损更近 → 写共同止损"
    await push_ratio(-20)           # 又切回自有止损更近
    assert price_sl() == 2390.0, "必须真的切回自有止损，不能沿用上一轮的共同止损"
    await push_ratio(-1)
    assert price_sl() == common_sl, "再切回共同止损也要一致"
    runner.cancel()


async def test_price_level_own_sl_is_not_taken_from_the_broker_side_sl():
    """broker 侧持仓上的 sl 可能是共同止损，不能当成自有止损。

    这一笔没有配自有止损（price_sl 落在入场价同侧 → 挂单时没带上），
    所以它只受共同止损管：改了盈亏比就要跟着变。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    # 多单入场 2399，自有止损 2399.9 在入场价**上方** → 挂单时不带止损
    rule["batch_levels"][0]["price_sl"] = 2399.9
    rule["float_pl_ratio"] = {
        "enabled": True, "ratio": -20, "monitor_mode": "loop", "max_times": 1,
    }
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    def tick(price=2400.0):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=price, point=0.01, bid=price - 0.5, ask=price + 0.5,
        ))

    tick()
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    tick()
    await _settle()

    # 这一笔没有自有止损 → 不该进「自有止损」表
    assert runner._own_sl_by_ticket(mt5.positions_by_magic(MAGIC)) == {}
    runner.cancel()


async def test_restart_restores_own_sl_from_the_config_not_the_broker_sl():
    """重启后还原指定价档位的自有止损 → 取配置里的 `price_sl`。

    持仓上的 `sl` 可能已被共同止损改写；当成自有止损会让这一笔的止损
    冻结在旧盈亏比上。
    """
    sent: list = []
    mt5 = MockMT5Client()
    mt5.balance = 10000.0
    mt5.auto_fill_pending = False
    mt5.prices_map["XAUUSD"] = 2400.0
    rule = _price_level_rule()
    rule["batch_levels"][0]["price_sl"] = 2390.0
    runner, hub = _runner(sent, mt5=mt5, strategy={"rules": [rule]})
    runner.start()
    await _settle()

    def tick(price=2400.0):
        hub.sub.offer(mh.MarketEvent(
            kind=mh.TICK, symbol="XAUUSD", magic=MAGIC,
            positions=tuple(mt5.positions_by_magic(MAGIC)),
            price=price, point=0.01, bid=price - 0.5, ask=price + 0.5,
        ))

    tick()
    await _settle()
    ticket = mt5.pending_orders_by_magic(MAGIC)[0]["ticket"]
    assert mt5.fill_pending_order(ticket) is True
    await _settle()
    tick()
    await _settle()

    # 模拟重启：runtime 里有这一笔，但挂单记录没了
    payload = runner._manual_runtime_payload()
    filled = [dict(item) for item in payload["price_filled"]]
    price_pos = next(p for p in mt5.positions_by_magic(MAGIC) if p["comment"] == "R1L0X")
    # 把持仓上的 sl 改掉（模拟已被共同止损改写）
    price_pos["sl"] = 2356.66

    runner2, _hub2 = _runner(
        sent, mt5=mt5, strategy={"rules": [rule]},
        runtime={"price_filled": filled},
    )
    runner2.start()
    await _settle()
    tick()
    await _settle()

    own = runner2._own_sl_by_ticket(mt5.positions_by_magic(MAGIC))
    # 还原出的自有止损应是配置里的 2390，而不是持仓上那个 2356.66
    assert list(own.values()) == [2390.0]
    runner.cancel()
    runner2.cancel()
