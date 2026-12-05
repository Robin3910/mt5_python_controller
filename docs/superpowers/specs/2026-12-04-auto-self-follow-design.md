# 自动自跟单：非主节点自动跟随本人带单分组（免申请免审核）

日期：2026-12-04
状态：设计已确认，**待实施**
范围：普通带单市场（tpl_2 趋势 / tpl_3 网格）的自跟单自动化
相关文档：

- `docs/superpowers/specs/2026-11-11-*`（带单频道审核流，见 `我的带单频道技术方案.md`）
- `docs/superpowers/plans/2026-10-21-follower-inheritance-plan.md`（跟单节点继承）

---

## 1. 需求与术语

### 1.1 原始诉求

> 我的子节点注册上来之后，自动去跟单我自己的带单里面的那些分组，
> 不需要我再去申请以及审核。

### 1.2 术语对齐（重要）

本系统**没有「子用户 / 子账号」这个实体**。节点的归属完全由 `nodes.owner_user_id` 决定，
一个用户可以持有多个节点。按 `nodes.is_primary` 分两类：


| 术语       | 定义                                          | 语义                                            |
| -------- | ------------------------------------------- | --------------------------------------------- |
| **主节点**  | `is_primary = True`（同一 `owner_user_id` 下唯一） | 对外发信号的**带单源**。交易页触发信号、限价监听、分发目标都以它为准          |
| **非主节点** | 同名下其余节点                                     | 额外挂着的 MT5 账号。本文旧草稿口语化叫过「备号」，**正式术语一律用「非主节点」** |


**关键推论**：本需求里的「子节点」与带单员是**同一个人**（同一个 `user_id`）——
即**自跟单**（系统已支持，见 `backend/tests/test_follow_api.py::test_self_follow_own_group_with_own_backup_node`）。

因此本需求**不需要**「上下级用户」概念、**不需要**新增绑定关系表、
**不需要**新的审核状态机 —— 关系天然由 `owner_user_id` 决定。

### 1.3 语义规则（一句话）

> 对用户 U：U 的每一个「非主节点 × 已启用 × 已开通」的节点，
> 自动成为 U 的每一个「带单源分组」的跟单成员。

因为这是 **节点 × 分组** 的笛卡尔积，需要两个方向的补建时机（见 §5）。

---



## 2. 现状盘点



### 2.1 目标链路上的既有能力（可直接复用，不另写）


| 能力              | 位置                                                                                    | 说明                                                |
| --------------- | ------------------------------------------------------------------------------------- | ------------------------------------------------- |
| 申请单与生效关系分离      | `follow_requests.py` + `orm.FollowRequest`                                            | pending 不进 `followers` 缓存，不占 busy、不分配魔术号          |
| **自动批准**跟单的完整实现 | `follow_inheritance.approve_inherited`                                                | 写关系 + 申请置 approved + 审计 + 幂等 + 「曾被拒绝/移出则不再自动跟」的判定 |
| 分组继承已有跟单关系      | `POST /api/groups/{gid}/adopt-followers` → `follow_service.adopt_followers_for_group` | OrderDialog 触发流程中已无条件调用                           |
| 带单源校验           | `follow_requests.validate_group`                                                      | 能力 / 暂停 / 主节点 / 分组启用 / 模版在市场内 / 策略启用              |
| 节点准入校验          | `follow_requests.validate_node`                                                       | 归属 / 启用 / 已开通 / 非该分组自有成员                          |
| 写生效关系           | `follow_service.write_following`                                                      | 事务内写；`restart_stopped=False` 不复活 stopped          |
| 刷新分组缓存          | `follow_service._refresh_groups`                                                      | 写库后刷新 Redis                                       |
| 跟单员自行移出         | `POST /api/follow/leave`                                                              | 语义不变，自动建立的关系同样可移出                                 |
| 带单员移除成员         | `follow_channel_service.members(remove=True)`                                         | 自动关系也落 `follow_request` 行 → 频道页天然可见可移除            |
| 节点生命周期清理        | `follow_service.remove_node_followings`                                               | 节点删除 / 归属转移时清关系                                   |
| 带单源分组判定         | `follow_rules.followable_groups`                                                      | 带单广场 / 详情 / join **三处共用的唯一入口**                    |




### 2.2 缺口


| 缺口                 | 说明                                                                                                    |
| ------------------ | ----------------------------------------------------------------------------------------------------- |
| **① 缺「自动批准」的触发入口** | `approve_inherited` 只在「分组继承」时被调用，且只搬运**已存在**的关系（`list_for_groups` 只看已生效的跟单），**不会把「从没跟过的非主节点」拉进来**     |
| **② 缺节点开通时的补建**    | 节点 `pending → approved` 时完全没有跟单相关动作 —— 这正是「每次都要手动申请 + 自己审」的直接原因                                       |
| **③ 缺自跟单的人工审核豁免**  | `follow_requests.review` 要求 `row.leader_user_id == principal.user_id`；自跟单场景下 U 既是申请人又是带单员，等于「自己申请自己审」 |


---



## 3. 设计决策



### 决策一：默认全开，**不做用户可见的开关**

```
users.auto_follow_own_groups : bool   DEFAULT 1
```

**用户侧没有任何设置项**（已确认）—— 不做前端开关、不让用户去设置。
自动自跟单是这个功能的**固有行为**，不是可选项。

- 用户级而非节点级：用户通常有多个非主节点，天然全开。
- **默认值 = 1（开）**，新建用户与存量用户一致。

**那用户怎么退出？** 靠已有的两条路径，**不需要新开关**：


| 退出方式       | 操作                     | 效果                                 |
| ---------- | ---------------------- | ---------------------------------- |
| 从某个分组移出该节点 | 「我的带单频道」→ 移除成员         | 该 (分组, 节点) 组合**永久不再自动重建**（§6 红线 2） |
| 整个节点不跟了    | 停用该节点（`enabled=False`） | reconcile 候选节点筛掉它，不再新建关系           |


粒度是**「分组 × 节点」**，比一个全局开关细得多 —— 这实际上比全局开关更好用。

