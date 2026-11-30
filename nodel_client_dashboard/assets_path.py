"""打包资源路径解析。

onefile 打包后资源在 `sys._MEIPASS`，开发时在包目录。两处都要找得到
`assets/logo.jpg`（顶栏与登录页的圆形 logo）与 hero 用的几张图标
（`assets/hero_total.png` 等）。
"""
from __future__ import annotations

import sys
from pathlib import Path

# 顶栏 / 登录页共用的圆形 logo
LOGO_FILENAME = "logo.jpg"
# hero「节点总数」图标（服务器机箱线性图标，金色）
HERO_TOTAL_ICON_FILENAME = "hero_total.png"
ASSETS_DIRNAME = "assets"

# hero 底部三个指标的图标：异常提醒 / 已鉴权 / 已连接MT5
HERO_METRIC_ICON_FILENAMES = {
    "alerts": "hero_alerts.png",
    "authenticated": "hero_authenticated.png",
    "connected": "hero_connected.png",
}


def bundle_dir() -> Path:
    """打包资源根目录：onefile 在 `_MEIPASS`，开发时在本包目录。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent


def asset_path(*parts: str) -> Path | None:
    """按相对路径取资源；找不到返回 None（调用方负责降级）。"""
    candidate = bundle_dir().joinpath(*parts)
    return candidate if candidate.is_file() else None


def logo_path() -> Path | None:
    """圆形 logo 图片路径。"""
    return asset_path(ASSETS_DIRNAME, LOGO_FILENAME)


def hero_total_icon_path() -> Path | None:
    """hero「节点总数」图标路径（assets/hero_total.png）。"""
    return asset_path(ASSETS_DIRNAME, HERO_TOTAL_ICON_FILENAME)


def hero_metric_icon_path(key: str) -> Path | None:
    """hero 底部指标图标路径。

    key 取 `HERO_METRIC_ICON_FILENAMES` 的键：alerts / authenticated /
    connected。找不到资源返回 None（调用方负责降级）。
    """
    filename = HERO_METRIC_ICON_FILENAMES.get(key)
    if filename is None:
        return None
    return asset_path(ASSETS_DIRNAME, filename)
