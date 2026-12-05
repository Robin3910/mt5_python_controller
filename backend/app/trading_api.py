"""交易页一键触发 API。

复用 /webhook 的解析与分发流程，针对主节点触发三种开仓策略（市价/限价/网格）。
首次触发按 (strategy_type, username, mt5_login) 自动创建专属分组+策略并把主
节点加入成员；后续复用。每次只触发一笔信号，不修改任何已有分发链路。
"""
from __future__ import annotations

import logging
from copy import deepcopy
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, PositiveInt

from . import (
    group_persist,
    group_rules,
    group_service,
    permissions,
    persist,
    strategy_service,
    webhook,
)
from .close import send_manual_close
from .connections import manager
from .deps import (
    client_ip,
    get_dispatcher,
    get_group_dispatcher,
    get_principal,
    get_store,
    require_menu,
)
from .dispatcher import Dispatcher
from .group_dispatcher import GroupDispatcher
from .models import (
    CloseRequest,
    GroupCreate,
    GroupSignalTaskRecord,
    GroupUpdate,
    QuickTriggerRequest,
    QuickTriggerResult,
    StrategyCreate,
    StrategyUpdate,
    StrategyRule,
)
from .permissions import MENU_TRADING, Principal
from .redis_store import RedisStore
from .strategy_templates import (
    TEMPLATE_2_ID,
    TEMPLATE_3_ID,
    default_grid_rule,
    default_risk_sized_rule,
)
from .webhook import process_signal

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/trading", tags=["trading"])

# 主节点不在线 / 不存在 / 非主 / 跨 owner —— 归一错误信息
_PRIMARY_NOT_FOUND = "主节点不存在或未启用"
_PRIMARY_OFFLINE = "主节点不在线"
_PRIMARY_NOT_OWNED = "主节点不属于当前用户"


def _group_name(strategy_type: str, username: str, login: int, symbol: str) -> str:
    """专属分组/策略名：(策略类型-用户名-MT5 登录号-品种)。

    symbol 纳入命名 key 后，同一主节点在不同品种下会生成独立的 group+strategy，
    避免品种被静默覆盖。
    """
    return f"{strategy_type}-{username}-{int(login)}-{symbol}"


async def _find_group_by_name(
    store: RedisStore, name: str, *, owner_user_id: Optional[int],
) -> Optional[dict]:
    """在 Redis 缓存里按名称找分组（按 owner 隔离）。"""
    for g in await store.all_groups():
        if g.get("name") != name:
            continue
        if permissions.same_owner(g.get("owner_user_id"), owner_user_id):
            return g
    return None


async def _find_strategy_by_name(
    store: RedisStore, name: str, *, owner_user_id: Optional[int],
) -> Optional[dict]:
    """在 Redis 缓存里按名称找策略（按 owner 隔离）。"""
    for s in await store.all_strategies():
        if s.get("name") != name:
            continue
        if permissions.same_owner(s.get("owner_user_id"), owner_user_id):
            return s
    return None


def _group_strategy_type(strategy: dict) -> str:
    """从策略快照推断开仓方式（trend_market / trend_limit / grid / ai）。

    与「一键触发」的三种开仓方式同名同义；判不出来返回空串。
    """
    from .strategy_templates import opening_method_from_snapshot

    return opening_method_from_snapshot(strategy) or ""


