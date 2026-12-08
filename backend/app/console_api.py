"""中控台手动触发信号 API。

复用 /webhook 的解析与分发流程（webhook.process_signal），以后台 JWT 鉴权，
避免把 Webhook token / IP 白名单暴露到浏览器；来源标记为 manual，便于事件页区分。

普通用户只能手动触发 strategy 信号，且只作用于本人分组：复用 group_ids 精确定向，
没点名就注入其全部分组，点名了别人的分组按不存在拒绝，分发引擎本身不做任何区分。
清理交易日志是全局操作，仅管理员。
"""
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request

from . import (
    group_persist,
    group_rules,
    permissions,
    persist,
    signal_meta,
    signal_route_rules,
    smc_feed,
    smc_rules,
)
from .connections import manager
from .deps import (
    client_ip,
    get_dispatcher,
    get_group_dispatcher,
    get_store,
    require_admin,
    require_menu,
)
from .dispatcher import Dispatcher
from .group_dispatcher import GroupDispatcher, build_strategy_stop_command
from .models import (
    PURGE_TRADE_LOGS_CONFIRM,
    SIGNAL_MODEL_STRATEGY,
    SIGNAL_MODELS,
    ManualSignalRequest,
    PurgeTradeLogsRequest,
    PurgeTradeLogsResult,
)
from .parser import TradingViewParser
from .permissions import MENU_DASHBOARD, MENU_GROUPS, Principal
from .redis_store import RedisStore
from .webhook import process_signal

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/console", tags=["console"])

MANUAL_ACTIONS = ("BUY", "SELL", "CLOSE")

# 手动触发的信号体解析器（与 /webhook 用同一套解析规则）
_manual_parser = TradingViewParser()


def _is_smc_request(body: ManualSignalRequest) -> bool:
    return str(body.type or "").strip().lower() == smc_rules.SMC_PAYLOAD_TYPE


def _build_signal_payload(body: ManualSignalRequest) -> dict:
    """把手动触发入参组装成 Webhook 同构的信号体。

    CLOSE 只在 strategy 链路开放：normal 链路的 CLOSE 是「广播所有在线节点平掉该
    品种全部持仓」的全局操作，中控台已有专门的远程平仓入口，不从信号入口重复提供；
    strategy 链路的 CLOSE 只终止分组内进行中的策略任务，作用域明确、风险可控。
    """
    action = (body.action or "").strip().upper()
    if action not in MANUAL_ACTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"动作非法：{body.action}（应为 {' / '.join(MANUAL_ACTIONS)}）",
        )

    model = group_rules.normalize_signal_model(body.model)
    if model is None:
        raise HTTPException(
            status_code=400,
            detail=f"处理模型非法：{body.model}（应为 {' / '.join(SIGNAL_MODELS)}）",
        )
    if action == "CLOSE" and model != SIGNAL_MODEL_STRATEGY:
        raise HTTPException(
            status_code=400,
            detail="CLOSE 仅支持 strategy 模型（按分组终止策略任务）；"
                   "按币种平仓请使用中控台的远程平仓功能",
        )

    # 开仓必须显式给手数，避免静默回落到默认手数下出意料之外的单
    if action != "CLOSE" and not body.volume:
        raise HTTPException(status_code=400, detail="开仓信号必须填写手数")

    data: dict = {"action": action, "symbol": body.symbol, "model": model}
    # 定向字段的合法性（仅 strategy 链路 + 模版须存在）由 process_signal 统一把关
    if body.template_ids:
        data["template_ids"] = body.template_ids
    if body.group_ids:
        data["group_ids"] = body.group_ids
    if body.node_ids:
        data["node_ids"] = body.node_ids
    if body.volume:
        data["volume"] = body.volume
    if body.stop_loss:
        data["sl"] = body.stop_loss
    if body.take_profit:
        data["tp"] = body.take_profit
    if body.entry_price:
        data["limit_price"] = body.entry_price
    if comment := (body.comment or "").strip():
        data["comment"] = comment
    return data


