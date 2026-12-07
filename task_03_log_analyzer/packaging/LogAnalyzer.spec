# PyInstaller spec: one folder, two programs sharing one runtime.
#
#   dist/LogAnalyzer/LogAnalyzer.exe   desktop app (no console window)
#   dist/LogAnalyzer/lca.exe           command line (index, analyze, capture, rca, doctor, ...)
#   dist/LogAnalyzer/_internal/        Python, Qt, the lca packages, remem.exe (Rust memory engine)
#
# Build with packaging/build.ps1, which builds remem.exe first. Without remem.exe the build
# still works and the app uses its Python memory engine.
import os

here = os.path.dirname(os.path.abspath(SPECPATH))
remem = os.path.join(here, "remem", "target", "release", "remem.exe")
binaries = [(remem, ".")] if os.path.isfile(remem) else []
if not binaries:
    print("WARNING: remem.exe not built; the package will use the Python memory engine")
datas = [(os.path.join(here, "lca", "profiles"), os.path.join("lca", "profiles"))]
# Detectors register themselves on import; list them so nothing is left out.
hidden = ["lca.detectors.generic", "lca.detectors.component", "lca.detectors.automotive", "lca.detectors.processes"]
excludes = ["tkinter", "unittest.mock", "pydoc_data", "PySide6.QtNetwork", "PySide6.QtQml", "PySide6.QtQuick",
            "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtOpenGL", "PySide6.QtSvg", "PySide6.QtPdf"]


def analysis(script):
    return Analysis([os.path.join(here, "packaging", script)], pathex=[here], binaries=binaries, datas=datas,
                    hiddenimports=hidden, excludes=excludes, noarchive=False)


gui = analysis("gui_main.py")
cli = analysis("cli_main.py")
gui_exe = EXE(PYZ(gui.pure), gui.scripts, [], exclude_binaries=True, name="LogAnalyzer", console=False,
              version=os.path.join(here, "packaging", "version_info.txt"))
cli_exe = EXE(PYZ(cli.pure), cli.scripts, [], exclude_binaries=True, name="lca", console=True,
              version=os.path.join(here, "packaging", "version_info.txt"))
COLLECT(gui_exe, gui.binaries, gui.datas, cli_exe, cli.binaries, cli.datas, name="LogAnalyzer")
