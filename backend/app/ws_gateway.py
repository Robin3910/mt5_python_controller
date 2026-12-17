"""节点 WebSocket 网关：首包鉴权、心跳、账户上报、成交回报。

鉴权采用“连接建立后首包必须是 auth”的方式（而非把 token 放到 URL 上），
避免 token 出现在日志/代理访问记录中。详见文档 6.3。

自 v0.2 起：所有节点共享全局 NODE_TOKEN（见 system_settings），节点身份由 mt5_login
唯一标识；若 mt5_login 不在库中则按默认配置自动注册（见 node_service.auto_register）。
"""
import asyncio
import logging
import time
from typing import Optional

from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketDisconnect

from . import (
    ai_follow_first_open,
    deal_store,
    group_dispatcher,
    group_persist,
    group_rules,
    market_probe,
    mt5_identity,
    mt5_link,
    node_service,
    node_credentials,
    node_deletion_jobs,
    node_lifecycle,
    persist,
    results,
    risk_control,
    rules,
    signal_codes,
    symbol_aliases,
    system_settings,
)
from .connections import manager
from .security import compare_secret
from .settings import settings
from .state import state

logger = logging.getLogger(__name__)
router = APIRouter()

# 账户快照对账的连续空仓计数：node_id -> {magic: consecutive_misses}
# 断线即丢，重连后重新数，避免把下线期间的残缺快照带进下一轮。
_reconcile_hits: dict[str, dict[int, int]] = {}


class LoginMismatchError(Exception):
    """会话中检测到终端账号与节点绑定不符，应结束该连接。"""


def _parse_mt5_login(data: dict) -> int | None:
    """从 auth 数据解析 MT5 登录号（正整数）。"""
    return mt5_identity.parse_login(data.get("mt5_login"))


async def _reject_login_mismatch(
    node_id: str, ws: WebSocket, expected, reported,
) -> None:
    """通知节点与管理端后关闭连接，并抛出 LoginMismatchError。"""
    reason = mt5_identity.login_mismatch_reason(expected, reported)
    logger.warning(
        "node %s mt5_login mismatch: bound=%s reported=%s",
        node_id, expected, reported,
    )
    await ws.send_json({
        "type": "auth_fail",
        "data": {
            "reason": "mt5_login_mismatch",
            "message": reason or "MT5 登录号与节点绑定不符",
            "expected": mt5_identity.parse_login(expected),
            "reported": mt5_identity.parse_login(reported),
        },
    })
    await manager.broadcast_admin({
        "type": "node_rejected",
        "data": {
            "node_id": node_id,
            "reason": "mt5_login_mismatch",
            "expected": mt5_identity.parse_login(expected),
            "reported": mt5_identity.parse_login(reported),
        },
    })
    try:
        await ws.close(code=4401)
    except Exception:  # noqa: BLE001
        pass
    raise LoginMismatchError(reason or "mt5_login_mismatch")


async def _enforce_login_match(node_id: str, ws: WebSocket, reported) -> None:
    """若上报 login 与节点绑定冲突则拒绝并断开。"""
    store = state.store
    node = await store.get_node(node_id) if store else None
    if not node:
        return
    expected = node.get("mt5_login")
    if mt5_identity.is_mt5_login_mismatch(expected, reported):
        await _reject_login_mismatch(node_id, ws, expected, reported)


