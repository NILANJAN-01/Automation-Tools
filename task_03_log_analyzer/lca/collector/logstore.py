"""Long captures: millions to billions of lines without re-reading them.

The idea: parse every raw line exactly once, when its segment closes, and keep three small
things from that pass. Later analyses read only those, never the raw lines.

    seg_0007.txt.gz                raw lines, rotated every `segment_mb` and gzipped once closed
    index/seg_0007.json            the segment's index: line count, time range, buffers,
                                   lines per process and per tag, levels, "anchors" (crash,
                                   ANR, watchdog, fatal signal lines) and the pid -> process
                                   map at its end, so the next segment continues it
    index/seg_0007.signals.txt.gz  every line a generic rule reads (crashes, ANRs, process
                                   starts and deaths, init, low-memory kills, SELinux, binder,
                                   permission and automotive errors, logd drop markers)
    index/seg_0007.<focus>.txt.gz  the signal lines plus every line of the focus: the chosen
                                   components' processes and tags, and their dependencies

Why this scales:
- Cost is paid once and keeps up with the device: about 200,000 lines/s in Python, while a
  busy head unit logs a few thousand lines/s.
- Analysis reads the extracts, typically 1-10% of the raw lines.
- A component added later needs its own extract, but the index says which segments contain
  any of its processes or tags; the others are skipped without being opened.
- Retention deletes old raw segments past a disk budget, oldest first, keeping segments with
  anchors as long as possible. Indexes and extracts are kept. A component whose lines were
  deleted before it was added gets "Cannot tell" for that time, never "No problem seen".
"""
from __future__ import annotations

import calendar
import gzip
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

from ..core.names import any_matches
from ..parser.formats import RE_BUFFER_MARK, RE_THREADTIME

INDEX_VERSION = 1
SIGNAL_TAGS = frozenset({
    "AndroidRuntime", "DEBUG", "libc", "ActivityManager", "am_anr", "am_kill", "am_proc_start", "am_proc_died",
    "am_crash", "init", "lowmemorykiller", "lmkd", "Watchdog", "chatty", "liblog", "tombstoned", "crash_dump32",
    "crash_dump64", "auditd", "audit", "SELinux"})
RE_SIGNAL_MSG = re.compile(
    r"avc:\s+denied|FAILED BINDER TRANSACTION|Binder transaction failure|TransactionTooLargeException|"
    r"transaction failed|DeadObjectException|SecurityException|Permission Denial|(?i:binder ?died|death recipient|"
    r"\bdied\b|\bhas died\b)")
RE_CAR_TAG = re.compile(r"(?i)^(?:car|vhal|vehicle|carservice|car\.|evs|carpower|carwatchdog)")
RE_ANCHOR = re.compile(r"FATAL EXCEPTION|\*\*\* \*\*\* \*\*\*|^ANR in |Fatal signal|WATCHDOG KILLING|exited with status [1-9]|"
                       r"received signal|killed by signal|exited \d+ times")
RE_START_PROC = re.compile(r"Start proc (\d+):([^/\s]+)")
RE_AM_PROC_START = re.compile(r"^\[\d+,(\d+),\d+,([^,\]]+)")
RE_PROCESS_PID = re.compile(r"Process: ([\w.:]+), PID: (\d+)")
MAX_TAGS = 20000
MAX_ANCHORS = 500


@dataclass
class Focus:
    """What to keep beyond the signal lines: process/package patterns and tags."""

    names: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        if not self.names and not self.tags:
            return "signals"
        raw = json.dumps([sorted(set(self.names)), sorted(set(self.tags))])
        return "f" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]

    @classmethod
    def from_packs(cls, packs) -> "Focus":
        names, tags = [], []
        for p in packs:
            names += p.identity.get("processes", []) + p.identity.get("packages", [])
            names += p.interfaces.get("depends_on", [])
            tags += p.identity.get("tags", [])
        return cls(sorted(set(names)), sorted(set(tags)))

    def covers(self, names: List[str], tags: List[str]) -> bool:
        return set(names) <= set(self.names) and set(tags) <= set(self.tags)

    def to_dict(self):
        return {"names": self.names, "tags": self.tags}