**后端仍保留这一列**，作为**管理员/运维的止血阀**（无前端 UI）：
万一线上发现这个功能有异常，管理员能按用户关掉，不必发版。
它不是「让用户设置」，是运维手段。

> ⚠️ **不做批量 reconcile 脚本**（上线时不给存量用户批量建关系）。
> 存量用户的效果是「**下次开通节点或建分组时自动跟上**」——
> 这正是本需求的原始诉求，且上线零副作用（§13）。



### 决策二：范围 = 本人名下**所有带单源分组**（普通带单市场）

- 判定入口复用 `follow_rules.followable_groups(groups, U, primary_id, market=follow_rules.FOLLOW_MARKET_TEMPLATE_IDS, strategy_templates_map=tmpl_map)`
—— 这正是带单广场 / 详情 / join 三处共用的口径，**不会与「带单广场能看到什么」产生分歧**。
- 含 tpl_2（趋势）与 tpl_3（网格）；**不含 tpl_1（AI 机器人）** —— AI 是另一套表
（`ai_follow_application`）与另一套流程，见 §9 二期。



### 决策三：触发时机 = **节点开通即建**（on_approve）

- 节点 `approval_status: pending → approved` 且 `enabled` 后立即建立关系。
- 好处：「我的跟单」里立刻可见，信号一来就同步，没有延迟窗口。
- 另配一个「分组新增」与「主节点切换」的补建时机兜底（§5），因为笛卡尔积的两个方向都要覆盖。

### 决策三之三：前提 —— 用户必须持 `follow_leader` 能力

「带单源分组」是**带单员**的东西，所以自跟单的前提是「这个人自己是带单员」：

- `follow_requests.review`（自动批准 pending 要走的审批收口处）第一件事就是
  `if not permissions.can_be_leader(principal): raise HTTPException(403, "需要带单能力")`。
- 没有该能力的人，名下的分组根本不是带单源分组（`followable_groups` 里
  `is_leader_source_group` 判的是「owner == 带单员 且 含主节点」，
  而带单员身份本身由能力决定）。

因此 reconcile 的前置校验包含 `can_be_leader`；没有该能力的用户
**整个自动跟单不成立**（不建任何关系），而不是「建了但审批走不通」的半吊子状态。

### 决策三之二：不加「自动跟上的节点」标识

已确认：**不需要**在前端额外标注哪些节点是自动建立的。
数据层仍会写 `follow_request.source = "auto"`（便于审计与排查），
但前端不额外展示。

### 决策四：不需要「子用户同意」环节

已确认：本系统里的「子节点」就是同一个用户自己的非主节点，
**不存在第三方用户被动被拉入跟单**的情况，因此不涉及「未同意即产生实盘交易」的合规问题。
（对比：若是多用户代理关系，则需要显式同意 —— 那不在本需求范围内。）

---



## 4. 数据模型



### 4.1 `users` 加一列

```python
# backend/app/orm.py  —— class User
# 自动自跟单：非主节点自动跟随本人带单源分组。默认开启。
# 这是运维止血阀，无前端 UI —— 用户不需要设置，退出走「频道页移除」或「停用节点」。
auto_follow_own_groups: Mapped[bool] = mapped_column(
    Boolean, default=True, server_default="1"
)
```

新建用户与存量用户一致，**都是开**（`default=True` + `server_default="1"`）。

### 4.2 迁移

```python
# backend/app/db.py
def _migrate_users_auto_follow(sync_conn) -> None:
    """users.auto_follow_own_groups：非主节点自动跟随本人带单分组（默认开）。"""
```

写法参照既有 `_migrate_users_follow_paused`（`backend/app/db.py:55`）：

```python
inspector = inspect(sync_conn)
if "users" not in inspector.get_table_names():
    return
cols = {c["name"] for c in inspector.get_columns("users")}
dialect = sync_conn.engine.dialect.name
bool_type = "TINYINT(1) NOT NULL DEFAULT 1" if dialect == "mysql" else "BOOLEAN NOT NULL DEFAULT 1"
if "auto_follow_own_groups" not in cols:
    sync_conn.execute(text(f"ALTER TABLE users ADD COLUMN auto_follow_own_groups {bool_type}"))
```

在 `init_db()` 的调用链里追加（`backend/app/db.py:935` 起）：

```python
await conn.run_sync(_migrate_users_auto_follow)
```

> ⚠️ **存量用户会被置为「开」，但上线瞬间不会建任何关系** —— 这两件事不矛盾。
>
> 自动跟单只在**触发点**发生（T1 开通节点 / T2 建分组 / T3 换主节点 / T4 手动对账）。
> 存量用户部署后**不做任何操作**，就不会建任何关系；
> 直到他自己开通下一个节点或新建分组，才会自动跟上 —— 这正是本需求的原始诉求。
>
> **因此绝对不要在部署时跑批量 reconcile 脚本。** 那样才会真的在上线瞬间
> 给所有存量用户批量建立实盘跟单关系（关系数 = 非主节点数 × 带单源分组数），
> 既无必要（用户下次操作就会自动补上），又有实盘风险。



### 4.3 `follow_request.source` 取值扩展

`source` 已是 `String(16)`，现有取值 `join / inherit / legacy`。新增：


| 取值     | 含义                                   |
| ------ | ------------------------------------ |
| `auto` | 自动自跟单建立的关系（`follow_auto_service` 写入） |


`legacy` 迁移脚本 `follow_requests.migrate_legacy` 不受影响。

---



## 5. 核心服务设计



### 5.1 新文件 `backend/app/follow_auto_service.py`

```python
async def reconcile_for_owner(
    store: RedisStore,
    owner_user_id: int,
    *,
    actor=None,
    ip: str | None = None,
) -> dict:
    """把该用户的非主节点补建成其带单源分组的跟单成员。

    返回 {"adopted": [...], "skipped": [...], "groups": N, "nodes": N}
    """
```



#### 执行步骤

