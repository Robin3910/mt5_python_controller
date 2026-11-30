"""导入节点对话框：标签与版本都由程序定，客户不参与。

两条硬规则：
    ① 本机标签 = 目录名 + 交易账号，面板里只读展示，不给客户改；
    ② 客户端版本不让客户选，一律用后端当前发布版本（没有就取清单里最新的）。

数据与进程全隔离，不连接真实后台。
"""
from __future__ import annotations

import pytest

import import_dialog
from import_dialog import pick_latest_version
from models import local_label


# ─────────────────────────────────────────────── 版本自动选择


def test_pick_latest_prefers_current_published() -> None:
    """当前发布版本优先。"""
    items = [
        {"version": "2.0.0"},
        {"version": "1.0.0"},
    ]
    assert pick_latest_version(items, "1.0.0") == "1.0.0"


def test_pick_latest_falls_back_to_first_when_no_current() -> None:
    """后端没发布过任何版本时，用清单里的第一个（最新的那个）。"""
    items = [
        {"version": "2.0.0"},
        {"version": "1.0.0"},
    ]
    assert pick_latest_version(items, "") == "2.0.0"


def test_pick_latest_falls_back_when_current_missing() -> None:
    """current 不在清单里（后端状态不一致）时退回清单第一个。"""
    assert pick_latest_version([{"version": "2.0.0"}], "9.9.9") == "2.0.0"


def test_pick_latest_empty_list() -> None:
    assert pick_latest_version([], "1.0.0") == ""


def test_pick_latest_skips_entries_without_version() -> None:
    """清单里混进没有 version 的条目时不能选它。"""
    items = [{"version": ""}, {"version": "2.0.0"}]
    assert pick_latest_version(items, "") == "2.0.0"


# ─────────────────────────────────────────────── 本机标签


def test_local_label_is_dirname_plus_login() -> None:
    """本机标签 = 目录名-交易账号。"""
    assert local_label(r"C:\Program Files\MetaTrader 5", 8101) == "MetaTrader 5-8101"


def test_local_label_falls_back_when_no_dir() -> None:
    assert local_label("", 42) == "MT5-42"


# ─────────────────────────────────────────────── 界面控件


class _FakeSession:
    """SessionDialog 只用到 check / generation / active 这几样。"""

    generation = 1
    active = True

    def check(self, generation=None):
        return None


@pytest.fixture
def dialog(monkeypatch, tmp_path):
    """起一个真的导入对话框（Tk 不可用时跳过）。"""
    import tkinter as tk

    from process_manager import ProcessManager

    monkeypatch.setattr(import_dialog.ImportNodeDialog, "_detect_versions", lambda self: None)
    try:
        root = tk.Tk()
    except tk.TclError as exc:  # pragma: no cover - 无桌面环境
        pytest.skip(f"当前环境无法创建 Tk 桌面：{exc}")
    root.withdraw()
    # SessionDialog 要从 master 上拿 session/dashboard
    root.session = _FakeSession()
    root.dashboard = root
    dlg = import_dialog.ImportNodeDialog(root, ProcessManager())
    try:
        yield dlg
    finally:
        try:
            dlg.destroy()
            root.destroy()
        except tk.TclError:  # pragma: no cover
            pass


def test_label_field_is_readonly(dialog) -> None:
    """本机标签只读展示，客户不能改。"""
    assert dialog.name_entry.cget("state") == "readonly"


def test_no_version_picker_in_dialog(dialog) -> None:
    """版本不让客户选：面板里不能有版本下拉。"""
    assert not hasattr(dialog, "version_menu")


def test_version_label_shows_picked_version(dialog, monkeypatch) -> None:
    """版本标签展示自动选中的那个版本。"""
    items = [
        {"version": "2.0.0", "size": 1024 * 1024, "is_current": False},
        {"version": "1.0.0", "size": 2048 * 1024, "is_current": True},
    ]
    dialog._versions = items
    dialog.version_var.set(pick_latest_version(items, "1.0.0"))
    dialog._render_version_note()
    assert "v1.0.0" in dialog.version_label.cget("text")
    assert "自动使用最新版" in dialog.version_label.cget("text")