@router.websocket("/ws/node")
async def node_ws(ws: WebSocket):
    await ws.accept()
    store = state.store

    # ---- 首包必须是 auth，并设超时，避免未鉴权的空连接占用资源（6.3）----
    try:
        msg = await asyncio.wait_for(
            ws.receive_json(), timeout=settings.auth_first_packet_timeout
        )
    except Exception:
        await ws.close(code=4400)  # 握手超时 / 格式错误
        return

    if not isinstance(msg, dict) or msg.get("type") != "auth":
        await ws.close(code=4401)
        return

    data = msg.get("data") or {}
    token = data.get("token", "")

    # ---- 1. 专属令牌限定节点；旧全局令牌仅为允许兼容的节点保留 ----
    scoped = isinstance(token, str) and token.startswith("ndv1.")
    scoped_node = None
    if scoped:
        scoped_node = await node_credentials.authenticate_scoped(token, _parse_mt5_login(data))
        valid_token = scoped_node is not None
    else:
        expected_token, _ = await system_settings.get_node_token(store) if store else ("", 0)
        valid_token = bool(expected_token and isinstance(token, str) and compare_secret(token, expected_token))
    if not valid_token:
        await ws.send_json({"type": "auth_fail", "data": {"reason": "invalid_token"}})
        await ws.close(code=4401)
        return

    # ---- 2. 解析 MT5 登录号 ----
    client_login = _parse_mt5_login(data)
    if client_login is None:
        await ws.send_json({
            "type": "auth_fail",
            "data": {
                "reason": "missing_mt5_login",
                "message": "鉴权包缺少 MT5 账户登录号",
            },
        })
        await ws.close(code=4401)
        return

    # ---- 3. 按 mt5_login 查找节点；不存在则自动注册（默认配置见 node_service）----
    node_id = await store.node_by_mt5_login(client_login) if store else None
    node = scoped_node or (await store.get_node(node_id) if node_id else None)

    if not node:
        # 兜底走 DB 直查（避免缓存未同步时误判为不存在）
        node = await node_service.find_by_mt5_login(client_login)

    if await node_credentials.deleted_login_denied(client_login, node.get("node_id") if node else None):
        await ws.send_json({"type": "auth_fail", "data": {"reason": "node_deleted", "message": "节点已删除，需要重新申请专属凭证"}})
        await ws.close(code=4401)
        return

    if not node:
        try:
            node = await node_service.auto_register(store, client_login)
        except Exception as e:  # noqa: BLE001
            logger.exception("auto register failed for mt5_login=%s: %s", client_login, e)
            await ws.send_json({
                "type": "auth_fail",
                "data": {"reason": "auto_register_failed", "message": "节点自动注册失败"},
            })
            await ws.close(code=4500)
            return
        await manager.broadcast_admin({
            "type": "node_registered",
            "data": {"node_id": node["node_id"], "mt5_login": client_login, "name": node["name"]},
        })
        logger.info(
            "auto-registered node %s for mt5_login=%s with defaults",
            node["node_id"], client_login,
        )

    node_id = node["node_id"]
    if not scoped and not await node_credentials.legacy_allowed(node_id):
        await ws.send_json({"type": "auth_fail", "data": {"reason": "invalid_token", "message": "节点需要专属接入令牌"}})
        await ws.close(code=4401)
        return
    if node.get("approval_status", "approved") != "approved" or not node.get("enabled", True):
        await ws.send_json({"type": "auth_fail", "data": {"reason": "disabled", "message": "节点已被禁用，无法接入"}})
        await ws.close(code=4403)  # 节点被禁用
        return

    # 同一节点同一时刻只允许一个在线：已有存活连接时拒绝本次登录并说明原因
    if manager.is_node_online(node_id) and await manager.is_connection_alive(node_id):
        logger.warning("node %s duplicate login rejected (already online) from %s", node_id, ws.client)
        await ws.send_json({
            "type": "auth_fail",
            "data": {
                "reason": "already_online",
                "message": "该节点已有在线连接，同一节点同一时刻只允许一个在线",
            },
        })
        await manager.broadcast_admin(
            {"type": "node_rejected", "data": {"node_id": node_id, "reason": "already_online"}}
        )
        await ws.close(code=4409)  # 4409：重复连接被拒绝
        return

    async with node_lifecycle.locked(node_lifecycle.node_key(node_id)):
        if await node_credentials.deleted_login_denied(client_login, node_id):
            await ws.send_json({"type": "auth_fail", "data": {"reason": "node_deleted"}})
            await ws.close(code=4401)
            return
        await node_service.report_client_version(store, node_id, data.get("client_version") or "")
        # 删除与最终登记互斥，避免已通过首轮鉴权的旧连接在删除后重新登记。
        ws.scope["node_credential_kind"] = "scoped" if scoped else "legacy"
        ws.scope["node_connected_at"] = time.time()
        await manager.register_node(node_id, ws)
        await store.touch_online(node_id)
        watch_symbols = rules.filter_watch_symbols(await store.get_filters())
        account = await store.get_account(node_id) or {}
        await ws.send_json(
            {
                "type": "auth_ok",
                "data": {
                    "node_id": node_id,
                    "heartbeat": settings.heartbeat_interval,
                    "watch_symbols": watch_symbols,
                    "risk": risk_control.normalize_risk(node.get("risk")),
                    "symbol_groups": symbol_aliases.export(),
                    "symbol_bindings": account.get("symbol_bindings") or {},
                },
            }
        )
        await manager.broadcast_admin({"type": "node_status", "data": {"node_id": node_id, "status": "online"}})
    await _flush_pending_stops(node_id, ws)
    async with node_lifecycle.locked(node_lifecycle.node_key(node_id)):
        if node_id in node_lifecycle.pending_deletions:
            ws.scope["node_resume_deferred"] = True
        else:
            await _resume_strategy_tasks(node_id, ws)
    await _resend_cancel_pending_orphans(node_id, ws)

    try:
        await _session(node_id, ws)
    except (WebSocketDisconnect, LoginMismatchError):
        pass
    except Exception:  # noqa: BLE001
        logger.exception("node session error: %s", node_id)
    finally:
        # 无论何种原因断开，都要清理连接与在线标记，并通知后台
        manager.unregister_node(node_id, ws)
        _reconcile_hits.pop(node_id, None)
        await store.set_offline(node_id)
        await manager.broadcast_admin(
            {"type": "node_status", "data": {"node_id": node_id, "status": "offline"}}
        )


