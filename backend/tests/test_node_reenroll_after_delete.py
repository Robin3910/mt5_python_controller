"""删除后重新导入：墓碑复活语义。

背景：节点被删除后会写一条 `deleted_node` 墓碑（主键 `mt5_login`）。墓碑原本
是「账号级黑名单」，导致同一账号重新导入时：

  - 旧节点 ID 接入被拒（**这是对的**，旧客户端不能靠旧令牌复活）；
  - 新节点 ID 接入也被拒（**这是错的**，重新导入的节点要能接进来）。

本次把墓碑语义收窄为「**被撤销的那个 node_id**」：

  - 旧 node_id → 拒绝；
  - 新 node_id → 放行；
  - 面板重新导入（enroll）时清除该账号的墓碑，复活流程才能走通。
"""
import pathlib
import time

import fakeredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.connections import manager
from app.db import SessionLocal
from app.node_credentials import deleted_login_denied, legacy_allowed
from app.orm import AuditLog, DeletedNode
from app.redis_store import RedisStore
from app.state import state
from tests.test_helpers import auth_headers, drop_test_db, reset_test_db

_DB = pathlib.Path(__file__).resolve().parent / "_test_api.db"
PREFIX = "/api/node-dashboard"


class _OnlineNode:
    async def close(self, **kwargs):
        pass


def make_online(client, node_id):
    """把节点标成在线并塞一份新鲜的空仓快照。

    节点离线时删除会被推迟到待删除队列（202），不会立刻写墓碑 ——
    所以要测「删除 → 复活」，必须先让它在线且账户可读。
    """
    manager.nodes[node_id] = _OnlineNode()
    account = {"positions": [], "orders": [], "books_readable": True, "updated_at": time.time()}
    client.portal.call(state.store.save_account, node_id, account)


@pytest.fixture
def client(monkeypatch):
    reset_test_db(_DB)
    monkeypatch.setattr(RedisStore, "from_url", classmethod(
        lambda cls, url=None: RedisStore(fakeredis.FakeAsyncRedis(decode_responses=True))))
    from app.main import app
    with TestClient(app) as c:
        yield c
    drop_test_db(_DB)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def user(client, admin, name="alice"):
    data = client.post("/api/users", headers=admin,
                       json={"username": name, "password": "pass1234"}).json()
    token = client.post("/api/login", json={"username": name, "password": "pass1234"}).json()["token"]
    return data["id"], {"Authorization": f"Bearer {token}"}


def enrolled(client, h, login):
    response = client.post(f"{PREFIX}/enrollments", headers=h, json={"mt5_login": login})
    assert response.status_code == 201, response.text
    return response.json()


def assign(client, admin, uid, node_id):
    response = client.put(f"/api/users/{uid}/nodes", headers=admin, json={"node_ids": [node_id]})
    assert response.status_code == 200, response.text


def enable(client, admin, node_id):
    response = client.patch(f"/api/nodes/{node_id}", headers=admin, json={"enabled": True})
    assert response.status_code == 200, response.text
    return response.json()


def delete_node(client, admin, node_id):
    make_online(client, node_id)
    preview = client.get(f"/api/nodes/{node_id}/deletion-preview", headers=admin).json()
    response = client.request("DELETE", f"/api/nodes/{node_id}", headers=admin,
                              json={"version": preview["version"]})
    assert response.status_code == 200, response.text


def tombstone_for(client, login):
    """读该账号当前的墓碑（没有则返回 None）。"""
    async def read():
        async with SessionLocal() as session:
            return await session.get(DeletedNode, login)
    return client.portal.call(read)


def denied(client, login, node_id):
    """墓碑判定结果。"""
    return client.portal.call(deleted_login_denied, login, node_id)


def legacy_ok(client, node_id):
    """该节点是否仍允许旧全局令牌接入。"""
    return client.portal.call(legacy_allowed, node_id)


def audit_params_for(client, node_id):
    """读某个节点上最后一条 dashboard_enrollment 的审计参数。"""
    async def read():
        async with SessionLocal() as session:
            rows = (await session.execute(
                select(AuditLog).where(AuditLog.target == node_id))).scalars().all()
        rows = [row for row in rows if row.action == "dashboard_enrollment"]
        return (rows[-1].params_json or {}) if rows else {}
    return client.portal.call(read)


def delete_then_die(client, admin, uid, h, login):
    """走一遍「申请 → 归属 → 开通 → 删除」，返回被删掉的节点。"""
    node = enrolled(client, h, login)
    assign(client, admin, uid, node["node_id"])
    enable(client, admin, node["node_id"])
    delete_node(client, admin, node["node_id"])
    return node


# ---------------------------------------------------------------------------
# 墓碑判定语义
# ---------------------------------------------------------------------------
def test_denied_only_for_the_deleted_node_id(client):
    """墓碑只封它记着的那个 node_id。"""
    admin = auth_headers(client)
    uid, h = user(client, admin)
    node = delete_then_die(client, admin, uid, h, 9101)

    row = tombstone_for(client, 9101)
    assert row is not None, "删除后应有墓碑"
    assert row.node_id == node["node_id"]
    assert denied(client, 9101, node["node_id"]) is True


def test_new_node_id_is_not_blocked_by_old_tombstone(client):
    """新 node_id 不能被旧墓碑连坐 —— 这是重新导入能接进来的前提。"""
    admin = auth_headers(client)
    uid, h = user(client, admin)
    node = delete_then_die(client, admin, uid, h, 9102)

    # 管理端用同一账号重新建节点（走 create_node，墓碑仍在）
    response = client.post("/api/nodes", headers=admin, json={"name": "reborn", "mt5_login": 9102})
    assert response.status_code == 201, response.text
    new_id = response.json()["node_id"]
    assert new_id != node["node_id"]

    assert denied(client, 9102, new_id) is False, "新节点应放行"
    assert denied(client, 9102, node["node_id"]) is True, "旧节点应拒绝"


