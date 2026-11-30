"""导入节点对话框：选 MT5 安装目录，一键部署并加入实例列表。

流程：校验目录里有 MT5 终端 → 从后端拉版本清单（自动取当前发布版本；后端还没发布
任何版本时取清单里最新的一个）→ 下载、校验 sha256、解压覆盖到该目录 → 生成 `.env`
（用面板的连接配置填地址与令牌；勾选自动写入时，已存在的 `.env` 也会整份覆盖）
→ 注册为实例。

本机标签由「目录名 + 交易账号」自动生成（`models.local_label`），面板只读展示，
不让客户改；客户端版本同样不让客户选，一律用后端当前发布版本。

客户端必须与 `terminal64.exe` 同目录，否则 node_client 启动时发现不到终端会直接退出，
所以目录校验放在最前面，不合规不让往下走。
"""
from __future__ import annotations

import tempfile
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

import env_file as ef
import version_service as vs
from busy_status import BusyStatus, ThrottledProgress, format_bytes
from client_deploy import apply_package, extract_package, read_version_near
from dialog_window import hide_while_building, show_centered
from models import InstanceConfig, default_label_from_path, local_label
from process_manager import ProcessManager
from store import canonical_dir, load_panel_config, same_instance
from session_ui import SessionDialog
from client_binding import require_binding
from terminal_account import (
    TerminalAccountError,
    enroll_import_login,
    read_algo_trading_allowed,
    read_terminal_account,
    typed_login,
)
from viewmodels import ALGO_TRADING_OFF_LABEL
from theme import (
    ACCENT,
    BG,
    BG_ELEVATED,
    DANGER,
    GLASS_BORDER,
    TEXT,
    TEXT_DIM,
    TEXT_MUTED,
    WARNING,
    font,
    ghost_btn,
    glass_card,
    mono,
    primary_btn,
    soft_card,
)

_NO_VERSION = "（尚未检测）"


def pick_latest_version(items: list[dict], current: str) -> str:
    """挑要部署的客户端版本号。

    客户不选版本：一律用后端当前发布版本；后端还没发布过任何版本时，
    退回清单里的第一个（最新的那个）。

    `items` 是 `version_service.fetch_available_versions` 返回的清单。
    """
    names = [str(i.get("version") or "") for i in items if i.get("version")]
    if not names:
        return ""
    if current and current in names:
        return current
    return names[0]


