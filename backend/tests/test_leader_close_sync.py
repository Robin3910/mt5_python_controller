"""主节点平仓 -> 跟单节点**同步平仓**（按笔配对，不是终止任务）。

背景：非网格策略（市价/限价开仓、AI 逆势加仓）在节点侧的既有语义是「空仓即收口」：
`market_hub` 读到连续空仓发 `GONE`，`strategy_runner` 撤挂单后 `_finish("done")`。
所以服务器**不需要**下发 `strategy_stop` —— 只需要把「被平掉的那一笔」同步到
跟单节点，剩下的交给节点自己收口。

覆盖的红线：
- 感知：持仓快照对比能检出被平掉的笔（手动/券商止盈止损/系统平仓一视同仁）。
- 映射：主从按开仓时间顺序配对；**不是**按 ticket 直传（跨账户 ticket 独立）。
- 场景 1：全部平完 -> 每笔都同步 -> 跟单侧自然空仓收口。
- 场景 2：只平一笔 -> 只同步一笔 -> 跟单侧不空仓，任务继续跑。
- 网格：`hold_when_empty=True` -> 只平仓、不收口。
- 逃生口：`stop_cascade_enabled=False` 不检出、不下发。
- 方向性：跟单节点上报的快照不触发任何同步（跟单员平仓不得影响带单员）。
- 基线：首次见到节点只建基线；空仓快照是有效对比起点。
- 配对错位：主从笔数不一致时降级（WARNING + 不平仓），宁可不平也不错平。
- 离线：下发失败入 `pending_stop` 队列等重连补发。
- 兜底：主节点已结束、跟单节点也已空仓但子任务未收口 -> 强制收口。
"""

import pytest
from datetime import datetime
from sqlalchemy import delete, select

from app import (
    follow_service,
    group_persist,
    group_service,
    leader_close_sync,
    redis_store,
)
from app.connections import manager
from app.config import Config
from app.db import SessionLocal, init_db
from app.group_dispatcher import GroupDispatcher
from app.group_rules import subtask_magic
from app.models import GroupCreate, GroupUpdate
from app.orm import (
    GroupFollowerNode,
    GroupSignalTask,
    GroupTaskDispatch,
    GroupTaskEvent,
    Node,
    NodeGroup,
    NodeGroupMember,
    Role,
    SignalDispatch,
    SignalHistory,
    TradingStrategy,
    User,
    UserRole,
)
from app.parser import TradingSignal
from app.redis_store import RedisStore
from app.strategy_templates import (
    RULE_TYPE_RISK_SIZED,
    TEMPLATE_2_ID,
    TEMPLATE_2_NAME,
)

_TABLES = (
    GroupTaskEvent,
    GroupTaskDispatch,
    GroupSignalTask,
    GroupFollowerNode,
    NodeGroupMember,
    NodeGroup,
    TradingStrategy,
    SignalDispatch,
    SignalHistory,
)

BASE = Config.NODE_TASK_MAGIC_BASE


@pytest.fixture
async def store():
    await init_db()
    async with SessionLocal() as s:
        for table in _TABLES:
            await s.execute(delete(table))
        await s.execute(delete(UserRole))
        await s.execute(delete(Role))
        await s.execute(delete(User))
        await s.commit()
    import fakeredis

    st = RedisStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    # 清掉上一轮用例可能残留的基线（fakeredis 每次新建，这里是防御性写法）
    manager.nodes.clear()
    manager.admins.clear()
    yield st
    manager.nodes.clear()
    manager.admins.clear()


def mk_node(node_id, *, enabled=True, owner_user_id=None, **kw):
    d = {
        "node_id": node_id,
        "name": node_id,
        "enabled": enabled,
        "mt5_login": abs(hash(node_id)) % 100000,
        "filters": None,
        "created_at": 0,
        "owner_user_id": owner_user_id,
    }
    d.update(kw)
    return d


async def online(store, *nodes):
    """节点入库 + 置为在线。"""
    async with SessionLocal() as session:
        for node in nodes:
            row = await session.get(Node, node["node_id"])
            if row is None:
                session.add(
                    Node(
                        node_id=node["node_id"],
                        name=node["name"],
                        mt5_login=node["mt5_login"],
                        owner_user_id=node.get("owner_user_id"),
                        enabled=node.get("enabled", True),
                        is_primary=node.get("is_primary", False),
                    )
                )
        await session.commit()
    for n in nodes:
        await store.cache_node(n)
        manager.nodes[n["node_id"]] = object()


_strategy_seq = iter(range(1, 10_000))


async def mk_strategy(store, *, symbol="XAUUSD", owner_user_id=None,
                      entry_mode=None):
    sid = f"sty_lcs{next(_strategy_seq)}"
    rule = {
        "type": RULE_TYPE_RISK_SIZED, "status": 1, "action": "all",
        "risk_amount": 300.0, "rr_ratio": 2.5, "base_ratio": 30.0,
        "add_batches": 2, "max_total_lot": 0.0,
        "breakeven_enabled": False, "breakeven_times": 1.0,
    }
    if entry_mode:
        rule["entry_mode"] = entry_mode
    row = {
        "strategy_id": sid,
        "name": f"趋势策略{sid}",
        "template_id": TEMPLATE_2_ID,
        "template_name": TEMPLATE_2_NAME,
        "symbol": symbol,
        "enabled": True,
        "rules": [rule],
        "remark": None,
        "created_at": 0,
    }
    async with SessionLocal() as s:
        s.add(
            TradingStrategy(
                strategy_id=sid,
                name=row["name"],
                template_id=row["template_id"],
                template_name=row["template_name"],
                symbol=row["symbol"],
                enabled=True,
                config_json=row["rules"],
                owner_user_id=owner_user_id,
            )
        )
        await s.commit()
    await store.cache_strategy(row)
    return row


async def mk_leader(store):
    async with SessionLocal() as s:
        role = Role(code="mk_leader_lcs", name="带单员", capabilities='["follow_leader"]')
        s.add(role)
        await s.flush()
        role_id = role.id
        user = User(
            username="mkleaderlcs", display_name="带单员", role="user",
            is_active=True, password_hash="x",
        )
        s.add(user)
        await s.flush()
        user_id = user.id
        s.add(UserRole(user_id=user_id, role_id=role_id))
        await s.commit()
    return user_id


async def mk_group(store, name, node_ids, *, strategy=None, owner_user_id=None,
                   stop_cascade_enabled=True):
    strategy = strategy or await mk_strategy(store, owner_user_id=owner_user_id)
    return await group_service.create_group(
        store,
        GroupCreate(
            name=name, enabled=True, dispatch_mode="sync",
            strategy_id=strategy["strategy_id"], node_ids=list(node_ids),
            stop_cascade_enabled=stop_cascade_enabled,
        ),
        owner_user_id=owner_user_id,
    )


async def add_follower(store, group_id, node_id, *, leader_user_id,
                       leader_primary_node_id="nd_leader"):
    async with SessionLocal() as session:
        node = await session.get(Node, node_id)
        node.owner_user_id = 99
        await session.commit()
    await follow_service.add_following(
        store,
        group_id=group_id, node_id=node_id,
        follower_user_id=99, leader_user_id=leader_user_id,
        leader_primary_node_id=leader_primary_node_id,
    )


def capture_sender(sent, *, online_nodes=None):
    async def fake_send(node_id, msg):
        if online_nodes is not None and node_id not in online_nodes:
            return False
        sent.append((node_id, msg))
        return True

    return fake_send


