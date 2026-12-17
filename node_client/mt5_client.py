"""MT5 交易客户端——操作规则与参考仓库 `mt5_python_connector/mt5_client.py` 保持一致：

- 品种解析：自动尝试券商后缀并 symbol_select 选入行情；
- 填充模式：探测 FOK/IOC/RETURN，遇到 10030(不支持填充模式)自动切换；
- 市价单：TRADE_ACTION_DEAL，带 deviation(滑点)/magic(魔术号)/comment；
- 挂单：TRADE_ACTION_PENDING，价格由调用方给定，撤单走 TRADE_ACTION_REMOVE；
- 平仓：用反方向 deal + position(订单号) 在当前价平掉；
- 批量平仓：先爆发式连发（不在失败单上睡眠），瞬时错误再带退避重试；对冲账户
  全平/按品种平仓会先 TRADE_ACTION_CLOSE_BY 把同品种多空对敲（一笔锁两仓）；
- 重试：对瞬时错误(requote/价格变动/请求过多等)刷新价格后重试。

「平掉某魔术号 / 某品种 / 全部」这三个收口口径一律连挂单一起撤：只平持仓会把未成交
的挂单留在终端里，等策略任务收口、监控停掉之后它仍可能成交，变成没有止盈止损也没有
保本监控的孤儿仓。MetaTrader5 Python 包非线程安全，批量平仓仍在专用单线程上串行
order_send，不靠多线程并行发单。
"""
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import contract_spec
import mt5_discover
import process_probe
from symbol_aliases import SymbolAliases, normalize_symbol
from deal_types import (  # noqa: F401  （转出，供既有调用方继续从这里取）
    DEAL_TYPE_BALANCE,
    DEAL_TYPE_BUY,
    DEAL_TYPE_BUY_CANCELED,
    DEAL_TYPE_CHARGE,
    DEAL_TYPE_COMMISSION,
    DEAL_TYPE_COMMISSION_AGENT_DAILY,
    DEAL_TYPE_COMMISSION_AGENT_MONTHLY,
    DEAL_TYPE_COMMISSION_DAILY,
    DEAL_TYPE_COMMISSION_MONTHLY,
    DEAL_TYPE_CORRECTION,
    DEAL_TYPE_CREDIT,
    DEAL_TYPE_INTEREST,
    DEAL_TYPE_SELL,
    DEAL_TYPE_SELL_CANCELED,
    FUNDING_DEAL_TYPES,
)

try:  # MetaTrader5 仅 Windows 可用，这里做守卫，保证模块在任何平台都能 import
    import MetaTrader5 as mt5  # type: ignore
except Exception:  # noqa: BLE001
    mt5 = None  # type: ignore

logger = logging.getLogger("node.mt5")

# 券商服务器时钟 = 欧洲中部时间（EET）：冬令时 UTC+2，夏令时 UTC+3。
# MT5 券商（IC Markets 等）普遍跟随欧盟夏令时：
# 3 月最后一个周日 01:00 UTC 拨快到 +3，10 月最后一个周日 01:00 UTC 拨回 +2。
# 直接按日历算，不再用 tick 报价反推 —— 周末/休市/刚重连时也能给出确定值。
BROKER_WINTER_OFFSET_SEC = 2 * 3600
BROKER_SUMMER_OFFSET_SEC = 3 * 3600

# 只信「还在跳动」的报价时，tick 的最大年龄（历史窗口的兜底余量也复用它）。
_OFFSET_TICK_MAX_AGE = 14 * 3600

# 查历史成交时，窗口上界要额外放宽的余量（秒）。
#
# 为什么必须放宽：MT5 的 deal.time 是「服务器钟面按 UTC 编码」的 Unix，
# 比真实 UTC 快 offset 秒；券商不在 UTC+0 时（IC Markets 是 GMT+3），
# 若上界按真实 UTC 取，最近 offset 秒的成交会被**整段截掉** ——
# 节点采不到最新成交，前端概览就永远落后 MT5 三个小时。
#
# 偏移推断得出来时，精确换算就够了；推断不出来时（周末外汇报价不跳动）
# 用这个上限兜底，保证上界不会切掉真实存在的成交。
# 窗口放宽只是多扫几条，读到的成交仍按成交号去重，不影响正确性。
_HISTORY_END_MARGIN_SEC = 14 * 3600
# 偏移已知时的兜底余量：只需覆盖时钟抖动与推断取整误差
_HISTORY_END_MARGIN_KNOWN_SEC = 3600

# 查「被撤销的挂单」历史时，起点再往前放宽的秒数。
#
# 为什么给这么宽：撤单是**低频**事件（主节点手动撤一张单可能隔几小时），
# 起点必须足够靠前才能把撤单事件捞进窗口；窗口放宽只是多读几条记录，
# 上层按 (ticket, magic) 去重，多读出来的不会重复上报。
#
# 代价：MT5 订单历史里同一条撤单记录会被反复读到 —— 这正是节点侧
# `_cancelled_seen` 集合存在的理由（见 node_client._snapshot）。
_CANCELLED_HISTORY_BACK_SEC = 5 * 3600


def _last_sunday_utc(year: int, month: int) -> datetime:
    """某年某月最后一个周日（naive，按 UTC 墙钟）。"""
    if month == 12:
        nxt = datetime(year + 1, 1, 1)
    else:
        nxt = datetime(year, month + 1, 1)
    last_day = nxt - timedelta(days=1)
    return last_day - timedelta(days=(last_day.weekday() + 1) % 7)


def european_dst_bounds_utc(year: int) -> tuple[datetime, datetime]:
    """该年欧盟夏令时的起止（UTC）：3 月最后一个周日 01:00 至 10 月最后一个周日 01:00。"""
    start = _last_sunday_utc(year, 3).replace(hour=1)
    end = _last_sunday_utc(year, 10).replace(hour=1)
    return start, end


def broker_offset_sec(real_epoch: float) -> int:
    """券商服务器钟面相对真实 UTC 的偏移（秒），按欧洲夏令时日历确定。

    MT5 券商的服务器时钟是 EET：冬令时 UTC+2，夏令时 UTC+3。
    """
    moment = datetime.fromtimestamp(float(real_epoch), tz=timezone.utc).replace(tzinfo=None)
    start, end = european_dst_bounds_utc(moment.year)
    return BROKER_SUMMER_OFFSET_SEC if start <= moment < end else BROKER_WINTER_OFFSET_SEC


def infer_server_time_offset(tick_times: list[float], now: float) -> Optional[int]:
    """由 MT5 tick.time 与真实 UTC 的差值反推券商服务器时区偏移（秒）。

    仅作**交叉校验**用：主口径是 `broker_offset_sec()` 的日历值。这里没有足够新
    的 tick 时返回 None。
    """
    deltas = [float(t) - now for t in tick_times if abs(float(t) - now) <= _OFFSET_TICK_MAX_AGE]
    if not deltas:
        return None
    # 同一服务器的品种共用钟面，较早的 tick 可能只代表该市场已休市。
    quarter_hour = 15 * 60
    offset = round(max(deltas) / quarter_hour) * quarter_hour
    if not -12 * 3600 <= offset <= 14 * 3600:
        return None
    return offset


def server_epoch(real_epoch: float, offset_sec: Optional[int]) -> float:
    """把真实 UTC 时刻换算到 **MT5 服务器钟面域**。

    MT5 的 `deal.time` / `position.time` / `tick.time` 都是「服务器钟面按 UTC 编码」
    的 Unix：IC Markets 是 GMT+3，同一笔成交的 `deal.time` 比 `time.time()` 快 10800 秒。

    `history_deals_get(start, end)` 收的是 naive datetime，底层按 `mktime()` 解释，
    也就是**本机本地时区的墙钟**。传进去的 epoch 必须和 MT5 内部钟面同一套，
    否则窗口整体错位 offset 秒 —— 错位方向决定了成交是被漏掉还是被重复读到。
    """
    if not offset_sec:
        return float(real_epoch)
    return float(real_epoch) + float(offset_sec)


def history_window(
    since_server: float | None,
    offset_sec: Optional[int],
    *,
    back_sec: int = 0,
    end_margin_sec: Optional[int] = None,
) -> tuple:
    """构造 `history_deals_get` 的 (start, end) naive datetime。

    - `since_server`：**服务器钟面域**的起点（None = 不限起点）
    - `offset_sec`：券商服务器钟面相对真实 UTC 的偏移（秒，None = 推断不出来）
    - `back_sec`：起点再往前放宽的秒数（重叠窗口，防止同一秒多笔成交漏单）
    - `end_margin_sec`：上界再放宽的秒数；None 时按偏移是否已知自动选

    `history_deals_get` 收的是 naive datetime，底层按 `mktime()` 解释，
    也就是**本机本地时区的墙钟** —— 传进去的 epoch 必须和 MT5 内部钟面同一套。

    **起点按服务器钟面域直接用，不做换算**：游标记的就是 `deal.time`（同一时钟），
    换算会引入偏移估计误差；偏移一旦在两次运行之间变了（DST / 周末推断不出），
    换算后的起点会偏到真实成交之前甚至之后 —— 偏到之后就**永久漏单**。
    只有上界（真实「现在」）需要换算。

    **上界余量自适应**：偏移已知时只需覆盖时钟抖动（1 小时足够）；
    偏移推断不出来时用 14 小时兜底（偏移的合法上限），宁可多扫不可漏读。
    """
    from datetime import datetime, timedelta

    if end_margin_sec is None:
        end_margin_sec = (
            _HISTORY_END_MARGIN_KNOWN_SEC if offset_sec is not None
            else _HISTORY_END_MARGIN_SEC
        )
    now_real = time.time()
    # 上界：真实「现在」换算到服务器钟面，再加余量
    end_epoch = server_epoch(now_real, offset_sec) + float(end_margin_sec)
    end = datetime.fromtimestamp(end_epoch)
    if since_server is None:
        return end - timedelta(days=7), end
    start_epoch = float(since_server) - float(back_sec)
    return datetime.fromtimestamp(start_epoch), end


# —— MT5 返回码(retcode)子集，分类见技术方案 10.7 ——
RET_DONE = 10009            # 成交
RET_DONE_PARTIAL = 10010    # 部分成交
RET_REQUOTE = 10004         # 重新报价
RET_PRICE_CHANGED = 10020   # 价格已变
RET_PRICE_OFF = 10021       # 无报价/价格关闭
RET_TIMEOUT = 10012         # 超时
RET_TOO_MANY_REQUESTS = 10024  # 请求过多（爆发式连发时券商常见）
RET_INVALID_PRICE = 10015   # 价格非法
RET_INVALID_STOPS = 10016   # 止损/挂单价距现价太近（低于 stops_level）
RET_INVALID_FILL = 10030    # 不支持的填充模式
TRANSIENT = {
    RET_REQUOTE, RET_PRICE_CHANGED, RET_PRICE_OFF, RET_TIMEOUT, RET_TOO_MANY_REQUESTS,
}  # 可重试的瞬时错误

# 挂单方向。limit = 等价格回到更有利处成交；stop = 等价格突破后成交。
PENDING_LIMIT = "limit"
PENDING_STOP = "stop"
PENDING_KINDS = (PENDING_LIMIT, PENDING_STOP)

# 「出入金等资金操作」的 MT5 成交类型（DEAL_TYPE_*）与判定口径见 deal_types.py。

# (方向, 挂单类型) -> MT5 订单类型。与 TIMEFRAMES 同样做导入守卫：非 Windows 上
# MetaTrader5 不可用时留空，下挂单的入口会因此直接返回失败而不是抛 AttributeError。
PENDING_ORDER_TYPES: dict[tuple[str, str], int] = (
    {
        ("BUY", PENDING_LIMIT): mt5.ORDER_TYPE_BUY_LIMIT,
        ("SELL", PENDING_LIMIT): mt5.ORDER_TYPE_SELL_LIMIT,
        ("BUY", PENDING_STOP): mt5.ORDER_TYPE_BUY_STOP,
        ("SELL", PENDING_STOP): mt5.ORDER_TYPE_SELL_STOP,
    }
    if mt5 is not None
    else {}
)

# MT5 订单类型 -> (方向, 挂单类型)，读 orders_get 时把数字还原成可读字段
_PENDING_TYPE_NAMES: dict[int, tuple[str, str]] = {
    v: k for k, v in PENDING_ORDER_TYPES.items()
}

