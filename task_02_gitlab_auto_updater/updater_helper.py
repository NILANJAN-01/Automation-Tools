"""PyInstaller entry script for the helper executable.

Build (one-file, no console window):

    pyinstaller --onefile --noconsole --name updater_helper updater_helper.py

then copy ``dist/updater_helper(.exe)`` into the app's onedir folder next to
the main executable. See ``packaging/`` and README.md.
"""

import sys

from update_manager.helper_main import main

if __name__ == "__main__":
    sys.exit(main())
