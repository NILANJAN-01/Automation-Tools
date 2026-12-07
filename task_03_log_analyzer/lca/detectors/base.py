"""Detector interface and the shared per-session context.

Detectors are streaming: `feed` sees each event once, in arrival order, and must keep only
bounded state. `finish` returns findings. Register new ones with @register_detector.
"""
from __future__ import annotations

import collections
import re
from typing import Deque, Dict, List, Optional, Tuple

from ..core.names import any_matches, name_matches
from ..core.model import Coverage, Evidence, Finding, LogEvent
from ..core.pack import KnowledgePack, LogStatement
from ..parser.matcher import Matcher

RE_START_PROC = re.compile(r"Start proc (\d+):([^/\s]+)")
RE_AM_PROC_START = re.compile(r"^\[\d+,(\d+),\d+,([^,\]]+)")
RE_PROCESS_PID = re.compile(r"Process: ([\w.:]+), PID: (\d+)")


class Context:
    def __init__(self, packs: List[KnowledgePack], coverage: Coverage, processes: Dict[int, str],
                 ps_timeline: Optional[List[Dict]] = None):
        self.packs = {p.component: p for p in packs}
        self.matcher = Matcher(packs)
        self.coverage = coverage
        self.pid_name: Dict[Tuple[int, int], str] = {(0, pid): n for pid, n in processes.items()}
        self.ps_snapshot = dict(processes)
        self.ps_timeline = list(ps_timeline or [])
        for snap in self.ps_timeline:
            for pid, n in snap["procs"].items():
                self.pid_name.setdefault((snap["boot"], pid), n)
        self.proc_starts: Dict[str, List[Tuple[int, int, Optional[float]]]] = collections.defaultdict(list)
        self.names_seen = set(processes.values()) | {n for s in self.ps_timeline for n in s["procs"].values()}
        self._started = set()
        self.recent: Deque[LogEvent] = collections.deque(maxlen=400)
        self.match: Optional[Tuple[LogStatement, str]] = None  # for the current event
        self.component: Optional[str] = None  # owner of the current event
        self.last_epoch: Optional[float] = None
        self.last_seq = 0
        # component -> reasons the session cannot support "No problem seen" for it
        self.cannot_tell: Dict[str, List[str]] = collections.defaultdict(list)
        # name -> component, for packages and processes from every pack
        self.owner_by_name: Dict[str, str] = {}
        self._owner_cache: Dict[str, Optional[str]] = {}
        for p in packs:
            for n in p.identity.get("processes", []) + p.identity.get("packages", []):
                self.owner_by_name.setdefault(n, p.component)

    # --- processes -----------------------------------------------------------------

    def track(self, ev: LogEvent) -> None:
        name = pid = None
        if ev.tag == "ActivityManager":
            m = RE_START_PROC.search(ev.msg)
            if m:
                pid, name = int(m.group(1)), m.group(2)
        elif ev.tag == "am_proc_start":
            m = RE_AM_PROC_START.match(ev.msg)
            if m:
                pid, name = int(m.group(1)), m.group(2)
        elif ev.tag == "AndroidRuntime":
            m = RE_PROCESS_PID.search(ev.msg)
            if m:
                self.pid_name[(ev.boot, int(m.group(2)))] = m.group(1)
                self.names_seen.add(m.group(1))
        if pid is not None:
            self.pid_name[(ev.boot, pid)] = name
            self.names_seen.add(name)
            if (ev.boot, pid) not in self._started:  # "Start proc" and am_proc_start report the same start
                self._started.add((ev.boot, pid))
                self.proc_starts[name].append((ev.boot, ev.seq, ev.epoch))

    def process_of(self, boot: int, pid: int) -> Optional[str]:
        return self.pid_name.get((boot, pid)) or self.pid_name.get((0, pid))

    def component_of_name(self, name: Optional[str]) -> Optional[str]:
        if not name:
            return None
        if name in self.owner_by_name:
            return self.owner_by_name[name]
        if name in self._owner_cache:
            return self._owner_cache[name]
        # Most specific pattern wins: "com.x.testpilot.nav*" before "com.x.testpilot*".
        hits = [(len(n), comp) for n, comp in self.owner_by_name.items() if name_matches(n, name)]
        comp = max(hits)[1] if hits else None
        self._owner_cache[name] = comp
        return comp

    def is_running(self, patterns: List[str]) -> bool:
        return any(any_matches(patterns, n) for n in self.names_seen)

    def component_of_event(self, ev: LogEvent) -> Optional[str]:
        if self.match:
            return self.match[1]
        comp = self.component_of_name(self.process_of(ev.boot, ev.pid))
        return comp or self.matcher.owner_of_tag(ev.tag)


class Detector:
    name = "base"

    def __init__(self, ctx: Context):
        self.ctx = ctx

    def feed(self, ev: LogEvent) -> None:
        pass

    def finish(self) -> List[Finding]:
        return []


def make_finding(ctx: Context, kind: str, severity: str, title: str, ev: LogEvent, lines: List[LogEvent],
                 process: Optional[str] = None, pid: Optional[int] = None, component: Optional[str] = None,
                 **data) -> Finding:
    process = process or ctx.process_of(ev.boot, pid if pid is not None else ev.pid)
    comp = component or ctx.component_of_name(process)
    return Finding(kind=kind, severity=severity, title=title, component=comp, process=process,
                   pid=pid if pid is not None else ev.pid, seq=ev.seq, epoch=ev.epoch, boot=ev.boot,
                   evidence=[Evidence(seq=e.seq, line=e.text()) for e in lines[:60]], data=data)
