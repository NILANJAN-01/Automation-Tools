"""A capture session: raw log text plus what is known about how it was captured.

All three capture modes (bug report, live adb, on-device recorder later) produce a Session,
and everything downstream reads events through `Session.events()`.

Live sessions are stored as a folder:

    session.json        coverage, props, processes, segment list
    seg_0000.txt[.gz]   raw `logcat -b all -v threadtime,uid,usec,year,UTC` output, written as
                        received (no parsing while reading), rotated by size, gzipped once closed
    last_boot_N.txt     `logcat -L` (pstore) collected after a reboot, when available
    ps.jsonl            process lists taken during the capture (device time, boot, pid -> name)
    anr/                ANR thread dumps pulled from /data/anr, when the build allows it
    pre_clear.txt       what the buffers held before an opt-in clear (kept, not analysed)
    index/              per-segment index and extracts for large captures (see logstore.py)
"""
from __future__ import annotations

import gzip
import collections
import heapq
import json
import os
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ..core.model import Coverage, Gap, LogEvent
from ..parser.formats import LineParser, RE_THREADTIME


@dataclass
class TextSource:
    name: str
    text: Optional[str] = None
    path: Optional[str] = None
    buffer: str = "main"
    boot: int = 0
    resume_after: Optional[str] = None  # raw line text: skip lines up to and including it (overlap)

    encoding: Optional[str] = None  # for plain files that are not UTF-8 (e.g. UTF-16 from a Windows redirect)

    def lines(self):
        if self.text is not None:
            yield from self.text.splitlines()
            return
        if not self.path or not os.path.exists(self.path):
            return  # deleted by retention; the gap is recorded in the coverage
        gz = self.path.endswith(".gz")
        if self.encoding:
            opener = gzip.open if gz else open
            with opener(self.path, "rt", encoding=self.encoding, errors="replace") as f:
                yield from f
            return
        with (gzip.open(self.path, "rb") if gz else open(self.path, "rb")) as f:
            for raw in f:
                yield raw.decode("utf-8", "replace")