class _DayCache:
    """Fast epoch for 'YYYY-MM-DD HH:MM:SS.ffffff' (calendar.timegm once per day)."""

    def __init__(self, default_year: int):
        self.year = default_year
        self.days: Dict[Tuple[str, str], int] = {}

    def epoch(self, year: Optional[str], md: str, hms: str, zone: Optional[str]) -> Optional[float]:
        key = (year or "", md)
        base = self.days.get(key)
        try:
            if base is None:
                base = calendar.timegm((int(year) if year else self.year, int(md[:2]), int(md[3:5]), 0, 0, 0, 0, 0, 0))
                self.days[key] = base
            t = base + int(hms[0:2]) * 3600 + int(hms[3:5]) * 60 + float(hms[6:])
        except (ValueError, IndexError):
            return None
        if zone:
            sign = 1 if zone[0] == "+" else -1
            t -= sign * (int(zone[1:3]) * 3600 + int(zone[3:5]) * 60)
        return t


def open_text(path: str):
    """Binary line iterator for a raw or gzipped text file."""
    return gzip.open(path, "rb") if path.endswith(".gz") else open(path, "rb")


class _Extract:
    def __init__(self, path: str, start_buffer: str):
        self.path = path
        self.tmp = path + ".tmp"
        self.f = gzip.open(self.tmp, "wt", encoding="utf-8", compresslevel=1, newline="\n")
        self.f.write("--------- beginning of %s\n" % start_buffer)
        self.buffer = start_buffer
        self.lines = 0

    def write(self, buffer: str, line: str) -> None:
        if buffer != self.buffer:
            self.f.write("--------- switch to %s\n" % buffer)
            self.buffer = buffer
        self.f.write(line)
        self.f.write("\n")
        self.lines += 1

    def close(self) -> None:
        self.f.close()
        os.replace(self.tmp, self.path)


def index_dir(folder: str) -> str:
    d = os.path.join(folder, "index")
    os.makedirs(d, exist_ok=True)
    return d


