# -*- mode: python ; coding: utf-8 -*-
# Bundles the Python backend into a folder that electron-builder copies into the app.
from PyInstaller.utils.hooks import collect_data_files

a = Analysis(
    ["server.py"],
    datas=[
        ("templates", "templates"),
        ("static", "static"),
        ("translations.json", "."),
    ] + collect_data_files("tzdata"),
    hiddenimports=["tzdata"],
    excludes=["tkinter"],
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    exclude_binaries=True,
    name="sharefolio-backend",
    upx=False,
    # Electron reads the port from stdout, which windowed executables don't have
    # on Windows. Electron hides the console window.
    console=True,
)

coll = COLLECT(exe, a.binaries, a.datas, upx=False, name="sharefolio-backend")