async def setup_pair(store, *, stop_cascade_enabled=True, name="同步平仓组",
                     entry_mode=None):
    """建一个带单组 + 一个跟单节点，跑一次分发；返回 (group, leader_sub, follower_sub)。"""
    leader_id = await mk_leader(store)
    await online(store, mk_node("nd_leader", owner_user_id=leader_id, is_primary=True))
    await online(store, mk_node("nd_f"))
    strategy = await mk_strategy(store, owner_user_id=leader_id, entry_mode=entry_mode)
    group = await mk_group(
        store, name, ["nd_leader"], strategy=strategy,
        owner_user_id=leader_id, stop_cascade_enabled=stop_cascade_enabled,
    )
    await add_follower(store, group["group_id"], "nd_f", leader_user_id=leader_id)
    # 分发需要一个真正能 send_json 的连接，否则子任务会被标成 offline（终态），
    # 后续巡检按「未收口子任务」查不到它们。
    sent: list = []
    orig = manager.send_to_node
    manager.send_to_node = capture_sender(sent)
    try:
        await GroupDispatcher(store).dispatch(
            TradingSignal(action="BUY", symbol="XAUUSD", volume=0.1, stop_loss=2397.0,
                          entry_price=2400.0),
            f"sig_lcs_{name}",
        )
    finally:
        manager.send_to_node = orig
    rows = await subtask_rows(group["group_id"])
    leader = next(r for r in rows if r["node_id"] == "nd_leader")
    follower = next(r for r in rows if r["node_id"] == "nd_f")
    assert leader["task_id"] == follower["task_id"], "前置：同一主任务"
    assert leader["status"] not in ("offline", "failed"), "前置：主节点子任务应已下发"
    assert follower["status"] not in ("offline", "failed"), "前置：跟单子任务应已下发"
    return group, leader, follower


async def subtask_rows(group_id):
    async with SessionLocal() as s:
        rows = (
            await s.execute(
                select(GroupTaskDispatch)
                .where(GroupTaskDispatch.group_id == group_id)
                .order_by(GroupTaskDispatch.id.asc())
            )
        ).scalars().all()
        return [
            {
                "id": r.id, "node_id": r.node_id, "task_id": r.task_id,
                "status": r.status, "stop_source": r.stop_source,
                "magic": r.magic, "hold_when_empty": r.hold_when_empty,
            }
            for r in rows
        ]


def pos(ticket: int, magic: int, *, time: float, symbol="XAUUSD", volume=0.1,
        side="BUY", comment: str | None = None) -> dict:
    row = {
        "ticket": ticket, "magic": magic, "symbol": symbol,
        "type": side, "volume": volume, "time": time,
    }
    # comment 可选：不传就没有档位备注（老节点 / 券商改写备注），
    # 配对只能走开仓顺序那条回落路径。
    if comment is not None:
        row["comment"] = comment
    return row


async def seed_account(store, node_id: str, positions: list, orders: list | None = None,
                       updated_at: float | None = None):
    prev = await store.get_account(node_id) or {}
    await store.save_account(node_id, {
        "node_id": node_id, "login": 1, "positions": positions,
        # 不传 orders 时沿用上一份快照：fixture 只关心持仓时不会把挂单意外清掉
        "orders": list(orders) if orders is not None else list(prev.get("orders") or []),
        "prices": {}, "quotes": {},
        # 快照新鲜度：部分撤单靠它区分「跟单侧真没这一档」与「快照还没到」
        "updated_at": updated_at if updated_at is not None else prev.get("updated_at"),
    })


async def seed_baseline(store, node_id: str, positions: list):
    """模拟「上一轮」快照已落基线（首见只建基线，测试要显式推进一轮）。"""
    await leader_close_sync.on_snapshot(store, node_id, positions)


async def set_leader_positions(store, node_id, positions):
    """更新主节点账户快照（巡检从账户读的是它，但基线由 on_snapshot 推进）。"""
    await seed_account(store, node_id, positions)


# ---------------------------------------------------------------------------
# ① / ② 全平 / 只平一笔
# ---------------------------------------------------------------------------
async def test_all_positions_closed_syncs_every_close(store, monkeypatch):
    """场景 1：主节点 3 笔全平 -> 跟单节点收到 3 条 close(ticket)，**没有** strategy_stop。"""
    group, leader, follower = await setup_pair(store)

    # 主节点开 3 笔（同一 magic，按开仓时间排：t0 < t1 < t2）
    m_lead = leader["magic"]
    m_f = follower["magic"]
    lead_pos = [
        pos(1001, m_lead, time=100.0),
        pos(1002, m_lead, time=200.0),
        pos(1003, m_lead, time=300.0),
    ]
    # 跟单节点 3 笔同序（ticket 独立）：t0 < t1 < t2
    f_pos = [
        pos(2001, m_f, time=110.0),
        pos(2002, m_f, time=210.0),
        pos(2003, m_f, time=310.0),
    ]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    # 首轮：只建基线
    await seed_baseline(store, "nd_leader", lead_pos)
    # 第二轮：主节点全平
    await seed_account(store, "nd_leader", [])

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))

    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])
    assert out["sent"] == 3, f"应下发 3 条 close，实际 {out}"
    closes = [m for n, m in sent if m.get("cmd") == "close"]
    assert len(closes) == 3, "每条被平掉的笔都应同步一条 close"
    assert all(c["close_target"] == "ticket" for c in closes)
    assert {c["close_ticket"] for c in closes} == {2001, 2002, 2003}, \
        "应按开仓顺序配对到跟单节点自己的 ticket"
    assert not [m for n, m in sent if m.get("cmd") == "strategy_stop"], \
        "新版**不得**下发 strategy_stop（任务由节点侧空仓自然收口）"

    # 子任务没有被服务器收口/标 closing —— 交给节点侧空仓收口
    rows = await subtask_rows(group["group_id"])
    f_row = next(r for r in rows if r["node_id"] == "nd_f")
    assert f_row["status"] not in ("failed", "closing"), \
        "服务器不应强制收口跟单子任务"


async def test_partial_close_syncs_only_one(store, monkeypatch):
    """场景 2：主节点只平第 3 笔 -> 只平跟单节点第 3 笔，任务继续。"""
    group, leader, follower = await setup_pair(store, name="部分平仓组")
    m_lead = leader["magic"]
    m_f = follower["magic"]
    lead_pos = [
        pos(1001, m_lead, time=100.0),
        pos(1002, m_lead, time=200.0),
        pos(1003, m_lead, time=300.0),
    ]
    f_pos = [
        pos(2001, m_f, time=110.0),
        pos(2002, m_f, time=210.0),
        pos(2003, m_f, time=310.0),
    ]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    remaining = lead_pos[:2]  # 只平第 3 笔
    await seed_account(store, "nd_leader", remaining)

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", remaining)

    assert out["sent"] == 1, "只应同步 1 笔"
    closes = [m for n, m in sent if m.get("cmd") == "close"]
    assert len(closes) == 1
    assert closes[0]["close_ticket"] == 2003, "第 3 笔应对应跟单节点第 3 笔"

    f_row = next(r for r in await subtask_rows(group["group_id"])
                 if r["node_id"] == "nd_f")
    assert f_row["status"] not in ("failed", "closing", "done"), \
        "只平一笔不应结束任务（跟单侧还应继续跑）"


