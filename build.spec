# -*- mode: python ; coding: utf-8 -*-
import os

try:
    SPEC_DIR = SPECPATH  # PyInstaller 注入：spec 文件所在目录
except NameError:
    SPEC_DIR = os.getcwd()

datas = [
    (os.path.join(SPEC_DIR, "export_engine.py"), "."),
    (os.path.join(SPEC_DIR, "fonts"), "fonts"),
]
# Windows cadcraft-cli.exe（由 CI 下载放到 vendor/）
_cc = os.path.join(SPEC_DIR, "vendor", "cadcraft-cli.exe")
if os.path.isfile(_cc):
    datas.append((_cc, "vendor"))
# ODA File Converter 整个目录（由 CI  Install后拷贝）
_oda = os.path.join(SPEC_DIR, "oda")
if os.path.isdir(_oda) and os.listdir(_oda):
    datas.append((_oda, "oda"))

a = Analysis(
    ["win_gui.py"],
    pathex=[SPEC_DIR],
    binaries=[],
    datas=datas,
    hiddenimports=["ezdxf", "fitz", "PIL"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="CAD图纸批量导出",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,           # 隐藏控制台窗口（GUI 程序）
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(SPEC_DIR, "app.ico") if os.path.isfile(os.path.join(SPEC_DIR, "app.ico")) else None,
)
