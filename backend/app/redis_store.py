"""Redis 访问层：实时状态、运行期配置、轮询队列、分布式锁。

Redis 在本系统中承担“实时态”职责（在线状态、账户快照、运行期配置、信号去重、
执行锁、轮询进度/队列）；持久化（节点账本、审计、信号历史）在 MySQL（见 persist.py）。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Optional

import redis.asyncio as aioredis

from .settings import settings

# ---- Redis key 模板（集中管理，避免散落各处拼字符串）----
K_NODE = "node:{}"               # 节点元数据缓存（JSON）
K_NODE_BY_LOGIN = "node:by_login:{}"  # mt5_login -> node_id（用于 WS 握手快速反查）
K_NODES = "nodes"                # 所有 node_id 的集合
K_ONLINE = "node:online:{}"      # 在线标记（带 TTL）
K_ACCOUNT = "node:account:{}"    # 账户快照（JSON）
K_FILTERS = "config:filters"     # 多区间方向过滤配置
K_NODE_TOKEN = "config:node_token"   # 全局节点接入令牌（明文）
K_WEBHOOK_AUTH = "config:webhook_auth_enabled"  # Webhook 是否校验 AUTH_TOKEN（"1"/"0"）
# 指定价加仓「下发即消费」开关（"1"/"0"）：关掉后指定价档位不再自动摘除
K_CONSUME_PRICE_LEVEL = "config:consume_price_level_enabled"
K_DEDUP = "dedup:{}"             # 信号去重指纹（带 TTL）
K_EXEC_LOCK = "lock:exec:{}:{}"  # (node, symbol) 执行锁
K_POLL_PENDING = "signal:poll:pending"  # 轮询待处理队列（List）
K_POLL_PROGRESS = "signal:poll:{}"      # 单条轮询信号的进度（JSON）
K_POLL_ROTATION = "signal:poll:rotation:{}"  # 按品种的轮转顺序（JSON list[node_id]）
# ---- strategy 分组链路（与上面按币种的 key 命名空间完全分离）----
K_GROUP = "group:{}"                    # 分组元数据缓存（JSON，含成员 node_id 列表）
K_GROUPS = "groups"                     # 所有 group_id 的集合
# 带单节点反向索引：node_id -> 该节点作为带单方成员的分组 ID 集合。
# 账户快照每 5 秒一次，逐节点遍历全部分组会产生「节点数 × 分组数」次 Redis 往返；
# 有索引时一次 smembers 即可。
K_GROUP_LEADER = "group:leader:{}"
K_GROUP_LEADER_GROUPS = "group:leader:groups"   # 带索引的 node_id 集合（用于清理）
K_GROUP_ROTATION = "group:poll:rotation:{}"  # 分组内轮询轮转顺序（JSON list[node_id]）
# 节点级互斥：(分组, 节点) -> 进行中的子任务号。同一分组内一个节点只允许一个策略
# 任务；不同分组各自独立，同一节点可以同时承接多个分组的任务。
K_GROUP_NODE_BUSY = "group:node:busy:{}:{}"
# 节点离线期间攒下的策略终止指令（List[JSON]），重连鉴权后补发
K_NODE_PENDING_STOP = "node:pending_stop:{}"
# 主节点上一轮持仓基线（JSON list）：用于检出「被平掉的那一笔」。
# 带 TTL：节点长期不在线时基线自然过期，重连后按「首见只建基线、不对比」处理。
K_LEADER_SNAPSHOT = "follow:leader_snapshot:{}"
LEADER_SNAPSHOT_TTL = 6 * 3600
# 主节点各魔术号的挂单基线（撤单检出用）：记住「曾经挂过多少张」，
# 与持仓基线分开存 —— 持仓基线每轮整体覆写，挂单消失后就没法判断
# 「是被撤了」还是「本来就没有」。
K_LEADER_ORDER_BOOK = "follow:leader_order_book:{}"
LEADER_ORDER_BOOK_TTL = 6 * 3600
# 主节点上「已被撤销的挂单」ticket 集合：撤单同步的幂等去重键。
# 节点重启后会从 MT5 订单历史重报历史撤单，靠这个集合跳过，不重复下发指令。
K_LEADER_CANCEL_SEEN = "follow:leader_cancel_seen:{}"
LEADER_CANCEL_SEEN_TTL = 6 * 3600
# 自动路由规则的命中统计：{rule_id} -> JSON {count, last_hit_ts, last_signal_id}
# 用途：规则卡上要显示「命中 N 条 / 最近命中时间」——
# 「配了但一条都没命中」是最容易发生的问题（条件写窄了），必须一眼可见。
K_ROUTE_RULE_HIT = "route:rule:hit:{}"
K_STRATEGY = "strategy:{}"              # 策略实例缓存（JSON）
K_STRATEGIES = "strategies"             # 所有 strategy_id 的集合
# SMC 价位副本：每个策略主任务一份，新推送整体覆写。丢失后等下一次推送即可。
K_SMC_TASK = "smc:task:{}"
SMC_TASK_TTL = 7 * 24 * 3600
# 限价挂单监听：按 (节点, ticket) 去重 / 锁定
K_LIMIT_WATCH_LOCK = "limit_watch:lock:{}:{}"
K_LIMIT_WATCH_DONE = "limit_watch:done:{}:{}"
K_LIMIT_WATCH_REJECT = "limit_watch:reject:{}:{}"
# 人工「删挂单」：节点级互斥锁 + 撤单中避让窗口 + 被人工撤掉的 ticket 标记
K_CANCEL_PENDING_LOCK = "cancel_pending:lock:{}"
K_CANCEL_PENDING_BUSY = "cancel_pending:busy:{}"
K_CANCEL_PENDING_TICKET = "cancel_pending:ticket:{}:{}"
# 登录用户的权限快照（角色 / 菜单 / 启用状态 / 会话版本），权威在 MySQL，丢失即重建
K_PRINCIPAL = "auth:principal:{}"
# 带单员绩效预聚合：**主节点口径**。{leader_user_id: {window: summary}}（JSON）
# TTL 15min > 刷新周期 5min，容忍后台任务偶发失败
K_LEADER_STATS = "stats:leader:{}"

# AI 机器人绩效预聚合（**主节点口径**）：{leader_user_id: {window: summary}}（JSON）
# 与 K_LEADER_STATS 分开存：两边的**聚合范围相同**（都是主节点），差异在展示单位
# 与跟单人数的统计范围；共用一个 key 会互相覆盖。
K_ROBOT_STATS = "stats:robot:{}"

# ---- 手机号注册 / 验证码登录（短信）----
# 验证码本体：{purpose}:{phone} -> JSON {code_hash, attempts, issued_at}（只存哈希）
# purpose 必须在 key 里：register 与 login 的验证码是不同的，防止跨用途复用
K_SMS_CODE = "sms:code:{}:{}"
# ---- 进程内集合缓存的键（仅存在于 backend 进程内存里，不落 Redis）----
# 缓存的是「原始 JSON 字符串」，key 命名与对应的 Redis key 保持可辨认的对应关系。
_CK_GROUPS = "groups"                # 全部分组
_CK_STRATEGIES = "strategies"        # 全部策略
_CK_NODES = "nodes"                  # 全部节点
_CK_GROUP_LEADER = "group:leader:"  # 带单反向索引：group:leader:{node_id}

# 每手机号每日发送计数：{phone}:{YYYYMMDD} -> int（防刷费）
K_SMS_SEND_PHONE = "sms:send:{}:{}"
# 每 IP 每小时发送计数：{ip}:{YYYYMMDDHH} -> int（防批量轰炸）
K_SMS_SEND_IP = "sms:sendip:{}:{}"
# 每 IP 每日发送计数：{ip}:{YYYYMMDD} -> int（换 IP 也要付出代价）
K_SMS_SEND_IP_DAY = "sms:sendipday:{}:{}"
# 发送冷却：{phone} -> "1"（防连点）
K_SMS_LOCK = "sms:lock:{}"
# 全局每日发送总数：{YYYYMMDD} -> int（配置页展示「今日已发送条数」）
K_SMS_SEND_TOTAL = "sms:sendtotal:{}"
# 人机验证失败计数：{ip}:{YYYYMMDDHH} -> int（连续失败多则强制滑块）
K_SMS_CAPTCHA_FAIL = "sms:capfail:{}:{}"
# 改绑发码配额：{user_id}:{YYYYMMDD} -> int（同一账号 24h 内改绑发码次数上限）
# 与「按号码」的限频正交：一个被盗账号可以绑定多个号码，得按账号单独设闸。
K_SMS_REBIND_QUOTA = "sms:rebindquota:{}:{}"


class RedisStore:
    def __init__(self, client: aioredis.Redis) -> None:
        self.r = client
        # 进程内「集合类」缓存：key -> (过期时刻, 载荷)。
        # 载荷统一存**原始 JSON 字符串**而不是 dict —— 缓存里的 dict 被调用方
        # 意外修改（dict 是可变对象）会污染后续所有读者，存字符串则每次都重新
        # json.loads 出一份独立副本，天然隔离。
        self._collection_cache: dict[str, tuple[float, str]] = {}
        # 同一 key 的并发回源合并：避免 TTL 刚过期时几十个协程一起打 Redis。
        self._collection_flights: dict[str, asyncio.Future] = {}

    @classmethod
    def from_url(cls, url: Optional[str] = None) -> "RedisStore":
        # decode_responses=True：直接拿到 str，省去手动 decode。
        # 显式放大连接池（redis-py 默认 100，单进程并发一高就打满 → MaxConnectionsError 500）；
        # health_check_interval 让空闲连接定期 ping，避免死连接长期占用配额。
        return cls(aioredis.from_url(
            url or settings.redis_url,
            decode_responses=True,
            max_connections=settings.redis_max_connections,
            socket_timeout=5,
            health_check_interval=settings.redis_health_check_interval,
        ))

    async def close(self) -> None:
        try:
            await self.r.aclose()
        except Exception:
            pass

    # ----------------- 进程内集合缓存 -----------------
    @property
    def _collection_cache_ttl(self) -> float:
        return max(0.0, float(settings.redis_collection_cache_ttl))

    def invalidate_collection_cache(self, *keys: str) -> None:
        """让指定的集合缓存立即失效（写入路径调用）。

        key 精确匹配；传 `*` 通配符表示清空全部集合缓存。
        分组/策略/节点的增删改都必须调用，否则「改了配置要等 TTL 过期才生效」。
        """
        if not keys:
            return
        if "*" in keys:
            self._collection_cache.clear()
            return
        for k in keys:
            self._collection_cache.pop(k, None)

    def invalidate_collection_cache_prefix(self, prefix: str) -> None:
        """按前缀批量失效（用于「分组成员变了 -> 所有节点的带单索引缓存都要清」）。"""
        if not prefix:
            return
        for k in [k for k in self._collection_cache if k.startswith(prefix)]:
            self._collection_cache.pop(k, None)

    async def _cached_collection(
        self, cache_key: str, loader,
    ) -> str:
        """取一份「集合类」数据，命中进程内缓存就不打 Redis。

        `loader` 是无参 async 函数，返回**原始 JSON 字符串**（通常是
        「MGET 拼出来的数组」）。缓存的是字符串而非 dict，理由见 __init__ 注释。

        并发回源合并（singleflight）：TTL 刚过期的一瞬间可能有几十个协程同时
        发现缓存失效，各自去打一遍 Redis。这里用一张 Future 表把它们合并成
        一次真实回源，避免「缓存过期瞬间流量尖峰」。
        """
        ttl = self._collection_cache_ttl
        if ttl <= 0:
            # 关闭缓存：直接回源，不做任何记账
            return await loader()

        now = time.monotonic()
        hit = self._collection_cache.get(cache_key)
        if hit is not None and hit[0] > now:
            return hit[1]

        flight = self._collection_flights.get(cache_key)
        if flight is not None:
            # 已有别的协程在回源，等它的结果即可。
            # shield：等待方自己被取消时，不要连带取消共享的回源任务。
            try:
                return await asyncio.shield(flight)
            except asyncio.CancelledError:
                raise
            except Exception:
                # 共享的回源失败了，退化成自己回源（下面会重建 flight）
                pass

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._collection_flights[cache_key] = future
        try:
            payload = await loader()
        except BaseException as exc:  # noqa: BLE001
            self._collection_flights.pop(cache_key, None)
            if not future.done():
                future.set_exception(exc)
                # 显式取一次异常，防止「Future exception was never retrieved」告警：
                # 等待者会通过 shield 拿到同样的异常，这里只是提前标记已读取。
                future.exception()
            raise
        else:
            self._collection_cache[cache_key] = (time.monotonic() + ttl, payload)
            self._collection_flights.pop(cache_key, None)
            if not future.done():
                future.set_result(payload)
            return payload

    # ----------------- 节点元数据缓存 -----------------
    async def cache_node(self, node: dict) -> None:
        """写入/更新节点缓存，并登记到节点集合 + mt5_login 反查索引。"""
        nid = node["node_id"]
        await self.r.set(K_NODE.format(nid), json.dumps(node))
        await self.r.sadd(K_NODES, nid)
        login = node.get("mt5_login")
        if login:
            await self.r.set(K_NODE_BY_LOGIN.format(int(login)), nid)
        # 节点集合变了 -> 进程内缓存立即失效
        self.invalidate_collection_cache(_CK_NODES)

    async def get_node(self, node_id: str) -> Optional[dict]:
        raw = await self.r.get(K_NODE.format(node_id))
        return json.loads(raw) if raw else None

    async def all_nodes(self) -> list[dict]:
        # 一次 MGET 取回全部节点 JSON：逐个 GET 会随节点数线性增加 Redis 往返，
        # 节点一多，任何「列表页」都得排队等这一串 RTT。
        #
        # 额外套一层进程内短 TTL 缓存：节点列表变化极少，但几乎每个接口都要读它，
        # 高频重复读是 Redis 出网流量的大头。
        payload = await self._cached_collection(_CK_NODES, self._load_all_nodes)
        # 每次都重新解析成新的 dict 列表：调用方拿到的是独立副本，
        # 改动它不会污染缓存（缓存里存的是字符串，不是共享对象）。
        return json.loads(payload)

    async def _load_all_nodes(self) -> str:
        ids = list(await self.r.smembers(K_NODES))
        if not ids:
            return "[]"
        raws = await self.r.mget([K_NODE.format(nid) for nid in ids])
        return json.dumps([json.loads(raw) for raw in raws if raw])

    async def all_nodes_with_db_fallback(self) -> list[dict]:
        """读节点列表；Redis 缓存为空时回落到 MySQL 并顺手把缓存补回来。

        Redis 在本系统里是**易失缓存**，权威数据在 MySQL 的 nodes 表。容器重建、
        Redis 数据卷被清、backend 刚启动还没预热完成，都会让缓存短暂为空；
        这时如果只读缓存，节点列表会整个消失（本机面板因此认不出节点，
        「移除节点」这类动作会因为缺 node_id 而被后端 422 挡下）。

        这里在缓存为空时用库里的行重建缓存，保证「节点列表」不会因为缓存丢失而空。
        """
        items = await self.all_nodes()
        if items:
            return items
        try:
            from .db import SessionLocal
            from .orm import Node
            from sqlalchemy import select

            async with SessionLocal() as session:
                rows = (await session.execute(select(Node))).scalars().all()
        except Exception:  # noqa: BLE001
            return items
        out: list[dict] = []
        for row in rows:
            from .node_service import node_row_to_dict

            d = node_row_to_dict(row)
            out.append(d)
            try:
                await self.cache_node(d)
            except Exception:  # noqa: BLE001
                pass
        return out

    async def delete_node(self, node_id: str) -> None:
        """删除节点及其运行态、监听标记和轮转引用，保留交易历史。"""
        n = await self.get_node(node_id)
        if n and n.get("mt5_login"):
            login_key = K_NODE_BY_LOGIN.format(int(n["mt5_login"]))
            # 同一登录号可能已被新节点占用；只在索引仍指向本节点时才删
            if await self.r.get(login_key) == node_id:
                await self.r.delete(login_key)
        keys = [key.format(node_id) for key in (
            K_NODE, K_ACCOUNT, K_ONLINE, K_NODE_PENDING_STOP, K_CANCEL_PENDING_LOCK, K_CANCEL_PENDING_BUSY,
        )]
        for pattern in (K_EXEC_LOCK.format(node_id, "*"), K_GROUP_NODE_BUSY.format("*", node_id),
                        K_LIMIT_WATCH_LOCK.format(node_id, "*"), K_LIMIT_WATCH_DONE.format(node_id, "*"),
                        K_LIMIT_WATCH_REJECT.format(node_id, "*"), K_CANCEL_PENDING_TICKET.format(node_id, "*")):
            keys.extend([key async for key in self.r.scan_iter(match=pattern, count=100)])
        await self.r.delete(*keys)
        await self.r.srem(K_NODES, node_id)
        # 节点集合变了 -> 进程内缓存立即失效
        self.invalidate_collection_cache(_CK_NODES)
        for pattern in (K_POLL_ROTATION.format("*"), K_GROUP_ROTATION.format("*")):
            async for key in self.r.scan_iter(match=pattern, count=100):
                order = json.loads(await self.r.get(key) or "[]")
                if node_id in order:
                    await self.r.set(key, json.dumps([nid for nid in order if nid != node_id]))

    # ----------------- mt5_login 反查 -----------------
    async def node_by_mt5_login(self, mt5_login: int) -> Optional[str]:
        """WS 握手用 MT5 登录号反查节点 ID（O(1)）。"""
        return await self.r.get(K_NODE_BY_LOGIN.format(int(mt5_login)))

    # ----------------- 全局节点令牌（缓存） -----------------
    async def get_node_token(self) -> Optional[str]:
        return await self.r.get(K_NODE_TOKEN)

    async def set_node_token(self, token: str) -> None:
        await self.r.set(K_NODE_TOKEN, token)

    async def get_webhook_auth_enabled(self) -> Optional[bool]:
        raw = await self.r.get(K_WEBHOOK_AUTH)
        if raw is None:
            return None
        return raw == "1"

    async def set_webhook_auth_enabled(self, enabled: bool) -> None:
        await self.r.set(K_WEBHOOK_AUTH, "1" if enabled else "0")

    async def get_consume_price_level_enabled(self) -> Optional[bool]:
        raw = await self.r.get(K_CONSUME_PRICE_LEVEL)
        if raw is None:
            return None
        return raw == "1"

    async def set_consume_price_level_enabled(self, enabled: bool) -> None:
        await self.r.set(K_CONSUME_PRICE_LEVEL, "1" if enabled else "0")

    # ----------------- 在线状态 / 心跳 -----------------
    async def touch_online(self, node_id: str) -> None:
        """续期在线标记；超过 ONLINE_TTL 未续期则自动判定离线。"""
        await self.r.set(K_ONLINE.format(node_id), "1", ex=settings.online_ttl)

    async def set_offline(self, node_id: str) -> None:
        await self.r.delete(K_ONLINE.format(node_id))

    async def is_online(self, node_id: str) -> bool:
        return bool(await self.r.exists(K_ONLINE.format(node_id)))

    # ----------------- 账户快照 -----------------
    async def save_account(self, node_id: str, snapshot: dict) -> None:
        await self.r.set(K_ACCOUNT.format(node_id), json.dumps(snapshot))

    async def get_account(self, node_id: str) -> Optional[dict]:
        raw = await self.r.get(K_ACCOUNT.format(node_id))
        return json.loads(raw) if raw else None

    # ----------------- 运行期配置 -----------------
    async def get_filters(self) -> dict:
        raw = await self.r.get(K_FILTERS)
        return json.loads(raw) if raw else {}

    async def set_filters(self, cfg: dict) -> None:
        await self.r.set(K_FILTERS, json.dumps(cfg))

    # ----------------- 幂等 / 锁 -----------------
    async def seen_signal(self, fingerprint: str) -> bool:
        """信号去重：用 SET NX EX 实现窗口内幂等；返回 True 表示是重复信号。"""
        ok = await self.r.set(
            K_DEDUP.format(fingerprint), "1", nx=True, ex=settings.dedup_window
        )
        return not bool(ok)

    async def acquire_exec_lock(self, node_id: str, symbol: str, ttl_ms: int = 10000) -> bool:
        """获取 (节点, 品种) 执行锁；带 TTL，异常情况下可自动释放。"""
        return bool(
            await self.r.set(K_EXEC_LOCK.format(node_id, symbol), "1", nx=True, px=ttl_ms)
        )

    async def release_exec_lock(self, node_id: str, symbol: str) -> None:
        await self.r.delete(K_EXEC_LOCK.format(node_id, symbol))

    # ----------------- 轮询队列 -----------------
    async def poll_enqueue(self, signal_id: str) -> None:
        await self.r.lpush(K_POLL_PENDING, signal_id)

    async def poll_dequeue(self) -> Optional[str]:
        # LPUSH + RPOP 构成 FIFO
        return await self.r.rpop(K_POLL_PENDING)

    async def save_poll_progress(self, signal_id: str, progress: dict) -> None:
        # 进度保留 1 天，便于排查与续跑
        await self.r.set(K_POLL_PROGRESS.format(signal_id), json.dumps(progress), ex=86400)

    async def get_poll_progress(self, signal_id: str) -> Optional[dict]:
        raw = await self.r.get(K_POLL_PROGRESS.format(signal_id))
        return json.loads(raw) if raw else None

    # ----------------- 轮询轮转顺序（按品种） -----------------
    async def get_poll_rotation(self, symbol: str) -> list[str]:
        """读取某品种的轮转顺序（node_id 有序列表）；不存在则返回空列表。"""
        raw = await self.r.get(K_POLL_ROTATION.format(symbol))
        return json.loads(raw) if raw else []

    async def save_poll_rotation(self, symbol: str, order: list[str]) -> None:
        """持久化某品种的轮转顺序（领取成功后把消费节点移到队尾，重启后仍延续轮转）。"""
        await self.r.set(K_POLL_ROTATION.format(symbol), json.dumps(order))

    # ----------------- 分组（strategy 链路） -----------------
    async def cache_group(self, group: dict) -> None:
        """写入/更新分组缓存，并登记到分组集合。"""
        gid = group["group_id"]
        await self.r.set(K_GROUP.format(gid), json.dumps(group))
        await self.r.sadd(K_GROUPS, gid)
        await self._index_group_leaders(group)
        # 分组内容变了 -> 全部分组缓存 + 所有节点的带单索引缓存都要失效
        # （带单索引是「分组 -> 节点」的反向表，改动任一分组都可能影响它）
        self.invalidate_collection_cache(_CK_GROUPS)
        self.invalidate_collection_cache_prefix(_CK_GROUP_LEADER)

    async def _index_group_leaders(self, group: dict) -> None:
        """维护「带单节点 -> 分组」反向索引。

        索引严格跟随分组缓存重建（不只看新增成员），成员被摘掉时也能清掉旧引用。
        索引缺失时 `groups_led_by` 会回落到全量扫描，所以这里失败不影响正确性。
        """
        gid = group["group_id"]
        members = {str(m.get("node_id") or "").strip() for m in (group.get("members") or []) if isinstance(m, dict)}
        members.discard("")
        try:
            tracked = await self.r.smembers(K_GROUP_LEADER_GROUPS)
            stale = [nid for nid in tracked if nid not in members]
            for nid in stale:
                await self.r.srem(K_GROUP_LEADER.format(nid), gid)
            if members:
                await self.r.sadd(K_GROUP_LEADER_GROUPS, *members)
                for nid in members:
                    await self.r.sadd(K_GROUP_LEADER.format(nid), gid)
        except Exception:  # noqa: BLE001
            pass

    async def groups_led_by(self, node_id: str) -> Optional[list[dict]]:
        """某节点作为带单方成员参与的分组（按反向索引取，一次 Redis 读）。

        返回 None 表示索引不可用（如存量数据尚未重建），调用方应回落到全量扫描。
        索引存在但为空是有效结果：该节点不是任何分组的带单方。
        """
        cache_key = _CK_GROUP_LEADER + node_id
        payload = await self._cached_collection(cache_key, self._make_groups_led_by_loader(node_id))
        if payload is None:
            return None
        return json.loads(payload)

    def _make_groups_led_by_loader(self, node_id: str):
        async def _loader() -> Optional[str]:
            try:
                ids = await self.r.smembers(K_GROUP_LEADER.format(node_id))
                indexed = bool(await self.r.smembers(K_GROUP_LEADER_GROUPS))
            except Exception:  # noqa: BLE001
                return None
            if not indexed:
                return None
            if not ids:
                return "[]"
            rows = await asyncio.gather(*(self.get_group(gid) for gid in ids))
            return json.dumps([g for g in rows if isinstance(g, dict)])
        return _loader

    async def get_group(self, group_id: str) -> Optional[dict]:
        raw = await self.r.get(K_GROUP.format(group_id))
        return json.loads(raw) if raw else None

    async def all_groups(self) -> list[dict]:
        # MGET 批量读（原因同 all_nodes：避免逐个 GET 的线性 RTT）
        # 进程内短 TTL 缓存：账户快照路径（limit_watch / leader_close_sync）
        # 每个在线节点每 5 秒就要读一次全部分组，是 Redis 流量的大头。
        payload = await self._cached_collection(_CK_GROUPS, self._load_all_groups)
        return json.loads(payload)

    async def _load_all_groups(self) -> str:
        ids = list(await self.r.smembers(K_GROUPS))
        if not ids:
            return "[]"
        raws = await self.r.mget([K_GROUP.format(gid) for gid in ids])
        return json.dumps([json.loads(raw) for raw in raws if raw])

    async def delete_group(self, group_id: str) -> None:
        """删除分组时连带清理其轮转顺序与组内各节点的互斥占位。"""
        await self.r.delete(K_GROUP.format(group_id))
        await self.r.delete(K_GROUP_ROTATION.format(group_id))
        await self.clear_group_node_busy(group_id)
        await self.r.srem(K_GROUPS, group_id)
        # 反向索引可能残留该分组（缓存覆盖时会重建，这里顺手清掉更干净）
        for key in await self.r.smembers(K_GROUP_LEADER_GROUPS):
            await self.r.srem(K_GROUP_LEADER.format(key), group_id)
        # 分组没了 -> 全部分组缓存 + 带单索引缓存失效
        self.invalidate_collection_cache(_CK_GROUPS)
        self.invalidate_collection_cache_prefix(_CK_GROUP_LEADER)

    # ----------------- 自动路由规则的命中统计 -----------------
    async def record_route_rule_hit(
        self, rule_id: str, signal_id: str, *, ts: float,
    ) -> None:
        """记录一条规则命中了一条信号。

        只记「命中次数 + 最近命中时刻 + 最近命中的信号号」——
        够回答「这条规则还在生效吗」和「它到底吃掉了哪条信号」两个问题，
        不做逐条流水（那是 `signal_history` 的活）。
        """
        key = K_ROUTE_RULE_HIT.format(rule_id)
        raw = await self.r.get(key)
        try:
            data = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data["count"] = int(data.get("count") or 0) + 1
        data["last_hit_ts"] = float(ts)
        data["last_signal_id"] = str(signal_id or "")
        await self.r.set(key, json.dumps(data))

    async def get_route_rule_hits(self, rule_ids: list[str]) -> dict[str, dict]:
        """批量读规则的命中统计：{rule_id: {count, last_hit_ts, last_signal_id}}。"""
        out: dict[str, dict] = {}
        for rule_id in rule_ids:
            raw = await self.r.get(K_ROUTE_RULE_HIT.format(rule_id))
            if not raw:
                out[rule_id] = {"count": 0, "last_hit_ts": None, "last_signal_id": ""}
                continue
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                data = {}
            out[rule_id] = data if isinstance(data, dict) else {
                "count": 0, "last_hit_ts": None, "last_signal_id": "",
            }
        return out

    async def delete_route_rule_hit(self, rule_id: str) -> None:
        """删除规则时清掉它的命中统计。"""
        await self.r.delete(K_ROUTE_RULE_HIT.format(rule_id))

    # ---- 组内节点互斥（同一分组内一个节点只跑一个策略任务，跨分组各自独立）----
    async def acquire_group_node_busy(
        self, group_id: str, node_id: str, marker: str, ttl: int,
    ) -> bool:
        """抢占组内节点占位。marker 先写占位串，拿到子任务号后再覆盖。

        TTL 是兜底：节点永久离线时避免该位置被永久锁死，到期后自动放行。
        """
        return bool(
            await self.r.set(
                K_GROUP_NODE_BUSY.format(group_id, node_id), marker, nx=True, ex=ttl,
            )
        )

    async def set_group_node_busy(
        self, group_id: str, node_id: str, marker: str, ttl: int,
    ) -> None:
        """覆盖占位内容（抢占成功后写入真实子任务号），保持原 TTL 语义。"""
        await self.r.set(K_GROUP_NODE_BUSY.format(group_id, node_id), marker, ex=ttl)

    async def get_group_node_busy(self, group_id: str, node_id: str) -> Optional[str]:
        return await self.r.get(K_GROUP_NODE_BUSY.format(group_id, node_id))

    async def release_group_node_busy(self, group_id: str, node_id: str) -> None:
        await self.r.delete(K_GROUP_NODE_BUSY.format(group_id, node_id))

    async def clear_group_node_busy(self, group_id: str) -> None:
        """清掉某分组下全部节点占位（分组被删除时）。"""
        keys = [
            key async for key in self.r.scan_iter(
                match=K_GROUP_NODE_BUSY.format(group_id, "*")
            )
        ]
        if keys:
            await self.r.delete(*keys)

    # ---- 主节点持仓基线（同步平仓用） ----
    async def get_leader_snapshot(self, node_id: str) -> Optional[list[dict]]:
        """主节点上一轮 strategy 持仓基线；没有基线（首见 / 已过期）返回 None。

        **返回 None 与返回空列表必须区分**：前者表示「不知道上一轮是什么」，
        此时只能建基线不能对比（否则服务重启后会把当前所有持仓误判成新开的）。
        后者表示「上一轮确实空仓」，是有效的对比起点。
        """
        raw = await self.r.get(K_LEADER_SNAPSHOT.format(node_id))
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, list) else None

    async def set_leader_snapshot(
        self, node_id: str, rows: list[dict], ttl: int = LEADER_SNAPSHOT_TTL,
    ) -> None:
        """覆写主节点持仓基线（整体替换，不做增量合并）。"""
        await self.r.set(
            K_LEADER_SNAPSHOT.format(node_id), json.dumps(rows), ex=ttl,
        )

    async def clear_leader_snapshot(self, node_id: str) -> None:
        """清掉基线（节点被移除 / 不再担任带单节点时）。"""
        await self.r.delete(K_LEADER_SNAPSHOT.format(node_id))

    # ---- 主节点限价撤单：挂单基线（撤单检出用） ----
    async def get_leader_order_book(
        self, node_id: str,
    ) -> dict[str, dict]:
        """主节点各魔术号的挂单基线 `{magic: {"count": n, "tickets": [...]}}`。

        与持仓基线分开存：持仓基线每轮整体覆写（只关心「哪几笔没了」），
        而挂单基线必须**记住曾经挂过多少张**，才能在挂单全部消失时判定
        「被撤了」而不是「本来就没有」。

        为什么必须独立于持仓基线：挂单消失的那一轮，持仓基线里挂单行也
        一起被覆盖成空，下一轮再对比就看不出「曾经有过挂单」—— 撤单
        检出必须靠这份记忆。
        """
        raw = await self.r.get(K_LEADER_ORDER_BOOK.format(node_id))
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    async def set_leader_order_book(
        self, node_id: str, book: dict[str, dict],
        ttl: int = LEADER_ORDER_BOOK_TTL,
    ) -> None:
        """覆写主节点挂单基线（整体替换）。"""
        await self.r.set(
            K_LEADER_ORDER_BOOK.format(node_id), json.dumps(book), ex=ttl,
        )

    async def clear_leader_order_book(self, node_id: str) -> None:
        """清掉挂单基线。"""
        await self.r.delete(K_LEADER_ORDER_BOOK.format(node_id))

    # ---- 主节点撤单同步：已处理 ticket 去重 ----
    async def is_leader_cancel_seen(self, node_id: str, ticket: int) -> bool:
        """这张撤单 ticket 是否已经处理过（幂等去重）。"""
        return bool(
            await self.r.sismember(K_LEADER_CANCEL_SEEN.format(node_id), int(ticket))
        )

    async def mark_leader_cancel_seen(
        self, node_id: str, tickets: list[int], ttl: int = LEADER_CANCEL_SEEN_TTL,
    ) -> None:
        """标记一批撤单 ticket 已处理。集合整体续期，避免单个 key 过期导致重复。"""
        if not tickets:
            return
        key = K_LEADER_CANCEL_SEEN.format(node_id)
        await self.r.sadd(key, *[int(t) for t in tickets])
        await self.r.expire(key, ttl)

    async def clear_leader_cancel_seen(self, node_id: str) -> None:
        await self.r.delete(K_LEADER_CANCEL_SEEN.format(node_id))

    # ---- 离线节点的待补发终止指令 ----
    async def push_pending_stop(self, node_id: str, command: dict, ttl: int) -> None:
        """节点离线时暂存策略终止指令，等其重连后补发。

        TTL 是兜底：节点长期不回来时自动过期，避免无限堆积。
        """
        key = K_NODE_PENDING_STOP.format(node_id)
        await self.r.rpush(key, json.dumps(command))
        await self.r.expire(key, ttl)

    async def pop_pending_stops(self, node_id: str) -> list[dict]:
        """取出并清空某节点的待补发终止指令。"""
        key = K_NODE_PENDING_STOP.format(node_id)
        raw = await self.r.lrange(key, 0, -1)
        if not raw:
            return []
        await self.r.delete(key)
        out: list[dict] = []
        for item in raw:
            try:
                out.append(json.loads(item))
            except (TypeError, ValueError):
                continue
        return out

    async def clear_trade_runtime(self) -> int:
        """清空交易相关 Redis 运行态（轮询队列/进度、组内占位、去重、执行锁）。

        节点 / 分组 / 策略 / 过滤配置与在线状态保留。返回删除的 key 数量。
        """
        patterns = (
            K_POLL_PENDING,
            "signal:poll:*",
            "group:node:busy:*",
            "node:pending_stop:*",
            "dedup:*",
            "lock:exec:*",
            "limit_watch:*",
            "smc:task:*",
        )
        deleted = 0
        seen: set[str] = set()
        for pattern in patterns:
            if "*" in pattern:
                keys = [key async for key in self.r.scan_iter(match=pattern)]
            else:
                keys = [pattern] if await self.r.exists(pattern) else []
            fresh = [k for k in keys if k not in seen]
            if not fresh:
                continue
            seen.update(fresh)
            deleted += int(await self.r.delete(*fresh) or 0)
        return deleted

    async def get_group_rotation(self, group_id: str) -> list[str]:
        """读取分组内的轮转顺序（node_id 有序列表）；不存在则返回空列表。"""
        raw = await self.r.get(K_GROUP_ROTATION.format(group_id))
        return json.loads(raw) if raw else []

    async def save_group_rotation(self, group_id: str, order: list[str]) -> None:
        """持久化分组轮转顺序（领取成功后把消费节点移到队尾，重启后仍延续轮转）。"""
        await self.r.set(K_GROUP_ROTATION.format(group_id), json.dumps(order))

    # ----------------- SMC 价位副本 -----------------
    async def set_task_smc(self, task_id: int, payload: dict) -> None:
        """整体覆写该任务的 SMC 副本。TTL 只是兜底，进行中的任务会不断被新推送续上。"""
        await self.r.set(
            K_SMC_TASK.format(int(task_id)), json.dumps(payload), ex=SMC_TASK_TTL,
        )

    async def get_task_smc(self, task_id: int) -> Optional[dict]:
        raw = await self.r.get(K_SMC_TASK.format(int(task_id)))
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    # ----------------- 限价挂单监听 -----------------
    async def try_lock_limit_watch(self, node_id: str, ticket: int, ttl: int = 60) -> bool:
        return bool(
            await self.r.set(
                K_LIMIT_WATCH_LOCK.format(node_id, ticket), "1", nx=True, ex=ttl,
            )
        )

    async def release_limit_watch_lock(self, node_id: str, ticket: int) -> None:
        await self.r.delete(K_LIMIT_WATCH_LOCK.format(node_id, ticket))

    async def mark_limit_watch_done(self, node_id: str, ticket: int, ttl: int = 86400) -> None:
        await self.r.set(K_LIMIT_WATCH_DONE.format(node_id, ticket), "1", ex=ttl)
        await self.r.delete(K_LIMIT_WATCH_LOCK.format(node_id, ticket))

    async def is_limit_watch_done(self, node_id: str, ticket: int) -> bool:
        return bool(await self.r.get(K_LIMIT_WATCH_DONE.format(node_id, ticket)))

    # ----------------- 人工「删挂单」 -----------------
    async def acquire_cancel_pending_lock(self, node_id: str, ttl_s: int = 30) -> bool:
        """节点级互斥锁：同一节点同一时刻只允许一个删挂单流程在跑。

        前端按钮 loading 只挡单标签页；多标签页 / 多用户并发靠这把锁。
        """
        return bool(
            await self.r.set(K_CANCEL_PENDING_LOCK.format(node_id), "1", nx=True, ex=ttl_s)
        )

    async def release_cancel_pending_lock(self, node_id: str) -> None:
        await self.r.delete(K_CANCEL_PENDING_LOCK.format(node_id))

    async def mark_cancel_pending_busy(self, node_id: str, ttl_s: int = 10) -> None:
        """标记「该节点正在人工批量撤单」，限价监听据此避让，避免两边同时动同一张单。"""
        await self.r.set(K_CANCEL_PENDING_BUSY.format(node_id), "1", ex=ttl_s)

    async def clear_cancel_pending_busy(self, node_id: str) -> None:
        await self.r.delete(K_CANCEL_PENDING_BUSY.format(node_id))

    async def is_cancel_pending_busy(self, node_id: str) -> bool:
        return bool(await self.r.get(K_CANCEL_PENDING_BUSY.format(node_id)))

    async def note_manual_cancelled_ticket(self, node_id: str, ticket: int,
                                           ttl_s: int = 300) -> None:
        """记下「这张挂单被人工批量撤单撤掉了」。

        限价监听的单张撤单若失败且命中这张表，说明单子已不存在 —— 不是它失败，
        不该给用户记 cancel_failed 误报。
        """
        await self.r.set(K_CANCEL_PENDING_TICKET.format(node_id, ticket), "1", ex=ttl_s)

    async def is_manual_cancelled_ticket(self, node_id: str, ticket: int) -> bool:
        return bool(await self.r.get(K_CANCEL_PENDING_TICKET.format(node_id, ticket)))

    async def note_limit_watch_reject(
        self, node_id: str, ticket: int, fingerprint: str, ttl: int = 300,
    ) -> bool:
        """同一张单同一原因只记一次。返回 True 表示这是新的拒绝（应写日志）。"""
        key = K_LIMIT_WATCH_REJECT.format(node_id, ticket)
        prev = await self.r.get(key)
        await self.r.set(key, fingerprint, ex=ttl)
        return prev != fingerprint

    # ----------------- 策略实例 -----------------
    async def cache_strategy(self, strategy: dict) -> None:
        sid = strategy["strategy_id"]
        await self.r.set(K_STRATEGY.format(sid), json.dumps(strategy))
        await self.r.sadd(K_STRATEGIES, sid)
        # 策略集合变了 -> 进程内缓存立即失效
        self.invalidate_collection_cache(_CK_STRATEGIES)

    async def get_strategy(self, strategy_id: str) -> Optional[dict]:
        raw = await self.r.get(K_STRATEGY.format(strategy_id))
        return json.loads(raw) if raw else None

    async def get_strategies(self, strategy_ids: list[str]) -> dict[str, dict]:
        """批量读策略快照 {strategy_id: strategy}，缺失的键不出现在结果里。

        一次 MGET 取代「逐个 get_strategy」的线性 RTT —— 列表页常见「取这些
        分组用到的全部策略」，逐个读要 N 次往返。
        """
        ids = [str(sid) for sid in (strategy_ids or []) if sid]
        if not ids:
            return {}
        raws = await self.r.mget([K_STRATEGY.format(sid) for sid in ids])
        out: dict[str, dict] = {}
        for sid, raw in zip(ids, raws):
            if raw:
                out[sid] = json.loads(raw)
        return out

    async def all_strategies(self) -> list[dict]:
        # MGET 批量读（原因同 all_nodes：避免逐个 GET 的线性 RTT）
        # 进程内短 TTL 缓存：limit_watch 每份账户快照都要读一遍全部策略。
        payload = await self._cached_collection(_CK_STRATEGIES, self._load_all_strategies)
        return json.loads(payload)

    async def _load_all_strategies(self) -> str:
        ids = list(await self.r.smembers(K_STRATEGIES))
        if not ids:
            return "[]"
        raws = await self.r.mget([K_STRATEGY.format(sid) for sid in ids])
        return json.dumps([json.loads(raw) for raw in raws if raw])

    async def delete_strategy(self, strategy_id: str) -> None:
        await self.r.delete(K_STRATEGY.format(strategy_id))
        await self.r.srem(K_STRATEGIES, strategy_id)
        # 策略集合变了 -> 进程内缓存立即失效
        self.invalidate_collection_cache(_CK_STRATEGIES)

    # ----------------- 登录用户权限快照 -----------------
    async def get_principal_cache(self, username: str) -> Optional[dict]:
        raw = await self.r.get(K_PRINCIPAL.format(username))
        return json.loads(raw) if raw else None

    async def set_principal_cache(self, username: str, data: dict, ttl: int) -> None:
        await self.r.set(K_PRINCIPAL.format(username), json.dumps(data), ex=ttl)

    async def delete_principal_cache(self, *usernames: str) -> None:
        keys = [K_PRINCIPAL.format(u) for u in usernames if u]
        if keys:
            await self.r.delete(*keys)

    # ----------------- 带单员绩效预聚合（主节点口径）-----------------
    async def get_leader_stats(self, leader_user_id: int) -> Optional[dict]:
        """读某个带单员的预聚合绩效（四窗口一次性算好）。

        返回 {window: summary}；**未命中返回 None** —— 调用方据此决定
        是否回源查库（列表接口不回源，保证延迟恒定）。
        """
        raw = await self.r.get(K_LEADER_STATS.format(leader_user_id))
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def set_leader_stats(self, leader_user_id: int, data: dict, ttl: int) -> None:
        await self.r.set(
            K_LEADER_STATS.format(leader_user_id),
            json.dumps(data),
            ex=ttl,
        )

    async def delete_leader_stats(self, *leader_user_ids: int) -> None:
        keys = [K_LEADER_STATS.format(u) for u in leader_user_ids if u]
        if keys:
            await self.r.delete(*keys)

    # ----------------- AI 机器人绩效预聚合（主节点口径）-----------------
    async def get_robot_stats(self, leader_user_id: int) -> Optional[dict]:
        """读某个机器人的主节点绩效预聚合（四窗口一次性算好）。

        与 `get_leader_stats` 结构一致但 key 不同：两边聚合范围相同（都是主节点），
        差异在展示单位与跟单人数的统计范围，共用一个 key 会互相覆盖。
        """
        raw = await self.r.get(K_ROBOT_STATS.format(leader_user_id))
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def set_robot_stats(self, leader_user_id: int, data: dict, ttl: int) -> None:
        await self.r.set(
            K_ROBOT_STATS.format(leader_user_id),
            json.dumps(data),
            ex=ttl,
        )

    async def delete_robot_stats(self, *leader_user_ids: int) -> None:
        keys = [K_ROBOT_STATS.format(u) for u in leader_user_ids if u]
        if keys:
            await self.r.delete(*keys)

    # ----------------- 短信验证码 / 限频 -----------------
    async def save_sms_code(
        self, purpose: str, phone: str, payload: dict, ttl: int,
    ) -> None:
        """写入验证码（只存哈希）；同号码同用途的旧码被覆盖。"""
        await self.r.set(K_SMS_CODE.format(purpose, phone), json.dumps(payload), ex=ttl)

    async def get_sms_code(self, purpose: str, phone: str) -> Optional[dict]:
        raw = await self.r.get(K_SMS_CODE.format(purpose, phone))
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def delete_sms_code(self, purpose: str, phone: str) -> None:
        """作废验证码（校验通过即焚 / 错误次数超限时作废）。"""
        await self.r.delete(K_SMS_CODE.format(purpose, phone))

    async def incr_sms_send_counter(self, key: str, ttl: int) -> int:
        """计数 +1 并首次设置 TTL，返回当前值。

        TTL 覆盖到当天结束即可（发送计数是「每日上限」语义），但为避免跨天边界
        的计数残留，这里统一给一个覆盖窗口。
        """
        value = await self.r.incr(key)
        if int(value) == 1:
            await self.r.expire(key, ttl)
        return int(value)

    async def get_sms_send_counter(self, key: str) -> int:
        raw = await self.r.get(key)
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    async def acquire_sms_lock(self, phone: str, ttl: int) -> bool:
        """抢占发送冷却锁；拿到返回 True（已存在则 False）。"""
        return bool(await self.r.set(K_SMS_LOCK.format(phone), "1", nx=True, ex=ttl))

    async def release_sms_lock(self, phone: str) -> None:
        """释放发送冷却锁。"""
        await self.r.delete(K_SMS_LOCK.format(phone))

    # ----------------- 改绑发码配额（按账号） -----------------
    async def incr_rebind_quota(self, user_id: int, day: str, ttl: int) -> int:
        """改绑发码配额 +1，返回当前值（已含本次）。

        按 **账号** 而不是按号码统计：一个被盗账号可以换着号码发码，只按号码
        设闸挡不住它。ttl 覆盖到当天结束。
        """
        key = K_SMS_REBIND_QUOTA.format(int(user_id), day)
        value = await self.r.incr(key)
        if int(value) == 1:
            await self.r.expire(key, ttl)
        return int(value)

    async def get_rebind_quota(self, user_id: int, day: str) -> int:
        """当前账号今日的改绑发码次数（只读）。"""
        return await self.get_sms_send_counter(
            K_SMS_REBIND_QUOTA.format(int(user_id), day)
        )
