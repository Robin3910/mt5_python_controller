"""主题 token 与控件工厂：新色板、圆角、金色主按钮。"""
from __future__ import annotations

import tkinter as tk

import customtkinter as ctk
import pytest

import theme


@pytest.fixture
def root():
    try:
        r = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    r.withdraw()
    yield r
    r.destroy()


def test_palette_values():
    assert theme.BG == "#0a0e17"
    assert theme.PANEL == "#101826"
    assert theme.PANEL2 == "#151f31"
    assert theme.LINE == "#1e2a3d"
    assert theme.GOLD == "#d9b36c"
    assert theme.GOLD_STRONG == "#e9c98a"
    assert theme.ON_GOLD == "#101826"
    assert theme.GREEN == "#2fd381"
    assert theme.AMBER == "#f2b84b"
    assert theme.RED == "#f2645f"
    assert theme.TEXT == "#e8ecf4"
    assert theme.DIM == "#8b96ab"
    # MUTE 提亮过：#5a6a82 在 PANEL2 上只有 3.0:1，低于 WCAG AA 的 4.5:1
    assert theme.MUTE == "#7d8fa8"


def test_all_colors_are_tk_compatible():
    """Tk 不认 8 位十六进制和 rgba()，所有颜色令牌必须是 6 位 #rrggbb。"""
    import re

    pattern = re.compile(r"^#[0-9a-fA-F]{6}$")
    for name in dir(theme):
        if name.startswith("_"):
            continue
        value = getattr(theme, name)
        if isinstance(value, str) and value.startswith("#"):
            assert pattern.match(value), f"{name}={value} 不是 Tk 能识别的颜色"


def test_legacy_names_are_aliases():
    """旧名保留且指向新色板，避免 11 个 import 点同时改。"""
    assert theme.BG_ELEVATED == theme.PANEL2
    assert theme.GLASS == theme.PANEL
    assert theme.GLASS_SOFT == theme.PANEL2
    assert theme.GLASS_BORDER == theme.LINE
    assert theme.GLASS_BORDER_ACTIVE == theme.GOLD
    assert theme.ACCENT == theme.GOLD
    assert theme.CYAN == theme.BLUE
    assert theme.TEXT_MUTED == theme.DIM
    assert theme.TEXT_DIM == theme.MUTE
    assert theme.DANGER == theme.RED
    assert theme.WARNING == theme.AMBER
    assert theme.OK == theme.GREEN
    assert theme.DEAD == theme.MUTE


def test_primary_btn_is_gold(root):
    btn = theme.primary_btn(root, "启动")
    assert btn.cget("fg_color") == theme.GOLD
    assert btn.cget("text_color") == theme.ON_GOLD
    assert btn.cget("corner_radius") == 6


def test_ghost_btn_is_transparent_with_line_border(root):
    btn = theme.ghost_btn(root, "退出登录")
    assert btn.cget("fg_color") == "transparent"
    assert btn.cget("border_color") == theme.LINE


def test_glass_card_radius_is_8(root):
    """`.panel-card` 的圆角是 8px（参考稿 CSS 实测）。"""
    card = theme.glass_card(root)
    assert card.cget("corner_radius") == 8
    assert card.cget("fg_color") == theme.PANEL
    assert card.cget("border_color") == theme.LINE


def test_badge_and_cells_build(root):
    b = theme.badge(root, "运行中", theme.GREEN)
    assert b.cget("text_color") == theme.GREEN
    cell = theme.info_cell(root, "连接MT5", "已连接", True)
    assert cell.winfo_exists()
    assert cell.value_label.cget("text") == "已连接"
    m = theme.metric_cell(root, "3", "已连接MT5", theme.BLUE)
    assert m.winfo_exists()


def test_health_color_uses_new_semantics():
    assert theme.health_color("ok", True) == theme.GREEN
    assert theme.health_color("error", True) == theme.RED
    assert theme.health_color("starting", True) == theme.AMBER
    assert theme.health_color("ok", False) == theme.MUTE


# —— 可访问性：正文对比度不低于 WCAG AA 的 4.5:1 ——

def _relative_luminance(color: str) -> float:
    """WCAG 2.x 相对亮度。"""
    value = color.lstrip("#")
    channels = [int(value[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    channels = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
        for c in channels
    ]
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(fg: str, bg: str) -> float:
    """WCAG 对比度。"""
    l1, l2 = sorted(
        [_relative_luminance(fg), _relative_luminance(bg)], reverse=True
    )
    return (l1 + 0.05) / (l2 + 0.05)


@pytest.mark.parametrize("fg", [
    theme.TEXT, theme.DIM, theme.MUTE,
    theme.GOLD, theme.GREEN, theme.AMBER, theme.RED, theme.BLUE, theme.VIOLET,
])
@pytest.mark.parametrize("bg", [theme.BG, theme.PANEL, theme.PANEL2])
def test_text_colors_meet_wcag_aa(fg, bg):
    """正文级文字在三种底色上都要达到 4.5:1。

    MUTE 曾是 #5a6a82，在 PANEL2 上只有 3.0:1，小字（节点总数、指标标签）
    几乎读不出来；提亮到 #7d8fa8 后回到 5.0:1。此测试锁住这个下限。
    """
    assert _contrast(fg, bg) >= 4.5, f"{fg} on {bg} = {_contrast(fg, bg):.2f}:1"


def test_on_gold_text_is_readable_on_gold():
    """金色底上的文字用 ON_GOLD（深色），不能反过来用浅色。"""
    assert _contrast(theme.ON_GOLD, theme.GOLD) >= 4.5


def test_choose_family_prefers_first_installed_cjk_face():
    available = {"Segoe UI", "Consolas", "Microsoft YaHei UI", "等线"}
    assert theme.choose_family(theme.UI_FONT_CANDIDATES, available, "Segoe UI") == "Microsoft YaHei UI"


def test_choose_family_falls_back_when_nothing_matches():
    assert theme.choose_family(theme.UI_FONT_CANDIDATES, set(), "Segoe UI") == "Segoe UI"


def test_ui_font_is_not_synthetic_semibold(root):
    """粗体必须落在自带汉字的字体上，不能叠 Segoe UI Semibold 的合成加粗。"""
    import tkinter.font as tkfont

    theme._family_cache.clear()
    expected = theme.choose_family(
        theme.UI_FONT_CANDIDATES, set(tkfont.families()), "Segoe UI"
    )
    regular = theme.font(13)
    bold = theme.font(15, "bold")
    assert regular.cget("family") == expected
    assert bold.cget("family") == expected
    assert bold.cget("weight") == "bold"
    assert "Semibold" not in str(bold.cget("family"))
    assert theme.mono(11).cget("family") == expected


def test_apply_theme_replaces_roboto_default(root):
    """没指定 font 的控件会用主题默认字体。Roboto 在 Windows 上会整段变成宋体。"""
    theme._family_cache.clear()
    theme.apply_theme()
    assert ctk.ThemeManager.theme["CTkFont"]["family"] == theme.ui_family()
    assert ctk.ThemeManager.theme["CTkFont"]["family"] != "Roboto"