async def _find_group_by_semantics(
    store: RedisStore, *,
    owner_user_id: Optional[int],
    strategy_type: str,
    symbol: str,
    node_id: str,
) -> Optional[dict]:
    """按语义找「可复用的分组」：owner + 开仓方式 + 品种 + 含当前主节点。

    为什么需要它：分组名里带了主节点的 MT5 登录号
    （trend_market-alice-10023-XAUUSD），主节点从 A 换成 C 后名字就变了。
    若还按名字找，C 的第一次触发会另建一个分组 → 同一套策略出现两个平行分组，
    跟单员挂在旧分组上，新分组没人跟，带单被劈成两份。

    这里按「语义」找：owner 名下、绑定策略的开仓方式与品种一致、
    且成员里含当前主节点（= 带单源分组）的那个分组，直接复用它的分组与策略。

    只复用「交易页自动创建」那一族分组（名字以 "<开仓方式>-" 开头）：
    用户手工建的分组不该被一键触发「接管」，否则会改变手工分组的用途。
    """
    want_symbol = (symbol or "").strip().upper()
    prefix = f"{strategy_type}-"
    for g in await store.all_groups():
        if not permissions.same_owner(g.get("owner_user_id"), owner_user_id):
            continue
        if not str(g.get("name") or "").startswith(prefix):
            continue
        members = g.get("members") or []
        if not any(m.get("node_id") == node_id for m in members):
            continue
        sid = g.get("strategy_id")
        if not sid:
            continue
        strategy = await store.get_strategy(sid)
        if not strategy:
            continue
        if _group_strategy_type(strategy) != strategy_type:
            continue
        if (strategy.get("symbol") or "").strip().upper() != want_symbol:
            continue
        return g
    return None


def _build_default_rules(strategy_type: str) -> tuple[str, list[dict]]:
    """返回 (template_id, rules)，复用模版默认参数。"""
    if strategy_type == "trend_market":
        rule = deepcopy(default_risk_sized_rule().to_dict())
        rule["entry_mode"] = "market"
        return TEMPLATE_2_ID, [rule]
    if strategy_type == "trend_limit":
        rule = deepcopy(default_risk_sized_rule().to_dict())
        rule["entry_mode"] = "limit"
        return TEMPLATE_2_ID, [rule]
    if strategy_type == "grid":
        rule = deepcopy(default_grid_rule().to_dict())
        return TEMPLATE_3_ID, [rule]
    raise ValueError(f"未知策略类型：{strategy_type}")


_STRATEGY_TYPE_LABEL = {
    "trend_market": "市价开仓",
    "trend_limit": "限价开仓",
    "grid": "智能吸筹",
}


def _expected_template_id(strategy_type: str) -> str:
    """开仓方式 → 应绑定的策略模版 ID。

    市价 / 限价 → 模版2（以损定量）；网格 → 模版3（网格交易）。
    与 strategy_templates.TEMPLATE_RULE_TYPES 一致。
    """
    if strategy_type == "grid":
        return TEMPLATE_3_ID
    return TEMPLATE_2_ID


def _apply_grid_params(rule: dict, body: "QuickTriggerRequest") -> None:
    """把请求里的网格详情写进 rule dict。已存在的策略走 update_strategy 时复用。

    必填：price_lower / price_upper / grid_count / grid_mode / grid_side / lot_per_grid。
    可选：trigger_price / stop_loss / stop_profit / trailing_up / assist_max_loss。
    几何位置与方向的对应：
      grid_side=long：stop_loss → stop_lower、stop_profit → stop_upper
      grid_side=short：stop_loss → stop_upper、stop_profit → stop_lower
    最终写入落库字段是 stop_lower / stop_upper，由 normalize_rule 校验几何合法性。
    """
    if body.grid_mode:
        rule["grid_mode"] = body.grid_mode
    if body.grid_side:
        rule["grid_side"] = body.grid_side
    if body.price_lower is not None:
        rule["price_lower"] = float(body.price_lower)
    if body.price_upper is not None:
        rule["price_upper"] = float(body.price_upper)
    if body.grid_count is not None:
        rule["grid_count"] = int(body.grid_count)
    if body.lot_per_grid is not None:
        rule["lot_per_grid"] = float(body.lot_per_grid)
    if body.trigger_price is not None:
        rule["trigger_price"] = float(body.trigger_price)
    if body.trailing_up is not None:
        rule["trailing_up"] = bool(body.trailing_up)
    if body.assist_max_loss is not None:
        rule["assist_max_loss"] = float(body.assist_max_loss)
    # 止损 / 止盈按方向映射到 stop_lower / stop_upper。
    # 暂存到辅助字段，让 normalize_rule 不被这一层逻辑污染（后端只认 stop_lower/upper）
    if body.stop_loss is not None or body.stop_profit is not None:
        side = (body.grid_side or rule.get("grid_side") or "long").lower()
        # 把语义化字段暂存到 _stop_sl_buy 等临时键，下方再读
        if body.stop_loss is not None:
            rule["_stop_loss_input"] = float(body.stop_loss)
        if body.stop_profit is not None:
            rule["_stop_profit_input"] = float(body.stop_profit)
        rule["_grid_side_input"] = side
        if body.stop_loss is not None:
            target = "stop_lower" if side == "long" else "stop_upper"
            rule[target] = float(body.stop_loss)
        if body.stop_profit is not None:
            target = "stop_upper" if side == "long" else "stop_lower"
            rule[target] = float(body.stop_profit)