async def test_grid_strategy_only_closes_not_stops(store, monkeypatch):
    """网格（hold_when_empty=True）：只同步平仓，任务不停。"""
    group, leader, follower = await setup_pair(store, name="网格组")
    # 把跟单子任务标成 hold_when_empty（网格的真实落库语义）
    async with SessionLocal() as s:
        row = await s.get(GroupTaskDispatch, follower["id"])
        row.hold_when_empty = True
        await s.commit()

    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(3001, m_lead, time=100.0)]
    f_pos = [pos(4001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_leader", [])

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    await leader_close_sync.on_snapshot(store, "nd_leader", [])

    assert [m["cmd"] for n, m in sent] == ["close"]
    rows = await subtask_rows(group["group_id"])
    f_row = next(r for r in rows if r["node_id"] == "nd_f")
    assert f_row["status"] == "opened" or f_row["status"] == "running" \
        or f_row["status"] not in ("done", "failed"), "网格任务应继续运行"


# ---------------------------------------------------------------------------
# ③ 逃生口
# ---------------------------------------------------------------------------
async def test_disabled_switch_suppresses_sync(store, monkeypatch):
    """stop_cascade_enabled=False：不检出、不下发。"""
    group, leader, follower = await setup_pair(
        store, stop_cascade_enabled=False, name="关闭组",
    )
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(5001, m_lead, time=100.0)]
    f_pos = [pos(6001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_account(store, "nd_leader", [])

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])
    assert out["sent"] == 0 and out["queued"] == 0
    assert sent == [], "关闭同步平仓后不得下发任何指令"


# ---------------------------------------------------------------------------
# ④ 方向性
# ---------------------------------------------------------------------------
async def test_follower_snapshot_does_not_sync(store, monkeypatch):
    """跟单节点上报快照不触发同步 —— 跟单员自己平仓不得影响带单员。"""
    group, leader, follower = await setup_pair(store, name="方向组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(7001, m_lead, time=100.0)]
    f_pos = [pos(8001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    # 即便跟单节点有基线，它的快照也不触发任何同步
    await seed_baseline(store, "nd_f", f_pos)
    await seed_account(store, "nd_f", [])

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_f", [])
    assert out["sent"] == 0 and out["queued"] == 0, "跟单节点快照不得触发同步"
    assert sent == []


# ---------------------------------------------------------------------------
# ⑤ 基线规则
# ---------------------------------------------------------------------------
async def test_first_see_only_builds_baseline(store, monkeypatch):
    """首见：只建基线，不把当前持仓当成「刚被平掉」。"""
    group, leader, follower = await setup_pair(store, name="首见组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(9001, m_lead, time=100.0)]
    f_pos = [pos(10001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    # 没有先 seed_baseline，直接第一次 on_snapshot
    out = await leader_close_sync.on_snapshot(store, "nd_leader", lead_pos)
    assert out["sent"] == 0, "首次见到只能建基线"
    baseline = await store.get_leader_snapshot("nd_leader")
    assert baseline is not None and len(baseline) == 1


async def test_empty_baseline_after_full_close_detects(store, monkeypatch):
    """空基线是有效起点：上一轮就是空的，本轮出现后再全平也能正确检出。"""
    group, leader, follower = await setup_pair(store, name="先空后开组")
    m_lead, m_f = leader["magic"], follower["magic"]
    # 首轮：主节点空仓 -> 建空基线
    await seed_account(store, "nd_leader", [])
    await leader_close_sync.on_snapshot(store, "nd_leader", [])
    # 第二轮：开了 2 笔
    lead_pos = [pos(11001, m_lead, time=100.0), pos(11002, m_lead, time=200.0)]
    f_pos = [pos(12001, m_f, time=110.0), pos(12002, m_f, time=210.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await leader_close_sync.on_snapshot(store, "nd_leader", lead_pos)
    # 第三轮：全平
    await seed_account(store, "nd_leader", [])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])
    assert out["sent"] == 2


async def test_baseline_only_tracks_strategy_magics(store, monkeypatch):
    """普通手工单（非 strategy 魔术号）不进基线，平掉也不触发同步。"""
    group, leader, follower = await setup_pair(store, name="手工单组")
    m_lead, m_f = leader["magic"], follower["magic"]
    # 主节点上有一笔手工单（magic=0）
    manual = pos(13001, 0, time=50.0)
    lead_pos = [manual, pos(13002, m_lead, time=100.0)]
    f_pos = [pos(14001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    # 只平掉手工单
    await seed_account(store, "nd_leader", [pos(13002, m_lead, time=100.0)])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(
        store, "nd_leader", [pos(13002, m_lead, time=100.0)],
    )
    assert out["sent"] == 0, "手工单平仓不应同步到跟单节点"


# ---------------------------------------------------------------------------
# ⑥ 配对错位降级
# ---------------------------------------------------------------------------
async def test_count_mismatch_skips_close(store, monkeypatch):
    """主从笔数不一致 -> 降级不平仓（宁可不平，不错平）。"""
    group, leader, follower = await setup_pair(store, name="错位组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [
        pos(15001, m_lead, time=100.0),
        pos(15002, m_lead, time=200.0),
    ]
    # 跟单节点只开成了 1 笔（另一笔资金不足 / 券商拒单）
    f_pos = [pos(16001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    # 平掉 1 笔（剩 1 笔）—— 主基线 2 笔 vs 跟单 1 笔，无法配对
    await seed_account(store, "nd_leader", lead_pos[:1])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", lead_pos[:1])
    assert out["sent"] == 0 and out["queued"] == 0
    assert out["skipped"] >= 1
    assert sent == [], "配对不可信时不应下发任何 close"


# ---------------------------------------------------------------------------
# ⑥-b 按档位备注配对（跨节点唯一可靠的键）
# ---------------------------------------------------------------------------
async def test_comment_pairing_survives_count_mismatch(store, monkeypatch):
    """主从笔数不一致但档位备注可比 -> 仍要按备注配对并同步平仓。

    回归点：连续平仓时主节点基线越缩越短，跟单侧因为对不上而越攒越多，
    于是 `leader=2 follower=10` 触发「position count mismatch」整组降级，
    跟单侧的仓位永远平不掉（死锁）。按备注配对不受这个漂移影响。
    """
    group, leader, follower = await setup_pair(store, name="备注配对组")
    m_lead, m_f = leader["magic"], follower["magic"]
    # 主节点 2 笔（备注 R3B9 / R3B10），跟单侧 10 笔（含同样的 R3B9 / R3B10）
    lead_pos = [
        pos(15101, m_lead, time=100.0, comment="R3B9"),
        pos(15102, m_lead, time=200.0, comment="R3B10"),
    ]
    f_pos = [pos(16101 + i, m_f, time=110.0 + i, comment=f"R3B{i + 1}") for i in range(10)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    # 主节点把 R3B10 那笔平掉了
    await seed_account(store, "nd_leader", lead_pos[:1])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", lead_pos[:1])
    assert out["sent"] == 1, "备注可比时应按备注配对下发 close"
    # 下发的必须是跟单侧 R3B10 那一笔（票号 16110），不是按位置取的第一笔
    assert [m["close_ticket"] for _n, m in sent] == [16110]


async def test_comment_pairing_matches_base_position_across_task_ids(store, monkeypatch):
    """底仓备注 `S{task_id}` 在两个节点上 task_id 不同 -> 归一化成 `R3B0` 后仍可配对。"""
    group, leader, follower = await setup_pair(store, name="底仓备注组")
    m_lead, m_f = leader["magic"], follower["magic"]
    # 主节点底仓备注 S800801，跟单侧底仓备注 S900123（task_id 不同）
    lead_pos = [pos(15201, m_lead, time=100.0, comment="S800801")]
    f_pos = [pos(16201, m_f, time=110.0, comment="S900123")]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_leader", [])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])
    assert out["sent"] == 1, "底仓备注归一化后应能配对"
    assert [m["close_ticket"] for _n, m in sent] == [16201]


async def test_comment_pairing_prefers_comment_over_position(store, monkeypatch):
    """备注可比时以备注为准，不按开仓顺序取位。

    主节点两笔（R3B9 先、R3B10 后），跟单侧顺序被打乱（R3B10 在前）。
    按位置配对会平错那一笔，按备注配对才平对。
    """
    group, leader, follower = await setup_pair(store, name="备注优先组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [
        pos(15301, m_lead, time=100.0, comment="R3B9"),
        pos(15302, m_lead, time=200.0, comment="R3B10"),
    ]
    f_pos = [
        pos(16301, m_f, time=110.0, comment="R3B10"),
        pos(16302, m_f, time=120.0, comment="R3B9"),
    ]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    # 只平掉主节点的 R3B9 那笔
    await seed_account(store, "nd_leader", [lead_pos[1]])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [lead_pos[1]])
    assert out["sent"] == 1
    # 跟单侧的 R3B9 是 16302（不是位置上的第一笔 16301）
    assert [m["close_ticket"] for _n, m in sent] == [16302]


async def test_comment_pairing_falls_back_to_position_when_no_comment(store, monkeypatch):
    """备注缺失（老节点 / 券商改写）时回落开仓顺序配对，行为与旧版一致。"""
    group, leader, follower = await setup_pair(store, name="无备注回落组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(15401, m_lead, time=100.0), pos(15402, m_lead, time=200.0)]
    f_pos = [pos(16401, m_f, time=110.0), pos(16402, m_f, time=210.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    # 平掉第一笔
    await seed_account(store, "nd_leader", lead_pos[1:])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", lead_pos[1:])
    assert out["sent"] == 1
    assert [m["close_ticket"] for _n, m in sent] == [16401]


async def test_comment_pairing_does_not_close_same_ticket_twice(store, monkeypatch):
    """同一档位有多笔时，按备注配对要逐笔消耗，不得重复平同一张票。"""
    group, leader, follower = await setup_pair(store, name="同档多笔组")
    m_lead, m_f = leader["magic"], follower["magic"]
    # 主节点两笔同备注，跟单侧也两笔同备注
    lead_pos = [
        pos(15501, m_lead, time=100.0, comment="R3B9"),
        pos(15502, m_lead, time=200.0, comment="R3B9"),
    ]
    f_pos = [
        pos(16501, m_f, time=110.0, comment="R3B9"),
        pos(16502, m_f, time=210.0, comment="R3B9"),
    ]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_leader", [])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])
    assert out["sent"] == 2
    tickets = [m["close_ticket"] for _n, m in sent]
    assert sorted(tickets) == [16501, 16502], "两笔必须各平一次，不重复"
    assert len(set(tickets)) == 2


# ---------------------------------------------------------------------------
# ⑦ 离线补发
# ---------------------------------------------------------------------------
async def test_offline_follower_queues_close(store, monkeypatch):
    """跟单节点离线：close 入 pending_stop 队列，等重连补发。"""
    group, leader, follower = await setup_pair(store, name="离线组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(17001, m_lead, time=100.0)]
    f_pos = [pos(18001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_leader", [])

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node",
                        capture_sender(sent, online_nodes=set()))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])
    assert out["queued"] == 1 and out["sent"] == 0

    pending = await store.pop_pending_stops("nd_f")
    assert pending and pending[0]["cmd"] == "close"
    assert pending[0]["close_ticket"] == 18001


# ---------------------------------------------------------------------------
# ⑥-bis 主节点「全部平仓」后子任务已收口，仍须同步平仓到跟单节点
# ---------------------------------------------------------------------------
async def _mark_leader_subtask_terminal(group_id: str, dispatch_id: int,
                                       status: str = "done") -> None:
    """把主节点子任务落成终态（模拟 strategy_stop 后节点上报 strategy_finished）。"""
    async with SessionLocal() as s:
        row = await s.get(GroupTaskDispatch, dispatch_id)
        row.status = status
        row.finished_at = datetime.now()
        await s.commit()


async def test_sync_survives_terminal_leader_subtask(store, monkeypatch):
    """回归：主节点「全部平仓」-> 子任务已收口成终态 -> 跟单节点仍须被平掉。

    主节点「全部平仓」会先下发 `strategy_stop`，主节点平完仓立刻上报
    `strategy_finished`，主节点子任务收口成终态 `done`。若同步链路按
    「活跃子任务」定位主节点子任务，就再也查不到它 -> 拿不到 task_id ->
    不会给跟单节点下发任何 close -> 跟单节点的仓位留在盘上没人管。
    """
    group, leader, follower = await setup_pair(store, name="全平收口组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(21001, m_lead, time=100.0)]
    f_pos = [pos(22001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)

    # 主节点平完仓 -> 子任务收口成终态
    await _mark_leader_subtask_terminal(group["group_id"], leader["id"])
    await seed_account(store, "nd_leader", [])

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])

    assert out["sent"] == 1, f"主节点子任务已收口时仍须同步平仓，实际 {out}"
    closes = [m for n, m in sent if m.get("cmd") == "close"]
    assert len(closes) == 1
    assert closes[0]["close_target"] == "ticket"
    assert closes[0]["close_ticket"] == 22001, "应配对到跟单节点自己的那一笔"


async def test_sync_survives_terminal_both_sides(store, monkeypatch):
    """回归：主节点与跟单侧子任务都已收口，但跟单侧仓位还在 -> 仍要平。

    跟单子任务可能因别的原因先收口（甚至被强制收口成 failed），但它名下的
    仓位仍留在账户上。这时主节点的平仓依然要同步过去，否则仓位变成孤儿。
    """
    group, leader, follower = await setup_pair(store, name="双向收口组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(23001, m_lead, time=100.0)]
    f_pos = [pos(24001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)

    await _mark_leader_subtask_terminal(group["group_id"], leader["id"])
    await _mark_leader_subtask_terminal(group["group_id"], follower["id"], "failed")
    await seed_account(store, "nd_leader", [])

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])

    assert out["sent"] == 1, f"两侧都收口时仍须同步平仓，实际 {out}"
    closes = [m for n, m in sent if m.get("cmd") == "close"]
    assert closes and closes[0]["close_ticket"] == 24001


async def test_sync_skipped_when_follower_already_empty(store, monkeypatch):
    """回归：跟单侧仓位已经自己平掉了 -> 不下发多余的 close（幂等）。

    这是「两侧都已收口」的对偶：跟单侧没有仓位可平，就不该再发指令。
    """
    group, leader, follower = await setup_pair(store, name="跟单已空组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(25001, m_lead, time=100.0)]
    f_pos = [pos(26001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)

    await _mark_leader_subtask_terminal(group["group_id"], leader["id"])
    await seed_account(store, "nd_leader", [])
    await seed_account(store, "nd_f", [])  # 跟单侧已自己平掉

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])

    assert out["sent"] == 0, "跟单侧已无仓位时不应下发 close"
    assert not [m for n, m in sent if m.get("cmd") == "close"]


async def test_baseline_order_rows_do_not_break_pairing(store, monkeypatch):
    """回归：基线里混着挂单行时，配对与笔数校验仍须正确。

    基线是「持仓行 + 挂单行」合并存的。限价开仓成交前只有挂单，若把挂单行
    也算进配对索引，笔数校验会失真 -> 整组降级为「不平仓」。
    """
    group, leader, follower = await setup_pair(store, name="挂单混入组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(27001, m_lead, time=100.0)]
    f_pos = [pos(28001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    # 基线里塞一条同 magic 的挂单行（tpl_2 限价开仓的常态）
    await seed_baseline(store, "nd_leader", lead_pos)
    baseline = await store.get_leader_snapshot("nd_leader")
    baseline.append({
        "ticket": 999, "magic": m_lead, "symbol": "XAUUSD", "type": "BUY",
        "volume": 0.1, "time": 150.0, "kind": "order",
    })
    await store.set_leader_snapshot("nd_leader", baseline)

    await seed_account(store, "nd_leader", [])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])

    assert out["sent"] == 1, f"挂单行不应污染配对，实际 {out}"
    closes = [m for n, m in sent if m.get("cmd") == "close"]
    assert closes and closes[0]["close_ticket"] == 28001


async def test_channel_close_all_end_to_end_syncs_follower(store, monkeypatch):
    """端到端：主页「全部平仓」-> 主节点子任务收口 -> 跟单节点仍被平掉。

    完整复现用户遇到的场景：
      1. 用户在节点主页【频道跟单】->【跟单】->【当前明细】点最下方的【平仓】
         （mode=all）；
      2. 服务端给主节点下发 `strategy_stop` -> 主节点平掉仓位并上报
         `strategy_finished` -> 主节点子任务收口成终态 `done`；
      3. 主节点下一份账户快照到达 -> 快照比对检出平仓；
      4. 跟单节点必须收到对应的 `close(ticket)`。

    第 2 步之后主节点子任务已是终态 —— 这正是修复前跟单节点不跟随的原因。
    """
    group, leader, follower = await setup_pair(store, name="端到端全平组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(29001, m_lead, time=100.0), pos(29002, m_lead, time=200.0)]
    f_pos = [pos(30001, m_f, time=110.0), pos(30002, m_f, time=210.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)

    # ① mode=all：服务端先停主节点的任务（策略终止）
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    await GroupDispatcher(store).stop_magics_on_node(
        "nd_leader", [m_lead], signal_id="sig_ch_close", reason="manual_close_channel",
    )
    assert any(m.get("cmd") == "strategy_stop" for n, m in sent), \
        "mode=all 应先给主节点下发 strategy_stop"

    # ② 节点平完仓上报 strategy_finished -> 主节点子任务收口成终态
    await _mark_leader_subtask_terminal(group["group_id"], leader["id"])

    # ③ 主节点下一份账户快照：持仓已空
    await seed_account(store, "nd_leader", [])
    sent.clear()
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])

    # ④ 跟单节点必须收到对应笔数的 close
    closes = [m for n, m in sent if m.get("cmd") == "close"]
    assert out["sent"] == 2, f"跟单节点应收到 2 条 close，实际 {out}"
    assert len(closes) == 2
    assert all(c["close_target"] == "ticket" for c in closes)
    assert {c["close_ticket"] for c in closes} == {30001, 30002}, \
        "应按开仓顺序配对到跟单节点自己的票号"


# ---------------------------------------------------------------------------
# ⑧ 兜底收口
# ---------------------------------------------------------------------------
async def test_orphan_follower_subtask_is_forced_finished(store, monkeypatch):
    """本轮同步过平仓、两边都已空仓但跟单子任务未收口 -> 强制收口（僵尸任务兜底）。"""
    group, leader, follower = await setup_pair(store, name="兜底组")
    m_lead, m_f = leader["magic"], follower["magic"]
    lead_pos = [pos(19001, m_lead, time=100.0)]
    f_pos = [pos(20001, m_f, time=110.0)]
    await seed_account(store, "nd_leader", lead_pos)
    await seed_account(store, "nd_f", f_pos)
    await seed_baseline(store, "nd_leader", lead_pos)
    # 主节点平掉、跟单节点也已空仓（它自己先跟平了，但空仓收口还没到达）
    await seed_account(store, "nd_leader", [])
    await seed_account(store, "nd_f", [])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))

    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])
    assert out["orphans"] == 1, "跟单子任务应被兜底收口"
    f_row = next(r for r in await subtask_rows(group["group_id"])
                 if r["node_id"] == "nd_f")
    assert f_row["status"] == "failed"


async def test_alive_leader_task_is_not_orphaned(store, monkeypatch):
    """主节点仍在挂单（限价未成交）：即使跟单侧空仓也不收口（任务还活着）。"""
    group, leader, follower = await setup_pair(store, name="挂单组")
    m_lead = leader["magic"]
    order = {"magic": m_lead, "ticket": 1}
    await seed_account(store, "nd_leader", [], orders=[order])
    await seed_account(store, "nd_f", [])
    # 首轮：建基线（主节点空仓，任务在挂单中）
    await seed_baseline(store, "nd_leader", [])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    # 第二轮：主节点仍为空仓 + 挂单 -> 跟单子任务不算孤儿
    out = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=[order],
    )
    assert out["orphans"] == 0
    f_row = next(r for r in await subtask_rows(group["group_id"])
                 if r["node_id"] == "nd_f")
    assert f_row["status"] != "failed", "主节点还有挂单时不得收口跟单子任务"


async def test_leader_timeout_while_follower_holds_is_not_orphaned(store, monkeypatch):
    """主节点侧无仓无单，但跟单节点自己还有持仓 -> 不强制收口（让它自然收口）。"""
    group, leader, follower = await setup_pair(store, name="跟单仍有仓组")
    m_f = follower["magic"]
    await seed_account(store, "nd_leader", [])
    await seed_account(store, "nd_f", [pos(20001, m_f, time=100.0)])
    await seed_baseline(store, "nd_leader", [])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await leader_close_sync.on_snapshot(store, "nd_leader", [])
    assert out["orphans"] == 0, "跟单节点仍有持仓时不得强制收口"


# ---------------------------------------------------------------------------
# ⑨ 旧方案回归：终止不再连带
# ---------------------------------------------------------------------------
async def test_manual_close_does_not_cascade(store, monkeypatch):
    """手动终止主节点子任务：**不再**连带终止跟单节点（旧方案已移除）。"""
    group, leader, follower = await setup_pair(store, name="旧方案组")
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))

    out = await GroupDispatcher(store).close_subtask(group["group_id"], leader["id"])
    assert out["status"] == "closing"
    assert "cascade" not in out, "旧方案的 cascade 字段应已移除"
    assert not [m for n, m in sent if n == "nd_f"], \
        "手动终止不得再向跟单节点下发 strategy_stop"
    f_row = next(r for r in await subtask_rows(group["group_id"])
                 if r["node_id"] == "nd_f")
    assert f_row["status"] not in ("closing", "failed"), "跟单子任务不应被连带终止"
    assert f_row["stop_source"] is None


async def test_account_close_does_not_cascade(store, monkeypatch):
    """账户级全平：不再连带跟单节点。"""
    group, leader, follower = await setup_pair(store, name="账户组")
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await GroupDispatcher(store).stop_all_on_node(
        "nd_leader", signal_id="sig_lcs_acc",
    )
    assert "cascade" not in out
    f_row = next(r for r in await subtask_rows(group["group_id"])
                 if r["node_id"] == "nd_f")
    assert f_row["status"] not in ("closing", "failed")


# ---------------------------------------------------------------------------
# ⑩ 缓存读写
# ---------------------------------------------------------------------------
async def test_leader_snapshot_cache_roundtrip(store):
    assert await store.get_leader_snapshot("nd_x") is None
    rows = [pos(1, BASE + 1, time=1.0)]
    await store.set_leader_snapshot("nd_x", rows)
    assert await store.get_leader_snapshot("nd_x") == [
        {"ticket": 1, "magic": BASE + 1, "symbol": "XAUUSD", "type": "BUY",
         "volume": 0.1, "time": 1.0},
    ]
    await store.clear_leader_snapshot("nd_x")
    assert await store.get_leader_snapshot("nd_x") is None


async def test_snapshot_rows_strip_unknown_magics(store):
    rows = leader_close_sync._snapshot_rows([
        pos(1, 0, time=1.0),          # 手工单：不进基线
        pos(2, BASE + 5, time=2.0),   # strategy 子任务：进
    ])
    assert [r["ticket"] for r in rows] == [2]


def test_position_pairing_sorts_by_time_then_ticket():
    rows = leader_close_sync._positions_by_magic([
        pos(10, BASE + 1, time=300.0),
        pos(9, BASE + 1, time=100.0),
        pos(11, BASE + 1, time=200.0),
    ])
    order = [r["ticket"] for r in rows[BASE + 1]]
    assert order == [9, 11, 10]


# ---------------------------------------------------------------------------
# ⑪ tpl_2 限价开仓：主节点撤挂单 -> 跟单节点同步撤单并收口
# ---------------------------------------------------------------------------
def order(ticket: int, magic: int, *, time: float = 100.0) -> dict:
    return {
        "ticket": ticket, "magic": magic, "symbol": "XAUUSD",
        "type": "BUY", "volume": 0.1, "time": time,
    }


async def _seed_pending_baseline(store, leader_magic: int, ticket: int = 101) -> None:
    """主节点 tpl_2 限价挂单：先空仓基线，再挂单（挂单进基线，不算平仓）。"""
    await seed_account(store, "nd_leader", [], orders=[])
    await leader_close_sync.on_snapshot(store, "nd_leader", [], orders=[])
    orders = [order(ticket, leader_magic)]
    await seed_account(store, "nd_leader", [], orders=orders)
    await leader_close_sync.on_snapshot(store, "nd_leader", [], orders=orders)


async def _wait_cancel_confirmed(store, monkeypatch, *, orders: list,
                                 sent: list, rounds: int = 3) -> dict:
    """连续喂几轮相同快照，返回各轮统计的**累计**结果。

    现在撤单检出是**单轮**的（挂单归零 + 持仓没相应增加 -> 立即撤单），
    不再需要等 3 轮确认。所以 `rounds=1` 就应该能触发。

    注意返回的是累计值：撤单一旦确认，这一批挂单就不会再被检出，
    后续轮次的结果是空的，只看最后一轮会漏掉触发的那一轮。
    """
    out: dict = {}
    total = {"pending_sent": 0, "pending_queued": 0, "pending_finished": 0}
    for _ in range(rounds):
        await seed_account(store, "nd_leader", [], orders=orders)
        out = await leader_close_sync.on_snapshot(
            store, "nd_leader", [], orders=orders,
        )
        for k in total:
            total[k] += int(out.get(k) or 0)
    out.update(total)
    return out


async def test_leader_cancel_pending_syncs_follower(store, monkeypatch):
    """Case A：主节点未成交先撤单 -> 跟单节点收到 strategy_cancel_pending，
    跟单子任务与主节点子任务都按 done 收口。"""
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="限价撤单组",
    )
    m_lead = leader["magic"]
    await _seed_pending_baseline(store, m_lead)

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    # 撤单检出是单轮的：挂单归零 + 持仓没增加 -> 立即下发
    out = await _wait_cancel_confirmed(store, monkeypatch, orders=[], sent=sent, rounds=1)
    assert out["pending_sent"] == 1, f"应下发 1 条撤单，实际 {out}"
    cmds = [m for n, m in sent if m.get("cmd") == "strategy_cancel_pending"]
    assert len(cmds) == 1 and cmds[0]["magic"] == follower["magic"]

    rows = await subtask_rows(group["group_id"])
    for r in rows:
        assert r["status"] == "done", f"{r['node_id']} 子任务应以 done 收口"
    assert all(r["stop_source"] == "leader_cancel" for r in rows)


async def test_single_round_missing_order_is_not_confirmed(store, monkeypatch):
    """挂单还在盘上时不得判撤单：数量没变 -> 不动。

    旧的实现靠「本轮净减少」判定，单轮读数抖动会误判。现在基于
    「挂单基线记忆」判定：只要挂单还在（数量没少），就不是撤单。
    """
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="单轮抖动组",
    )
    m_lead = leader["magic"]
    await _seed_pending_baseline(store, m_lead)
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    # 挂单原样还在 -> 不是撤单
    still = [order(101, m_lead)]
    for _ in range(3):
        await seed_account(store, "nd_leader", [], orders=still)
        out = await leader_close_sync.on_snapshot(store, "nd_leader", [], orders=still)
        assert out["pending_sent"] == 0
    row = next(r for r in await subtask_rows(group["group_id"])
               if r["node_id"] == "nd_f")
    assert row["status"] not in ("done", "failed"), "挂单还在不得把子任务收口"


async def test_pending_fill_is_not_treated_as_cancel(store, monkeypatch):
    """挂单减少但持仓同步增加 = 成交，不是撤单 -> 不同步撤单。"""
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="成交非撤单组",
    )
    m_lead = leader["magic"]
    await _seed_pending_baseline(store, m_lead)
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    filled = [pos(501, m_lead, time=100.0)]
    for _ in range(4):
        await seed_account(store, "nd_leader", filled, orders=[])
        out = await leader_close_sync.on_snapshot(
            store, "nd_leader", filled, orders=[],
        )
    assert out["pending_sent"] == 0
    assert not [m for n, m in sent if m.get("cmd") == "strategy_cancel_pending"]


async def test_market_entry_ignores_pending_cancel(store, monkeypatch):
    """市价开仓（tpl_2 非 limit）不参与撤单同步。"""
    group, leader, follower = await setup_pair(store, name="市价不开撤单组")
    m_lead = leader["magic"]
    await _seed_pending_baseline(store, m_lead)
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await _wait_cancel_confirmed(store, monkeypatch, orders=[], sent=sent, rounds=4)
    assert out["pending_sent"] == 0


async def test_partial_fill_then_cancel_keeps_position(store, monkeypatch):
    """Case B：部分成交后撤剩余挂单 -> 撤单同步，跟单子任务 done 但保留持仓数。"""
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="部分成交撤单组",
    )
    m_lead, m_f = leader["magic"], follower["magic"]
    # 主节点 2 张挂单 -> 成交 1 张（变持仓）+ 撤 1 张
    await seed_account(store, "nd_leader", [], orders=[
        order(101, m_lead), order(102, m_lead, time=101.0),
    ])
    await leader_close_sync.on_snapshot(
        store, "nd_leader", [],
        orders=[order(101, m_lead), order(102, m_lead, time=101.0)],
    )
    filled = [pos(501, m_lead, time=100.0)]
    await seed_account(store, "nd_f", [pos(601, m_f, time=100.0)],
                       orders=[order(701, m_f)])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await _wait_cancel_confirmed(
        store, monkeypatch, orders=[order(101, m_lead)], sent=sent,
    )
    # 只有成交那笔变成持仓后挂单净减 1，不该判成撤单
    assert out["pending_sent"] == 0
    # 再把成交的那笔也撤掉（持仓 0，挂单 0）—— 净减 1，持仓未增 -> 撤单
    out = await _wait_cancel_confirmed(store, monkeypatch, orders=[], sent=sent)
    assert out["pending_sent"] == 1
    f_row = next(r for r in await subtask_rows(group["group_id"])
                 if r["node_id"] == "nd_f")
    assert f_row["status"] == "done"


async def test_offline_follower_queues_cancel_pending(store, monkeypatch):
    """跟单节点离线：撤单指令入 pending_stop，子任务按 done 收口。"""
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="撤单离线组",
    )
    m_lead = leader["magic"]
    await _seed_pending_baseline(store, m_lead)
    monkeypatch.setattr(manager, "send_to_node", capture_sender([], online_nodes=set()))
    out = await _wait_cancel_confirmed(store, monkeypatch, orders=[], sent=[], rounds=1)
    assert out["pending_queued"] == 1
    pending = await store.pop_pending_stops("nd_f")
    assert pending and pending[0]["cmd"] == "strategy_cancel_pending"
    f_row = next(r for r in await subtask_rows(group["group_id"])
                 if r["node_id"] == "nd_f")
    assert f_row["status"] == "done"


async def test_cancel_pending_still_syncs_when_leader_task_already_done(
    store, monkeypatch,
):
    """回归：主节点子任务已被对账收口成 done 时，跟单节点仍要收到撤单。

    真实故障：主节点撤掉限价挂单后，账户对账先一步把主节点子任务收口成
    `status="done"`（挂单消失 -> 该魔术号没痕迹 -> 自动收口）。此时旧实现
    用「活动子任务」查主节点的派发记录 —— 终态记录被过滤掉，查不到 ->
    撤单指令根本不发 -> 跟单节点的挂单留在盘上成了孤儿单。

    这里显式把主节点子任务置为 done，再验证撤单同步依然发生。
    """
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="主节点已收口组",
    )
    m_lead, m_f = leader["magic"], follower["magic"]
    await _seed_pending_baseline(store, m_lead)

    # 模拟对账已经把主节点子任务收口成终态
    async with SessionLocal() as s:
        row = await s.get(GroupTaskDispatch, leader["id"])
        assert row is not None
        row.status = "done"
        row.finish_reason = "reconciled_no_position"
        await s.commit()

    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    out = await _wait_cancel_confirmed(store, monkeypatch, orders=[], sent=sent, rounds=1)
    assert out["pending_sent"] == 1, f"主节点已 done 也必须下发撤单，实际 {out}"
    cmds = [m for n, m in sent if m.get("cmd") == "strategy_cancel_pending"]
    assert len(cmds) == 1 and cmds[0]["magic"] == m_f

    rows = await subtask_rows(group["group_id"])
    for r in rows:
        assert r["status"] == "done", f"{r['node_id']} 子任务应以 done 收口"


def test_snapshot_kind_distinguishes_orders():
    """挂单进基线带 kind=order，_lost_tickets 只认 position。"""
    base = (
        leader_close_sync._snapshot_rows([pos(1, BASE + 1, time=1.0)])
        + leader_close_sync._order_rows([order(2, BASE + 1)])
    )
    assert [r["kind"] for r in base] == ["position", "order"]
    lost = leader_close_sync._lost_tickets(base, [])
    assert lost == {1}, "挂单消失不得被当成持仓被平"


def test_order_book_counts_pending_only():
    """挂单基线只统计 kind=order，持仓不得混进去。"""
    rows = (
        leader_close_sync._snapshot_rows([pos(1, BASE + 7, time=1.0)])
        + leader_close_sync._order_rows([order(2, BASE + 7), order(3, BASE + 7)])
    )
    assert leader_close_sync._order_book_counts(rows) == {BASE + 7: 2}
    book = leader_close_sync._order_book(rows)
    assert book[str(BASE + 7)]["count"] == 2
    assert sorted(book[str(BASE + 7)]["tickets"]) == [2, 3]


# ---------------------------------------------------------------------------
# ⑫ 部分撤单同步：MT5 订单历史 -> 精确同步档位，任务继续
# ---------------------------------------------------------------------------
def _cancel_row(ticket: int, magic: int, comment: str) -> dict:
    return {
        "ticket": ticket, "magic": magic, "comment": comment,
        "symbol": "XAUUSD", "time": 200.0,
    }


def _pending_order(ticket: int, magic: int, comment: str) -> dict:
    row = order(ticket, magic)
    row["comment"] = comment
    return row


async def _seed_leader_follower_books(store, m_lead: int, m_follow: int,
                                      comments: list[str]):
    """主从各有相同档位的挂单，并建立 leader 的挂单/持仓基线。"""
    leader_orders = [
        _pending_order(1000 + i, m_lead, c) for i, c in enumerate(comments)
    ]
    follower_orders = [
        _pending_order(2000 + i, m_follow, c) for i, c in enumerate(comments)
    ]
    await seed_account(store, "nd_leader", [], orders=leader_orders)
    await seed_account(store, "nd_f", [], orders=follower_orders)
    # 建立基线：本轮只建基线、不同步
    await leader_close_sync.on_snapshot(store, "nd_leader", [], orders=leader_orders)
    return leader_orders, follower_orders


async def test_partial_cancel_syncs_exact_batch_and_keeps_task(store, monkeypatch):
    """撤掉 R3B1：跟单节点收到精确档位指令，子任务不收口。"""
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="部分撤单组",
    )
    m_lead, m_follow = leader["magic"], follower["magic"]
    leader_orders, _ = await _seed_leader_follower_books(
        store, m_lead, m_follow, ["R3B0", "R3B1", "R3B2"],
    )
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))

    # 主节点 R3B1 被撤：挂单剩 2 张，订单历史明确报出撤掉的 ticket
    still = [o for o in leader_orders if o.get("comment") != "R3B1"]
    cancelled = [_cancel_row(1001, m_lead, "R3B1")]
    await seed_account(store, "nd_leader", [], orders=still)
    out = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=still, cancelled_orders=cancelled,
    )

    assert out["partial_sent"] == 1, f"应下发 1 条部分撤单，实际 {out}"
    cmds = [m for n, m in sent if m.get("cmd") == "strategy_cancel_pending"]
    assert len(cmds) == 1
    assert cmds[0]["partial"] is True
    assert cmds[0]["cancel_comments"] == ["R3B1"]
    rows = await subtask_rows(group["group_id"])
    f_row = next(r for r in rows if r["node_id"] == "nd_f")
    assert f_row["status"] not in ("done", "failed"), "部分撤单不得收口任务"


