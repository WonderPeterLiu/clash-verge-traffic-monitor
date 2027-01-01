# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成 macOS 菜单栏应用（onedir .app）。

在项目根目录执行：
    .appenv/bin/pyinstaller --noconfirm --clean packaging/menubar.spec

产物：
    dist/Clash 流量监控.app     可直接双击运行
"""
import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).parent  # noqa: F821  # SPECPATH 由 PyInstaller 注入
STATIC = ROOT / "clash_traffic_monitor" / "static"
APP_NAME = "Clash 流量监控"
APP_VERSION = re.search(
    r'^__version__ = "([^"]+)"',
    (ROOT / "clash_traffic_monitor" / "config.py").read_text(),
    re.M,
).group(1)
BUNDLE_ID = "local.clash-verge-traffic-monitor"
EXE_NAME = "clash-traffic-monitor-app"

hiddenimports = (
    collect_submodules("objc")
    + collect_submodules("AppKit")
    + collect_submodules("Foundation")
    + collect_submodules("WebKit")
)

datas = [
    (str(STATIC / "index.html"), "clash_traffic_monitor/static"),
    (str(STATIC / "app.icns"), "clash_traffic_monitor/static"),
    (str(STATIC / "menubar.png"), "clash_traffic_monitor/static"),
    (str(STATIC / "menubar@2x.png"), "clash_traffic_monitor/static"),
]

a = Analysis(
    [str(ROOT / "packaging" / "macos_app_entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "PIL", "numpy", "pytest", "matplotlib", "IPython"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=EXE_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=EXE_NAME,
)

app = BUNDLE(
    coll,
    name=f"{APP_NAME}.app",
    icon=str(STATIC / "app.icns"),
    bundle_identifier=BUNDLE_ID,
    version=APP_VERSION,
    info_plist={
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleShortVersionString": APP_VERSION,
        "CFBundleVersion": APP_VERSION,
        "LSUIElement": True,
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": True,
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        "NSHumanReadableCopyright": "本地流量监控工具",
    },
)
