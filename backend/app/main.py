"""FastAPI 应用入口。

在 lifespan 中完成装配：建表 -> 连接 Redis -> 预热节点缓存 -> 权限种子 -> 启动轮询 worker。
路由划分：登录 / 用户与角色 / Webhook / 节点 WS 网关 / 节点管理 / 配置 / 账户 / 平仓 / 后台 WS。
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import (
    ai_channel_api,
    accounts,
    admin_ws,
    ai_follow_api,
    audit_api,
    auth,
    client_version_api,
    close,
    config_api,
    console_api,
    deals_api,
    events,
    follow_api,
    follow_channel_api,
    follow_review_api,
    grid_sizing_api,
    group_persist,
    group_service,
    groups,
    news_api,
    node_deletion_jobs,
    node_service,
    node_dashboard_api,
    nodes,
    order_presets_api,
    pending_api,
    phone_auth,
    phone_rebind,
    rbac_service,
    roles_api,
    signal_center_api,
    strategies,
    strategy_service,
    symbol_aliases,
    system_settings,
    trading_api,
    trend_api,
    user_review_api,
    user_service,
    users_api,
    webhook,
    ws_gateway,
    twofa,
)
from .config import Config
from .connections import manager
from .db import engine, init_db
from .deal_agg import LeaderStatsAggregator
from .dispatcher import Dispatcher
from .economic_calendar import EconomicCalendarWorker
from .group_dispatcher import GroupDispatcher
from .poll_queue import PollWorker
from .redis_store import RedisStore
from .settings import settings
from .state import state

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("mt5hub")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动/关闭钩子：在此装配并回收所有共享资源。"""
    await init_db()
    await node_deletion_jobs.restore_pending_deletions()
    from .ai_application_store import migrate_legacy
    await migrate_legacy()
    from .follow_requests import migrate_legacy as migrate_follow_legacy
    await migrate_follow_legacy()
    store = RedisStore.from_url()
    try:
        await store.r.ping()
        logger.info("redis connected: %s", settings.redis_url)
    except Exception as e:  # noqa: BLE001
        # Redis 不可用时仍允许启动（降级），但实时态能力会受影响
        logger.warning("redis ping failed (%s) — running degraded", e)
    count = await node_service.warm_cache(store)
    logger.info("warmed %d node(s) into cache", count)
    group_count = await group_service.warm_cache(store)
    logger.info("warmed %d group(s) into cache", group_count)
    strategy_count = await strategy_service.warm_cache(store)
    logger.info("warmed %d strateg(y/ies) into cache", strategy_count)
    # Redis 是易失的：重启后按库里未收口的子任务重建组内节点占位，
    # 否则同一分组内的同一节点会在策略仍在跑时又接收新的信号。
    busy = await group_persist.active_node_locks()
    for lock in busy:
        await store.set_group_node_busy(
            lock["group_id"], lock["node_id"],
            str(lock["dispatch_id"]), Config.NODE_BUSY_TTL,
        )
    if busy:
        logger.info("restored %d group-node busy marker(s)", len(busy))
    await user_service.seed_default_admin(store)
    await rbac_service.seed_rbac()
    # 后台推送按事件所属节点 / 分组的所有者过滤，归属从 Redis 缓存里取
    manager.owner_resolver = lambda resource: rbac_service.resolve_owner(store, resource)
    # 保证全局节点接入令牌存在；首次启动自动生成（管理员可在「账户设置」页面查看/重置）
    token = await system_settings.ensure_node_token(store)
    logger.info("global node token ready (length=%d)", len(token))
    groups = await symbol_aliases.load()
    logger.info(
        "symbol alias groups loaded (%d group(s))", len(groups.get("groups") or []),
    )

    state.store = store
    state.dispatcher = Dispatcher(store)
    state.group_dispatcher = GroupDispatcher(store)
    state.poll_worker = PollWorker(store, state.dispatcher)
    state.poll_worker.start()
    # 财经日历抓取 worker：拉 ForexFactory 公开日历落 economic_event 表，
    # 供「财经日历黑名单」判定使用。拉不到数据时保留上次数据，不阻断交易。
    # 测试环境关掉（ECONOMIC_CALENDAR_ENABLED=false）：抓取走外网，
    # 会拖慢用例并可能被对方限流。
    if settings.economic_calendar_enabled:
        state.calendar_worker = EconomicCalendarWorker(
            interval=settings.economic_calendar_interval,
        )
        state.calendar_worker.start()
    else:
        logger.info("economic calendar worker disabled by configuration")
    # 带单员绩效预聚合：后台把「所有带单员 × 四个窗口」的绩效算好写 Redis，
    # 列表接口只读缓存（未命中不回源查库，延迟恒定）。
    state.leader_stats_agg = LeaderStatsAggregator(store)
    state.leader_stats_agg.start()
    logger.info("MT5 hub ready")
    try:
        yield
    finally:
        # 优雅关闭：停止轮询 worker、断开 Redis、释放数据库连接池。
        # 连接池必须在本事件循环里释放：异步驱动的连接绑定在创建它的循环上，
        # 换个循环去 dispose 收不干净，会留下悬挂的连接与文件句柄。
        if state.poll_worker:
            await state.poll_worker.stop()
        if state.leader_stats_agg:
            await state.leader_stats_agg.stop()
        if state.calendar_worker:
            await state.calendar_worker.stop()
        await store.close()
        await engine.dispose()


app = FastAPI(title="MT5 Multi-Node Hub", version="0.1.0", lifespan=lifespan)
# 跨域：前后端同源部署时其实用不到；分离开发时放开（不带凭证）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,
)

# 注册所有路由
for r in (
    ai_channel_api.router,
    auth.router,
    phone_auth.router,
    phone_rebind.router,
    node_dashboard_api.router,
    twofa.router,
    users_api.router,
    user_review_api.router,
    roles_api.router,
    webhook.router,
    ws_gateway.router,
    nodes.router,
    trend_api.router,
    grid_sizing_api.router,
    groups.router,
    strategies.router,
    config_api.router,
    console_api.router,
    client_version_api.router,
    events.router,
    signal_center_api.router,
    audit_api.router,
    accounts.router,
    close.router,
    pending_api.router,
    admin_ws.router,
    trading_api.router,
    follow_api.router,
    follow_channel_api.router,
    follow_review_api.router,
    ai_follow_api.router,
    deals_api.router,
    news_api.router,
    news_api.admin_router,
    order_presets_api.router,
):
    app.include_router(r)


@app.get("/health")
async def health():
    """健康检查：供容器 HEALTHCHECK / 负载均衡探活使用。"""
    redis_ok = False
    if state.store:
        try:
            redis_ok = bool(await state.store.r.ping())
        except Exception:  # noqa: BLE001
            redis_ok = False
    return {
        "status": "ok",
        "redis": redis_ok,
        "online_nodes": len(manager.online_node_ids()),
    }


@app.get("/")
async def root():
    return {"service": "mt5-multi-node-hub", "docs": "/docs", "health": "/health"}