# ---------------------------------------------------------------------------
# 自动分组的手动触发：拆桶下发
# ---------------------------------------------------------------------------
#
# 为什么需要拆桶：自动路由规则的匹配依赖**信号级**的周期与类型，而手动触发的
# 信号体默认不带这两个维度 → 维度缺失 = 不命中 → 自动分组收不到信号。
#
# 做法：按各自动分组命中的规则**反推**出 (tf, signal_type)，把一次触发拆成
# 若干条信号，每条只发给一组**精确且互不重叠**的分组。
#
# 「互不重叠」是硬要求：`match_groups` 的「命中即占位」只在**单条信号内**生效，
# 跨信号没有保护 —— 两个桶重叠就会给同一分组下发两次（重复开仓）。


def _group_name_map(groups: list[tuple[dict, dict]]) -> dict[str, str]:
    """分组 ID（小写） -> 分组名。"""
    out: dict[str, str] = {}
    for group, _ in groups:
        gid = str(group.get("group_id") or "").strip().lower()
        if gid:
            out[gid] = str(group.get("name") or gid)
    return out


async def _plan_auto_buckets(
    group_dispatcher: GroupDispatcher,
    body: ManualSignalRequest,
    data: dict,
) -> tuple[list[dict], list[dict]]:
    """预演：这次手动触发该怎么拆成若干条信号。

    返回 `(桶列表, 未被服务的分组列表)`。

    桶列表每项：`{mode, group_ids, timeframe, signal_type, rule_id, rule_name}`。

    **直连分组单独成桶**（不带 tf / signal_type —— 直连不跑规则），
    自动分组按规则推导维度后分桶。
    """
    # 用与真实分发**同一套**准入口径挑候选分组（见 split_candidate_groups）
    signal = _manual_parser.parse(data)
    if signal is None:
        return [], []
    direct, auto, legacy, _reasons, rejects = (
        await group_dispatcher.split_candidate_groups(signal)
    )
    names = _group_name_map(direct + auto + legacy)

    # 遗留 center 分组：不接收任何信号，单独说明
    unserved: list[dict] = []
    for group, _ in legacy:
        gid = str(group.get("group_id") or "").strip().lower()
        unserved.append({
            "group_id": gid,
            "name": names.get(gid, gid),
            "mode": signal_meta.ROUTE_MODE_LEGACY_CENTER,
            "action": "skipped",
            "reason": "该分组仍为已下线的「信号中心」模式，请改为「直连」或「自动（按规则）」",
        })

    buckets: list[dict] = []
    # 直连桶：group_ids 必须是**精确的直连候选分组**，
    # 否则（留空 = 不限制）这条信号会把自动分组也一起捞进来 → 重复下发。
    if direct:
        buckets.append({
            "mode": signal_meta.ROUTE_MODE_DIRECT,
            "group_ids": sorted(
                str(g.get("group_id") or "").strip().lower() for g, _ in direct
            ),
            "timeframe": None,
            "signal_type": None,
            "rule_id": None,
            "rule_name": None,
        })

    auto_ids = [
        str(g.get("group_id") or "").strip().lower() for g, _ in auto
    ]
    if not auto_ids:
        return buckets, unserved

    try:
        rules = await signal_route_rules.list_rules(only_enabled=True)
    except Exception as e:  # noqa: BLE001
        # 规则读不出来 → 保守处理（宁可不发也不乱发），与分发链路口径一致
        logger.warning("load auto route rules failed: %s", e)
        rules = []

    action = (body.action or "").strip().upper()
    plan = signal_route_rules.plan_auto_dispatch(rules, auto_ids, action)

    # 调用方显式指定的维度**覆盖**推导结果（后端推导是默认行为）。
    #
    # 覆盖值必须**仍然满足该分组的规则** —— 否则规则不会命中，分组收不到信号。
    # 这种情况下不静默改写（用户明确指定了 tf，不该被后端偷偷换掉），
    # 而是把该分组标成「未下发」并说明原因。
    forced_tf = (body.tf or "").strip().upper() or None
    forced_type = (body.signal_type or "").strip().lower() or None
    rule_map = {str(r.get("rule_id") or ""): r for r in rules}

    for bucket in plan.buckets:
        tf = forced_tf or bucket.timeframe
        signal_type = forced_type or bucket.signal_type
        if forced_tf or forced_type:
            rule = rule_map.get(bucket.rule_id) or {}
            probe = {
                "signal_type": signal_type,
                "timeframe": tf,
                "action": action,
            }
            if not signal_route_rules.rule_matches(rule, probe):
                for gid in bucket.group_ids:
                    unserved.append({
                        "group_id": gid,
                        "name": names.get(gid, gid),
                        "mode": signal_meta.ROUTE_MODE_AUTO,
                        "action": "skipped",
                        "reason": (
                            f"指定的周期 / 信号类型不满足规则"
                            f"「{bucket.rule_name or bucket.rule_id}」"
                        ),
                    })
                continue
        buckets.append({
            "mode": signal_meta.ROUTE_MODE_AUTO,
            "group_ids": list(bucket.group_ids),
            "timeframe": tf,
            "signal_type": signal_type,
            "rule_id": bucket.rule_id,
            "rule_name": bucket.rule_name,
        })
    for gid, reason in plan.unserved:
        unserved.append({
            "group_id": gid,
            "name": names.get(gid, gid),
            "mode": signal_meta.ROUTE_MODE_AUTO,
            "action": "skipped",
            "reason": reason,
        })
    return buckets, unserved


