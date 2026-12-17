"""运行期配置 API：区间过滤、全局节点令牌、Webhook token、趋势面板参数。

这些配置存于 Redis（运行期实时态），下发分发时即时读取生效。
节点令牌与趋势面板参数为持久化配置（MySQL/SQLite，见 system_settings）。

全部是全局配置：读写都仅管理员；唯一例外是趋势参数的读取（普通用户的趋势面板
要用它换算得分）。Webhook token 只给管理员——它同样能发 normal 信号。
"""
from fastapi import APIRouter, Depends, HTTPException, Request

from . import ai_entry_guard, persist, rules, sms_config, symbol_aliases, system_settings
from .connections import manager
from .deps import client_ip, get_current_admin, get_store, require_admin
from .models import (
    FeatureSwitchInfo,
    FeatureSwitchUpdate,
    NodeTokenInfo,
    SmsConfigOut,
    WebhookAuthInfo,
    WebhookAuthUpdate,
)
from .permissions import Principal
from .settings import settings
from .redis_store import RedisStore
from .sms_service import today_send_count

router = APIRouter(prefix="/api/config", tags=["config"])


async def push_watch_symbols_to_nodes(filters_cfg: dict) -> None:
    """把中控台 filters 品种列表推给所有在线节点，供其合并进观察报价列表。"""
    msg = {
        "type": "watch_symbols",
        "data": {"symbols": rules.filter_watch_symbols(filters_cfg)},
    }
    for node_id in manager.online_node_ids():
        await manager.send_to_node(node_id, msg)


async def push_symbol_groups_to_nodes(groups: dict) -> None:
    """把品种别名组推给所有在线节点；节点据此在本地券商代码里解析标的。"""
    msg = {
        "type": "symbol_groups",
        "data": groups,
    }
    for node_id in manager.online_node_ids():
        await manager.send_to_node(node_id, msg)


@router.get("/filters")
async def get_filters(store: RedisStore = Depends(get_store), _: Principal = Depends(require_admin)):
    return await store.get_filters()


@router.put("/filters")
async def set_filters(
    body: dict,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_admin),
):
    """设置多区间方向过滤（以品种为键的对象，结构见前端配置页说明）。

    关闭某品种「启用全局手数」时，若仍有节点将该品种手数策略设为「跟随中控台」，则拒收。

    另外校验每个品种下的 `ai_entry` 子块（AI 策略 tpl_1 的开仓准入）：
    这份配置直接决定真实交易，不能只靠前端兜底 —— 服务端必须拒收非法值。
    """
    nodes = await store.all_nodes()
    err = rules.validate_disable_global_lot(body or {}, nodes)
    if err:
        raise HTTPException(status_code=400, detail=err)
    ai_err = ai_entry_guard.validate_ai_entry_config(body or {})
    if ai_err:
        raise HTTPException(status_code=400, detail=ai_err)
    before = await store.get_filters()
    await store.set_filters(body)
    await push_watch_symbols_to_nodes(body)
    await persist.audit(
        p.username, "set_filters", None, None, "ok", client_ip(request),
        category="console", before=before or {}, after=body or {},
    )
    return body


# ----------------- 跨券商品种别名组 -----------------
@router.get("/symbol-groups")
async def get_symbol_groups(_: Principal = Depends(require_admin)):
    """读取跨券商品种别名组：groups = [{canonical, aliases}]。"""
    return symbol_aliases.export()


@router.put("/symbol-groups")
async def set_symbol_groups(
    body: dict,
    request: Request,
    p: Principal = Depends(require_admin),
):
    """保存品种别名组（管理员）。

    保存后刷新进程内缓存并推给在线节点；节点在下一次解析品种时按新配置
    选择自己券商的代码。已有粘性绑定不会被这次保存改写，避免持仓期间
    被切换到另一个代码。
    """
    before = symbol_aliases.export()
    try:
        saved = await symbol_aliases.save(body or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    await push_symbol_groups_to_nodes(saved)
    await persist.audit(
        p.username, "set_symbol_groups", None, None, "ok", client_ip(request),
        category="console", before=before, after=saved,
    )
    return saved


# ----------------- 全局节点接入令牌 -----------------
@router.get("/node-token", response_model=NodeTokenInfo)
async def get_node_token(
    store: RedisStore = Depends(get_store),
    _: Principal = Depends(require_admin),
):
    """获取当前全局节点接入令牌（所有节点共享）。"""
    token, updated_at = await system_settings.get_node_token(store)
    return NodeTokenInfo(token=token, updated_at=updated_at)


@router.post("/node-token/rotate", response_model=NodeTokenInfo)
async def rotate_node_token(
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_admin),
):
    """重置全局节点接入令牌：旧令牌立即失效，所有节点需要更新 .env 后重连。"""
    token, updated_at = await system_settings.rotate_node_token(store)
    await persist.audit(
        p.username, "rotate_node_token", None, None, "ok", client_ip(request), category="system",
    )
    return NodeTokenInfo(token=token, updated_at=updated_at)