@dataclass
class Session:
    coverage: Coverage = field(default_factory=Coverage)
    sources: List[TextSource] = field(default_factory=list)
    props: Dict[str, str] = field(default_factory=dict)
    processes: Dict[int, str] = field(default_factory=dict)  # pid -> name, from ps
    artifacts: List[Tuple[str, str, str]] = field(default_factory=list)  # (kind, name, text)
    meta: Dict[str, Any] = field(default_factory=dict)
    # process lists taken during a live capture: {"epoch", "boot", "procs": {pid: name}}
    ps_timeline: List[Dict[str, Any]] = field(default_factory=list)
    window: Tuple[Optional[float], Optional[float]] = (None, None)  # analyse only [since, until]

    def _in_window(self, ev: LogEvent) -> bool:
        since, until = self.window
        if ev.epoch is None or (since is None and until is None):
            return True
        return (since is None or ev.epoch >= since) and (until is None or ev.epoch <= until)

    def events(self, parser: Optional[LineParser] = None) -> Iterator[LogEvent]:
        """Events in arrival order, numbered by `seq`.

        Live segments are already one merged stream (`-b all`), read one after another.
        A bug report dumps each buffer in its own section, so those sections are merged by
        time (each is sorted already, so this streams). The previous boot's logs
        (`logcat -L`) come first and are not merged with the current boot."""
        parser = parser or LineParser()
        note = (lambda ev: None) if self.meta.get("store_view") else self.coverage.note_event
        last = [s for s in self.sources if s.buffer == "last"]
        rest = [s for s in self.sources if s.buffer != "last"]
        for src in last:
            for ev in parser.feed(src.lines(), buffer="last", boot=-1, origin=src.name):
                yield ev
        if self.coverage.mode in ("bugreport", "multi") and len(rest) > 1:
            streams = [parser.feed(_skip_overlap(s.lines(), s.resume_after) if s.resume_after else s.lines(),
                                   buffer=s.buffer, boot=s.boot, origin=s.name) for s in rest]
            seq = parser.seq
            dedupe = self.meta.get("dedupe")
            recent: Dict[tuple, float] = {}
            order: "collections.deque" = collections.deque()
            for ev in heapq.merge(*streams, key=lambda e: (e.boot, e.epoch is None, e.epoch or 0.0)):
                if not self._in_window(ev):
                    continue
                if dedupe and ev.epoch is not None:
                    # Several inputs from one boot repeat the same lines: keep each once.
                    k = (ev.boot, ev.epoch, ev.pid, ev.tid, ev.level, ev.tag, ev.msg)
                    if k in recent:
                        continue
                    recent[k] = ev.epoch
                    order.append(k)
                    while order and (recent[order[0]] < ev.epoch - 5.0 or order[0][0] != ev.boot):
                        del recent[order.popleft()]
                ev.seq = seq
                seq += 1
                note(ev)
                yield ev
            return
        for src in rest:
            lines = src.lines()
            if src.resume_after:
                lines = _skip_overlap(lines, src.resume_after)
            for ev in parser.feed(lines, buffer=src.buffer, boot=src.boot, origin=src.name):
                if not self._in_window(ev):
                    continue
                note(ev)
                yield ev

    # --- live session folders -------------------------------------------------------

    def save_meta(self, folder: str) -> None:
        d = {"coverage": self.coverage.to_dict(), "props": self.props,
             "processes": {str(k): v for k, v in self.processes.items()}, "meta": self.meta,
             "sources": [{k: v for k, v in asdict(s).items() if k != "text"} for s in self.sources]}
        for s in d["sources"]:
            s["path"] = os.path.basename(s["path"]) if s.get("path") else None
        d["ps_timeline_file"] = "ps.jsonl" if self.ps_timeline else None
        tmp = os.path.join(folder, "session.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, os.path.join(folder, "session.json"))

    @classmethod
    def load(cls, folder: str) -> "Session":
        with open(os.path.join(folder, "session.json"), encoding="utf-8") as f:
            d = json.load(f)
        cov_d = d["coverage"]
        cov_d["gaps"] = [Gap(**g) for g in cov_d.get("gaps", [])]
        cov = Coverage(**cov_d)
        cov.buffers = {}  # recomputed while reading
        s = cls(coverage=cov, props=d.get("props", {}), meta=d.get("meta", {}),
                processes={int(k): v for k, v in d.get("processes", {}).items()})
        for sd in d.get("sources", []):
            sd["path"] = os.path.join(folder, sd["path"]) if sd.get("path") else None
            if sd["path"] and not os.path.isfile(sd["path"]) and os.path.isfile(sd["path"] + ".gz"):
                sd["path"] += ".gz"  # gzipped after session.json was written
            s.sources.append(TextSource(**{k: v for k, v in sd.items() if k in TextSource.__dataclass_fields__}))
        for r in s.meta.get("deleted_raw", []):
            cov.gaps.append(Gap(r.get("first"), r.get("last"), "raw lines deleted by retention (%s)" % r["segment"],
                                next((x.boot for x in s.sources if x.name == r["segment"]), 0)))
        ps = os.path.join(folder, "ps.jsonl")
        if os.path.isfile(ps):
            with open(ps, encoding="utf-8") as f:
                for line in f:
                    try:
                        snap = json.loads(line)
                    except ValueError:
                        continue  # a line cut by a crash of the collector
                    ids = cov.boot_ids
                    if snap.get("boot_id") in ids:
                        snap["boot"] = ids.index(snap["boot_id"])
                    if "boot" in snap:
                        snap["procs"] = {int(k): v for k, v in snap["procs"].items()}
                        s.ps_timeline.append(snap)
        anr_dir = os.path.join(folder, "anr")
        if os.path.isdir(anr_dir):
            for n in sorted(os.listdir(anr_dir)):
                with open(os.path.join(anr_dir, n), "rb") as f:
                    s.artifacts.append(("anr", "anr/" + n, f.read(400000).decode("utf-8", "replace")))
        return s


def _skip_overlap(lines, last_line: str):
    """`logcat -T t` prints from t inclusive, so a resumed stream repeats lines already
    stored. Skip until the last stored line is passed; if it never appears among lines
    with the same time, nothing is skipped beyond that time."""
    m = RE_THREADTIME.match(last_line)
    last_key = (m.group("year") or "", m.group("md"), m.group("time")) if m else None
    lines = iter(lines)
    pending = []
    for line in lines:
        s = line.rstrip("\r\n")
        if s.startswith("--------- "):
            yield line  # buffer marks set the buffer of what follows; never drop them
            continue
        lm = RE_THREADTIME.match(s)
        if lm is None or last_key is None:
            pending.append(line)
            continue
        key = (lm.group("year") or "", lm.group("md"), lm.group("time"))
        if key < last_key:
            pending = []
            continue
        if key == last_key:
            pending.append(line)
            if s == last_line.rstrip("\r\n"):
                pending = []
            continue
        yield from pending
        yield line
        break
    else:
        yield from pending
        return
    yield from lines