```
0. 前置：读 users.auto_follow_own_groups；关闭 → 直接返回空结果
1. 取本人节点（Redis 缓存为准）：
   all_nodes = await store.all_nodes()
   owned = [n for n in all_nodes if normalize_owner(n.owner_user_id) == owner_user_id]
2. 取主节点：
   primary = follow_rules.primary_node_of(owned, owner_user_id)
   无主节点 → 无法有带单源分组，直接返回
3. 取可跟分组（带单市场）：
   all_groups = await store.all_groups()
   strategies = await follow_service._strategies_of(all_groups, store)   # 读缓存，不回源
   tmpl_map = follow_service.template_ids_from_db(set(strategies))       # 只补缓存缺失的
   groups = follow_rules.followable_groups(
       all_groups, owner_user_id, primary["node_id"],
       market=follow_rules.FOLLOW_MARKET_TEMPLATE_IDS,
       strategy_templates_map=tmpl_map,
   )
4. 候选节点 = owned 中 approval_status == "approved" 且 enabled 且 **not is_primary**
5. 双重循环 (group, node)：
   a. 该 node 已是该 group 的 owner 成员 → skip「已是自有成员，天然接收信号」（§7.3）
   b. 已有生效关系（group_follower_node 有行）      → skip「已跟随」
   c. 该组合有 pending 的手工申请单                  → **直接批准**它（走 follow_requests.review）
   d. 该组合历史上被 rejected / 被移出（cancelled）    → skip（复用 _skip_reason 的后半段判定）
   e. 其余                                          → 新建生效关系 + 落一条 approved 的 FollowRequest
   （c 必须在 d 之前：_skip_reason 对 pending 行会先返回「主动申请仍需人工审核」，
    顺序反了就永远走不到自动批准。见 §5.2 的说明）
6. 刷新受影响分组的缓存：follow_service._refresh_groups(store, group_ids)
7. 审计：follow_requests.audit(session, actor, "follow_auto_apply", ...)
```



#### 校验复用表（**全部复用，不另写一套**）


| 校验项                                            | 复用函数                                                    |
| ---------------------------------------------- | ------------------------------------------------------- |
| 分组是带单源 / 含主节点 / 未禁用 / 主人未暂停带单 / 模版在带单市场 / 策略启用 | `follow_requests.validate_group`                        |
| 节点归属正确 / 已启用 / 已开通 / 非该分组自有成员                  | `follow_requests.validate_node`                         |
| 写生效关系（owner 一致、幂等、不复活 stopped）                 | `follow_service.write_following(restart_stopped=False)` |
| 「曾被拒绝 / 曾被移出 → 不再自动跟」                          | `follow_inheritance._skip_reason`（**只用后半段**，见 §5.2）     |
| 刷新分组缓存                                         | `follow_service._refresh_groups`                        |
| 写审计                                            | `follow_requests.audit`（category="follow"）              |




#### 主节点永不参与

主节点必然是分组 owner 成员（带单源分组必须含主节点），
`follow_requests.validate_node` 的「已是该分组的自有成员 → 409」分支会天然拦掉。
**但仍要在第 4 步显式排除** `is_primary`，双保险 —— 因为 `validate_node` 的报错语义
是「已是自有成员」，用它来表达「主节点不能跟单」会让日志和 skip 原因失真。

同理，**任何已经是该分组 owner 成员的非主节点也要显式排除**（§7.3）——
`validate_node` 会抛 409，若不预先排除，reconcile 的 skip 列表会被大量
「节点已是该分组的自有成员」淹没，真正的异常（权限失效、归属变更）就被埋了。

### 5.2 pending 手工申请的自动批准

自跟单场景下用户已经手动申请过、且处于 pending 时，**直接批准**而不是重建申请单：

- 复用 `follow_requests.review(store, principal, request_id, approve=True, ...)`；
该函数内部会重新校验权限 / 用户启用 / 节点归属 / 策略快照 / 关系归属，
通过后写生效关系 + 置 approved + 写审计 + 刷新缓存；
- `principal` 就是 U 自己（`rbac_service.load_principal(store, U.username)`）；
`review` 的归属校验 `row.leader_user_id != principal.user_id` 在自跟单下天然成立。

> 为什么批准而不是重建：`follow_requests.review` 已经把「审批通过」的所有校验与副作用
> 收在一处，重建申请单等于把这套逻辑复制一遍，日后必然漂移。

> ⚠️ **不能直接照搬** `_skip_reason` **的判定顺序** —— 这是复用时最容易踩的坑。
> `_skip_reason`（`backend/app/follow_inheritance.py:14`）对 pending 行先返回
> 「主动申请仍需人工审核」（因为它服务于「继承」场景，那里 pending 必须等人审）。
> 而本需求恰恰**要自动批准**那个 pending。
> 所以 reconcile 的判定顺序必须是：
>
> 1. 先查有没有 **pending** 行 → 有就**自动批准**（走 `review`），跳过 `_skip_reason`；
> 2. 没有 pending 时，才用 `_skip_reason` 判定 rejected / cancelled 的历史。
>
> 换句话说：`_skip_reason` **只用它的后半段（rejected / cancelled 判定），
> 前半段（pending 判定）要跳过。** 否则所有「用户手动申请过」的组合都会被跳过，
> 自动批准这条路径永远不会执行。

> ⚠️ `review` **可能抛 409「带单源或策略已变更，请重新申请」**
> （`backend/app/follow_requests.py:143`）：申请单里的 `leader_primary_node_id` /
> `strategy_id` 与当前实际值不一致时触发（例如申请后主节点换过）。
> 这属于**正常的时序差异**，不是错误 —— reconcile 应捕获该 409 并记为 skip，
> 不应让整个 reconcile 失败。



### 5.3 与既有「继承」链路的关系

现有 `POST /api/groups/{gid}/adopt-followers` 在 OrderDialog 触发流程中已无条件调用，
它解决的是「带单员换品种 / 换策略类型新建分组时，把**已跟过的**节点继承过来」。

本需求的 reconcile 解决的是「把**还没跟过**的非主节点也拉进来」。

两者**互补、不冲突**：


| 场景             | 关系来源          | 走哪条                      |
| -------------- | ------------- | ------------------------ |
| 新分组继承已有跟单节点    | 别的分组里已生效的关系   | 既有 `adopt_followers`（不动） |
| 新分组把本人的非主节点拉进来 | owner 自己的非主节点 | 本方案的 reconcile（新增）       |


