# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules


project_root = Path(SPECPATH).resolve().parent
source_root = project_root / "src"
assets_root = project_root / "assets"
package_locales = source_root / "goh_mm" / "i18n" / "locales"
icon_path = assets_root / "icons" / "app.ico"
entry_point = source_root / "goh_mm" / "app.py"
cli_entry_point = source_root / "goh_mm" / "cli_entry.py"

qtawesome_datas = collect_data_files("qtawesome")
datas = [
    (str(assets_root), "assets"),
    (str(package_locales), "goh_mm/i18n/locales"),
    (str(project_root / "README.md"), "."),
    *qtawesome_datas,
]
hiddenimports = [
    'goh_mm_native',
    "PySide6.QtNetwork",
    "PySide6.QtSvg",
    *collect_submodules("py7zr"),
]
excludes = [
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DRender",
    "PySide6.QtBluetooth",
    "PySide6.QtCharts",
    "PySide6.QtConcurrent",
    "PySide6.QtDataVisualization",
    "PySide6.QtDesigner",
    "PySide6.QtGraphs",
    "PySide6.QtHelp",
    "PySide6.QtLocation",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtNfc",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtPositioning",
    "PySide6.QtPrintSupport",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuick3D",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickWidgets",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtSensors",
    "PySide6.QtSerialBus",
    "PySide6.QtSerialPort",
    "PySide6.QtSpatialAudio",
    "PySide6.QtSql",
    "PySide6.QtStateMachine",
    "PySide6.QtTest",
    "PySide6.QtTextToSpeech",
    "PySide6.QtUiTools",
    "PySide6.QtWebChannel",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebSockets",
    "PySide6.QtXml",
    "tkinter",
]

a = Analysis(
    [str(entry_point)],
    pathex=[str(source_root)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=1,
)
a.binaries = [
    entry
    for entry in a.binaries
    if Path(entry[0]).name.casefold() != "opengl32sw.dll"
]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GOH_Mod_Workbench",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(icon_path),
)

cli_a = Analysis(
    [str(cli_entry_point)],
    pathex=[str(source_root)],
    binaries=[],
    datas=[],
    hiddenimports=["goh_mm_native",*collect_submodules("py7zr")],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[*excludes, "PySide6", "shiboken6"],
    noarchive=False,
    optimize=1,
)
cli_pyz = PYZ(cli_a.pure)

cli_exe = EXE(
    cli_pyz,
    cli_a.scripts,
    [],
    exclude_binaries=True,
    name="GOH_Mod_Workbench_CLI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=str(icon_path),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    cli_exe,
    cli_a.binaries,
    cli_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="GOH_Mod_Workbench",
    contents_directory="_internal",
)
