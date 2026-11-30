"""面板审批、隔离凭证与守护的端到端回归（SQLite + fakeredis）。"""
import pathlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import fakeredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from app.redis_store import RedisStore
from tests.test_helpers import auth_headers, drop_test_db, reset_test_db

_DB = pathlib.Path(__file__).resolve().parent / "_test_api.db"
PREFIX = "/api/node-dashboard"


@pytest.fixture
def client(monkeypatch):
    reset_test_db(_DB)
    monkeypatch.setattr(RedisStore, "from_url", classmethod(
        lambda cls, url=None: RedisStore(fakeredis.FakeAsyncRedis(decode_responses=True))))
    from app.main import app
    with TestClient(app) as c:
        yield c
    drop_test_db(_DB)


def user(client, admin, name="alice"):
    data = client.post("/api/users", headers=admin,
                       json={"username": name, "password": "pass1234"}).json()
    token = client.post("/api/login", json={"username": name, "password": "pass1234"}).json()["token"]
    return data["id"], {"Authorization": f"Bearer {token}"}


def enrolled(client, h, login=8801):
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


def opened(client):
    admin = auth_headers(client)
    uid, h = user(client, admin)
    n = enrolled(client, h)
    assign(client, admin, uid, n["node_id"])
    assert enable(client, admin, n["node_id"])["approval_status"] == "approved"
    return admin, uid, h, n["node_id"]


def test_customer_enrollment_belongs_to_applicant_until_admin_enables(client):
    admin = auth_headers(client)
    uid, h = user(client, admin)
    n = enrolled(client, h)
    nid = n["node_id"]
    assert n["owner_user_id"] == uid and n["requested_by_user_id"] == uid and n["is_primary"] is True
    assert n["approval_status"] == "pending" and n["enabled"] is False and n["legacy_allowed"] is False
    assert enrolled(client, h)["node_id"] == nid
    second = enrolled(client, h, login=8802)
    assert second["owner_user_id"] == uid and second["is_primary"] is False and second["enabled"] is False
    assert client.get(f"{PREFIX}/enrollments", headers=h).json()["items"][0]["node_id"] == nid
    assert client.patch(f"/api/nodes/{nid}", headers=h, json={"enabled": True}).status_code == 403
    assert client.post(f"{PREFIX}/credentials/issue", headers=h, json={"node_id": nid}).status_code == 403
    data = enable(client, admin, nid)
    assert data["enabled"] and data["approval_status"] == "approved" and data["is_primary"] is True
    still = client.get(f"/api/nodes/{second['node_id']}", headers=h).json()
    assert still["approval_status"] == "pending" and still["enabled"] is False


def test_admin_application_can_approve_without_assignment(client):
    admin = auth_headers(client)
    n = enrolled(client, admin)
    assert n["is_primary"] is False
    data = enable(client, admin, n["node_id"])
    assert data["owner_user_id"] == client.get("/api/me", headers=admin).json()["user_id"] and data["enabled"] and data["approval_status"] == "approved"
    assert data["is_primary"] is False