**实现位置的选择**：

- T2（分组成为带单源）直接调 `follow_auto_service.reconcile_for_owner` —— 简单可靠；
- **不**去改 `follow_service.adopt_followers_for_group`。理由：该函数被
`POST /api/groups/{gid}/adopt-followers` 与 OrderDialog 两条路径共用，
它的语义是「继承**已存在**的关系」，往里塞「凭空拉入新节点」会破坏它原有的
「绝不引入本来就没跟我的人」这条不变量（见 `docs/superpowers/plans/2026-10-21-follower-inheritance-plan.md` 决策 2）。



### 5.4 新建关系时「申请单 + 生效关系」的写法

新建立的自跟单关系必须**同时**写两张表，缺一不可：


| 表                     | 写入内容                                                                                    | 缺了会怎样                     |
| --------------------- | --------------------------------------------------------------------------------------- | ------------------------- |
| `group_follower_node` | 生效关系（真正收信号）                                                                             | 不收信号                      |
| `follow_request`      | `status="approved"`、`source="auto"`、`follower_user_id = leader_user_id = owner_user_id` | 频道页看不到这个成员、带单员无法移除它、审计链断裂 |


`follow_request` 这一行是关键：**带单员移除成员的入口**
（`follow_channel_service.members(remove=True)`）是先查 `follow_request` 行
再查 `group_follower_node` 行的（`backend/app/follow_channel_service.py:112`）。
只有生效关系没有申请单的话，这个节点就成了「移不出去」的僵尸跟单成员。

写法上复用 `follow_service.write_following`（事务内写 + 幂等 + 不复活 stopped）
与 `follow_requests.snapshot`（快照字段），与手工申请保持同一套字段语义。

> `source="auto"` 只在数据层标记，**前端不展示**（§3 决策三之二）。
> `source` 列长 16 字符，`"auto"` 放得下。

---



## 6. 三条红线

> 这三条是本需求的安全边界，写进代码注释与本文档，任何实现不得违反。



### 红线 1：主节点永不参与自动跟单

主节点是带单源。让自己跟自己的单会造成信号回流（分组 → 主节点 → 分组）。
实现上：候选节点筛选时显式排除 `is_primary`（§5.1 第 4 步）。

### 红线 2：人工移除过的不自动复活

- 用户自己 `POST /api/follow/leave` → 关系删除，申请单置 `cancelled`（reason="跟单已移出"）
- 带单员在频道页 `POST /api/follow-channel/members/remove` → 关系删除，申请单置 `cancelled`（reason="带单员已移出该节点"）

这两种情况下一次 reconcile **不得**重建关系。
复用 `follow_inheritance._skip_reason` 的**后半段**判定：

```python
if row.status == "rejected" or (
    row.status == "cancelled" and row.reason in ("带单员已移出该节点", "跟单已移出")
):
    return "目标组曾拒绝或移出该节点，请主动重新申请"
```

（`_skip_reason` 的前半段 —— pending 行返回「主动申请仍需人工审核」——
在本需求里**不适用**，因为我们要自动批准 pending。详见 §5.2。）

**语义**：自动跟单只在**首次**建立；一旦人工介入（移除 / 拒绝），以人工为准。
需要恢复 → 用户自己重新走一次申请（`POST /api/follow/join`）。

### 红线 3：用户永远能自行退出（**不依赖任何开关**）

没有用户可见的开关（§3 决策一），所以退出必须靠已有的操作路径：


| 退出方式       | 实现                                        | 粒度      |
| ---------- | ----------------------------------------- | ------- |
| 从某个分组移出该节点 | `POST /api/follow/leave`（用户自己移出自己的跟单）     | 分组 × 节点 |
| 带单员移除成员    | `POST /api/follow-channel/members/remove` | 分组 × 节点 |
| 停用该节点      | `PATCH /api/nodes/{id}` `enabled=False`   | 整个节点    |


前两种都会在 `follow_request` 留下 `cancelled` + reason
（`"跟单已移出"` / `"带单员已移出该节点"`），从而触发红线 2 ——
**该组合永久不再自动重建**。

第三种（停用节点）由 reconcile 的候选节点筛选（§5.1 第 4 步 `enabled` 条件）保证。

自动建立的关系与手工建立的关系在移出路径上**完全无差别**。

---



## 7. 触发点


| #      | 位置                                                                                  | 时机          | 覆盖场景                |
| ------ | ----------------------------------------------------------------------------------- | ----------- | ------------------- |
| **T1** | `node_service._update_node` —— 节点**从不可用变可用**（pending→approved 且 enabled，或重新启用）后 | 节点开通 / 重新启用 | 「子节点注册上来」——**主场景**  |
| **T2** | `group_service._create_group` / `_update_group` —— 分组成为带单源（bind 策略 + 含主节点）后         | 分组新增 / 改绑策略 | 笛卡尔积的另一方向           |
| **T3** | `node_service._set_primary` —— 主节点切换后                                               | 带单源变更       | 换主节点后旧分组不再接单、新分组需补建 |
| **T4** | 新增 `POST /api/follow/auto-reconcile`                                                | 手动 / 运维兜底   | 对账、存量用户一次性补建        |

> **T1 的判据是「可用性变化」而不是「审批通过」**：`was_usable` / `now_usable`
> 各算一次，只有 `False → True` 才触发。理由：停用节点后又重新启用，同样是
> 「节点重新可用」，也应该自动跟上；反之，改个名字不该触发对账。




### 7.1 T1 的精确落点

`node_credentials.activate_if_ready`（`backend/app/node_credentials.py:19`）在
`admin_enable_requested` 为真且 `owner_user_id == requested_by_user_id` 时把
`approval_status` 置 `approved` 并 `enabled = True`。

落点：`node_service._update_node` **提交事务之后、**`store.cache_node(d)` **之后**。
此时 DB 与缓存都是最新态，reconcile 读到的节点一定是 `approved + enabled`。

> ⚠️ 必须在事务外调用：reconcile 自己要开事务（读 pending 申请单、写关系）。
> 若在 `_update_node` 的事务内调用，会与 `node_lifecycle` 的锁形成嵌套，且
> `write_following` 的幂等判定读不到本次刚提交的 `approved` 状态。



