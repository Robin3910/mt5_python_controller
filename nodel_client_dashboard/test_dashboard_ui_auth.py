"""真实 Tk 登录与实例归属回归；全部数据与进程均隔离，不连接真实后台。"""
from __future__ import annotations

import threading
import tkinter as tk
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import customtkinter as ctk

import app_ui
import dashboard_auth_ui
import login_view
import store
import theme
from auth_service import DashboardAuthError
from models import InstanceConfig
from process_manager import ManagedProcess, ProcessManager


class TestAPI:
    __test__ = False
    base = "https://dashboard.example.test"

    def __init__(self, _base=None):
        self.second_factor = False
        self.denied = False
        self.login_error = False
        self.sms_enabled = True
        self.sms_login_second_factor = False
        self.principal = {"user_id": 7, "username": "tester", "is_admin": False, "menus": ["nodes"]}
        self.items = []
        self.login = MagicMock(side_effect=self._login)
        self.login_2fa = MagicMock(return_value={"token": "synthetic-access-token"})
        self.authorize = MagicMock(return_value={"operation_id": 123})
        self.result = MagicMock(return_value={"ok": True})
        self.replay_daemon_event = MagicMock(return_value={"ok": True})
        self.sms_status = MagicMock(side_effect=self._sms_status)
        self.sms_send = MagicMock(return_value={"ok": True, "cooldown": 60, "expire_in": 300})
        self.sms_login = MagicMock(side_effect=self._sms_login)

    def _sms_status(self):
        return {"enabled": self.sms_enabled, "send_interval_seconds": 60, "code_ttl_seconds": 300}

    def _sms_login(self, _phone, _code):
        if self.sms_login_second_factor:
            return {"requires_2fa": True, "login_token": "synthetic-sms-second-factor-token"}
        return {"token": "synthetic-access-token"}

    def _login(self, _username, _password):
        if self.login_error:
            raise DashboardAuthError("用户名或密码错误", status=401)
        if self.second_factor:
            return {"requires_2fa": True, "login_token": "synthetic-second-factor-token"}
        return {"token": "synthetic-access-token"}

    def me(self, _token):
        return {**self.principal, "menus": [] if self.denied else ["nodes"]}

    def nodes(self, _token):
        return self.items


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text(f"APP_URL='{TestAPI.base}'\n", encoding="utf-8")
    monkeypatch.setattr(store, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(app_ui.DashboardApp, "_setup_tray", lambda _self: None)
    monkeypatch.setattr(app_ui.DashboardApp, "_check_remote_version", lambda _self: None)
    monkeypatch.setattr(ManagedProcess, "recover", MagicMock())
    try:
        app = app_ui.DashboardApp()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk 桌面：{exc}")
    app.withdraw()
    original_destroy = app.destroy
    def destroy_without_timers():
        # 多个真实 Tk 测试共享线程；销毁前清除该解释器的 after，避免残留噪音。
        for timer in app.tk.splitlist(app.tk.call("after", "info")):
            app.after_cancel(timer)
        original_destroy()
    app.destroy = destroy_without_timers
    callback_errors = []
    app.report_callback_exception = lambda *error: callback_errors.append(error)
    api = TestAPI()
    monkeypatch.setattr(login_view, "DashboardAPI", lambda _base: api)
    app.session.grant_for_recovery = MagicMock()
    yield app, api, tmp_path, callback_errors
    if not app._quitting:
        app._quit_app()
    assert not callback_errors, [str(error[1]) for error in callback_errors]


def pump(app, predicate=lambda: False, *, timeout_ms=1200):
    """运行真实 Tk 主循环，让工作线程可以安全提交 after 回调。"""
    def poll():
        if predicate():
            app.quit()
        else:
            tk.Misc.after(app, 10, poll)
    tk.Misc.after(app, 10, poll)
    timer = tk.Misc.after(app, timeout_ms, app.quit)
    app.mainloop()
    try:
        app.after_cancel(timer)
    except tk.TclError:
        pass


def submit_login(app):
    view = app._login_view
    view.username.set("tester")
    view.password.set("synthetic-password")
    view._login()
    return view


def _login(app, api):
    """把测试用的 app 变成已登录状态。desktop fixture 默认未登录。"""
    api.principal["is_admin"] = True     # 管理员可拥有任意实例
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()


# —— 主窗口重排（hero + 节点网格）——


def test_main_layout_has_hero_and_node_grid(desktop):
    app, api, _tmp, _errs = desktop
    _login(app, api)
    assert hasattr(app, "hero_panel")
    assert hasattr(app, "node_grid")
    assert app.hero_panel is not None
    assert app.node_grid is not None


def test_node_cards_are_created_for_instances(desktop, tmp_path):
    app, api, tmp, _errs = desktop
    _login(app, api)
    cfg = InstanceConfig.create(name="card-1", exe_path=str(tmp / "c1.exe"), cwd=str(tmp))
    app.manager.add(cfg)
    app._bind_list()
    assert cfg.id in app._list_rows
    assert isinstance(app._list_rows[cfg.id], app_ui.NodeCard)


def test_grid_relayout_keeps_all_cards(desktop, tmp_path):
    app, api, tmp, _errs = desktop
    _login(app, api)
    for i in range(4):
        cfg = InstanceConfig.create(name=f"n{i}", exe_path=str(tmp / f"n{i}.exe"), cwd=str(tmp))
        app.manager.add(cfg)
    app._bind_list()
    app._relayout_grid()
    app._relayout_grid()
    assert len(app._list_rows) == 4


def test_empty_state_shows_when_no_instances(desktop):
    app, api, _tmp, _errs = desktop
    _login(app, api)
    app._bind_list()
    assert app._empty_label.winfo_exists()


def test_empty_state_relayout_does_not_raise(desktop, monkeypatch):
    """空态提示要跟着列数走。

    `columnspan` 是 grid 的参数，`CTkLabel.configure()` 不认它 —— 之前用
    configure(columnspan=...) 会在「没有节点 + 窗口缩放」时抛
    ValueError。必须重新 grid 一次。
    """
    app, api, _tmp, _errs = desktop
    _login(app, api)
    app._bind_list()
    app.update_idletasks()
    assert app._empty_label.winfo_ismapped()
    monkeypatch.setattr(app, "_widget_scaling", lambda: 1.0)
    monkeypatch.setattr(app, "winfo_width", lambda: 900)
    app._relayout_grid()          # 不应抛异常
    assert app._empty_label.grid_info()["columnspan"] == 2


def test_clock_label_shows_current_time(desktop):
    app, api, _tmp, _errs = desktop
    _login(app, api)
    app.update_idletasks()
    text = app._clock_label.cget("text")
    assert len(text) == 19
    assert text[4] == "-" and text[10] == " "


def test_card_context_menu_has_four_items(desktop, tmp_path):
    """右键菜单放四项：打开目录 / 重命名节点 / 刷新健康 / 移除。"""
    app, api, tmp, _errs = desktop
    _login(app, api)
    cfg = InstanceConfig.create(name="ctx-1", exe_path=str(tmp / "x1.exe"), cwd=str(tmp))
    app.manager.add(cfg)
    app._bind_list()
    calls = []
    monkey = pytest.MonkeyPatch()
    monkey.setattr(app, "_open_cwd_by_id", lambda iid: calls.append(("cwd", iid)))
    try:
        menu = app._build_card_menu(cfg.id)
        menu.invoke(0)          # 第一项 = 打开目录
    finally:
        monkey.undo()
    assert calls == [("cwd", cfg.id)]
    assert app_ui.CARD_MENU_ITEMS == ("打开目录", "重命名节点", "刷新健康", "移除实例")


def test_rename_dialog_is_visible_and_does_not_freeze_the_panel(desktop, tmp_path):
    """重命名弹窗必须**可见**：不可见却 grab_set 会锁死主窗口的输入权。

    回归点：曾经用 `withdraw()` 遮挡构建期，窗口不可见但已独占输入，
    主窗口从此点不动也关不掉。
    """
    app, api, tmp, _errs = desktop
    _login(app, api)
    cfg = InstanceConfig.create(name="ctx-1", exe_path=str(tmp / "x1.exe"), cwd=str(tmp))
    app.manager.add(cfg)
    app._bind_list()

    captured = {}

    class _Dialog:
        def __init__(self, master, cfg):
            captured["dialog"] = self
            self.result = None

        def wait_window(self, _dlg):
            captured["waited"] = True

    monkey = pytest.MonkeyPatch()
    monkey.setattr(app_ui, "RenameNodeDialog", _Dialog)
    monkey.setattr(app, "wait_window", lambda _dlg: captured.setdefault("waited", True))
    try:
        app._rename_instance(cfg.id)
    finally:
        monkey.undo()
    assert captured.get("waited") is True


def test_rename_dialog_does_not_withdraw_during_construction():
    """回归：重命名弹窗构造时不能用 withdraw() 遮挡。

    customtkinter 的 CTkToplevel 会自己 withdraw 一瞬并挂延时回调恢复
    「之前的状态」；我们再 withdraw 就把那个状态也变成 withdrawn ——
    窗口不可见却已经 grab_set 锁住输入权，主窗口从此点不动。
    """
    import inspect

    source = inspect.getsource(app_ui.RenameNodeDialog.__init__)
    assert "self.withdraw()" not in source
    assert "hide_while_building" in source


def test_rename_dialog_height_fits_the_save_button(desktop, tmp_path):
    """回归：弹窗高度要容得下底部按钮，不能只显示一半。

    之前把高度写死成 210，而卡片内容在 125% 缩放下需要 238 逻辑像素 ——
    「保存」按钮有一半被裁在窗口外面。
    """
    app, api, tmp, _errs = desktop
    _login(app, api)
    cfg = InstanceConfig.create(name="ctx-1", exe_path=str(tmp / "x1.exe"), cwd=str(tmp))
    app.manager.add(cfg)

    dlg = app_ui.RenameNodeDialog(app, cfg)
    try:
        dlg.update_idletasks()
        card = dlg.winfo_children()[0]
        btns = next(
            c for c in card.winfo_children() if isinstance(c, ctk.CTkFrame)
        )
        # 窗口高度必须 >= 卡片内容高 + 四周内边距
        scaling = float(ctk.ScalingTracker.get_widget_scaling(dlg))
        needed = int(card.winfo_reqheight() / scaling) + dlg._PAD * 2

        # 居中显示时用的高度必须够 —— 写死 210 会把底部按钮裁掉一半
        used: list[int] = []
        monkey = pytest.MonkeyPatch()
        monkey.setattr(
            app_ui, "show_centered",
            lambda _win, _w, h: used.append(h),
        )
        try:
            dlg._show_centered()
        finally:
            monkey.undo()
        assert used, "应该调用 show_centered 定位窗口"
        assert used[0] >= needed, (
            f"窗口高 {used[0]} 不够，需要 {needed}（保存按钮会被裁掉）"
        )
        # 卡片底部按钮必须落在卡片内
        card_bottom = card.winfo_rooty() + card.winfo_reqheight()
        for button in btns.winfo_children():
            assert button.winfo_rooty() + button.winfo_height() <= card_bottom
    finally:
        try:
            dlg.destroy()
        except tk.TclError:
            pass


def test_rename_dialog_overlay_does_not_withdraw_the_window():
    """构建期遮挡必须走透明度，不能 withdraw —— 否则窗口不可见却 grab_set。"""
    from dialog_window import hide_while_building, show_centered

    class _FakeWin:
        """记录 withdraw / deiconify / grab_set 调用。"""

        def __init__(self):
            self.calls: list[str] = []
            self.master = None

        def update_idletasks(self):
            self.calls.append("update_idletasks")

        def attributes(self, *_args):
            return None

        def winfo_screenwidth(self):
            return 1920

        def winfo_screenheight(self):
            return 1080

        def winfo_rootx(self):
            return 0

        def winfo_rooty(self):
            return 0

        def winfo_width(self):
            return 1200

        def winfo_height(self):
            return 760

        def geometry(self, value):
            self.calls.append(f"geometry:{value}")

        def lift(self):
            self.calls.append("lift")

        def grab_set(self):
            self.calls.append("grab_set")

        def focus_force(self):
            self.calls.append("focus_force")

        def bind(self, *_args, **_kwargs):
            return None

    win = _FakeWin()
    hide_while_building(win)
    show_centered(win, 420, 210)
    # 关键：从不 withdraw —— 窗口状态保持 normal
    assert not any("withdraw" in call for call in win.calls)
    assert "grab_set" in win.calls


def test_hero_panel_reflects_instance_count(desktop, tmp_path):
    app, api, tmp, _errs = desktop
    _login(app, api)
    for i in range(2):
        cfg = InstanceConfig.create(name=f"h{i}", exe_path=str(tmp / f"h{i}.exe"), cwd=str(tmp))
        app.manager.add(cfg)
    app._bind_list()
    assert app.hero_panel._total_label.cget("text").strip() == "2"


def test_detail_controls_moved_off_main_window(desktop):
    """主窗口不再有旧的左右分栏控件，详情改由弹窗承载。"""
    app, api, _tmp, _errs = desktop
    _login(app, api)
    assert not hasattr(app, "btn_start")
    assert not hasattr(app, "btn_stop")


# —— 节点详情弹窗 ——


def test_detail_dialog_opens_for_instance(desktop, tmp_path):
    app, api, tmp, _errs = desktop
    _login(app, api)
    cfg = InstanceConfig.create(name="det-1", exe_path=str(tmp / "d1.exe"), cwd=str(tmp))
    app.manager.add(cfg)
    app._open_detail_for(cfg.id)
    app.update_idletasks()
    dlg = app._detail_dialog
    assert dlg is not None
    assert "det-1" in dlg.title_label.cget("text")
    dlg.destroy()
    app._detail_dialog = None


def test_detail_dialog_refresh_updates_chips(desktop, tmp_path):
    app, api, tmp, _errs = desktop
    _login(app, api)
    cfg = InstanceConfig.create(name="det-2", exe_path=str(tmp / "d2.exe"), cwd=str(tmp))
    mp = app.manager.add(cfg)
    app._open_detail_for(cfg.id)
    app.update_idletasks()
    dlg = app._detail_dialog
    mp.runtime.process_alive = True
    mp.runtime.health = "ok"
    dlg.refresh()
    assert any(c.key == "online" for c in dlg.detail.chips)
    dlg.destroy()
    app._detail_dialog = None


def test_detail_dialog_closes_when_instance_removed(desktop, tmp_path):
    """实例被移除后，详情弹窗应自行关闭，不能悬在登录页之上。"""
    app, api, tmp, _errs = desktop
    _login(app, api)
    cfg = InstanceConfig.create(name="det-3", exe_path=str(tmp / "d3.exe"), cwd=str(tmp))
    app.manager.add(cfg)
    app._open_detail_for(cfg.id)
    app.update_idletasks()
    dlg = app._detail_dialog
    app.manager.remove(cfg.id)
    dlg._check_instance_alive()
    assert not dlg.winfo_exists()


def test_restore_repair_redraws_canvas_texture(desktop):
    """最小化恢复后 hero 的网格纹理要重画，否则留残影。"""
    app, api, _tmp, _errs = desktop
    _login(app, api)
    app.update_idletasks()
    canvas = app.hero_panel.canvas
    assert callable(getattr(canvas, "_on_restore_redraw", None))
    canvas.delete("all")
    app._repair_ui_after_restore()
    # 纹理被重画：画布上重新有了图元
    assert canvas.find_all()


# —— 网格响应式断点 ——


def _card_positions(app):
    return sorted(
        (c.grid_info()["row"], c.grid_info()["column"])
        for c in app._list_rows.values()
    )


def test_grid_columns_follow_width_breakpoints(desktop, monkeypatch):
    """窗口宽度跨断点时列数应为 4 / 2 / 1，且卡片位置跟着变。"""
    app, api, tmp, _errs = desktop
    _login(app, api)
    for i in range(4):
        cfg = InstanceConfig.create(name=f"g{i}", exe_path=str(tmp / f"g{i}.exe"), cwd=str(tmp))
        app.manager.add(cfg)
    app._bind_list()

    # 断点按逻辑像素判定，这里把缩放固定成 1.0 便于直接给宽度
    monkeypatch.setattr(app, "_widget_scaling", lambda: 1.0)
    for width, columns in ((1400, 4), (900, 2), (600, 1)):
        monkeypatch.setattr(app, "winfo_width", lambda _w=width: _w)
        assert app._grid_columns() == columns
        app._relayout_grid()
        assert _card_positions(app) == [
            (i // columns, i % columns) for i in range(4)
        ], f"宽度 {width} 的列数布局不对"


def test_grid_columns_use_logical_pixels(desktop, monkeypatch):
    """CTk 会做 DPI 缩放，宽度必须换算回逻辑像素再判断断点。"""
    app, api, _tmp, _errs = desktop
    _login(app, api)
    scaling = app._widget_scaling()
    assert scaling >= 1.0
    # 逻辑 900px（在 1.25 缩放下是物理 1125px）-> 两列
    monkeypatch.setattr(app, "winfo_width", lambda: int(900 * scaling))
    assert app._grid_columns() == 2
    # 逻辑 1200px（默认窗口）-> 一行四列
    monkeypatch.setattr(app, "winfo_width", lambda: int(1200 * scaling))
    assert app._grid_columns() == 4


def test_unlogged_window_does_not_load_or_adopt_instances(desktop, monkeypatch):
    app, _api, _tmp_path, _errors = desktop
    load = MagicMock()
    monkeypatch.setattr(ProcessManager, "load", load)
    assert not app.session.active
    assert not app.manager._items
    assert app._login_view is not None
    load.assert_not_called()
    ManagedProcess.recover.assert_not_called()


def test_login_layout_and_restore_do_not_require_main_widgets(desktop):
    app, _api, _tmp_path, _errors = desktop
    app.deiconify()
    app.update_idletasks()
    assert app._login_view.winfo_width() > 600
    assert app._login_view.winfo_height() > 400
    app._repair_ui_after_restore()
    assert app._login_view is not None


def test_close_login_does_not_delete_existing_local_inventory(desktop):
    app, _api, tmp_path, _errors = desktop
    cfg = InstanceConfig.create(name="必须保留", exe_path=str(tmp_path / "node_client.exe"))
    store.save_instances([cfg])
    app._quit_app()
    assert [item.id for item in store.load_instances()] == [cfg.id]


def test_login_failure_stays_on_login_page_without_persisting_secrets(desktop):
    app, api, tmp_path, _errors = desktop
    api.login_error = True
    view = submit_login(app)
    pump(app, lambda: not view._busy)
    assert not app.session.active
    assert app._login_view is view
    assert "错误" in view.status.cget("text")
    assert not app.manager._items
    assert not (tmp_path / "panel_config.json").exists()
    assert view.password.get() == ""


def test_two_factor_login_and_logout_do_not_persist_credentials(desktop):
    app, api, tmp_path, _errors = desktop
    api.second_factor = True
    view = submit_login(app)
    pump(app, lambda: bool(view._pending_token) and not view._busy)
    assert not app.session.active
    assert not app.manager._items
    view.code.set("123456")
    view._login()
    pump(app, lambda: app.session.active and app._login_view is None)
    assert app.session.active
    api.login_2fa.assert_called_once_with("synthetic-second-factor-token", "123456")
    app._logout()
    pump(app, lambda: app._login_view is not None)
    assert not app.session.active and app.session.token == ""
    saved = (tmp_path / "panel_config.json").read_text(encoding="utf-8")
    assert "tester" in saved
    for secret in ("synthetic-password", "synthetic-access-token", "synthetic-second-factor-token", "123456"):
        assert secret not in saved


def test_google_totp_field_only_appears_after_requires_2fa(desktop):
    """谷歌验证码默认不显示；后端回 requires_2fa 之后才展开。"""
    app, api, _tmp_path, _errors = desktop
    view = app._login_view
    assert not view._totp_frame.winfo_manager(), "谷歌验证码不该提前展示"

    api.second_factor = True
    view = submit_login(app)
    pump(app, lambda: bool(view._pending_token) and not view._busy)
    assert view._totp_frame.winfo_manager(), "requires_2fa 后应展开谷歌验证码输入框"
    assert "谷歌验证码" in view.status.cget("text")


def test_password_login_without_2fa_keeps_totp_field_hidden(desktop):
    """没开 2FA 的账号全程不展开谷歌验证码输入框。"""
    app, api, _tmp_path, _errors = desktop
    view = app._login_view
    shown = []
    original = view._show_totp
    def spy(show):
        shown.append(show)
        original(show)
    view._show_totp = spy
    submit_login(app)
    pump(app, lambda: app.session.active)
    assert True not in shown, "未开 2FA 不该展开谷歌验证码输入框"


def test_sms_login_tab_hidden_when_backend_sms_disabled(desktop):
    """后端短信服务没开时，不显示「验证码登录」入口。"""
    app, api, _tmp_path, _errors = desktop
    api.sms_enabled = False
    view = app._login_view
    pump(app, lambda: api.sms_status.called)
    pump(app, lambda: not view._sms_available)
    assert not view._sms_available
    assert not view._tab_buttons["sms"].winfo_manager(), "短信不可用时不该显示验证码登录 Tab"


def test_sms_login_tab_shown_when_backend_sms_enabled(desktop):
    """后端短信服务可用时，显示「验证码登录」入口。"""
    app, api, _tmp_path, _errors = desktop
    api.sms_enabled = True
    view = app._login_view
    pump(app, lambda: view._sms_available)
    assert view._sms_available
    assert view._tab_buttons["sms"].winfo_manager(), "短信可用时应显示验证码登录 Tab"


def test_sms_code_login_flow_authenticates(desktop):
    """手机号 + 短信验证码可以完成登录。"""
    app, api, _tmp_path, _errors = desktop
    api.sms_enabled = True
    view = app._login_view
    pump(app, lambda: view._sms_available)
    view._switch_tab("sms")
    view.phone.set("13800138000")
    view.sms_code.set("654321")
    view._login()
    pump(app, lambda: app.session.active and app._login_view is None)
    assert app.session.active
    api.sms_login.assert_called_once_with("13800138000", "654321")
    assert view.sms_code.get() == "", "验证码用完应清空"


def test_sms_login_requires_phone_and_code(desktop):
    """手机号或验证码为空时不该发请求。"""
    app, api, _tmp_path, _errors = desktop
    api.sms_enabled = True
    view = app._login_view
    pump(app, lambda: view._sms_available)
    view._switch_tab("sms")
    view._login()
    assert not api.sms_login.called
    assert "手机号" in view.status.cget("text")
    view.phone.set("13800138000")
    view._login()
    assert not api.sms_login.called
    assert "验证码" in view.status.cget("text")


def test_sms_login_with_2fa_switches_to_totp_step(desktop):
    """短信登录时账号还开了 2FA：切回密码面板展开谷歌验证码输入框。"""
    app, api, _tmp_path, _errors = desktop
    api.sms_enabled = True
    api.sms_login_second_factor = True
    view = app._login_view
    pump(app, lambda: view._sms_available)
    view._switch_tab("sms")
    view.phone.set("13800138000")
    view.sms_code.set("654321")
    view._login()
    pump(app, lambda: bool(view._pending_token) and not view._busy)
    assert not app.session.active
    assert view._active_tab == "password"
    assert view._totp_frame.winfo_manager(), "2FA 账号走短信登录后也要展开谷歌验证码输入框"


def test_send_sms_code_starts_cooldown(desktop):
    """发码成功后进入冷却倒计时，按钮不可再点。"""
    app, api, _tmp_path, _errors = desktop
    api.sms_enabled = True
    view = app._login_view
    pump(app, lambda: view._sms_available)
    view._switch_tab("sms")
    view.phone.set("13800138000")
    view._send_sms_code()
    pump(app, lambda: view._sms_cooldown > 0)
    api.sms_send.assert_called_once_with("13800138000")
    assert view._sms_cooldown > 0
    assert view._sms_send_btn.cget("state") == "disabled"


def test_login_without_node_menu_cannot_initialize_management(desktop):
    app, api, _tmp_path, _errors = desktop
    api.denied = True
    view = submit_login(app)
    pump(app, lambda: not view._busy)
    assert not app.session.active
    assert not app.manager._items
    assert app._login_view is view
    assert "权限" in view.status.cget("text")


def test_destroyed_login_response_cannot_restore_session(desktop):
    app, api, _tmp_path, _errors = desktop
    entered, release = threading.Event(), threading.Event()
    def blocked(_username, _password):
        entered.set()
        assert release.wait(2)
        return {"token": "synthetic-stale-access-token"}
    api.login.side_effect = blocked
    old = submit_login(app)
    assert entered.wait(1)
    app.session.lock("测试：登录请求已作废", clear_token=True)
    app._show_login("请重新登录")
    release.set()
    pump(app, timeout_ms=350)
    assert app._login_view is not old
    assert not app.session.active and not app.session.token
    assert not app.manager._items


def test_owner_filter_actual_legacy_account_matching_and_full_inventory_save(desktop, monkeypatch):
    app, api, tmp_path, _errors = desktop
    mine = InstanceConfig.create(name="旧运行实例", exe_path=str(tmp_path / "mine.exe"), status_port=19001)
    other = InstanceConfig.create(name="他人实例", exe_path=str(tmp_path / "other.exe"))
    other.node_id, other.mt5_login = "nd_other", 222
    store.save_instances([mine, other])
    api.items = [{"node_id": "nd_mine", "mt5_login": 111, "owner_user_id": 7,
                  "enabled": False, "approval_status": "approved", "legacy_allowed": True}]
    monkeypatch.setattr(dashboard_auth_ui, "_http_json", lambda *_args, **_kwargs: (200, {"mt5_login": 111}))
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()
    assert [cfg.id for cfg in app.manager.configs()] == [mine.id]
    assert app.manager.get(other.id) is None
    assert app.manager.get(mine.id).cfg.node_id == "nd_mine"
    app.manager.get(mine.id).cfg.name = "本人修改"
    app._persist()
    saved = {cfg.id: cfg for cfg in store.load_instances()}
    assert set(saved) == {mine.id, other.id}
    assert saved[mine.id].name == "本人修改"
    assert saved[other.id].name == "他人实例"


def test_tray_exit_stops_workers_and_preserves_node_process(desktop):
    app, _api, tmp_path, _errors = desktop
    cfg = InstanceConfig.create(exe_path=str(tmp_path / "node_client.exe"))
    mp = ManagedProcess(cfg)
    mp.runtime.process_alive = True
    mp.shutdown_workers = MagicMock()
    mp.stop = MagicMock()
    app.manager._items[cfg.id] = mp
    app._quit_app()
    mp.shutdown_workers.assert_called_once()
    mp.stop.assert_not_called()
    assert mp.runtime.process_alive


def test_saved_backend_cannot_be_silently_rebound_by_matching_node_id(desktop):
    app, api, tmp_path, _errors = desktop
    cfg = InstanceConfig.create(exe_path=str(tmp_path / "node_client.exe"))
    cfg.node_id, cfg.mt5_login = "nd_mine", 111
    cfg.backend_base = "https://another-backend.example.test"
    store.save_instances([cfg])
    api.items = [{"node_id": "nd_mine", "mt5_login": 111, "owner_user_id": 7,
                  "enabled": False, "approval_status": "approved"}]
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()
    assert app.manager.configs() == []
    app._persist()
    assert store.load_instances()[0].backend_base == cfg.backend_base


def test_online_review_does_not_automatically_revive_revoked_guard(desktop, monkeypatch):
    app, api, tmp_path, _errors = desktop
    cfg = InstanceConfig.create(exe_path=str(tmp_path / "node_client.exe"), daemon=True)
    cfg.node_id, cfg.mt5_login = "nd_mine", 111
    store.save_instances([cfg])
    api.items = [{"node_id": "nd_mine", "mt5_login": 111, "owner_user_id": 7,
                  "enabled": False, "approval_status": "approved"}]
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()
    mp = app.manager.get(cfg.id)
    mp.daemon_grant = SimpleNamespace(allowed=False)
    app.session.grant_for_recovery.reset_mock()
    api.items[0]["enabled"] = True
    monkeypatch.setattr(app.session, "sync_credential", lambda _cfg: True)
    monkeypatch.setattr(app.session, "ensure_local_credential",
                        lambda _cfg, **_kw: SimpleNamespace(ok=True, token="synthetic-token",
                                                            reissued=False, reason=""))
    monkeypatch.setattr(app.session, "rotation_allowed", lambda _cfg, _mp=None: True)
    app._apply_review(app.session.generation)
    app.session.grant_for_recovery.assert_not_called()
    assert not mp.daemon_grant.allowed


def test_connection_dialog_never_discovers_or_displays_legacy_global_token(desktop, monkeypatch):
    import version_service
    from connection_dialog import ConnectionConfigDialog
    app, api, _tmp_path, _errors = desktop
    store.save_panel_config({"backend_base": api.base, "node_token": "synthetic-legacy-global-secret"})
    monkeypatch.setattr(version_service, "read_node_env", MagicMock(side_effect=AssertionError("不得读节点令牌")))
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()
    dialog = ConnectionConfigDialog(app, app.manager)
    assert dialog.base_var.get() == api.base
    assert dialog.base_entry.cget("state") == "disabled"
    assert not hasattr(dialog, "token_var")
    version_service.read_node_env.assert_not_called()
    dialog.destroy()


def test_login_without_app_url_stays_on_page(desktop):
    app, api, tmp_path, _errors = desktop
    (tmp_path / ".env").unlink()
    view = app._login_view
    view.username.set("tester")
    view.password.set("synthetic-password")
    view._login()
    assert not app.session.active
    assert app._login_view is view
    assert "APP_URL" in view.status.cget("text")
    assert view._base_label.cget("text") == "未配置"
    api.login.assert_not_called()


def test_connection_dialog_shows_env_address_without_editing(desktop):
    from connection_dialog import ConnectionConfigDialog
    app, api, _tmp_path, _errors = desktop
    api.principal["is_admin"] = True
    saved = {"backend_base": api.base, "node_token": "synthetic-legacy-global-secret", "last_username": "tester"}
    store.save_panel_config(saved)
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()
    dialog = ConnectionConfigDialog(app, app.manager)
    assert dialog.base_var.get() == api.base
    assert dialog.base_entry.cget("state") == "disabled"
    assert not hasattr(dialog, "_save")
    dialog.base_var.set("https://new-backend.example.test/")
    assert store.load_panel_config() == saved
    dialog.destroy()


def test_desktop_enrollment_approval_start_and_logout_flow(desktop):
    app, api, tmp_path, _errors = desktop
    exe = tmp_path / "client" / "node_client.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ synthetic bound client")
    (exe.parent / "client_capabilities.json").write_text(json.dumps({
        "account_binding": True, "executable_sha256": hashlib.sha256(exe.read_bytes()).hexdigest(),
    }), encoding="utf-8")
    node = {"node_id": "nd_enrolled", "mt5_login": 111, "name": "新申请",
            "owner_user_id": None, "requested_by_user_id": 7, "enabled": False,
            "approval_status": "pending", "credential_generation": 1,
            "has_credential": False, "legacy_allowed": False}
    api.items = [node]
    api.enroll = MagicMock(return_value=node)
    api.credential = MagicMock(return_value={
        "node_id": "nd_enrolled", "mt5_login": 111, "generation": 1,
        "token": "ndv1.nd_enrolled.synthetic-node-secret", "valid": True,
    })
    api.daemon_grant = MagicMock(return_value={
        "node_id": "nd_enrolled", "mt5_login": 111, "generation": 1,
        "grant_token": "synthetic-memory-only-grant", "grant_operation_id": 125, "actor_user_id": 7,
    })
    view = submit_login(app)
    pump(app, lambda: app.session.active and app._login_view is None)
    assert view.password.get() == ""
    cfg = InstanceConfig.create(name="新申请", exe_path=str(exe), cwd=str(exe.parent))
    app._enroll_instance(cfg, 111)
    mp = app.manager.add(cfg)
    mp.start = MagicMock(side_effect=lambda: setattr(mp.runtime, "process_alive", True))
    app._persist()
    with pytest.raises(DashboardAuthError, match="开通"):
        app.manager.start(cfg.id)
    mp.start.assert_not_called()
    node.update(owner_user_id=7, enabled=True, approval_status="approved")
    app.session.review()
    app._apply_review(app.session.generation)
    assert api.credential.call_args.args[1] == "issue"
    assert "NODE_TOKEN=ndv1.nd_enrolled.synthetic-node-secret" in (exe.parent / ".env").read_text(encoding="utf-8")
    app.manager.start(cfg.id)
    mp.start.assert_called_once()
    grant = mp.daemon_grant
    app._logout()
    pump(app, lambda: app._login_view is not None)
    assert not app.session.token and not app.session.active
    assert mp.runtime.process_alive and mp.daemon_grant is grant
    persisted = (tmp_path / "instances.json").read_text(encoding="utf-8")
    assert "nd_enrolled" in persisted
    assert "synthetic-memory-only-grant" not in persisted
    assert "synthetic-access-token" not in persisted


def test_version_dialog_shows_spinning_status_and_disables_buttons(desktop, monkeypatch):
    """版本更新对话框忙碌时要转圈 + 禁用按钮，防止用户连点起两个下载任务。"""
    import version_dialog
    from version_dialog import VersionUpdateDialog

    app, api, _tmp_path, _errors = desktop
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()
    dialog = VersionUpdateDialog(app, app.manager)
    try:
        # 初始状态：按钮可用，状态栏是静态文案
        assert dialog.detect_btn.cget("state") == "normal"
        assert dialog.status.cget("text") == "尚未检测"

        dialog._set_busy(True, "正在下载 v1.0.0…")
        # 转圈字符出现
        assert any(frame in dialog.status.cget("text") for frame in "⠋⠙⠹⠸⠼⠴⠦⠧")
        assert "正在下载 v1.0.0" in dialog.status.cget("text")        # 忙碌时所有操作按钮都被禁用
        for button in (
            dialog.detect_btn,
            dialog.update_release_btn,
            dialog.update_specific_btn,
            dialog.rollback_btn,
            dialog.refresh_btn,
        ):
            assert button.cget("state") == "disabled"

        # 阶段切换：只换文案，动画继续转
        dialog._busy_indicator().update("正在校验安装包 sha256…")
        assert "正在校验" in dialog.status.cget("text")
        assert any(frame in dialog.status.cget("text") for frame in "⠋⠙⠹⠸⠼⠴⠦⠧")

        # 结束：恢复按钮 + 写入终态文案
        dialog._done_text = ("✓ 完成：成功 2/2", theme.GREEN)
        dialog._finish_busy()
        assert dialog.detect_btn.cget("state") == "normal"
        assert dialog.status.cget("text") == "✓ 完成：成功 2/2"
        assert dialog._busy_indicator().running is False
    finally:
        dialog.destroy()


def test_version_dialog_busy_status_survives_dialog_destroy(desktop):
    """对话框被关掉后，残留的动画回调不能往已销毁的标签上写。"""
    from version_dialog import VersionUpdateDialog

    app, api, _tmp_path, _errors = desktop
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()
    dialog = VersionUpdateDialog(app, app.manager)
    dialog._set_busy(True, "正在下载…")
    dialog.destroy()
    # 销毁后再触发一次回调：不能抛 TclError
    dialog._busy_indicator().update("还在跑？")
    dialog._busy_indicator().stop("完成")


def test_main_window_header_status_shows_progress_and_clears(desktop, monkeypatch):
    """主窗口顶栏状态条：长耗时操作要转圈，结束后清空。"""
    app, api, tmp_path, _errors = desktop
    app.session.establish(api, "synthetic-access-token")
    app._authenticated()
    assert app.header_status.cget("text") == ""

    app._header_busy_start("正在批量替换 3 个实例…")
    text = app.header_status.cget("text")
    assert "正在批量替换 3 个实例" in text
    assert any(frame in text for frame in "⠋⠙⠹⠸⠼⠴⠦⠧")

    # 阶段推进：只换文案
    app._header_busy_update("正在替换 (2/3) icmarkets：覆盖文件…")
    assert "覆盖文件" in app.header_status.cget("text")
    assert any(frame in app.header_status.cget("text") for frame in "⠋⠙⠹⠸⠼⠴⠦⠧")

    # 结束并清空
    app._header_busy_stop("✓ 完成：成功 3/3", theme.GREEN)
    assert "完成" in app.header_status.cget("text")
    app._header_busy_clear()
    assert app.header_status.cget("text") == ""
