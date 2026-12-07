"""Versioned data model shared by every stage.

Every stage reads and writes these types, so a stage can be replaced, moved to another
process or scaled out without changing the others. Bump the version when a field changes
meaning; readers refuse versions they do not know.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

EVENT_FORMAT_VERSION = 1

# Priority letters as logcat prints them; 'A' (assert) is printed as 'F' by modern logcat.
LEVEL_ORDER = "VDIWEF"


def level_rank(level: str) -> int:
    if level == "A":
        level = "F"
    i = LEVEL_ORDER.find(level)
    return i if i >= 0 else 0


# Verdicts, strongest first.
PROBLEM = "Problem"
SUSPICIOUS = "Suspicious"
NO_PROBLEM = "No problem seen"
CANNOT_TELL = "Cannot tell"

# Finding severities. Only these two change a verdict; "info" is listed but does not.
SEV_PROBLEM = "problem"
SEV_SUSPICIOUS = "suspicious"
SEV_INFO = "info"
SEVERITY_RANK = {SEV_PROBLEM: 0, SEV_SUSPICIOUS: 1, SEV_INFO: 2}


@dataclass
class LogEvent:
    """One log line. `seq` is the arrival order within a session and is the only order
    trusted inside a boot: the car clock can jump while the system runs."""

    seq: int
    buffer: str
    date: Optional[str]  # 'YYYY-MM-DD' or 'MM-DD'
    time: str  # 'HH:MM:SS.fff[fff]'
    epoch: Optional[float]
    uid: Optional[str]
    pid: int
    tid: int
    level: str
    tag: str
    msg: str
    boot: int = 0
    origin: str = ""  # where the raw text came from: file:line

    def stamp(self) -> str:
        return ("%s %s" % (self.date, self.time)) if self.date else self.time

    def text(self, width: int = 300) -> str:
        s = "%s %5d %5d %s %s: %s" % (self.stamp(), self.pid, self.tid, self.level, self.tag, self.msg)
        s = s.replace("\t", "    ")
        return s if len(s) <= width else s[: width - 3] + "..."

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["v"] = EVENT_FORMAT_VERSION
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "LogEvent":
        if d.get("v") != EVENT_FORMAT_VERSION:
            raise ValueError("unsupported event format version %r" % d.get("v"))
        d = dict(d)
        d.pop("v")
        return cls(**d)


@dataclass
class Evidence:
    seq: int
    line: str
    source: Optional[str] = None  # file:line of the statement that wrote it, when matched


@dataclass
class Finding:
    kind: str
    severity: str
    title: str
    component: Optional[str] = None
    process: Optional[str] = None
    pid: Optional[int] = None
    seq: int = 0
    epoch: Optional[float] = None
    boot: int = 0
    evidence: List[Evidence] = field(default_factory=list)
    data: Dict[str, Any] = field(default_factory=dict)
    caused_by: Optional[str] = None  # id of another finding, set by the correlator
    explanation: Optional[str] = None  # set by the explainer
    count: int = 1  # repeats folded into this finding

    @property
    def id(self) -> str:
        key = "%s|%s|%s|%d|%d" % (self.kind, self.component, self.process, self.boot, self.seq)
        return hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]

    def fold_key(self) -> str:
        """Findings with the same key are one problem repeated (explained once)."""
        return "%s|%s|%s|%s" % (self.kind, self.component, self.process, self.data.get("signature", self.title))

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["id"] = self.id
        return d


@dataclass
class Gap:
    start: Optional[float]
    end: Optional[float]
    reason: str
    boot: int = 0


@dataclass
class Coverage:
    """What the session could and could not see. Detectors read it, so missing evidence
    turns into "Cannot tell" and never into "No problem seen"."""

    mode: str = "file"  # file | bugreport | live
    buffers: Dict[str, Dict[str, Any]] = field(default_factory=dict)  # name -> first, last, count
    gaps: List[Gap] = field(default_factory=list)
    drops: List[Dict[str, Any]] = field(default_factory=list)  # epoch, count, how
    buffer_sizes: Dict[str, str] = field(default_factory=dict)
    level_props: Dict[str, str] = field(default_factory=dict)  # log.tag.* and friends
    boot_ids: List[str] = field(default_factory=list)
    build_type: Optional[str] = None  # user, userdebug, eng
    build_fingerprint: Optional[str] = None
    wrapped: List[str] = field(default_factory=list)  # buffers whose start was lost
    notes: List[str] = field(default_factory=list)

    def note_event(self, ev: LogEvent) -> None:
        b = self.buffers.setdefault(ev.buffer, {"first": ev.epoch, "last": ev.epoch, "count": 0})
        b["count"] += 1
        if ev.epoch is not None:
            if b["first"] is None or ev.epoch < b["first"]:
                b["first"] = ev.epoch
            if b["last"] is None or ev.epoch > b["last"]:
                b["last"] = ev.epoch

    def time_range(self):
        firsts = [b["first"] for b in self.buffers.values() if b.get("first") is not None]
        lasts = [b["last"] for b in self.buffers.values() if b.get("last") is not None]
        return (min(firsts) if firsts else None, max(lasts) if lasts else None)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ComponentResult:
    component: str
    verdict: str
    reasons: List[str] = field(default_factory=list)
    findings: List[Finding] = field(default_factory=list)
    match_rate: Optional[float] = None
    lines_seen: int = 0
    owner: Optional[str] = None
    pack_commit: Optional[str] = None
