# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec for LocalTTSBridge."""

from pathlib import Path

block_cipher = None
repo_root = Path(SPECPATH)

a = Analysis(
    [str(repo_root / "tray_app.py")],
    pathex=[str(repo_root)],
    binaries=[],
    datas=[
        (str(repo_root / "assets" / "icon.png"), "assets"),
        (str(repo_root / "assets" / "icon.ico"), "assets"),
    ],
    hiddenimports=[
        "pystray._win32",
        "PIL._tkinter_finder",
    ],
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
    name="LocalTTSBridge",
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
    icon=str(repo_root / "assets" / "icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="LocalTTSBridge",
)
