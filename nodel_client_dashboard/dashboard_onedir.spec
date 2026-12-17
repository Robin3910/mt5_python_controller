# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec — onedir 版本（GUI）。

与 `dashboard.spec`（onefile）并存，互不影响。onedir 只在启动时解包一次，
之后直接运行，不会每次启动都在 %TEMP% 里展开一个 _MEI 目录。

产物：dist_onedir\\亿点点 • 交易\\亿点点 • 交易.exe（同目录下还有 _internal\\）
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

block_cipher = None

datas: list = []
_logo = Path("logo.ico")
_manifest = Path("app.manifest")
if _logo.is_file():
    datas.append((str(_logo.resolve()), "."))
# 面板图标
_assets = Path("assets")
if _assets.is_dir():
    for _asset in sorted(_assets.iterdir()):
        if _asset.is_file():
            datas.append((str(_asset.resolve()), "assets"))
binaries: list = []
hiddenimports: list = [
    # 打包前由 build_version.py stamp 生成；version.py 在 try 里导入，缺它只会回落到数字版本号
    "_build_info",
    "customtkinter",
    "pystray",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
]

try:
    pkg_datas, pkg_binaries, pkg_hidden = collect_all("customtkinter")
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden
except Exception:
    pass

for pkg in ("pystray", "PIL", "MetaTrader5"):
    try:
        pkg_datas, pkg_binaries, pkg_hidden = collect_all(pkg)
        datas += pkg_datas
        binaries += pkg_binaries
        hiddenimports += pkg_hidden
    except Exception:
        pass

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="亿点点 • 交易",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(_logo.resolve()) if _logo.is_file() else None,
    # 进程一启动就是 Per-Monitor。清单缺失时，125%/150% 会把整窗当位图拉伸。
    manifest=str(_manifest.resolve()) if _manifest.is_file() else None,
    uac_admin=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="亿点点 • 交易",
)