async def test_partial_cancel_normalizes_base_comment(store, monkeypatch):
    """底仓 S{task_id} 映射成 R3B0，跨节点可配对。"""
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="底仓撤单组",
    )
    m_lead, m_follow = leader["magic"], follower["magic"]
    leader_orders, _ = await _seed_leader_follower_books(
        store, m_lead, m_follow,
        [f"S{leader['task_id']}", "R3B1"],
    )
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    still = [o for o in leader_orders if o.get("comment") != f"S{leader['task_id']}"]
    cancelled = [_cancel_row(1000, m_lead, f"S{leader['task_id']}")]
    out = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=still, cancelled_orders=cancelled,
    )
    assert out["partial_sent"] == 1
    cmds = [m for n, m in sent if m.get("cmd") == "strategy_cancel_pending"]
    assert cmds[0]["cancel_comments"] == ["R3B0"]


async def test_partial_cancel_retries_when_first_round_cannot_pair(store, monkeypatch):
    """回归：首轮配不上（跟单快照还没到）时不得标记已处理，下一轮必须补发。

    这是「主节点撤了单、子节点永远不跟撤」的直接成因：旧实现把 ticket
    在配对**之前**就写进 seen 集合，配不上时静默丢弃，之后每一轮重报
    都被去重挡掉 —— 撤单同步永久失效。
    """
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="配对延迟组",
    )
    m_lead, m_follow = leader["magic"], follower["magic"]
    leader_orders, _ = await _seed_leader_follower_books(
        store, m_lead, m_follow, ["R3B0", "R3B1", "R3B2"],
    )
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    still = [o for o in leader_orders if o.get("comment") != "R3B1"]
    cancelled = [_cancel_row(1001, m_lead, "R3B1")]

    # 第一轮：主节点撤单已上报（快照 t=100），跟单节点快照还停留在 t=90
    # -> 跟单节点那边「查不到 R3B1」只是快照滞后，配不上，不该标记已处理
    await seed_account(store, "nd_leader", [], orders=still, updated_at=100.0)
    await seed_account(store, "nd_f", [], orders=[], updated_at=90.0)
    out1 = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=still, cancelled_orders=cancelled,
    )
    assert out1["partial_sent"] == 0, "首轮配不上不应下发"
    assert out1["partial_retry"] == 1, f"首轮应保留待重试，实际 {out1}"

    # 第二轮：跟单节点快照补齐（t=110）-> 必须补发
    await seed_account(store, "nd_leader", [], orders=still, updated_at=110.0)
    await seed_account(store, "nd_f", [], orders=[
        _pending_order(2000 + i, m_follow, c)
        for i, c in enumerate(["R3B0", "R3B1", "R3B2"])
    ], updated_at=110.0)
    out2 = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=still, cancelled_orders=cancelled,
    )
    assert out2["partial_sent"] == 1, f"第二轮必须补发，实际 {out2}"
    cmds = [m for n, m in sent if m.get("cmd") == "strategy_cancel_pending"]
    assert len(cmds) == 1
    assert cmds[0]["cancel_comments"] == ["R3B1"]
    cmds = [m for n, m in sent if m.get("cmd") == "strategy_cancel_pending"]
    assert len(cmds) == 1
    assert cmds[0]["cancel_comments"] == ["R3B1"]