async def _dispatch_auto_buckets(
    buckets: list[dict],
    data: dict,
    *,
    store: RedisStore,
    dispatcher: Dispatcher,
    group_dispatcher: GroupDispatcher,
    source_ip: str,
) -> list[dict]:
    """逐桶发信号，返回每个桶的结果。"""
    results: list[dict] = []
    for bucket in buckets:
        payload = dict(data)
        # **精确且互不重叠的分组集合** —— 「同一分组不被下发两次」的根本保证
        payload["group_ids"] = list(bucket["group_ids"])
        if bucket.get("timeframe"):
            payload["tf"] = bucket["timeframe"]
        if bucket.get("signal_type"):
            payload["signal_type"] = bucket["signal_type"]
        result = await process_signal(
            payload, source_ip=source_ip, source="manual", store=store,
            dispatcher=dispatcher, group_dispatcher=group_dispatcher,
        )
        results.append({
            # **mode 是「分组路由模式」**（direct / auto）—— 分组是从直连桶还是规则桶来的
            "mode": bucket.get("mode") or signal_meta.ROUTE_MODE_AUTO,
            # **dispatch_mode 是「信号分发模式」**（group / rejected）—— 与单条信号同构
            "dispatch_mode": result.get("mode"),
            "rule_id": bucket.get("rule_id"),
            "rule_name": bucket.get("rule_name"),
            "tf": bucket.get("timeframe"),
            "signal_type": bucket.get("signal_type"),
            "group_ids": list(bucket["group_ids"]),
            "status": result.get("status"),
            "signal_id": result.get("signal_id"),
            "groups": result.get("groups"),
            "targets": result.get("targets"),
            "reason": result.get("reason"),
            # 保留原始的分组任务明细（前端「未下发原因」提示依赖它）
            "tasks": result.get("tasks") if isinstance(result.get("tasks"), list) else [],
            "auto_groups": result.get("auto_groups") or [],
            "route_state": result.get("route_state"),
        })
    return results


async def _scope_groups(
    store: RedisStore, p: Principal, body: ManualSignalRequest,
) -> ManualSignalRequest:
    """把分组定向收窄到本人分组。没点名则注入其全部分组。"""
    own = [g["group_id"] for g in permissions.visible(p, await store.all_groups())]
    scoped, foreign = permissions.scope_group_ids(body.group_ids, own)
    if foreign:
        raise HTTPException(status_code=404, detail=f"分组不存在：{'、'.join(foreign)}")
    if not scoped:
        raise HTTPException(status_code=400, detail="你还没有分组，无法手动触发信号")
    return body.model_copy(update={"group_ids": scoped})


