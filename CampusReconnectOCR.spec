# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

tmp = collect_all("ddddocr")
a = Analysis(
    ["campus_ocr_extension.py"],
    pathex=[],
    binaries=tmp[1],
    datas=tmp[0],
    hiddenimports=tmp[2],
    hookspath=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="CampusReconnectOCR",
          console=True, upx=True)
