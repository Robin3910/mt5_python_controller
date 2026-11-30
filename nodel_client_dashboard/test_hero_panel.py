"""hero 统计卡：分布比例、零实例不崩、更新不重建控件。"""
from __future__ import annotations

import tkinter as tk

import pytest

from viewmodels import HeroVM


def test_distribution_segments_zero_total_is_empty():
    from hero_panel import distribution_segments
    hero = HeroVM(0, 0, 0, 0, 0, 0, 0, 0)
    assert distribution_segments(hero) == []


def test_distribution_segments_sum_to_one():
    from hero_panel import distribution_segments
    hero = HeroVM(5, 3, 1, 0, 1, 3, 2, 0)
    segs = distribution_segments(hero)
    assert abs(sum(ratio for _c, ratio in segs) - 1.0) < 1e-9
    assert dict(segs)["online"] == pytest.approx(0.6)


def test_distribution_skips_zero_count_states():
    from hero_panel import distribution_segments
    hero = HeroVM(4, 2, 0, 2, 0, 0, 0, 0)
    segs = dict(distribution_segments(hero))
    assert "starting" not in segs
    assert "pending" not in segs


def test_hero_panel_updates_in_place():
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    root.withdraw()
    from hero_panel import HeroPanel
    panel = HeroPanel(root)
    first = panel._total_label
    panel.update(HeroVM(5, 3, 1, 1, 0, 3, 2, 0))
    assert panel._total_label is first          # 未重建
    assert "5" in panel._total_label.cget("text")
    root.destroy()


def test_hero_panel_shows_zero_total_without_crash():
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    root.withdraw()
    from hero_panel import HeroPanel
    panel = HeroPanel(root)
    panel.update(HeroVM(0, 0, 0, 0, 0, 0, 0, 0))
    assert "0" in panel._total_label.cget("text")
    root.destroy()


def test_status_chip_has_dot_and_label():
    """`.stat-chip` 结构：7px 圆点 + 文字。"""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    root.withdraw()
    import theme
    chip = theme.status_chip(root, "在线 3", theme.GREEN)
    assert chip.dot.cget("width") == 7
    assert chip.dot.cget("fg_color") == theme.GREEN
    assert chip.label.cget("text") == "在线 3"
    assert chip.label.cget("text_color") == theme.GREEN
    root.destroy()


def test_hero_chips_update_text_in_place():
    """更新胶囊只改文字，不重建控件。"""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    root.withdraw()
    from hero_panel import HeroPanel
    panel = HeroPanel(root)
    chip = panel._chips["online"]
    label = chip.label
    panel.update(HeroVM(5, 3, 1, 1, 0, 3, 2, 0))
    assert panel._chips["online"] is chip
    assert panel._chips["online"].label is label
    assert label.cget("text") == "在线 3"
    root.destroy()


def test_hero_metric_labels_match_viewmodel_semantics():
    """三个指标分别对应 connected_mt5 / authenticated / alerts。"""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    root.withdraw()
    from hero_panel import HeroPanel
    panel = HeroPanel(root)
    assert set(panel._metrics) == {"connected_mt5", "authenticated", "alerts"}
    root.destroy()


def test_hero_canvas_redraw_is_idempotent():
    """重复重画不应无限增加 Canvas item（拖动窗口时会被频繁触发）。"""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    root.withdraw()
    from hero_panel import HeroPanel
    panel = HeroPanel(root)
    root.update_idletasks()
    panel._redraw_texture()
    first = len(panel.canvas.find_all())
    panel._redraw_texture()
    assert len(panel.canvas.find_all()) == first
    root.destroy()


def test_hero_total_icon_asset_exists_and_is_used():
    """「节点总数」图标用 assets/hero_total.png，且确实贴到了控件上。"""
    from assets_path import hero_total_icon_path

    path = hero_total_icon_path()
    assert path is not None, "缺少 assets/hero_total.png"
    assert path.is_file()

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    root.withdraw()
    from hero_panel import HeroPanel
    panel = HeroPanel(root)
    # 图标资源在位时应贴图（没有文字兜底）
    assert panel._total_icon.cget("image") is not None
    assert not panel._total_icon.cget("text")
    root.destroy()


def test_hero_total_icon_survives_multiple_tk_interpreters():
    """多套 Tk 共存时图标仍要贴得上。

    `PIL.ImageTk.PhotoImage` 默认挂在 `tkinter._default_root`（进程里第一个
    Tk）上；第二个 Tk 属于另一个解释器，会报 `image "pyimageNN" doesn't
    exist`。图标必须固定到控件自己的解释器。
    """
    try:
        first = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    first.withdraw()
    from hero_panel import HeroPanel
    HeroPanel(first)          # 第一个 Tk 成为 _default_root
    first.destroy()

    second = tk.Tk()
    second.withdraw()
    panel = HeroPanel(second)
    assert panel._total_icon.cget("image") is not None, "第二个 Tk 下图标没贴上"
    assert not panel._total_icon.cget("text")
    second.destroy()


def test_hero_total_icon_falls_back_to_glyph_when_asset_missing(monkeypatch):
    """图标资源缺失时退回 ▤ 字形，不能让整张统计卡出不来。"""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"当前环境无法创建 Tk：{exc}")
    root.withdraw()
    import hero_panel
    monkeypatch.setattr(hero_panel, "hero_total_icon_path", lambda: None)
    panel = hero_panel.HeroPanel(root)
    assert panel._total_icon.cget("text") == "▤"
    root.destroy()