class ImportNodeDialog(SessionDialog):
    """把一个 MT5 目录部署成新的节点实例。成功后 `created` 为新实例配置。"""

    _W = 780
    _H = 620

    def __init__(self, master, manager: ProcessManager, on_done=None) -> None:
        super().__init__(master)
        self.title("导入节点")
        self.configure(fg_color=BG)
        self.transient(master)
        self.resizable(False, False)
        hide_while_building(self)

        self.manager = manager
        self._on_done = on_done
        self.created: InstanceConfig | None = None
        self._busy = False
        self._versions: list[dict] = []
        self._busy_status: BusyStatus | None = None
        self._current = ""
        self._pending_cfg = None

        self.dir_var = tk.StringVar()
        self.name_var = tk.StringVar()
        self.version_var = tk.StringVar(value=_NO_VERSION)
        self.write_env_var = tk.BooleanVar(value=True)
        self.start_after_var = tk.BooleanVar(value=False)

        self._build()
        self.bind("<Escape>", lambda _e: self.destroy())
        self.after(20, self._show_centered)
        self.after(120, self._detect_versions)

    # ---------------------------------------------------------------- 布局

    def _busy_indicator(self) -> BusyStatus:
        """转圈指示器绑定到状态栏标签；用对话框自己排定时器，
        这样登录失效后动画会随会话代次一起停下。"""
        if self._busy_status is None:
            self._busy_status = BusyStatus(self.status, owner=self)
        return self._busy_status

    def _start_busy_status(self, text: str, color: str) -> None:
        """状态条进入「忙碌 + loading 点数」状态。重复调用会替换前一个动画，
        不会和上一阶段残留的 after 循环打架。"""
        self._busy_indicator().start(text, color)

    def _stop_busy_status(self) -> None:
        """停掉 loading 动画；终态文本由调用方随后 configure 上去即可。"""
        if self._busy_status is not None:
            self._busy_status.stop()

    def _build(self) -> None:
        card = glass_card(self)
        card.pack(fill="both", expand=True, padx=16, pady=16)
        card.grid_columnconfigure(1, weight=1)
        card.grid_rowconfigure(8, weight=1)

        ctk.CTkLabel(
            card, text="导入节点", text_color=ACCENT, font=font(11, "bold")
        ).grid(row=0, column=0, columnspan=3, padx=16, pady=(16, 2), sticky="w")
        ctk.CTkLabel(
            card, text="部署客户端到 MT5 目录", text_color=TEXT, font=font(18, "bold")
        ).grid(row=1, column=0, columnspan=3, padx=16, pady=(0, 4), sticky="w")
        ctk.CTkLabel(
            card,
            text="选择 MetaTrader 5 安装目录（须含 terminal64.exe），"
                 "自动下载后端当前发布版本的客户端并注册为实例。",
            text_color=TEXT_MUTED, font=font(12), anchor="w",
            justify="left", wraplength=700,
        ).grid(row=2, column=0, columnspan=3, padx=16, pady=(0, 10), sticky="ew")

        ctk.CTkLabel(card, text="MT5 目录", text_color=TEXT_MUTED, font=font(12)).grid(
            row=3, column=0, padx=16, pady=8, sticky="w"
        )
        ctk.CTkEntry(
            card, textvariable=self.dir_var, fg_color=BG_ELEVATED,
            border_color=GLASS_BORDER, text_color=TEXT, height=34, corner_radius=6,
            placeholder_text=r"如 C:\Program Files\MetaTrader 5",
        ).grid(row=3, column=1, padx=(8, 4), pady=8, sticky="ew")
        ghost_btn(card, "浏览…", self._browse, width=76).grid(
            row=3, column=2, padx=(4, 16), pady=8
        )

        ctk.CTkLabel(card, text="本机标签", text_color=TEXT_MUTED, font=font(12)).grid(
            row=4, column=0, padx=16, pady=8, sticky="w"
        )
        # 只读：标签自动取「目录名-账号ID」，账号在下一步才问，
        # 所以这里先显示目录名那一段，导入完成后卡片上是完整标签。
        self.name_entry = ctk.CTkEntry(
            card, textvariable=self.name_var, fg_color=BG_ELEVATED,
            border_color=GLASS_BORDER, text_color=TEXT_DIM, height=34, corner_radius=6,
            state="readonly",
        )
        self.name_entry.grid(row=4, column=1, padx=(8, 4), pady=8, sticky="ew")
        ctk.CTkLabel(
            card, text="自动取「目录名-交易账号」，不可修改",
            text_color=TEXT_DIM, font=font(11), anchor="w",
        ).grid(row=4, column=2, padx=(0, 16), pady=8, sticky="w")

        ctk.CTkLabel(card, text="客户端版本", text_color=TEXT_MUTED, font=font(12)).grid(
            row=5, column=0, padx=16, pady=8, sticky="w"
        )
        # 不让客户选版本：直接用后端当前发布版本（没有发布版本就用清单里最新的）。
        version_row = ctk.CTkFrame(card, fg_color="transparent")
        version_row.grid(row=5, column=1, columnspan=2, padx=(8, 16), pady=8, sticky="ew")
        self.version_label = ctk.CTkLabel(
            version_row, text=_NO_VERSION, text_color=TEXT_DIM, font=font(12), anchor="w",
        )
        self.version_label.pack(side="left")
        ghost_btn(version_row, "重新检测", self._detect_versions, width=92).pack(
            side="left", padx=8
        )

        opts = soft_card(card)
        opts.grid(row=6, column=0, columnspan=3, padx=16, pady=(8, 4), sticky="ew")
        inner = ctk.CTkFrame(opts, fg_color="transparent")
        inner.pack(fill="x", padx=12, pady=10)
        ctk.CTkCheckBox(
            inner, text="生成准备配置 .env（开通后自动配置专属令牌）",
            variable=self.write_env_var, checkbox_width=18, checkbox_height=18,
            fg_color=ACCENT, hover_color=ACCENT, border_color=GLASS_BORDER,
            text_color=TEXT, font=font(12),
        ).pack(anchor="w")
        ctk.CTkCheckBox(
            inner, text="需管理员审核开通后才能启动", variable=self.start_after_var, state="disabled",
            checkbox_width=18, checkbox_height=18,
            fg_color=ACCENT, hover_color=ACCENT, border_color=GLASS_BORDER,
            text_color=TEXT, font=font(12),
        ).pack(anchor="w", pady=(6, 0))
        ctk.CTkLabel(
            inner,
            text="导入仅准备本机客户端并申请节点。账号可留空，留空将读取终端当前登录号。"
                 "后台节点归属分配与启用审核均完成后，启动时仍会核对该账号，不符会拒绝启动。",
            text_color=TEXT_DIM, font=font(11), anchor="w",
            justify="left", wraplength=680,
        ).pack(anchor="w", pady=(6, 0))

        self.status = ctk.CTkLabel(
            card, text="", text_color=TEXT_DIM, font=font(30, "bold"),
            anchor="w", justify="left", wraplength=700,
        )
        self.status.grid(row=7, column=0, columnspan=3, padx=16, pady=(6, 4), sticky="ew")

        self.detail = ctk.CTkLabel(
            card, text="", text_color=TEXT_DIM, font=mono(11),
            anchor="nw", justify="left", wraplength=700,
        )
        self.detail.grid(row=8, column=0, columnspan=3, padx=16, pady=(0, 4), sticky="new")

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.grid(row=9, column=0, columnspan=3, pady=(4, 16))
        primary_btn(btns, "开始导入", self._import, width=120).pack(side="left", padx=6)
        ghost_btn(btns, "关闭", self.destroy, width=90).pack(side="left", padx=6)

    def _show_centered(self) -> None:
        show_centered(self, self._W, self._H)

    def destroy(self) -> None:
        # 先停掉转圈动画：窗口销毁后残留的 after 回调会报
        # `invalid command name ...` 并往已销毁的标签上写。
        if self._busy_status is not None:
            self._busy_status.destroy()
        super().destroy()

    # ---------------------------------------------------------------- 数据

    def _cwds(self) -> list[str]:
        return [c.cwd or str(Path(c.exe_path).parent) for c in self.manager.configs()]

    def _target(self) -> vs.BackendTarget:
        return self.version_target()

    def _browse(self) -> None:
        path = filedialog.askdirectory(
            parent=self, title="选择 MetaTrader 5 安装目录",
            initialdir=self.dir_var.get() or "/",
        )
        if not path:
            return
        self.dir_var.set(path)
        self.name_var.set(Path(path).name)
        self._check_dir()

    def _check_dir(self) -> bool:
        """校验目录，并把发现结果写进状态栏。"""
        raw = self.dir_var.get().strip()
        if not raw:
            self.status.configure(text="请先选择 MT5 安装目录", text_color=DANGER)
            return False
        directory = Path(raw)
        if not directory.is_dir():
            self.status.configure(text=f"目录不存在：{directory}", text_color=DANGER)
            return False
        terminal = ef.find_terminal(directory)
        if terminal is None:
            self.status.configure(
                text=f"该目录没有 {' / '.join(ef.TERMINAL_NAMES)}，不是 MT5 安装目录。"
                     "客户端必须与终端同目录才能连上 MT5。",
                text_color=DANGER,
            )
            return False

        exe_path = directory / "node_client.exe"
        note = f"已识别 MT5 终端：{terminal.name}"
        if exe_path.is_file():
            existing = read_version_near(exe_path)
            note += f"　该目录已有客户端 v{existing or '未知'}（导入会先备份再覆盖）"
        if ef.env_path(directory).is_file():
            note += "　已有 .env（勾选自动写入时将覆盖）"
        self.status.configure(text=note, text_color=TEXT_MUTED)
        # 目录变了，本机标签的前缀（目录名）跟着变。
        self.name_var.set(directory.name)
        return True

    def _detect_versions(self) -> None:
        target = self._target()  # Tcl 非线程安全，先在主线程取好
        if not target.ready:
            self.status.configure(
                text="尚未配置后端地址或节点令牌：请先在面板顶栏「连接配置」里设置",
                text_color=DANGER,
            )
            return
        self._run_async("检测版本", lambda: self._load_versions(target))

    def _load_versions(self, target: vs.BackendTarget) -> None:
        items, current = vs.fetch_available_versions(target)

        def done():
            self._versions = items
            self._current = current
            names = [str(i.get("version") or "") for i in items if i.get("version")]
            if not names:
                self.version_var.set("")
                self.version_label.configure(text=_NO_VERSION)
                self.status.configure(
                    text="后端还没有任何客户端安装包，请先在管理后台「客户端版本」上传",
                    text_color=WARNING,
                )
                return
            # 一律用当前发布版本；后端没发布过就用清单里最新的一个
            self.version_var.set(pick_latest_version(items, current))
            self._render_version_note()
            self.status.configure(
                text=f"已获取 {len(names)} 个可用版本（{target.source}）", text_color=ACCENT
            )

        self.after(0, done)

    def _selected_version(self) -> dict | None:
        want = self.version_var.get().strip()
        for item in self._versions:
            if str(item.get("version") or "") == want:
                return item
        return None

    def _render_version_note(self) -> None:
        item = self._selected_version()
        if item is None:
            self.version_label.configure(text=_NO_VERSION)
            self.detail.configure(text="")
            return
        version = str(item.get("version") or "")
        self.version_label.configure(text=f"v{version}（自动使用最新版）")
        size_mb = int(item.get("size") or 0) / 1024 / 1024
        tag = "　当前发布版本" if item.get("is_current") else "　（最新可用版本）"
        notes = str(item.get("notes") or "")
        text = f"{size_mb:.1f} MB{tag}"
        if notes:
            text += f"　更新说明：{notes}"
        self.detail.configure(text=text)

    # ---------------------------------------------------------------- 导入

    def _run_async(self, label: str, fn) -> None:
        self.session_check()
        if self._busy:
            messagebox.showinfo("请稍候", "上一个操作还在进行中", parent=self)
            return
        self._busy = True

        def worker():
            try:
                self.session._local.generation = self._session_generation
                self.session_check()
                fn()
            # 必须先取出消息：except 块结束时 e 会被解绑，延迟执行的 lambda 里读不到它
            except vs.VersionServiceError as e:
                msg = str(e)
                self.after(0, lambda: self.status.configure(text=msg, text_color=DANGER))
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                self.after(0, lambda: messagebox.showerror(label, msg, parent=self))
            finally:
                self.session._local.generation = None
                self.after(0, lambda: setattr(self, "_busy", False))

        threading.Thread(target=worker, name=f"import-{label}", daemon=True).start()

    def _import(self) -> None:
        self.session_check()
        if not self._check_dir():
            return
        directory = Path(self.dir_var.get().strip())
        item = self._selected_version()
        if item is None:
            messagebox.showinfo("提示", "尚未获取到可用的客户端版本，请稍候重试", parent=self)
            return
        version = str(item.get("version") or "")

        target = self._target()
        if not target.ready:
            self.status.configure(text="尚未配置后端地址或节点令牌", text_color=DANGER)
            return

        exe_path = directory / "node_client.exe"
        target_dir = canonical_dir(str(exe_path))
        dup = next(
            (
                c for c in self.dashboard._inventory.values()
                if canonical_dir(c.exe_path or c.cwd) == target_dir
            ),
            None,
        )
        if dup is not None:
            messagebox.showinfo(
                "已存在",
                "该目录已登记为实例，不能重复导入。请使用版本更新。",
                parent=self,
            )
            return

        folder = directory.name
        write_env = self.write_env_var.get()
        env_exists = ef.env_path(directory).is_file()
        ws_url = ef.ws_url_from_backend_base(target.base)

        lines = [
            f"将把客户端 v{version} 部署到：",
            f"  {directory}",
            "",
            f"本机标签：{folder}-<MT5账号>",
            f"MT5 终端：{(ef.find_terminal(directory) or Path('?')).name}",
            "",
            "服务器节点名：由服务器按「序号-账号ID」自动生成",
        ]
        if write_env and env_exists:
            lines += [
                "",
                "该目录已有 .env，将整份覆盖：",
                f"  MANAGER_WS_URL={ws_url}",
                "  NODE_TOKEN=（面板连接配置）",
                "  其余项来自安装包 .env.example（旧文件中的自定义键不会保留）",
            ]
        elif write_env:
            lines += ["", "将自动生成 .env：", f"  MANAGER_WS_URL={ws_url}", "  NODE_TOKEN=（面板连接配置）"]
        else:
            lines += ["", "不写入 .env —— 导入后需自行配置，否则节点无法接入。"]
        lines += ["", "是否继续？"]
        if not messagebox.askyesno("导入确认", "\n".join(lines), parent=self):
            return

        from tkinter import simpledialog
        raw = simpledialog.askstring(
            "申请节点",
            "此 MT5 终端的实际账号（留空则读取终端当前登录号）：",
            parent=self,
        )
        if raw is None:
            return
        try:
            typed_login(raw)
        except TerminalAccountError as exc:
            messagebox.showerror("申请节点", str(exc), parent=self)
            return
        # 本机标签在账号确定后才算得出来（目录名-账号ID），
        # 账号可能是留空后从终端读的，所以等 enroll 解析出登录号再补。
        # 服务器节点名留给服务器生成 —— 申请节点时名字留空。
        cfg = InstanceConfig.create(
            name="", exe_path=str(exe_path), cwd=str(directory),
        )
        self._pending_cfg = cfg
        typed = typed_login(raw)
        if typed:
            # 手填了账号：标签这时就定下来了。
            self.name_var.set(local_label(str(directory), typed))

        sha = str(item.get("sha256") or "")
        self._run_async(
            "导入",
            lambda: self._deploy(target, version, sha, directory, write_env, ws_url, raw),
        )

    def _deploy(
        self,
        target: vs.BackendTarget,
        version: str,
        sha256: str,
        directory: Path,
        write_env: bool,
        ws_url: str,
        account_raw: str,
    ) -> None:
        """先申请节点，再下载 → 校验 → 解压 → 覆盖到 MT5 目录 → 写 .env → 注册实例。"""
        self.session_check()
        if not (account_raw or "").strip():
            self.after(0, lambda: self._start_busy_status("正在读取 MT5 当前登录号", TEXT_MUTED))

        def enroll(login: int, server: str) -> None:
            # 本机标签 = 目录名-账号ID（只存在本机）；服务器节点名由服务器生成。
            self._pending_cfg.display_name = local_label(str(directory), login)
            self.name_var.set(self._pending_cfg.display_name)
            self.dashboard._enroll_instance(self._pending_cfg, login, server)

        enroll_import_login(account_raw, lambda: read_terminal_account(directory), enroll)
        with tempfile.TemporaryDirectory(prefix="node_client_import_") as tmp:
            tmpdir = Path(tmp)
            pkg = tmpdir / f"node_client-{version}.zip"
            self.after(0, lambda: self._start_busy_status(
                f"正在下载 v{version}，预计需要3-4分钟，请不要操作鼠标！等待自动导入完成！", TEXT_MUTED
            ))

            def on_download(done: int, total: int) -> None:
                text = f"正在下载 v{version}　{format_bytes(done)}"
                if total > 0:
                    text = f"正在下载 v{version}　{format_bytes(done)} / {format_bytes(total)}　{done * 100 // total}%"
                self.after(0, lambda t=text: self._busy_indicator().update(t))

            throttle = ThrottledProgress(on_download)
            vs.download_package(target, version, pkg, on_progress=throttle.report)
            if not vs.verify_sha256(pkg, sha256):
                raise RuntimeError("安装包校验和不匹配，已中止导入")

            self.after(0, lambda: self._start_busy_status("正在校验并解压安装包…", TEXT_MUTED))
            extract_dir = tmpdir / "extracted"
            ok, msg = extract_package(pkg, extract_dir)
            if not ok:
                raise RuntimeError(msg)

            self.after(0, lambda: self._start_busy_status(
                "正在停止该目录中正在运行的客户端", TEXT_MUTED
            ))
            self.manager.stop_for_install(directory)
            self.after(0, lambda: self._start_busy_status(
                "正在部署到 MT5 目录，请不要操作鼠标！等待自动导入完成！", TEXT_MUTED
            ))
            exe_path = directory / "node_client.exe"
            # 目录里可能已有旧客户端，backup=True 让它先进版本化备份
            self.session_check()
            require_binding(extract_dir / "node_client.exe")
            ok, msg = self.session.perform("import_node", self._pending_cfg, lambda: apply_package(extract_dir, exe_path, backup=True), generation=self._session_generation)
            if not ok:
                raise RuntimeError(msg)

            template = ""
            example = extract_dir / ".env.example"
            if example.is_file():
                template = example.read_text(encoding="utf-8-sig", errors="replace")

        env_written = False
        env_overwritten = False
        if write_env:
            self.session_check()
            old, _ = ef.read_env(directory)
            env_overwritten = bool(old)
            updates = {"MANAGER_WS_URL": ws_url, "DASHBOARD_EXPECTED_MT5_LOGIN": str(self._pending_cfg.mt5_login)}
            self.session.perform("edit_env", self._pending_cfg, lambda: ef.write_env(directory, ef.update_env_text(old or template, updates)), generation=self._session_generation)
            env_written = True

        if self._pending_cfg is not None:
            self._pending_cfg.algo_trading_disabled = read_algo_trading_allowed(directory) is False

        # 注册实例必须回主线程：ProcessManager 与实例列表由 UI 线程持有
        self.after(
            0,
            lambda: self._register_instance(
                directory, version, env_written, env_overwritten
            ),
        )

    # 不能叫 _register：tkinter.Misc._register 是内部方法，Toplevel 初始化时会用它
    # 注册 WM_DELETE_WINDOW 回调，重名会让整个对话框构造失败
    def _register_instance(
        self,
        directory: Path,
        version: str,
        env_written: bool,
        env_overwritten: bool = False,
    ) -> None:
        self.session_check()
        exe_path = directory / "node_client.exe"
        cfg = self._pending_cfg
        if cfg is None:
            raise RuntimeError("节点申请未完成")
        dup = next((c for c in self.dashboard._inventory.values() if same_instance(c, cfg)), None)
        if dup is not None:
            self._stop_busy_status()
            messagebox.showinfo(
                "已存在",
                f"账号 {cfg.mt5_login or ''} 已在实例「{dup.name}」中，不再重复添加。",
                parent=self,
            )
            self.destroy()
            return
        self.manager.add(cfg)
        self.created = cfg
        if self._on_done:
            self._on_done(cfg)

        installed = read_version_near(exe_path) or version
        parts = [f"已导入「{cfg.name}」，客户端 v{installed}"]
        if env_overwritten:
            parts.append(".env 已覆盖")
        elif env_written:
            parts.append(".env 已生成")
        if cfg.algo_trading_disabled:
            parts.append(ALGO_TRADING_OFF_LABEL)
        self._stop_busy_status()
        self.status.configure(text="　".join(parts), text_color=ACCENT)

        if env_overwritten:
            env_note = "准备配置已保存；待管理员审核开通后再启动。"
        elif env_written:
            env_note = "已生成准备配置；待管理员审核开通后再启动。"
        else:
            env_note = "请确认 .env 已配置好后端地址与令牌，再启动实例。"
        if cfg.algo_trading_disabled:
            env_note += "\n\n该终端未开启算法交易，已在实例列表右上角标出。"
        messagebox.showinfo(
            "导入完成",
            f"实例「{cfg.name}」已加入列表。\n\n"
            f"客户端版本：v{installed}\n"
            f"目录：{directory}\n\n"
            + env_note,
            parent=self,
        )
        self.destroy()