def _infer_trend_action(
    strategy_type: str,
    *,
    entry_price: float,
    stop_loss: float,
    current_price: float,
) -> str:
    """趋势策略方向自动判断：BUY/SELL。"""
    ref = current_price if strategy_type == "trend_market" else entry_price
    if ref <= 0 or stop_loss <= 0:
        raise ValueError("止损价必须大于 0")
    if ref > stop_loss:
        return "BUY"
    if ref < stop_loss:
        return "SELL"
    raise ValueError("入场价与止损价相同，无法判断方向")


def _quote_mid(account: dict, symbol: str) -> float:
    """从节点账户快照取品种的中间价；缺失则 0。"""
    quotes = (account or {}).get("quotes") or {}
    q = quotes.get(symbol) or {}
    mid = q.get("mid")
    if mid is not None and mid > 0:
        return float(mid)
    prices = (account or {}).get("prices") or {}
    p = prices.get(symbol)
    if p is not None and p > 0:
        return float(p)
    return 0.0


def _as_int(value: object) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _as_magic(value: object) -> Optional[int]:
    """魔术号统一成 int。快照里偶发字符串，和子任务行的 int 直接 == 会对不上。"""
    magic = _as_int(value)
    return magic or None


async def _ensure_member(store: RedisStore, group: dict, node_id: str) -> None:
    """保证主节点是分组成员；缺则补。"""
    members = group.get("members") or []
    if any(m.get("node_id") == node_id for m in members):
        return
    new_ids = [m.get("node_id") for m in members if m.get("node_id")] + [node_id]
    await group_service.update_group(
        store, group["group_id"],
        GroupUpdate(node_ids=new_ids),
    )


class TaskPositionsClose(BaseModel):
    node_id: str
    symbol: str = Field(min_length=1)
    magic: PositiveInt
    tickets: list[PositiveInt] = Field(min_length=1)


@router.post("/task-positions/close")
async def close_task_positions(
    body: TaskPositionsClose, request: Request, store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_menu(MENU_TRADING)),
):
    node = await store.get_node(body.node_id)
    if not node or not node.get("is_primary") or not node.get("enabled", True):
        raise HTTPException(404, detail=_PRIMARY_NOT_FOUND)
    if not permissions.same_owner(p.user_id, node.get("owner_user_id")):
        raise HTTPException(404, detail=_PRIMARY_NOT_FOUND)
    if not manager.is_node_online(body.node_id):
        raise HTTPException(409, detail=_PRIMARY_OFFLINE)
    metadata = await group_persist.strategy_metadata_by_magic(body.node_id, {body.magic})
    template_id, method = metadata.get(body.magic, (None, None))
    if not (template_id or method):
        raise HTTPException(409, detail="该持仓无法归属到当前交易任务，请刷新后重试")
    account = await store.get_account(body.node_id) or {}
    live = {
        ticket
        for pos in account.get("positions") or []
        if pos.get("symbol") == body.symbol and _as_magic(pos.get("magic")) == body.magic
        for ticket in (_as_int(pos.get("ticket")),)
        if ticket and ticket > 0
    }
    tickets = list(dict.fromkeys(body.tickets))
    if not live.issuperset(tickets):
        raise HTTPException(409, detail="任务持仓已变化，请核对后重新确认")
    failed = []
    for ticket in tickets:
        if not await send_manual_close(body.node_id, CloseRequest(target="ticket", ticket=ticket)):
            failed.append(ticket)
    sent = len(tickets) - len(failed)
    result = {"sent": sent, "failed": failed}
    status = "ok" if not failed else "partial" if sent else "failed"
    await persist.audit(
        p.username, "close_trading_task_positions", body.node_id, body.model_dump(),
        status, client_ip(request),
        category="node", after=result,
    )
    return result


