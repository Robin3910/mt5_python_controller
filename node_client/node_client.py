"""MT5 节点客户端：WebSocket 连接 / 鉴权 / 心跳 / 账户上报 / 执行命令。

运行：python node_client.py
配置见 .env（参考 .env.example）。请将本程序放在 MT5 安装目录；
若终端已登录则自动复用账号，否则启动时输入账号/密码/服务器。
设置 MT5_MOCK=true 可在无终端时用模拟器联调。

设计要点：
- MetaTrader5 的调用是阻塞式且非线程安全的，统一丢到专用单线程执行器排队，
  既不阻塞事件循环，也保证同一时刻只有一路在操作终端；
- 断线自动重连（指数退避）；
- 三个并发任务：账户上报 / 心跳 / 接收命令，任一结束即重建连接；
- 策略托管任务由 MarketHub 统一采样并派发事件驱动（见 market_hub.py），
  采样协程与连接无关、常驻整个进程生命周期；
- 启动时绑定的 MT5 登录号与终端实时 account_info.login 不一致时主动停交易并断线。
"""
import asyncio
import json
import logging
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import websockets

import account_risk
import config
from config import clamp_account_report_interval, get_settings
from console_io import configure_console
from deal_cursor import DealCursor, MIN_SERVER_OFFSET_SEC
import latency_marks
from local_status import LocalStatusServer, StatusPortBusy, bind_status_socket
from market_hub import MarketHub
from mt5_prompt import prompt_mt5_credentials, require_dashboard_account
from strategy_runner import StrategyRunner
from version import get_version

