"""Text log formats -> LogEvent, streaming with bounded memory.

The primary format is what the collector asks for, `-v threadtime,uid,usec,year,UTC`:

    2026-12-07 10:00:00.123456  1000  1500  1533 I ActivityManager: Start proc ...

liblog's logprint.cpp builds it as "<time> <uid> <pid> <tid> <prio> <tag>: <msg>", where the
uid is a user name of 5 characters or less, or a number, and is present only with `uid`.
Plain `threadtime` (no year, ms) and the older `time` format are accepted too, so logs
people already have can be read.
"""
from __future__ import annotations

import calendar
import re
import time as _time
from typing import Iterable, Iterator, Optional

from ..core.model import LogEvent

RE_THREADTIME = re.compile(
    r"^(?:(?P<year>\d{4})-)?(?P<md>\d\d-\d\d)\s+(?P<time>\d\d:\d\d:\d\d(?:\.\d+)?)"
    r"(?:\s+(?P<zone>[+-]\d{4}))?\s+(?:(?P<uid>[A-Za-z_][\w.]*|\d+)\s+)?"
    r"(?P<pid>\d+)\s+(?P<tid>\d+)\s+(?P<level>[VDIWEFA])\s(?P<tag>.*?)\s*:(?: (?P<msg>.*))?$")
RE_TIME = re.compile(
    r"^(?:(?P<year>\d{4})-)?(?P<md>\d\d-\d\d)\s+(?P<time>\d\d:\d\d:\d\d(?:\.\d+)?)"
    r"(?:\s+(?P<zone>[+-]\d{4}))?\s+(?P<level>[VDIWEFA])/(?P<tag>.*?)\(\s*(?:(?P<uid>\w+):\s*)?(?P<pid>\d+)\):(?: (?P<msg>.*))?$")
RE_BUFFER_MARK = re.compile(r"^--------- (?:beginning of|switch to) (\w+)")


def to_epoch(year: Optional[str], md: str, hms: str, zone: Optional[str], default_year: int) -> Optional[float]:
    try:
        y = int(year) if year else default_year
        mo, d = int(md[:2]), int(md[3:5])
        hh, mm = int(hms[0:2]), int(hms[3:5])
        ss = float(hms[6:])
        t = calendar.timegm((y, mo, d, hh, mm, 0, 0, 0, 0)) + ss
    except (ValueError, IndexError):
        return None
    if zone:  # "+0530": the printed time is local, so subtract the offset
        sign = 1 if zone[0] == "+" else -1
        t -= sign * (int(zone[1:3]) * 3600 + int(zone[3:5]) * 60)
    return t


def parse_line(line: str, seq: int, buffer: str, default_year: int, boot: int = 0, origin: str = "") -> Optional[LogEvent]:
    m = RE_THREADTIME.match(line) or RE_TIME.match(line)
    if not m:
        return None
    g = m.groupdict()
    year = g.get("year")
    date = ("%s-%s" % (year, g["md"])) if year else g["md"]
    return LogEvent(
        seq=seq, buffer=buffer, date=date, time=g["time"],
        epoch=to_epoch(year, g["md"], g["time"], g.get("zone"), default_year),
        uid=g.get("uid"), pid=int(g["pid"]), tid=int(g["tid"]) if g.get("tid") else int(g["pid"]),
        level="F" if g["level"] == "A" else g["level"], tag=g["tag"].strip(), msg=(g.get("msg") or "").rstrip(),
        boot=boot, origin=origin)


class LineParser:
    """Stateful: tracks the current buffer from logcat's "--------- beginning of X" marks
    and numbers events in arrival order across every input fed to it."""

    def __init__(self, default_year: Optional[int] = None, start_seq: int = 0):
        self.default_year = default_year or _time.gmtime().tm_year
        self.seq = start_seq
        self.total = 0
        self.parsed = 0
        self.unparsed_samples = []

    def feed(self, lines: Iterable[str], buffer: str = "main", boot: int = 0, origin: str = "") -> Iterator[LogEvent]:
        current = buffer
        for n, raw in enumerate(lines, 1):
            line = raw.rstrip("\r\n")
            if not line:
                continue
            mark = RE_BUFFER_MARK.match(line)
            if mark:
                current = mark.group(1)
                continue
            self.total += 1
            ev = parse_line(line, self.seq, current, self.default_year, boot, "%s:%d" % (origin, n) if origin else "")
            if ev is None:
                if len(self.unparsed_samples) < 5:
                    self.unparsed_samples.append(line[:200])
                continue
            self.seq += 1
            self.parsed += 1
            yield ev
