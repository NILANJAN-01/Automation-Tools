"""python -m lca_app [--workspace DIR]"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication  # noqa: E402

from lca_app.main_window import MainWindow  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(prog="lca_app")
    ap.add_argument("--workspace", help="workspace folder (default: last used, or %%APPDATA%%/LogAnalyzer/workspace)")
    a, rest = ap.parse_known_args()
    app = QApplication([sys.argv[0]] + rest)
    app.setApplicationName("LogAnalyzer")
    w = MainWindow(a.workspace)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
