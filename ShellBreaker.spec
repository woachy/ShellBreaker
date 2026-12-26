# -*- mode: python ; coding: utf-8 -*-
import os
import re
import sys
from pathlib import Path

_spec_root = Path(globals().get('SPECPATH', os.getcwd())).resolve()
if str(_spec_root) not in sys.path:
    sys.path.insert(0, str(_spec_root))

from core.version import APP_NAME, DISPLAY_NAME, __version__

_assets_bin_dir = Path('assets/bin')
_assets_bin_datas = (
    [
        (str(p), 'assets/bin')
        for p in sorted(_assets_bin_dir.iterdir())
        if p.is_file() and p.name.lower() != '7za.exe'
    ]
    if _assets_bin_dir.is_dir()
    else []
)

# 严禁排除 PySide6.QtNetwork（SingleInstanceBridge 强依赖 QLocalServer/QLocalSocket）
_EXCLUDES = [
    'PySide6.QtQuick',
    'PySide6.QtQuickWidgets',
    'PySide6.QtQml',
    'PySide6.QtPdf',
    'PySide6.QtPdfWidgets',
    'PySide6.QtSvg',
    'PySide6.QtSvgWidgets',
    'PySide6.QtOpenGL',
    'PySide6.QtOpenGLWidgets',
    'PySide6.QtVirtualKeyboard',
    'PySide6.QtMultimedia',
    'PySide6.QtWebEngineCore',
    'PySide6.QtWebEngineWidgets',
    'PySide6.Qt3DCore',
    'PySide6.QtTest',
    'tkinter',
]

_DROP_BINARY_NAMES = frozenset({
    'opengl32sw.dll',
    'd3dcompiler_47.dll',
    # 剔除因 qpdf/qsvg/qtvirtualkeyboard 插件传递拉入的孤儿 Qt6 模块 DLL（Qt6Core/Gui/Widgets/Network 均不依赖）
    'qt6quick.dll',
    'qt6pdf.dll',
    'qt6qml.dll',
    'qt6qmlmeta.dll',
    'qt6qmlmodels.dll',
    'qt6qmlworkerscript.dll',
    'qt6opengl.dll',
    'qt6svg.dll',
    'qt6virtualkeyboard.dll',
})

_DROP_IMAGE_PLUGIN_STEMS = frozenset({
    'qpdf',
    'qwebp',
    'qtiff',
    'qicns',
    'qtga',
    'qwbmp',
    'qsvg',
    'qsvgicon',
})

_KEEP_QT_TRANSLATION_STEMS = frozenset({
    'qtbase_zh_cn',
    'qt_zh_cn',
    'qtbase_en',
    'qt_en',
})


def _should_keep_bundle_entry(entry) -> bool:
    dest = str(entry[0]).replace('\\', '/')
    src = str(entry[1]).replace('\\', '/') if len(entry) > 1 else ''
    dest_low = dest.lower()
    src_low = src.lower()

    name = Path(dest_low).name
    stem = Path(dest_low).stem

    if name in _DROP_BINARY_NAMES:
        return False
    if stem in _DROP_IMAGE_PLUGIN_STEMS:
        return False
    if stem.startswith('qtvirtualkeyboard') or '/virtualkeyboard/' in dest_low or '/virtualkeyboard/' in src_low:
        return False
    if (
        ('pyside6/translations/' in dest_low or 'pyside6/translations/' in src_low)
        and dest_low.endswith('.qm')
    ):
        return stem in _KEEP_QT_TRANSLATION_STEMS
    return True


def _build_version_info():
    nums = [int(n) for n in re.findall(r'\d+', str(__version__ or '0'))[:4]]
    while len(nums) < 4:
        nums.append(0)
    ver_quad = (nums[0], nums[1], nums[2], nums[3])
    product_title = f'{APP_NAME} ({DISPLAY_NAME})'

    try:
        from PyInstaller.utils.win32.versioninfo import (
            FixedFileInfo,
            StringFileInfo,
            StringStruct,
            StringTable,
            VarFileInfo,
            VarStruct,
            VSVersionInfo,
        )
    except Exception:
        return None

    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=ver_quad,
            prodvers=ver_quad,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        '040904B0',
                        [
                            StringStruct('CompanyName', APP_NAME),
                            StringStruct('FileDescription', product_title),
                            StringStruct('FileVersion', __version__),
                            StringStruct('InternalName', APP_NAME),
                            StringStruct('OriginalFilename', f'{APP_NAME}.exe'),
                            StringStruct('ProductName', product_title),
                            StringStruct('ProductVersion', __version__),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct('Translation', [1033, 1200])]),
        ],
    )


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('assets/app_icon.png', 'assets'),
        ('assets/app_icon.ico', 'assets'),
    ] + _assets_bin_datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=['scripts/pyi_update_restart.py'],
    excludes=_EXCLUDES,
    noarchive=False,
    optimize=0,
)

a.binaries = [entry for entry in a.binaries if _should_keep_bundle_entry(entry)]
a.datas = [entry for entry in a.datas if _should_keep_bundle_entry(entry)]

pyz = PYZ(a.pure)
_version_info = _build_version_info()

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ShellBreaker',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/app_icon.ico',
    version=_version_info,
)
