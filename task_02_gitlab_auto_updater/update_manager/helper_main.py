"""Entry point of the ``updater_helper`` executable.

Usage (started by ``UpdateManager.install_and_restart``, never by users)::

    updater_helper --plan <data_dir>/state/swap_plan.json --log <data_dir>/logs/updater_helper.log

When running from source the app starts it as ``python -m update_manager.helper_main``.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from .swap import SwapPlan, run_swap


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="updater_helper")
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--log", type=Path)
    args = parser.parse_args(argv)

    handlers: list[logging.Handler] = []
    if args.log:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log, encoding="utf-8"))
    if sys.stderr is not None:  # windowed PyInstaller builds have no stderr
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers or [logging.NullHandler()],
    )
    log = logging.getLogger("updater_helper")

    # Our cwd must not be inside the folder we are about to rename.
    os.chdir(args.plan.resolve().parent)

    try:
        plan = SwapPlan.load(args.plan)
    except Exception:
        log.exception("Cannot read swap plan %s", args.plan)
        return 2
    log.info("Applying update %s -> %s in %s", plan.from_version, plan.to_version, plan.install_dir)
    try:
        result = run_swap(plan)
    except Exception:
        log.exception("Helper crashed")
        return 3
    finally:
        args.plan.unlink(missing_ok=True)
    return 0 if result["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