async def test_partial_cancel_not_retried_when_full_cancel_takes_over(store, monkeypatch):
    """全撤（该 magic 已无挂单）由收口路径接管，部分撤单路径不得重复下发。

    这种情况下 ticket **要**被标记已处理 —— 否则每一轮重报都会再走一遍
    部分撤单路径，白白消耗一次配对。
    """
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="全撤接管组",
    )
    m_lead = leader["magic"]
    leader_orders, _ = await _seed_leader_follower_books(
        store, m_lead, follower["magic"], ["R3B0", "R3B1"],
    )
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    cancelled = [_cancel_row(1001, m_lead, "R3B1")]
    for _ in range(2):
        await seed_account(store, "nd_leader", [], orders=[])
        await leader_close_sync.on_snapshot(
            store, "nd_leader", [], orders=[], cancelled_orders=cancelled,
        )
    partials = [
        m for n, m in sent
        if m.get("cmd") == "strategy_cancel_pending" and m.get("partial")
    ]
    assert not partials, "全撤不应走部分撤单路径"
    assert await store.is_leader_cancel_seen("nd_leader", 1001), "全撤的 ticket 应标记已处理"


async def test_partial_cancel_waits_for_all_followers_before_marking(store, monkeypatch):
    """回归：多个跟单节点时，必须**全部**处理完才标记已处理。

    只要有一个跟单节点还没处理（快照还没到），就不能标记 ——
    否则那个跟单节点永远收不到撤单指令。
    """
    # 自己搭一个「一带二」的组：两个跟单节点都要拿到子任务
    leader_id = await mk_leader(store)
    await online(store, mk_node("nd_leader", owner_user_id=leader_id, is_primary=True))
    await online(store, mk_node("nd_f"))
    await online(store, mk_node("nd_g"))
    strategy = await mk_strategy(store, owner_user_id=leader_id, entry_mode="limit")
    group = await mk_group(
        store, "多跟单节点组", ["nd_leader"], strategy=strategy,
        owner_user_id=leader_id,
    )
    await add_follower(store, group["group_id"], "nd_f", leader_user_id=leader_id)
    await add_follower(store, group["group_id"], "nd_g", leader_user_id=leader_id)
    sent: list = []
    orig = manager.send_to_node
    manager.send_to_node = capture_sender(sent)
    try:
        await GroupDispatcher(store).dispatch(
            TradingSignal(action="BUY", symbol="XAUUSD", volume=0.1,
                          stop_loss=2397.0, entry_price=2400.0),
            "sig_lcs_multi_follower",
        )
    finally:
        manager.send_to_node = orig
    rows = await subtask_rows(group["group_id"])
    leader = next(r for r in rows if r["node_id"] == "nd_leader")
    f_sub = next(r for r in rows if r["node_id"] == "nd_f")
    g_sub = next(r for r in rows if r["node_id"] == "nd_g")
    assert f_sub["status"] not in ("offline", "failed")
    assert g_sub["status"] not in ("offline", "failed")

    m_lead, m_f, m_g = leader["magic"], f_sub["magic"], g_sub["magic"]
    leader_orders = [
        _pending_order(1000 + i, m_lead, c) for i, c in enumerate(["R3B0", "R3B1"])
    ]
    await seed_account(store, "nd_leader", [], orders=leader_orders)
    await seed_account(store, "nd_f", [], orders=[
        _pending_order(2000 + i, m_f, c) for i, c in enumerate(["R3B0", "R3B1"])
    ])
    await seed_account(store, "nd_g", [], orders=[
        _pending_order(3000 + i, m_g, c) for i, c in enumerate(["R3B0", "R3B1"])
    ])
    await leader_close_sync.on_snapshot(store, "nd_leader", [], orders=leader_orders)

    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    still = [o for o in leader_orders if o.get("comment") != "R3B1"]
    cancelled = [_cancel_row(1001, m_lead, "R3B1")]

    # 第一轮：两个跟单节点快照都滞后 -> 都不处理，保留待重试
    await seed_account(store, "nd_leader", [], orders=still, updated_at=100.0)
    await seed_account(store, "nd_f", [], orders=[], updated_at=90.0)
    await seed_account(store, "nd_g", [], orders=[], updated_at=90.0)
    out1 = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=still, cancelled_orders=cancelled,
    )
    assert out1["partial_sent"] == 0
    assert out1["partial_retry"] == 1, f"首轮应保留待重试，实际 {out1}"

    # 第二轮：nd_f 快照到了 -> 下发给 nd_f；nd_g 还是滞后 -> 仍不标记
    await seed_account(store, "nd_leader", [], orders=still, updated_at=110.0)
    await seed_account(store, "nd_f", [], orders=[
        _pending_order(2000 + i, m_f, c) for i, c in enumerate(["R3B0", "R3B1"])
    ], updated_at=110.0)
    await seed_account(store, "nd_g", [], orders=[], updated_at=90.0)
    out2 = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=still, cancelled_orders=cancelled,
    )
    sent_nodes = {n for n, m in sent
                  if m.get("cmd") == "strategy_cancel_pending"}
    assert "nd_f" in sent_nodes, f"nd_f 应收到撤单指令，实际 {sent_nodes}"
    assert "nd_g" not in sent_nodes, "nd_g 快照滞后，不该下发"
    assert not await store.is_leader_cancel_seen("nd_leader", 1001), (
        "还有跟单节点没处理完，不能标记已处理"
    )

    # 第三轮：nd_g 快照也到了 -> 补发 nd_g，然后才标记
    await seed_account(store, "nd_leader", [], orders=still, updated_at=120.0)
    await seed_account(store, "nd_g", [], orders=[
        _pending_order(3000 + i, m_g, c) for i, c in enumerate(["R3B0", "R3B1"])
    ], updated_at=120.0)
    out3 = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=still, cancelled_orders=cancelled,
    )
    sent_nodes = {n for n, m in sent
                  if m.get("cmd") == "strategy_cancel_pending"}
    assert "nd_g" in sent_nodes, f"nd_g 应补收到撤单指令，实际 {sent_nodes}"
    assert await store.is_leader_cancel_seen("nd_leader", 1001), (
        "全部跟单节点处理完后才标记已处理"
    )


