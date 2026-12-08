"""后台删除节点后，面板自动消失并同步 instances.json。

背景：管理员在后台删掉节点后，节点端已被后端踢下线，但**本机面板**并不知道
—— `instances.json` 里那条记录还在，面板上还显示着实例。用户看着「后台都删了，
面板还挂着」，只能自己去点一次垃圾桶；而点删除有时还会因为后端会话失效而失败，
于是记录留在磁盘上，重启面板实例又「复活」了。

期望行为：面板定期复核（30 秒一次）发现某个实例绑定的 node_id 已被后端删除，
就自动把它从面板和 `instances.json` 里一并清掉。

**关键安全约束**：后端返回**空列表**时不能全删。空列表更可能是 Redis 缓存被清
/ 后端刚重启没预热，而不是「你的节点全被删了」—— 误删会让用户的本机配置全丢。
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import store  # noqa: E402,F401
from test_dashboard_ui_auth import desktop  # noqa: F401,E402  复用桌面 fixture

from models import InstanceConfig  # noqa: E402
from process_manager import ManagedProcess  # noqa: E402


def _node(node_id, login):
    return {"node_id": node_id, "mt5_login": login, "owner_user_id": 7,
            "enabled": True, "approval_status": "approved"}


def _bind(app, tmp_path, name, node_id, login):
    """造一个已绑定到某后台节点的实例，并放进面板。"""
    cfg = InstanceConfig.create(name=name, exe_path=str(tmp_path / f"{name}.exe"), status_port=0)
    cfg.node_id = node_id
    cfg.mt5_login = login
    cfg.owner_user_id = 7
    cfg.approval_status = "approved"
    cfg.enabled = True
    cfg.backend_base = app.session.api.base
    app._inventory[cfg.id] = cfg
    mp = ManagedProcess(cfg)
    mp.runtime.process_alive = False
    mp.stop = MagicMock()
    mp.shutdown_workers = MagicMock()
    app.manager._items[cfg.id] = mp
    return cfg


def _saved_ids(tmp_path):
    data = json.loads((tmp_path / "instances.json").read_text(encoding="utf-8"))
    return {item["id"] for item in data["instances"]}


def _alive(app, cfg):
    """实例是否还在面板的进程表里。

    不能用 `manager.get()` —— 它还受 `_visible_ids` 过滤影响：实例被判定为
    「不可见」时也会返回 None。这里要验的是**真的被摘掉了**。
    """
    return cfg.id in app.manager._items


def test_backend_deleted_node_is_dropped_from_panel_and_inventory(desktop):
    """后台删了节点 → 面板里消失，instances.json 里也删掉。"""
    app, api, tmp_path, _errors = desktop
    api.items = [_node("nd_gone", 111)]
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()

    cfg = _bind(app, tmp_path, "被删节点", "nd_gone", 111)
    assert _alive(app, cfg)

    # 后台把 nd_gone 删了 —— 后端列表里不再有它
    api.items = [_node("nd_other", 222)]
    app.session.review()
    app._apply_review(app.session.generation)

    assert not _alive(app, cfg), "被后台删除的节点应从面板移除"
    assert cfg.id not in app._inventory, "被后台删除的节点应从内存清单移除"
    assert cfg.id not in _saved_ids(tmp_path), "instances.json 里应同步删掉"


def test_surviving_nodes_stay_in_inventory(desktop):
    """只删被后台删除的那条，其余实例与清单原样保留。"""
    app, api, tmp_path, _errors = desktop
    api.items = [_node("nd_alive", 222)]
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()

    gone = _bind(app, tmp_path, "被删节点", "nd_gone", 111)
    alive = _bind(app, tmp_path, "存活节点", "nd_alive", 222)

    api.items = [_node("nd_alive", 222)]
    app.session.review()
    app._apply_review(app.session.generation)

    assert not _alive(app, gone)
    assert _alive(app, alive)
    saved = _saved_ids(tmp_path)
    assert gone.id not in saved
    assert alive.id in saved


def test_empty_backend_list_keeps_instances(desktop):
    """后端返回空列表时**不能**清空本机清单。

    空列表更可能是 Redis 缓存被清 / 后端刚重启没预热，而不是节点全被删了。
    误删会让用户的本机配置（exe_path / cwd / 端口）全丢，不可接受。
    """
    app, api, tmp_path, _errors = desktop
    api.items = [_node("nd_only", 111)]
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()

    cfg = _bind(app, tmp_path, "唯一节点", "nd_only", 111)

    # 后端突然返回空列表（Redis 被清 / 没预热）
    api.items = []
    app.session.review()
    app._apply_review(app.session.generation)

    assert _alive(app, cfg), "空列表不该清空本机清单"
    assert cfg.id in _saved_ids(tmp_path), "空列表不该动 instances.json"


def test_local_only_instance_without_node_id_is_kept(desktop):
    """没绑后台节点的纯本地实例不该被误删。"""
    app, api, tmp_path, _errors = desktop
    api.items = [_node("nd_other", 222)]
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()

    cfg = InstanceConfig.create(name="纯本地", exe_path=str(tmp_path / "local.exe"), status_port=0)
    cfg.backend_base = app.session.api.base
    app._inventory[cfg.id] = cfg
    mp = ManagedProcess(cfg)
    mp.stop = MagicMock()
    mp.shutdown_workers = MagicMock()
    app.manager._items[cfg.id] = mp

    app.session.review()
    app._apply_review(app.session.generation)

    assert _alive(app, cfg), "没绑节点的本地实例不该被删"
    assert cfg.id in _saved_ids(tmp_path)


def test_removed_node_process_is_stopped(desktop):
    """被后台删除的节点：其本地进程也要停掉，不能让它继续跑。"""
    app, api, tmp_path, _errors = desktop
    api.items = [_node("nd_gone", 111)]
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()

    cfg = _bind(app, tmp_path, "被删节点", "nd_gone", 111)
    mp = app.manager._items[cfg.id]

    api.items = [_node("nd_other", 222)]
    app.session.review()
    app._apply_review(app.session.generation)

    assert not _alive(app, cfg)
    mp.stop.assert_called()


def test_login_cleans_instances_deleted_while_panel_was_closed(desktop):
    """面板没开着的期间后台删了节点 → 下次登录也要清掉。

    这是最容易漏的一条：复核只在面板**运行时**做（30 秒一次）。面板关着的
    时候后台删了节点，重启面板时 `_load_permitted_instances` 若不清，磁盘上
    那条记录会被原样读回来 —— 用户看到「后台都删了，节点又回来了」。
    """
    app, api, tmp_path, _errors = desktop
    # 磁盘上已经有这条记录（上次运行留下的）
    from models import InstanceConfig as IC
    stale = IC.create(name="早被删的节点", exe_path=str(tmp_path / "stale.exe"), status_port=0)
    stale.node_id = "nd_stale"
    stale.mt5_login = 111
    stale.owner_user_id = 7
    stale.approval_status = "approved"
    stale.enabled = True
    store.save_instances([stale])

    # 后端已经没有这个节点了
    api.items = [_node("nd_other", 222)]
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()

    assert not _alive(app, stale), "登录时就该清掉后台已删除的实例"
    assert stale.id not in app._inventory
    assert stale.id not in _saved_ids(tmp_path), "instances.json 里不该再有它"