async def _session(node_id: str, ws: WebSocket) -> None:
    """已鉴权连接的消息主循环：按 type 分派处理。"""
    store = state.store
    while True:
        msg = await ws.receive_json()
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        data = msg.get("data") or {}

        if mtype in ("heartbeat", "ping"):
            # 心跳：续期在线 TTL；若心跳里捎带了账户快照也一并保存
            await store.touch_online(node_id)
            if data.get("account") or data.get("positions"):
                if await _save_account(node_id, ws, data):
                    return
            await ws.send_json({"type": "pong", "data": {"ts": time.time()}})

        elif mtype == "account":
            # 账户快照上报
            await store.touch_online(node_id)
            if await _save_account(node_id, ws, data):
                return

        elif mtype == "trade_result":
            # 成交回报
            await _on_trade_result(node_id, data)

        elif mtype == "deals_report":
            # 节点上报的历史成交明细（订单历史 / 带单绩效 / 概览盈亏统计的数据源）
            await _on_deals_report(node_id, data)

        elif mtype == "strategy_progress":
            # 策略托管运行期上报（加仓 / 快照）
            await _on_strategy_progress(node_id, data)

        elif mtype == "strategy_finished":
            # 策略托管结束：该魔术号的持仓已全部平掉
            await _on_strategy_finished(node_id, data)


        elif mtype == "strategy_update_ack":
            # 热推配置的逐字段回执
            await _on_strategy_update_ack(node_id, data)

        elif mtype == "hello":
            # 节点上线自报 MT5 登录信息（含登录号一致性校验）
            await _update_node_mt5(node_id, ws, data)

        elif mtype == "risk_event":
            # 账户级风控触发 / 状态回写（如次数耗尽关闭开关）
            await _on_risk_event(node_id, data)

        elif mtype == "market_probe_result":
            # 只读行情探针回包（趋势面板），按 req_id 唤醒等待中的请求
            market_probe.resolve(data.get("req_id"), data)

        elif mtype in ("cancel_pending_result", "cancel_pending_all_result"):
            # 单张撤单（限价监听）与批量撤单（人工删挂单）共用 req_id 配对
            from . import node_rpc
            node_rpc.resolve(data.get("req_id"), data)

        else:
            logger.debug("node %s unknown msg type=%s", node_id, mtype)


async def _save_account(node_id, ws, data) -> bool:
    from .node_lifecycle import locked, node_key
    async with locked(node_key(node_id)):
        if await state.store.get_node(node_id) is None:
            await ws.close(code=4401)
            return True
        return await _save_account_active(node_id, ws, data)