# 策略档位可选的 K 线周期 -> MT5 常量。模块导入时 MetaTrader5 可能不可用（非 Windows），
# 那时留空字典，读 K 线的入口会因此直接返回空列表。
TIMEFRAMES: dict[str, int] = (
    {
        "M1": mt5.TIMEFRAME_M1,
        "M5": mt5.TIMEFRAME_M5,
        "M15": mt5.TIMEFRAME_M15,
        "M30": mt5.TIMEFRAME_M30,
        "H1": mt5.TIMEFRAME_H1,
        "H4": mt5.TIMEFRAME_H4,
        "D1": mt5.TIMEFRAME_D1,
        "W1": mt5.TIMEFRAME_W1,
        "MN": mt5.TIMEFRAME_MN1,
    }
    if mt5 is not None
    else {}
)


# 账户保证金模式。网格「一格一笔持仓」的模型只在对冲账户成立，净持仓账户会把
# 同品种仓位合并成一笔，格位与 comment 全部对不上。
ACCOUNT_MARGIN_MODES = {0: "netting", 1: "exchange", 2: "hedging"}


def trade_allowed_from_terminal(info: object | None) -> bool | None:
    """terminal_info().trade_allowed 即算法交易按钮。字段缺失时无法判断。"""
    if info is None:
        return None
    allowed = getattr(info, "trade_allowed", None)
    if isinstance(allowed, bool):
        return allowed
    if isinstance(allowed, int):
        return bool(allowed)
    return None


def connected_from_terminal(info: object | None) -> bool | None:
    """terminal_info().connected 即「终端与交易服务器的链路是否连通」。

    与 trade_allowed 是两件事：前者是网络链路，后者是终端里的算法交易开关。
    链路断了的时候下单回执不可靠（order_send 可能返回 None，也可能超时），
    订单却可能已经在券商侧成交 —— 这正是孤儿单的成因。

    字段缺失时返回 None（读不到），**不能当成 False**：
    「读不到链路状态」与「链路确实断了」必须分开，否则一次 IPC 抖动
    就会把所有节点的所有信号全拦掉。
    """
    if info is None:
        return None
    connected = getattr(info, "connected", None)
    if isinstance(connected, bool):
        return connected
    if isinstance(connected, int):
        return bool(connected)
    return None


# 链路三态
LINK_ONLINE = "online"    # 终端与券商链路正常
LINK_OFFLINE = "offline"  # 明确断连
LINK_UNKNOWN = "unknown"  # 读不到链路状态（保守放行）

# 链路状态去抖次数：连续读到同样状态多少次才认。
# 单次抖动不该触发拦截 —— 一次误拦就是漏掉一个真实信号。
LINK_OFFLINE_CONFIRM = 3
LINK_ONLINE_CONFIRM = 2


class MT5Error(RuntimeError):
    pass


# MetaTrader5 IPC：last_error 的 1 = RES_S_OK。部分终端真空仓时 positions_get
# / orders_get 返回 None 而不是空元组，只有成功码才能当成「确实没有」。
_BOOK_OK_CODES = {0, 1}


def mt5_book_rows(rows, *, api_name: str):
    """positions_get / orders_get：None 是读失败，() 才是真空仓。

    旧写法 `positions_get() or []` 会把失败和空仓混成同一件事，策略监控会误发
    GONE、账户快照会对账收口，MT5 里实际还挂着仓。
    """
    if rows is not None:
        return rows
    err = None
    getter = getattr(mt5, "last_error", None) if mt5 is not None else None
    if callable(getter):
        try:
            err = getter()
        except Exception:  # noqa: BLE001
            err = None
    code = err[0] if isinstance(err, (tuple, list)) and err else None
    if code in _BOOK_OK_CODES:
        return ()
    raise MT5Error(f"{api_name} failed: {err}")


def peek_logged_in_account(path: str) -> dict | None:
    """尝试附着终端并读取当前已登录账户；未登录返回 None。用完会 shutdown。"""
    if mt5 is None:
        raise MT5Error("MetaTrader5 package not available on this host")
    if not path:
        raise MT5Error("未指定 MT5 终端路径")
    if not mt5.initialize(path=path):
        raise MT5Error(f"无法初始化 MT5 终端：{mt5.last_error()}")
    try:
        ai = mt5.account_info()
        if ai is None or not getattr(ai, "login", None):
            return None
        return {
            "login": int(ai.login),
            "server": str(getattr(ai, "server", "") or ""),
        }
    finally:
        mt5.shutdown()


def _closed_count(results: list[dict]) -> int:
    """实际平掉的笔数：失败的不计入，避免把尝试笔数当成已平笔数上报。"""
    return sum(1 for r in results if r.get("success"))


def _cancelled_count(results: list[dict]) -> int:
    """实际撤掉的挂单笔数，口径同 _closed_count。"""
    return sum(1 for r in results if r.get("success"))


def _backoff_sleep(attempt: int, max_retry: int) -> None:
    """只有还会再试时才睡：爆发式首轮 max_retry=0 绝不能在失败单上卡住后面的仓。"""
    if attempt <= max_retry:
        time.sleep(min(0.3 * attempt, 1.5))


def _retryable_batch_fail(res: dict) -> bool:
    """爆发式首轮失败后，只有瞬时类错误才进入带退避的第二轮。"""
    if res.get("success"):
        return False
    rc = res.get("retcode")
    return rc is None or rc in TRANSIENT


def pair_hedge_positions(positions: list[dict]) -> list[tuple[dict, dict]]:
    """同品种多空配对，供 TRADE_ACTION_CLOSE_BY 一次锁两笔。

    先配手数相同的，再把剩余多空一对一配上。手数不同时 CLOSE_BY 按较小手数对敲，
    余量留给后续市价平。每个 ticket 只出现在一对里。
    """
    grouped: dict[str, dict[str, list[dict]]] = {}
    for pos in positions or []:
        side = str(pos.get("type") or "")
        if side not in ("BUY", "SELL"):
            continue
        sym = str(pos.get("symbol") or "")
        grouped.setdefault(sym, {"BUY": [], "SELL": []})[side].append(pos)

    pairs: list[tuple[dict, dict]] = []
    for buckets in grouped.values():
        buys = list(buckets["BUY"])
        sells = list(buckets["SELL"])
        used_buy: set[int] = set()
        used_sell: set[int] = set()
        for i, buy in enumerate(buys):
            bv = float(buy.get("volume") or 0)
            for j, sell in enumerate(sells):
                if j in used_sell:
                    continue
                if abs(float(sell.get("volume") or 0) - bv) < 1e-8:
                    pairs.append((buy, sell))
                    used_buy.add(i)
                    used_sell.add(j)
                    break
        rest_buys = [b for i, b in enumerate(buys) if i not in used_buy]
        rest_sells = [s for j, s in enumerate(sells) if j not in used_sell]
        n = min(len(rest_buys), len(rest_sells))
        pairs.extend(zip(rest_buys[:n], rest_sells[:n]))
    return pairs