### 7.2 T3 的说明（**修正一处常见误解**）

`node_service._set_primary` **保留**跟单关系（不清理），这是既有设计
（`docs/superpowers/plans/2026-10-21-follower-inheritance-plan.md` 约束）。

> ⚠️ **重要纠正**：部分旧设计文档（`2026-10-21-follower-inheritance-plan.md`、
> `docs/follow-branch-map.md` 9.3）写着「跟单节点升主节点会被 409 拦截
> （`code=primary_switch_following_blocked`）」。
> **当前代码里并不存在这条拦截** —— `precheck_active_blocking`
> （`backend/app/node_service.py:66`）只检查**旧主节点上的 in-flight 子任务**，
> 跟单关系不构成阻塞；`backend/tests/test_follow_api.py::test_set_primary_keeps_existing_followings`
> 明确断言「升为主节点允许保留既有带单关系」。
> 唯一与跟单相关的 409 是 `node_service.py` 里 `PrimarySwitchBlocked` 的
> `primary_switch_blocked`（子任务维度），与本需求无关。
> **因此本方案不涉及任何「放行/收紧主节点切换拦截」的改动**，§11 改动清单里
> 也不再有 `precheck_following_blocking` 那一行。

主节点切换后各角色的变化（reconcile 需要正确覆盖）：


| 节点     | 切换前              | 切换后     | reconcile 应有的处理                                                                                              |
| ------ | ---------------- | ------- | ------------------------------------------------------------------------------------------------------------ |
| 新主节点 N | 非主节点，是分组的跟单成员    | 主节点，带单源 | **排除**（红线 1）。它与本分组的既有跟单关系**保留不清**（**已确认**）—— 分发上无影响（`participant_ids` 去重，owner 成员优先），频道页会多一条语义略怪的记录，但保留比误删安全 |
| 旧主节点 P | 主节点，分组的 owner 成员 | 非主节点    | 若 P 仍在该分组的 owner 成员里 → 它已天然收信号，**不需要**跟单关系（见 §7.3）；若 P 不在该分组 → reconcile 会把它拉进来（成为跟单成员）                      |
| 其它非主节点 | 无                | 无       | 保持                                                                                                           |




### 7.3 关键约束：非主节点若已是分组 owner 成员，不需要跟单关系

这是本需求里一个**必须先讲清楚的语义**，否则会写出大量无用的关系：

分发时目标节点集合是 `group_rules.participant_ids`（`backend/app/group_rules.py:190`）=
**owner 成员 + 跟单成员**（去重保序）。也就是说：

> 一个非主节点如果本来就在这个分组里（作为带单员自己的 owner 成员），
> 它**本来就会收到信号**，根本不需要建立跟单关系。

而 `follow_requests.validate_node`（`backend/app/follow_requests.py:56`）对这种节点
会直接抛 409「节点已是该分组的自有成员」。

**因此 reconcile 的真实语义是**：

> 把本人的非主节点拉进**自己还没在里面的**带单源分组。

- 若非主节点已在该分组 → **skip**，理由「已是该分组的自有成员，天然接收信号」；
这不是错误，也不是需要建立的关系。
- 若非主节点不在该分组 → 建立跟单关系。

这条约束顺带解决了一个潜在事故：**自动自跟单不会让同一个节点在同一个分组里
既当 owner 成员又当跟单成员**（两者分发时虽会去重，但语义会混乱、
频道页会重复显示）。

---



## 8. 接口



### 8.1 运维止血阀（**无前端 UI**）

```
PATCH /api/follow/auto-follow
  body: { "enabled": true, "user_id": 7 }
  → 200 { "enabled": true }
```

- 权限：**仅管理员**（`require_admin`）。普通用户**没有**这个入口 ——
用户不需要设置（§3 决策一）。
- 关闭时：写 `users.auto_follow_own_groups = 0`，**不删除**已建立的关系
—— 关 = 不再新增，已生效的关系仍在跑（**已确认**）。
需要彻底停掉 → 走 `leave` / 频道页移除。
- 开启时：只置位，**不立即建关系**。关系在下一个触发点（T1/T2/T3）建立。
- 审计：`follow_auto_follow_toggle`。

> 这是**运维手段**（线上出问题时管理员能按用户关掉，不必发版），
> 不是用户功能。前端不做这个入口。



### 8.2 对账（兜底）

```
POST /api/follow/auto-reconcile
  body: { "user_id": 7 }      # 可选；缺省 = 当前用户
  → 200 { "adopted": [...], "skipped": [...], "groups": N, "nodes": N }
```

- 权限：本人可对自己调用；管理员可对任意用户调用。
- 幂等：重复调用不产生重复行（`uq_follow_group_node` 唯一约束 + `write_following` 返回 False）。
- 审计：`follow_auto_reconcile`，记录 adopted / skipped 计数。

> ⚠️ **部署时不要用它批量刷存量用户**（§4.2）。它是给「单个用户手工对账」用的。



### 8.3 审计动作一览


| action                      | category | 触发       |
| --------------------------- | -------- | -------- |
| `follow_auto_apply`         | follow   | 单条自动关系建立 |
| `follow_auto_reconcile`     | follow   | 一次对账的汇总  |
| `follow_auto_follow_toggle` | follow   | 管理员改开关   |


审计里**不写**任何账户凭证明文，只写 `node_id` / `group_id` / `follower_user_id` / `leader_user_id`。

---



## 9. 不在本期范围


| 项                   | 原因                                                                                                                                                    | 后续                                                                                          |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| **AI 机器人市场（tpl_1）** | 另一套表（`ai_follow_application` / `ai_follow_application_node`）+ 另一套审批（`ai_application_store.submit` / `review`）+ 独立的 `follow_settings`（加仓上限 / 风险 / 总手数） | 二期：仿照本方案做 `follow_auto_service` 的 AI 分支，需额外处理 `follow_settings` 的默认值（AI 跟单有风险参数，无默认则无法自动建立） |
| **跟单手数系数**          | 普通带单市场的跟单节点**直接吃信号手数**（`group_rules.resolve_volume`），没有「每个跟单节点手数系数」（那是 AI 市场 `follow_settings` 独有的）                                                   | 若需要「非主节点用更小手数」，要给普通带单市场补一个系数字段 —— 改动量明显变大，且要改分发层                                            |
| **与他人带单的自动跟单**      | 需要「上下级用户」概念与同意机制                                                                                                                                      | 不做（见 §3 决策四）                                                                                |