async def _scope_to_own_groups(
    store: RedisStore, p: Principal, body: ManualSignalRequest,
) -> ManualSignalRequest:
    """个人交易校验本人主节点与分组；管理台保留原权限。"""
    if body.trading_primary_id is not None:
        nid = body.trading_primary_id
        if (body.model != SIGNAL_MODEL_STRATEGY or len(body.group_ids) != 1
                or body.node_ids not in ([], [nid]) or _is_smc_request(body)):
            raise HTTPException(400, "个人交易必须定向到本人的策略分组")
        node = await store.get_node(nid)
        group = await store.get_group(body.group_ids[0])
        if (not node or not group or not permissions.same_owner(node.get("owner_user_id"), p.user_id)
                or not permissions.same_owner(group.get("owner_user_id"), p.user_id)):
            raise HTTPException(403, "交易节点或分组不属于当前账号")
        if not node.get("is_primary") or not node.get("enabled") or not manager.is_node_online(nid):
            raise HTTPException(409, "主节点已变更或离线，请刷新交易页")
        if not any(member.get("node_id") == nid for member in group.get("members", [])):
            raise HTTPException(409, "主节点已不在该分组，请刷新交易页")
        return body
    if p.is_admin:
        return body
    if not _is_smc_request(body) and (
        group_rules.normalize_signal_model(body.model) != SIGNAL_MODEL_STRATEGY
    ):
        raise HTTPException(status_code=403, detail="普通用户只能手动触发 strategy 信号")
    return await _scope_groups(store, p, body)


async def _manual_smc(
    body: ManualSignalRequest,
    request: Request,
    store: RedisStore,
    background_tasks: BackgroundTasks,
    operator: str,
) -> dict:
    """手动推送一份 SMC 价位。校验与 Webhook 相同，分组定向只在这里生效。"""
    try:
        parsed = smc_rules.parse_smc_payload({
            "type": smc_rules.SMC_PAYLOAD_TYPE,
            "symbol": body.symbol,
            "tf": body.tf,
            "data": body.data,
        })
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"invalid smc-data: {e}")
    if not parsed.levels:
        raise HTTPException(status_code=400, detail="至少填写一条有效价位")
    # 管理员没点名分组时不收窄，与 Webhook 一样写给所有匹配中的任务
    group_ids = list(body.group_ids) or None
    result = await smc_feed.ingest(
        store, parsed, background_tasks, group_ids=group_ids,
    )
    ip = client_ip(request)
    stored = parsed.to_store()
    await persist.audit(
        operator, "manual_signal", parsed.symbol,
        {"type": smc_rules.SMC_PAYLOAD_TYPE, **stored, "group_ids": body.group_ids},
        result.get("status", "ok"), ip,
        category="console", before=None, after={
            "request": {
                "type": smc_rules.SMC_PAYLOAD_TYPE,
                "symbol": parsed.symbol,
                "tf": parsed.tf,
                "levels": len(parsed.levels),
                "group_ids": body.group_ids,
            },
            "result": {
                "status": result.get("status"),
                "type": result.get("type"),
                "tasks": result.get("tasks"),
                "nodes": result.get("nodes"),
                "dropped": result.get("dropped"),
            },
        },
    )
    return result


