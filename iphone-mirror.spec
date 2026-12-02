# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec v2 — FIXED entry point
# Old bug: Analysis pointed at iphone_mirror/__main__.py directly.
# That file uses relative imports, so the exe crashed on start with:
#   ImportError: attempted relative import with no known parent package
# Fix: entry is main.py at the repo root, which does
#   from iphone_mirror.__main__ import main
# exactly like `python -m iphone_mirror`.
# Build on Windows PC only.
# Output: dist/4LE Mirror/4LE Mirror.exe (onedir, windowed, no console)

block_cipher = None

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('iphone_mirror/icon.ico', 'iphone_mirror'),
        ('licenses', 'licenses'),
    ],
    hiddenimports=[
        'iphone_mirror',
        'iphone_mirror.__main__',
        'iphone_mirror.airplay',
        'iphone_mirror.audio',
        'iphone_mirror.config',
        'iphone_mirror.control',
        'iphone_mirror.discovery',
        'iphone_mirror.fairplay',
        'iphone_mirror.fairplay.playfair',
                'iphone_mirror.killswitch',
        'iphone_mirror.net',
        'iphone_mirror.pairing',
        'iphone_mirror.recorder',
        'iphone_mirror.record_ui',
        'iphone_mirror.settings_ui',
        'iphone_mirror.ui',
        'iphone_mirror.video',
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
    name='4LE Mirror',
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
    name='4LE Mirror',
)