async def test_partial_cancel_is_idempotent(store, monkeypatch):
    """节点重启重报历史撤单 -> seen 集合去重，不重复下发。"""
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="重复撤单组",
    )
    m_lead = leader["magic"]
    leader_orders, _ = await _seed_leader_follower_books(
        store, m_lead, follower["magic"], ["R3B0", "R3B1", "R3B2"],
    )
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    still = [o for o in leader_orders if o.get("comment") != "R3B1"]
    cancelled = [_cancel_row(1001, m_lead, "R3B1")]
    for _ in range(2):
        await seed_account(store, "nd_leader", [], orders=still)
        await leader_close_sync.on_snapshot(
            store, "nd_leader", [], orders=still, cancelled_orders=cancelled,
        )
    cmds = [m for n, m in sent if m.get("cmd") == "strategy_cancel_pending"]
    assert len(cmds) == 1, "同一 ticket 重报不得重复下发"


async def test_partial_cancel_skips_when_follower_batch_already_gone(store, monkeypatch):
    """跟单节点该档位已成交/已撤 -> 不下发，任务继续。"""
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="档位已消失组",
    )
    m_lead = leader["magic"]
    leader_orders, _ = await _seed_leader_follower_books(
        store, m_lead, follower["magic"], ["R3B0", "R3B1"],
    )
    # 跟单节点只剩 R3B0（R3B1 已成交）
    await seed_account(store, "nd_f", [], orders=[_pending_order(2000, follower["magic"], "R3B0")])
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    cancelled = [_cancel_row(1001, m_lead, "R3B1")]
    await seed_account(store, "nd_leader", [], orders=[leader_orders[0]])
    out = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=[leader_orders[0]],
        cancelled_orders=cancelled,
    )
    assert out["partial_sent"] == 0
    assert not [m for n, m in sent if m.get("cmd") == "strategy_cancel_pending"]


