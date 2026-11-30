"""顶部 hero 统计卡：节点总数 + 状态分布 + 三个关键指标。

结构对齐参考稿 `UI/控制端UI.html` 外链 CSS 的 `.stat-hero`：

    .stat-hero          圆角 14 / 描边 rgba(217,179,108,.24) / padding 18 18 14
                        背景 = 纯色 PANEL2（不再画渐变/网格纹理）
    .stat-icon.hero     46px 圆角 12 金色描边 + 金色底
    .stat-value.hero    mono 32/700
    .stat-chip          高 26 胶囊
    .stat-dist-bar      高 6 胶囊条，段色 online/starting/paused/offline
    .stat-hero-metrics  上方 1px 分隔线 + 三格，格间 1px 竖线
    .stat-metric-icon   32px 圆角 9 语义色底

背景保持纯色：不再用 `canvas_fx` 手绘径向渐变与网格纹理，避免过度装饰。
"""
from __future__ import annotations

import tkinter as tk

import customtkinter as ctk

import canvas_fx
from assets_path import hero_metric_icon_path, hero_total_icon_path
from theme import (AMBER, BLUE, DIST_TRACK, GOLD, GREEN, METRIC_RULE, MUTE,
                   PANEL2, RED, TEXT, VIOLET, font, metric_cell, mono, status_chip)
from viewmodels import HeroVM

# 分布条的段序（与 viewmodels.badge_for 的色调一一对应）
_STATE_ORDER = (("online", GREEN), ("starting", AMBER), ("offline", MUTE), ("pending", GOLD))

# .stat-hero 的描边 rgba(217,179,108,.24) 混在 PANEL2 上
_HERO_BORDER = "#2e2618"
# hero 圆角
_HERO_RADIUS = 14


def distribution_segments(hero: HeroVM) -> list[tuple[str, float]]:
    """按状态占比返回 [(状态, 比例)]，占比为 0 的状态不出现。总数为 0 时返回空表。"""
    counts = {
        "online": hero.online,
        "starting": hero.starting,
        "offline": hero.stopped,
        "pending": hero.pending,
    }
    if hero.total <= 0:
        return []
    return [(k, counts[k] / hero.total) for k, _c in _STATE_ORDER if counts[k] > 0]


