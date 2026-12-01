"""节点客户端配置（从 .env 加载）。"""
import sys
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _env_file() -> str:
    """开发时用当前目录 .env；PyInstaller 打包后用 exe 同目录 .env。"""
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).parent / ".env")
    return ".env"


class NodeSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_env_file(), env_file_encoding="utf-8-sig", extra="ignore"
    )

    # 后端网关地址，生产经 nginx/TLS 走 wss://hub.example.com/ws/node
    manager_ws_url: str = "ws://localhost:8000/ws/node"
    node_token: str = ""  # 节点接入令牌；面板节点由后台签发每节点专属凭证
    # 面板通过进程环境注入，存在时只能复用此账号的已登录终端，禁止交互换号。
    dashboard_expected_mt5_login: int | None = Field(default=None, gt=0)

    mt5_mock: bool = False  # true 时用内存模拟，免装 MT5

    # 各类时间间隔（秒）
    heartbeat_interval: int = 15        # 心跳间隔
    account_report_interval: float = 5.0  # 账户上报间隔（支持小数，下限见 clamp）
    # 账本变化探测间隔（秒）：盯挂单集合，变了就立刻补报一份账户快照。
    # 主节点在 MT5 里撤单后，跟单节点要尽快收到撤单指令 —— 靠常规上报间隔
    # （5 秒）感知太慢，这里用亚秒级探测把延迟压到几百毫秒。
    #
    # 0.2 秒 = 每秒 5 次「只读挂单集合」的 MT5 调用，开销可接受；
    # 再往下调收益递减（IPC 本身有几十毫秒耗时），且会挤占 MT5 执行器。
    books_watch_interval: float = 0.2
    reconnect_min: int = 2              # 重连退避下限
    reconnect_max: int = 30             # 重连退避上限
    auth_timeout: int = 10             # 等待 auth_ok 的超时

    # 交易相关
    watch_symbols: str = "XAUUSD,EURUSD,GBPUSD,USDJPY,US30,US100"  # 观察列表（上报报价）
    default_slippage: int = 20          # 默认滑点
    default_magic: int = 20240615       # 默认魔术号

    # 策略监控事件总线（MT5 无推送接口，事件由统一采样生成，见 market_hub.py）
    strategy_sample_interval: float = 0.5   # 采样间隔，决定事件延迟上限
    strategy_idle_interval: float = 5.0     # 无变化时的保活事件间隔
    strategy_empty_confirm: int = 2         # 判定持仓已全平所需的连续确认轮数

    # 终端看门狗：MT5 被关掉再打开后，节点自己重新附着上去（免重启节点）
    terminal_watch_enabled: bool = True     # 关掉后节点不再自动重新附着终端
    terminal_watch_interval: float = 2.0    # 探测间隔（秒）
    terminal_watch_confirm: int = 3         # 连续几轮读不到才判终端已死
    terminal_reconnect_min: float = 3.0     # 重连退避下限（秒）
    terminal_reconnect_max: float = 60.0    # 重连退避上限（秒）

    log_level: str = "INFO"

    # 历史成交采集（订单历史 / 带单绩效 / 概览盈亏统计的数据源）
    deals_sync_enabled: bool = True     # 关闭后节点不再上报成交
    deals_sync_interval: float = 60.0   # 采集间隔（秒）
    deals_batch_size: int = 500         # 单次上报的成交条数上限
    deals_lookback_days: int = 7        # 首次运行回看天数（此前的成交一并补采）

    # 本机运维面板状态口（仅 loopback；PORT=0 关闭）
    local_status_host: str = "127.0.0.1"
    local_status_port: int = 0

    @property
    def watchlist(self) -> list[str]:
        """逗号分隔 -> 列表。"""
        return [s.strip() for s in self.watch_symbols.split(",") if s.strip()]


ACCOUNT_REPORT_INTERVAL_MIN = 0.05
ACCOUNT_REPORT_INTERVAL_DEFAULT = 5.0


def clamp_account_report_interval(value) -> float:
    """账户上报间隔（秒）：支持小数；空/非正回退默认 5，下限 0.05。"""
    try:
        n = float(value)
    except (TypeError, ValueError):
        n = ACCOUNT_REPORT_INTERVAL_DEFAULT
    if n <= 0:
        n = ACCOUNT_REPORT_INTERVAL_DEFAULT
    return max(ACCOUNT_REPORT_INTERVAL_MIN, n)


@lru_cache
def get_settings() -> NodeSettings:
    return NodeSettings()