async def _save_account_active(node_id: str, ws: WebSocket, data: dict) -> bool:
    """把节点上报的账户/持仓/报价整理成标准快照，存 Redis 并推送后台。

    若上报 login 与节点绑定不符，拒绝入库并断开连接。
    """
    reported = mt5_identity.extract_reported_login(data)
    await _enforce_login_match(node_id, ws, reported)

    store = state.store
    books_ok = _snapshot_books_readable(data)
    acct = dict(data.get("account") or {})
    positions = data.get("positions", [])
    orders = data.get("orders", [])
    offset = data.get("server_time_offset")
    prev = await store.get_account(node_id) or {}
    if not books_ok:
        positions = list(prev.get("positions") or [])
        orders = list(prev.get("orders") or [])
        offset = prev.get("server_time_offset")
        logger.warning(
            "node %s account books unreadable, keep last snapshot and skip reconcile",
            node_id,
        )
    snapshot = {
        "node_id": node_id,
        "login": acct.get("login") or data.get("login"),
        "server": acct.get("server") or data.get("server"),
        "balance": acct.get("balance", 0),
        "equity": acct.get("equity", 0),
        "margin": acct.get("margin", 0),
        "free_margin": acct.get("free_margin", acct.get("margin_free", 0)),
        "leverage": acct.get("leverage", 0),
        "positions": positions,
        "books_readable": books_ok and isinstance(data.get("positions"), list) and isinstance(data.get("orders"), list),
        # 未成交挂单：限价开仓的任务在成交前只有它，对账必须看得见
        "orders": orders,
        # 节点从 MT5 订单历史读到的「被撤销挂单」，供部分撤单精确同步
        "cancelled_orders": list(data.get("cancelled_orders") or []),
        "prices": data.get("prices", {}),  # 供区间过滤取价
        "quotes": data.get("quotes", {}),
        "updated_at": time.time(),
        # 偏移和持仓、挂单必须来自同一份可读快照。
        "server_time_offset": offset,
        # 终端 ↔ 券商链路状态：online / offline / unknown。
        # 断联时下单回执不可靠，节点据此在发单前拦下开仓（见 node_client 闸门）。
        "mt5_link": mt5_link_state(data),
        "mt5_link_at": data.get("mt5_link_at"),
    }
    # 跨券商品种绑定：节点每次解析都会带最新值；秒级补报可能不带，沿用上次。
    if isinstance(data.get("symbol_bindings"), dict):
        snapshot["symbol_bindings"] = dict(data["symbol_bindings"])
    elif isinstance(prev.get("symbol_bindings"), dict):
        snapshot["symbol_bindings"] = prev["symbol_bindings"]
    # 本券商别名清单只在大快照里上报，同样沿用上次值。
    if isinstance(data.get("symbol_inventory"), dict):
        snapshot["symbol_inventory"] = dict(data["symbol_inventory"])
    elif isinstance(prev.get("symbol_inventory"), dict):
        snapshot["symbol_inventory"] = prev["symbol_inventory"]
    # 给持仓 / 挂单标上所属策略模版和开仓方式，交易页据此分组（含 AI 智能加仓）。
    # 必须放在快照入库之前：WS 广播的 `account` 事件直接搬运这份快照，
    # 前端不经过 REST 接口。
    from .accounts import annotate_strategy_templates
    try:
        await annotate_strategy_templates(node_id, snapshot)
    except Exception:  # noqa: BLE001
        # 标注失败只影响分组标题，绝不能因此丢掉整份快照 / 打断对账。
        logger.warning("annotate strategy templates failed for node %s", node_id, exc_info=True)
    await store.save_account(node_id, snapshot)
    if books_ok:
        # 主节点平仓同步必须在「子任务收口」**之前**执行：否则跟单节点可能先
        # 自己读到空仓收口，之后再发 close 就没人认领了。
        await _sync_leader_close(
            node_id, positions or [], orders or [],
            snapshot.get("cancelled_orders") or [],
            collected_at=data.get("mt5_link_at"),
        )
        await _reconcile_strategy_tasks(node_id, positions or [], orders or [])
    await manager.broadcast_admin({"type": "account", "data": snapshot})
    if node_id in node_lifecycle.pending_deletions and manager.nodes.get(node_id) is ws:
        try:
            if await node_deletion_jobs.advance_deletion(store, state.group_dispatcher, snapshot):
                return True
        except Exception:  # noqa: BLE001
            logger.exception("advance node deletion failed for %s", node_id)
        if node_id not in node_lifecycle.pending_deletions and ws.scope.pop("node_resume_deferred", False):
            await _resume_strategy_tasks(node_id, ws)
    if books_ok and node_id not in node_lifecycle.pending_deletions:
        asyncio.create_task(_run_limit_watch(node_id, orders or []))
    return False


async def _sync_leader_close(
    node_id: str, positions: list, orders: list, cancelled_orders: list | None = None,
    *, collected_at: float | None = None,
) -> None:
    """主节点平仓 / 撤单 -> 跟单节点同步；失败不打断账户快照入库。

    `collected_at` 是节点**采集**这份快照的时刻（节点侧 `mt5_link_at`）。
    拿它跟下发完成时刻相减，就能量出「主节点撤单 -> 跟单收到指令」的
    端到端延迟 —— 排查「跟得太慢」时先看这个数，不要猜。
    """
    t0 = time.time()
    try:
        from . import leader_close_sync
        result = await leader_close_sync.on_snapshot(
            state.store, node_id, positions, orders,
            cancelled_orders=cancelled_orders,
        )
    except Exception:  # noqa: BLE001
        logger.exception("leader_close_sync failed for node %s", node_id)
        return
    if result.get("released"):
        try:
            await _release_node_busy({"released": result["released"]})
        except Exception:  # noqa: BLE001
            logger.exception("release after leader_close_sync failed for node %s", node_id)
    sent = (result.get("partial_sent") or 0) + (result.get("partial_queued") or 0)
    if sent:
        latency = time.time() - t0
        total = None
        if collected_at:
            total = time.time() - float(collected_at)
        logger.info(
            "leader-cancel-latency node %s -> %d 条撤单指令已下发，"
            "服务端处理 %.0f ms，节点采集到下发 %.0f ms",
            node_id, sent, latency * 1000, (total or 0) * 1000,
        )


