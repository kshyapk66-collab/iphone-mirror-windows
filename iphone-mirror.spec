# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for iPhone Mirror for Windows (0xCodez/iphone-mirror-windows)
# Entry: python -m iphone_mirror  -> iphone_mirror/__main__.py
# Build on Windows PC only. Do not build on Linux.
# Usage on PC: build-exe.bat
# Output: dist/iPhoneMirror/iPhoneMirror.exe (onedir, windowed, no console)

block_cipher = None

a = Analysis(
    ['iphone_mirror/__main__.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('iphone_mirror/icon.ico', 'iphone_mirror'),
        ('licenses', 'licenses'),
    ],
    hiddenimports=[
        'PySide6.QtCore',
        'PySide6.QtGui',
        'PySide6.QtWidgets',
        'av',
        'av.audio',
        'av.video',
        'zeroconf',
        'cryptography',
        'numpy',
        'sounddevice',
        'pymobiledevice3',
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
    name='iPhoneMirror',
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
    icon='iphone_mirror/icon.ico',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='iPhoneMirror',
)