class MT5Client:
    def __init__(
        self,
        login: int,
        password: str,
        server: str,
        path: str = "",
        slippage: int = 20,
        magic: int = 20240615,
        *,
        reuse_terminal_session: bool = False,
    ) -> None:
        self.login = int(login)
        self.password = password
        self.server = server
        self.path = path            # terminal64.exe / terminal.exe 完整路径（真实模式必填）
        self.slippage = slippage    # 默认滑点（deviation）
        self.magic = magic          # 默认魔术号
        self.reuse_terminal_session = reuse_terminal_session
        self.connected = False
        # 某品种上次平仓成功的填充模式，批量平仓时避免每笔都从 FOK 试起
        self._close_filling_by_symbol: dict[str, int] = {}
        # 跨券商别名：中控台下发哪些代码算同一标的，节点在本地券商代码里选。
        self._symbol_aliases = SymbolAliases()
        # 粘性绑定：规范代码 -> 本券商实际代码。绑定一旦建立就优先复用，
        # 避免券商后来补齐另一个代码时把已有持仓的平仓目标切走。
        self._symbol_bindings: dict[str, str] = {}
        # 链路状态机：连续几次读到 disconnected 才判断连，连续几次读到 connected
        # 才判恢复。抖动不该反复触发拦截。
        self._link_state: str = LINK_ONLINE
        self._link_offline_hits = 0
        self._link_online_hits = 0
        self._link_at = 0.0

    # ----------------------- 连接 -----------------------
    def connect(self) -> bool:
        """初始化并登录 MT5 终端；任一步失败返回 False。"""
        if mt5 is None:
            raise MT5Error("MetaTrader5 package not available on this host")
        if not self.path:
            raise MT5Error(
                "未指定 MT5 终端路径；请将本程序放入 MetaTrader 5 安装目录后启动"
            )
        if not mt5.initialize(path=self.path):
            logger.error("mt5.initialize failed: %s", mt5.last_error())
            return False
        if self.reuse_terminal_session:
            ai = mt5.account_info()
            if ai is None or not getattr(ai, "login", None):
                logger.error("终端未登录，无法复用会话")
                mt5.shutdown()
                return False
            got = int(ai.login)
            if self.login and got != self.login:
                logger.error(
                    "终端登录号不符：当前=%s 期望=%s", got, self.login,
                )
                mt5.shutdown()
                return False
            self.login = got
            self.server = str(getattr(ai, "server", "") or self.server)
        elif self.login:
            if not mt5.login(self.login, password=self.password, server=self.server):
                logger.error(
                    "mt5.login failed for %s@%s: %s",
                    self.login, self.server, mt5.last_error(),
                )
                mt5.shutdown()
                return False
        self.connected = True
        logger.info("MT5 connected: login=%s server=%s", self.login, self.server)
        return True

    def disconnect(self) -> None:
        if mt5 is not None and self.connected:
            mt5.shutdown()
        self.connected = False

    def reconnect(self) -> bool:
        """终端进程重启后重新附着到 MT5。

        场景：用户直接关掉 MT5 再打开。`MetaTrader5` 这个 C 扩展绑定的是
        **当初那个终端进程**——进程没了之后，所有 IPC 调用（terminal_info /
        positions_get / order_send）要么抛异常、要么静默返回 None。
        只调 `connect()` 是不够的：它会再次 `initialize`，而 `initialize`
        对同一个终端路径是幂等的，不会重新附着到新起的进程上。

        所以这里先 `shutdown()` 拆掉旧绑定，再 `initialize` 重新附着。

        **绝不擅自把终端拉起来**：按 MQL5 官方文档，`initialize()` 在终端
        没运行时会自动启动它。但用户手动关掉 MT5 通常就是想停止交易，
        节点擅自重开就违背了意图 —— 终端一开、策略就可能立刻下单。
        所以这里自己先确认终端进程确实在跑，没在跑就直接放弃（返回 False），
        等用户把 MT5 开回来之后由看门狗再调一次。

        复用终端会话模式（reuse_terminal_session）下不重新登录：
        新起的终端进程仍保留着登录状态，`account_info()` 能直接读到登录号。
        非复用模式（保存了账号密码）则走正常登录流程。
        """
        if mt5 is None:
            raise MT5Error("MetaTrader5 package not available on this host")

        # 安全闸门：终端进程不在就别 initialize —— initialize 会把终端启动起来。
        # 探不到进程状态（None）时不拦：拦了就永远恢复不了，
        # 而 initialize 在终端已在跑时只是附着，不会启动它。
        running = self.terminal_process_running()
        if running is False:
            logger.info(
                "MT5 terminal process not running; skip reattach "
                "(waiting for the user to start it)"
            )
            return False

        # 先拆掉指向旧进程的绑定：不 shutdown 的话 initialize 可能复用旧连接，
        # 结果是连上了已经死掉的那个进程。
        try:
            mt5.shutdown()
        except Exception:  # noqa: BLE001
            logger.debug("mt5.shutdown before reconnect failed", exc_info=True)
        self.connected = False
        # 链路状态机复位：旧进程的状态对新进程没有意义，
        # 不复位的话「已离线」的判定会一直挂着，直到连续读够两次在线。
        self._link_state = LINK_ONLINE
        self._link_offline_hits = 0
        self._link_online_hits = 0
        self._link_at = 0.0
        return self.connect()

    def ensure(self) -> None:
        """所有交易/查询前的连接断言。"""
        if mt5 is None or not self.connected:
            raise MT5Error("MT5 not connected")

    def terminal_process_running(self) -> bool | None:
        """MT5 终端进程是否在运行。None = 探不到（当前平台不支持）。

        用途：重连之前必须确认「用户自己把终端开回来了」。
        `mt5.initialize()` 在终端没跑的时候会**自动把它拉起来**（MQL5 官方
        文档），而用户手动关掉 MT5 通常就是想停止交易 —— 节点擅自重开就
        违背了意图，终端一开策略就可能立刻下单。

        探到终端进程在跑，initialize() 就只是「附着」而不是「启动」。
        """
        return process_probe.process_running(self.terminal_exe_names())

    def terminal_exe_names(self) -> list[str]:
        """本客户端可能对应的终端可执行文件名（小写）。

        同一台机器上可能装了多个券商终端，用「同一个 exe 名」判断会把
        别的券商终端当成自己的 —— 那种情况下宁可不去重连。
        """
        names: list[str] = []
        path = (self.path or "").strip()
        if path:
            names.append(os.path.basename(path).lower())
        if not names:
            names.extend(n.lower() for n in mt5_discover.TERMINAL_NAMES)
        return names

    # ------------------------- 查询 -------------------------
    def algo_trading_allowed(self) -> bool | None:
        """终端工具栏「算法交易」是否打开。未连接或读不到时返回 None。"""
        if mt5 is None or not self.connected:
            return None
        return trade_allowed_from_terminal(mt5.terminal_info())

    # ---------------------- 链路状态（终端 ↔ 券商）----------------------
    def terminal_status(self) -> dict:
        """一次 terminal_info() 读出三个字段：链路连通性、算法交易开关、
        以及**终端进程是否还在**，并顺带推进链路状态机。

        只调一次：terminal_info() 是 IPC 调用，在 MT5 专用线程上排队执行，
        多调一次就多占一次执行器槽位。这里的字段必须来自**同一次**读，
        否则会出现「链路是旧的、开关是新的」这种自相矛盾的组合。

        `alive` 用来区分两种「读不到」：
        - 终端进程死了：terminal_info() 返回 None 或抛异常，绑定已经失效；
        - 终端还在，只是这一次读不到（IPC 抖动）。

        两者在 connected 上都表现为 None，只有 alive 能分开——节点据此判断
        要不要重新附着到终端（见 node_client._terminal_watchdog）。

        状态机在这一并推进，调用方就不必再调一次 terminal_link_state ——
        那会变成第二次 IPC 往返，白白多占一个执行器槽位。
        """
        info = None
        alive = False
        if mt5 is not None and self.connected:
            try:
                info = mt5.terminal_info()
            except Exception:  # noqa: BLE001
                info = None
            alive = info is not None
        connected = connected_from_terminal(info)
        return {
            "connected": connected,
            "trade_allowed": trade_allowed_from_terminal(info),
            "alive": alive,
            "link_state": self._advance_link_state(connected),
        }

    def terminal_link_state(self, connected: Optional[bool] = None) -> str:
        """推进链路状态机并返回链路三态。

        `connected` 为 None 时自己读一次 terminal_info()（会多一次 IPC 调用，
        优先用 terminal_status() 的结果传入）。

        去抖规则：
        - 连续 LINK_OFFLINE_CONFIRM 次读到 disconnected 才判离线；
        - 连续 LINK_ONLINE_CONFIRM 次读到 connected 才判恢复；
        - 读不到（terminal_info 返回 None / 抛异常）算 unknown：
          **不改变**已有的离线判定，但也不当成连通。

        为什么恢复也要确认：终端刚重连时 connected 变 True，券商侧可能还没
        完全就绪，第一单最容易失败。等它稳一稳再放行。
        """
        if connected is None:
            connected = self.terminal_status()["connected"]
        return self._advance_link_state(connected)

    def _advance_link_state(self, connected: Optional[bool]) -> str:
        """状态机推进（纯逻辑，不做 IPC）。"""
        if connected is None:
            # 读不到：保守。若当前已判离线就保持离线，避免把断联误判成恢复。
            if self._link_state != LINK_OFFLINE:
                self._link_state = LINK_UNKNOWN
            self._link_at = time.time()
            return self._link_state
        if connected:
            self._link_offline_hits = 0
            self._link_online_hits += 1
            if self._link_state != LINK_ONLINE and self._link_online_hits >= LINK_ONLINE_CONFIRM:
                logger.info("MT5 link recovered: %s", self._link_state)
                self._link_state = LINK_ONLINE
        else:
            self._link_online_hits = 0
            self._link_offline_hits += 1
            if self._link_state != LINK_OFFLINE and self._link_offline_hits >= LINK_OFFLINE_CONFIRM:
                logger.error(
                    "MT5 link lost: terminal not connected to trade server (%d hits)",
                    self._link_offline_hits,
                )
                self._link_state = LINK_OFFLINE
        self._link_at = time.time()
        return self._link_state

    def books_trustworthy(self) -> bool:
        """账本（持仓 / 挂单）当前是否可信：终端必须与券商连通。

        为什么需要这一层：终端与券商断连时，`positions_get` / `orders_get`
        可能**成功**返回空集合 —— 终端此刻没有在线账户，「没有持仓」是
        「读不到在线账户」造成的假象。把这种假空仓当成真空仓，策略监控会
        误发 GONE、任务被提前收口，盘上还在的仓位就变成没人管的孤儿仓
        （历史上已经因此误收口过：断联 2 秒 → 任务报 done / positions_cleared）。

        这里**现读**一次 `terminal_info()`，不走链路状态机的去抖：去抖口径要
        连续 3 次读到断开才认离线（1 秒一轮 → 3 秒），而误收口只要连续 2 轮
        空仓就发生（0.5 秒一轮 → 1 秒）—— 等去抖判离线时任务早就收掉了。
        读不到（`terminal_info()` 返回 None / 抛异常）按**不可信**处理：
        宁可多等几轮，也不能把还活着的仓位判成已平光。

        注意本方法只回答「这份账本可不可信」，不回答「有没有仓位」：
        有仓位时账本本身就是证据，不需要额外判断。
        """
        if mt5 is None or not self.connected:
            return False
        info = None
        try:
            info = mt5.terminal_info()
        except Exception:  # noqa: BLE001
            logger.debug("terminal_info failed while checking book trust", exc_info=True)
            return False
        # connected is None = 读不到链路状态，同样按不可信处理
        return connected_from_terminal(info) is True

    def link_state(self) -> str:
        """当前链路状态（不重新采样）。"""
        return self._link_state

    def link_state_at(self) -> float:
        """链路状态最后一次更新的时刻。"""
        return self._link_at

    def _link_block(self, symbol: str) -> Optional[dict]:
        """链路断连时拦住开仓；可开仓返回 None。

        这是「杜绝孤儿单」的最后一道闸：断连期间下单，回执不可靠
        （order_send 可能返回 None，也可能超时），订单却可能已在券商侧成交。
        节点若据此判定失败并收口，仓位就没人管了。

        拦下的是**确定没成交**（单根本没发出去），所以调用方可以立即按失败
        收口，不需要再等核实窗口。

        只拦开仓，不拦平仓/改单：断联时平仓本来就发不出去，拦它会让持仓
        彻底无人照管。

        这里**现读一次**链路状态，且**不走去抖**：明确读到 connected=False
        就是「此刻终端确实没连着券商」，这是确定性事实 —— 没有链路就没有
        撮合，这一单本来也成交不了，拦下它零风险。

        去抖（连续 N 次才认）只用于**上报的状态**：状态抖动会让后台看到
        断联/恢复反复横跳，但闸门本身不需要这层保护。
        """
        try:
            connected = self.terminal_status()["connected"]
        except Exception:  # noqa: BLE001
            # 读不到就放行：闸门不能因为自己出错而误伤正常交易
            return None
        if connected is not False:
            return None
        logger.error(
            "open blocked: MT5 link offline, symbol=%s (open order not sent)",
            symbol,
        )
        return {
            "success": False,
            "symbol": symbol,
            "retcode": None,
            "error": "MT5 终端与券商断连，本次开仓已拦截",
            "link_offline": True,
        }

    def account_info(self) -> dict:
        """返回账户概况（余额/净值/保证金/杠杆等）。"""
        self.ensure()
        ai = mt5.account_info()
        if ai is None:
            return {}
        return {
            "login": ai.login,
            "server": getattr(ai, "server", self.server),
            "balance": ai.balance,
            "equity": ai.equity,
            "margin": ai.margin,
            "free_margin": ai.margin_free,
            "leverage": ai.leverage,
            "currency": ai.currency,
            "margin_mode": ACCOUNT_MARGIN_MODES.get(
                getattr(ai, "margin_mode", None), ""
            ),
        }

    def positions(self) -> list[dict]:
        """返回当前所有持仓（标准化字段，方向转 BUY/SELL 字符串）。

        读失败抛 MT5Error，不得返回空列表——调用方要能区分「真空仓」和「没读到」。
        """
        self.ensure()
        out = []
        for p in mt5_book_rows(mt5.positions_get(), api_name="positions_get"):
            out.append(
                {
                    "ticket": p.ticket,
                    "symbol": p.symbol,
                    "type": "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL",
                    "volume": p.volume,
                    "price_open": p.price_open,
                    "price_current": p.price_current,
                    "sl": p.sl,
                    "tp": p.tp,
                    "profit": p.profit,
                    "magic": p.magic,
                    "comment": p.comment,
                    "time": p.time,
                }
            )
        return out

    def pending_orders(self) -> list[dict]:
        """返回当前所有未成交挂单（字段口径对齐 positions，方便上层同构处理）。

        `volume` 取 volume_current（剩余待成交量）而不是 volume_initial：部分成交
        后剩下的才是还挂在盘上的量。
        """
        self.ensure()
        out = []
        for o in mt5_book_rows(mt5.orders_get(), api_name="orders_get"):
            otype = int(getattr(o, "type", -1))
            direction, kind = _PENDING_TYPE_NAMES.get(otype, ("", ""))
            if not direction:
                continue  # 市价单在 orders_get 里只是瞬时态，不纳入挂单口径
            out.append(
                {
                    "ticket": o.ticket,
                    "symbol": o.symbol,
                    "type": direction,
                    "pending_kind": kind,
                    "volume": float(
                        getattr(o, "volume_current", 0) or getattr(o, "volume_initial", 0) or 0
                    ),
                    "price_open": float(getattr(o, "price_open", 0) or 0),
                    "price_current": float(getattr(o, "price_current", 0) or 0),
                    "sl": float(getattr(o, "sl", 0) or 0),
                    "tp": float(getattr(o, "tp", 0) or 0),
                    "magic": int(getattr(o, "magic", 0) or 0),
                    "comment": getattr(o, "comment", "") or "",
                    "time": getattr(o, "time_setup", 0),
                }
            )
        return out

    def pending_orders_by_magic(self, magic: int) -> list[dict]:
        """按魔术号筛选挂单：策略任务据此判断自己名下还有没有在途的单。"""
        target = int(magic)
        return [o for o in self.pending_orders() if int(o.get("magic") or 0) == target]

    def _daily_change_pct(self, info, mid: float) -> float:
        """日涨跌幅 %，与 MT5 Market Watch「Daily Change」列一致（SYMBOL_PRICE_CHANGE，相对昨收）。"""
        if info is not None:
            pc = getattr(info, "price_change", None)
            if pc is not None:
                return round(float(pc), 4)
        open_px = float(getattr(info, "session_open", 0) or getattr(info, "price_open", 0) or 0) if info else 0.0
        if open_px:
            return round((mid - open_px) / open_px * 100, 4)
        return 0.0

    def server_time_offset_sec(self) -> Optional[int]:
        """券商 MT5 服务器时间相对真实 UTC 的偏移（秒）。

        按欧洲夏令时日历确定（冬令时 +2h、夏令时 +3h），任何时候都有确定值，
        不再依赖 tick 报价推断，也不受周末休市 / 刚重连影响。
        """
        return broker_offset_sec(time.time())

    def quotes(self, symbols: list[str]) -> dict[str, dict]:
        """批量取观察列表报价详情（买价/卖价/中间价/日变化）。"""
        self.ensure()
        out: dict[str, dict] = {}
        for sym in symbols:
            resolved = self.resolve_symbol(sym)
            if not resolved:
                continue
            tick = mt5.symbol_info_tick(resolved)
            if not tick or not (tick.bid or tick.ask):
                continue
            info = mt5.symbol_info(resolved)
            digits = int(getattr(info, "digits", 5) or 5) if info else 5
            bid = float(tick.bid or 0)
            ask = float(tick.ask or 0)
            mid = round((bid + ask) / 2, digits) if bid and ask else round(ask or bid, digits)
            out[sym] = {
                "bid": round(bid, digits),
                "ask": round(ask, digits),
                "mid": mid,
                "change": self._daily_change_pct(info, mid),
            }
        return out

    def prices(self, symbols: list[str]) -> dict[str, float]:
        """批量取观察列表的中间价（供后端做区间方向过滤）。"""
        return {sym: q["mid"] for sym, q in self.quotes(symbols).items()}

    # --------------------- 品种解析 -------------------
    def apply_symbol_groups(self, groups: object) -> None:
        """装载中控台下发的品种别名组（整体覆盖）。"""
        try:
            self._symbol_aliases.configure(groups)
        except ValueError as exc:
            logger.warning("ignore invalid symbol groups: %s", exc)
            return
        logger.info(
            "symbol groups applied (%d group(s))",
            len(self._symbol_aliases.export().get("groups") or []),
        )

    def apply_symbol_bindings(self, bindings: object) -> None:
        """装载中控台保存的粘性绑定（规范代码 -> 券商实际代码）。"""
        if not isinstance(bindings, dict):
            return
        loaded: dict[str, str] = {}
        for canonical, actual in bindings.items():
            key = normalize_symbol(canonical)
            value = str(actual or "").strip()
            if key and value:
                loaded[key] = value
        # 中控台的绑定优先；但连接闪断时中控台快照可能还没带上本进程刚建立的
        # 新绑定，因此保留本地已有键。别名组被删时绑定仍保留，供按品种平仓兜底。
        self._symbol_bindings.update(loaded)

    def symbol_bindings(self) -> dict[str, str]:
        """当前粘性绑定，供账户快照回报中控台。"""
        return dict(self._symbol_bindings)

    def symbol_inventory(self) -> dict[str, list[str]]:
        """已配置别名组里，本券商实际存在的代码（供后台展示/诊断）。"""
        self.ensure()
        out: dict[str, list[str]] = {}
        try:
            for group in self._symbol_aliases.export().get("groups") or []:
                canonical = str(group.get("canonical") or "")
                if not canonical:
                    continue
                members = [canonical, *[str(a) for a in group.get("aliases") or []]]
                present: list[str] = []
                for member in members:
                    try:
                        if mt5.symbol_info(member) is not None:
                            present.append(member)
                    except Exception:  # noqa: BLE001
                        continue
                if present:
                    out[canonical] = present
        except Exception as exc:  # noqa: BLE001
            logger.debug("symbol inventory failed: %s", exc)
        return out

    def _select_symbol(self, symbol: str):
        """取品种信息；不可见时选入行情。不存在返回 None。"""
        info = mt5.symbol_info(symbol)
        if info is None:
            return None
        if not info.visible:
            mt5.symbol_select(symbol, True)
        return info

    def _remember_binding(self, canonical: str, actual: str) -> None:
        if not canonical or not actual:
            return
        if self._symbol_bindings.get(canonical) != actual:
            self._symbol_bindings[canonical] = actual
            logger.info("symbol binding: %s -> %s", canonical, actual)

    def resolve_symbol(self, symbol: str) -> Optional[str]:
        """解析为券商实际品种名。

        顺序：粘性绑定 -> 原名 -> 常见后缀 -> 别名组里唯一存在的代码 ->
        历史前缀扫描（仅当该代码不属于任何别名组时）。

        命中后若行情不可见会自动 symbol_select 选入，确保能取到 tick。
        """
        self.ensure()
        group = self._symbol_aliases.group_for(symbol)
        canonical = group["canonical"] if group else None
        # 1) 已有粘性绑定：券商后来补了另一个代码也不改，持仓期间保持一致。
        if canonical:
            bound = self._symbol_bindings.get(canonical)
            if bound:
                if self._select_symbol(bound) is not None:
                    return bound
                self._symbol_bindings.pop(canonical, None)
                logger.warning(
                    "symbol binding %s -> %s no longer exists; re-resolve",
                    canonical, bound,
                )
        candidates = [symbol, symbol.upper()]
        # 常见券商后缀（如 XAUUSD.m / EURUSDmicro 等）
        for suffix in (".m", ".c", "m", "micro", ".pro", ".raw", "."):
            candidates.append(f"{symbol}{suffix}")
        seen = set()
        for cand in candidates:
            if cand in seen:
                continue
            seen.add(cand)
            info = self._select_symbol(cand)
            if info is not None:
                if canonical:
                    self._remember_binding(canonical, cand)
                return cand
        # 2) 显式别名组：本地只存在一个成员时才能自动切换；多个候选时拒绝猜测。
        if group:
            present: list[str] = []
            for member in [canonical, *[str(a) for a in group.get("aliases") or []]]:
                if not member:
                    continue
                if self._select_symbol(member) is not None:
                    present.append(member)
            if len(present) == 1:
                chosen = present[0]
                self._remember_binding(canonical, chosen)
                return chosen
            if len(present) > 1:
                logger.error(
                    "symbol %s ambiguous in broker: candidates=%s",
                    symbol, ",".join(present),
                )
                return None
            logger.warning(
                "symbol %s not found in alias group %s", symbol, canonical,
            )
            return None
        # 3) 历史兼容兜底：未配置别名组时，扫描全部品种做前缀匹配。
        base = symbol.upper()
        for info in mt5.symbols_get() or []:
            if info.name.upper().startswith(base):
                mt5.symbol_select(info.name, True)
                return info.name
        logger.warning("symbol not resolved: %s", symbol)
        return None

    def filling_modes(self, symbol: str, *, pending: bool = False) -> list[int]:
        """返回该品种可尝试的填充模式顺序（优先用品种支持的，再补全兜底项）。

        挂单要单独排序：挂单在成交前一直留在盘上，语义上就是 RETURN（未成交部分
        保留），多数券商对 TRADE_ACTION_PENDING 只接受它，而 symbol_info.filling_mode
        这个位掩码描述的是市价成交能力，照搬过来会让首选项必然吃到 10030。
        """
        if pending:
            return [
                mt5.ORDER_FILLING_RETURN,
                mt5.ORDER_FILLING_IOC,
                mt5.ORDER_FILLING_FOK,
            ]
        info = mt5.symbol_info(symbol)
        order = []
        if info is not None:
            fm = info.filling_mode  # 位掩码：1=FOK, 2=IOC
            if fm & 1:
                order.append(mt5.ORDER_FILLING_FOK)
            if fm & 2:
                order.append(mt5.ORDER_FILLING_IOC)
        # 始终保留兜底，覆盖部分券商上报不准的情况
        for f in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
            if f not in order:
                order.append(f)
        return order

    # --------------------------- 交易 -------------------------
    def place_market_order(self, symbol: str, action: str, volume: float,
                           sl: Optional[float] = None, tp: Optional[float] = None,
                           comment: str = "", magic: Optional[int] = None,
                           max_retry: int = 3, *, capture_balance_before_open: bool = False) -> dict:
        """下市价单。内部循环处理：填充模式切换(10030) + 瞬时错误重试(刷新价格)。

        返回值额外带两个内部时刻（`_order_at` / `_filled_at`）：下单前与返回后的
        本地时刻，供上层算「券商往返耗时」。它们是观测字段，不参与任何交易判断。
        """
        self.ensure()
        resolved = self.resolve_symbol(symbol)
        if not resolved:
            return {"success": False, "error": f"symbol not found: {symbol}"}
        blocked = self._link_block(symbol)
        if blocked is not None:
            return blocked

        order_type = mt5.ORDER_TYPE_BUY if action == "BUY" else mt5.ORDER_TYPE_SELL
        fillings = self.filling_modes(resolved)
        fill_idx = 0     # 当前尝试的填充模式下标
        attempt = 0      # 瞬时错误重试计数
        last = None
        # 下单时刻（第一次真正调 order_send 之前）；填了也不会用
        order_at = 0.0
        filled_at = 0.0

        while attempt <= max_retry and fill_idx < len(fillings):
            # 每次都重新取价（重试时价格可能已变）
            tick = mt5.symbol_info_tick(resolved)
            if tick is None:
                return {"success": False, "error": "no tick", "symbol": symbol}
            price = tick.ask if action == "BUY" else tick.bid
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": resolved,
                "volume": float(volume),
                "type": order_type,
                "price": price,
                "deviation": self.slippage,
                "magic": int(magic if magic is not None else self.magic),
                "comment": comment or "tv-signal",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": fillings[fill_idx],
            }
            if sl:
                request["sl"] = float(sl)
            if tp:
                request["tp"] = float(tp)

            balance = None
            if capture_balance_before_open:
                try:
                    reading = getattr(mt5.account_info(), "balance", None)
                    if type(reading) in (int, float) and math.isfinite(reading):
                        balance = reading
                except Exception:  # noqa: BLE001
                    logger.debug("读取首单余额失败", exc_info=True)
            order_at = time.time()
            result = mt5.order_send(request)
            filled_at = time.time()
            last = result
            if result is None:
                logger.error("order_send returned None: %s", mt5.last_error())
                attempt += 1
                continue

            rc = result.retcode
            if rc in (RET_DONE, RET_DONE_PARTIAL):
                # 成交
                report = {
                    "success": True,
                    "symbol": symbol,
                    "resolved_symbol": resolved,
                    "retcode": rc,
                    "order": result.order,
                    "deal": result.deal,
                    "volume": result.volume,
                    "price": result.price,
                    "_order_at": order_at,
                    "_filled_at": filled_at,
                }
                if balance is not None:
                    report["balance_before_open"] = balance
                return report
            if rc == RET_INVALID_FILL:
                fill_idx += 1  # 换下一种填充模式（不消耗重试次数）
                continue
            if rc in TRANSIENT:
                # 瞬时错误：退避后重试（下一轮会刷新价格）
                attempt += 1
                _backoff_sleep(attempt, max_retry)
                continue
            # 其余视为致命错误，直接返回
            return {
                "success": False, "symbol": symbol, "retcode": rc,
                "error": result.comment,
                "_order_at": order_at, "_filled_at": filled_at,
            }

        return {
            "success": False,
            "symbol": symbol,
            "retcode": getattr(last, "retcode", None),
            "error": getattr(last, "comment", "order failed after retries"),
            "_order_at": order_at,
            "_filled_at": filled_at,
        }

    def _pending_price_status(self, symbol: str, action: str, price: float,
                              kind: str = PENDING_LIMIT) -> tuple[Optional[str], Optional[str]]:
        """挂单价合法性。(None, None) 可挂；否则是 (side|stops|unavailable, 原因)。

        side：落在成交侧的错误一侧（多单限价不低于卖价，空单限价不高于买价）。
        stops：方向对，但离现价小于 trade_stops_level。
        unavailable：品种或报价暂时读不到，调用方应下拍再试，不要改市价。
        """
        resolved = self.resolve_symbol(symbol)
        if not resolved:
            return "unavailable", f"symbol not found: {symbol}"
        if price <= 0:
            return "unavailable", "挂单价需大于 0"
        tick = mt5.symbol_info_tick(resolved)
        if tick is None:
            return "unavailable", "no tick"
        info = mt5.symbol_info(resolved)
        point = float(getattr(info, "point", 0.0) or 0.0) if info else 0.0
        digits = int(getattr(info, "digits", 5) or 5) if info else 5
        stops = int(getattr(info, "trade_stops_level", 0) or 0) if info else 0
        # 挂单成交侧：BUY 用 ask、SELL 用 bid，与该方向真正的成交价口径一致
        market = float(tick.ask if action == "BUY" else tick.bid)
        if market <= 0:
            return "unavailable", "no tick"
        below = price < market
        # BUY LIMIT 挂在现价下方等回落，SELL LIMIT 挂在上方等反弹；STOP 单方向相反
        want_below = (action == "BUY") == (kind == PENDING_LIMIT)
        if below != want_below:
            side = "低于" if want_below else "高于"
            return "side", (
                f"{action} {kind} 挂单价 {round(price, digits)} 必须{side}现价 "
                f"{round(market, digits)}"
            )
        if stops > 0 and point > 0 and abs(price - market) < stops * point:
            return "stops", (
                f"挂单价距现价 {round(abs(price - market) / point)} 点，"
                f"低于券商要求的 {stops} 点"
            )
        return None, None

    def pending_price_block(self, symbol: str, action: str, price: float,
                            kind: str = PENDING_LIMIT) -> Optional[str]:
        """可挂返回 None，否则返回 side / stops / unavailable。"""
        code, _message = self._pending_price_status(symbol, action, price, kind)
        return code

    def check_pending_price(self, symbol: str, action: str, price: float,
                            kind: str = PENDING_LIMIT) -> Optional[str]:
        """校验挂单价是否落在合法一侧且离现价足够远；合法返回 None，否则返回原因。

        单独抽出来是为了让上层能在真正下单前批量预检一整组阶梯价：挂单被券商拒掉
        （10015 价格非法 / 10016 距离太近）不像市价单那样重试就能好，只能改价，
        所以宁可在下第一笔之前就发现整组都不可行。
        """
        _code, message = self._pending_price_status(symbol, action, price, kind)
        return message

    def place_pending_order(self, symbol: str, action: str, volume: float, price: float,
                            sl: Optional[float] = None, tp: Optional[float] = None,
                            comment: str = "", magic: Optional[int] = None,
                            kind: str = PENDING_LIMIT, max_retry: int = 3) -> dict:
        """挂限价 / 止损单。成功返回 pending=True，此时只是挂上了，并未成交。

        与市价单的关键差别：价格由调用方给定，不刷新、不重取，因此瞬时错误重试也
        不会改价；请求里没有 deviation（挂单按挂单价成交，没有滑点容忍的概念）。

        返回值同样带 `_order_at` / `_filled_at` 两个内部时刻（观测字段）。
        """
        self.ensure()
        resolved = self.resolve_symbol(symbol)
        if not resolved:
            return {"success": False, "error": f"symbol not found: {symbol}"}
        blocked = self._link_block(symbol)
        if blocked is not None:
            return blocked
        kind = str(kind or PENDING_LIMIT).strip().lower()
        order_type = PENDING_ORDER_TYPES.get((action, kind))
        if order_type is None:
            return {"success": False, "symbol": symbol,
                    "error": f"unsupported pending order: {action} {kind}"}
        reject = self.check_pending_price(symbol, action, float(price), kind)
        if reject:
            return {"success": False, "symbol": symbol, "error": reject}

        fillings = self.filling_modes(resolved, pending=True)
        fill_idx = 0
        attempt = 0
        last = None
        order_at = 0.0
        filled_at = 0.0

        while attempt <= max_retry and fill_idx < len(fillings):
            request = {
                "action": mt5.TRADE_ACTION_PENDING,
                "symbol": resolved,
                "volume": float(volume),
                "type": order_type,
                "price": float(price),
                "magic": int(magic if magic is not None else self.magic),
                "comment": comment or "tv-signal",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": fillings[fill_idx],
            }
            if sl:
                request["sl"] = float(sl)
            if tp:
                request["tp"] = float(tp)

            order_at = time.time()
            result = mt5.order_send(request)
            filled_at = time.time()
            last = result
            if result is None:
                logger.error("pending order_send returned None: %s", mt5.last_error())
                attempt += 1
                continue

            rc = result.retcode
            if rc in (RET_DONE, RET_DONE_PARTIAL):
                return {
                    "success": True,
                    "pending": True,
                    "symbol": symbol,
                    "resolved_symbol": resolved,
                    "action": action,
                    "pending_kind": kind,
                    "retcode": rc,
                    "order": result.order,
                    "volume": float(volume),
                    "price": float(price),
                    "_order_at": order_at,
                    "_filled_at": filled_at,
                }
            if rc == RET_INVALID_FILL:
                fill_idx += 1
                continue
            if rc in TRANSIENT:
                attempt += 1
                _backoff_sleep(attempt, max_retry)
                continue
            return {
                "success": False, "symbol": symbol, "retcode": rc,
                "error": result.comment,
                "_order_at": order_at, "_filled_at": filled_at,
            }

        return {
            "success": False,
            "symbol": symbol,
            "retcode": getattr(last, "retcode", None),
            "error": getattr(last, "comment", "pending order failed after retries"),
            "_order_at": order_at,
            "_filled_at": filled_at,
        }

    def modify_pending_order(self, ticket: int, price: float,
                             sl: Optional[float] = None, tp: Optional[float] = None,
                             max_retry: int = 3) -> dict:
        """改挂单的价格和止损止盈（TRADE_ACTION_MODIFY）。不能改手数和备注。

        sl / tp 传 None 表示沿用挂单上的现值。价格不合法时直接拒绝，不发给终端。
        """
        self.ensure()
        target = int(ticket)
        order = next(
            (o for o in self.pending_orders() if int(o.get("ticket") or 0) == target),
            None,
        )
        if order is None:
            return {"success": False, "ticket": target, "error": f"order not found: {target}"}
        action = str(order.get("type") or "")
        kind = str(order.get("pending_kind") or PENDING_LIMIT)
        reject = self.check_pending_price(order["symbol"], action, float(price), kind)
        if reject:
            return {
                "success": False, "ticket": target, "symbol": order["symbol"], "error": reject,
            }
        resolved = self.resolve_symbol(order["symbol"])
        if not resolved:
            return {"success": False, "ticket": target, "error": f"symbol not found: {order['symbol']}"}
        send_sl = float(order.get("sl") or 0.0) if sl is None else float(sl or 0.0)
        send_tp = float(order.get("tp") or 0.0) if tp is None else float(tp or 0.0)
        fillings = self.filling_modes(resolved, pending=True)
        fill_idx = 0
        attempt = 0
        last = None
        while attempt <= max_retry and fill_idx < len(fillings):
            request = {
                "action": mt5.TRADE_ACTION_MODIFY,
                "order": target,
                "symbol": resolved,
                "price": float(price),
                "sl": send_sl,
                "tp": send_tp,
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": fillings[fill_idx],
            }
            result = mt5.order_send(request)
            last = result
            if result is None:
                logger.error("modify pending order_send returned None: %s", mt5.last_error())
                attempt += 1
                continue
            rc = result.retcode
            if rc in (RET_DONE, RET_DONE_PARTIAL):
                return {
                    "success": True,
                    "ticket": target,
                    "symbol": order["symbol"],
                    "price": float(price),
                    "sl": send_sl,
                    "tp": send_tp,
                    "retcode": rc,
                }
            if rc == RET_INVALID_FILL:
                fill_idx += 1
                continue
            if rc in TRANSIENT:
                attempt += 1
                _backoff_sleep(attempt, max_retry)
                continue
            return {
                "success": False, "ticket": target, "symbol": order["symbol"],
                "retcode": rc, "error": result.comment,
            }
        return {
            "success": False,
            "ticket": target,
            "symbol": order["symbol"],
            "retcode": getattr(last, "retcode", None),
            "error": getattr(last, "comment", "modify pending failed after retries"),
        }

    def cancel_order(self, ticket: int, max_retry: int = 3) -> dict:
        """撤掉一张挂单（TRADE_ACTION_REMOVE）。

        撤单失败留下的是无人管的在途单，和平仓失败一样危险，所以同样对瞬时错误重试。
        """
        self.ensure()
        target = int(ticket)
        attempt = 0
        last = None
        while attempt <= max_retry:
            result = mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE, "order": target})
            last = result
            if result is None:
                logger.error("cancel order_send returned None: %s", mt5.last_error())
                attempt += 1
                continue
            rc = result.retcode
            if rc in (RET_DONE, RET_DONE_PARTIAL):
                return {"success": True, "action": "CANCEL", "ticket": target, "retcode": rc}
            if rc in TRANSIENT:
                attempt += 1
                _backoff_sleep(attempt, max_retry)
                continue
            return {"success": False, "action": "CANCEL", "ticket": target,
                    "retcode": rc, "error": result.comment}
        return {
            "success": False,
            "action": "CANCEL",
            "ticket": target,
            "retcode": getattr(last, "retcode", None),
            "error": getattr(last, "comment", "cancel failed after retries"),
        }

    def cancel_orders_by_magic(self, magic: int) -> dict:
        """撤掉某魔术号名下的全部挂单（只动本任务的单）。"""
        results = [
            self.cancel_order(int(o["ticket"])) for o in self.pending_orders_by_magic(magic)
        ]
        return {
            "success": all(r.get("success") for r in results) if results else True,
            "action": "CANCEL",
            "magic": int(magic),
            "cancelled": _cancelled_count(results),
            "results": results,
        }

    def cancel_pending_all(
        self, scope: str = "all", *, magics: Optional[set[int]] = None,
    ) -> dict:
        """扫全部未成交挂单并批量撤销（后台「删挂单」落点，不动持仓）。

        撤单语义直接复用 `_cancel_many` —— 它已经实现「先无退避连发、
        瞬时失败再带退避重试」，重写会丢掉这层保护。

        scope：
        - `all`（默认）不过滤，手工单与策略单一起撤；
        - `manual` 只撤 magic=0 的手工单（`limit_watch` 认的手工触发单口径）；
        - `strategy` 只撤 `magics` 名下的单，缺 `magics` 时不动任何单。

        `remaining` 在撤完后重新读一次挂单簿，由节点侧给出权威值：
        服务端复扫要靠它判断是否还有残余（快照有延迟，不能拿旧快照猜）。
        """
        self.ensure()
        orders = self.pending_orders()          # 已过滤市价单，只含真挂单
        want = str(scope or "all").strip().lower()
        if want not in ("all", "manual", "strategy"):
            want = "all"        # 未知 scope 收敛成「撤光」，同时保证回显值始终是已知口径
        if want == "manual":
            orders = [o for o in orders if int(o.get("magic") or 0) == 0]
        elif want == "strategy":
            if not magics:
                return {
                    "success": True, "action": "CANCEL_ALL", "scope": want,
                    "cancelled": 0, "failed": [], "results": [],
                    "remaining": len(self.pending_orders()),
                    "error": "strategy 范围未指定魔术号，未撤任何单",
                }
            targets = {int(m) for m in magics}
            orders = [o for o in orders if int(o.get("magic") or 0) in targets]

        results = self._cancel_many(orders)
        remaining = self.pending_orders()        # 撤完复读，给复扫判据
        failed = [r for r in results if not r.get("success")]
        return {
            "success": not failed,
            "action": "CANCEL_ALL",
            "scope": want,
            "cancelled": _cancelled_count(results),
            "failed": failed,
            "results": results,
            "remaining": len(remaining),
        }

    def close_position(self, pos: dict, max_retry: int = 3) -> dict:
        """平掉单个持仓：下反方向 deal，并通过 position=ticket 指定要平的仓位。

        与开仓同样处理填充模式切换与瞬时错误重试：平仓失败留下的是无人管的持仓，
        比开仓失败更危险，不能一遇到 requote 就放弃。
        """
        self.ensure()
        resolved = pos["symbol"]
        is_buy = pos["type"] == "BUY"
        close_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY  # 反向平仓
        fillings = self.filling_modes(resolved)
        cached = self._close_filling_by_symbol.get(str(resolved))
        if cached is not None and cached in fillings:
            fillings = [cached] + [f for f in fillings if f != cached]
        fill_idx = 0     # 当前尝试的填充模式下标
        attempt = 0      # 瞬时错误重试计数
        last = None

        def _fail(error: str, retcode: Optional[int] = None) -> dict:
            out = {
                "success": False,
                "ticket": pos["ticket"],
                "symbol": pos["symbol"],
                "action": "CLOSE",
                "volume": float(pos["volume"]),
                "position_type": pos["type"],
                "error": error,
            }
            if retcode is not None:
                out["retcode"] = retcode
            return out

        while attempt <= max_retry and fill_idx < len(fillings):
            # 每次都重新取价（重试时价格可能已变）
            tick = mt5.symbol_info_tick(resolved)
            if tick is None:
                return _fail("no tick")
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": resolved,
                "volume": float(pos["volume"]),
                "type": close_type,
                "position": pos["ticket"],
                "price": tick.bid if is_buy else tick.ask,
                "deviation": self.slippage,
                "magic": int(pos.get("magic") or self.magic),
                "comment": "close",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": fillings[fill_idx],
            }
            result = mt5.order_send(request)
            last = result
            if result is None:
                logger.error("close order_send returned None: %s", mt5.last_error())
                attempt += 1
                continue

            rc = result.retcode
            if rc in (RET_DONE, RET_DONE_PARTIAL):
                filling = fillings[fill_idx]
                self._close_filling_by_symbol[str(resolved)] = filling
                return {
                    "success": True,
                    "ticket": pos["ticket"],
                    "symbol": pos["symbol"],
                    "action": "CLOSE",
                    "volume": float(pos["volume"]),
                    "position_type": pos["type"],
                    "retcode": rc,
                    "type_filling": filling,
                }
            if rc == RET_INVALID_FILL:
                fill_idx += 1  # 换下一种填充模式（不消耗重试次数）
                continue
            if rc in TRANSIENT:
                attempt += 1
                _backoff_sleep(attempt, max_retry)
                continue
            return _fail(result.comment, rc)

        return _fail(
            getattr(last, "comment", "close failed after retries"),
            getattr(last, "retcode", None),
        )

    def _cancel_many(self, orders: list[dict]) -> list[dict]:
        """撤一批挂单：先无睡眠连发，瞬时失败再带退避重试。"""
        tickets = [int(o["ticket"]) for o in orders or [] if o.get("ticket") is not None]
        if not tickets:
            return []
        by_ticket: dict[int, dict] = {}
        retry: list[int] = []
        for ticket in tickets:
            res = self.cancel_order(ticket, max_retry=0)
            if res.get("success"):
                by_ticket[ticket] = res
            elif _retryable_batch_fail(res):
                retry.append(ticket)
            else:
                by_ticket[ticket] = res
        for ticket in retry:
            by_ticket[ticket] = self.cancel_order(ticket)
        return [by_ticket[t] for t in tickets]

    def _close_many(self, positions: list[dict]) -> list[dict]:
        """市价平一批持仓：先无睡眠连发，瞬时失败再带退避重试。"""
        rows = list(positions or [])
        if not rows:
            return []
        by_ticket: dict[int, dict] = {}
        retry: list[dict] = []
        for pos in rows:
            res = self.close_position(pos, max_retry=0)
            ticket = int(pos["ticket"])
            if res.get("success"):
                by_ticket[ticket] = res
            elif _retryable_batch_fail(res):
                retry.append(pos)
            else:
                by_ticket[ticket] = res
        for pos in retry:
            by_ticket[int(pos["ticket"])] = self.close_position(pos)
        return [by_ticket[int(p["ticket"])] for p in rows]

    def _hedge_close_by_available(self) -> bool:
        """CLOSE_BY 只在已连接的真实终端上试；未连接的单测走市价路径。"""
        return bool(
            mt5 is not None
            and self.connected
            and getattr(mt5, "TRADE_ACTION_CLOSE_BY", None) is not None
        )

    def _close_by_positions(self, pos: dict, pos_by: dict, max_retry: int = 0) -> dict:
        """用 CLOSE_BY 把两笔反向持仓对敲。"""
        self.ensure()
        action = getattr(mt5, "TRADE_ACTION_CLOSE_BY", None)
        if action is None:
            return {"success": False, "error": "close_by unsupported"}
        attempt = 0
        last = None
        while attempt <= max_retry:
            result = mt5.order_send({
                "action": action,
                "position": int(pos["ticket"]),
                "position_by": int(pos_by["ticket"]),
                "magic": int(pos.get("magic") or self.magic),
                "comment": "close_by",
            })
            last = result
            if result is None:
                logger.error("close_by order_send returned None: %s", mt5.last_error())
                attempt += 1
                continue
            rc = result.retcode
            if rc in (RET_DONE, RET_DONE_PARTIAL):
                return {
                    "success": True,
                    "action": "CLOSE_BY",
                    "ticket": pos["ticket"],
                    "ticket_by": pos_by["ticket"],
                    "retcode": rc,
                }
            if rc in TRANSIENT:
                attempt += 1
                _backoff_sleep(attempt, max_retry)
                continue
            return {
                "success": False,
                "action": "CLOSE_BY",
                "ticket": pos["ticket"],
                "ticket_by": pos_by["ticket"],
                "retcode": rc,
                "error": result.comment,
            }
        return {
            "success": False,
            "action": "CLOSE_BY",
            "ticket": pos["ticket"],
            "ticket_by": pos_by["ticket"],
            "retcode": getattr(last, "retcode", None),
            "error": getattr(last, "comment", "close_by failed after retries"),
        }

    def _close_hedges_burst(self, positions: list[dict]) -> list[dict]:
        """对冲锁仓：爆发式 CLOSE_BY；已从账户消失的 ticket 记成功，残留交给市价平。

        不按魔术号过滤——只用于全账户/按品种清仓。按魔术号收口若拿去对敲，
        会误平另一条策略的反向仓。
        """
        if not self._hedge_close_by_available():
            return []
        pairs = pair_hedge_positions(positions)
        if not pairs:
            return []
        retry_pairs: list[tuple[dict, dict]] = []
        skip_rest = False
        for a, b in pairs:
            if skip_rest:
                break
            res = self._close_by_positions(a, b, max_retry=0)
            if res.get("success"):
                continue
            if _retryable_batch_fail(res):
                retry_pairs.append((a, b))
            else:
                # 券商不支持对敲或业务拒绝：余下全部改走市价，不再连发 CLOSE_BY
                skip_rest = True
        if not skip_rest:
            for a, b in retry_pairs:
                self._close_by_positions(a, b)
        paired = {int(a["ticket"]) for a, b in pairs} | {int(b["ticket"]) for a, b in pairs}
        remaining = {int(p["ticket"]) for p in self.positions()}
        gone: list[dict] = []
        for pos in positions:
            ticket = int(pos["ticket"])
            if ticket in paired and ticket not in remaining:
                gone.append({
                    "success": True,
                    "ticket": pos["ticket"],
                    "symbol": pos.get("symbol"),
                    "action": "CLOSE",
                    "volume": float(pos.get("volume") or 0),
                    "position_type": pos.get("type"),
                    "close_by": True,
                })
        return gone

    def close_ticket(self, ticket: int) -> dict:
        """按订单号平仓。"""
        for p in self.positions():
            if p["ticket"] == ticket:
                return self.close_position(p)
        return {"success": False, "action": "CLOSE", "ticket": ticket, "error": f"position not found: {ticket}"}

    def positions_by_magic(self, magic: int) -> list[dict]:
        """按魔术号筛选持仓：策略托管任务据此判断自己是否已全平。"""
        target = int(magic)
        return [p for p in self.positions() if int(p.get("magic") or 0) == target]

    def close_by_magic(self, magic: int) -> dict:
        """平掉某魔术号的全部持仓并撤掉其挂单（只动本任务的单）。

        先撤单再平仓：反过来的话，平仓到撤单之间价格若正好触及挂单价，会当场成交
        出一笔新持仓，收口完成时账上反而又有仓了。
        """
        cancels = self._cancel_many(self.pending_orders_by_magic(magic))
        # 不走 CLOSE_BY：对敲可能误平其它魔术号的反向仓
        results = self._close_many(self.positions_by_magic(magic))
        ok = all(r.get("success") for r in results + cancels) if results or cancels else True
        return {
            "success": ok,
            "action": "CLOSE",
            "magic": int(magic),
            "closed": _closed_count(results),
            "cancelled": _cancelled_count(cancels),
            "results": results,
            "cancel_results": cancels,
        }

    def _history_deals(self, since_ts: float | None = None):
        """取时间窗内的成交历史；失败或空返回空元组。

        **上界换算到服务器钟面域**再交给 MT5：`deal.time` 是服务器钟面
        （比真实 UTC 快 offset 秒），上界若按真实 UTC 取，最近的成交会被
        整段截掉 —— 策略收口时算出的已实现盈亏会偏小甚至为 0。

        **下界额外放宽 14 小时**：调用方传的 `since_ts` 时钟不统一 ——
        策略任务传的是 `time.time()`（真实 UTC），手动分散仓传的是持仓的
        `position.time`（服务器钟面），两者可能混用。放宽到偏移推断的合法上限，
        无论实际偏移是 -12h 还是 +14h 都不会漏掉该查的成交。
        多读出来的成交按魔术号过滤，不影响结果。
        """
        self.ensure()
        offset = self.server_time_offset_sec()
        start, end = history_window(
            since_ts, offset,
            back_sec=_OFFSET_TICK_MAX_AGE + 60,
        )
        return mt5.history_deals_get(start, end) or ()

    def history_deals_since(self, since_ts: float, after_deal_id: int = 0) -> list[dict]:
        """取 (since_ts, ∞) 内且成交号大于 `after_deal_id` 的成交，标准化字段返回。

        增量采集用。**读失败必须抛错，不能返回空列表** —— 调用方据此决定是否推进
        同步游标；若把「读失败」当成「没有新成交」，那段历史就永久丢了。

        时间窗取宽（回看 2 分钟），再用成交号做精确去重：同一秒内可能有多笔成交，
        只按时间戳过滤会漏单（见 deal_cursor 的说明）。

        **窗口两端都在服务器钟面域**：`since_ts` 与返回的 `deal.time` 是同一时钟
        （MT5 服务器钟面，比真实 UTC 快 offset 秒）。上界若按真实 UTC 取，最近
        offset 秒的成交会被整段截掉 —— 这正是「前端概览比 MT5 晚三个小时」的
        成因；更糟的是游标会被推进到服务器钟面域，此后 `start > end`，
        采集**永久停滞**，节点再也上报不了任何新成交。

        返回的每项含 deal_id / order_id / position_id / symbol / direction /
        deal_type / entry_type / reason / volume / price / profit / swap /
        commission / magic / comment / time（time 为服务器钟面域 Unix 秒）。

        **deal_type 是 MT5 原始成交类型**（`DEAL_TYPE_*`），不能丢：只有它能
        区分「一笔真交易」与「一笔出入金等资金操作」（`DEAL_TYPE_BALANCE`），
        余额变动的来源判定完全依赖它。direction 只映射 BUY/SELL，出入金成交
        会被兜底成 "BUY" —— 靠 direction 判断资金操作会把出入金误认成开仓。
        """
        self.ensure()

        # MT5 的 DEAL_ENTRY_* / DEAL_TYPE_* 常量；包不可用时回退到文档值
        entry_in = int(getattr(mt5, "DEAL_ENTRY_IN", 0) if mt5 else 0)
        entry_out = int(getattr(mt5, "DEAL_ENTRY_OUT", 1) if mt5 else 1)
        entry_inout = int(getattr(mt5, "DEAL_ENTRY_INOUT", 2) if mt5 else 2)
        entry_out_by = int(getattr(mt5, "DEAL_ENTRY_OUT_BY", 3) if mt5 else 3)
        type_buy = int(getattr(mt5, "DEAL_TYPE_BUY", 0) if mt5 else 0)
        type_sell = int(getattr(mt5, "DEAL_TYPE_SELL", 1) if mt5 else 1)

        entry_names = {
            entry_in: "IN",
            entry_out: "OUT",
            entry_inout: "INOUT",
            entry_out_by: "OUT_BY",
        }
        type_names = {type_buy: "BUY", type_sell: "SELL"}

        floor = int(after_deal_id or 0)
        offset = self.server_time_offset_sec()
        start, end = history_window(
            float(since_ts), offset,
            # 成交号仍递增，但冬令时回拨会让新成交落在已保存游标之前。
            # 按成交号增量采集时多覆盖重复的一小时；资金操作查询保持原窗口。
            back_sec=120 + (3600 if floor > 0 else 0),
        )
        rows = mt5.history_deals_get(start, end)
        # None = 读失败（与「确实没有成交」必须区分开），失败直接抛错
        rows = mt5_book_rows(rows, api_name="history_deals_get")

        out: list[dict] = []
        for d in rows:
            deal_id = int(getattr(d, "ticket", 0) or 0)
            if deal_id <= floor:
                continue
            entry = int(getattr(d, "entry", entry_in) or entry_in)
            dtype = int(getattr(d, "type", type_buy) or type_buy)
            profit = float(getattr(d, "profit", 0) or 0)
            swap = float(getattr(d, "swap", 0) or 0)
            commission = float(getattr(d, "commission", 0) or 0)
            out.append({
                "deal_id": deal_id,
                "order_id": int(getattr(d, "order", 0) or 0),
                "position_id": int(getattr(d, "position_id", 0) or 0),
                "symbol": str(getattr(d, "symbol", "") or ""),
                "direction": type_names.get(dtype, "BUY"),
                "deal_type": dtype,
                "entry_type": entry_names.get(entry, "IN"),
                "reason": int(getattr(d, "reason", 0) or 0),
                "volume": float(getattr(d, "volume", 0) or 0),
                "price": float(getattr(d, "price", 0) or 0),
                "profit": profit,
                "swap": swap,
                "commission": commission,
                "net_profit": round(profit + swap + commission, 8),
                "magic": int(getattr(d, "magic", 0) or 0),
                "comment": str(getattr(d, "comment", "") or "")[:128],
                "time": float(getattr(d, "time", 0) or 0),
            })
        # 按成交时间升序返回，服务端按序入库便于推进游标
        out.sort(key=lambda r: (r["time"], r["deal_id"]))
        return out

    def balance_operations_since(self, since_ts: float) -> list[dict]:
        """取 (since_ts, ∞) 内的**资金操作**成交（出入金 / 赠送 / 扣费 / 授信）。

        用来判定「余额为什么变了」。余额变只有两种来源：
        - 资金操作：客户出入金 → 本金变了，止损要跟着重算
        - 交易平仓：已实现盈亏结算 → 本金没变，止损不该动

        只靠余额数字分不出来（两者都让 balance 变），必须看成交的 `deal_type`。

        **读失败必须抛错**，与 `history_deals_since` 同口径：调用方要靠异常
        区分「没有新出入金」与「读不到」，把读失败当成「没有」会永远漏掉这次
        余额变化，止损就再也不会跟着客户入金调整了。

        返回的每项与 `history_deals_since` 同构（含 `deal_type` 与 `profit`，
        出入金金额记在 `profit` 上）。
        """
        rows = self.history_deals_since(float(since_ts), 0)
        return [r for r in rows if int(r.get("deal_type") or 0) in FUNDING_DEAL_TYPES]

    def realized_profit_by_magic(self, magic: int, since_ts: float | None = None) -> float:
        """汇总某魔术号在时间窗内的已实现盈亏（成交 profit + swap + commission）。

        用于策略任务收口时上报 realized_profit；时间窗默认最近 7 天。
        """
        deals = self._history_deals(since_ts)
        target = int(magic)
        total = 0.0
        for d in deals:
            if int(getattr(d, "magic", 0) or 0) != target:
                continue
            total += float(getattr(d, "profit", 0) or 0)
            total += float(getattr(d, "swap", 0) or 0)
            total += float(getattr(d, "commission", 0) or 0)
        return round(total, 2)

    def realized_profit_by_position(
        self, magic: int, since_ts: float | None = None,
    ) -> dict[int, float]:
        """按持仓票号汇总已实现盈亏（profit + swap + commission）。

        开仓/平仓成交都计入同一 position_id，供收口时回写各关联订单。
        """
        deals = self._history_deals(since_ts)
        target = int(magic)
        out: dict[int, float] = {}
        for d in deals:
            if int(getattr(d, "magic", 0) or 0) != target:
                continue
            pos_id = int(getattr(d, "position_id", 0) or 0)
            if pos_id <= 0:
                continue
            pl = (
                float(getattr(d, "profit", 0) or 0)
                + float(getattr(d, "swap", 0) or 0)
                + float(getattr(d, "commission", 0) or 0)
            )
            out[pos_id] = round(out.get(pos_id, 0.0) + pl, 2)
        return out

    def cancelled_orders_since(
        self, since_ts: float, *, back_sec: int | None = None,
    ) -> list[dict]:
        """取 (since_ts, ∞) 内**被撤销 / 过期**的挂单，标准化字段返回。

        用途：服务端要区分「挂单消失了」到底是**成交**还是**被撤**。
        光看「挂单数减少」无法区分 —— 成交也会让挂单等量减少、持仓 +1，
        而且撤单与成交同时发生时，数量差算不出「撤掉的是哪几张」。
        MT5 的订单历史有明确的状态位（`ORDER_STATE_CANCELED` / `EXPIRED`），
        是无歧义的判据。

        **读失败必须抛错，不能返回空列表** —— 与 `history_deals_since` 同口径：
        调用方要区分「没有撤单」与「读不到」。返回空列表会被上层当成「没人撤单」，
        撤单同步就静默失效了。

        时间窗两端都在**服务器钟面域**（同 `history_deals_since`）：起点用调用方
        给的服务器钟面 epoch，上界按偏移换算。

        `back_sec` 控制起点再往前回溯多少秒（防同一秒多笔漏读）。
        - `None`（默认）：用模块默认的宽窗口（`_CANCELLED_HISTORY_BACK_SEC`），
          适合「冷启动/首次采集」—— 宁可多读也不能漏。
        - `0`：完全按 `since_ts` 取，**不回溯** —— 适合秒级增量采集：
          调用方自己有游标，回溯只会让每次都重读几万条历史订单。

        返回的每项含 ticket / magic / symbol / comment / volume / price_open /
        type / time（time 为服务器钟面域 Unix 秒）。`comment` 是配对撤单的关键：
        分散仓备注是 `R3B{档位号}`、底仓是 `S{task_id}`，跨节点靠它对齐。
        """
        self.ensure()

        # MT5 的 ORDER_STATE_* 常量；包不可用时回退到文档值
        state_canceled = int(getattr(mt5, "ORDER_STATE_CANCELED", 6) if mt5 else 6)
        state_expired = int(getattr(mt5, "ORDER_STATE_EXPIRED", 7) if mt5 else 7)

        offset = self.server_time_offset_sec()
        start, end = history_window(
            float(since_ts), offset,
            back_sec=(_CANCELLED_HISTORY_BACK_SEC if back_sec is None
                      else max(0, int(back_sec))),
        )
        rows = mt5.history_orders_get(start, end)
        # None = 读失败（与「确实没有撤单」必须区分开），失败直接抛错
        rows = mt5_book_rows(rows, api_name="history_orders_get")

        out: list[dict] = []
        for o in rows:
            state = int(getattr(o, "state", 0) or 0)
            if state not in (state_canceled, state_expired):
                continue
            out.append({
                "ticket": int(getattr(o, "ticket", 0) or 0),
                "magic": int(getattr(o, "magic", 0) or 0),
                "symbol": str(getattr(o, "symbol", "") or ""),
                "comment": str(getattr(o, "comment", "") or "")[:128],
                "volume": float(
                    getattr(o, "volume_current", 0) or getattr(o, "volume_initial", 0) or 0
                ),
                "price_open": float(getattr(o, "price_open", 0) or 0),
                "type": int(getattr(o, "type", 0) or 0),
                "state": state,
                "time": float(getattr(o, "time_done", 0) or getattr(o, "time_setup", 0) or 0),
            })
        out.sort(key=lambda r: (r["time"], r["ticket"]))
        return out

    def exit_deals_by_magic(self, magic: int, since_ts: float | None = None) -> list[dict]:
        """某魔术号在时间窗内的出场成交，供收口时区分止损 / 止盈 / 人工等。

        每项含 entry / reason / profit / volume / price / ticket / position_id；只返回出场类 entry。
        position_id 是该成交所属持仓的票号，供按单笔持仓核对离场原因。
        """
        # DEAL_ENTRY_*：包不可用时回退到文档常量
        entry_out = getattr(mt5, "DEAL_ENTRY_OUT", 1) if mt5 else 1
        entry_inout = getattr(mt5, "DEAL_ENTRY_INOUT", 2) if mt5 else 2
        entry_out_by = getattr(mt5, "DEAL_ENTRY_OUT_BY", 3) if mt5 else 3
        out_entries = {int(entry_out), int(entry_inout), int(entry_out_by)}

        deals = self._history_deals(since_ts)
        target = int(magic)
        out: list[dict] = []
        for d in deals:
            if int(getattr(d, "magic", 0) or 0) != target:
                continue
            entry = int(getattr(d, "entry", -1) or -1)
            if entry not in out_entries:
                continue
            out.append({
                "ticket": int(getattr(d, "ticket", 0) or 0),
                "position_id": int(getattr(d, "position_id", 0) or 0),
                "entry": entry,
                "reason": int(getattr(d, "reason", -1) if getattr(d, "reason", None) is not None else -1),
                "volume": float(getattr(d, "volume", 0) or 0),
                "price": float(getattr(d, "price", 0) or 0),
                "profit": float(getattr(d, "profit", 0) or 0),
            })
        return out

    def symbol_point(self, symbol: str) -> float:
        """品种最小价格变动单位；解析不到时返回 0（调用方据此跳过判定）。"""
        self.ensure()
        resolved = self.resolve_symbol(symbol)
        if not resolved:
            return 0.0
        info = mt5.symbol_info(resolved)
        return float(getattr(info, "point", 0.0) or 0.0) if info else 0.0

    def symbol_spec(self, symbol: str) -> dict:
        """品种的报价与手数规格，供以损定量反推手数。

        `tick_value` 的口径是「一手波动一个 tick 的账户货币价值」，配合 `tick_size`
        就能把价格距离折算成金额——这是唯一能跨品种通用的换算口径（外汇、金属、指数、
        加密的合约规格与计价货币各不相同，用 contract_size 自己算需要汇率）。

        **但券商手填的 `trade_tick_value` 不可信**：GTCGlobalSA 的 BTCUSD.C 报 0.001
        （隐含 1 手 = 0.1 BTC），实际合约是 1 手 = 10 BTC（每 $1 波动 $10），
        差 100 倍。MT5 内部算盈亏用的是 `trade_contract_size`，`trade_tick_value`
        只是品种属性里手填的一栏，两者互相独立 —— 券商填错就错，且不会报错。

        所以这里不用手填值，而是用 `order_calc_profit`（终端按自己的合约规格算的
        预估值）**标定** tick_value：拿 1 手、1 个 tick 的价差问终端「这一手赚多少」，
        除以手数就是真实的每手每 tick 价值。`order_calc_profit` 是纯算术，
        **不依赖任何历史成交**，空账户也能算。

        标定失败（终端与券商断连 / 品种休市 / 终端不支持）时退回券商手填值，
        并用 `tick_value_source` 标出来源供调用方告警。

        解析不到品种时返回空字典，调用方据此放弃计算。
        """
        self.ensure()
        resolved = self.resolve_symbol(symbol)
        if not resolved:
            return {}
        info = mt5.symbol_info(resolved)
        if info is None:
            return {}
        tick_size = float(getattr(info, "trade_tick_size", 0.0) or 0.0)
        broker_tick_value = float(getattr(info, "trade_tick_value", 0.0) or 0.0)
        tick_value, source = self._calibrate_tick_value(resolved, tick_size, broker_tick_value)
        if source == "broker" and broker_tick_value > 0:
            logger.warning(
                "symbol %s: tick_value 标定失败，退回券商手填值 %s（可能与真实合约不符）",
                resolved, broker_tick_value,
            )
        currency_profit = str(
            getattr(info, "currency_profit", "") or getattr(info, "currency", "") or ""
        ).strip().upper()
        account_currency = ""
        try:
            ai = mt5.account_info() if mt5 is not None else None
            account_currency = str(getattr(ai, "currency", "") or "").strip().upper()
        except Exception:  # noqa: BLE001
            account_currency = ""
        spec = {
            "symbol": resolved,
            "point": float(getattr(info, "point", 0.0) or 0.0),
            "digits": int(getattr(info, "digits", 5) or 5),
            "tick_size": tick_size,
            "tick_value": tick_value,
            # 标定来源：calibrated = order_calc_profit 实测；broker = 券商手填（不可信）
            "tick_value_source": source,
            # 合约乘数（每手对应的标的数量）。仅用于交叉校验与展示，
            # 不参与金额换算——它跨品种的计价货币不统一。
            "contract_size": float(getattr(info, "trade_contract_size", 0.0) or 0.0),
            "volume_min": float(getattr(info, "volume_min", 0.0) or 0.0),
            "volume_step": float(getattr(info, "volume_step", 0.0) or 0.0),
            "volume_max": float(getattr(info, "volume_max", 0.0) or 0.0),
            # 挂单价与止损价距现价的最小点数，0 = 券商不限制
            "stops_level": int(getattr(info, "trade_stops_level", 0) or 0),
            # 标的盈利货币与账户货币：一致时才能跳过汇率直接做交叉校验与名义价值换算
            "currency_profit": currency_profit,
            "symbol_currency": currency_profit,
            "account_currency": account_currency,
        }
        # 交叉校验：contract_size 与 tick_value 互推的「1 手标的数」应当一致。
        # 标定成功时两者必然一致；这里主要盯的是**退回券商手填值**的情况。
        check = contract_spec.cross_check_spec(spec)
        spec["cross_check_ok"] = bool(check.get("ok"))
        if not check.get("ok"):
            spec["cross_check_reason"] = str(check.get("reason") or "")
            logger.warning(
                "symbol %s 合约规格交叉校验不通过（tick_value 来源 %s）：%s",
                resolved, source, check.get("reason"),
            )
        return spec

    def _probe_profit(self, resolved: str, volume: float,
                      base: float, delta: float) -> Optional[float]:
        """调 order_calc_profit 计算给定手数与价差的预估盈利；失败返回 None。"""
        try:
            profit = mt5.order_calc_profit(
                mt5.ORDER_TYPE_BUY, resolved, volume, base, base + delta,
            )
        except Exception:  # noqa: BLE001
            logger.debug("order_calc_profit failed for %s (vol=%s)", resolved, volume, exc_info=True)
            return None
        if profit is None:
            logger.debug(
                "order_calc_profit returned None for %s (vol=%s), error=%s",
                resolved, volume, mt5.last_error(),
            )
            return None
        try:
            value = float(profit)
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) and value >= 0 else None

    def _calibrate_tick_value(self, resolved: str, tick_size: float,
                              broker_tick_value: float) -> tuple[float, str]:
        """用 order_calc_profit 标定「每手每 tick 的账户货币价值」。

        做法：优先用放大手数（1000 → 100 → 10 → 1）+ 1 个 tick 问终端这一笔赚多少，
        除以探测手数即得每手每 tick 的价值。放大手数可消除 MT5 按账户货币 2 位小数
        取整造成的 0.00 失败或大比例截断误差（且避免间接标价品种大价差时的汇率漂移）。
        若放大手数下 1 tick 金额仍小于 10.0，再以 100 ticks 复测消除取整误差。

        返回 (tick_value, source)；标定不可用时返回券商手填值与 "broker"。
        """
        if tick_size <= 0 or mt5 is None:
            return broker_tick_value, "broker"
        tick = mt5.symbol_info_tick(resolved)
        if tick is None:
            return broker_tick_value, "broker"
        base = float(getattr(tick, "ask", 0.0) or 0.0) or float(getattr(tick, "bid", 0.0) or 0.0)
        if base <= 0:
            return broker_tick_value, "broker"

        chosen_vol = 0.0
        chosen_profit = 0.0
        for probe_vol in (1000.0, 100.0, 10.0, 1.0):
            val = self._probe_profit(resolved, probe_vol, base, tick_size)
            if val is None:
                continue
            chosen_vol = probe_vol
            chosen_profit = val
            if val >= 10.0:
                return val / probe_vol, "calibrated"
            break

        if chosen_vol <= 0:
            return broker_tick_value, "broker"

        wide_ticks = 100.0
        wide = self._probe_profit(resolved, chosen_vol, base, tick_size * wide_ticks)
        if wide is not None and wide > 0:
            return wide / (chosen_vol * wide_ticks), "calibrated"
        if chosen_profit > 0:
            return chosen_profit / chosen_vol, "calibrated"
        return broker_tick_value, "broker"

    def modify_position_sl(self, ticket: int, sl: float,
                           tp: Optional[float] = None) -> dict:
        """改单：只动止损止盈，不动手数（TRADE_ACTION_SLTP）。

        tp 传 None 表示沿用持仓上的现值；MT5 的 SLTP 请求会用请求里的值整体覆盖，
        所以必须把当前止盈一起带上，否则会把已设的止盈抹掉。
        """
        self.ensure()
        target = int(ticket)
        pos = next((p for p in self.positions() if int(p.get("ticket") or 0) == target), None)
        if pos is None:
            return {"success": False, "ticket": target, "error": f"position not found: {target}"}
        resolved = pos["symbol"]
        take_profit = float(tp) if tp is not None else float(pos.get("tp") or 0.0)
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": resolved,
            "position": target,
            "sl": float(sl),
            "tp": take_profit,
            "magic": int(pos.get("magic") or self.magic),
        }
        result = mt5.order_send(request)
        if result is None:
            return {"success": False, "ticket": target, "error": str(mt5.last_error())}
        if result.retcode in (RET_DONE, RET_DONE_PARTIAL):
            return {
                "success": True,
                "ticket": target,
                "symbol": pos["symbol"],
                "sl": float(sl),
                "tp": take_profit,
                "retcode": result.retcode,
            }
        return {
            "success": False,
            "ticket": target,
            "symbol": pos["symbol"],
            "retcode": result.retcode,
            "error": result.comment,
        }

    def modify_sl_by_magic(self, magic: int, sl: float) -> dict:
        """把某魔术号下全部持仓的止损改到同一价位（保本触发用）。"""
        results = [
            self.modify_position_sl(int(p["ticket"]), sl)
            for p in self.positions_by_magic(magic)
        ]
        ok = all(r.get("success") for r in results) if results else False
        return {
            "success": ok,
            "magic": int(magic),
            "sl": float(sl),
            "modified": sum(1 for r in results if r.get("success")),
            "results": results,
        }

    def calc_margin(self, symbol: str, action: str, volume: float) -> Optional[float]:
        """算这一笔开仓需要的保证金（账户货币）；算不出来返回 None。

        与 `order_calc_profit` 一样是终端的纯算术（按当前账户与合约规格），
        **不依赖历史成交**。

        「止损亏损」与「保证金」是两条独立的约束线：以损定量算手数时约束的是前者，
        但仓位能否开出来取决于后者。加密货币合约的乘数很大（如 BTCUSD.C 1 手
        = 10 BTC），按风险反推出的手数所需保证金可能远超账户余额——这时直接拒单，
        比让券商回一堆 `No money` 再被强平要好得多。

        算不出来时返回 None：调用方据此**放行**（不因读不到保证金就拒绝开仓，
        那是另一类不可用，语义不同于「保证金不够」）。
        """
        if mt5 is None:
            return None
        try:
            self.ensure()
        except Exception:  # noqa: BLE001
            return None
        try:
            resolved = self.resolve_symbol(symbol)
        except Exception:  # noqa: BLE001
            return None
        if not resolved:
            return None
        try:
            volume = float(volume)
        except (TypeError, ValueError):
            return None
        if volume <= 0:
            return None
        tick = mt5.symbol_info_tick(resolved)
        if tick is None:
            return None
        is_buy = str(action or "").strip().upper() != "SELL"
        price = float(getattr(tick, "ask", 0.0) or 0.0) if is_buy else \
            float(getattr(tick, "bid", 0.0) or 0.0)
        if price <= 0:
            return None
        order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
        try:
            margin = mt5.order_calc_margin(order_type, resolved, volume, price)
        except Exception:  # noqa: BLE001
            logger.debug("order_calc_margin failed for %s", resolved, exc_info=True)
            return None
        if margin is None:
            logger.debug(
                "order_calc_margin returned None for %s, error=%s",
                resolved, mt5.last_error(),
            )
            return None
        try:
            value = float(margin)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value) or value < 0:
            return None
        return value

    def closed_bars(self, symbol: str, timeframe: str, count: int) -> list[dict]:
        """取最近 count 根**已收盘** K 线，按时间升序返回。

        从 index 1 起取，跳过 index 0 的当前未收盘 K 线——ATR / 波幅这类统计要的
        是稳定值，掺进走势未定的当前 K 线会让阈值在同一根 K 线内来回跳。
        取不到时返回空列表，由调用方决定跳过判定。
        """
        self.ensure()
        tf = TIMEFRAMES.get(str(timeframe or "").strip().upper())
        if tf is None or count <= 0:
            return []
        resolved = self.resolve_symbol(symbol)
        if not resolved:
            return []
        rates = mt5.copy_rates_from_pos(resolved, tf, 1, int(count))
        if rates is None or len(rates) == 0:
            logger.debug("no bars for %s %s: %s", resolved, timeframe, mt5.last_error())
            return []
        return [
            {
                "time": float(r["time"]),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
            }
            for r in rates
        ]

    def recent_bars(self, symbol: str, timeframe: str, count: int) -> list[dict]:
        """取最近 count 根 K 线（**含**当前未收盘那根），按时间升序返回。

        与 closed_bars 的区别只在起点：这里从 index 0 起取，第一根就是当前正在
        走的那根 K 线，后面才是已收盘的。一次读取就能同时拿到「实时根」与
        「已收盘窗口」，两者天然一致 —— 波幅自适应必须这样读，否则 K 线收盘的
        瞬间实时值归零而基线还停留在旧缓存，有效波幅会塌陷、限价单被猛地拉回。

        取不到时返回空列表，由调用方决定跳过判定。
        """
        self.ensure()
        tf = TIMEFRAMES.get(str(timeframe or "").strip().upper())
        if tf is None or count <= 0:
            return []
        resolved = self.resolve_symbol(symbol)
        if not resolved:
            return []
        rates = mt5.copy_rates_from_pos(resolved, tf, 0, int(count))
        if rates is None or len(rates) == 0:
            logger.debug("no recent bars for %s %s: %s", resolved, timeframe, mt5.last_error())
            return []
        return [
            {
                "time": float(r["time"]),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
            }
            for r in rates
        ]

    def current_bar(self, symbol: str, timeframe: str) -> dict:
        """取当前**未收盘**的那根 K 线（index 0）；取不到返回空 dict。"""
        bars = self.recent_bars(symbol, timeframe, 1)
        return bars[0] if bars else {}

    def close_symbol(self, symbol: str) -> dict:
        """平掉某品种的所有持仓并撤掉其挂单（兼容券商后缀与别名组）。

        别名组里的代码视为同一标的：带单发 BTCUSD、本节点实际持仓 BTCUST 时，
        按品种平仓会一起平掉该组在本节点的持仓与挂单，避免开在一处、平在另一处。
        """
        base = symbol.upper().replace("/", "")
        canonical = self._symbol_aliases.canonical(symbol)
        bound = self._symbol_bindings.get(canonical)

        def _match(name: str) -> bool:
            if self._symbol_aliases.same_symbol(name, symbol):
                return True
            if bound and str(name or "").strip().upper() == bound.upper():
                return True
            name = name.upper()
            return name.startswith(base) or base.startswith(name)

        cancels = self._cancel_many(
            [o for o in self.pending_orders() if _match(str(o.get("symbol") or ""))]
        )
        snapshot = [p for p in self.positions() if _match(str(p.get("symbol") or ""))]
        hedge = self._close_hedges_burst(snapshot)
        closed_tickets = {int(r["ticket"]) for r in hedge if r.get("success")}
        leftover_src = self.positions() if hedge else snapshot
        leftover = [
            p for p in leftover_src
            if _match(str(p.get("symbol") or "")) and int(p["ticket"]) not in closed_tickets
        ]
        results = hedge + self._close_many(leftover)
        ok = all(r.get("success") for r in results + cancels) if results or cancels else True
        return {
            "success": ok,
            "symbol": symbol.upper(),
            "action": "CLOSE",
            "closed": _closed_count(results),
            "cancelled": _cancelled_count(cancels),
            "results": results,
            "cancel_results": cancels,
        }

    def close_positions(self, positions: list[dict]) -> dict:
        """平掉给定持仓列表。"""
        results = self._close_many(positions or [])
        ok = all(r.get("success") for r in results) if results else True
        symbol = None
        if results:
            syms = {str(r.get("symbol") or "") for r in results if r.get("symbol")}
            if len(syms) == 1:
                symbol = next(iter(syms))
        return {
            "success": ok,
            "symbol": symbol,
            "action": "CLOSE",
            "closed": _closed_count(results),
            "results": results,
        }

    def close_all(self) -> dict:
        """平掉账户全部持仓并撤掉全部挂单。

        爆发式连发 + 对冲对敲，尽量让终端在同一波请求里收完仓。
        这是账户级风控清仓的落点，留着挂单等于清完仓又埋了一颗重新开仓的雷。
        """
        cancels = self._cancel_many(self.pending_orders())
        snapshot = self.positions()
        hedge = self._close_hedges_burst(snapshot)
        closed_tickets = {int(r["ticket"]) for r in hedge if r.get("success")}
        leftover_src = self.positions() if hedge else snapshot
        leftover = [p for p in leftover_src if int(p["ticket"]) not in closed_tickets]
        results = hedge + self._close_many(leftover)
        ok = all(r.get("success") for r in results + cancels) if results or cancels else True
        symbol = results[0]["symbol"] if len(results) == 1 else None
        return {
            "success": ok,
            "symbol": symbol,
            "action": "CLOSE",
            "closed": _closed_count(results),
            "cancelled": _cancelled_count(cancels),
            "results": results,
            "cancel_results": cancels,
        }
