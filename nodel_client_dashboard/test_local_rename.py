"""节点卡片重命名：只在本机生效（`display_name`），不改后端节点名。

需求：面板里节点卡片的名称要能改，但只是本机的事 —— 管理后台「节点管理」
里的节点名称保持不变。

实现要点：
  - 独立的 `display_name` 字段，只写本机 `instances.json`；
  - `cfg.name`（后端节点名）不动 —— 改它会被后续的 `apply_node()` 覆盖回去；
  - 清空 `display_name` 就恢复成后端的名字。

跑法：
    python -m pytest test_local_rename.py
"""
from __future__ import annotations

import json
import tkinter as tk

import pytest

import store
from models import InstanceConfig
from process_manager import ProcessManager
from viewmodels import build_list


@pytest.fixture
def root():
    try:
        r = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    r.withdraw()
    yield r
    r.destroy()


# ─────────────────────────────────────────────── 模型

def test_display_name_defaults_to_empty_and_label_falls_back_to_name():
    """没改名时 `label` 就是后端节点名。"""
    cfg = InstanceConfig.create(name="后端节点名", exe_path=r"C:\Mt5\a\node_client.exe")
    assert cfg.display_name == ""
    assert cfg.label == "后端节点名"


def test_display_name_roundtrips_through_dict():
    """改名要能存进 instances.json 再读回来。"""
    cfg = InstanceConfig.create(name="后端节点名", exe_path=r"C:\Mt5\a\node_client.exe")
    cfg.display_name = "我的小号"
    again = InstanceConfig.from_dict(cfg.to_dict())
    assert again.display_name == "我的小号", again.display_name
    assert again.label == "我的小号", again.label


# ─────────────────────────────────────────────── 视图模型

def test_card_title_prefers_local_display_name():
    """卡片标题用本机自定义名。"""
    mgr = ProcessManager()
    cfg = InstanceConfig.create(name="后端节点名", exe_path="/x/node_client.exe", cwd="/x")
    cfg.display_name = "我的小号"
    mgr.add(cfg)
    vm = build_list(mgr, None)[0]
    assert vm.title == "我的小号", vm.title


def test_card_title_falls_back_to_backend_name():
    """清空本机自定义名后回到后端节点名。"""
    mgr = ProcessManager()
    cfg = InstanceConfig.create(name="后端节点名", exe_path="/x/node_client.exe", cwd="/x")
    mgr.add(cfg)
    vm = build_list(mgr, None)[0]
    assert vm.title == "后端节点名", vm.title


# ─────────────────────────────────────────────── 卡片控件

def test_card_has_rename_button(root):
    """卡片头部有铅笔按钮（.node-rename-btn 的 TK 版）。"""
    from node_card import NodeCard
    mgr = ProcessManager()
    cfg = InstanceConfig.create(name="n1", exe_path="/x/n1.exe", cwd="/x")
    mgr.add(cfg)
    vm = build_list(mgr, None)[0]
    card = NodeCard(root, vm)
    assert card._rename_btn.cget("text") == "✎"


def test_rename_button_invokes_callback(root):
    """点铅笔触发 on_rename，并把实例 id 传回去。"""
    from node_card import NodeCard
    mgr = ProcessManager()
    cfg = InstanceConfig.create(name="n1", exe_path="/x/n1.exe", cwd="/x")
    mgr.add(cfg)
    vm = build_list(mgr, None)[0]
    seen: list[str] = []
    card = NodeCard(root, vm, on_rename=seen.append)
    card._handle_rename()
    assert seen == [vm.id]


def test_rename_button_click_does_not_select_card(root):
    """铅笔按钮不该同时触发卡片的单击选中。"""
    from node_card import NodeCard
    mgr = ProcessManager()
    cfg = InstanceConfig.create(name="n1", exe_path="/x/n1.exe", cwd="/x")
    mgr.add(cfg)
    vm = build_list(mgr, None)[0]
    selected: list[str] = []
    card = NodeCard(root, vm, on_select=selected.append)
    card.pack(fill="x")
    root.deiconify()
    root.update()
    card._rename_btn.invoke()
    root.update()
    assert selected == []


# ─────────────────────────────────────────────── 落盘

def test_rename_writes_local_instances_file(tmp_path, monkeypatch):
    """改名只写本机 instances.json，`name`（后端节点名）保持不变。"""
    monkeypatch.setattr(store, "data_dir", lambda: tmp_path)
    cfg = InstanceConfig.create(name="后端节点名", exe_path="/x/node_client.exe", cwd="/x")
    cfg.display_name = "我的小号"
    store.save_instances([cfg], tmp_path / "instances.json")

    saved = json.loads((tmp_path / "instances.json").read_text(encoding="utf-8"))
    entry = saved["instances"][0]
    assert entry["display_name"] == "我的小号", entry
    assert entry["name"] == "后端节点名", entry

    again = store.load_instances(tmp_path / "instances.json")
    assert again[0].display_name == "我的小号"
    assert again[0].name == "后端节点名"