def test_unknown_node_id_denied_only_when_account_has_no_node(client):
    """node_id 未知时：账号名下还有节点就放行，一个都没有才拒绝。"""
    admin = auth_headers(client)
    uid, h = user(client, admin)
    delete_then_die(client, admin, uid, h, 9103)

    assert denied(client, 9103, None) is True, "账号已无节点应拒绝"

    response = client.post("/api/nodes", headers=admin, json={"name": "reborn", "mt5_login": 9103})
    assert response.status_code == 201, response.text
    assert denied(client, 9103, None) is False, "账号已重新有节点应放行"


# ---------------------------------------------------------------------------
# 面板重新导入（enroll）应复活账号
# ---------------------------------------------------------------------------
def test_enrollment_clears_tombstone_and_revives_account(client):
    """删除后从面板重新导入：墓碑被清除，节点归申请人自己。"""
    admin = auth_headers(client)
    uid, h = user(client, admin)
    node = delete_then_die(client, admin, uid, h, 9104)
    assert tombstone_for(client, 9104) is not None, "删除后应有墓碑"

    revived = enrolled(client, h, 9104)
    assert revived["node_id"] != node["node_id"], "重新导入应建出全新节点"
    assert revived["owner_user_id"] == uid, "新节点应归申请人自己"

    assert tombstone_for(client, 9104) is None, "复活后墓碑应被清除"
    assert denied(client, 9104, revived["node_id"]) is False


def test_revived_node_requires_scoped_token(client):
    """复活后的节点必须用专属令牌 —— 旧全局令牌不能借复活之机重新生效。"""
    admin = auth_headers(client)
    uid, h = user(client, admin)
    delete_then_die(client, admin, uid, h, 9105)

    revived = enrolled(client, h, 9105)

    assert legacy_ok(client, revived["node_id"]) is False


def test_old_scoped_token_cannot_authenticate_after_revival(client):
    """复活后，旧节点 ID 的专属令牌必须彻底失效。

    墓碑被清掉后，墓碑不再记得旧 node_id —— 挡住旧客户端的是**凭证行**：
    删除时 NodeCredential 行一并删掉，`authenticate_scoped` 查不到就直接失败。
    """
    from app.node_credentials import authenticate_scoped, new_scoped_token

    admin = auth_headers(client)
    uid, h = user(client, admin)
    node = delete_then_die(client, admin, uid, h, 9109)

    # 造一个旧节点的专属令牌（模拟删除前签发的那一枚）
    old_token = new_scoped_token(node["node_id"])

    revived = enrolled(client, h, 9109)
    assert revived["node_id"] != node["node_id"]

    # 旧令牌认证失败（Node / NodeCredential 行都已随删除清掉）
    assert client.portal.call(authenticate_scoped, old_token, 9109) is None


def test_revived_enrollment_is_audited(client):
    """复活要留审计痕迹（复用 dashboard_enrollment，用 params.revived 标记）。"""
    admin = auth_headers(client)
    uid, h = user(client, admin)
    delete_then_die(client, admin, uid, h, 9106)

    revived = enrolled(client, h, 9106)

    params = audit_params_for(client, revived["node_id"])
    assert params.get("revived") is True, "复活要在审计参数里标记 revived"


def test_enrollment_without_tombstone_is_not_marked_revived(client):
    """没删过的账号正常导入，不该被标成 revived。"""
    admin = auth_headers(client)
    uid, h = user(client, admin)
    node = enrolled(client, h, 9107)

    params = audit_params_for(client, node["node_id"])
    assert not params.get("revived")


# ---------------------------------------------------------------------------
# 边界：账号被别人占用时仍然拒绝
# ---------------------------------------------------------------------------
def test_all_old_node_ids_stay_denied_after_multiple_deletions(client):
    """同一账号删了又建、又删：更早的旧节点 ID 也必须仍在撤销名单里。

    墓碑每账号只有一行，只记最后一个 node_id 的话，第二次删除会覆盖第一次的
    记录 —— 于是最老的那个旧节点 ID 从名单里消失，旧客户端就能借旧令牌复活。
    """
    admin = auth_headers(client)
    uid, h = user(client, admin)

    first = enrolled(client, h, 9110)
    assign(client, admin, uid, first["node_id"])
    enable(client, admin, first["node_id"])
    delete_node(client, admin, first["node_id"])

    second = client.post("/api/nodes", headers=admin,
                         json={"name": "second", "mt5_login": 9110}).json()
    make_online(client, second["node_id"])
    preview = client.get(f"/api/nodes/{second['node_id']}/deletion-preview", headers=admin).json()
    assert client.request("DELETE", f"/api/nodes/{second['node_id']}", headers=admin,
                           json={"version": preview["version"]}).status_code == 200

    assert denied(client, 9110, first["node_id"]) is True, "最早的旧节点仍应被拒"
    assert denied(client, 9110, second["node_id"]) is True, "最近的旧节点仍应被拒"


def test_enrollment_of_account_owned_by_other_user_is_still_rejected(client):
    """复活能力不能变成「抢别人账号」的后门。"""
    admin = auth_headers(client)
    uid_a, h_a = user(client, admin, "alice")
    _, h_b = user(client, admin, "bob")
    node = enrolled(client, h_a, 9108)
    assign(client, admin, uid_a, node["node_id"])
    enable(client, admin, node["node_id"])

    response = client.post(f"{PREFIX}/enrollments", headers=h_b, json={"mt5_login": 9108})
    assert response.status_code == 409, response.text