---



## 10. 已知限制与风险


| #   | 限制 / 风险                             | 影响                                                                                          | 缓解                                                                        |
| --- | ----------------------------------- | ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| 1   | **关系数量是乘法**                         | 关系数 = 非主节点数 × 带单源分组数                                                                        | 用户规模下可控；`reconcile` 幂等，不会重复膨胀                                             |
| 2   | **存量用户默认开**                         | 存量用户部署后不做操作则不建任何关系；下次开通节点/建分组时自动跟上                                                          | 已确认（§14.1 #2/#5）：**不跑批量 reconcile**。批量刷反而会违反红线 2（用户已手动移除过的组合会被复活）         |
| 3   | **新主节点残留自跟单关系**                     | 节点 N 从「非主节点」升为「主节点」后，它作为跟单成员的旧关系仍在表里；频道页会显示一条语义略怪的「自跟单」记录                                   | 分发上无影响（`participant_ids` 去重，owner 成员优先）；**已确认保留不清**（保留比误删安全）。要消除可在频道页手动移除 |
| 4   | **信号并发下同组同节点可同时承接多条开仓**             | 主节点与非主节点同组同品种时，可能重复开仓                                                                       | `signal_concurrent_enabled` 是分组级开关，**建议对有非主节点跟单的分组保持关闭**；本方案不改变该开关语义      |
| 5   | **普通带单无跟单手数系数**                     | 非主节点与主节点吃同样的手数                                                                              | 见 §9                                                                      |
| 6   | `follow_state = stopped` **的关系不复活** | 跟单员手动停过的节点不会被自动拉回                                                                           | 沿用继承链路的 `restart_stopped=False` 口径                                        |
| 7   | **节点归属转移会清关系**                      | `users_api.assign_nodes_core` 在 `set_owner` 前先调 `remove_node_followings` → 关系被清、申请单被 cancel | 符合预期（节点换主人了）；新主人由 T4 对账重建                                                 |
| 8   | **reconcile 是同步调用**                 | 节点多、分组多时，T1 的响应会变慢                                                                          | reconcile 内部只读缓存 + 少量 DB 查询；必要时改为后台任务（见 §11 待定项）                          |


---



## 11. 改动清单


| 层            | 文件                                          | 改动                                                                               |
| ------------ | ------------------------------------------- | -------------------------------------------------------------------------------- |
| 模型           | `backend/app/orm.py`                        | `users` 加 `auto_follow_own_groups`（默认 1）                                         |
| 迁移           | `backend/app/db.py`                         | `_migrate_users_auto_follow` + `init_db` 调用链                                     |
| 服务           | `backend/app/follow_auto_service.py`（**新**） | `reconcile_for_owner`                                                            |
| 触发           | `backend/app/node_service.py`               | T1（`_update_node` 提交后）、T3（`_set_primary` 之后）                                     |
| 触发           | `backend/app/group_service.py`              | T2（`_create_group` / `_update_group` 之后）                                         |
| 接口           | `backend/app/follow_api.py`                 | `POST /api/follow/auto-reconcile`（对账）、`PATCH /api/follow/auto-follow`（**管理员专用**） |
| 模型(Pydantic) | `backend/app/models.py`                     | `AutoReconcileRequest` / `AutoReconcileResult` / `AutoFollowToggleRequest`       |
| 前端类型         | `frontend/src/api/types.ts`                 | `AutoReconcileResult`                                                            |
| 前端           | `frontend/src/views/FollowView.vue`         | **只加「立即对账」按钮**（可选，见 §14.2 #3）                                                    |
| 测试           | `backend/tests/test_follow_auto.py`（**新**）  | 见 §12                                                                            |


**前端几乎不需要改动**：

- 「我的跟单」里自跟单分组已由 `GET /api/follow/me` 正常返回 → 无需改；
- **不需要开关 UI**（§3 决策一）；
- 唯一可选的是「立即对账」按钮 —— 甚至可以不加，
反正 T1/T2/T3 三个触发点覆盖了正常场景。

---



## 12. 测试要点



### 12.1 后端单测（`backend/tests/test_follow_auto.py`）


| #   | 用例                                                   | 断言                                                   |
| --- | ---------------------------------------------------- | ---------------------------------------------------- |
| 1   | 管理员关掉开关（`auto_follow_own_groups = 0`）                | reconcile 不建立任何关系                                    |
| 2   | 非主节点开通                                               | 该节点出现在 U 所有带单源分组的 `followers` 里                      |
| 3   | **主节点不参与**                                           | 主节点不出现在任何 `group_follower_node` 行                    |
| 4   | 已 `cancelled`（用户 leave 过）                            | 不被重建                                                 |
| 5   | 已 `cancelled`（带单员移除过）                                | 不被重建                                                 |
| 6   | 历史 `rejected`                                        | 不被重建                                                 |
| 7   | 存在 pending 手工申请                                      | 被自动批准，`follow_request.status = approved`，无残留 pending |
| 8   | 非带单市场分组（tpl_1 / 未绑策略）                                | 不被拉入                                                 |
| 9   | 带单员 `follow_paused = True`                           | 不新建关系                                                |
| 10  | 分组 `enabled = False`                                 | 不新建关系                                                |
| 11  | 节点 `enabled = False` / `approval_status != approved` | 不新建关系                                                |
| 12  | 幂等                                                   | 连续 reconcile 两次，关系行数不变                               |
| 13  | **非主节点已是该分组 owner 成员**                               | 不建立关系（skip 理由为「已是自有成员」）；且该节点仍能正常收信号                  |
| 14  | T1 触发                                                | 节点 `pending → approved` 后自动建立关系（无需手动调 reconcile）     |
| 15  | T2 触发                                                | 新建带单源分组后，已有非主节点自动进入                                  |
| 16  | T3 触发                                                | 主节点切换后：新主节点不出现在跟单成员里；旧主节点若不在分组则自动进入                  |
| 17  | 审计                                                   | 每次自动建立写一条 `follow_auto_apply`；审计不含凭证明文               |
| 18  | 权限                                                   | 普通用户**没有**改开关的入口（403）；管理员可代操作任意用户                    |