def seg_stem(name: str) -> str:
    for ext in (".gz", ".txt", ".log"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def load_index(folder: str, seg_name: str) -> Optional[Dict]:
    p = os.path.join(folder, "index", seg_stem(seg_name) + ".json")
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if d.get("v") == INDEX_VERSION else None
    except (OSError, ValueError):
        return None


def _save_index(folder: str, idx: Dict) -> None:
    p = os.path.join(index_dir(folder), seg_stem(idx["segment"]) + ".json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f)
    os.replace(tmp, p)


def ingest_segment(folder: str, seg_name: str, lines: Iterable[bytes], boot: int, *, focus: Optional[Focus] = None,
                   pid_map: Optional[Dict[int, str]] = None, start_buffer: str = "main",
                   ps_timeline: Optional[List[Dict]] = None, default_year: Optional[int] = None,
                   index_only_focus: bool = False) -> Dict:
    """One pass over a segment: write its index, its signal extract and (with a focus) its
    focus extract. `pid_map` and `start_buffer` continue from the previous segment.
    With `index_only_focus`, the index and signal extract already exist and only the focus
    extract is written."""
    stem = seg_stem(seg_name)
    d = index_dir(folder)
    pid_map = dict(pid_map or {})
    days = _DayCache(default_year or time.gmtime().tm_year)
    snaps = sorted((s for s in (ps_timeline or []) if s.get("boot") == boot), key=lambda s: s["epoch"])
    si = 0
    focus_names = focus.names if focus else []
    focus_tags = frozenset(focus.tags if focus else [])
    want_focus = bool(focus and focus.key != "signals")
    in_focus: Dict[int, Tuple[Optional[str], bool]] = {}

    signals = None if index_only_focus else _Extract(os.path.join(d, stem + ".signals.txt.gz"), start_buffer)
    fx = _Extract(os.path.join(d, "%s.%s.txt.gz" % (stem, focus.key)), start_buffer) if want_focus else None
    buffer = start_buffer
    total = parsed = 0
    first = last = None
    buffers: Dict[str, Dict] = {}
    procs: Dict[str, int] = {}
    tags: Dict[str, int] = {}
    levels: Dict[str, int] = {}
    anchors: List[Dict] = []
    try:
        for n, raw in enumerate(lines, 1):
            line = raw.decode("utf-8", "replace").rstrip("\r\n") if isinstance(raw, bytes) else raw.rstrip("\r\n")
            if not line:
                continue
            if line.startswith("--------- "):
                mk = RE_BUFFER_MARK.match(line)
                if mk:
                    buffer = mk.group(1)
                continue
            total += 1
            m = RE_THREADTIME.match(line)
            if m is None:
                continue
            parsed += 1
            pid = int(m.group("pid"))
            tag = m.group("tag").strip()
            level = m.group("level")
            msg = m.group("msg") or ""
            epoch = days.epoch(m.group("year"), m.group("md"), m.group("time"), m.group("zone"))
            if epoch is not None:
                if first is None or epoch < first:
                    first = epoch
                if last is None or epoch > last:
                    last = epoch
                while si < len(snaps) and snaps[si]["epoch"] <= epoch:
                    pid_map.update({int(k): v for k, v in snaps[si]["procs"].items()})
                    si += 1
            # process starts keep the pid map current
            if tag == "ActivityManager":
                sm = RE_START_PROC.search(msg)
                if sm:
                    pid_map[int(sm.group(1))] = sm.group(2)
            elif tag == "am_proc_start":
                sm = RE_AM_PROC_START.match(msg)
                if sm:
                    pid_map[int(sm.group(1))] = sm.group(2)
            elif tag == "AndroidRuntime":
                sm = RE_PROCESS_PID.search(msg)
                if sm:
                    pid_map[int(sm.group(2))] = sm.group(1)
            name = pid_map.get(pid)
            if not index_only_focus:
                b = buffers.get(buffer)
                if b is None:
                    b = buffers[buffer] = {"first": epoch, "last": epoch, "count": 0}
                b["count"] += 1
                if epoch is not None:
                    if b["first"] is None or epoch < b["first"]:
                        b["first"] = epoch
                    if b["last"] is None or epoch > b["last"]:
                        b["last"] = epoch
                pk = name or "?"
                procs[pk] = procs.get(pk, 0) + 1
                if tag in tags or len(tags) < MAX_TAGS:
                    tags[tag] = tags.get(tag, 0) + 1
                levels[level] = levels.get(level, 0) + 1
                if len(anchors) < MAX_ANCHORS and (tag in SIGNAL_TAGS or tag == "Watchdog") and RE_ANCHOR.search(msg):
                    anchors.append({"line": n, "epoch": epoch, "tag": tag, "msg": msg[:160]})
            sig = (tag in SIGNAL_TAGS or (level in "WEF" and RE_CAR_TAG.match(tag) is not None)
                   or RE_SIGNAL_MSG.search(msg) is not None)
            if sig and signals is not None:
                signals.write(buffer, line)
            if fx is not None:
                keep = sig or tag in focus_tags
                if not keep:
                    c = in_focus.get(pid)
                    if c is None or c[0] != name:
                        c = (name, bool(name) and any_matches(focus_names, name))
                        in_focus[pid] = c
                    keep = c[1]
                if keep:
                    fx.write(buffer, line)
    except BaseException:
        for x in (signals, fx):
            if x is not None:
                x.f.close()
                if os.path.exists(x.tmp):
                    os.remove(x.tmp)
        raise
    if signals is not None:
        signals.close()
    if fx is not None:
        fx.close()

    if index_only_focus:
        idx = load_index(folder, seg_name)
    else:
        idx = {"v": INDEX_VERSION, "segment": seg_name, "boot": boot, "lines": total, "parsed": parsed,
               "first": first, "last": last, "buffers": buffers, "procs": procs, "tags": tags, "levels": levels,
               "anchors": anchors, "pinned": bool(anchors), "pid_map_end": {str(k): v for k, v in pid_map.items()},
               "buffer_start": start_buffer, "buffer_end": buffer, "extracts": {"signals": stem + ".signals.txt.gz"},
               "extract_lines": {"signals": signals.lines}, "focus": {}}
    if want_focus:
        idx["extracts"][focus.key] = os.path.basename(fx.path)
        idx["extract_lines"][focus.key] = fx.lines
        idx["focus"][focus.key] = focus.to_dict()
    _save_index(folder, idx)
    return idx


def segment_has_focus(idx: Dict, focus: Focus) -> bool:
    """From the index alone: does the segment contain any line of the focus?"""
    if any(t in idx.get("tags", {}) for t in focus.tags):
        return True
    return any(n != "?" and any_matches(focus.names, n) for n in idx.get("procs", {}))


def raw_lines(path: str, resume_after: Optional[str] = None):
    from .session import _skip_overlap
    with open_text(path) as f:
        it = (raw.decode("utf-8", "replace") for raw in f)
        yield from (_skip_overlap(it, resume_after) if resume_after else it)


def ensure_focus(folder: str, idx: Dict, raw_path: Optional[str], focus: Focus, pid_map_in: Dict,
                 resume_after: Optional[str], ps_timeline) -> Tuple[str, Optional[str]]:
    """Make sure the segment can serve `focus`. Returns (extract file name, problem or None)."""
    key = focus.key
    ex = idx["extracts"]
    if key in ex:
        return ex[key], None
    if key == "signals" or not segment_has_focus(idx, focus):
        ex[key] = ex["signals"]  # nothing of the focus here: the signal lines are enough
        idx["focus"][key] = focus.to_dict()
        _save_index(folder, idx)
        return ex[key], None
    if raw_path and os.path.exists(raw_path):
        idx2 = ingest_segment(folder, idx["segment"], raw_lines(raw_path, resume_after), idx["boot"], focus=focus,
                              pid_map={int(k): v for k, v in pid_map_in.items()}, start_buffer=idx["buffer_start"],
                              ps_timeline=ps_timeline, index_only_focus=True)
        idx.update(idx2)
        return idx["extracts"][key], None
    # Raw lines are gone (retention): use the widest extract kept, and say what is missing.
    best = max((k for k in ex if k != "signals" and not ex[k].endswith(".signals.txt.gz")),
               key=lambda k: len(idx["focus"].get(k, {}).get("names", [])), default="signals")
    return ex[best], best


def store_view(session, folder: str, packs, since: Optional[float] = None, until: Optional[float] = None,
               log=lambda s: None):
    """A Session that reads the extracts for these packs instead of the raw lines.
    Indexes segments that are not indexed yet (once), skips segments outside [since, until]."""
    from ..core.model import Coverage
    from .session import Session, TextSource
    focus = Focus.from_packs(packs)
    raw = [s for s in session.sources if s.buffer != "last"]
    view = Session(coverage=session.coverage, props=session.props, processes=session.processes,
                   artifacts=session.artifacts, meta=dict(session.meta), ps_timeline=session.ps_timeline)
    view.sources = [s for s in session.sources if s.buffer == "last"]
    cov: Coverage = view.coverage
    cov.buffers = {}
    prev_map: Dict[int, str] = {}
    prev_boot, prev_buffer = None, "main"
    total = kept = 0
    missing: Dict[str, List[str]] = {}
    for s in raw:
        idx = load_index(folder, s.name)
        if idx is None:
            if not (s.path and os.path.exists(s.path)):
                cov.notes.append("%s: raw lines missing and never indexed" % s.name)
                continue
            log("indexing %s" % s.name)
            start_map = prev_map if prev_boot == s.boot else {}
            idx = ingest_segment(folder, s.name, raw_lines(s.path, s.resume_after), s.boot, focus=focus,
                                 pid_map=start_map, start_buffer=prev_buffer if prev_boot == s.boot else s.buffer,
                                 ps_timeline=session.ps_timeline)
        name_in, problem = ensure_focus(folder, idx, s.path, focus,
                                        {str(k): v for k, v in (prev_map if prev_boot == idx["boot"] else {}).items()},
                                        s.resume_after, session.ps_timeline)
        prev_map = {int(k): v for k, v in idx["pid_map_end"].items()}
        prev_boot, prev_buffer = idx["boot"], idx["buffer_end"]
        if since is not None and idx["last"] is not None and idx["last"] < since:
            continue
        if until is not None and idx["first"] is not None and idx["first"] > until:
            continue
        if problem is not None:
            covered = Focus(**idx["focus"].get(problem, {"names": [], "tags": []})) if problem != "signals" else Focus()
            for p in packs:
                names = p.identity.get("processes", []) + p.identity.get("packages", [])
                if not covered.covers(names, p.identity.get("tags", [])):
                    missing.setdefault(p.component, []).append(s.name)
        total += idx["lines"]
        key = focus.key if problem is None else problem
        kept += idx["extract_lines"].get(key, idx["extract_lines"]["signals"])
        for b, v in idx["buffers"].items():
            cb = cov.buffers.setdefault(b, {"first": v["first"], "last": v["last"], "count": 0})
            cb["count"] += v["count"]
            for k, fn in (("first", min), ("last", max)):
                if v[k] is not None:
                    cb[k] = v[k] if cb[k] is None else fn(cb[k], v[k])
        view.sources.append(TextSource(name=s.name, path=os.path.join(folder, "index", name_in),
                                       buffer=idx["buffer_start"], boot=idx["boot"]))
    view.meta["store_view"] = {"focus": focus.to_dict(), "lines": total, "read": kept, "since": since, "until": until}
    view.window = (since, until)
    cov.notes.append("large capture: read %d of %d lines (the chosen components, their dependencies and every line "
                     "a generic rule reads), from the index built once per segment" % (kept, total))
    for comp, segs in missing.items():
        view.meta.setdefault("component_reasons", {}).setdefault(comp, []).append(
            "raw lines of %d segment(s) were deleted by retention before this component was added; its lines there "
            "are not available" % len(segs))
    return view


def apply_retention(folder: str, session, max_bytes: int, keep_last: int = 2, log=lambda s: None) -> int:
    """Delete the oldest raw segments until the raw lines fit in `max_bytes`. Only segments
    that are indexed are deleted (their signal and focus extracts stay), segments without
    anchors go first, and the newest `keep_last` are never deleted. Returns bytes freed."""
    raw = [s for s in session.sources if s.buffer != "last" and s.path and os.path.exists(s.path)]
    sizes = {s.name: os.path.getsize(s.path) for s in raw}
    total = sum(sizes.values())
    freed = 0
    candidates = raw[:-keep_last] if keep_last else raw
    order = ([s for s in candidates if not (load_index(folder, s.name) or {}).get("pinned")] +
             [s for s in candidates if (load_index(folder, s.name) or {}).get("pinned")])
    for s in order:
        if total <= max_bytes:
            break
        idx = load_index(folder, s.name)
        if idx is None:
            continue
        os.remove(s.path)
        total -= sizes[s.name]
        freed += sizes[s.name]
        session.meta.setdefault("deleted_raw", []).append(
            {"segment": s.name, "first": idx["first"], "last": idx["last"], "pinned": idx.get("pinned", False)})
        log("retention: deleted raw %s (%.1f MB)" % (s.name, sizes[s.name] / 1e6))
    return freed


def gzip_file(path: str, level: int = 3) -> str:
    gz = path + ".gz"
    tmp = gz + ".tmp"
    with open(path, "rb") as src, gzip.open(tmp, "wb", compresslevel=level) as dst:
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                break
            dst.write(chunk)
    os.replace(tmp, gz)
    os.remove(path)
    return gz


def import_files(paths: List[str], out: str, segment_mb: int = 64, focus: Optional[Focus] = None,
                 log=lambda s: None):
    """Split big existing log files into a store folder (gzipped segments plus indexes)."""
    from ..core.model import Coverage
    from .session import Session, TextSource
    os.makedirs(out, exist_ok=True)
    s = Session(coverage=Coverage(mode="file"))
    s.meta["store"] = True
    limit = segment_mb * 1024 * 1024
    seg, pid_map, buffer = 0, {}, "main"
    for p in paths:
        src = gzip.open(p, "rb") if p.endswith(".gz") else open(p, "rb")
        with src:
            done = False
            while not done:
                name = "seg_%04d.txt" % seg
                path = os.path.join(out, name)
                size = 0
                with open(path, "wb") as f:
                    for raw in src:
                        f.write(raw)
                        size += len(raw)
                        if size >= limit:
                            break
                    else:
                        done = True
                if size == 0:
                    os.remove(path)
                    break
                with open(path, "rb") as f:
                    idx = ingest_segment(out, name, f, 0, focus=focus, pid_map=pid_map, start_buffer=buffer)
                pid_map = {int(k): v for k, v in idx["pid_map_end"].items()}
                buffer = idx["buffer_end"]
                gz = gzip_file(path)
                s.sources.append(TextSource(name=name, path=gz, buffer=idx["buffer_start"], boot=0))
                log("%s: %d lines, %d signal lines" % (name, idx["lines"], idx["extract_lines"]["signals"]))
                seg += 1
    s.coverage.notes.append("imported from %d file(s): buffer sizes, level properties and drops are unknown" % len(paths))
    s.save_meta(out)
    return s
