"""节点主页的任务平仓只下发用户确认过的本任务持仓。"""
from unittest.mock import AsyncMock

from sqlalchemy import select

from app import deal_store, follow_channel_store
from app.connections import manager
from app.db import SessionLocal
from app.orm import AuditLog
from app.state import state
from tests.test_ai_follow_api import _login, _mk_node, client
from tests.test_deals_api import mk_deal
from tests.test_follow_pause_dispatch import capture_sender


def test_task_close_checks_snapshot_and_submits_only_confirmed_tickets(client, monkeypatch):
    admin = _login(client, "admin")
    node = _mk_node(client, admin, "任务平仓测试", 980051)
    url = f"/api/nodes/{node}/follow-channels/close"
    body = {"market": "follow", "mode": "task", "dispatch_id": 21, "tickets": [101, 102]}
    sent = []
    monkeypatch.setitem(manager.nodes, node, object())
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    monkeypatch.setattr(follow_channel_store, "load_follow_channels", AsyncMock(return_value={
        "magics": [
            {"market": "follow", "dispatch_id": 21, "magic": 201, "active": True},
            {"market": "follow", "dispatch_id": 22, "magic": 202, "active": True},
        ],
    }))
    client.portal.call(state.store.save_account, node, {
        "positions": [{"magic": 201, "ticket": ticket} for ticket in (101, 102, 103)]
                     + [{"magic": 202, "ticket": 104}],
        "orders": [{"magic": 201, "ticket": 105}],
    })
    for other in (104, 105, 999):
        assert client.post(url, headers=admin, json={**body, "tickets": [101, other]}).status_code == 409
    for invalid in ({"mode": "all"}, {"tickets": []}, {"dispatch_id": None}, {"market": "ai"}):
        assert client.post(url, headers=admin, json={**body, **invalid}).status_code == 400
    assert not sent

    result = client.post(url, headers=admin, json=body)
    assert result.status_code == 200, result.text
    assert result.json()["closed"] == 2
    assert [(nid, msg["cmd"], msg["close_target"], msg["close_ticket"]) for nid, msg in sent] == [
        (node, "close", "ticket", 101), (node, "close", "ticket", 102),
    ]

    async def check_audit():
        async with SessionLocal() as session:
            audit = (await session.scalars(select(AuditLog).where(
                AuditLog.action == "close_follow_channel", AuditLog.target == node,
            ))).one()
            assert audit.params_json == body
            assert audit.after_json["ticket_sent"] == 2
    client.portal.call(check_audit)


def test_manual_channel_only_closes_confirmed_manual_tickets(client, monkeypatch):
    admin = _login(client, "admin")
    node = _mk_node(client, admin, "手工单测试", 980052)
    url = f"/api/nodes/{node}/follow-channels"
    sent = []
    monkeypatch.setitem(manager.nodes, node, object())
    monkeypatch.setattr(manager, "send_to_node", capture_sender(sent))
    client.portal.call(state.store.save_account, node, {
        "positions": [{"ticket": 11, "magic": 0, "profit": 1}, {"ticket": 12, "magic": 0, "profit": -1},
                      {"ticket": 13, "magic": 99, "profit": 2}, {"ticket": 14, "profit": 3},
                      {"ticket": 15, "magic": 0, "profit": 4}],
        "orders": [{"ticket": 16, "magic": 0}],
    })

    def close(mode, **kwargs):
        return client.post(url + "/close", headers=admin, json={"market": "manual", "mode": mode, **kwargs})

    for ticket in (13, 14, 16):
        assert close("ticket", ticket=ticket).status_code == 400
    assert close("all", tickets=[11, 13]).status_code == 409
    assert close("profit", tickets=[12]).status_code == 409
    assert close("task", tickets=[11], dispatch_id=1).status_code == 400
    assert not sent
    assert close("ticket", ticket=12).json()["closed"] == 1
    assert close("profit", tickets=[11]).json()["closed"] == 1
    assert close("all", tickets=[11, 12]).json()["closed"] == 2
    assert [msg["close_ticket"] for _, msg in sent] == [12, 11, 11, 12]

    client.portal.call(deal_store.save_deals, node, [
        mk_deal(1, entry_type="IN", position_id=20, magic=0),
        mk_deal(2, position_id=20, magic=20240615, profit=7),
        mk_deal(3, position_id=20, magic=0, profit=-2),
        mk_deal(4, entry_type="IN", position_id=21, magic=99),
        mk_deal(5, position_id=21, magic=0, profit=9),
        mk_deal(6, position_id=22, magic=0, profit=3),
    ])
    data = client.get(url, headers=admin).json()
    assert data["magics"] == []
    assert {r["position_id"]: r["profit"] for r in data["manual_history"]} == {20: 5, 22: 3}
