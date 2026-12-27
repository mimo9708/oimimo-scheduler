# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['launcher.py'],
    pathex=[],
    binaries=[],
    datas=[('templates', 'templates'), ('static', 'static'), ('requirements.txt', '.')],
    hiddenimports=[
        'app', 'db', 'models', 'image_processor',
        # v1.5.1：services 业务逻辑层（app.py/db.py 顶层+惰性 import，显式列出防漏打包）
        'services', 'services.archive', 'services.duplicates', 'services.finance',
        'services.import_csv', 'services.migration', 'services.order_fill',
        'services.payment', 'services.preferences', 'services.query',
        'services.stage_flow', 'services.stats',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='oimimo',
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
    icon=['static\\logo.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='oimimo',
)
