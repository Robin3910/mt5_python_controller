"""运行期 / 基础设施配置，从环境变量(.env)加载。

与 `config.py` 分离：让纯逻辑（解析器、分发规则）能在不加载配置/Web 栈的情况下导入。
"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # —— 基础设施 ——
    redis_url: str = "redis://localhost:6379/0"
    # Redis 连接池上限。redis-py 默认只有 100，单进程 uvicorn 下并发一高
    # （如 /api/nodes 用 asyncio.gather 一次性为每个节点取账户快照）就会被打满，
    # 抛 MaxConnectionsError 变成 500。这里显式放大并允许用环境变量调整。
    redis_max_connections: int = 500
    # 空闲连接健康探测间隔（秒）：定期 ping，及时回收被服务端断开的死连接，
    # 避免连接长期挂在池里占用配额。0 表示关闭。
    redis_health_check_interval: int = 30
    # 进程内「集合类」缓存的 TTL（秒）。
    #
    # 背景：账户快照每 5 秒上报一次，每个在线节点都会触发 limit_watch /
    # leader_close_sync 去读「全部分组」「全部策略」「带单节点反向索引」。
    # 这些都是**全局集合**（Redis 里只有几十个 key、总共几百 KB），却会被
    # 高频重复拉取，线上实测 Redis 每秒向 backend 回吐 10MB —— 数据量微不足道，
    # 全是重复读取。
    #
    # 这些集合本身几乎不变（分组/策略是人工配置的），所以在进程内缓存一小会儿
    # 是安全的。写入路径（cache_group / delete_group / cache_strategy / …）
    # 会主动失效缓存，所以「改了分组最多 TTL 秒后生效」。
    #
    # 0 表示关闭进程内缓存（每次都真读 Redis），用于排查问题。
    redis_collection_cache_ttl: float = 2.0
    # 本地开发默认用 SQLite，免装 MySQL 即可运行；
    # 生产通过环境变量设置 MYSQL_DSN=mysql+asyncmy://user:pwd@host:3306/db（见 docker .env）。
    mysql_dsn: str = "sqlite+aiosqlite:///./mt5hub.db"

    # —— Webhook 鉴权（与参考仓库一致）——
    enable_auth: bool = True            # 未在配置页保存过时，是否校验 Webhook token（默认开启）
    auth_token: str = ""                # Webhook 共享 token
    enable_ip_whitelist: bool = False   # 是否启用 IP 白名单
    whitelisted_ips: str = ""           # 逗号分隔的 IP 列表

    # —— 后台管理登录 ——
    jwt_secret: str = "change_me"
    jwt_expire_minutes: int = 720
    admin_user: str = "admin"
    admin_password: str = "admin123"

    # —— 阿里云短信认证（号码认证服务 PNVS / 短信认证）——
    # 只放密钥，不放签名与模板（那两项在 sms_config 里，运维可在配置页改）。
    # 生产环境用 K8s Secret / 密钥管理服务注入，**不入 .env 文件、不进仓库**。
    aliyun_access_key_id: str = ""
    aliyun_access_key_secret: str = ""
    # 阿里云验证码 2.0 的加密密钥（ekey，Base64 编码的 32 字节 AES 密钥）。
    # 用于「加密模式」：服务端动态生成 EncryptedSceneId，防 SceneId 泄露被
    # 他人盗用本账号的验证码额度。留空 = 不启用加密模式。
    # 与 AccessKey 一样是密钥，走 env 注入，不进 DB、不进仓库。
    aliyun_captcha_ekey: str = ""
    # 验证码哈希用的服务端盐（与 jwt_secret 独立）：改它会让存量验证码全部失效
    sms_code_salt: str = ""

    # —— WebSocket / 各类时间间隔（秒）——
    heartbeat_interval: int = 30        # 下发给节点的心跳间隔
    online_ttl: int = 90                # 在线标记的过期时间（超过即判离线）
    account_report_interval: int = 5    # 期望的账户上报间隔
    auth_first_packet_timeout: int = 5  # 节点首包鉴权超时

    # —— 分发 ——
    position_scope: str = "symbol"      # 持仓判定范围：symbol（按品种）/ account（按账户）
    dispatch_mode: str = "sync"         # 分发模式：sync（全员同步）/ poll（轮询领取）
    poll_ack_timeout: int = 15          # 轮询模式单节点回报超时
    poll_max_retry: int = 3             # 轮询模式单节点最大重试次数
    dedup_window: int = 5               # 信号去重窗口（秒）

    # —— 指定价加仓「下发即消费」开关 ——
    # AI 智能加仓策略（tpl_1）的指定价加仓档位，交付给节点一次后自动从配置里
    # 摘除（一次生效）。本开关用于在不改代码、不发版的前提下随时关掉该行为：
    # 关闭后指定价档位会一直留在配置里，每次下发都会带上。
    # 配置页保存过则以数据库为准（见 system_settings），否则用本环境变量。
    consume_price_level_enabled: bool = True

    # —— 客户端版本管理 ——
    # 安装包落盘目录；Docker 部署必须挂卷持久化，否则重建镜像后已上传的包会丢
    client_package_dir: str = "./data/client_packages"
    client_package_max_mb: int = 300    # 单个安装包大小上限，超出即拒收

    # —— 财经日历（新闻黑名单）——
    # 是否启用日历定时抓取。关掉后不启动 worker（判定层照常工作，
    # 只是没有新数据进来）。**测试环境必须关掉**：抓取走外网，
    # 会拖慢用例并可能被对方限流（429）。
    economic_calendar_enabled: bool = True
    deepseek_api_key: str = ""
    # 抓取周期（秒）。默认 30 分钟。
    economic_calendar_interval: int = 1800

    log_level: str = "INFO"

    @property
    def whitelist(self) -> list[str]:
        """把逗号分隔的白名单字符串切成列表。"""
        return [ip.strip() for ip in self.whitelisted_ips.split(",") if ip.strip()]


@lru_cache
def get_settings() -> Settings:
    """单例：进程内只解析一次环境变量。"""
    return Settings()


settings = get_settings()