### 12.2 回归（必须全绿）

```bash
pytest backend/tests/test_follow_api.py -v
pytest backend/tests/test_follow_inheritance.py -v
pytest backend/tests/test_follow_review_dispatch.py -v
pytest backend/tests/test_follow_pause_dispatch.py -v
pytest backend/tests/test_node_dashboard.py -v
pytest backend/tests/test_api.py -v
```

其中尤其重要：

- `test_self_follow_own_group_with_own_backup_node`（自跟单既有行为不变）
- `test_self_follow_rejects_primary_node`（主节点仍被拒）
- `test_set_primary_keeps_existing_followings`（主节点切换仍保留关系 —— **注意此用例说明
既有实现没有「跟单阻塞升主」的拦截**，本方案不得引入）
- `test_set_primary_allowed_after_leaving_followings`
- `test_inflight_old_primary_still_blocks_switching`（真正的 409 拦截只在子任务维度）
- `test_owner_edit_members_keeps_followers`（owner 编辑成员不动跟单成员）



### 12.3 手工

- 用户开 2 个非主节点 + 1 主节点，建 1 个带单源分组 → 开通节点后「我的跟单」出现 2 条；
- 在频道页移除 1 个 → 再次 reconcile 后不回来（**退出路径，不靠开关**）；
- 停用 1 个非主节点 → 不再自动跟；
- 管理员关掉某用户的开关 → 该用户后续开通节点不再自动跟。

---



## 13. 上线顺序

1. **后端先行**（纯增量，无破坏）：
  - 建列（`DEFAULT 1`）+ `follow_auto_service` + 接口 + 触发点。
  - **上线瞬间不建任何关系** —— 存量用户不做操作就不会触发 reconcile。
2. **前端上线**：几乎无需改动（可选加「立即对账」按钮）。
3. **效果**：存量用户**下次开通节点或新建分组时自动跟上**；
  新用户从第一个节点开通起就是自动的。

> ⚠️ **绝对不要在部署时跑批量 reconcile 脚本**（§4.2）——
> 那才会真的在上线瞬间给所有存量用户批量建立实盘跟单关系。
> 存量用户不需要「一次性补齐」：他们的下次操作就会自动补上，
> 而有些组合可能已经被用户手动移除过（红线 2），批量刷反而会违反红线。

---



## 14. 已确认的决策 & 待定项



### 14.1 已确认（2026-12-04）


| #   | 决策                           | 结论                                                |
| --- | ---------------------------- | ------------------------------------------------- |
| 1   | 开关是否做给用户                     | **不做**。没有前端开关、没有设置项。自动自跟单是固有行为                    |
| 2   | 默认值                          | **默认全开**（`DEFAULT 1`），新建与存量一致                     |
| 3   | 用户怎么退出                       | 靠「频道页移除成员」（粒度=分组×节点）或「停用节点」。**不需要全局开关**           |
| 4   | `auto_follow_own_groups` 这一列 | 保留，但**仅作管理员止血阀**，无前端 UI                           |
| 5   | 上线时是否批量 reconcile            | **不批量**。存量用户下次操作自动跟上；批量刷会违反红线 2                   |
| 6   | 新主节点残留的自跟单关系要不要清             | **不清**，保留（保留比误删安全）                                |
| 7   | 关闭开关时是否同时移除已建立的关系            | **不移除**。关 = 不再新增；彻底停用走 `leave` / 频道页移除            |
| 8   | reconcile 同步还是后台任务           | **同步**（点完开通刷新「我的跟单」立刻可见，无延迟窗口）。规模变大再改后台任务         |
| 9   | 是否需要「自动跟上的节点」前端标识            | **不需要**。数据层写 `source="auto"`，前端不展示                |
| 10  | 范围                           | 本人名下**所有**带单源分组（tpl_2 / tpl_3），不含 AI 机器人市场（tpl_1） |
| 11  | 触发时机                         | 节点开通（T1）为主，另有分组新增（T2）、主节点切换（T3）、手动对账（T4）          |




### 14.2 待定项（实施前确认）


| #   | 待定                                                       | 影响                                                                    | 建议                                                                                                               |
| --- | -------------------------------------------------------- | --------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| 1   | 要不要给前端加「立即对账」按钮                                          | 用户想立刻补齐历史组合时没有入口                                                      | **建议加**（在「我的带单」页，`GET /api/follow/me` 旁边）。不加也不影响主场景                                                              |
| 2   | 手动对账接口 `POST /api/follow/auto-reconcile` 要不要给普通用户        | 普通用户能自己触发对账                                                           | 建议给（幂等、无副作用），管理员另可对任意用户                                                                                          |
| 3   | reconcile 内部要不要复用 `follow_inheritance.approve_inherited` | 复用能少写代码，但 `approve_inherited` 的语义是「从别的分组继承**已存在**的关系」，与本需求「凭空建立新关系」不符 | **不复用**，新写 `follow_auto_service`，但复用其底层的 `validate_group` / `validate_node` / `write_following` / `_skip_reason` |
| 4   | `auto_follow_own_groups` 列是否还要留                          | 留 = 有运维止血阀；不留 = 更干净（用户完全无法关闭，只能靠移除/停用）                                | **留**。线上出问题时能按用户关掉，不必发版                                                                                          |


---



## 15. 与既有文档的关系

- `docs/superpowers/plans/2026-10-21-follower-inheritance-plan.md` 决策 2
（「绝不引入本来就没跟我的人」）**继续有效** —— 本方案不修改
`adopt_followers_for_group`，而是在其之外新增一条独立的 reconcile 路径（§5.3）。
- `我的带单频道技术方案.md` 的审批状态机**不变** —— 自跟单只是把
`follow_requests.review(approve=True)` 这一步由人工点击改为自动触发。
- `docs/superpowers/specs/2026-11-04-user-registration-review-design.md`
（用户注册审核）**无关** —— 本需求不涉及用户注册与 KYC。