async def _run_limit_watch(node_id: str, orders: list) -> None:
    """限价挂单监听不得挡住账户快照入库。"""
    try:
        from . import limit_watch
        await limit_watch.handle_account_orders(node_id, orders)
    except Exception:  # noqa: BLE001
        logger.exception("limit_watch failed for node %s", node_id)


def _magics_of(rows: list) -> set[int]:
    out: set[int] = set()
    for row in rows:
        try:
            out.add(int((row or {}).get("magic") or 0))
        except (TypeError, ValueError):
            continue
    return out


def mt5_link_state(data: dict) -> str:
    """节点上报的终端链路状态；缺失或非法一律按 unknown。

    unknown 的含义是「不知道」：服务端据此照常下发，由节点侧闸门最终把关。
    把 unknown 当成 offline 会误伤所有还没升级的旧节点。
    """
    return mt5_link.normalize_link_state((data or {}).get("mt5_link"))


def _snapshot_books_readable(data: dict) -> bool:
    """持仓账本是否可读。读失败绝不能拿去对账。

    新节点显式带 `books_ok=false`；旧节点读失败时会发空账户 + 空持仓 + 空报价，
    也不能当成真空仓。真正的空仓快照会带上 login/balance 等账户字段。
    """
    if data.get("books_ok") is False:
        return False
    account = data.get("account") or {}
    quotes = data.get("quotes") or {}
    prices = data.get("prices") or {}
    if not account and not quotes and not prices:
        positions = data.get("positions") or []
        orders = data.get("orders") or []
        if not positions and not orders:
            return False
    return True


async def _reconcile_strategy_tasks(
    node_id: str, positions: list, orders: list | None = None,
) -> None:
    """用账户快照兜底收口：快照里已经没有的魔术号，对应子任务判为已平仓。

    判据是「持仓 ∪ 挂单」：只看持仓的话，限价开仓的任务在挂单成交前会被误判成
    已平仓而提前收口、释放节点占位，那张挂单就成了没人监控的孤儿单。
    """
    magics = _magics_of(positions) | _magics_of(orders or [])
    hits = _reconcile_hits.setdefault(node_id, {})
    for done in await group_persist.reconcile_node_positions(
        node_id, magics, hits=hits,
    ):
        logger.info(
            "task %s reconciled from account snapshot of %s", done.get("task_id"), node_id,
        )
        await _release_node_busy(done)


async def _on_trade_result(node_id: str, data: dict) -> None:
    """处理成交回报：唤醒轮询等待者、释放执行锁、落库、推送后台。

    strategy 分组链路的回报只更新 group_task_dispatch；命中后不再走 normal 链路的
    signal_dispatch，两张明细表互不写入。子任务号优先由回报里的 magic 反查（最精确），
    其次按 task_id / signal_id 回退，兼容尚未上报魔术号的旧版节点客户端。
    """
    store = state.store
    balance_before_open = data.pop("balance_before_open", None)
    signal_id = data.get("signal_id", "")
    symbol = data.get("symbol", "")
    # 轮询模式正等待该回报，唤醒对应 future
    results.resolve(signal_id, node_id, data)
    dispatch_id = group_rules.subtask_id_from_magic(data.get("magic"))
    # normal 链路的执行锁只对 normal 回报有意义；strategy 回报不能去动它，
    # 否则会把同节点同品种正在途的 normal 订单的保护提前解除
    if symbol and dispatch_id is None:
        await store.release_exec_lock(node_id, symbol)

    handled = await group_persist.update_dispatch_result(
        node_id=node_id, result=data, dispatch_id=dispatch_id,
        task_id=data.get("task_id"), signal_id=signal_id, opening_balance=balance_before_open,
    )
    if handled is None:
        status = "done" if data.get("success") else "failed"
        await persist.update_dispatch_result(
            signal_id, node_id, status, data,
            skip_code=None if data.get("success") else signal_codes.SKIP_ERROR_MT5,
        )
    else:
        # 首单失败会让子任务直接收口，此时要放开该节点该品种的占位
        await _release_node_busy(handled)
        if dispatch_id is not None:
            await ai_follow_first_open.record(node_id, dispatch_id, data, balance_before_open)
    await manager.broadcast_admin(
        {"type": "trade_result", "data": {"node_id": node_id, **data}}
    )