@router.get("/pending-task", response_model=GroupSignalTaskRecord)
async def pending_task(
    node_id: str, ticket: int,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_menu(MENU_TRADING)),
):
    node = await store.get_node(node_id)
    if not node or not node.get("is_primary") or not permissions.same_owner(p.user_id, node.get("owner_user_id")):
        raise HTTPException(404, detail=_PRIMARY_NOT_FOUND)
    account = await store.get_account(node_id) or {}
    order = next((o for o in account.get("orders") or [] if o.get("ticket") == ticket), None)
    order_magic = _as_magic(order.get("magic") if order else None)
    if not order or order_magic is None:
        raise HTTPException(404, detail="该挂单已离场或没有策略魔术号")
    matches = [
        s for s in await group_persist.active_subtasks_for_node(node_id)
        if _as_magic(s.get("magic")) == order_magic
    ]
    # 节点下单会把 XAUUSD 解析成券商名 XAUUSDm，子任务仍记信号品种。
    if len(matches) != 1 or not group_rules.symbol_match(matches[0].get("symbol"), order.get("symbol")):
        raise HTTPException(409, detail="无法唯一匹配该挂单的运行中策略任务")
    sub = matches[0]
    group = await store.get_group(sub["group_id"])
    if not group or not permissions.same_owner(p.user_id, group.get("owner_user_id")):
        raise HTTPException(404, detail="没有可停止的本人策略任务")
    page = await group_persist.recent_group_signals(sub["group_id"], signal_id=sub["signal_id"], status="active")
    task = next((row for row in page["items"] if row["task_id"] == sub["task_id"]), None)
    if not task:
        raise HTTPException(409, detail="策略任务已结束，请刷新挂单")
    return task


