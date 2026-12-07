"""Command line: index, baseline, capture, analyze.

    python -m lca index    --profile aosp --out packs/
    python -m lca index    --component MyService --src path/to/src --out packs/
    python -m lca baseline --pack packs/MyService.json healthy1.txt healthy2.txt
    python -m lca capture  --out session/ [--serial X] [--duration 600] [--buffer-size 16M]
    python -m lca analyze  INPUT --packs packs/ [--format text|json|html] [-o report.html]

INPUT is a plain logcat file, a bug report (.zip or .txt) or a capture session folder.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
from typing import List

from .analyze import analyze, learn_baseline
from .core.pack import KnowledgePack
from .core.plugins import ComponentSpec, load_profile
from .explainer.explain import Explainer
from .indexer.build import build_pack
from .report import render


def _err(msg: str) -> None:
    sys.stderr.write("lca: %s\n" % msg)


def _load_packs(paths: List[str]) -> List[KnowledgePack]:
    files = []
    for p in paths or []:
        files.extend(sorted(glob.glob(os.path.join(p, "*.json"))) if os.path.isdir(p) else [p])
    return [KnowledgePack.load(f) for f in files]


def cmd_index(a) -> int:
    os.makedirs(a.out, exist_ok=True)
    profile = load_profile(a.profile) if a.profile else None
    if a.component:
        spec = (profile.component(a.component) if profile else None) or ComponentSpec(name=a.component)
        if a.src:
            spec.sources = a.src
        if a.depends_on:
            spec.depends_on = a.depends_on
        specs, base = [spec], (profile.root if profile and not a.src else os.getcwd())
    elif profile:
        specs, base = profile.components, (a.source_root or profile.root)
    else:
        _err("give --component with --src, or --profile")
        return 2
    for spec in specs:
        path = os.path.join(a.out, "%s.json" % spec.name)
        prev = KnowledgePack.load(path) if os.path.isfile(path) else None
        try:
            pack = build_pack(spec, profile, prev, base_dir=a.source_root or base)
        except FileNotFoundError as e:
            _err("%s: %s" % (spec.name, e))
            continue
        pack.save(path)
        print("%s: %d log statements, %d tags, %d startup candidates -> %s" % (
            spec.name, len(pack.log_catalogue), len(pack.identity["tags"]),
            sum(1 for s in pack.log_catalogue if s.startup), path))
    return 0


def cmd_baseline(a) -> int:
    pack = KnowledgePack.load(a.pack)
    from .collector.inputs import open_for_analysis
    learn_baseline(pack, [open_for_analysis(p, [pack]) for p in a.inputs])
    pack.save(a.pack)
    b = pack.baseline
    print("%s: %d healthy runs, %.1f minutes, %d statements seen, %d expected at startup" % (
        pack.component, b.runs, b.minutes, len(b.seen_in_runs), len(pack.expected_startup)))
    return 0


def cmd_capture(a) -> int:
    from .collector.adb import AdbCapture, AdbError
    from .collector.logstore import Focus
    packs = _load_packs(a.packs)
    cap = AdbCapture(a.out, serial=a.serial, adb=a.adb, buffer_size=a.buffer_size,
                     log=lambda s: sys.stderr.write(s + "\n"), clear=a.clear, ps_interval=a.ps_interval,
                     segment_mb=a.segment_mb, max_gb=a.max_gb, focus=Focus.from_packs(packs) if packs else None,
                     pull_anr=not a.no_anr_pull)
    try:
        cap.run(duration=a.duration)
    except KeyboardInterrupt:
        pass  # run() stops the readers, indexes what is left and restores the buffers on the way out
    except AdbError as e:
        _err(str(e))
        return 1
    print("session saved in %s" % a.out)
    return 0


def cmd_ingest(a) -> int:
    from .collector.logstore import Focus, import_files
    packs = _load_packs(a.packs)
    import_files(a.inputs, a.out, a.segment_mb, Focus.from_packs(packs) if packs else None,
                 log=lambda s: sys.stderr.write(s + "\n"))
    print("store written to %s; analyse it with: python -m lca analyze %s --packs ..." % (a.out, a.out))
    return 0


def parse_time(text):
    """UTC 'YYYY-MM-DDTHH:MM[:SS]' (or with a space), or epoch seconds."""
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    import calendar
    import datetime
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            return calendar.timegm(datetime.datetime.strptime(text, fmt).timetuple())
        except ValueError:
            continue
    raise SystemExit("lca: cannot read time %r (use UTC 2026-12-07T10:00:00 or epoch seconds)" % text)


def cmd_analyze(a) -> int:
    from .collector.inputs import compare, open_inputs
    packs = _load_packs(a.packs)
    profile = load_profile(a.profile) if a.profile else None
    explainer = Explainer(a.explainer, a.explain_cmd, profile.redaction if profile else ())
    name = " + ".join(os.path.basename(p.rstrip("/\\")) for p in a.input)
    try:
        session = open_inputs(a.input, packs, parse_time(a.since), parse_time(a.until))
        result = analyze(session, packs, explainer, input_name=name)
        if a.compare_with:
            good = analyze(open_inputs(a.compare_with, packs), packs, explainer,
                           input_name=" + ".join(os.path.basename(p.rstrip("/\\")) for p in a.compare_with))
            result["comparison"] = compare(good, result)
    except (OSError, ValueError) as e:
        _err(str(e))
        return 1
    if a.format == "json":
        out = render.to_json(result)
    elif a.format == "html":
        out = render.to_html(result)
    else:
        out = render.to_text(result, show_info=a.all)
    if a.output:
        with open(a.output, "w", encoding="utf-8") as f:
            f.write(out)
        print("report written to %s" % a.output)
    else:
        sys.stdout.write(out + "\n")
    verdicts = {c["verdict"] for c in result["components"]}
    return 3 if "Problem" in verdicts else 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="lca", description="LogAnalyzer: per-component verdicts from Android logs and source")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("index", help="build knowledge packs from source")
    p.add_argument("--profile", help="profile name under profiles/ or a profile.json path")
    p.add_argument("--component", help="index one component")
    p.add_argument("--src", action="append", help="source folder (repeatable)")
    p.add_argument("--depends-on", action="append", help="process this component needs (repeatable)")
    p.add_argument("--source-root", help="folder the profile's source paths are relative to")
    p.add_argument("--out", required=True, help="folder for pack JSON files")
    p.set_defaults(fn=cmd_index)

    p = sub.add_parser("baseline", help="learn healthy behaviour from good runs")
    p.add_argument("--pack", required=True)
    p.add_argument("inputs", nargs="+", help="logs of healthy runs")
    p.set_defaults(fn=cmd_baseline)

    p = sub.add_parser("capture", help="live read-only capture over adb")
    p.add_argument("--out", required=True, help="session folder")
    p.add_argument("--serial")
    p.add_argument("--adb", default="adb")
    p.add_argument("--duration", type=float, help="seconds (default: until Ctrl+C)")
    p.add_argument("--buffer-size", help="raise log buffers with logcat -G (e.g. 16M); restored at the end")
    p.add_argument("--clear", action="store_true",
                   help="clear the buffers once before capturing (their contents are saved to pre_clear.txt first)")
    p.add_argument("--ps-interval", type=float, default=60, help="seconds between process lists (0 = off; default 60)")
    p.add_argument("--segment-mb", type=float, default=64, help="rotate raw segments at this size (default 64)")
    p.add_argument("--max-gb", type=float, help="disk budget for raw segments; oldest deleted first (indexes kept)")
    p.add_argument("--packs", action="append", help="packs whose components get their own extract while capturing")
    p.add_argument("--no-anr-pull", action="store_true", help="do not try to copy /data/anr dumps after an ANR")
    p.set_defaults(fn=cmd_capture)

    p = sub.add_parser("ingest", help="split big existing log files into an indexed store folder")
    p.add_argument("--out", required=True, help="store folder")
    p.add_argument("--packs", action="append", help="packs to build extracts for now (others are built on demand)")
    p.add_argument("--segment-mb", type=float, default=64)
    p.add_argument("inputs", nargs="+", help="plain logcat files (.txt, .log, .gz)")
    p.set_defaults(fn=cmd_ingest)

    p = sub.add_parser("analyze", help="analyse a log, bug report or session (several inputs = one incident)")
    p.add_argument("input", nargs="+")
    p.add_argument("--since", help="analyse from this time (UTC, 2026-12-07T10:00:00, or epoch seconds)")
    p.add_argument("--until", help="analyse up to this time")
    p.add_argument("--compare-with", action="append", help="a good run: also report what is new in this one")
    p.add_argument("--packs", action="append", help="pack file or folder (repeatable)")
    p.add_argument("--profile")
    p.add_argument("--format", choices=["text", "json", "html"], default="text")
    p.add_argument("-o", "--output")
    p.add_argument("--all", action="store_true", help="also show info findings")
    p.add_argument("--explainer", choices=["template", "command"], default="template")
    p.add_argument("--explain-cmd", help="local program that reads a prompt on stdin (with --explainer command)")
    p.set_defaults(fn=cmd_analyze)

    # --- workspace: code engine + log engine together -------------------------------------
    p = sub.add_parser("sync", help="fetch a workspace component and its dependencies from GitLab into memory")
    p.add_argument("--workspace", required=True)
    p.add_argument("component")
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("rca", help="analyse logs and link findings to code in the workspace memory")
    p.add_argument("--workspace", required=True)
    p.add_argument("input", nargs="+")
    p.add_argument("--since")
    p.add_argument("--until")
    p.add_argument("--compare-with", action="append", help="a good run: also report what is new in this one")
    p.add_argument("--format", choices=["text", "json", "html"], default="text")
    p.set_defaults(fn=cmd_rca)

    p = sub.add_parser("doctor", help="show what this installation uses: memory engine, adb, Qt, versions")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("search", help="search the source memory")
    p.add_argument("--workspace", required=True)
    p.add_argument("query")
    p.add_argument("--repo", action="append")
    p.set_defaults(fn=cmd_search)
    return ap


def _token_for(ws) -> str:
    from .codeengine.secrets import load_token
    token = load_token(ws.config.gitlab_url)
    if not token:
        raise SystemExit("lca: no GitLab token. Set LCA_GITLAB_TOKEN or save one in the desktop app.")
    return token


def cmd_sync(a) -> int:
    from .codeengine.workspace import Workspace
    ws = Workspace(a.workspace)
    try:
        r = ws.sync_component(a.component, ws.gitlab(_token_for(ws)), progress=lambda s: sys.stderr.write(s + "\n"))
        for u in r["unresolved"]:
            print("unresolved dependency: %s %s (%s)" % (u["kind"], u["name"], u["where"]))
        return 0
    finally:
        ws.close()


def cmd_rca(a) -> int:
    from .codeengine.pipeline import run_rca
    from .codeengine.workspace import Workspace
    ws = Workspace(a.workspace)
    try:
        r = run_rca(ws, a.input, log=lambda s: sys.stderr.write(s + "\n"), since=parse_time(a.since),
                    until=parse_time(a.until), compare_with=a.compare_with)
    finally:
        ws.close()
    out = {"json": render.to_json, "html": render.to_html}.get(a.format, render.to_text)(r)
    sys.stdout.write(out + "\n")
    return 3 if any(c["verdict"] == "Problem" for c in r["components"]) else 0


def cmd_search(a) -> int:
    from .codeengine.workspace import Workspace
    ws = Workspace(a.workspace)
    try:
        for h in ws.memory.search(a.query, repos=a.repo, limit=200):
            print("%s/%s:%d: %s" % (h["repo"], h["path"], h["line"], h["text"].strip()))
    finally:
        ws.close()
    return 0


def cmd_doctor(a) -> int:
    """Checks an installation (also a packaged one): which memory engine starts, and the tools."""
    import platform
    import shutil
    import tempfile
    from .analyze import VERSION
    from .codeengine.memory import find_binary, open_memory
    print("LogAnalyzer %s, Python %s on %s%s" % (VERSION, platform.python_version(), platform.platform(),
                                                 " (packaged)" if getattr(sys, "frozen", False) else ""))
    print("remem binary: %s" % (find_binary() or "not found"))
    d = tempfile.mkdtemp()
    try:
        m, note = open_memory(d, "auto")
        print("memory engine: %s (%s)" % (m.engine, note))
        m.close()
    finally:
        import shutil as _sh
        _sh.rmtree(d, ignore_errors=True)
    try:
        import PySide6
        print("Qt (PySide6): %s" % PySide6.__version__)
    except ImportError:
        print("Qt (PySide6): not installed (desktop app unavailable)")
    print("adb: %s" % (shutil.which("adb") or "not on PATH (needed only for live capture)"))
    return 0


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    return a.fn(a)