class HeroPanel(ctk.CTkFrame):
    """顶部统计卡。宽度随父容器，高度随内容。"""

    def __init__(self, master, **kwargs) -> None:
        opts = {
            "fg_color": PANEL2,
            "border_width": 1,
            "border_color": _HERO_BORDER,
            "corner_radius": _HERO_RADIUS,
        }
        opts.update(kwargs)
        super().__init__(master, **opts)

        # 背景纹理画在最底层：canvas 必须先于内容控件创建，才在下面。
        self.canvas = ctk.CTkCanvas(self, bg=PANEL2, highlightthickness=0, bd=0)
        self.canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self.canvas._on_restore_redraw = self._redraw_texture
        self.canvas.bind("<Configure>", self._redraw_texture)

        # 缓存已绘制的尺寸，避免拖动窗口时反复重画上百个 item
        self._drawn_size: tuple[int, int] = (0, 0)

        self._build()

    # ---------------------------------------------------------------- 构建

    def _build(self) -> None:
        # —— 主行：左边总数，右边状态胶囊 ——
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(fill="x", padx=18, pady=(14, 0))

        left = ctk.CTkFrame(head, fg_color="transparent")
        left.pack(side="left")

        # .stat-icon.hero {width:46px;height:46px;border-radius:12px;
        #   border:1px solid rgba(217,179,108,.32);background:#d9b36c1f}
        icon_box = ctk.CTkFrame(
            left, fg_color="#282a2e", corner_radius=12, width=44, height=44,
            border_width=1, border_color="#4a4028",
        )
        icon_box.pack(side="left", padx=(0, 12))
        icon_box.pack_propagate(False)
        # 「服务器机箱」线性图标（assets/hero_total.png）。缺资源时退回 ▤ 字形。
        # 用普通 tkinter.Label + PhotoImage 而不是 CTkLabel：CTkImage 内部的
        # PhotoImage 挂在 tkinter._default_root 上（进程里第一个 Tk），多套
        # Tk 共存时会报 `image "pyimageNN" doesn't exist`。
        # 用 place 居中而不是 pack：贴了图之后控件尺寸由图片决定，pack 会
        # 把它顶到左上角；place 以 icon_box 为基准居中才稳。
        # width/height 不写死：Tk 的 label 贴图时按图片大小走，退回字形时
        # 按文字大小走，place 居中两种情况都对。
        self._total_icon = tk.Label(
            icon_box, bg="#282a2e", bd=0, highlightthickness=0,
        )
        self._total_icon.place(relx=0.5, rely=0.5, anchor="center")
        self._load_total_icon(self._total_icon)

        # 数字与标签同排：原来标签在数字正下方，窄容器里会折行，
        # 竖排也让「总数」和它的单位读起来脱节。改成「4 节点总数」一行，
        # 数字 28px、标签 12px 顶对齐基线。
        title_box = ctk.CTkFrame(left, fg_color="transparent")
        title_box.pack(side="left")
        title_row = ctk.CTkFrame(title_box, fg_color="transparent")
        title_row.pack(anchor="w")
        self._total_label = ctk.CTkLabel(
            title_row, text="0", text_color=TEXT, font=mono(28, "bold"),
            height=34, width=46, anchor="w",
        )
        self._total_label.pack(side="left")
        ctk.CTkLabel(
            title_row, text="节点总数", text_color=MUTE, font=font(12), height=34,
            anchor="w",
        ).pack(side="left", padx=(6, 0))

        # .stat-status-chips {display:flex;flex-wrap:wrap;gap:8px}
        chips = ctk.CTkFrame(head, fg_color="transparent")
        chips.pack(side="right")
        self._chips: dict[str, ctk.CTkFrame] = {}
        for key, label in (("online", "在线"), ("starting", "启动中"),
                           ("offline", "已停止"), ("pending", "待审核")):
            color = dict(_STATE_ORDER)[key]
            chip = status_chip(chips, label, color)
            chip.pack(side="left", padx=(8, 0))
            self._chips[key] = chip

        # —— 分布条 ——
        # .stat-dist-bar {height:6px;border-radius:999px;background:#94a3b81f;margin-top:16px}
        self._dist_frame = ctk.CTkFrame(self, fg_color=DIST_TRACK, corner_radius=3, height=6)
        self._dist_frame.pack(fill="x", padx=18, pady=(14, 0))
        self._dist_frame.pack_propagate(False)
        self._dist_segments: dict[str, ctk.CTkFrame] = {}
        for key, color in _STATE_ORDER:
            seg = ctk.CTkFrame(self._dist_frame, fg_color=color, corner_radius=3)
            self._dist_segments[key] = seg

        # —— 三个指标 ——
        # .stat-hero-metrics {margin-top:16px;padding-top:14px;
        #   border-top:1px solid rgba(148,163,184,.12)}
        sep = ctk.CTkFrame(self, fg_color=METRIC_RULE, height=1)
        sep.pack(fill="x", padx=18, pady=(13, 0))

        metrics = ctk.CTkFrame(self, fg_color="transparent")
        metrics.pack(fill="x", padx=18, pady=(11, 13))
        self._metrics: dict[str, ctk.CTkFrame] = {}
        # 指标语义跟着 viewmodels.HeroVM 走（参考稿的「今日信号/平均延迟」
        # 是它自己的业务数据，这里对应的是已连接/已鉴权/异常提醒）
        metric_specs = (
            ("connected_mt5", "已连接MT5", VIOLET, "◈", "connected"),
            ("authenticated", "已鉴权", BLUE, "◷", "authenticated"),
            # ⚠（U+26A0）在 Windows 上会被渲染成彩色 emoji，与其它单色字形
            # 割裂；用 ASCII 感叹号更稳，也更符合「纯文本符号」体系。
            ("alerts", "异常提醒", RED, "!", "alerts"),
        )
        for index, (key, label, color, glyph, icon_key) in enumerate(metric_specs):
            cell = metric_cell(metrics, "0", label, color, glyph=glyph,
                               icon_path=hero_metric_icon_path(icon_key))
            # .stat-metric {padding:0 12px}，首尾去掉外侧 padding
            cell.pack(side="left", expand=True, fill="x",
                      padx=(0 if index == 0 else 12, 0 if index == 2 else 12))
            self._metrics[key] = cell
            # .stat-metric + .stat-metric {border-left:1px solid rgba(148,163,184,.12)}
            if index:
                rule = ctk.CTkFrame(metrics, width=1, height=32, fg_color=METRIC_RULE,
                                    border_width=0)
                rule.pack(side="left", fill="y")

    # ---------------------------------------------------------------- 图标

    def _load_total_icon(self, label) -> None:
        """把「节点总数」图标贴上去。

        资源缺失或 Pillow 不可用时退回 ▤ 字形 —— 图标只是装饰，
        不能因为它让整张统计卡出不来。

        **必须显式指定 master**：`PIL.ImageTk.PhotoImage` 默认把 Tk 图片
        挂在 `tkinter._default_root` 上 —— 那是整个进程里第一个 Tk，不是
        本控件所属的解释器。测试里跑过多套 Tk 时会报
        `image "pyimageNN" doesn't exist`。这里固定到控件自己的解释器。
        """
        path = hero_total_icon_path()
        if path is None:
            label.configure(text="▤", fg=GOLD, font=font(19, "bold"))
            return
        try:
            from PIL import Image, ImageTk

            image = Image.open(path).convert("RGBA").resize((26, 26), Image.LANCZOS)
            photo = ImageTk.PhotoImage(image, master=label.winfo_toplevel())
            self._total_icon_photo = photo   # 保住引用，否则会被回收
            label.configure(image=photo, text="")
        except Exception:  # noqa: BLE001
            label.configure(text="▤", fg=GOLD, font=font(19, "bold"))

    # ---------------------------------------------------------------- 更新

    def update(self, hero: HeroVM) -> None:
        """就地更新统计数字。只改文案与位置，不重建控件。"""
        self._total_label.configure(text=str(hero.total))

        counts = {
            "online": hero.online,
            "starting": hero.starting,
            "offline": hero.stopped,
            "pending": hero.pending,
        }
        labels = {"online": "在线", "starting": "启动中",
                  "offline": "已停止", "pending": "待审核"}
        for key, chip in self._chips.items():
            chip.label.configure(text=f"{labels[key]} {counts[key]}")

        self._update_distribution(hero)

        values = {
            "connected_mt5": str(hero.connected_mt5),
            "authenticated": str(hero.authenticated),
            "alerts": str(hero.alerts),
        }
        for key, cell in self._metrics.items():
            cell.value_label.configure(text=values[key])

    def _update_distribution(self, hero: HeroVM) -> None:
        """按比例摆放各段。比例为 0 的段隐藏。"""
        segments = distribution_segments(hero)
        for key, _color in _STATE_ORDER:
            self._dist_segments[key].place_forget()
        offset = 0.0
        for key, ratio in segments:
            seg = self._dist_segments[key]
            seg.place(relx=offset, rely=0, relwidth=ratio, relheight=1)
            offset += ratio

    # ---------------------------------------------------------------- 纹理

    def _redraw_texture(self, _event=None) -> None:
        """重画 hero 背景：只铺纯色圆角底。

        早期版本在这里叠过径向渐变与网格纹理，现按需求改为纯色，
        只保留圆角处理（Canvas 本身是方角，需要补圆角外的页面底色）。

        最小化恢复后 CTkCanvas 内容会残影，app_ui 的残影修复流程会回调
        `_on_restore_redraw` 重画这里。
        """
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        if width <= 1 or height <= 1:
            return
        # 尺寸没变就不重画（<Configure> 在拖动窗口时会疯狂触发）
        if self._drawn_size == (width, height) and self.canvas.find_all():
            return
        self._drawn_size = (width, height)

        self.canvas.delete("all")

        # 先铺圆角底色，否则画布的方角会盖住 hero 的圆角
        canvas_fx.draw_rounded_base(self.canvas, width, height, _HERO_RADIUS, PANEL2)

        # 最后补四个角，把圆角外的方块补回底色
        canvas_fx.paint_corner_patches(self.canvas, width, height, _HERO_RADIUS,
                                        page_bg=self._page_bg())

    def _page_bg(self) -> str:
        """hero 所在页面的底色，用来补圆角外的区域。

        hero 被放在滚动容器里，直接按全局背景色补即可。
        """
        from theme import BG
        return BG
