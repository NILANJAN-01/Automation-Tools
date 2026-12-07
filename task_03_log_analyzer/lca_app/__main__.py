"""python -m lca_app [--workspace DIR] [--selftest]"""
import argparse
import os
import sys

if not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication  # noqa: E402

from lca_app.main_window import MainWindow  # noqa: E402


def selftest() -> int:
    """Open the window on a throw-away workspace and close it: checks a (packaged) build has
    everything the app needs. Exit code 0 means it worked."""
    import shutil
    import tempfile
    from PySide6.QtCore import QTimer
    d = tempfile.mkdtemp()
    try:
        app = QApplication.instance() or QApplication([sys.argv[0]])
        w = MainWindow(d)
        w.show()
        QTimer.singleShot(1500, app.quit)
        app.exec()
        w.runner.wait(10000)
        ok = w.tabs.count() == 3
        w.close()
        return 0 if ok else 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(prog="LogAnalyzer")
    ap.add_argument("--workspace", help="workspace folder (default: last used, or %%APPDATA%%/LogAnalyzer/workspace)")
    ap.add_argument("--selftest", action="store_true", help="open and close the window, exit 0 if it works")
    a, rest = ap.parse_known_args()
    if a.selftest:
        return selftest()
    app = QApplication([sys.argv[0]] + rest)
    app.setApplicationName("LogAnalyzer")
    w = MainWindow(a.workspace)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