---

## 16. 实施记录（2026-12-04）

### 16.1 实际落点

| 层 | 文件 | 改动 |
|---|---|---|
| 模型 | `backend/app/orm.py` | `users.auto_follow_own_groups`（`default=True`, `server_default="1"`） |
| 迁移 | `backend/app/db.py` | `_migrate_users_auto_follow` + `init_db()` 挂载 |
| 服务 | `backend/app/follow_auto_service.py`（**新**） | `reconcile_for_owner` + `_manual_decision` + `_approve_pending` + `_create_relation` |
| 触发 T1/T3 | `backend/app/node_service.py` | `_update_node` 提交后（节点变可用）、`_set_primary` 之后 |
| 触发 T2 | `backend/app/group_service.py` | `_create_group` / `_update_group` 提交后 |
| 接口 | `backend/app/follow_api.py` | `POST /api/follow/auto-reconcile`、`PATCH /api/follow/auto-follow`（**管理员专用**） |
| 模型(Pydantic) | `backend/app/models.py` | `AutoReconcileRequest` / `AutoReconcileResult` / `AutoFollowToggleRequest` |
| 前端类型 | `frontend/src/api/types.ts` | `AutoReconcileResult` |
| 前端 API | `frontend/src/api/follow.ts` | `autoReconcile()` |
| 测试 | `backend/tests/test_follow_auto.py`（**新**） | 15 个用例 |

### 16.2 实施中发现并修正的 3 个问题

**① `template_ids_from_db` 是协程，必须 await**

设计文档 §5.1 写的是 `follow_service.template_ids_from_db(set(strategies))`，
但它是 `async def`。第一版漏了 `await`，导致模版快照恒为空 ->
带单市场判定被跳过 -> 关系建立到了错误的分组。

最终实现与 `follow_api` 的列表 / 详情保持同一口径：**缓存优先 + 回源补齐缺失**：

```python
tmpl_map = {sid: str(st.get("template_id") or "") for sid, st in strategies.items()}
missing = {sid for sid in strategies if not tmpl_map.get(sid)}
if missing:
    tmpl_map.update(await follow_service.template_ids_from_db(missing))
```

**② 既有测试的基线被「默认开」改变了 —— 25 个用例回归**

自动自跟单默认开着，**T2 在建分组那一刻就会建出自跟单关系**。
而既有跟单 / 继承 / 主节点切换的用例，基线是「带单员名下没有自跟单关系」，
于是它们的断言（如 `followers == []`、待审数量为 2）全部被打乱。

处理方式：**不是**把默认值改回关，而是给这些用例显式关掉自动跟单 ——
新增 `tests/test_helpers.py::disable_auto_follow(client, user_id)`，
在三个共享装置里调用：

- `tests/test_follow_api.py::_setup_leader_and_follower`（手工跟单语义）
- `tests/test_follow_api.py::_setup_ai_leader`（AI 市场隔离语义）
- `tests/test_primary_migration.py::_setup`（主节点切换 / 跟单快照语义）

> 为什么不改默认值：**用户已明确要求「默认打开，不要让用户设置」**。
> 这些用例要关的是「自动跟单这个**功能**」，不是「用户的默认偏好」——
> 两者是不同的东西，测试装置关掉前者是正当的。

**③ 一个策略只能绑一个分组**

测试装置里新建第二个带单源分组时，报「该策略已绑定到其它分组」。
所以每个需要独立策略的分组要各自建策略（`_mk_strategy` 调多次）。

**④ 🔴 SQLite 死锁：reconcile 持有读事务时调用 `review` 写库**

这个 bug **只在特定测试顺序下暴露**（单独跑新用例全绿，跑全量才炸），
日志里的线索是：

```
WARNING follow_auto_service: 自动批准申请失败 request_id=1:
  (sqlite3.OperationalError) database is locked
```

根因：`reconcile_for_owner` 原本在一个 `async with SessionLocal()` 里
**同时**做「读历史申请单」和「写关系 / 自动批准」两件事，而
`follow_requests.review`（自动批准 pending 要走的审批收口处）**自带事务**
—— 它会自己开一个 session 写库。

于是：外层 session 开着读事务（持有 SQLite 的共享锁）→
内层 session 要写（要独占锁）→ **读写两个连接互相等死**。

修复：把 reconcile 拆成**两个阶段**，中间不留开着的 session：

| 阶段 | 做什么 | 事务 |
|---|---|---|
| **5a 只读** | 算出每个 (分组, 节点) 该做什么（新建 / 自动批准 / 跳过），存进 `plan` | 只读，**算完就关** |
| **5b 写入** | 按 `plan` 逐条执行 | pending 的自动批准**逐条**走 `review`（自带事务）；新建关系走一个自己的写事务 |

> 关键：**自动批准必须逐条执行**，不能和新建关系塞进同一个写事务 ——
> `review` 要自己开 session，外层再套一个写事务就又是死锁。

**⑤ 需要 `follow_leader` 能力才能自动跟单**

`follow_requests.review` 内部第一件事就是
`if not permissions.can_be_leader(principal): raise HTTPException(403, "需要带单能力")`。

这意味着：**没有带单能力的用户，自动跟单整个不成立** —— 因为
「带单源分组」本身就是「带单员」的东西。所以 reconcile 的前置校验里
也加了 `can_be_leader` 判断，否则会出现「关系建了但审批走不通」的半吊子状态。

### 16.3 测试结果

```
tests/test_follow_auto.py            15 passed   （新增）
tests/test_follow_api.py              54 passed
tests/test_follow_review.py           14 passed
tests/test_primary_migration.py        9 passed
tests/test_follow_inheritance.py      18 passed
tests/test_follow_pause.py            11 passed
全量（1897 个用例）                     1897 passed
```

> ⚠️ `tests/test_risk_sizing_precise.py` 收集失败（`ModuleNotFoundError: node_client`）——
> 这是**改动前就存在**的问题（该模块依赖仓库外的 `node_client` 包），与本需求无关。