async def _on_deals_report(node_id: str, data: dict) -> None:
    """处理节点上报的历史成交明细。

    节点侧是增量采集（带重叠窗口），同一批成交重传是常态，落库靠
    (node_id, deal_id) 唯一键幂等去重（见 deal_store.save_deals）。

    account 是节点同时上报的账户快照，冗余进每条成交 —— 收益率的分母
    （区间期初权益）靠它算，缺了就永远算不出收益率。

    入库后回填来源（信号 / 策略 / 手工 / 终端），再广播给管理端，
    订单历史页可实时追加。
    """
    rows = data.get("deals") or []
    if not isinstance(rows, list) or not rows:
        return
    account = data.get("account") if isinstance(data.get("account"), dict) else None
    inserted = await deal_store.save_deals(node_id, rows, account=account)
    if inserted:
        logger.info("node %s saved %s deals", node_id, inserted)
        # 回填来源：节点不知道这单属于哪个信号/策略/手工操作
        await deal_store.backfill_sources(
            node_id, [int(r.get("deal_id") or 0) for r in rows if r.get("deal_id")]
        )
    await manager.broadcast_admin(
        {"type": "deals", "data": {"node_id": node_id, "inserted": inserted}}
    )


async def _on_risk_event(node_id: str, data: dict) -> None:
    """处理账户级风控事件：可选回写配置（次数耗尽关闭），并广播管理端。"""
    store = state.store
    risk_payload = data.get("risk")
    if isinstance(risk_payload, dict):
        try:
            updated = await node_service.apply_risk_state(store, node_id, risk_payload)
            if updated is not None:
                data = {**data, "risk": updated.get("risk")}
        except ValueError as e:
            logger.warning("risk state apply rejected for %s: %s", node_id, e)
    await manager.broadcast_admin(
        {"type": "risk_event", "data": {"node_id": node_id, **data}}
    )


async def _flush_pending_stops(node_id: str, ws: WebSocket) -> None:
    """补发节点离线期间攒下的策略终止指令。

    CLOSE 信号到达时若目标节点不在线，服务端会强制收口并放开占位，但 MT5 里的
    持仓仍在。指令暂存在 Redis，节点一回来就补发，由节点按魔术号平掉残留持仓。
    """
    try:
        commands = await state.store.pop_pending_stops(node_id)
    except Exception:  # noqa: BLE001
        logger.exception("load pending stops failed for %s", node_id)
        return
    for cmd in commands:
        try:
            await ws.send_json(cmd)
            logger.info(
                "node %s pending command resent (cmd=%s task=%s magic=%s)",
                node_id, cmd.get("cmd"), cmd.get("task_id"), cmd.get("magic"),
            )
        except Exception:  # noqa: BLE001
            logger.warning("resend pending stop to %s failed", node_id)
            return


async def _resend_cancel_pending_orphans(node_id: str, ws: WebSocket) -> None:
    """节点重连时补发「主节点撤单同步」。

    子任务在下发撤单指令时就已按 done 收口，所以这里通常查不到东西；
    这是 `pending_stop` 队列丢失时的兜底：节点上若还有来源为 leader_cancel
    的未收口子任务，按魔术号再撤一次挂单（幂等，不平仓）。
    """
    try:
        subtasks = await group_persist.cancel_pending_orphans(node_id)
    except Exception:  # noqa: BLE001
        logger.exception("load cancel-pending orphans failed for %s", node_id)
        return
    for subtask in subtasks:
        try:
            cmd = group_dispatcher.build_strategy_cancel_pending_command(
                signal_id=subtask.get("signal_id") or "",
                task_id=int(subtask.get("task_id") or 0),
                dispatch_id=int(subtask.get("dispatch_id") or 0),
                magic=subtask.get("magic"),
                group_id=subtask.get("group_id") or "",
                symbol=subtask.get("symbol"),
                reason="leader_cancelled",
            )
            await ws.send_json(cmd)
            logger.info(
                "node %s cancel-pending resent on resume (dispatch=%s magic=%s)",
                node_id, subtask.get("dispatch_id"), subtask.get("magic"),
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "resend cancel-pending for %s to %s failed",
                subtask.get("dispatch_id"), node_id,
            )
            return