@router.post("/manual-signal")
async def manual_signal(
    body: ManualSignalRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    store: RedisStore = Depends(get_store),
    dispatcher: Dispatcher = Depends(get_dispatcher),
    group_dispatcher: GroupDispatcher = Depends(get_group_dispatcher),
    p: Principal = Depends(require_menu(MENU_DASHBOARD, MENU_GROUPS)),
):
    """手动触发一条信号（BUY / SELL / CLOSE 或 type=smc-data）。

    **自动分组的手动触发**：`signal_source='auto'` 的分组需要信号命中【信号中心】
    的自动路由规则才会收到信号，而规则匹配依赖信号级的周期与类型 —— 手动触发的
    信号体默认不带这两个维度，所以自动分组收不到。

    这里按各分组命中的规则**反推**出维度，把一次触发拆成若干条信号
    （每条只发给一组精确且互不重叠的分组），走完全相同的分发链路。
    `auto_mock=false` 可关闭该行为，退回「自动分组不接收手动信号」。
    """
    admin = p.username
    body = await _scope_to_own_groups(store, p, body)
    if _is_smc_request(body):
        return await _manual_smc(body, request, store, background_tasks, admin)
    data = _build_signal_payload(body)
    ip = client_ip(request)

    action = (body.action or "").strip().upper()
    model = group_rules.normalize_signal_model(body.model)
    # CLOSE 不参与拆分：平仓在规则判定**之前**就返回了（_dispatch_close），
    # 天然不受自动路由规则影响。
    use_auto_mock = (
        body.auto_mock
        and model == SIGNAL_MODEL_STRATEGY
        and action in ("BUY", "SELL")
    )

    if not use_auto_mock:
        result = await process_signal(
            data, source_ip=ip, source="manual", store=store, dispatcher=dispatcher,
            group_dispatcher=group_dispatcher,
        )
        await persist.audit(
            admin, "manual_signal", body.symbol, data, result.get("status", "ok"), ip,
            category="console", before=None, after={
                "request": data,
                "result": {
                    "status": result.get("status"),
                    "signal_id": result.get("signal_id"),
                    "model": result.get("model"),
                    "mode": result.get("mode"),
                    "groups": result.get("groups"),
                    "targets": result.get("targets"),
                    "reason": result.get("reason"),
                },
            },
        )
        return result

    # ---- 自动分组模式：拆桶下发 ----
    buckets, unserved = await _plan_auto_buckets(
        group_dispatcher, body, data,
    )

    bucket_results = await _dispatch_auto_buckets(
        buckets, data,
        store=store, dispatcher=dispatcher, group_dispatcher=group_dispatcher,
        source_ip=ip,
    )

    # ---- 汇总：逐个分组给出处置结果 ----
    plan: list[dict] = []
    for br in bucket_results:
        # 分组自己的处置结果优先取任务明细（同一桶里不同分组可能状态不同），
        # 桶级 status 只作为兜底。
        task_map = {
            str(t.get("group_id") or "").strip().lower(): t
            for t in (br.get("tasks") or [])
        }
        for gid in br["group_ids"]:
            task = task_map.get(str(gid).strip().lower())
            if task:
                # 分组**收到了信号**就算「已下发」（任务已建立）。
                # 节点层面发不出去（无有效节点 / 组内互斥 / 风控）由 reason 说明，
                # 不改变「这个分组收没收到信号」这个事实。
                action = "sent"
                reason = task.get("reason")
                targets = task.get("targets")
            else:
                action = "sent" if br.get("status") == "accepted" else "failed"
                reason = br.get("reason")
                targets = br.get("targets")
            plan.append({
                "group_id": gid,
                "name": gid,
                "mode": br.get("mode") or signal_meta.ROUTE_MODE_DIRECT,
                "action": action,
                "rule_id": br.get("rule_id"),
                "rule_name": br.get("rule_name"),
                "tf": br.get("tf"),
                "signal_type": br.get("signal_type"),
                "signal_id": br.get("signal_id"),
                "targets": targets,
                "reason": reason,
            })
    for item in unserved:
        plan.append({
            "group_id": item["group_id"],
            "name": item.get("name") or item["group_id"],
            "mode": item.get("mode") or signal_meta.ROUTE_MODE_AUTO,
            "action": item.get("action", "skipped"),
            "rule_id": None,
            "rule_name": None,
            "tf": None,
            "signal_type": None,
            "signal_id": None,
            "targets": 0,
            "reason": item.get("reason"),
        })

    # 分组名回填（预演阶段拿到的名字更准）
    try:
        all_groups = await store.all_groups()
        name_map = {
            str(g.get("group_id") or "").strip().lower(): str(g.get("name") or "")
            for g in all_groups
        }
        for item in plan:
            if item["name"] == item["group_id"]:
                item["name"] = name_map.get(item["group_id"], item["group_id"])
    except Exception as e:  # noqa: BLE001
        logger.warning("load group names failed: %s", e)

    statuses = [br.get("status") for br in bucket_results]
    if any(s == "accepted" for s in statuses):
        status = "accepted"
    elif statuses and all(s == "duplicate" for s in statuses):
        status = "duplicate"
    else:
        status = "rejected"
    total_groups = sum(int(br.get("groups") or 0) for br in bucket_results)
    total_targets = sum(int(br.get("targets") or 0) for br in bucket_results)
    reason = next(
        (br.get("reason") for br in bucket_results if br.get("reason")), None,
    )
    # 各分组的任务明细汇总（与单条信号同构，前端「未下发原因」提示依赖它）
    all_tasks: list[dict] = []
    all_auto_groups: list[str] = []
    for br in bucket_results:
        all_tasks.extend(br.get("tasks") or [])
        all_auto_groups.extend(br.get("auto_groups") or [])

    result = {
        "status": status,
        "model": model,
        "action": action,
        "symbol": body.symbol,
        "volume": body.volume,
        # **mode 是「信号分发模式」**（group / rejected）—— 与单条信号同构，
        # 别让拆桶把它抹平（前端据此判断「已受理但未下发」）。
        "mode": next(
            (br.get("dispatch_mode") for br in bucket_results
             if br.get("dispatch_mode")), "group",
        ) if status != "rejected" else "rejected",
        "groups": total_groups,
        "targets": total_targets,
        "reason": reason,
        "tasks": all_tasks,
        "auto_groups": all_auto_groups,
        "plan": plan,
        "buckets": bucket_results,
    }
    await persist.audit(
        admin, "manual_signal", body.symbol, data, status, ip,
        category="console", before=None, after={
            "request": data,
            "result": {
                "status": status,
                "mode": "group",
                "groups": total_groups,
                "targets": total_targets,
                "buckets": len(bucket_results),
                "plan": plan,
            },
        },
    )
    return result