def test_startup_moves_admin_held_pending_nodes_to_applicant(client):
    from app.db import _migrate_pending_node_owners

    admin = auth_headers(client)
    admin_id = client.get("/api/me", headers=admin).json()["user_id"]
    uid, h = user(client, admin)
    bob_id, _ = user(client, admin, "bob")
    first = enrolled(client, h)
    enable(client, admin, first["node_id"])
    pending = enrolled(client, h, login=8802)
    held = enrolled(client, h, login=8803)
    approved = client.post("/api/nodes", headers=admin, json={"mt5_login": 8804}).json()
    sync_engine = create_engine(f"sqlite:///{_DB.as_posix()}")
    with sync_engine.begin() as conn:
        conn.execute(text(
            "UPDATE nodes SET owner_user_id = :admin, is_primary = 0 WHERE node_id = :nid"
        ), {"admin": admin_id, "nid": pending["node_id"]})
        conn.execute(text(
            "UPDATE node_credentials SET owner_user_id = :admin WHERE node_id = :nid"
        ), {"admin": admin_id, "nid": pending["node_id"]})
        conn.execute(text(
            "UPDATE nodes SET owner_user_id = :bob, requested_by_user_id = :alice WHERE node_id = :nid"
        ), {"bob": bob_id, "alice": uid, "nid": held["node_id"]})
        conn.execute(text(
            "UPDATE nodes SET owner_user_id = :admin, requested_by_user_id = :alice WHERE node_id = :nid"
        ), {"admin": admin_id, "alice": uid, "nid": approved["node_id"]})
    with sync_engine.begin() as conn:
        _migrate_pending_node_owners(conn)
        _migrate_pending_node_owners(conn)
    with sync_engine.connect() as conn:
        moved = conn.execute(text(
            "SELECT owner_user_id, is_primary FROM nodes WHERE node_id = :nid"
        ), {"nid": pending["node_id"]}).one()
        cred = conn.execute(text(
            "SELECT owner_user_id FROM node_credentials WHERE node_id = :nid"
        ), {"nid": pending["node_id"]}).one()
        kept = conn.execute(text(
            "SELECT owner_user_id FROM nodes WHERE node_id = :nid"
        ), {"nid": held["node_id"]}).one()
        live = conn.execute(text(
            "SELECT owner_user_id, approval_status FROM nodes WHERE node_id = :nid"
        ), {"nid": approved["node_id"]}).one()
        primary = conn.execute(text(
            "SELECT is_primary FROM nodes WHERE node_id = :nid"
        ), {"nid": first["node_id"]}).one()
        audits = conn.execute(text(
            "SELECT COUNT(*) FROM audit_log WHERE action = 'assign_pending_node_owner'"
        )).scalar()
    sync_engine.dispose()
    assert int(moved.owner_user_id) == uid and int(moved.is_primary) == 0
    assert int(cred.owner_user_id) == uid
    assert int(kept.owner_user_id) == bob_id
    assert int(live.owner_user_id) == admin_id and live.approval_status == "approved"
    assert int(primary.is_primary) == 1
    assert audits == 1


def test_enrollment_name_defaults_to_seq_and_login(client):
    """名字留空时按「序号-mt5_login」生成，与管理端手动建节点同一套规则。

    面板导入只提交账号、不提交名字，节点名完全由服务器生成。
    """
    admin = auth_headers(client)
    n1 = enrolled(client, admin, login=8801)
    assert n1["name"] == "1-8801", n1["name"]
    n2 = enrolled(client, admin, login=8802)
    assert n2["name"] == "2-8802", n2["name"]