@router.post("/quick-trigger", response_model=QuickTriggerResult)
async def quick_trigger(
    body: QuickTriggerRequest,
    request: Request,
    store: RedisStore = Depends(get_store),
    dispatcher: Dispatcher = Depends(get_dispatcher),
    group_dispatcher: GroupDispatcher = Depends(get_group_dispatcher),
    p: Principal = Depends(require_menu(MENU_TRADING)),
):
    """交易页一键触发：找/创建专属策略+分组，调 webhook.process_signal 走 strategy 链路。"""
    # 1. 主节点校验
    node = await store.get_node(body.node_id)
    if not node or not node.get("is_primary") or not node.get("enabled", True):
        raise HTTPException(status_code=400, detail=_PRIMARY_NOT_FOUND)
    if not permissions.same_owner(p.user_id, node.get("owner_user_id")):
        raise HTTPException(status_code=403, detail=_PRIMARY_NOT_OWNED)
    if not manager.is_node_online(body.node_id):
        raise HTTPException(status_code=400, detail=_PRIMARY_OFFLINE)

    owner = permissions.normalize_owner(node.get("owner_user_id"))
    login = int(node.get("mt5_login") or 0)
    if login <= 0:
        raise HTTPException(status_code=400, detail="主节点未绑定 MT5 登录号")

    # 2. 限价模式必填入场价
    if body.strategy_type == "trend_limit" and not (body.entry_price and body.entry_price > 0):
        raise HTTPException(status_code=400, detail="限价开仓必须填写入场价")

    # 3. 网格需要方向
    grid_direction: Optional[str] = None
    if body.strategy_type == "grid":
        d = (body.direction or "all").lower()
        if d not in ("all", "buy", "sell"):
            raise HTTPException(status_code=400, detail="网格方向必须是 all/buy/sell")
        grid_direction = d
        # 网格详情必填校验（区间、网格数、每格手数必须给）
        if body.price_lower is None or body.price_lower <= 0:
            raise HTTPException(status_code=400, detail="网格开仓必须填写区间下限")
        if body.price_upper is None or body.price_upper <= 0:
            raise HTTPException(status_code=400, detail="网格开仓必须填写区间上限")
        if body.price_upper <= body.price_lower:
            raise HTTPException(status_code=400, detail="网格区间上限须大于下限")
        if body.grid_count is None or body.grid_count < 2:
            raise HTTPException(status_code=400, detail="网格数量需 ≥ 2")
        if body.lot_per_grid is None or body.lot_per_grid <= 0:
            raise HTTPException(status_code=400, detail="网格每格手数必须大于 0")
        if body.grid_mode and body.grid_mode not in ("arithmetic", "geometric"):
            raise HTTPException(status_code=400, detail="网格模式必须是 arithmetic / geometric")
        if body.grid_side and body.grid_side not in ("long", "short"):
            raise HTTPException(status_code=400, detail="网格方向必须是 long / short")

    name = _group_name(body.strategy_type, p.username, login, body.symbol)

    # 4. 找/建策略
    #
    # 先按「语义」找可复用的分组（owner + 开仓方式 + 品种 + 含当前主节点）。
    # 主节点从 A 换成 C 后，分组名里的 MT5 登录号就变了；按名字找会另建一个
    # 平行分组，跟单员还挂在旧分组上 → 带单被劈成两份。
    # 命中语义复用时直接用那个分组及其策略，一个都不新建。
    reused_group = await _find_group_by_semantics(
        store, owner_user_id=owner, strategy_type=body.strategy_type,
        symbol=body.symbol, node_id=body.node_id,
    )
    if reused_group:
        strategy = await store.get_strategy(reused_group.get("strategy_id") or "") or None
        if not strategy:
            # 策略缓存缺失（策略被删 / 未预热）：不敢凭语义复用，退回按名字找
            reused_group = None
    else:
        # 4a. 找/建策略（按 (type, user, login, symbol) 隔离，不同品种各自独立）
        strategy = await _find_strategy_by_name(store, name, owner_user_id=owner)
    if not strategy:
        template_id, rules = _build_default_rules(body.strategy_type)
        # 网格首次创建时把方向写进 rule.action；其他模式不动
        if body.strategy_type == "grid" and grid_direction and rules:
            rules[0]["action"] = grid_direction if grid_direction != "all" else "all"
        # 把请求里的网格详情写进首条规则（按 grid_side 映射 stop_lower/stop_upper）
        if body.strategy_type == "grid" and rules:
            _apply_grid_params(rules[0], body)
        try:
            strategy = await strategy_service.create_strategy(
                store,
                StrategyCreate(
                    name=name,
                    template_id=template_id,
                    symbol=body.symbol,
                    enabled=True,
                    remark=f"交易页自动创建（{body.strategy_type}）",
                    rules=[StrategyRule(**r) for r in rules],
                ),
                owner_user_id=owner,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"创建策略失败：{e}")
    else:
        # 已存在策略：仅 grid 模式按请求覆盖规则详情，
        # 其它模式只复用，不重置（保留用户在策略页的编辑）。
        if body.strategy_type == "grid":
            try:
                existing_rules = strategy.get("rules") or []
                if existing_rules:
                    _apply_grid_params(existing_rules[0], body)
                    updated = await strategy_service.update_strategy(
                        store,
                        strategy["strategy_id"],
                        StrategyUpdate(
                            name=strategy.get("name") or name,
                            symbol=body.symbol,
                            rules=[StrategyRule(**r) for r in existing_rules],
                        ),
                    )
                    if updated:
                        strategy = updated
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"更新网格策略失败：{e}")

    # 4b. **模版一致性守卫**：策略实例的模版必须与开仓方式对应。
    # 历史上分组可能被误绑到别的模版（例如市价开仓的分组绑了网格策略 tpl_3），
    # 这时后续 PATCH 规则会被后端 validate_rules_for_template 拒收
    # （「策略模版 tpl_3 不允许规则类型 3」）。这里提前拦下来并给出可读原因。
    want_tpl = _expected_template_id(body.strategy_type)
    got_tpl = str((strategy or {}).get("template_id") or "").strip()
    if got_tpl and got_tpl != want_tpl:
        raise HTTPException(
            status_code=400,
            detail=(
                f"该分组的策略模版（{got_tpl}）与{_STRATEGY_TYPE_LABEL.get(body.strategy_type, body.strategy_type)}"
                f"不匹配（应为 {want_tpl}），请在分组/策略页重新绑定后再试"
            ),
        )

    # 5. 找/建分组
    group = reused_group or await _find_group_by_name(store, name, owner_user_id=owner)
    if not group:
        try:
            group = await group_service.create_group(
                store,
                GroupCreate(
                    name=name,
                    enabled=True,
                    dispatch_mode="sync",
                    node_ids=[body.node_id],
                    strategy_id=strategy["strategy_id"],
                    remark=f"交易页自动创建（{body.strategy_type}）",
                ),
                owner_user_id=owner,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"创建分组失败：{e}")
    else:
        if group.get("strategy_id") != strategy["strategy_id"]:
            try:
                updated = await group_service.update_group(
                    store, group["group_id"],
                    GroupUpdate(strategy_id=strategy["strategy_id"]),
                )
                if updated:
                    group = updated
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"绑定策略失败：{e}")
        await _ensure_member(store, group, body.node_id)

    # 6. 构造信号
    if body.strategy_type in ("trend_market", "trend_limit"):
        account = await store.get_account(body.node_id) or {}
        current_price = _quote_mid(account, body.symbol)
        if body.strategy_type == "trend_market" and current_price <= 0:
            raise HTTPException(status_code=400, detail="无法获取主节点当前报价，请稍后再试")
        if not body.sl or body.sl <= 0:
            raise HTTPException(status_code=400, detail="趋势策略必须填写止损价")
        entry_ref = body.entry_price or 0.0
        if body.strategy_type == "trend_market":
            entry_ref = current_price
        try:
            action = _infer_trend_action(
                body.strategy_type,
                entry_price=entry_ref,
                stop_loss=float(body.sl),
                current_price=current_price,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    else:
        action = (body.direction or "all").lower()
        if action not in ("all", "buy", "sell"):
            action = "all"

    data: dict = {
        "action": action.upper() if action != "all" else "BUY",
        "model": "strategy",
        "group_ids": [group["group_id"]],
        "symbol": body.symbol,
        "volume": body.volume,
    }
    if body.sl and body.sl > 0:
        data["sl"] = body.sl
    if body.tp and body.tp > 0:
        data["tp"] = body.tp
    if body.strategy_type == "trend_limit" and body.entry_price and body.entry_price > 0:
        data["limit_price"] = body.entry_price
    if body.remark:
        data["comment"] = body.remark

    # 7. 走 webhook.process_signal
    ip = client_ip(request)
    result = await process_signal(
        data, source_ip=ip, source="manual",
        store=store, dispatcher=dispatcher, group_dispatcher=group_dispatcher,
    )
    await persist.audit(
        p.username, "quick_trigger", body.node_id,
        {
            "strategy_type": body.strategy_type,
            "symbol": body.symbol,
            "group_id": group["group_id"],
            "strategy_id": strategy["strategy_id"],
            "status": result.get("status"),
        },
        result.get("status", "ok"), ip,
        category="console", before=None, after=None,
    )
    return QuickTriggerResult(
        group_id=group["group_id"],
        strategy_id=strategy["strategy_id"],
        result=result,
    )