async def _resume_strategy_tasks(node_id: str, ws: WebSocket) -> None:
    """节点重连后重建仍未收口的策略监控（不重复下首单）。

    MT5 持仓在节点掉线期间依然存在，若不恢复监控就没人负责加仓与平仓判定，
    该节点该品种也会因为子任务一直不收口而被互斥占位卡住。

    已进入终止流程（closing / stop_requested_at）的子任务改发 strategy_stop，
    避免把「决定要停」的任务又恢复成继续跑。
    """
    try:
        subtasks = await group_persist.resumable_tasks(node_id)
    except Exception:  # noqa: BLE001
        logger.exception("load resumable tasks failed for %s", node_id)
        return
    for subtask in subtasks:
        try:
            status = str(subtask.get("status") or "")
            stop_requested = subtask.get("stop_requested_at") is not None
            if status == "closing" or stop_requested:
                cmd = group_dispatcher.build_strategy_stop_command(
                    subtask.get("signal_id") or f"resume_stop_{subtask.get('dispatch_id')}",
                    subtask.get("task_id"),
                    subtask.get("dispatch_id"),
                    subtask.get("magic"),
                    subtask.get("group_id") or "",
                    subtask.get("symbol"),
                    reason="resume_pending_stop",
                )
                await ws.send_json(cmd)
                logger.info(
                    "node %s pending stop resent on resume (dispatch=%s magic=%s)",
                    node_id, subtask.get("dispatch_id"), subtask.get("magic"),
                )
                continue
            smc = None
            try:
                smc = await state.store.get_task_smc(int(subtask.get("task_id") or 0))
            except Exception:  # noqa: BLE001
                logger.exception(
                    "load smc snapshot failed for task %s", subtask.get("task_id"),
                )
            await ws.send_json(
                group_dispatcher.build_strategy_resume_command(subtask, smc=smc)
            )
            logger.info(
                "node %s resume strategy subtask %s (magic=%s)",
                node_id, subtask.get("dispatch_id"), subtask.get("magic"),
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "send resume for subtask %s to %s failed", subtask.get("dispatch_id"), node_id,
            )
            return


def _as_id(value: object) -> int | None:
    """把回报里的 id 字段安全转成正整数；非法值一律当作缺失。"""
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return num or None


def _locator(data: dict) -> tuple[int | None, int | None]:
    """从回报里解出定位子任务用的 (子任务号, 主任务号)。

    字段来自节点上报，可能是任意类型；解析失败只当作缺失，不能让整条会话中断。
    """
    dispatch_id = data.get("dispatch_id") or group_rules.subtask_id_from_magic(
        data.get("magic")
    )
    return _as_id(dispatch_id), _as_id(data.get("task_id"))


async def _on_deals_report(node_id: str, data: dict) -> None:
    """处理节点上报的历史成交明细。

    节点侧是增量采集（带重叠窗口），同一批成交重传是常态，落库靠
    (node_id, deal_id) 唯一键幂等去重（`deal_store.save_deals`）。

    account 是节点同时上报的账户快照，冗余进每条成交 ——
    收益率的分母（区间期初权益）靠它算，缺了就永远算不出收益率。

    入库后回填来源（信号 / 策略 / 手工 / 终端），再广播给管理端，
    概览页可以实时刷新。
    """
    rows = data.get("deals") or []
    if not isinstance(rows, list) or not rows:
        return
    account = data.get("account") if isinstance(data.get("account"), dict) else None
    inserted = await deal_store.save_deals(node_id, rows, account=account)
    if inserted:
        logger.info("node %s saved %s deals", node_id, inserted)
        # 回填来源：节点不知道这单属于哪个信号/策略/手工操作
        deal_ids = [int(r.get("deal_id") or 0) for r in rows if r.get("deal_id")]
        await deal_store.backfill_sources(node_id, deal_ids)
        if any(type(row.get("magic")) is int and group_rules.subtask_id_from_magic(row["magic"]) is not None for row in rows):
            await ai_follow_first_open.record_unreported_opens(node_id, deal_ids)
    await manager.broadcast_admin(
        {"type": "deals", "data": {"node_id": node_id, "inserted": inserted}}
    )


async def _on_strategy_progress(node_id: str, data: dict) -> None:
    """策略运行期上报：刷新子任务快照，状态变更事件入事件流。"""
    dispatch_id, task_id = _locator(data)
    if dispatch_id is None and task_id is None:
        logger.debug("strategy_progress without locator from %s", node_id)
        return
    await group_persist.record_strategy_progress(
        node_id=node_id, data=data, dispatch_id=dispatch_id, task_id=task_id,
    )
    await _consume_manual_on_pending(node_id, data, task_id)
    await manager.broadcast_admin(
        {"type": "strategy_progress", "data": {"node_id": node_id, **data}}
    )