@router.get("/webhook-auth", response_model=WebhookAuthInfo)
async def get_webhook_auth(
    store: RedisStore = Depends(get_store),
    _: Principal = Depends(require_admin),
):
    """读取 Webhook 鉴权开关与共享 token，供中控台把 token 写进可复制的信号 JSON。"""
    enabled = await system_settings.is_webhook_auth_enabled(store)
    return WebhookAuthInfo(enabled=enabled, token=settings.auth_token or "")


@router.put("/webhook-auth", response_model=WebhookAuthInfo)
async def set_webhook_auth(
    body: WebhookAuthUpdate,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_admin),
):
    """保存 Webhook token 校验开关。关闭后 /webhook 不再校验 AUTH_TOKEN。"""
    before = await system_settings.is_webhook_auth_enabled(store)
    enabled = await system_settings.set_webhook_auth_enabled(store, body.enabled)
    await persist.audit(
        p.username, "set_webhook_auth", None, {"enabled": enabled}, "ok", client_ip(request),
        category="console", before={"enabled": before}, after={"enabled": enabled},
    )
    return WebhookAuthInfo(enabled=enabled, token=settings.auth_token or "")


# ----------------- 指定价加仓「下发即消费」开关 -----------------
@router.get("/consume-price-level", response_model=FeatureSwitchInfo)
async def get_consume_price_level(
    store: RedisStore = Depends(get_store),
    _: Principal = Depends(require_admin),
):
    """读取「指定价下发一次即消费」开关。

    开启：指定价加仓档位交付给节点一次后，自动从配置里摘除（一次生效）。
    关闭：指定价档位一直留在配置里，每次下发都会带上。
    """
    enabled = await system_settings.is_consume_price_level_enabled(store)
    return FeatureSwitchInfo(enabled=enabled)


@router.put("/consume-price-level", response_model=FeatureSwitchInfo)
async def set_consume_price_level(
    body: FeatureSwitchUpdate,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_admin),
):
    """保存「指定价下发一次即消费」开关；立即生效，无需重启、无需发版。"""
    before = await system_settings.is_consume_price_level_enabled(store)
    enabled = await system_settings.set_consume_price_level_enabled(store, body.enabled)
    await persist.audit(
        p.username, "set_consume_price_level", None, {"enabled": enabled}, "ok",
        client_ip(request), category="console",
        before={"enabled": before}, after={"enabled": enabled},
    )
    return FeatureSwitchInfo(enabled=enabled)


# ----------------- 趋势面板参数（全局共享，不分节点/币种）-----------------
@router.get("/trend")
async def get_trend_config(_: str = Depends(get_current_admin)):
    """获取全局趋势面板参数（EMA/RSI 周期、权重、阈值等）。"""
    return await system_settings.get_trend_config()


@router.put("/trend")
async def set_trend_config(
    body: dict,
    request: Request,
    p: Principal = Depends(require_admin),
):
    """保存全局趋势面板参数；越界值会被夹回合法区间。"""
    before = await system_settings.get_trend_config()
    after = await system_settings.set_trend_config(body or {})
    await persist.audit(
        p.username, "set_trend_config", None, None, "ok", client_ip(request),
        category="console", before=before, after=after,
    )
    return after


# ----------------- 短信服务配置（手机号注册 / 验证码登录）-----------------
@router.get("/sms", response_model=SmsConfigOut)
async def get_sms_config(
    store: RedisStore = Depends(get_store),
    _: Principal = Depends(require_admin),
):
    """读取短信配置。**密钥永不回显**，只回显「是否已注入」。"""
    cfg = await sms_config.get_sms_config()
    return SmsConfigOut(
        **cfg,
        today_sent=await today_send_count(store),
        credentials_present=sms_config.has_credentials(),
    )


@router.put("/sms", response_model=SmsConfigOut)
async def set_sms_config(
    body: dict,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_admin),
):
    """保存短信配置（开关 / 签名 / 模板 / 限频阈值 / 是否需要审核）。

    开关随时可切：出故障把 enabled 置 false，所有短信接口立刻 404，前端自动
    隐藏验证码入口 —— 一键止血，不用重启。
    """
    before = await sms_config.get_sms_config()
    after = await sms_config.set_sms_config(body or {})
    await persist.audit(
        p.username, "set_sms_config", None, None, "ok", client_ip(request),
        category="system", before=before, after=after,
    )
    return SmsConfigOut(
        **after,
        today_sent=await today_send_count(store),
        credentials_present=sms_config.has_credentials(),
    )
