"""后台账户与 2FA 登录页；不载入节点列表，也不接管节点。

结构对齐参考稿 `UI/控制端UI.html` 外链 CSS 的 `.login-root`：

    .login-root       整屏铺满，垂直水平居中
    .login-frame      最大宽度 420，垂直排列，gap 20
    .login-card       圆角 10 / 描边 --line / padding 32 30 26 / 渐变底
    .login-brand      52px 圆形 logo（金色渐变环）+ 标题 + 副标题
    .login-divider    1px 分隔线，margin 22 0
    .login-field      label(12px, --dim) + input-wrap(40px 输入框 + 左内嵌图标)
    .input-field      高 40 / 圆角 6 / 底 #0a0e17b3 / 聚焦时金色描边
    .btn-login        高 42 / 圆角 6 / 金色渐变底 / 字号 15 / 字距 .3em
    .login-hint       居中提示，11.5px
    .login-footer     11px 页脚

背景按需求改为纯色：不再叠 48px 网格纹理与右下角走势图（原 `.login-bg-grid` /
`.login-bg-chart`），整屏只剩 `BG` 纯色底。

两种登录方式：
    密码登录   账号 + 密码。**谷歌验证码默认不显示** —— 只有后端回
               `requires_2fa` 时才展开该输入框（没开 2FA 的账号不该被
               一个用不上的输入框挡住）。
    验证码登录 手机号 + 短信验证码。仅当后端 `/api/auth/sms/status` 返回
               `enabled=true` 时才出现该入口（少任何一样配置都不展示）。
"""
from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path

import customtkinter as ctk

from assets_path import logo_path
from auth_service import DashboardAPI, DashboardAuthError
from store import load_app_url, load_panel_config, save_panel_config
from theme import (ACCENT, BG, DANGER, DIM, FS_INPUT, GOLD, GOLD_STRONG, H_INPUT,
                   LINE, LINE_SOFT, MUTE, PANEL2, RADIUS_INPUT, RADIUS_PANEL, TEXT,
                   TEXT_MUTED, W_LOGO_LOGIN, divider, font, mono)

# —— 背景网格（.login-bg-grid）——
# 背景纹理已按需求移除，登录页只保留纯色底（见 `LoginView.__init__`）。

# logo 图片（参考稿用同一张 logo，圆形裁切）


