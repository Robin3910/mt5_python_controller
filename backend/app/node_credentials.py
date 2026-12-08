"""专属节点凭证与审核开通；MySQL 为权威，旧全局凭证兼容由独立记录限定。"""
from __future__ import annotations

import secrets

from fastapi import HTTPException
from sqlalchemy import select

from . import permissions
from .db import SessionLocal
from .orm import DeletedNode, Node, NodeCredential, User
from .security import compare_secret, hash_token


async def is_admin_user(session, user_id: int | None) -> bool:
    from .rbac_service import active_admin_query
    return user_id is not None and await session.scalar(active_admin_query().where(User.id == user_id)) is not None


async def activate_if_ready(session, node: Node) -> None:
    if node.approval_status != "pending" or not node.admin_enable_requested:
        return
    applicant = node.requested_by_user_id
    if applicant is not None and node.owner_user_id == applicant:
        node.approval_status = "approved"
        node.enabled = True


async def credential_row(session, node_id: str, *, create: bool = False, legacy_allowed: bool = True):
    row = await session.get(NodeCredential, node_id)
    if row is None and create:
        node = await session.get(Node, node_id)
        row = NodeCredential(node_id=node_id, generation=1, legacy_allowed=legacy_allowed,
                             owner_user_id=node.owner_user_id if node else None)
        session.add(row)
        await session.flush()
    return row


async def revoke_on_transfer(session, node_id: str, new_owner: int | None) -> None:
    row = await credential_row(session, node_id, create=True)
    row.token_sha256 = None
    row.generation += 1
    row.owner_user_id = new_owner


async def legacy_allowed(node_id: str) -> bool:
    async with SessionLocal() as session:
        row = await session.get(NodeCredential, node_id)
        return row is None or bool(row.legacy_allowed)


async def deleted_login_denied(mt5_login: int, node_id: str | None) -> bool:
    """这个登录号是否被拒绝接入。

    墓碑记的是**被撤销过的那些 node_id**，不是账号黑名单：

      - 已撤销的 node_id 接入 → 拒绝。旧客户端拿着旧令牌不能借「账号还在」复活。
      - 新 node_id 接入 → 放行。重新导入建出来的是新节点，必须能接进来。
      - node_id 未知   → 只有该账号当前一个节点都没有时才拒绝
        （WS 握手查不到节点时会走到这里；账号已重新有节点说明已被认领）。

    早期版本这里还带一个「node 对应的 Node 行不存在就拒绝」的条件。那会把
    **刚建好、尚未入库**的新节点一起拒掉，导致删除后重新导入的客户端永远
    连不上后端 —— 重新导入是换机器 / 重装客户端的常规操作，不能被墓碑卡死。

    撤销名单必须取**全集**（`revoked_node_ids`）：同一账号可以删了又建、又删，
    只记最后一个 node_id 的话，更早的旧节点 ID 会从名单里消失。
    """
    async with SessionLocal() as session:
        row = await session.get(DeletedNode, mt5_login)
        if row is None:
            return False
        if node_id is None:
            return await session.scalar(
                select(Node.node_id).where(Node.mt5_login == mt5_login).limit(1)
            ) is None
        revoked = list(row.revoked_node_ids or [])
        # 存量行可能还没有 revoked_node_ids，退回 node_id 单值判断。
        if row.node_id and row.node_id not in revoked:
            revoked.append(row.node_id)
        return node_id in revoked


async def authenticate_scoped(token: str, mt5_login: int | None) -> dict | None:
    parts = str(token or "").split(".")
    if len(parts) != 3 or parts[0] != "ndv1" or not parts[1] or not parts[2]:
        return None
    async with SessionLocal() as session:
        node = await session.get(Node, parts[1])
        cred = await session.get(NodeCredential, parts[1])
        if (not node or not cred or not cred.token_sha256 or node.mt5_login != mt5_login
                or cred.owner_user_id != node.owner_user_id):
            return None
        if not compare_secret(hash_token(token), cred.token_sha256):
            return None
        from .node_service import node_row_to_dict
        return node_row_to_dict(node)


def new_scoped_token(node_id: str) -> str:
    return f"ndv1.{node_id}.{secrets.token_urlsafe(32)}"


def require_owned(principal, node: Node | None, *, allow_application: bool = False):
    applicant = bool(node and allow_application and node.approval_status == "pending"
                     and node.requested_by_user_id == principal.user_id)
    if node is None or not (permissions.owns(principal, node.owner_user_id) or applicant):
        raise HTTPException(404, "node not found")
    return node


def require_active(node: Node):
    if node.approval_status != "approved" or not node.enabled:
        raise HTTPException(403, "node not approved or disabled")
