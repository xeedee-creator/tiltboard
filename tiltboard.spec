# -*- mode: python ; coding: utf-8 -*-


from PyInstaller.utils.hooks import collect_all

# pymediainfo: media/image metadata line on cards (MediaInfo.dll rides along)
_d, _b, _h = collect_all('pymediainfo')

a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=_b,
    datas=[('styles', 'styles'), ('libs', 'libs'), ('config.json', 'bundled'), ('app.ico', '.')] + _d,
    # styles/libs/config bundle inside the .exe; libs = card-preview parsers
    # (pdf.js, mammoth, marked, xlsx, rtfjs); a local folder of each name wins.
    hiddenimports=_h,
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
    a.binaries,
    a.datas,
    [],
    name='tiltboard',
    icon='app.ico',  # v1.27.0
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
