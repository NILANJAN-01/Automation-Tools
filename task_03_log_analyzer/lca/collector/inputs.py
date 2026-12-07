"""Open what the user gives for analysis: one input or several, and compare two runs.

- One input: a log file, a bug report, or a capture folder. A large capture folder is read
  through its index and extracts for the chosen components (logstore.store_view).
- Several inputs as one incident (e.g. a logcat from the test PC plus a bug report taken
  afterwards): their lines are merged by time, lines present in more than one input are kept
  once, and inputs from the same boot share pid -> process names. Same boot means the same
  boot id where both inputs know it, otherwise overlapping time ranges.
- Compare: what is new, gone or much more frequent in a failing run than in a good one.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from ..core.model import Coverage, Gap
from ..parser.formats import RE_THREADTIME, to_epoch
from .bugreport import read_input
from .logstore import open_text, store_view
from .session import Session, TextSource


def open_for_analysis(path: str, packs, since: Optional[float] = None, until: Optional[float] = None,
                      log: Callable[[str], None] = lambda s: None) -> Session:
    s = read_input(path)
    if os.path.isdir(path) and s.meta.get("store"):
        return store_view(s, path, packs, since, until, log)
    s.window = (since, until)
    return s


def _edge_lines(src: TextSource, n: int = 200) -> List[str]:
    if src.text is not None:
        lines = src.text.splitlines()
        return lines[:n] + lines[-n:]
    if not src.path or not os.path.exists(src.path):
        return []
    out = []
    with open_text(src.path) as f:
        for i, raw in enumerate(f):
            if i >= n:
                break
            out.append(raw.decode(src.encoding or "utf-8", "replace"))
    if not src.path.endswith(".gz") and not src.encoding:
        with open(src.path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            out += f.read().decode("utf-8", "replace").splitlines()[1:]
    return out


def _span(srcs: List[TextSource], year: int) -> Tuple[Optional[float], Optional[float]]:
    lo = hi = None
    for s in srcs:
        for line in _edge_lines(s):
            m = RE_THREADTIME.match(line.rstrip("\r\n"))
            if not m:
                continue
            t = to_epoch(m.group("year"), m.group("md"), m.group("time"), m.group("zone"), year)
            if t is None:
                continue
            lo = t if lo is None else min(lo, t)
            hi = t if hi is None else max(hi, t)
    return lo, hi


def combine(sessions: List[Session], names: List[str]) -> Session:
    """One timeline from several sessions (see the module docstring)."""
    import time as _t
    year = _t.gmtime().tm_year
    groups: List[Dict[str, Any]] = []  # {"id": boot id or None, "span": (lo, hi)}
    mapping: Dict[Tuple[int, int], int] = {}
    for i, s in enumerate(sessions):
        boots = sorted({x.boot for x in s.sources if x.buffer != "last"})
        for b in boots:
            bid = s.coverage.boot_ids[b] if b < len(s.coverage.boot_ids) else None
            span = _span([x for x in s.sources if x.boot == b and x.buffer != "last"], year)
            g = None
            if bid:
                g = next((k for k, gr in enumerate(groups) if gr["id"] == bid), None)
            if g is None and span[0] is not None:
                for k, gr in enumerate(groups):
                    lo, hi = gr["span"]
                    if (bid is None or gr["id"] is None) and lo is not None and span[0] <= hi and span[1] >= lo:
                        g = k
                        break
            if g is None:
                groups.append({"id": bid, "span": span})
                g = len(groups) - 1
            else:
                gr = groups[g]
                gr["id"] = gr["id"] or bid
                if span[0] is not None:
                    lo, hi = gr["span"]
                    gr["span"] = (span[0] if lo is None else min(lo, span[0]), span[1] if hi is None else max(hi, span[1]))
            mapping[(i, b)] = g
    # number boots by time so boot 0 is the earliest
    order = sorted(range(len(groups)), key=lambda k: (groups[k]["span"][0] is None, groups[k]["span"][0] or 0))
    renum = {old: new for new, old in enumerate(order)}

    cov = Coverage(mode="multi")
    out = Session(coverage=cov)
    out.meta["inputs"] = names
    out.meta["dedupe"] = True
    cov.boot_ids = [groups[k]["id"] or "" for k in order]
    for i, (s, name) in enumerate(zip(sessions, names)):
        for x in s.sources:
            boot = -1 if x.buffer == "last" else renum[mapping[(i, x.boot)]]
            out.sources.append(TextSource(name="%s|%s" % (name, x.name), text=x.text, path=x.path, buffer=x.buffer,
                                          boot=boot, resume_after=x.resume_after, encoding=x.encoding))
        for g in s.coverage.gaps:
            cov.gaps.append(Gap(g.start, g.end, "%s (%s)" % (g.reason, name), renum[mapping.get((i, g.boot), 0)]
                                if (i, g.boot) in mapping else g.boot))
        cov.drops += s.coverage.drops
        cov.notes += ["%s: %s" % (name, n) for n in s.coverage.notes]
        cov.level_props.update(s.coverage.level_props)
        cov.buffer_sizes.update(s.coverage.buffer_sizes)
        cov.build_fingerprint = cov.build_fingerprint or s.coverage.build_fingerprint
        cov.build_type = cov.build_type or s.coverage.build_type
        for k, v in s.props.items():
            out.props.setdefault(k, v)
        out.artifacts += s.artifacts
        for snap in s.ps_timeline:
            if (i, snap["boot"]) in mapping:
                out.ps_timeline.append({**snap, "boot": renum[mapping[(i, snap["boot"])]]})
        if s.processes and not out.processes:
            first_boot = min((b for (j, b) in mapping if j == i), default=0)
            if renum.get(mapping.get((i, first_boot), -1)) == 0:
                out.processes = dict(s.processes)
        for comp, reasons in s.meta.get("component_reasons", {}).items():
            out.meta.setdefault("component_reasons", {}).setdefault(comp, []).extend(reasons)
        if s.meta.get("dumpstate_time") and not out.meta.get("dumpstate_time"):
            out.meta["dumpstate_time"] = s.meta["dumpstate_time"]
    cov.notes.append("%d inputs analysed as one incident: lines merged by time, repeated lines kept once, %d boot(s)"
                     % (len(sessions), len(groups)))
    return out


def open_inputs(paths: Union[str, Sequence[str]], packs, since: Optional[float] = None, until: Optional[float] = None,
                log: Callable[[str], None] = lambda s: None) -> Session:
    if isinstance(paths, str):
        paths = [paths]
    sessions = [open_for_analysis(p, packs, since, until, log) for p in paths]
    if len(sessions) == 1:
        return sessions[0]
    s = combine(sessions, [os.path.basename(p.rstrip("/\\")) for p in paths])
    s.window = (since, until)
    return s


# --- comparing runs ----------------------------------------------------------------------------

def _key(f: Dict[str, Any]) -> str:
    return "%s|%s|%s|%s" % (f["kind"], f.get("component"), f.get("process"), f["data"].get("signature", f["title"]))


def _all_findings(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for c in result["components"]:
        out += c["findings"]
    return out + result["other_findings"]


def compare(good: Dict[str, Any], bad: Dict[str, Any], factor: float = 3.0) -> Dict[str, Any]:
    """What changed from a good run to a failing one. Info-level findings are left out."""
    g = {_key(f): f for f in _all_findings(good) if f["severity"] != "info"}
    b = {_key(f): f for f in _all_findings(bad) if f["severity"] != "info"}
    sev = {"problem": 0, "suspicious": 1}
    new = sorted((f for k, f in b.items() if k not in g), key=lambda f: (sev.get(f["severity"], 2), f["seq"]))
    gone = sorted((f for k, f in g.items() if k not in b), key=lambda f: (sev.get(f["severity"], 2), f["seq"]))
    more = [{"finding": b[k], "before": g[k]["count"], "after": b[k]["count"]}
            for k in b if k in g and b[k]["count"] >= factor * max(g[k]["count"], 1)]
    gv = {c["component"]: c["verdict"] for c in good["components"]}
    verdicts = [{"component": c["component"], "before": gv.get(c["component"], "not analysed"), "after": c["verdict"]}
                for c in bad["components"]]
    return {"good": good["input"], "bad": bad["input"], "new": new, "gone": gone, "more_often": more,
            "verdicts": verdicts,
            "summary": "%d new, %d gone, %d much more frequent; %d component verdict(s) changed" % (
                len(new), len(gone), len(more), sum(1 for v in verdicts if v["before"] != v["after"]))}
