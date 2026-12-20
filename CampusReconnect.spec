# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 构建配置（F22）。

- 嵌入 Windows 版本资源（版本 + 源码 commit），使 exe 可对照源码；
- 依赖 ``tools/build_info.py`` 生成版本文件，避免版本号出现第二来源。
"""
import os
import sys

from PyInstaller.utils.hooks import collect_all

# 从 spec 所在目录向上找到项目根（含 campus_core.py），避免依赖调用时的 cwd。
_SPEC_DIR = os.path.abspath(SPECPATH or ".")
while _SPEC_DIR and not os.path.exists(os.path.join(_SPEC_DIR, "campus_core.py")):
    _parent = os.path.dirname(_SPEC_DIR)
    if _parent == _SPEC_DIR:
        break
    _SPEC_DIR = _parent
if _SPEC_DIR not in sys.path:
    sys.path.insert(0, _SPEC_DIR)

from tools import build_info  # noqa: E402
from tools.pyinstaller_assets import filter_optional_assets  # noqa: E402

_version_file = build_info.write_version_file(
    os.path.join(_SPEC_DIR, "build", "version_info.txt"))
print("CampusReconnect version file:", _version_file)
is_onedir = os.environ.get("CAMPUSRECONNECT_ONEDIR") == "1"

datas = []
binaries = []
hiddenimports = ['pystray._win32',
                 # Qt 主窗口只用 Core/Gui/Widgets；平台插件 qwindows 由
                 # PyInstaller 的 PySide6 hook 收集。
                 'PySide6.QtCore', 'PySide6.QtGui', 'PySide6.QtWidgets']
tmp_ret = collect_all('keyring')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pystray')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

if os.environ.get("CAMPUSRECONNECT_WITH_OCR") == "1":
    tmp_ret = collect_all('ddddocr')
    datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
datas, binaries = filter_optional_assets(datas, binaries)


a = Analysis(
    ['campus_reconnect_tray.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 未使用的 Qt 模块不进安装包（界面只用 Core/Gui/Widgets）。
        'PySide6.Qt3DCore', 'PySide6.QtBluetooth', 'PySide6.QtCharts',
        'PySide6.QtDataVisualization', 'PySide6.QtDesigner',
        'PySide6.QtMultimedia', 'PySide6.QtPdf', 'PySide6.QtPositioning',
        'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtSensors',
        'PySide6.QtSerialPort', 'PySide6.QtSql', 'PySide6.QtTest',
        'PySide6.QtWebChannel', 'PySide6.QtWebEngineCore',
        'PySide6.QtWebEngineWidgets', 'PySide6.QtWebSockets',
        # OCR is a separate on-demand executable. Do not pull its native stack
        # into the network assistant.
        'ddddocr', 'onnxruntime', 'cv2', 'numpy',
    ],
    noarchive=False,
    optimize=0,
)
a.datas, a.binaries = filter_optional_assets(a.datas, a.binaries)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [] if is_onedir else a.binaries,
    [] if is_onedir else a.datas,
    [],
    name='CampusReconnect',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=not is_onedir,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=_version_file,
    exclude_binaries=is_onedir,
)

if is_onedir:
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name='CampusReconnect',
    )