settings = get_settings()
configure_console()
logging.basicConfig(
    level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger("node")

# 链路监视采样间隔（秒）。1 秒 × 3 次确认 ≈ 3 秒内判出断联。
LINK_MONITOR_INTERVAL = 1.0

# 撤单增量采集的重叠窗口（秒）：从游标往前多看这么多秒，
# 防止「同一秒内多笔撤单」被漏掉。窗口小 = 读取轻 = 延迟低。
_CANCELLED_CURSOR_OVERLAP_SEC = 30.0

# 仅用于面板识别本仓库固定开发入口；生产 exe 以构建期能力清单及文件哈希为准。
ACCOUNT_BINDING_SUPPORTED = True


class LoginMismatchError(RuntimeError):
    """终端当前登录号与启动时绑定账号不符。"""


# 单次行情探针最多回传的 K 线根数：护住回包体积与终端查询开销（服务端同样有上限）
MAX_PROBE_BARS = 1000
# 高周期历史下载容易卡住 MetaTrader5 C 扩展（持 GIL），心跳发不出就会被服务端判离线。
# 与后端 trend_indicators.TIMEFRAME_BAR_CAPS 对齐，节点侧再挡一道。
PROBE_BAR_CAPS: dict[str, int] = {
    "M1": 1000, "M5": 1000, "M15": 1000, "M30": 1000,
    "H1": 800, "H4": 500, "D1": 400, "W1": 150, "MN": 80,
}


def probe_bar_limit(timeframe: str, count: object) -> int:
    """把探针根数夹到该周期的安全上限内。"""
    tf = str(timeframe or "").strip().upper()
    try:
        n = int(count or 0)
    except (TypeError, ValueError):
        n = 0
    cap = PROBE_BAR_CAPS.get(tf, MAX_PROBE_BARS)
    return max(1, min(n, cap, MAX_PROBE_BARS))


def _float(value: object) -> float | None:
    """宽松地转 float；转不了返回 None（不抛错）。"""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def make_client(
    mt5_login: int,
    mt5_password: str,
    mt5_server: str,
    mt5_path: str,
    *,
    reuse_terminal_session: bool = False,
):
    """按配置选择真实 MT5 客户端或模拟客户端。"""
    if settings.mt5_mock:
        from mock_mt5 import MockMT5Client

        return MockMT5Client(
            mt5_login, mt5_password, mt5_server,
            mt5_path, settings.default_slippage, settings.default_magic,
        )
    from mt5_client import MT5Client

    return MT5Client(
        mt5_login, mt5_password, mt5_server,
        mt5_path, settings.default_slippage, settings.default_magic,
        reuse_terminal_session=reuse_terminal_session,
    )


class NodeClient:
    def __init__(
        self,
        *,
        mt5_login: int = 90000001,
        mt5_password: str = "",
        mt5_server: str = "MockServer",
        mt5_path: str = "",
        reuse_terminal_session: bool = False,
    ) -> None:
        self.expected_mt5_login = int(mt5_login)
        self.dashboard_expected_mt5_login = settings.dashboard_expected_mt5_login
        require_dashboard_account({"login": self.expected_mt5_login}, self.dashboard_expected_mt5_login)
        self.mt5 = make_client(
            mt5_login, mt5_password, mt5_server, mt5_path,
            reuse_terminal_session=(reuse_terminal_session or self.dashboard_expected_mt5_login is not None),
        )
        self.loop: asyncio.AbstractEventLoop | None = None
        # MT5 的 Python API 非线程安全：所有阻塞调用固定在这一个线程里排队，
        # 否则风控清仓与策略收口会并发对同一批持仓发单，后到的那笔必被拒
        self._mt5_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mt5")
        self._stop = False
        self.started_at = time.time()
        self.node_id: str | None = None
        self.ws_connected = False
        self.ws_state = "starting"  # starting|connecting|authenticated|reconnecting|stopping
        self._current_ws = None
        self._status_server: LocalStatusServer | None = None
        # 中控台全局 filters 品种（auth_ok / watch_symbols 下发），与本地 WATCH_SYMBOLS 合并取价
        self.hub_symbols: set[str] = set()
        # 账户级风控配置（auth_ok / risk_config 下发），节点本地监控执行
        self.risk: dict = account_risk.default_risk()
        # 触发后短暂冷却，避免循环模式下同一波行情连续清仓
        self._risk_cooldown_until: float = 0.0
        # 浮盈亏保护状态机：item_id -> 是否已进入保护
        self._protect_armed: dict[str, bool] = {}
        # 策略托管任务：task_id -> StrategyRunner，断线时取消、重连后由服务端下发恢复
        self.runners: dict[int, StrategyRunner] = {}
        # 已上报过的「被撤销挂单」：(ticket, magic)。MT5 订单历史里同一条撤单
        # 会在每次快照采集时重复读到，靠这个集合去重，避免服务端重复同步。
        self._cancelled_seen: set[tuple[int, int]] = set()
        # 撤单采集游标（服务器钟面域 Unix 秒）：上次读到的最新撤单时间。
        # 秒级轮询路径用它做增量起点 —— 不回溯整个历史，避免每次采集都变重活。
        # None = 还没建立游标（首次采集走宽窗口）。
        self._cancelled_cursor: float | None = None
        self._cancelled_cursor_offset: int | None = None
        # 上一份完整快照里的报价：fast 补报不读 quotes，用它顶上，
        # 免得服务端把后台面板上的报价清空。
        self._last_quotes: dict = {}
        self._last_prices: dict = {}
        # 策略监控的事件源：全节点共用一个采样器，MT5 调用次数与任务数无关
        self.hub: MarketHub | None = None
        # 算法交易按钮的最近一次读数。None 表示还没读到，面板不据此标红。
        self._algo_trading_allowed: bool | None = None
        self._algo_refresh_pending = False
        # 终端看门狗状态（给本机状态口看）：
        # _terminal_ok 绑定有效；_terminal_reconnecting 正在重新附着；
        # _terminal_waiting 终端没在跑，等用户自己把 MT5 开回来。
        self._terminal_ok = False
        self._terminal_reconnecting = False
        self._terminal_waiting = False

    def _schedule_algo_refresh(self) -> None:
        """在 MT5 专用线程上刷新算法交易开关，不阻塞状态口。"""
        loop = self.loop
        if loop is None or not loop.is_running() or self._algo_refresh_pending:
            return
        self._algo_refresh_pending = True
        future = loop.run_in_executor(self._mt5_executor, self.mt5.algo_trading_allowed)

        def _done(done) -> None:
            self._algo_refresh_pending = False
            try:
                value = done.result()
            except Exception:  # noqa: BLE001
                return
            if value is None or isinstance(value, bool):
                self._algo_trading_allowed = value

        future.add_done_callback(_done)

    def status_snapshot(self) -> dict:
        """本机 /health|/status 用的只读快照。"""
        self._schedule_algo_refresh()
        return {
            "ok": True,
            "process": "alive",
            "pid": os.getpid(),
            "version": get_version(),
            "ws_state": self.ws_state,
            "ws_connected": self.ws_connected,
            "uptime_s": round(time.time() - self.started_at, 1),
            "node_id": self.node_id,
            "mt5_login": self.expected_mt5_login,
            # 券商服务器名（如 trademaxglobal）：面板用它显示节点卡上的服务器位。
            "mt5_server": self._mt5_server_name(),
            "algo_trading_allowed": self._algo_trading_allowed,
            # 终端看门狗状态：attached=绑定有效；reconnecting=正在重新附着；
            # waiting_terminal=终端没在跑，等用户自己把 MT5 开回来。
            "mt5_terminal": self._terminal_state(),
            "runners": [r.status_dict() for r in self.runners.values()],
        }

    def _mt5_server_name(self) -> str:
        """当前连着的 MT5 券商服务器名；取不到时返回空串。"""
        server = getattr(self.mt5, "server", "")
        return server.strip() if isinstance(server, str) else ""

    def _terminal_state(self) -> str:
        """终端看门狗的状态（给本机状态口看）。"""
        if self._terminal_reconnecting:
            return "reconnecting"
        if self._terminal_waiting:
            return "waiting_terminal"
        return "attached" if self._terminal_ok else "unknown"

    def request_shutdown(self) -> None:
        """面板 POST /stop：置停止标志并关闭当前 WS，使主循环退出。"""
        self.ws_state = "stopping"
        self._stop = True
        ws = self._current_ws
        if ws is not None and self.loop is not None:
            self.loop.create_task(ws.close())

    async def run(self, status_sock: socket.socket | None = None) -> None:
        """主入口：先占住本机状态口，再连 MT5，然后进入自动重连循环。

        status_sock 由 main() 在读取 MT5 账号之前绑定。绑定失败的进程不会进入这里。
        """
        self.loop = asyncio.get_running_loop()
        try:
            self._status_server = LocalStatusServer(
                host=settings.local_status_host,
                port=settings.local_status_port,
                status_provider=self.status_snapshot,
                on_stop=self.request_shutdown,
            )
            await self._status_server.start(status_sock)
            await self._connect_mt5()
            self._ensure_hub()
            # 终端看门狗与 WS 连接无关：MT5 被关掉再打开时，
            # 不管 WS 断没断，节点都要能自己重新附着到终端上。
            watchdog = (
                asyncio.create_task(self._terminal_watchdog())
                if settings.terminal_watch_enabled else None
            )
            try:
                await self._connect_loop()
            finally:
                if watchdog is not None:
                    watchdog.cancel()
        finally:
            if self._status_server is not None:
                await self._status_server.close()
                self._status_server = None
            if self.hub is not None:
                await self.hub.close()
                self.hub = None
            # 不等在途调用：退出路径上别把事件循环卡在 MT5 的阻塞请求里
            self._mt5_executor.shutdown(wait=False)

    async def _connect_loop(self) -> None:
        backoff = settings.reconnect_min
        while not self._stop:
            self.ws_state = "connecting" if self.ws_state != "reconnecting" else "reconnecting"
            try:
                async with websockets.connect(
                    settings.manager_ws_url, ping_interval=20, ping_timeout=20, max_queue=128
                ) as ws:
                    self._current_ws = ws
                    if not await self._authenticate(ws):
                        # 鉴权/登录被拒绝：退避后重试（如重复登录，待对端下线后可接入）
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, settings.reconnect_max)
                        continue
                    backoff = settings.reconnect_min  # 鉴权成功，重置退避
                    self.ws_state = "authenticated"
                    await self._serve(ws)
            except LoginMismatchError as e:
                logger.error("%s", e)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, settings.reconnect_max)
            except Exception as e:  # noqa: BLE001
                logger.warning("ws connection error: %s", e)
            finally:
                self._current_ws = None
                self.ws_connected = False
            if self._stop:
                break
            self.ws_state = "reconnecting"
            # 断线后指数退避重连
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, settings.reconnect_max)

    def _ensure_hub(self) -> MarketHub:
        """取（必要时创建）策略监控事件源；采样协程幂等启动。"""
        if self.hub is None:
            self.hub = MarketHub(
                self.mt5, self._exec,
                interval=settings.strategy_sample_interval,
                idle_interval=settings.strategy_idle_interval,
                empty_confirm=settings.strategy_empty_confirm,
            )
        self.hub.start()
        return self.hub

    # ---------------------- MT5 辅助 ----------------------
    async def _exec(self, fn, *args, **kwargs):
        """把阻塞式 MT5 调用放到专用单线程执行：不阻塞事件循环，且彼此串行。"""
        return await self.loop.run_in_executor(
            self._mt5_executor, lambda: fn(*args, **kwargs),
        )

    async def _connect_mt5(self) -> None:
        try:
            ok = await self._exec(self.mt5.connect)
            if not ok:
                if self.dashboard_expected_mt5_login is not None:
                    raise RuntimeError("面板启动失败：无法复用已授权 MT5 终端会话")
                logger.error("MT5 connect failed (will keep reporting empty until available)")
            if self.dashboard_expected_mt5_login is not None:
                # 再读一次，挡住 peek 与正式 attach 之间发生的终端换号或退出登录。
                require_dashboard_account(
                    await self._exec(self.mt5.account_info), self.dashboard_expected_mt5_login,
                )
            self._algo_trading_allowed = await self._exec(self.mt5.algo_trading_allowed)
        except Exception as e:  # noqa: BLE001
            logger.error("MT5 connect error: %s", e)
            if self.dashboard_expected_mt5_login is not None:
                raise

    def _check_login(self, acct: dict) -> None:
        """终端实时登录号须与启动绑定账号一致；缺失则跳过（避免暂空误杀）。"""
        raw = (acct or {}).get("login")
        if raw is None or raw == "":
            return
        try:
            got = int(raw)
        except (TypeError, ValueError):
            return
        if got <= 0:
            return
        if got != self.expected_mt5_login:
            raise LoginMismatchError(
                f"MT5 登录号不符：终端当前={got}，启动绑定={self.expected_mt5_login}；"
                "请切回正确账号或重启节点客户端"
            )

    def apply_hub_symbols(self, symbols) -> None:
        """接收中控台下发的观察品种列表。"""
        self.hub_symbols = {
            str(s).strip().upper() for s in (symbols or []) if str(s).strip()
        }
        logger.info("hub watch symbols (%d): %s", len(self.hub_symbols), sorted(self.hub_symbols))

    def apply_symbol_groups(self, groups) -> None:
        """接收中控台下发的跨券商品种别名组。"""
        applier = getattr(self.mt5, "apply_symbol_groups", None)
        if not callable(applier):
            return
        if groups is None:
            return
        if not isinstance(groups, dict):
            groups = {"groups": groups}
        applier(groups)

    def apply_symbol_bindings(self, bindings) -> None:
        """接收获批的粘性绑定（规范代码 -> 本券商实际代码）。"""
        applier = getattr(self.mt5, "apply_symbol_bindings", None)
        if callable(applier):
            applier(bindings)

    def apply_risk_config(self, risk) -> None:
        """接收账户级风控配置（登录 auth_ok 或保存后 risk_config）。"""
        previous = self.risk
        self.risk = account_risk.normalize_risk(risk if isinstance(risk, dict) else None)
        # 保护进度只在条目消失、被关闭或保护方向反转时清除。重连会重新收到一次
        # 配置，整体清零会让已进入保护的品种前功尽弃。
        self._protect_armed = account_risk.prune_armed_map(
            self.risk, self._protect_armed, previous=previous,
        )
        spo = len((self.risk.get(account_risk.RULE_SYMBOL_PL_ORDERS) or {}).get("items") or [])
        spp = len((self.risk.get(account_risk.RULE_SYMBOL_PL_PROTECT) or {}).get("items") or [])
        lpt = self.risk.get(account_risk.RULE_LOT_PL_TIERS) or {}
        logger.info(
            "hub risk config: spo=%d spp=%d lot_tiers enabled=%s batches=%s",
            spo, spp, lpt.get("enabled"), lpt.get("batch_count"),
        )

    def effective_watchlist(self, positions: list | None = None) -> list[str]:
        """本地 WATCH_SYMBOLS ∪ 中控台品种 ∪ 当前持仓品种。"""
        out: set[str] = {s.strip().upper() for s in settings.watchlist if s.strip()}
        out |= self.hub_symbols
        for p in positions or []:
            sym = str((p or {}).get("symbol") or "").strip().upper()
            if sym:
                out.add(sym)
        return sorted(out)

    async def _snapshot(self, *, fast: bool = False) -> dict | None:
        """采集一次账户快照（账户信息 + 持仓 + 挂单 + 观察列表报价）。

        挂单必须一起上报：服务端拿快照做兜底对账，只看持仓的话，限价开仓的任务在
        挂单成交前会被判成「已无持仓」而提前收口。

        持仓或挂单读失败返回 None，调用方不得把空仓上报——否则服务端会把「没读到」
        当成「已平完」自动收口。报价/账户信息失败仍可带着账本上报。

        `fast=True` 用于**秒级补报**（挂单变化时立刻重报）：
        - 撤单采集走增量游标，不回溯整个订单历史（省掉最贵的那次读取）；
        - 跳过报价读取（观察列表报价只是后台展示用，与撤单同步无关，
          而且它往往是快照里最慢的一次 MT5 调用）。
        账户信息照读（余额/净值必须保持正确，后台面板直接看它）。
        """
        try:
            positions = await self._exec(self.mt5.positions)
            orders = await self._pending_orders()
        except Exception as e:  # noqa: BLE001
            logger.warning("snapshot books unreadable, skip report: %s", e)
            return None
        if positions is None or orders is None:
            logger.warning("snapshot books returned None, skip report")
            return None
        positions = list(positions)
        orders = list(orders)
        if not positions and not await self._books_trustworthy():
            # 断联时的假空仓：终端没有在线账户，positions_get 会**成功**返回
            # 空集合。这时上报空账本，服务端会把它当成「已平光」而自动收口
            # 任务 —— 盘上还活着的仓位就没人管了。
            # 按降级快照处理（books_ok=False）：保留上次快照、跳过对账。
            #
            # 只在持仓为空时判：持仓非空本身就是「账户在线」的证据
            # （没有在线账户不可能有持仓），这时账本可信，照常上报。
            logger.warning("snapshot books empty but link untrusted, report degraded")
            return None
        quotes: dict = {}
        prices: dict = {}
        if not fast:
            # fast 模式跳过报价：观察列表报价只服务后台展示，与撤单同步无关，
            # 但它是快照里最慢的一次 MT5 调用 —— 秒级补报时不能让它拖后腿。
            try:
                quotes = await self._exec(
                    self.mt5.quotes, self.effective_watchlist(positions),
                ) or {}
                prices = {sym: q["mid"] for sym, q in quotes.items()}
            except Exception as e:  # noqa: BLE001
                logger.debug("snapshot quotes failed: %s", e)
        else:
            # fast 模式没有新报价 -> 沿用上一份，避免服务端把报价清空
            quotes = dict(self._last_quotes)
            prices = dict(self._last_prices)
        offset = None
        probe = getattr(self.mt5, "server_time_offset_sec", None)
        if callable(probe):
            try:
                offset = await self._exec(probe)
            except Exception:  # noqa: BLE001
                logger.debug("server_time_offset_sec failed", exc_info=True)
        account: dict = {}
        try:
            account = await self._exec(self.mt5.account_info) or {}
        except Exception as e:  # noqa: BLE001
            logger.debug("snapshot account_info failed: %s", e)
        # 被撤销的挂单：服务端据此区分「成交」与「撤单」，同步部分撤单到跟单节点。
        # 读历史失败不能让整个快照失败 —— 账户快照漏一次会导致服务端对账误收口，
        # 比撤单同步延迟一次严重得多。失败时上报空列表，下一轮再试。
        # fast（秒级补报）走增量游标：只读游标之后的一小段，不回溯整个历史。
        cancelled_orders = await self._new_cancelled_orders(incremental=fast, offset=offset)
        if not fast:
            self._last_quotes = dict(quotes)
            self._last_prices = dict(prices)
        return {
            "account": account,
            "positions": positions,
            "orders": orders,
            "cancelled_orders": cancelled_orders,
            "quotes": quotes,
            "prices": prices,
            "server_time_offset": offset,
            "books_ok": True,
            "mt5_link": self._link_state(),
            "mt5_link_at": time.time(),
            **(await self._symbol_report_fields(fast=fast)),
        }

    async def _new_cancelled_orders(self, *, incremental: bool = False, offset: int | None = None) -> list[dict]:
        """采集本轮新出现的「被撤销挂单」，过滤掉已上报过的。

        读历史失败返回空列表（不抛错）：账户快照比撤单事件更重要，不能因为
        读不到订单历史就把整份快照丢掉。

        `incremental=True` 走**增量游标**：起点用上次成功读到的时间点，
        只回溯很小的重叠窗口（防同一秒多笔漏读）。这是秒级轮询路径必须用的
        模式 —— 每次都回看 5 小时历史会让每次采集都变成重活，
        「主节点一撤、跟单马上撤」就卡在采集耗时上了。
        """
        reader = getattr(self.mt5, "cancelled_orders_since", None)
        if reader is None:
            return []
        now = time.time()
        cursor = self._cancelled_cursor
        if cursor is not None and offset is not None and self._cancelled_cursor_offset is not None:
            cursor += min(0, offset - self._cancelled_cursor_offset)
        if incremental and cursor is not None:
            # 增量：从游标往前一点点（重叠窗口防同秒漏读），不回溯整个历史
            since = cursor - _CANCELLED_CURSOR_OVERLAP_SEC
            back_sec = 0
        else:
            # 冷启动 / 常规快照：宽窗口，宁可多读也不能漏
            since = now + (MIN_SERVER_OFFSET_SEC if offset is None else offset) - 300
            back_sec = None
        try:
            rows = await self._exec(reader, since, back_sec=back_sec)
        except TypeError:
            # 老客户端 / mock 没有 back_sec 关键字：退回旧调用方式
            try:
                rows = await self._exec(reader, since)
            except Exception as e:  # noqa: BLE001
                logger.debug("cancelled orders history unreadable: %s", e)
                return []
        except Exception as e:  # noqa: BLE001
            logger.debug("cancelled orders history unreadable: %s", e)
            return []
        fresh: list[dict] = []
        # 完整快照与快速快照可能交错完成，同一时区沿用最新已提交的游标。
        latest = self._cancelled_cursor if self._cancelled_cursor_offset == offset else cursor
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            key = (int(row.get("ticket") or 0), int(row.get("magic") or 0))
            if not key[0] or key in self._cancelled_seen:
                continue
            self._cancelled_seen.add(key)
            fresh.append(row)
            t = _float(row.get("time"))
            if t is not None and t > 0 and (latest is None or t > latest):
                latest = t
        # 回拨前的旧撤单可能晚于现在的券商钟面，不能把游标重新推到未来。
        if latest is not None:
            self._cancelled_cursor = min(latest, now + offset) if offset is not None else latest
        if offset is not None:
            self._cancelled_cursor_offset = offset
        # 上限保护：撤单是低频事件，正常情况下不会攒这么多；超了就清掉最老的一半
        if len(self._cancelled_seen) > 2000:
            keep = list(self._cancelled_seen)[-1000:]
            self._cancelled_seen = set(keep)
        return fresh

    async def _books_trustworthy(self) -> bool:
        """账本（持仓 / 挂单）当前是否可信：终端必须与券商连通。

        断联时 positions_get / orders_get 可能**成功**返回空集合 ——
        「没有持仓」只是「读不到在线账户」的假象。客户端没有这个能力
        （旧版客户端）时按**可信**处理，保持原有行为。
        """
        reader = getattr(self.mt5, "books_trustworthy", None)
        if reader is None:
            return True
        try:
            return bool(await self._exec(reader))
        except Exception as e:  # noqa: BLE001
            logger.debug("snapshot books trust check failed: %s", e)
            return False

    async def _pending_orders(self) -> list[dict]:
        """读未成交挂单。读失败抛错，由快照路径跳过上报，避免空挂单被对账当成已撤。"""
        reader = getattr(self.mt5, "pending_orders", None)
        if reader is None:
            return []
        rows = await self._exec(reader)
        if rows is None:
            raise RuntimeError("pending_orders returned None")
        return list(rows)

    # ----------------------- 协议 ------------------------
    async def _authenticate(self, ws) -> bool:
        """首包发送 auth（token + MT5 登录号），等待 auth_ok；成功后再上报 hello。"""
        acct = await self._exec(self.mt5.account_info)
        try:
            self._check_login(acct)
        except LoginMismatchError as e:
            logger.error("%s", e)
            return False
        # 身份以启动绑定账号为准，避免终端已漂移时挂到错误节点
        login = self.expected_mt5_login
        await ws.send(json.dumps({
            "type": "auth",
            "data": {
                "token": settings.node_token,
                "mt5_login": login,
                # 后台据此展示各节点实际运行版本；旧后端会忽略该字段
                "client_version": get_version(),
            },
        }))
        logger.info("user_info: %s", acct)
        try:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=settings.auth_timeout))
        except Exception as e:  # noqa: BLE001
            logger.error("auth handshake failed: %s", e)
            return False
        if msg.get("type") == "auth_ok":
            data = msg.get("data") or {}
            raw_id = data.get("node_id")
            self.node_id = str(raw_id) if raw_id is not None else None
            logger.info("authenticated as node %s", data.get("node_id"))
            self.apply_hub_symbols(data.get("watch_symbols"))
            self.apply_risk_config(data.get("risk"))
            self.apply_symbol_groups(data.get("symbol_groups"))
            self.apply_symbol_bindings(data.get("symbol_bindings"))
            acct = await self._exec(self.mt5.account_info)
            try:
                self._check_login(acct)
            except LoginMismatchError as e:
                logger.error("%s", e)
                return False
            await ws.send(json.dumps(
                {"type": "hello", "data": {"login": acct.get("login"), "server": acct.get("server")}}
            ))
            return True
        # 鉴权失败：解析并显示后端给出的拒绝原因
        data = msg.get("data") or {}
        reason = data.get("reason") or msg.get("type") or "unknown"
        reason_text = {
            "invalid_token": "节点接入令牌无效；面板节点请登录后重新配置专属凭证，旧节点请联系管理员更新 NODE_TOKEN",
            "already_online": "该 MT5 账户已有在线连接，本次登录被拒绝（同一账户同一时刻只允许一个在线）",
            "disabled": "节点已被管理员禁用，无法接入",
            "missing_mt5_login": "鉴权包缺少 MT5 账户登录号（请确认启动时输入的 MT5 账号正确且已成功登录终端）",
            "auto_register_failed": "节点自动注册失败，请联系管理员排查后台日志",
            "mt5_login_mismatch": "终端当前 MT5 账号与节点绑定账号不符，连接被拒绝",
        }.get(reason, data.get("message") or reason)
        logger.error("登录被拒绝：%s", reason_text)
        return False

    async def _serve(self, ws) -> None:
        """并发跑几个任务；任一退出(通常是断线)即取消其余，触发外层重连。"""
        self.ws_connected = True
        tasks = [
            asyncio.create_task(self._reporter(ws)),
            asyncio.create_task(self._heartbeat(ws)),
            asyncio.create_task(self._receiver(ws)),
            asyncio.create_task(self._link_monitor()),
            # 秒级盯账本变化：主节点撤单后尽快让服务端知道，缩短跟单撤单延迟
            asyncio.create_task(self._books_watch(ws)),
        ]
        if settings.deals_sync_enabled:
            tasks.append(asyncio.create_task(self._deals_reporter(ws)))
        try:
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                if t.cancelled():
                    continue
                exc = t.exception()
                if isinstance(exc, LoginMismatchError):
                    raise exc
        finally:
            self.ws_connected = False
            for t in tasks:
                t.cancel()
            self._cancel_runners()

    async def _link_monitor(self) -> None:
        """链路监视：高频采样终端链路状态，让断联在秒级内被察觉。

        为什么要有这个独立任务：账户上报默认 5 秒一轮，链路去抖又要连续 3 次
        才判离线 —— 照着上报节奏走，断联最快要 ~15 秒才认出来。这段时间里
        信号照样下发到断联的节点。

        这里按 1 秒采样，3 次确认 ≈ 3 秒内判出断联。闸门本身另有「现读一次
        不去抖」的判定（见 mt5_client._link_block），所以最坏情况也不会漏拦：
        监视任务只是让**上报的状态**更及时，不承担把关职责。

        终端进程死掉时 terminal_info() 抛异常 —— 这属于 IPC 层面的问题，
        不是链路断连，不在此处处理（链路状态保持 unknown，交给各调用点自己
        抛错处理）。
        """
        while True:
            try:
                await self._sample_terminal_status()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.debug("link monitor sample failed", exc_info=True)
            await asyncio.sleep(LINK_MONITOR_INTERVAL)

    async def _terminal_watchdog(self) -> None:
        """终端看门狗：MT5 进程没了又回来时，节点自己重新附着上去。

        要解决的问题：用户直接关掉 MT5 再打开，节点不会自动恢复 ——
        `MetaTrader5` 这个 C 扩展绑定的是**当初那个终端进程**，进程没了之后
        所有 IPC 调用都失效（抛异常或返回 None），必须重新 `initialize` 才能
        附着到新起的进程上。以前只能重启 node_client，代价太大。

        这里做两件事：
        1. **探测**：定期读一次终端状态。读不到（`terminal_info()` 返回 None
           或抛异常）连续 `terminal_watch_confirm` 轮才判「终端没了」——
           单次 IPC 抖动不该触发重连。
        2. **重连**：判死后按指数退避反复尝试 `reconnect()`，直到成功。

        为什么不在终端断链（终端在、券商不通）时重连：那种情况终端进程还活着，
        `initialize` 只会重新绑到同一个进程上，没有意义，还会打断正在跑的
        策略监控。真正需要重连的只有「终端进程本身没了」。

        终端在但券商断链由 `_link_monitor` 与闸门 A-1 负责，与本任务无关。
        """
        interval = max(0.2, float(settings.terminal_watch_interval))
        confirm = max(1, int(settings.terminal_watch_confirm))
        backoff = max(1.0, float(settings.terminal_reconnect_min))
        max_backoff = max(backoff, float(settings.terminal_reconnect_max))
        misses = 0
        while True:
            try:
                alive = await self._terminal_alive()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.debug("terminal watchdog probe failed", exc_info=True)
                alive = False

            if alive:
                if misses:
                    logger.info("MT5 terminal recovered")
                misses = 0
                backoff = max(1.0, float(settings.terminal_reconnect_min))
                self._terminal_ok = True
                self._terminal_reconnecting = False
                self._terminal_waiting = False
                await asyncio.sleep(interval)
                continue

            misses += 1
            self._terminal_ok = False
            if misses < confirm:
                await asyncio.sleep(interval)
                continue

            # 连续多轮读不到终端：绑定多半已经失效，准备重新附着。
            #
            # 关键安全约束：**只在用户自己把终端开回来之后才重连**。
            # mt5.initialize() 在终端没跑的时候会自动把它启动起来，而用户
            # 手动关掉 MT5 通常就是想停止交易 —— 擅自重开会让策略立刻恢复
            # 下单，是最不能接受的行为。所以先用进程探针确认终端进程在跑。
            running = await self._terminal_process_running()
            if running is False:
                # 终端确实没在跑：用户可能就是想让它关着，不重连、不启动。
                # 继续等——用户什么时候把 MT5 开回来，我们就什么时候跟上。
                self._terminal_waiting = True
                self._terminal_reconnecting = False
                await asyncio.sleep(interval)
                continue
            if running is None:
                # 探不到（平台不支持/枚举失败）：不能因此跳过重连，
                # 否则在不支持探针的平台上永远恢复不了。
                logger.debug("terminal process probe unavailable, attempting reconnect")

            self._terminal_reconnecting = True
            self._terminal_waiting = False
            ok = await self._reconnect_terminal()
            self._terminal_reconnecting = False
            if ok:
                misses = 0
                backoff = max(1.0, float(settings.terminal_reconnect_min))
                self._terminal_ok = True
                continue
            # 终端还没就绪（刚启动、还没连上券商）：退避后重试。
            logger.info(
                "MT5 terminal unavailable, retry reconnect in %.0fs", backoff,
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)

    async def _terminal_alive(self) -> bool:
        """终端绑定是否还有效（能读到 terminal_info 即为有效）。

        读不到返回 False：终端进程消失后 `terminal_info()` 要么返回 None、
        要么直接抛异常，两种都说明绑定已经失效。
        """
        try:
            status = await self._exec(self.mt5.terminal_status) or {}
        except Exception:  # noqa: BLE001
            return False
        # terminal_status 内部已经把 terminal_info 读过一次，读不到时
        # alive=False、connected=None、trade_allowed=None。
        return bool(status.get("alive"))

    async def _terminal_process_running(self) -> bool | None:
        """MT5 终端进程是否在跑。None = 探不到。

        这是「该不该重连」的闸门：用户手动关掉 MT5 通常是想停止交易，
        节点绝不能擅自把终端再开起来（initialize 会自动启动它）。
        """
        probe = getattr(self.mt5, "terminal_process_running", None)
        if not callable(probe):
            return None
        try:
            return await self._exec(probe)
        except Exception:  # noqa: BLE001
            logger.debug("terminal process probe failed", exc_info=True)
            return None

    async def _reconnect_terminal(self) -> bool:
        """重新附着到 MT5 终端。返回是否成功。

        成功之后策略监控会自己恢复：终端消失期间，策略任务的监控协程一直在跑
        但读不到账本（hub 派发 STALE），它们并没有死；重新附着后 hub 读回
        持仓，监控继续跑。
        """
        try:
            ok = await self._exec(self.mt5.reconnect)
        except Exception as e:  # noqa: BLE001
            logger.warning("MT5 terminal reconnect failed: %s", e)
            return False
        if not ok:
            logger.warning("MT5 terminal reconnect returned false")
            return False
        logger.info("MT5 terminal reattached")
        # 重新附着后，算法交易开关可能又被用户关掉，这里刷一次状态上报。
        self._schedule_algo_refresh()
        return True

    async def _reporter(self, ws) -> None:
        """定时上报账户快照；顺带检查账户级风控；发现换号则抛错结束会话。

        链路状态由独立的 _link_monitor 高频采样（1 秒一轮），这里不再重复
        采样 —— 重复采样会让去抖计数跑得比设计快，判定时间就不准了。
        """
        while True:
            snap = await self._snapshot()
            if snap is None:
                # 账本读不到（断联时正是如此）：不能空着不上报 ——
                # 不上报就没有 mt5_link，服务端也拿不到「断联了」这个事实。
                # 发一份降级快照：books_ok=False 让服务端保留上次快照、跳过
                # 对账（不会误判成「已平完」而错误收口任务），但链路状态照常送达。
                snap = await self._degraded_snapshot()
                if snap is None:
                    await asyncio.sleep(
                        clamp_account_report_interval(settings.account_report_interval)
                    )
                    continue
            self._check_login(snap.get("account") or {})
            await ws.send(json.dumps({"type": "account", "data": snap}))
            if snap.get("books_ok") is not False:
                # 账本读不到时**不能**跑风控：降级快照的 positions 是空的，
                # 拿空仓去推进保护状态机会把 armed 清掉（下次开仓就误触发收窄），
                # 也会让「净值下限」这类规则在空仓下误判。等账本能读了再判断。
                await self._check_account_risk(ws, snap)
            await asyncio.sleep(clamp_account_report_interval(settings.account_report_interval))

    async def _books_watch(self, ws) -> None:
        """秒级盯账本（挂单）变化，变了就**立刻**补报一份账户快照。

        为什么需要它：主节点在 MT5 里手动撤掉限价挂单后，服务端要靠这份
        快照才发现「挂单没了」并把撤单同步给跟单节点。只靠常规上报间隔
        （默认 5 秒）意味着跟单节点的挂单最多要在盘上多留 5 秒 —— 用户
        期望的是「主节点一撤，跟单马上撤」。

        这里用更短的间隔（默认 0.2 秒）只读挂单集合（比读全量快照便宜得多），
        一旦发现变化就补发一份快照，让服务端的撤单检出提前触发。

        补报走 `_snapshot(fast=True)`：撤单采集用增量游标（不回溯整个订单历史）、
        跳过报价读取 —— 这两处正是「采集耗时」的大头，砍掉它们才能把
        「主节点一撤 -> 跟单撤单」的延迟压到亚秒级。

        注意：
        - 只在**集合变化**时补报，不做高频全量上报，避免带宽与 MT5 调用翻倍。
        - 读失败一律按「没变化」处理：读不到不等于变了，绝不能因此补发
          空账本快照（服务端会把空账本当成「已平光」而错误收口任务）。
        - 与 `_reporter` 并行跑，两条路径都可能发快照；服务端按快照幂等处理。
        """
        interval = max(0.05, float(settings.books_watch_interval))
        last: Optional[tuple] = None
        while True:
            try:
                await asyncio.sleep(interval)
                rows = await self._pending_orders()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.debug("books watch failed: %s", e)
                continue
            try:
                signature = tuple(sorted(
                    (int(r.get("ticket") or 0), int(r.get("magic") or 0))
                    for r in rows
                ))
            except (TypeError, ValueError):
                continue
            if signature == last:
                continue
            first = last is None
            last = signature
            if first:
                # 首轮只建立基线，不补报：常规上报马上就会发一份完整快照。
                continue
            try:
                snap = await self._snapshot(fast=True)
                if snap is None:
                    continue
                self._check_login(snap.get("account") or {})
                await ws.send(json.dumps({"type": "account", "data": snap}))
                logger.info(
                    "books changed, account snapshot resent early "
                    "(cancelled=%d)", len(snap.get("cancelled_orders") or []),
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("books watch resend failed: %s", e)

    async def _sample_terminal_status(self) -> None:
        """采样终端链路状态与算法交易开关（一次 terminal_info() 读三个字段）。

        状态机在客户端侧一并推进，这里只取回结果 —— 两次 executor 往返
        会让 1 秒的采样节奏实际变成 2 秒，没必要。
        """
        try:
            status = await self._exec(self.mt5.terminal_status) or {}
        except Exception:  # noqa: BLE001
            logger.debug("terminal status probe failed", exc_info=True)
            return
        trade_allowed = status.get("trade_allowed")
        if trade_allowed is not None:
            self._algo_trading_allowed = trade_allowed

    async def _degraded_snapshot(self) -> dict | None:
        """账本读不到时的降级快照：只报链路状态与能读到的账户信息。

        存在的意义：终端与券商断联时 positions/orders 恰恰读不到，若此时
        直接不上报，服务端既收不到断联状态、节点的在线 TTL 也会断掉。
        books_ok=False 是服务端已有的语义：保留上次快照并跳过对账，
        **不会**把「读不到」当成「已平光」而错误收口任务。
        """
        try:
            account = await self._exec(self.mt5.account_info) or {}
        except Exception:  # noqa: BLE001
            account = {}
        link = self._link_state()
        return {
            "account": dict(account or {}),
            "positions": [],
            "orders": [],
            "cancelled_orders": [],
            "quotes": {},
            "prices": {},
            "server_time_offset": None,
            "books_ok": False,
            "mt5_link": link,
            "mt5_link_at": time.time(),
            **(await self._symbol_report_fields(fast=True)),
        }

    def _link_state(self) -> str:
        """当前链路状态（去抖后的上报口径）；客户端不支持时按 unknown。"""
        getter = getattr(self.mt5, "link_state", None)
        if not callable(getter):
            return "unknown"
        try:
            state = str(getter() or "unknown")
        except Exception:  # noqa: BLE001
            return "unknown"
        return state if state in ("online", "offline", "unknown") else "unknown"

    async def _symbol_report_fields(self, *, fast: bool = False) -> dict:
        """快照附带品种绑定与本券商别名清单。

        绑定用于中控台展示与节点重连后恢复粘性选择；别名清单只在大快照里报，
        秒级补报（fast=True）不带，避免每次撤单检测都扫品种。
        """
        out: dict = {}
        bindings = getattr(self.mt5, "symbol_bindings", None)
        if callable(bindings):
            try:
                out["symbol_bindings"] = dict(await self._exec(bindings) or {})
            except Exception as exc:  # noqa: BLE001
                logger.debug("symbol bindings report failed: %s", exc)
        if not fast:
            inventory = getattr(self.mt5, "symbol_inventory", None)
            if callable(inventory):
                try:
                    out["symbol_inventory"] = await self._exec(inventory) or {}
                except Exception as exc:  # noqa: BLE001
                    logger.debug("symbol inventory report failed: %s", exc)
        return out

    async def _link_live_state(self) -> str:
        """现读一次链路状态（不去抖），用于开仓前的闸门判定。

        闸门必须用此刻的真实状态：上报口径有去抖（连续 N 次才认），等到
        去抖判离线时其实已经断了好一会儿了。
        """
        try:
            status = await self._exec(self.mt5.terminal_status) or {}
        except Exception:  # noqa: BLE001
            return "unknown"
        connected = status.get("connected")
        if connected is False:
            return "offline"
        if connected is True:
            return "online"
        return "unknown"

    async def _deals_reporter(self, ws) -> None:
        """定时采集 MT5 历史成交并上报服务端（订单历史 / 带单绩效 / 概览盈亏统计的数据源）。

        关键约定：**只有确认上报成功后才推进游标**。读失败或发送失败时游标保持不动，
        下一轮会重新采集同一批 —— 宁可重复（服务端按成交号幂等），不可丢失。
        """
        # 游标与采集窗口都在**服务器钟面域**：先把偏移问出来，初始化游标时用得上。
        # 偏移未知时由游标放宽首次回看范围。
        try:
            offset = await self._exec(self.mt5.server_time_offset_sec)
        except Exception:  # noqa: BLE001
            offset = None
        cursor = DealCursor(self.expected_mt5_login)
        cursor.load(
            lookback_days=settings.deals_lookback_days,
            server_offset_sec=offset,
        )
        while True:
            try:
                sent = await self._collect_deals(ws, cursor)
                if sent:
                    logger.info("deals collected: %s rows", sent)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                # 采集失败不致命：保留游标，下一轮重试
                logger.warning("deals collection failed: %s", e)
            await asyncio.sleep(max(5.0, float(settings.deals_sync_interval)))

    async def _collect_deals(self, ws, cursor: DealCursor) -> int:
        """采集一批增量成交并上报；返回本次上报的条数。"""
        since_ts = cursor.since_ts
        after_id = cursor.last_deal_id
        reader = getattr(self.mt5, "history_deals_since", None)
        if reader is None:
            raise RuntimeError("history_deals_since unsupported by this client")
        # 读失败必须抛错（不能返回空列表），否则游标会误推进
        rows = await self._exec(reader, since_ts, after_id)
        if not rows:
            return 0
        # 账户快照随成交一起上报：收益率的分母（区间期初权益）靠它算。
        # 读不到就照常上报成交，只是收益率算不出来。
        try:
            account = await self._exec(self.mt5.account_info) or {}
        except Exception:  # noqa: BLE001
            account = {}
        # 券商服务器钟面相对真实 UTC 的偏移：分日归集时要减掉它，
        # 否则经纪商不在 UTC+0 时会把成交归到错误的一天。
        try:
            offset = await self._exec(self.mt5.server_time_offset_sec)
        except Exception:  # noqa: BLE001
            offset = None
        if offset is None and any(row.get("server_time_offset") is None for row in rows):
            if cursor.last_deal_id == 0:
                # 有成交待补采时固定首次回看起点，重启后仍能读回这一批。
                cursor.save()
            logger.info("deal report deferred until broker time offset is available")
            return 0
        # 分批上报，避免单条消息过大
        batch_size = max(1, int(settings.deals_batch_size))
        total = 0
        for start in range(0, len(rows), batch_size):
            chunk = rows[start:start + batch_size]
            await ws.send(json.dumps({
                "type": "deals_report",
                "data": {
                    "deals": chunk,
                    "account": {
                        "balance": account.get("balance"),
                        "equity": account.get("equity"),
                        "server_time_offset": offset,
                    },
                },
            }))
            total += len(chunk)
        # 上报成功后才推进游标
        max_id = max(int(r.get("deal_id") or 0) for r in rows)
        max_ts = max(float(r.get("time") or 0.0) for r in rows)
        cursor.advance(since_ts=max_ts, last_deal_id=max_id)
        return total

    async def _heartbeat(self, ws) -> None:
        """定时心跳，维持服务端在线标记。"""
        while True:
            await ws.send(json.dumps({"type": "heartbeat", "data": {}}))
            await asyncio.sleep(settings.heartbeat_interval)

    async def _receiver(self, ws) -> None:
        """接收服务端下发的命令。"""
        async for raw in ws:
            # 收包时刻：命令从此刻起才进入节点的处理链，是时延分解的起点
            recv_at = time.time()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await self._handle(ws, msg, recv_at=recv_at)

    async def _handle(self, ws, msg: dict, recv_at: Optional[float] = None) -> None:
        """按命令类型分派：open / close / market_probe / cancel_pending / pong / watch_symbols；
        处理服务端登录号拒绝。

        recv_at：命令被读到的时刻（节点本地时钟）。传下去用于时延埋点；
        缺省时在分派处补一个当前时刻。
        """
        mtype = msg.get("type")
        if mtype == "auth_fail":
            data = msg.get("data") or {}
            reason = data.get("reason") or "unknown"
            if reason == "mt5_login_mismatch":
                raise LoginMismatchError(
                    data.get("message")
                    or "终端当前 MT5 账号与节点绑定账号不符，连接被拒绝"
                )
            logger.error("服务端拒绝：%s", data.get("message") or reason)
            raise LoginMismatchError(data.get("message") or reason)

        if mtype == "watch_symbols":
            self.apply_hub_symbols((msg.get("data") or {}).get("symbols"))
            return
        if mtype == "symbol_groups":
            self.apply_symbol_groups(msg.get("data") or {})
            return
        if mtype == "risk_config":
            self.apply_risk_config((msg.get("data") or {}).get("risk"))
            return
        if mtype in ("pong", "ping"):
            return  # 心跳应答 / 探活，忽略

        cmd = msg.get("cmd")
        if cmd == "open":
            await self._do_open(ws, msg, recv_at=recv_at)
        elif cmd == "close":
            await self._do_close(ws, msg, recv_at=recv_at)
        elif cmd == "market_probe":
            # 拉高周期历史可能卡住终端调用；丢到后台，别堵死接收循环
            # （否则心跳排不上，服务端 ping 超时会把节点判离线）
            asyncio.create_task(self._safe_market_probe(ws, msg))
        elif cmd == "strategy_start":
            await self._do_strategy_start(ws, msg, resume=False, recv_at=recv_at)
        elif cmd == "strategy_resume":
            await self._do_strategy_start(ws, msg, resume=True, recv_at=recv_at)
        elif cmd == "strategy_stop":
            await self._do_strategy_stop(ws, msg)
        elif cmd == "strategy_cancel_pending":
            await self._do_strategy_cancel_pending(ws, msg)
        elif cmd == "strategy_update":
            await self._do_strategy_update(msg)
        elif cmd == "strategy_smc":
            await self._do_strategy_smc(msg)
        elif cmd == "cancel_pending":
            await self._do_cancel_pending(ws, msg)
        elif cmd == "cancel_pending_all":
            await self._do_cancel_pending_all(ws, msg)
        else:
            logger.debug("ignored message: %s", msg)

    # ---------------------- 账户级风控 ----------------------
    async def _execute_risk_close(self, hit: dict, positions: list) -> dict:
        """按命中规则的动作执行平仓。"""
        action = hit.get("close_action") or "account_all"
        # 账户级规则与分档的「全部」都是整账户清仓（close_all 内部已连挂单一起撤）
        if action == "account_all" or (hit.get("scope_all_symbols") and action == "all"):
            return await self._exec(self.mt5.close_all)
        symbol = None if hit.get("scope_all_symbols") else hit.get("symbol")
        targets = account_risk.select_close_targets(
            positions,
            close_action=action,
            # 分档按账户侧向平仓，不限定品种
            symbol=symbol,
        )
        if not targets:
            # 判定阶段已排除这种情况；真发生说明快照与实际持仓不一致，
            # 按失败处理让下一轮重新判定，不能白扣次数把规则关掉
            return {"success": False, "closed": 0, "action": "CLOSE",
                    "error": "没有符合该平仓动作的持仓"}
        cancelled = await self._cancel_pending_for_risk(symbol)
        res = dict(await self._exec(self.mt5.close_positions, targets) or {})
        if cancelled:
            res["cancelled"] = cancelled
        return res

    async def _cancel_pending_for_risk(self, symbol: str | None) -> int:
        """风控降险时撤掉相关挂单，返回撤单笔数。

        平了仓却留着挂单，等于刚清完风险又挂着一颗重新开仓的雷；方向上不做区分，
        风控场景宁可多撤。
        """
        canceller = getattr(self.mt5, "cancel_order", None)
        if canceller is None:
            return 0
        try:
            pending = await self._pending_orders()
        except Exception as e:  # noqa: BLE001
            logger.debug("read pending orders failed: %s", e)
            return 0
        base = str(symbol or "").upper().replace("/", "")
        cancelled = 0
        for order in pending:
            name = str(order.get("symbol") or "").upper()
            if base and not (name.startswith(base) or base.startswith(name)):
                continue
            try:
                res = await self._exec(canceller, int(order.get("ticket") or 0))
            except Exception:  # noqa: BLE001
                logger.debug("risk cancel pending failed", exc_info=True)
                continue
            if (res or {}).get("success"):
                cancelled += 1
        return cancelled

    @staticmethod
    def _close_action_label(action: str | None) -> str:
        return {
            "account_all": "清仓全部",
            "all": "品种全平",
            "buy": "多单平仓",
            "sell": "空单平仓",
            "hedge": "锁单平仓",
        }.get(action or "", action or "平仓")

    async def _check_account_risk(self, ws, snap: dict) -> None:
        """账户级风控检查入口。

        跑在账户上报循环里，任何异常都只记日志：抛出去会连带结束上报任务，
        进而触发整条 WS 会话重连。
        """
        try:
            await self._run_account_risk(ws, snap)
        except Exception as e:  # noqa: BLE001
            logger.exception("account risk check failed: %s", e)

    async def _run_account_risk(self, ws, snap: dict) -> None:
        """检查各条风控规则；触达则按动作平仓并上报 risk_event。"""
        acct = snap.get("account") or {}
        positions = snap.get("positions") or []
        hit, new_armed, armed_events = account_risk.find_triggered_rule(
            self.risk,
            balance=acct.get("balance", 0),
            equity=acct.get("equity", 0),
            positions=positions,
            armed_map=self._protect_armed,
        )
        self._protect_armed = new_armed

        for ev in armed_events:
            await ws.send(json.dumps({
                "type": "risk_event",
                "data": {**ev, "success": True, "closed": 0},
            }))
            logger.info("account risk armed: %s", ev.get("message"))

        if not hit:
            return

        # 冷却只挡「执行平仓」，上面的保护状态机照常推进，
        # 否则刚触发过的这几轮里保护进度会整体停滞、错过收窄时机
        now = time.time()
        if now < self._risk_cooldown_until:
            return

        # 账户级全平或大范围平仓时停策略监控，避免继续加仓；
        # 结束原因写清规则名与触发参数，供后台「开单原因」展示。
        stop_reason = account_risk.describe_trigger(hit)
        stop_detail = account_risk.trigger_detail(hit)
        if hit.get("close_action") in ("account_all", "all") or hit.get("scope_all_symbols"):
            for runner in list(self.runners.values()):
                if not runner.done:
                    runner.request_stop(stop_reason, detail=stop_detail)

        res = await self._execute_risk_close(hit, positions)
        success = bool(res.get("success"))
        new_risk, state = account_risk.apply_trigger_to_risk(
            self.risk, hit["rule"], hit.get("item_id"),
        )
        if success and not state.get("matched", True):
            # 配置在本轮判定与回写之间被改过：次数没能扣减，靠冷却避免连续触发
            logger.warning(
                "risk rule %s item %s vanished before state write-back",
                hit["rule"], hit.get("item_id"),
            )
        if success:
            self.risk = new_risk
            # 保护规则触发后解除该条目 armed
            if hit.get("item_id"):
                self._protect_armed.pop(str(hit["item_id"]), None)
            self._risk_cooldown_until = now + max(5.0, float(settings.account_report_interval) * 2)

        remaining = state["remaining_times"] if success else hit.get("remaining_times", 0)
        disabled = bool(state["disabled"]) if success else False
        action_label = self._close_action_label(hit.get("close_action"))
        msg_parts = [
            hit.get("message_core") or hit["rule"],
            f"已{action_label}" if success else f"平仓失败：{res.get('error') or 'unknown'}",
        ]
        if success and disabled:
            msg_parts.append("指定次数已耗尽，规则已关闭")
        elif success and hit.get("monitor_mode") == account_risk.MONITOR_TIMES:
            msg_parts.append(f"剩余次数 {remaining}")

        event = {
            "rule": hit["rule"],
            "item_id": hit.get("item_id"),
            "event": "triggered",
            "action": hit.get("close_action") or hit.get("action"),
            "symbol": hit.get("symbol"),
            "success": success,
            "closed": int(res.get("closed") or 0),
            "monitor_mode": hit.get("monitor_mode"),
            "remaining_times": remaining,
            "disabled": disabled,
            "equity": hit.get("equity"),
            "message": "；".join(msg_parts),
            "error": res.get("error"),
        }
        if hit["rule"] == account_risk.RULE_FLOAT_PL_RATIO:
            event.update({
                "ratio_threshold": hit.get("threshold"),
                "current_ratio": round(hit["current_ratio"], 4) if hit.get("current_ratio") is not None else None,
                "floating_pl": round(hit["floating_pl"], 4) if hit.get("floating_pl") is not None else None,
                "balance": hit.get("balance"),
            })
        elif hit["rule"] == account_risk.RULE_EQUITY_MIN:
            event["amount_threshold"] = hit.get("amount")
        elif hit["rule"] == account_risk.RULE_SYMBOL_PL_ORDERS:
            event.update({
                "pl_amount": hit.get("pl_amount"),
                "current_pl": hit.get("current_pl"),
                "order_count": hit.get("order_count"),
            })
        elif hit["rule"] == account_risk.RULE_SYMBOL_PL_PROTECT:
            event.update({
                "trigger_amount": hit.get("trigger_amount"),
                "narrow_amount": hit.get("narrow_amount"),
                "current_pl": hit.get("current_pl"),
            })
        elif hit["rule"] == account_risk.RULE_LOT_PL_TIERS:
            event.update({
                "tier_index": hit.get("tier_index"),
                "min_lot": hit.get("min_lot"),
                "pl_amount": hit.get("pl_amount"),
                "current_lot": hit.get("current_lot"),
                "current_pl": hit.get("current_pl"),
            })
        if success:
            event["risk"] = self.risk
        await ws.send(json.dumps({"type": "risk_event", "data": event}))
        logger.warning("account risk: %s", event["message"])

    # ---------------------- 策略托管 ----------------------
    async def _do_strategy_start(self, ws, msg: dict, *, resume: bool,
                                 recv_at: Optional[float] = None) -> None:
        """启动（或恢复）一个分组策略任务的常驻监控。

        recv_at：命令读到的时刻（节点本地时钟），传给 runner 用于首单时延埋点。
        """
        task_id = msg.get("task_id")
        magic = msg.get("magic")
        if not task_id or not magic:
            logger.warning("strategy_start missing task_id/magic: %s", msg)
            return
        task_id = int(task_id)
        existing = self.runners.get(task_id)
        if existing and not existing.done:
            logger.info("task %s already running, ignore duplicate start", task_id)
            return

        # 链路闸门（闸门 A-1）：终端与券商断连时不建监控，直接判失败。
        # 断连期间下单的回执不可靠，单却可能已成交 —— 这时建监控等于把
        # 一个可能已经存在的孤儿仓放到没人看的地方。这里拦住的是
        # 「确定没发单」，所以可以立即收口，不必等核实窗口。
        if not resume and await self._link_live_state() == "offline":
            logger.error(
                "strategy task %s rejected: MT5 link offline, no order sent", task_id,
            )
            await ws.send(json.dumps({
                "type": "trade_result",
                "data": {
                    "success": False,
                    "task_id": task_id,
                    "magic": int(magic),
                    "signal_id": msg.get("signal_id") or "",
                    "group_id": msg.get("group_id") or "",
                    "symbol": (msg.get("entry") or {}).get("symbol"),
                    "error": "MT5 终端与券商断连，本次开仓已拦截",
                    "link_offline": True,
                },
            }))
            return

        async def send(payload: dict) -> None:
            await ws.send(json.dumps(payload))

        runner = StrategyRunner(
            task_id=task_id,
            magic=int(magic),
            group_id=msg.get("group_id") or "",
            signal_id=msg.get("signal_id") or "",
            entry=msg.get("entry") or {},
            strategy=msg.get("strategy") or {},
            mt5=self.mt5,
            hub=self._ensure_hub(),
            exec_fn=self._exec,
            send_fn=send,
            report_interval=msg.get("report_interval") or 5,
            runtime=msg.get("runtime") if isinstance(msg.get("runtime"), dict) else None,
            recv_at=recv_at if recv_at is not None else time.time(),
        )
        self.runners[task_id] = runner
        smc = msg.get("smc")
        if isinstance(smc, dict):
            runner.apply_smc(smc)
        runner.start(resume=resume)
        logger.info(
            "strategy task %s %s (magic=%s symbol=%s)",
            task_id, "resumed" if resume else "started", magic, (msg.get("entry") or {}).get("symbol"),
        )

    async def _do_strategy_stop(self, ws, msg: dict) -> None:
        """终止指令：平掉该任务魔术号的全部持仓并结束监控。"""
        try:
            task_id = int(msg.get("task_id"))
        except (TypeError, ValueError):
            logger.warning("strategy_stop with invalid task_id: %s", msg)
            return
        runner = self.runners.get(task_id)
        if runner:
            runner.request_stop(msg.get("reason") or "stop_command")
            logger.info("strategy task %s stop requested", task_id)
            return
        # 本地没有监控：节点重启过，或服务端补发了离线期间的终止指令。
        # 此时按魔术号直接平掉残留持仓，否则这批仓位再也没人负责收口。
        await self._close_orphan_strategy(ws, task_id, msg)

    async def _do_strategy_cancel_pending(self, ws, msg: dict) -> None:
        """撤单并收口：撤掉该任务魔术号下的挂单，**不平仓**，按 done 收口。

        主节点撤掉了 tpl_2 限价开仓的挂单，服务端把它同步到本节点。
        与 strategy_stop 的区别：已成交的持仓保留，只撤剩余挂单。
        """
        try:
            task_id = int(msg.get("task_id"))
        except (TypeError, ValueError):
            logger.warning("strategy_cancel_pending with invalid task_id: %s", msg)
            return
        runner = self.runners.get(task_id)
        if runner and not runner.done:
            comments = [
                str(c).strip() for c in (msg.get("cancel_comments") or [])
                if str(c).strip()
            ]
            if comments and msg.get("partial") is True:
                runner.request_cancel_batches(
                    comments=comments,
                    reason=str(msg.get("reason") or "leader_partial_cancel"),
                )
                logger.info(
                    "strategy task %s partial cancel-pending requested: %s",
                    task_id, ",".join(comments),
                )
                return
            runner.request_cancel_pending(
                reason=str(msg.get("reason") or "leader_cancelled"),
            )
            logger.info("strategy task %s cancel-pending requested", task_id)
            return
        # 本地没有监控（节点重启过 / 离线补发）：直接按魔术号撤挂单并回报收口
        await self._cancel_orphan_pending(ws, task_id, msg)

    async def _cancel_orphan_pending(self, ws, task_id: int, msg: dict) -> None:
        """无本地监控时按魔术号撤掉挂单并回报收口（不平仓）。"""
        try:
            magic = int(msg.get("magic"))
        except (TypeError, ValueError):
            logger.info(
                "strategy_cancel_pending for unknown task %s without magic, ignored",
                task_id,
            )
            return
        canceller = getattr(self.mt5, "cancel_pending_all", None)
        if canceller is None:
            logger.warning("strategy_cancel_pending: mt5 has no cancel_pending_all")
            return
        try:
            res = dict(
                await self._exec(canceller, "strategy", magics={magic}) or {},
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "strategy_cancel_pending for orphan task %s failed: %s", task_id, e,
            )
            return
        remaining = int(res.get("remaining") or 0)
        success = bool(res.get("success")) and remaining == 0
        logger.warning(
            "strategy task %s has no local runner, cancelled %d order(s) by magic %s "
            "(remaining=%d)",
            task_id, int(res.get("cancelled") or 0), magic, remaining,
        )
        payload = {
            "task_id": task_id,
            "magic": magic,
            "group_id": msg.get("group_id") or "",
            "signal_id": msg.get("signal_id") or "",
            "symbol": msg.get("symbol"),
            "status": "done" if success else "stop_failed",
            "reason": msg.get("reason") or "leader_cancelled",
            # 剩余持仓是部分成交后保留下来的，不是「该平的没平掉」
            "residual_positions": 0 if success else remaining,
        }
        await ws.send(json.dumps({
            "type": "strategy_finished",
            "data": payload,
        }))

    async def _do_strategy_update(self, msg: dict) -> None:
        """热推进行中任务的策略快照（模版1 手动分散仓 / 加仓规则）。"""
        try:
            task_id = int(msg.get("task_id"))
        except (TypeError, ValueError):
            logger.warning("strategy_update with invalid task_id: %s", msg)
            return
        runner = self.runners.get(task_id)
        if not runner or runner.done:
            logger.info("strategy_update for unknown task %s ignored", task_id)
            return
        snapshot = msg.get("strategy") if isinstance(msg.get("strategy"), dict) else {}
        version = msg.get("config_version")
        try:
            version = int(version) if version is not None else None
        except (TypeError, ValueError):
            version = None
        outcome = runner.apply_strategy_detailed(snapshot, config_version=version)
        await runner.send_update_ack(outcome, config_version=version)

    async def _do_strategy_smc(self, msg: dict) -> None:
        """热推本任务的 SMC 价位副本。离线期间的副本由 resume 带上，这里只更新在跑的任务。"""
        try:
            task_id = int(msg.get("task_id"))
        except (TypeError, ValueError):
            logger.warning("strategy_smc with invalid task_id: %s", msg)
            return
        runner = self.runners.get(task_id)
        if not runner or runner.done:
            logger.info("strategy_smc for unknown task %s ignored", task_id)
            return
        smc = msg.get("smc") if isinstance(msg.get("smc"), dict) else {}
        if not runner.apply_smc(smc):
            logger.warning("task %s refused strategy_smc", task_id)

    async def _close_orphan_strategy(self, ws, task_id: int, msg: dict) -> None:
        """无本地监控时按魔术号平仓并撤挂单，回报结果供服务端收口。"""
        try:
            magic = int(msg.get("magic"))
        except (TypeError, ValueError):
            logger.info("strategy_stop for unknown task %s without magic, ignored", task_id)
            return
        try:
            res = await self._exec(self.mt5.close_by_magic, magic)
        except Exception as e:  # noqa: BLE001
            logger.warning("strategy_stop close by magic %s failed: %s", magic, e)
            return
        closed = int(res.get("closed") or 0)
        logger.warning(
            "strategy task %s has no local runner, closed %d position(s) and "
            "cancelled %d order(s) by magic %s",
            task_id, closed, int(res.get("cancelled") or 0), magic,
        )
        realized = 0.0
        try:
            if hasattr(self.mt5, "realized_profit_by_magic"):
                # 孤儿收口没有精确任务起点，取最近一天成交汇总
                realized = float(
                    await self._exec(
                        self.mt5.realized_profit_by_magic, magic, time.time() - 86400,
                    )
                    or 0.0
                )
        except Exception:  # noqa: BLE001
            logger.debug("orphan realized_profit lookup failed", exc_info=True)
            realized = float(res.get("profit") or 0.0)
        order_profits: dict[str, float] = {}
        try:
            if hasattr(self.mt5, "realized_profit_by_position"):
                raw = await self._exec(
                    self.mt5.realized_profit_by_position, magic, time.time() - 86400,
                )
                for key, val in dict(raw or {}).items():
                    try:
                        ticket = int(key)
                        pl = round(float(val), 2)
                    except (TypeError, ValueError):
                        continue
                    if ticket > 0:
                        order_profits[str(ticket)] = pl
        except Exception:  # noqa: BLE001
            logger.debug("orphan order_profits lookup failed", exc_info=True)
        # 不带累计单量字段：服务端已有历史统计，这里回传 0 会把它覆盖掉
        payload = {
            "task_id": task_id,
            "magic": magic,
            "group_id": msg.get("group_id") or "",
            "signal_id": msg.get("signal_id") or "",
            "symbol": msg.get("symbol"),
            "status": "done" if res.get("success") else "failed",
            "reason": msg.get("reason") or "stop_command",
            "realized_profit": round(realized, 2),
        }
        if order_profits:
            payload["order_profits"] = order_profits
        await ws.send(json.dumps({
            "type": "strategy_finished",
            "data": payload,
        }))

    def _cancel_runners(self) -> None:
        """断线时取消本地监控循环；MT5 持仓保留，等重连后由服务端下发恢复。"""
        for runner in self.runners.values():
            runner.cancel()
        self.runners.clear()

    def _stop_all_strategy_runners(self, reason: str) -> None:
        """账户级全平前先停全部策略监控，避免平完仓网格/限价逻辑又补回来。"""
        for runner in list(self.runners.values()):
            if not runner.done:
                runner.request_stop(reason)

    async def _do_open(self, ws, msg: dict, recv_at: Optional[float] = None) -> None:
        """执行开仓并回报结果（带 signal_id/symbol 供服务端关联与释放锁）。

        recv_at：命令读到的时刻（节点本地时钟）。回报里带上 recv_at / order_at /
        filled_at 与两段耗时，服务端据此还原「命令→下单→成交」的时间线。
        """
        if recv_at is None:
            recv_at = time.time()
        acct = await self._exec(self.mt5.account_info)
        try:
            self._check_login(acct)
        except LoginMismatchError as e:
            await ws.send(json.dumps({
                "type": "trade_result",
                "data": {
                    "success": False,
                    "error": str(e),
                    "signal_id": msg.get("signal_id"),
                    "symbol": msg.get("symbol"),
                    "action": msg.get("action"),
                    "recv_at": round(recv_at, 6),
                },
            }))
            raise

        res = await self._exec(
            self.mt5.place_market_order,
            msg["symbol"], msg["action"], msg["volume"],
            msg.get("stop_loss"), msg.get("take_profit"),
            msg.get("comment", ""), msg.get("magic"),
        )
        res["signal_id"] = msg.get("signal_id")
        res.setdefault("symbol", msg.get("symbol"))
        # 下单时刻由 MT5 客户端在真正调 order_send 之前记下；取不到时退回当前时刻
        order_at = res.pop("_order_at", None) or time.time()
        filled_at = res.pop("_filled_at", None) or time.time()
        latency_marks.merge(res, latency_marks.build(
            recv_at=recv_at, order_at=order_at, filled_at=filled_at,
        ))
        await ws.send(json.dumps({"type": "trade_result", "data": res}))
        logger.info("open result: %s", res)

    async def _do_close(self, ws, msg: dict, recv_at: Optional[float] = None) -> None:
        """执行平仓（按订单/按品种/全平）并回报结果。"""
        if recv_at is None:
            recv_at = time.time()
        target = msg.get("close_target", "all")
        if target == "ticket" and msg.get("close_ticket"):
            res = await self._exec(self.mt5.close_ticket, msg["close_ticket"])
        elif target == "symbol" and msg.get("close_symbol"):
            res = await self._exec(self.mt5.close_symbol, msg["close_symbol"])
        else:
            # 全平是账户级清仓：先停监控再打单，与账户风控全平同一顺序
            self._stop_all_strategy_runners("manual_close_all")
            res = await self._exec(self.mt5.close_all)
        res["signal_id"] = msg.get("signal_id")
        res.setdefault("action", "CLOSE")
        res.setdefault("symbol", msg.get("close_symbol"))
        res["detail"] = self._close_detail(msg, res)
        # 平仓没有券商往返时刻可取（批量接口不逐笔记），只报收包时刻
        latency_marks.merge(res, latency_marks.build(recv_at=recv_at))
        await ws.send(json.dumps({"type": "trade_result", "data": res}))
        logger.info("close result: %s", res)

    async def _do_cancel_pending(self, ws, msg: dict) -> None:
        """按 ticket 撤掉一张未成交挂单（供分组限价监听把触发单从盘上拿掉）。"""
        req_id = str(msg.get("req_id") or "")
        raw_ticket = msg.get("ticket")
        data: dict = {"req_id": req_id, "ticket": raw_ticket, "success": False}
        try:
            ticket = int(raw_ticket)
        except (TypeError, ValueError):
            data["error"] = "缺少订单号"
        else:
            if ticket <= 0:
                data["error"] = "缺少订单号"
            else:
                canceller = getattr(self.mt5, "cancel_order", None)
                if canceller is None:
                    data["error"] = "节点不支持撤销挂单"
                else:
                    try:
                        res = dict(await self._exec(canceller, ticket) or {})
                    except Exception as e:  # noqa: BLE001
                        logger.warning("cancel pending %s failed: %s", ticket, e)
                        data["error"] = str(e)
                    else:
                        data.update(res)
                        data["ticket"] = ticket
                        data.setdefault("success", False)
        await ws.send(json.dumps({"type": "cancel_pending_result", "data": data}))
        logger.info("cancel pending result: %s", data)

    async def _do_cancel_pending_all(self, ws, msg: dict) -> None:
        """撤掉本节点上全部（或指定范围的）未成交挂单，不动持仓。

        回包字段与单张 `cancel_pending_result` 同风格：`cancelled` / `failed` / `remaining`，
        `remaining` 由节点侧撤完复读挂单簿给出，服务端复扫靠它判断是否还有残余。
        """
        req_id = str(msg.get("req_id") or "")
        scope = str(msg.get("scope") or "all")
        data: dict = {
            "req_id": req_id, "scope": scope, "success": False,
            "cancelled": 0, "failed": [], "remaining": 0, "results": [],
        }
        canceller = getattr(self.mt5, "cancel_pending_all", None)
        if canceller is None:
            data["error"] = "节点客户端版本过低，不支持批量撤销挂单"
        else:
            magics = msg.get("magics")
            want_magics = None
            if isinstance(magics, (list, tuple, set)):
                try:
                    want_magics = {int(m) for m in magics}
                except (TypeError, ValueError):
                    want_magics = None
            try:
                # _exec 只收位置参数；magics 走关键字位（cancel_pending_all 的签名是
                # (scope, *, magics)），故这里包一层 lambda 把关键字收进去。
                res = dict(
                    await self._exec(
                        lambda: canceller(scope, magics=want_magics),
                    )
                    or {}
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("cancel_pending_all failed: %s", e)
                data["error"] = str(e)
            else:
                data.update(res)
                data.setdefault("success", False)
        await ws.send(json.dumps({"type": "cancel_pending_all_result", "data": data}))
        logger.info("cancel_pending_all result: %s", data)

    async def _safe_market_probe(self, ws, msg: dict) -> None:
        """后台任务包装：探针异常不得变成未捕获 Task 异常。"""
        try:
            await self._do_market_probe(ws, msg)
        except Exception:  # noqa: BLE001
            logger.exception("market probe task failed")

    async def _do_market_probe(self, ws, msg: dict) -> None:
        """回传一段已收盘 K 线与当前报价（供后台趋势面板等只读视图）。

        纯读操作，不碰持仓也不下单。失败一律回一条带 error 的结果：让请求方立刻
        看到原因（品种不存在、历史未下载等），而不是干等到服务端超时。

        另附品种合约规格（`spec`），供后台把价格距离折算成金额（网格试算）。它是
        附加项：读不到只省略该字段，绝不升级成 error——同一条探针链路还担着 strategy
        的趋势风控，那边探针失败是 fail-closed 拦开仓的。
        """
        req_id = str(msg.get("req_id") or "")
        symbol = str(msg.get("symbol") or "").strip().upper()
        timeframe = str(msg.get("timeframe") or "M15").strip().upper()
        try:
            want_bars = int(msg.get("count") or 0) > 0
        except (TypeError, ValueError):
            want_bars = True
        count = probe_bar_limit(timeframe, msg.get("count")) if want_bars else 0

        data: dict = {"req_id": req_id, "symbol": symbol, "timeframe": timeframe}
        if not symbol:
            data["error"] = "缺少品种"
        else:
            try:
                bars = await self._exec(self.mt5.closed_bars, symbol, timeframe, count) \
                    if want_bars else []
                quotes = await self._exec(self.mt5.quotes, [symbol])
            except Exception as e:  # noqa: BLE001
                logger.warning("market probe failed for %s %s: %s", symbol, timeframe, e)
                data["error"] = f"读取行情失败：{e}"
            else:
                bars = list(bars or [])
                if want_bars and not bars:
                    data["error"] = (
                        f"{symbol} {timeframe} 无可用 K 线（品种不存在、周期无效或历史未下载）"
                    )
                else:
                    if want_bars:
                        data["bars"] = bars
                    data["quote"] = (quotes or {}).get(symbol) or {}
                # 合约规格与 K 线无关：只要品种读得到就带上。
                # 网格试算只要规格与报价，不看 K 线（不依赖 ATR），
                # 所以「不要 K 线」或「无 K 线」都不能把它一起拖掉。
                spec = await self._probe_symbol_spec(symbol)
                if spec:
                    data["spec"] = spec
        await ws.send(json.dumps({"type": "market_probe_result", "data": data}))

    async def _probe_symbol_spec(self, symbol: str) -> dict:
        """探针附带的合约规格；读不到返回空字典（调用方据此省略该字段）。"""
        try:
            return dict(await self._exec(self.mt5.symbol_spec, symbol) or {})
        except Exception as e:  # noqa: BLE001
            logger.debug("probe symbol spec failed for %s: %s", symbol, e)
            return {}

    @staticmethod
    def _close_detail(msg: dict, res: dict) -> str:
        target = msg.get("close_target", "all")
        ticket = res.get("ticket") or msg.get("close_ticket")
        symbol = res.get("symbol") or msg.get("close_symbol")
        closed = int(res.get("closed") or (1 if res.get("success") and target == "ticket" else 0))
        if target == "ticket" and ticket:
            parts = [f"订单 #{ticket}"]
            if symbol:
                parts.append(symbol)
            if res.get("volume"):
                parts.append(f"{res['volume']} 手")
            return " · ".join(parts)
        if target == "symbol" and symbol:
            return f"品种 {symbol}" + (f" · {closed} 笔" if closed > 1 else "")
        if target == "all":
            return f"全平 {closed} 笔"
        return ""


async def main() -> None:
    logger.info("node_client version %s", get_version())
    # 先占端口。prompt / connect 都会 initialize MT5，失败的第二次启动不能去碰终端。
    status_sock = None
    try:
        status_sock = bind_status_socket(
            settings.local_status_host, settings.local_status_port
        )
    except StatusPortBusy as e:
        logger.error("%s", e)
        raise SystemExit(1) from e
    try:
        try:
            creds = prompt_mt5_credentials()
        except FileNotFoundError as e:
            logger.error("%s", e)
            raise SystemExit(1) from e
        except Exception as e:
            from mt5_client import MT5Error

            if isinstance(e, MT5Error):
                logger.error("%s", e)
                raise SystemExit(1) from e
            raise
        await NodeClient(**creds).run(status_sock)
        status_sock = None
    finally:
        if status_sock is not None:
            status_sock.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("node stopped")