def test_enrollment_explicit_name_wins(client):
    """显式给了名字就照用，不走自动命名。"""
    admin = auth_headers(client)
    response = client.post(
        f"{PREFIX}/enrollments", headers=admin, json={"mt5_login": 8811, "name": "我的节点"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["name"] == "我的节点"


def test_node_seq_does_not_reuse_after_delete(client):
    """删过节点后，新节点的序号不能跟已有节点撞号。

    用「节点数 + 1」当序号时，删一个就会让下一个节点拿到已用过的序号，
    出现两个同序号的名字。

    直接删库里的行：走 API 删除会被「节点从未连接」的规则挡下，
    跟序号逻辑无关。
    """
    admin = auth_headers(client)
    n1 = enrolled(client, admin, login=8801)
    assert n1["name"] == "1-8801", n1["name"]

    sync_engine = create_engine(f"sqlite:///{_DB.as_posix()}")
    with sync_engine.begin() as conn:
        conn.execute(text("DELETE FROM nodes WHERE node_id = :node_id"), {"node_id": n1["node_id"]})
    sync_engine.dispose()

    n2 = enrolled(client, admin, login=8802)
    assert n2["name"] == "2-8802", n2["name"]


def test_other_user_cannot_claim_or_view_application(client):
    admin = auth_headers(client)
    _, alice = user(client, admin)
    _, bob = user(client, admin, "bob")
    n = enrolled(client, alice)
    assert client.post(f"{PREFIX}/enrollments", headers=bob, json={"mt5_login": 8801}).status_code == 409
    assert client.get(f"{PREFIX}/enrollments", headers=bob).json()["items"] == []
    assert client.post(f"{PREFIX}/actions", headers=bob, json={
        "request_id": "claim-other-node", "action": "view_log", "node_id": n["node_id"]}).status_code == 404


def test_admin_cannot_silently_reuse_other_users_node(client):
    """管理员也不能借用别人名下的交易账号节点。

    静默复用会让两台机器共用一个节点：互相轮换专属令牌、把对方的节点踢下线。
    管理员的权限是「查看与分配」，不是「冒用别人的交易账号」。
    """
    admin = auth_headers(client)
    alice_id, alice = user(client, admin)
    node = enrolled(client, alice)

    response = client.post(f"{PREFIX}/enrollments", headers=admin, json={"mt5_login": 8801})

    assert response.status_code == 409, response.text
    # 管理员能看到归属用户名，方便判断是不是自己漏建的节点。
    assert "alice" in response.json()["detail"]
    # 节点归属不受影响。
    assert client.get(f"/api/nodes/{node['node_id']}", headers=admin).json()["owner_user_id"] == alice_id


def test_admin_can_reuse_own_node_idempotently(client):
    """管理员名下（含自己名下）的节点仍可幂等复用 —— 换机器重装是正常操作。"""
    admin = auth_headers(client)
    first = enrolled(client, admin)

    again = client.post(f"{PREFIX}/enrollments", headers=admin, json={"mt5_login": 8801})

    assert again.status_code == 201, again.text
    assert again.json()["node_id"] == first["node_id"]


def test_admin_can_reuse_another_admins_node(client):
    """管理员之间可以互相接管节点 —— 本来就有重新分配归属的权限。"""
    admin = auth_headers(client)
    other_admin_id, other_admin = user(client, admin, "root2")
    # 把这个账号提为管理员
    roles = client.get("/api/roles", headers=admin).json()
    admin_role = next(r for r in roles if r["code"] == "admin")
    client.put(f"/api/users/{other_admin_id}/roles", headers=admin,
               json={"role_ids": [admin_role["id"]]})
    node = enrolled(client, other_admin)

    again = client.post(f"{PREFIX}/enrollments", headers=admin, json={"mt5_login": 8801})

    assert again.status_code == 201, again.text
    assert again.json()["node_id"] == node["node_id"]


def test_owner_can_reimport_own_approved_node(client):
    """本人重复导入自己的账号必须幂等 —— 不能被自己的节点挡住。"""
    admin = auth_headers(client)
    uid, h = user(client, admin)
    node = enrolled(client, h)
    assign(client, admin, uid, node["node_id"])
    assert enable(client, admin, node["node_id"])["approval_status"] == "approved"

    again = client.post(f"{PREFIX}/enrollments", headers=h, json={"mt5_login": 8801})

    assert again.status_code == 201, again.text
    assert again.json()["node_id"] == node["node_id"]


def test_occupied_detail_hides_owner_name_from_normal_user(client):
    """普通用户只被告知「已被占用」，不暴露别人的用户名。"""
    admin = auth_headers(client)
    _, alice = user(client, admin)
    _, bob = user(client, admin, "bob")
    enrolled(client, alice)

    response = client.post(f"{PREFIX}/enrollments", headers=bob, json={"mt5_login": 8801})

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "alice" not in detail
    assert "contact administrator" in detail


def test_scoped_credential_issue_verify_rotate_and_ws_isolation(client):
    admin, _, h, nid = opened(client)
    issue = client.post(f"{PREFIX}/credentials/issue", headers=h, json={"node_id": nid})
    assert issue.status_code == 200, issue.text
    secret = issue.json()
    assert secret["token"].startswith(f"ndv1.{nid}.")
    assert client.post(f"{PREFIX}/credentials/issue", headers=h, json={"node_id": nid}).status_code == 409
    assert client.post(f"{PREFIX}/credentials/verify", headers=h,
                       json={"node_id": nid, "token": secret["token"]}).json()["valid"]
    global_token = client.get("/api/config/node-token", headers=admin).json()["token"]
    for token, login in [(global_token, 8801), (secret["token"], 8802)]:
        with client.websocket_connect("/ws/node") as ws:
            ws.send_json({"type": "auth", "data": {"token": token, "mt5_login": login}})
            assert ws.receive_json()["data"]["reason"] == "invalid_token"
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": secret["token"], "mt5_login": 8801}})
        assert ws.receive_json()["type"] == "auth_ok"
    assert client.post(f"{PREFIX}/credentials/rotate", headers=h, json={
        "node_id": nid, "expected_generation": secret["generation"] - 1}).status_code == 409
    rotate = client.post(f"{PREFIX}/credentials/rotate", headers=h, json={
        "node_id": nid, "expected_generation": secret["generation"]})
    assert rotate.status_code == 200, rotate.text
    assert rotate.json()["generation"] == secret["generation"] + 1
    assert client.post(f"{PREFIX}/credentials/verify", headers=h,
                       json={"node_id": nid, "token": secret["token"]}).json()["valid"] is False


def test_daemon_token_cannot_login_and_survives_password_change(client):
    admin, uid, h, nid = opened(client)
    grant = client.post(f"{PREFIX}/daemon-grants", headers=h, json={"node_id": nid}).json()
    grant_body = {"grant_token": grant["grant_token"]}
    assert client.post(f"{PREFIX}/daemon-grants/check", json=grant_body).status_code == 200
    assert client.get("/api/me", headers={"Authorization": f"Bearer {grant['grant_token']}"}).status_code == 401
    assert client.post(f"{PREFIX}/daemon-grants/check", json={"grant_token": h["Authorization"].split()[1]}).status_code == 401
    client.post(f"/api/users/{uid}/reset-password", headers=admin, json={"new_password": "newpass99"})
    assert client.get("/api/me", headers=h).status_code == 401
    assert client.post(f"{PREFIX}/daemon-grants/check", json=grant_body).status_code == 200
    client.patch(f"/api/users/{uid}", headers=admin, json={"is_active": False})
    assert client.post(f"{PREFIX}/daemon-grants/check", json=grant_body).status_code == 403


def test_transfer_revokes_grant_and_scoped_secret(client):
    admin, _, h, nid = opened(client)
    secret = client.post(f"{PREFIX}/credentials/issue", headers=h, json={"node_id": nid}).json()
    grant = client.post(f"{PREFIX}/daemon-grants", headers=h, json={"node_id": nid}).json()
    bob_id, bob = user(client, admin, "bob")
    assign(client, admin, bob_id, nid)
    assert client.post(f"{PREFIX}/daemon-grants/check", json={"grant_token": grant["grant_token"]}).status_code == 403
    assert client.post(f"{PREFIX}/credentials/verify", headers=bob,
                       json={"node_id": nid, "token": secret["token"]}).json()["valid"] is False
    assert client.post(f"{PREFIX}/actions", headers=h, json={
        "request_id": "previous-owner-start", "action": "start", "node_id": nid}).status_code == 404
    assert client.get(f"{PREFIX}/enrollments", headers=h).json()["items"] == []
    assert client.post(f"{PREFIX}/enrollments", headers=h, json={"mt5_login": 8801}).status_code == 409
    assert client.post(f"{PREFIX}/enrollments", headers=bob, json={"mt5_login": 8801}).json()["node_id"] == nid
    for action in ["stop", "edit_env", "remove_instance", "view_log"]:
        assert client.post(f"{PREFIX}/actions", headers=h, json={
            "request_id": f"former-owner-{action}", "action": action, "node_id": nid}).status_code == 404


def test_action_intent_result_idempotent_redacted_and_actor_bound(client):
    admin, _, h, nid = opened(client)
    payload = {"request_id": "once-start-8801", "action": "start", "node_id": nid,
               "params": {"token": "top-secret", "password": "secret", "raw_config": {"NODE_TOKEN": "secret"}, "version": "1.0"}}
    a = client.post(f"{PREFIX}/actions", headers=h, json=payload)
    assert a.status_code == 200, a.text
    op = a.json()["operation_id"]
    assert client.post(f"{PREFIX}/actions", headers=h, json=payload).json()["operation_id"] == op
    assert client.post(f"{PREFIX}/actions", headers=h, json={**payload, "action": "stop"}).status_code == 409
    result = {"result": "ok", "params": {"token": "top-secret", "error": "exception secret"}}
    _, bob = user(client, admin, "bob")
    assert client.post(f"{PREFIX}/actions/{op}/result", headers=bob, json=result).status_code == 404
    assert client.post(f"{PREFIX}/actions/{op}/result", headers=h, json=result).status_code == 200
    assert client.post(f"{PREFIX}/actions/{op}/result", headers=admin, json=result).status_code == 200
    assert client.post(f"{PREFIX}/actions/{op}/result", headers=h, json=result).status_code == 200
    rows = client.get("/api/audits", headers=h, params={"category": "all", "page_size": 100}).json()["items"]
    row = next(x for x in rows if x["id"] == op)
    assert row["result"] == "ok" and "top-secret" not in str(row) and "raw_config" not in str(row)


def test_admin_can_audit_unbound_local_inventory_without_granting_control(client):
    admin = auth_headers(client)
    _, h = user(client, admin)
    payload = {"request_id": "read-unbound-instance", "action": "view_status", "instance_id": "legacy-local"}
    response = client.post(f"{PREFIX}/actions", headers=admin, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["node_id"] is None and response.json()["mt5_login"] is None
    operation_id = response.json()["operation_id"]
    assert client.post(f"{PREFIX}/actions", headers=admin, json=payload).json()["operation_id"] == operation_id
    assert client.post(f"{PREFIX}/actions", headers=h, json=payload).status_code == 422
    assert client.post(f"{PREFIX}/actions", headers=admin, json={**payload, "action": "start"}).status_code == 422
    for action in ("update_client", "rollback_client", "replace_client"):
        local = {"request_id": f"local-{action}", "action": action, "instance_id": "legacy-local", "params": {"version": "1.1.0-20261006092656"}}
        updated = client.post(f"{PREFIX}/actions", headers=admin, json=local)
        assert updated.status_code == 200, updated.text
        assert updated.json()["node_id"] is None
        assert client.post(f"{PREFIX}/actions", headers=h, json=local).status_code == 422
    assert client.post(f"{PREFIX}/actions", headers=admin, json={**payload, "node_id": "unknown-node"}).status_code == 404
    rows = client.get("/api/audits", headers=admin, params={"category": "all", "page_size": 100}).json()["items"]
    row = next(item for item in rows if item["id"] == operation_id)
    assert row["action"] == "dashboard_view_status" and row["target"] == "legacy-local" and row["result"] == "pending"


def test_pending_prepare_allowed_but_start_and_guard_denied(client):
    admin = auth_headers(client)
    _, h = user(client, admin)
    nid = enrolled(client, h)["node_id"]
    for action in ["edit_config", "import_node", "update"]:
        assert client.post(f"{PREFIX}/actions", headers=h, json={
            "request_id": f"prepare-{action}", "action": action, "node_id": nid}).status_code == 200
    for action in ["start", "restart", "daemon_on"]:
        assert client.post(f"{PREFIX}/actions", headers=h, json={
            "request_id": f"deny-{action}", "action": action, "node_id": nid}).status_code == 403
    assert client.post(f"{PREFIX}/daemon-grants", headers=h, json={"node_id": nid}).status_code in (403, 404)


def test_daemon_events_have_strict_idempotent_audit(client):
    _, _, h, nid = opened(client)
    grant = client.post(f"{PREFIX}/daemon-grants", headers=h, json={"node_id": nid}).json()["grant_token"]
    body = {"grant_token": grant, "request_id": "auto-restart-8801", "phase": "intent"}
    a = client.post(f"{PREFIX}/daemon-grants/events", json=body)
    assert a.status_code == 200, a.text
    assert client.post(f"{PREFIX}/daemon-grants/events", json=body).json()["operation_id"] == a.json()["operation_id"]
    assert client.post(f"{PREFIX}/daemon-grants/events", json={**body, "phase": "result", "result": "ok"}).status_code == 200


def test_jwt_can_download_but_cannot_get_global_token(client):
    admin = auth_headers(client)
    _, h = user(client, admin)
    assert client.get("/api/client-versions/available", headers=h).status_code == 200
    assert client.get("/api/client-versions/current", headers=h).status_code == 204
    assert client.get("/api/config/node-token", headers=h).status_code == 403
    assert client.get("/api/client-versions/available").status_code == 401


def test_concurrent_first_issue_and_intent_are_atomic(client):
    _, _, h, nid = opened(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: client.post(f"{PREFIX}/credentials/issue", headers=h,
                                                        json={"node_id": nid}), range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    payload = {"request_id": "parallel-start-8801", "action": "start", "node_id": nid}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: client.post(f"{PREFIX}/actions", headers=h, json=payload), range(2)))
    assert all(r.status_code == 200 for r in responses), [r.text for r in responses]
    assert responses[0].json()["operation_id"] == responses[1].json()["operation_id"]


def test_concurrent_assignment_and_enable_open_node(client):
    admin = auth_headers(client)
    uid, h = user(client, admin)
    nid = enrolled(client, h)["node_id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(assign, client, admin, uid, nid), pool.submit(enable, client, admin, nid)]
        for job in jobs:
            job.result()
    node = client.get(f"/api/nodes/{nid}", headers=h).json()
    assert node["enabled"] and node["approval_status"] == "approved"


def test_first_issue_racing_transfer_cannot_damage_new_owner_credential(client):
    admin, _, h, nid = opened(client)
    bob_id, bob = user(client, admin, "bob")
    with ThreadPoolExecutor(max_workers=2) as pool:
        issue_job = pool.submit(client.post, f"{PREFIX}/credentials/issue", headers=h, json={"node_id": nid})
        transfer_job = pool.submit(assign, client, admin, bob_id, nid)
        issue = issue_job.result()
        transfer_job.result()
    assert issue.status_code in (200, 404), issue.text
    node = client.get(f"/api/nodes/{nid}", headers=bob).json()
    assert node["owner_user_id"] == bob_id and not node["has_credential"]
    bob_issue = client.post(f"{PREFIX}/credentials/issue", headers=bob, json={"node_id": nid})
    assert bob_issue.status_code == 200, bob_issue.text
    assert client.post(f"{PREFIX}/credentials/verify", headers=bob,
                       json={"node_id": nid, "token": bob_issue.json()["token"]}).json()["valid"]
    if issue.status_code == 200:
        assert client.post(f"{PREFIX}/credentials/verify", headers=bob,
                           json={"node_id": nid, "token": issue.json()["token"]}).json()["valid"] is False


def test_rotate_and_transfer_preserve_existing_ws(client):
    admin, _, h, nid = opened(client)
    secret = client.post(f"{PREFIX}/credentials/issue", headers=h, json={"node_id": nid}).json()
    bob_id, _ = user(client, admin, "bob")
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": secret["token"], "mt5_login": 8801}})
        assert ws.receive_json()["type"] == "auth_ok"
        assert client.post(f"{PREFIX}/credentials/rotate", headers=h, json={
            "node_id": nid, "expected_generation": secret["generation"]}).status_code == 200
        assign(client, admin, bob_id, nid)
        ws.send_json({"type": "heartbeat", "data": {}})
        assert ws.receive_json()["type"] in {"pong", "ping"}


def test_strict_intent_failure_returns_503_without_success(client, monkeypatch):
    _, _, h, nid = opened(client)
    from app import dashboard_audit
    from sqlalchemy.exc import OperationalError
    async def fail(*args, **kwargs):
        raise OperationalError("audit", {}, Exception("unavailable"))
    monkeypatch.setattr(dashboard_audit, "begin_operation", fail)
    r = client.post(f"{PREFIX}/actions", headers=h, json={
        "request_id": "strict-failure-8801", "action": "start", "node_id": nid})
    assert r.status_code == 503


def test_approval_and_assignment_roll_back_when_audit_fails(client, monkeypatch):
    admin = auth_headers(client)
    uid, h = user(client, admin)
    n = enrolled(client, h)
    nid = n["node_id"]
    from app import dashboard_audit
    from sqlalchemy.exc import OperationalError
    async def fail(*args, **kwargs):
        raise OperationalError("audit", {}, Exception("unavailable"))
    original = dashboard_audit.begin_operation
    monkeypatch.setattr(dashboard_audit, "begin_operation", fail)
    assert client.patch(f"/api/nodes/{nid}", headers=admin, json={"enabled": True}).status_code == 503
    data = client.get(f"/api/nodes/{nid}", headers=admin).json()
    assert data["owner_user_id"] == uid and not data["admin_enable_requested"] and not data["enabled"]
    monkeypatch.setattr(dashboard_audit, "begin_operation", original)
    assert enable(client, admin, nid)["approval_status"] == "approved"
    pending = enrolled(client, admin, login=8802)
    monkeypatch.setattr(dashboard_audit, "begin_operation", fail)
    assert client.put(f"/api/users/{uid}/nodes", headers=admin, json={"node_ids": [pending["node_id"]]}).status_code == 503
    data = client.get(f"/api/nodes/{pending['node_id']}", headers=admin).json()
    admin_id = client.get("/api/me", headers=admin).json()["user_id"]
    assert data["owner_user_id"] == admin_id and data["approval_status"] == "pending" and not data["enabled"]


def test_daemon_history_replay_after_transfer_keeps_original_actor(client):
    admin, _, h, nid = opened(client)
    grant = client.post(f"{PREFIX}/daemon-grants", headers=h, json={"node_id": nid}).json()
    bob_id, bob = user(client, admin, "bob")
    assign(client, admin, bob_id, nid)
    body = {"grant_operation_id": grant["grant_operation_id"], "request_id": "offline-restart-8801", "phase": "intent"}
    assert client.post(f"{PREFIX}/daemon-events/replay", headers=bob, json=body).status_code == 404
    intent = client.post(f"{PREFIX}/daemon-events/replay", headers=h, json=body)
    assert intent.status_code == 200, intent.text
    op = intent.json()["operation_id"]
    assert client.post(f"{PREFIX}/daemon-events/replay", headers=h, json=body).json()["operation_id"] == op
    assert client.post(f"{PREFIX}/daemon-events/replay", headers=admin, json={**body, "phase": "result", "result": "ok"}).status_code == 200
    rows = client.get("/api/audits", headers=admin, params={"category": "all", "page_size": 100}).json()["items"]
    assert next(row for row in rows if row["id"] == op)["operator"] == "alice"


def test_legacy_global_credential_is_unchanged_until_explicit_issue(client):
    admin = auth_headers(client)
    uid, h = user(client, admin)
    n = client.post("/api/nodes", headers=admin, json={"mt5_login": 9901}).json()
    nid = n["node_id"]
    assign(client, admin, uid, nid)
    # 模拟升级前已分配、但尚无独立凭证记录的存量节点。
    sync_engine = create_engine(f"sqlite:///{_DB.as_posix()}")
    with sync_engine.begin() as conn:
        conn.execute(text("DELETE FROM node_credentials WHERE node_id = :node_id"), {"node_id": nid})
    sync_engine.dispose()
    grant = client.post(f"{PREFIX}/daemon-grants", headers=h, json={"node_id": nid})
    assert grant.status_code == 200, grant.text
    assert client.post(f"{PREFIX}/daemon-grants/check", json={"grant_token": grant.json()["grant_token"]}).status_code == 200
    data = client.get(f"/api/nodes/{nid}", headers=h).json()
    assert data["legacy_allowed"] and not data["has_credential"]
    assert client.post(f"{PREFIX}/enrollments", headers=h, json={"mt5_login": 9901}).json()["node_id"] == nid
    global_token = client.get("/api/config/node-token", headers=admin).json()["token"]
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": global_token, "mt5_login": 9901}})
        assert ws.receive_json()["type"] == "auth_ok"
    issue = client.post(f"{PREFIX}/credentials/issue", headers=h, json={"node_id": nid})
    assert issue.status_code == 200
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({"type": "auth", "data": {"token": global_token, "mt5_login": 9901}})
        assert ws.receive_json()["data"]["reason"] == "invalid_token"


def test_migration_keeps_legacy_rows_and_is_idempotent(tmp_path):
    from app.db import _migrate_dashboard_columns
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE nodes (node_id VARCHAR(32) PRIMARY KEY, enabled BOOLEAN)"))
        conn.execute(text("INSERT INTO nodes VALUES ('legacy', 0)"))
        conn.execute(text("CREATE TABLE audit_log (id INTEGER PRIMARY KEY)"))
        _migrate_dashboard_columns(conn)
        _migrate_dashboard_columns(conn)
        row = conn.execute(text("SELECT enabled, approval_status FROM nodes")).one()
        assert row == (0, "approved")
        assert "token_hash" not in {c["name"] for c in inspect(conn).get_columns("nodes")}
    engine.dispose()


def test_credentials_migration_backfills_snapshot_and_copies_iteration_table(tmp_path):
    from app.db import _migrate_node_credentials
    engine = create_engine(f"sqlite:///{tmp_path / 'credentials.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE nodes (node_id VARCHAR(32) PRIMARY KEY, owner_user_id INTEGER)"))
        conn.execute(text("INSERT INTO nodes VALUES ('plural', 7), ('singular', 4)"))
        definition = "(node_id VARCHAR(32) PRIMARY KEY, token_sha256 VARCHAR(64), generation INTEGER, legacy_allowed BOOLEAN)"
        conn.execute(text(f"CREATE TABLE node_credentials {definition}"))
        conn.execute(text(f"CREATE TABLE node_credential {definition}"))
        conn.execute(text("INSERT INTO node_credentials VALUES ('plural', NULL, 3, 1)"))
        conn.execute(text("INSERT INTO node_credential VALUES ('singular', NULL, 2, 0)"))
        _migrate_node_credentials(conn)
        _migrate_node_credentials(conn)
        assert conn.execute(text("SELECT node_id, owner_user_id FROM node_credentials ORDER BY node_id")).all() == [
            ("plural", 7), ("singular", 4)]
        assert conn.execute(text("SELECT count(*) FROM node_credential")).scalar_one() == 1
        conn.execute(text("UPDATE nodes SET owner_user_id=99 WHERE node_id='plural'"))
        _migrate_node_credentials(conn)
        assert conn.execute(text("SELECT owner_user_id FROM node_credentials WHERE node_id='plural'")).scalar_one() == 7
    engine.dispose()


def test_delete_enrolled_node_removes_it_from_the_list(client):
    admin, _, _, node_id = opened(client)
    from tests.test_ai_channel_deletion import online
    online(client, node_id)
    preview = client.get(f"/api/nodes/{node_id}/deletion-preview", headers=admin).json()
    response = client.request("DELETE", f"/api/nodes/{node_id}", headers=admin, json={"version": preview["version"]})
    assert response.status_code == 200, response.text
    listed = [item["node_id"] for item in client.get("/api/nodes", headers=admin).json()]
    assert node_id not in listed


def test_delete_purges_cache_when_ledger_row_is_gone(client):
    """账本行丢失后缓存仍在时，删除要把列表里的节点清掉。"""
    admin = auth_headers(client)
    created = client.post("/api/nodes", headers=admin, json={"name": "probe", "mt5_login": 90000001})
    assert created.status_code == 201, created.text
    node_id = created.json()["node_id"]
    with sqlite3.connect(_DB) as conn:
        conn.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))
        conn.commit()
    assert any(item["node_id"] == node_id for item in client.get("/api/nodes", headers=admin).json())
    from tests.test_ai_channel_deletion import online
    online(client, node_id)
    preview = client.get(f"/api/nodes/{node_id}/deletion-preview", headers=admin).json()
    response = client.request("DELETE", f"/api/nodes/{node_id}", headers=admin, json={"version": preview["version"]})
    assert response.status_code == 200, response.text
    assert all(item["node_id"] != node_id for item in client.get("/api/nodes", headers=admin).json())