class LoginView(ctk.CTkFrame):
    """登录页。整屏铺满，背景是纯色底（无网格/走势图纹理）。"""

    def __init__(self, master, on_authenticated, reason: str = ""):
        super().__init__(master, fg_color=BG)
        self._on_authenticated = on_authenticated
        self._busy = False
        self._pending_token = ""
        self._attempt = 0
        config = load_panel_config()
        self.username = tk.StringVar(value=str(config.get("last_username") or ""))
        self.password = tk.StringVar()
        self.code = tk.StringVar()
        # —— 验证码登录 ——
        self.phone = tk.StringVar()
        self.sms_code = tk.StringVar()
        # 2FA 输入区：默认不显示，收到 requires_2fa 才展开。
        self._totp_frame: ctk.CTkFrame | None = None
        self._sms_available = False
        self._sms_cooldown = 0
        self._sms_cooldown_job: str | None = None
        self._sms_timer_job: str | None = None
        self._active_tab = "password"

        # 父容器用 grid 管理主/登录页的切换，这里必须自己撑满整格
        self.grid(row=0, column=0, rowspan=2, sticky="nsew")

        # —— 内容层：.login-frame（最大宽度 420）——
        # 注意：这里不能用 pack_propagate(False)——它会把高度锁死成默认值，
        # 导致卡片内的输入框被压缩成 0 高度（看不见）。宽度固定、高度自适应。
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.place(relx=0.5, rely=0.5, anchor="center")
        frame.configure(width=420)
        frame.pack_propagate(True)

        self._build_card(frame, reason)
        # 短信入口是否可用要问后端，异步查一次；查不到就不显示该 Tab。
        self.after(60, self._probe_sms)
    # ---------------------------------------------------------------- 构建

    def _build_card(self, frame: ctk.CTkFrame, reason: str = "") -> None:
        """构建 .login-card 及其内部结构。"""
        # .login-card {background:linear-gradient(180deg,#151f31eb,#0d131ff5);
        #   border:1px solid var(--line);border-radius:10px;padding:32px 30px 26px}
        card = ctk.CTkFrame(
            frame, fg_color="#131a29", border_width=1, border_color=LINE,
            corner_radius=RADIUS_PANEL,
        )
        card.pack(fill="both", expand=True)
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=30, pady=(32, 26))

        # —— .login-brand：52px 圆形 logo + 标题 + 副标题 ——
        brand = ctk.CTkFrame(inner, fg_color="transparent")
        brand.pack(fill="x")

        # .login-logo {width:52px;height:52px;border-radius:50%;padding:3px;
        #   background:linear-gradient(135deg,var(--gold-strong),var(--gold))}
        # logo 不在登录页展示 —— 只建出控件（`_load_logo` 仍要往里塞图），
        # 但不 pack 到 brand 里。
        logo_outer = ctk.CTkFrame(
            brand, width=W_LOGO_LOGIN, height=W_LOGO_LOGIN, corner_radius=W_LOGO_LOGIN // 2,
            fg_color=GOLD, border_width=0,
        )
        logo_outer.pack_propagate(False)
        logo_inner = ctk.CTkFrame(
            logo_outer, fg_color="#0b0f1a", corner_radius=W_LOGO_LOGIN // 2 - 2,
            border_width=0,
        )
        logo_inner.pack(fill="both", expand=True, padx=3, pady=3)
        logo_inner.pack_propagate(False)
        self._logo_label = ctk.CTkLabel(logo_inner, text="")
        self._logo_label.pack(fill="both", expand=True)
        self._load_logo()

        title_box = ctk.CTkFrame(brand, fg_color="transparent")
        title_box.pack(side="left", fill="x", expand=True)
        # .login-title {font-size:21px;font-weight:700;letter-spacing:.06em}
        ctk.CTkLabel(
            title_box, text="亿点点交易", text_color=TEXT, font=font(21, "bold"),
            anchor="w", height=30,
        ).pack(anchor="w")
        # .login-subtitle {font-size:11px;letter-spacing:.12em;font-family:var(--mono)}
        ctk.CTkLabel(
            title_box, text="亿点点交易终端 · YD TRADING TERMINAL",
            text_color=MUTE, font=mono(11), anchor="w", height=16,
        ).pack(anchor="w")

        # —— .login-divider ——
        divider(inner).pack(fill="x", pady=22)

        # —— 后端地址（只读，来自 .env 的 APP_URL）——
        # 控件仍然建出来，但不 pack —— 不在登录页展示后端地址。
        # 保留它是因为 `_login_with_password` 会 configure 它（提示未配置状态）。
        self._base_label = ctk.CTkLabel(
            inner, text=self._backend_text(), text_color=TEXT,
            wraplength=340, justify="left", anchor="w", font=mono(11),
        )

        # —— 登录方式切换 ——
        # 「验证码登录」入口默认不显示：后端短信服务没开时点进去也是 503。
        # 查到 enabled=true 后再把它加进来。
        self._tabs = ctk.CTkFrame(inner, fg_color="transparent")
        self._tabs.pack(fill="x", pady=(0, 16))
        self._tab_buttons: dict[str, ctk.CTkButton] = {}
        for key, label in (("password", "密码登录"), ("sms", "验证码登录")):
            btn = ctk.CTkButton(
                self._tabs, text=label, command=lambda k=key: self._switch_tab(k),
                width=160, height=30, corner_radius=RADIUS_INPUT,
                fg_color="transparent", hover_color="#1a2130",
                text_color=MUTE, border_width=1, border_color=LINE,
                font=font(12),
            )
            btn.pack(side="left", padx=(0, 8))
            self._tab_buttons[key] = btn
        # 短信 Tab 暂不展示，探测到可用再加进来
        self._tab_buttons["sms"].pack_forget()

        # —— 两个登录面板 ——
        self._panels = ctk.CTkFrame(inner, fg_color="transparent")
        self._panels.pack(fill="both", expand=True)

        # 密码登录面板
        self._password_panel = ctk.CTkFrame(self._panels, fg_color="transparent")
        self._password_panel.pack(fill="both", expand=True)
        self._build_field(self._password_panel, "账户", self.username, False)
        self._build_field(self._password_panel, "密码", self.password, True)
        # 谷歌验证码区：默认隐藏，requires_2fa 时才展开。
        self._totp_frame = ctk.CTkFrame(self._password_panel, fg_color="transparent")
        self._build_field(self._totp_frame, "谷歌验证码", self.code, False)

        # 验证码登录面板（手机号 + 短信码）
        self._sms_panel = ctk.CTkFrame(self._panels, fg_color="transparent")
        self._build_field(self._sms_panel, "手机号", self.phone, False)
        self._build_sms_code_field(self._sms_panel)

        # —— 状态 / 错误提示 ——
        missing = not load_app_url()
        hint = "未配置后端地址：请在程序目录的 .env 中设置 APP_URL" if missing else "请输入账户名和密码"
        self.status = ctk.CTkLabel(
            inner, text=reason or hint,
            text_color=DANGER if missing and not reason else TEXT_MUTED,
            wraplength=340, justify="left", anchor="w",
        )
        self.status.pack(fill="x", pady=(2, 14))

        # —— .btn-login {height:42px;border-radius:6px;金色渐变底;font-size:15px;
        #   font-weight:700;letter-spacing:.3em} ——
        self.button = ctk.CTkButton(
            inner, text="登 录", command=self._login, width=360, height=42,
            corner_radius=RADIUS_INPUT, fg_color=GOLD, hover_color=GOLD_STRONG,
            text_color="#101826", font=font(15, "bold"), border_width=0,
        )
        self.button.pack(fill="x")

        self._switch_tab("password")

    # ---------------------------------------------------------------- Tab

    def _switch_tab(self, key: str) -> None:
        """切换登录方式。两个面板互斥显示，按钮同步高亮。"""
        if key == "sms" and not self._sms_available:
            return
        for name, panel in (
            ("password", self._password_panel),
            ("sms", self._sms_panel),
        ):
            if name == key:
                panel.pack(fill="both", expand=True)
            else:
                panel.pack_forget()
        for name, btn in self._tab_buttons.items():
            active = name == key
            btn.configure(
                fg_color="#1c2534" if active else "transparent",
                text_color=TEXT if active else MUTE,
                border_color=LINE_SOFT if active else LINE,
            )
        self._active_tab = key
        # 换 Tab 时清掉上一个面板的报错，避免文案串台。
        if self.status.cget("text_color") == DANGER:
            self.status.configure(
                text="请输入账户名和密码" if key == "password" else "请输入手机号",
                text_color=TEXT_MUTED,
            )


    def _build_field(self, master, label: str, variable, secret: bool) -> None:
        """一个 .login-field：标签 + 左侧内嵌图标的 40px 输入框。"""
        # .login-field {margin-bottom:16px}
        # .login-field label {font-size:12px;color:var(--dim);margin-bottom:7px}
        ctk.CTkLabel(
            master, text=label, text_color=DIM, font=font(12), anchor="w", height=16,
        ).pack(fill="x", pady=(0, 7))

        # .input-wrap {position:relative;display:flex;align-items:center}
        wrap = ctk.CTkFrame(master, fg_color="transparent", height=H_INPUT)
        wrap.pack(fill="x")
        wrap.pack_propagate(False)

        # .input-icon {position:absolute;left:12px;color:var(--mute)}
        icon = ctk.CTkLabel(
            wrap, text="●", text_color=MUTE, font=font(11), width=16, height=16,
        )
        icon.place(x=12, rely=0.5, anchor="w")

        # .input-field {height:40px;border-radius:6px;background:#0a0e17b3;
        #   border:1px solid var(--line);padding-left:36px}
        entry = ctk.CTkEntry(
            wrap, textvariable=variable, show="*" if secret else "",
            height=H_INPUT, fg_color="#0b1119", text_color=TEXT,
            border_color=LINE, border_width=1, corner_radius=RADIUS_INPUT,
            font=font(FS_INPUT),
        )
        entry.pack(side="left", fill="both", expand=True, padx=(32, 0))
        entry.bind("<Return>", lambda _event: self._login())

        if secret:
            self._password_entry = entry
        elif label == "账户":
            self._account_entry = entry
        elif label == "手机号":
            self._phone_entry = entry
        else:
            self._code_entry = entry

    def _build_sms_code_field(self, master) -> None:
        """短信验证码输入行：验证码框 + 右侧「获取验证码」按钮。"""
        ctk.CTkLabel(
            master, text="短信验证码", text_color=DIM, font=font(12), anchor="w", height=16,
        ).pack(fill="x", pady=(0, 7))

        row = ctk.CTkFrame(master, fg_color="transparent", height=H_INPUT)
        row.pack(fill="x")
        row.pack_propagate(False)

        wrap = ctk.CTkFrame(row, fg_color="transparent", height=H_INPUT)
        wrap.pack(side="left", fill="both", expand=True)
        wrap.pack_propagate(False)

        ctk.CTkLabel(
            wrap, text="●", text_color=MUTE, font=font(11), width=16, height=16,
        ).place(x=12, rely=0.5, anchor="w")

        entry = ctk.CTkEntry(
            wrap, textvariable=self.sms_code,
            height=H_INPUT, fg_color="#0b1119", text_color=TEXT,
            border_color=LINE, border_width=1, corner_radius=RADIUS_INPUT,
            font=font(FS_INPUT),
        )
        entry.pack(side="left", fill="both", expand=True, padx=(32, 0))
        entry.bind("<Return>", lambda _event: self._login())
        self._sms_code_entry = entry

        self._sms_send_btn = ctk.CTkButton(
            row, text="获取验证码", command=self._send_sms_code,
            width=110, height=H_INPUT, corner_radius=RADIUS_INPUT,
            fg_color=PANEL2, hover_color="#1a2130", text_color=DIM,
            border_width=1, border_color=LINE, font=font(12),
        )
        self._sms_send_btn.pack(side="left", padx=(8, 0))

    def _load_logo(self) -> None:
        """把 logo 裁成圆形贴到 .login-logo 里（参考稿是圆形裁切）。"""
        path = logo_path()
        if path is None:
            self._logo_label.configure(text="亿", text_color=GOLD, font=font(22, "bold"))
            return
        try:
            from PIL import Image, ImageDraw, ImageOps
            from customtkinter import CTkImage

            size = W_LOGO_LOGIN * 2
            image = Image.open(path).convert("RGBA")
            image = ImageOps.fit(image, (size, size), method=Image.LANCZOS)
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
            image.putalpha(mask)
            self._logo_image = CTkImage(light_image=image, dark_image=image, size=(W_LOGO_LOGIN, W_LOGO_LOGIN))
            self._logo_label.configure(image=self._logo_image, text="")
        except Exception:  # noqa: BLE001
            self._logo_label.configure(text="亿", text_color=GOLD, font=font(22, "bold"))

    # ---------------------------------------------------------------- 登录

    def _backend_text(self) -> str:
        return load_app_url() or "未配置"

    # —— 2FA：按需显示 ——

    def _show_totp(self, show: bool) -> None:
        """展开 / 收起谷歌验证码输入区。

        没开 2FA 的账号不该被一个用不上的输入框挡住 —— 密码校验通过、
        后端回 `requires_2fa` 之后才展开。
        """
        if self._totp_frame is None:
            return
        if show:
            if not self._totp_frame.winfo_ismapped():
                self._totp_frame.pack(fill="x", pady=(0, 0))
            self._code_entry.focus_set()
        else:
            self._totp_frame.pack_forget()
            self.code.set("")

    # —— 短信验证码 ——

    def _schedule_ui(self, callback) -> None:
        """把回调投递到 UI 线程。

        Tk 的 `after` 只能在主线程调用；非线程化 Tcl 里从工作线程调用会抛
        `RuntimeError: main thread is not in main loop`。这里统一兜住，
        避免工作线程因为一次派发失败而炸掉。
        """
        def current():
            try:
                if not self.winfo_exists():
                    return
            except (tk.TclError, RuntimeError):
                return
            callback()

        try:
            self.after(0, current)
        except (tk.TclError, RuntimeError):
            pass

    def _probe_sms(self) -> None:
        """问后端短信服务是否可用；可用才显示「验证码登录」Tab。"""
        configured = load_app_url()
        if not configured:
            return

        def work():
            try:
                api = DashboardAPI(configured)
                status = api.sms_status()
                enabled = bool(status.get("enabled"))
            except (DashboardAuthError, ValueError, OSError):
                enabled = False

            def apply():
                self._sms_available = enabled
                if enabled:
                    self._tab_buttons["sms"].pack(side="left", padx=(0, 8),
                                                  before=self._tab_buttons["password"])
            self._schedule_ui(apply)

        threading.Thread(target=work, name="dashboard-sms-probe", daemon=True).start()

    def _send_sms_code(self) -> None:
        """发送登录短信验证码。"""
        if self._busy:
            return
        phone = self.phone.get().strip()
        if not phone:
            self.status.configure(text="请先输入手机号", text_color=DANGER)
            return
        configured = load_app_url()
        if not configured:
            self.status.configure(
                text="未配置后端地址：请在程序目录的 .env 中设置 APP_URL", text_color=DANGER
            )
            return
        self._busy = True
        self._sms_send_btn.configure(state="disabled", text="发送中…")
        self.status.configure(text="正在发送验证码…", text_color=TEXT_MUTED)

        def work():
            try:
                api = DashboardAPI(configured)
                result = api.sms_send(phone)
                cooldown = int(result.get("cooldown") or 60)
            except (DashboardAuthError, ValueError, OSError) as exc:
                def failed():
                    self._busy = False
                    self._sms_send_btn.configure(state="normal", text="获取验证码")
                    self.status.configure(
                        text=str(exc) if isinstance(exc, DashboardAuthError) else "发送失败，请稍后再试",
                        text_color=DANGER,
                    )
                self._schedule_ui(failed)
                return
            def ok():
                self._busy = False
                self._start_sms_cooldown(cooldown)
                self.status.configure(
                    text=f"验证码已发送（{cooldown} 秒内不可重复发送）", text_color=ACCENT
                )
                self._sms_code_entry.focus_set()
            self._schedule_ui(ok)

        threading.Thread(target=work, name="dashboard-sms-send", daemon=True).start()

    def _start_sms_cooldown(self, seconds: int) -> None:
        """发码冷却倒计时，防止连点烧短信额度。"""
        self._cancel_sms_timer()
        self._sms_cooldown = max(1, int(seconds))

        def tick():
            self._sms_timer_job = None
            if not self.winfo_exists():
                return
            self._sms_cooldown -= 1
            if self._sms_cooldown <= 0:
                self._sms_cooldown = 0
                self._sms_send_btn.configure(state="normal", text="获取验证码")
                return
            self._sms_send_btn.configure(
                state="disabled", text=f"{self._sms_cooldown} 秒后重发"
            )
            self._sms_timer_job = self.after(1000, tick)

        self._sms_send_btn.configure(state="disabled", text=f"{self._sms_cooldown} 秒后重发")
        self._sms_timer_job = self.after(1000, tick)

    def _cancel_sms_timer(self) -> None:
        if self._sms_timer_job is not None:
            try:
                self.after_cancel(self._sms_timer_job)
            except (tk.TclError, ValueError):
                pass
            self._sms_timer_job = None

    # —— 提交 ——

    def _login(self):
        if self._busy:
            return
        if getattr(self, "_active_tab", "password") == "sms":
            self._login_with_sms()
            return
        self._login_with_password()

    def _login_with_password(self) -> None:
        configured = load_app_url()
        self._base_label.configure(text=configured or "未配置", text_color=TEXT if configured else DANGER)
        if not configured:
            self.status.configure(text="未配置后端地址：请在程序目录的 .env 中设置 APP_URL", text_color=DANGER)
            return
        try:
            api = DashboardAPI(configured)
        except DashboardAuthError as exc:
            self.status.configure(text=str(exc), text_color=DANGER)
            return
        username, password, code = self.username.get().strip(), self.password.get(), self.code.get().strip()
        pending = self._pending_token
        generation = self.master.session.generation
        self.password.set("")
        self.code.set("")
        self._busy = True
        self._attempt += 1
        attempt = self._attempt
        self.button.configure(state="disabled")
        self.status.configure(text="正在验证…", text_color=TEXT_MUTED)
        def work():
            try:
                result = api.login_2fa(pending, code) if pending else api.login(username, password)
                if result.get("requires_2fa"):
                    def second_step():
                        self._pending_token = str(result["login_token"])
                        # 到这一步才需要谷歌验证码 —— 之前不展示这个输入框。
                        self._show_totp(True)
                        self.status.configure(text="请输入谷歌验证码后再次点击登录", text_color=ACCENT)
                    schedule(second_step)
                else:
                    token = str(result["token"])
                    principal = api.me(token)
                    nodes = api.nodes(token)
                    def done():
                        try:
                            self.master.session.accept_login(api, token, principal, nodes, expected_generation=generation)
                        except DashboardAuthError as exc:
                            self.status.configure(text=str(exc), text_color=DANGER)
                            self._busy = False
                            self.button.configure(state="normal")
                            return
                        self._pending_token = ""
                        save_panel_config({"backend_base": api.base, "last_username": username})
                        self._on_authenticated()
                    schedule(done)
            except (DashboardAuthError, KeyError, ValueError) as exc:
                error = str(exc) if isinstance(exc, DashboardAuthError) else "登录响应无效"
                def failed():
                    self._pending_token = ""
                    self.status.configure(text=error, text_color=DANGER)
                schedule(failed)
            finally:
                def idle():
                    self._busy = False
                    self.button.configure(state="normal")
                schedule(idle)
        def schedule(callback):
            self._schedule_login(callback, attempt)
        threading.Thread(target=work, name="dashboard-login", daemon=True).start()

    def _schedule_login(self, callback, attempt: int) -> None:
        """把登录流程里的一步投递回 UI 线程。

        - 丢弃过期尝试（用户已经重新点过登录）
        - 登录是一个新交互；Tk 模态重入期间不能继承旧动作的线程局部世代。
        """
        def current():
            if not self.winfo_exists() or self._attempt != attempt:
                return
            previous = getattr(self.master.session._local, "generation", None)
            self.master.session._local.generation = None
            try:
                callback()
            finally:
                self.master.session._local.generation = previous
        self._schedule_ui(current)

    def _login_with_sms(self) -> None:
        """手机号 + 短信验证码登录。"""
        configured = load_app_url()
        if not configured:
            self.status.configure(
                text="未配置后端地址：请在程序目录的 .env 中设置 APP_URL", text_color=DANGER
            )
            return
        phone = self.phone.get().strip()
        code = self.sms_code.get().strip()
        if not phone:
            self.status.configure(text="请输入手机号", text_color=DANGER)
            return
        if not code:
            self.status.configure(text="请输入短信验证码", text_color=DANGER)
            return
        try:
            api = DashboardAPI(configured)
        except DashboardAuthError as exc:
            self.status.configure(text=str(exc), text_color=DANGER)
            return
        generation = self.master.session.generation
        self.sms_code.set("")
        self._busy = True
        self._attempt += 1
        attempt = self._attempt
        self.button.configure(state="disabled")
        self.status.configure(text="正在验证…", text_color=TEXT_MUTED)

        def work():
            try:
                result = api.sms_login(phone, code)
                if result.get("requires_2fa"):
                    # 该账号还开了谷歌验证码：切到密码面板走 2FA 第二步。
                    def second_step():
                        self._pending_token = str(result["login_token"])
                        self._switch_tab("password")
                        self._show_totp(True)
                        self.status.configure(
                            text="该账号已开启谷歌验证，请输入谷歌验证码", text_color=ACCENT
                        )
                    schedule(second_step)
                else:
                    token = str(result["token"])
                    principal = api.me(token)
                    nodes = api.nodes(token)
                    def done():
                        try:
                            self.master.session.accept_login(api, token, principal, nodes, expected_generation=generation)
                        except DashboardAuthError as exc:
                            self.status.configure(text=str(exc), text_color=DANGER)
                            self._busy = False
                            self.button.configure(state="normal")
                            return
                        save_panel_config({"backend_base": api.base})
                        self._on_authenticated()
                    schedule(done)
            except (DashboardAuthError, KeyError, ValueError) as exc:
                error = str(exc) if isinstance(exc, DashboardAuthError) else "登录响应无效"
                def failed():
                    self.status.configure(text=error, text_color=DANGER)
                schedule(failed)
            finally:
                def idle():
                    self._busy = False
                    self.button.configure(state="normal")
                schedule(idle)

        def schedule(callback):
            self._schedule_login(callback, attempt)
        threading.Thread(target=work, name="dashboard-sms-login", daemon=True).start()

    def destroy(self):
        self._attempt += 1
        self._pending_token = ""
        self.password.set("")
        self.code.set("")
        self.sms_code.set("")
        self._cancel_sms_timer()
        super().destroy()
