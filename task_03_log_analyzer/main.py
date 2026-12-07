"""LogAnalyzer entry point.

    python main.py                      desktop app (PySide6)
    python main.py app [--workspace W]  desktop app with a given workspace folder
    python main.py <command> ...        command line: index, baseline, capture, ingest, analyze,
                                        sync, rca, search (python main.py --help)
"""
import sys


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] == "app":
        from lca_app.__main__ import main as app_main
        sys.argv = [sys.argv[0]] + args[1:]
        return app_main()
    from lca.cli import main as cli_main
    return cli_main(args)


if __name__ == "__main__":
    sys.exit(main())