def test_admin_can_remove_unbound_local_instance(client):
    """未绑定后端节点的本机实例，管理员也能移除（纯本机动作，不该被 node_id 挡下）。

    回归：本机面板的「垃圾桶」走 remove_instance。以前绑定一丢（后端节点缓存被清、
    实例是历史遗留）就变成 422，点起来像是「没反应」。
    """
    admin = auth_headers(client)
    _, h = user(client, admin)
    payload = {"request_id": "remove-unbound-instance", "action": "remove_instance",
               "instance_id": "legacy-local", "params": {"instance_id": "legacy-local"}}
    response = client.post(f"{PREFIX}/actions", headers=admin, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["node_id"] is None
    # 普通用户对本机实例没有这个权限，仍然是 422。
    assert client.post(f"{PREFIX}/actions", headers=h, json=payload).status_code == 422
    # 启动权不能顺带被打开。
    assert client.post(f"{PREFIX}/actions", headers=admin, json={
        "request_id": "start-unbound-instance", "action": "start", "instance_id": "legacy-local",
    }).status_code == 422


def test_node_list_survives_wiped_redis_cache(client, monkeypatch):
    """Redis 缓存被清空时，节点列表仍要能从库里恢复。

    Redis 只是缓存，权威数据在 MySQL。容器重建 / 数据卷被清都会让缓存短暂为空，
    这时如果只读缓存，节点列表整个消失，本机面板就再也认不出节点，
    「移除节点」这类动作也会因为缺 node_id 被后端 422 挡下。
    """
    from app.state import state

    admin = auth_headers(client)
    created = client.post("/api/nodes", headers=admin, json={"name": "probe", "mt5_login": 90000002})
    assert created.status_code == 201, created.text
    node_id = created.json()["node_id"]
    assert any(item["node_id"] == node_id for item in client.get("/api/nodes", headers=admin).json())

    # 模拟缓存被清：换成一个空的 store（等价于 Redis 数据卷被清）。
    empty = RedisStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    monkeypatch.setattr(state, "store", empty)
    listed = client.get("/api/nodes", headers=admin).json()
    assert any(item["node_id"] == node_id for item in listed)