@router.post("/purge-trade-logs", response_model=PurgeTradeLogsResult)
async def purge_trade_logs(
    body: PurgeTradeLogsRequest,
    request: Request,
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(require_admin),
):
    """清空全部交易日志表与记录表。

    删除：signal_history / signal_dispatch / group_signal_task /
    group_task_dispatch / group_task_event，并清理 Redis 交易运行态。
    分组、策略、节点配置与操作审计保留。
    """
    if (body.confirm or "").strip() != PURGE_TRADE_LOGS_CONFIRM:
        raise HTTPException(
            status_code=400,
            detail=f"确认词不正确，请输入「{PURGE_TRADE_LOGS_CONFIRM}」",
        )
    # 记录一并删除，节点侧监控不会自己停；先下发终止指令，避免节点继续按
    # 已不存在的任务加仓，MT5 持仓也无人收口
    stopped, unreachable = await _stop_all_running_strategies()
    deleted = await persist.purge_trade_logs()
    redis_cleared = await store.clear_trade_runtime()
    total = sum(deleted.values())
    await persist.audit(
        p.username, "purge_trade_logs", None, {"confirm": True}, "ok", client_ip(request),
        category="console", before=None, after={
            "deleted": deleted,
            "redis_cleared": redis_cleared,
            "total_deleted": total,
            "strategies_stopped": stopped,
            "strategies_unreachable": unreachable,
        },
    )
    return PurgeTradeLogsResult(
        deleted=deleted, redis_cleared=redis_cleared, total_deleted=total,
        strategies_stopped=stopped, strategies_unreachable=unreachable,
    )


async def _stop_all_running_strategies() -> tuple[int, int]:
    """给所有仍在跑的策略子任务下发终止指令，返回 (已下发, 节点离线)。"""
    stopped = 0
    unreachable = 0
    for sub in await group_persist.all_active_subtasks():
        node_id = sub.get("node_id")
        if not node_id:
            continue
        cmd = build_strategy_stop_command(
            sub.get("signal_id") or "", sub["task_id"], sub["dispatch_id"],
            sub.get("magic"), sub.get("group_id") or "", sub.get("symbol"),
            reason="purge_trade_logs",
        )
        if await manager.send_to_node(node_id, cmd):
            stopped += 1
        else:
            unreachable += 1
    if stopped or unreachable:
        logger.warning(
            "purge_trade_logs: %d strategy stop sent, %d node(s) offline", stopped, unreachable,
        )
    return stopped, unreachable