async def _consume_manual_on_pending(
    node_id: str, data: dict, task_id: Optional[int],
) -> None:
    """手动分散仓挂出即消费：从策略配置里摘掉这一块。

    客户的要求：手动单触发完成一次之后，后续就从参数里面删除，
    下一次信号得等客户重新敲数字。

    幂等由 `consume_manual_scatter` 保证（已摘掉就直接返回 False）。
    """
    if str(data.get("event") or "").strip() != "manual_pending":
        return
    detail = data.get("detail")
    detail = detail if isinstance(detail, dict) else {}
    rule_type = detail.get("rule_type")
    try:
        rule_type = int(rule_type)
    except (TypeError, ValueError):
        return
    if rule_type not in (1, 2):
        return
    sid = await group_persist.task_strategy_id(task_id or 0)
    if not sid:
        return
    if await group_persist.consume_manual_scatter(sid, rule_type):
        logger.info(
            "node %s task %s manual scatter consumed from strategy %s",
            node_id, task_id, sid,
        )
        await _refresh_strategy_cache(sid)


async def _refresh_strategy_cache(strategy_id: str) -> None:
    """配置落库后刷新 Redis 里的策略缓存。

    缓存是分发时读策略的权威入口（见 group_dispatcher 的 store.get_strategy），
    不刷新的话下一条信号还会带上刚被消费掉的手动单。
    """
    store = state.store
    if not store or not strategy_id:
        return
    try:
        from . import strategy_service

        async with strategy_service.SessionLocal() as s:
            row = await s.get(strategy_service.TradingStrategy, strategy_id)
            if row is None:
                return
            d = strategy_service.strategy_row_to_dict(row)
        await store.cache_strategy(d)
    except Exception as e:  # noqa: BLE001
        logger.warning("refresh strategy cache failed %s: %s", strategy_id, e)


async def _on_strategy_finished(node_id: str, data: dict) -> None:
    """策略结束上报：子任务收口并释放该节点该品种的互斥占位。"""
    dispatch_id, task_id = _locator(data)
    if dispatch_id is None and task_id is None:
        logger.debug("strategy_finished without locator from %s", node_id)
        return
    finished = await group_persist.finish_subtask(
        node_id=node_id, data=data, dispatch_id=dispatch_id, task_id=task_id,
    )
    await _release_node_busy(finished)
    await manager.broadcast_admin(
        {"type": "strategy_finished", "data": {"node_id": node_id, **data}}
    )


async def _on_strategy_update_ack(node_id: str, data: dict) -> None:
    """热推回执：逐字段结论落成任务事件，前端实时看到「改了什么、生效没」。"""
    dispatch_id, task_id = _locator(data)
    if dispatch_id is None and task_id is None:
        logger.debug("strategy_update_ack without locator from %s", node_id)
        return
    await group_persist.record_strategy_update_ack(
        node_id=node_id, data=data, dispatch_id=dispatch_id, task_id=task_id,
    )
    await manager.broadcast_admin(
        {"type": "strategy_update_ack", "data": {"node_id": node_id, **data}}
    )


async def _release_node_busy(result: dict | None) -> None:
    """释放持久化层回传的组内节点占位，让该节点能接收本分组的下一条策略信号。"""
    store = state.store
    if not store or not result:
        return
    for group_id, node_id in result.get("released", []):
        await store.release_group_node_busy(group_id, node_id)
        logger.info("group %s node %s released", group_id, node_id)
    if result.get("released"):
        from .follow_service import _refresh_groups
        await _refresh_groups(store, {gid for gid, _ in result["released"]})


async def _update_node_mt5(node_id: str, ws: WebSocket, data: dict) -> None:
    """处理 hello：校验登录号，并回填 MT5 服务器（登录号以节点绑定为准）。"""
    reported = mt5_identity.extract_reported_login(data)
    await _enforce_login_match(node_id, ws, reported)

    store = state.store
    node = await store.get_node(node_id)
    if not node:
        return
    server = data.get("server")
    if server:
        node["mt5_server"] = server
        await store.cache_node(node)
        # 同时落库：Redis 只是缓存，缓存被清或节点离线后服务器名就不见了，
        # 面板上的「服务器」位会变空。落库后它一直可查。
        try:
            await node_service.report_mt5_server(store, node_id, server)
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist mt5_server for node %s failed: %s", node_id, exc)