async def test_full_cancel_still_finishes_task(store, monkeypatch):
    """全撤（该 magic 已无挂单）仍走原路径收口 done，不被部分撤单路径接管。"""
    group, leader, follower = await setup_pair(
        store, entry_mode="limit", name="全撤仍收口组",
    )
    m_lead = leader["magic"]
    leader_orders, _ = await _seed_leader_follower_books(
        store, m_lead, follower["magic"], ["R3B0", "R3B1"],
    )
    sent: list = []
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    cancelled = [
        _cancel_row(1000, m_lead, "R3B0"),
        _cancel_row(1001, m_lead, "R3B1"),
    ]
    await seed_account(store, "nd_leader", [], orders=[])
    out = await leader_close_sync.on_snapshot(
        store, "nd_leader", [], orders=[], cancelled_orders=cancelled,
    )
    assert out["partial_sent"] == 0, "全撤不能走部分撤单路径"
    assert out["pending_sent"] >= 1, "全撤仍要下发收口指令"
    rows = await subtask_rows(group["group_id"])
    for r in rows:
        assert r["status"] == "done"


def test_normalize_cancel_comment():
    fn = leader_close_sync._normalize_cancel_comment
    assert fn("R3B1") == "R3B1"
    assert fn("S800751") == "R3B0"
    assert fn("R3B12") == "R3B12"
    assert fn("") == ""
    assert fn("custom") == "custom"
