"""登录页：输入框必须真实可见（曾经被固定高度容器压成 0 高度）。"""
from __future__ import annotations

import tkinter as tk

import pytest

import customtkinter as ctk


class _FakeSession:
    generation = 0
    _local = type("L", (), {"generation": None})()


class _FakeMaster(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.session = _FakeSession()


def _make_root():
    try:
        return _FakeMaster()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")


def test_login_inputs_are_visible_and_sized():
    """账号 / 密码输入框 + 状态提示 + 登录按钮都必须是 mapped 且有真实尺寸。"""
    root = _make_root()
    root.geometry("1200x760")
    root.configure(fg_color="#0b1119")

    from login_view import LoginView
    view = LoginView(root, on_authenticated=lambda: None)
    view.pack(fill="both", expand=True)
    root.deiconify()
    root.update_idletasks()
    root.update()

    for name in ("_account_entry", "_password_entry"):
        entry = getattr(view, name)
        assert entry.winfo_ismapped(), f"{name} 未被布局，输入框不可见"
        assert entry.winfo_width() > 50, f"{name} 宽度异常：{entry.winfo_width()}"
        assert entry.winfo_height() > 20, f"{name} 高度异常：{entry.winfo_height()}"

    assert view.status.winfo_ismapped(), "状态提示不可见"
    assert view.button.winfo_ismapped(), "登录按钮不可见"
    root.destroy()


def test_totp_input_is_hidden_until_2fa_required():
    """谷歌验证码默认不显示。

    没开 2FA 的账号不该被一个用不上的输入框挡住 —— 只有后端回
    `requires_2fa` 之后才展开。
    """
    root = _make_root()
    root.geometry("1200x760")
    root.configure(fg_color="#0b1119")

    from login_view import LoginView
    view = LoginView(root, on_authenticated=lambda: None)
    view.pack(fill="both", expand=True)
    root.deiconify()
    root.update_idletasks()
    root.update()

    assert not view._code_entry.winfo_ismapped(), "谷歌验证码输入框不该默认显示"
    assert not view._totp_frame.winfo_ismapped(), "2FA 输入区不该默认显示"

    # 收到 requires_2fa 后才展开
    view._show_totp(True)
    root.update_idletasks()
    root.update()
    assert view._code_entry.winfo_ismapped(), "2FA 输入框应展开"
    assert view._code_entry.winfo_width() > 50

    # 收起后应清空已填内容
    view.code.set("123456")
    view._show_totp(False)
    root.update_idletasks()
    root.update()
    assert not view._code_entry.winfo_ismapped()
    assert view.code.get() == "", "收起后不应残留验证码"
    root.destroy()


def test_backend_label_exists_but_is_not_shown():
    """后端地址标签必须存在，但不展示在登录页。

    这个控件的创建代码曾在某次重构里被删掉，只剩下 `_login` 里的
    configure 调用 —— 一点登录就 AttributeError。
    """
    root = _make_root()
    root.geometry("1200x760")
    root.configure(fg_color="#0b1119")

    from login_view import LoginView
    view = LoginView(root, on_authenticated=lambda: None)
    view.pack(fill="both", expand=True)
    root.deiconify()
    root.update_idletasks()
    root.update()

    assert view._base_label.winfo_exists()
    # 不在登录页展示后端地址
    assert not view._base_label.winfo_manager(), "后端地址不该显示在登录页"
    root.destroy()


def test_login_frame_height_grows_with_content():
    """外层容器高度必须跟着内容长（不能被锁死成默认值）。"""
    root = _make_root()
    root.geometry("1200x760")
    root.configure(fg_color="#0b1119")

    from login_view import LoginView
    view = LoginView(root, on_authenticated=lambda: None)
    view.pack(fill="both", expand=True)
    root.deiconify()
    root.update_idletasks()
    root.update()

    frame = view.winfo_children()[0]  # 背景纹理已移除，第一个子控件就是 .login-frame
    assert frame.winfo_height() > 400, f"容器高度被锁死：{frame.winfo_height()}"
    root.destroy()
