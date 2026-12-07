"""Read a bug report (zip or its main .txt) or a plain logcat file into a Session.

A bug report holds only what survived in the buffers, so the coverage record says which
buffers were present and that their start may have been lost.
"""
from __future__ import annotations

import gzip
import io
import os
import re
import zipfile
from typing import Dict, Iterator, List, Optional, Tuple

from ..core.model import Coverage
from .session import Session, TextSource

RE_SECTION = re.compile(r"^------ (.+?) \((.*)\) ------$")
RE_SECTION_END = re.compile(r"^------ [\d.]+s was the duration of '")
RE_PROP = re.compile(r"^\[([^\]]+)\]: \[(.*)\]$")
LOG_SECTIONS = {"SYSTEM LOG": "main", "EVENT LOG": "events", "RADIO LOG": "radio",
                "LAST LOGCAT": "last", "SECURITY LOG": "security", "STATS LOG": "stats"}
LEVEL_PROP_PREFIXES = ("log.tag", "persist.log.tag", "logd.", "persist.logd.", "ro.logd.")


def decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    if data[:3] == b"\xef\xbb\xbf":
        data = data[3:]
    head = data[:2000]
    if head and head.count(b"\x00") > len(head) // 4:  # UTF-16 without BOM (Windows redirect)
        return data.decode("utf-16-le" if head[1:2] == b"\x00" else "utf-16-be", "replace")
    return data.decode("utf-8", "replace")


def is_bugreport_text(head: str) -> bool:
    return "== dumpstate:" in head or "------ SYSTEM LOG (" in head


def _encoding(head: bytes) -> Optional[str]:
    """None for UTF-8 (read as bytes, fastest); otherwise the codec for a text stream."""
    if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "utf-16"
    if head[:3] == b"\xef\xbb\xbf":
        return "utf-8-sig"
    h = head[:2000]
    if h and h.count(b"\x00") > len(h) // 4:  # UTF-16 without BOM (Windows redirect)
        return "utf-16-le" if h[1:2] == b"\x00" else "utf-16-be"
    return None


def read_input(path: str) -> Session:
    """Bug report zip, bug report text, .gz or plain logcat text. Plain logs are streamed
    from disk, never loaded whole, so their size is limited only by the disk."""
    if os.path.isdir(path):
        return Session.load(path)
    with open(path, "rb") as f:
        magic = f.read(4)
    if magic[:2] == b"PK":
        return read_bugreport_zip(path)
    opener = gzip.open if magic[:2] == b"\x1f\x8b" else open
    with opener(path, "rb") as f:
        head = f.read(65536)
    name = os.path.basename(path)
    if is_bugreport_text(decode(head)[:20000]):
        with opener(path, "rb") as f:
            return parse_bugreport_text(decode(f.read()), name)
    s = Session(coverage=Coverage(mode="file"))
    s.sources.append(TextSource(name=name, path=path, buffer="main", encoding=_encoding(head)))
    s.coverage.notes.append("plain log file: buffer sizes, level properties and drops are unknown")
    return s


def read_bugreport_zip(path: str) -> Session:
    with zipfile.ZipFile(path) as z:
        names = [i.filename for i in z.infolist() if not i.filename.endswith("/")]
        main = [n for n in names if re.search(r"(^|/)bugreport[^/]*\.txt$", n)]
        if not main:
            raise IOError("no bugreport-*.txt inside %s" % path)
        s = parse_bugreport_text(decode(z.read(main[0])), os.path.basename(path) + "!" + main[0])
        for n in names:
            if re.search(r"(^|/)FS/data/tombstones/tombstone_\d+$", n):
                s.artifacts.append(("tombstone", n, decode(z.read(n))))
            elif re.search(r"(^|/)FS/data/anr/(anr_|traces)[^/]*$", n):
                s.artifacts.append(("anr", n, decode(z.read(n))[:200000]))
    return s


def sections(text: str) -> Iterator[Tuple[str, str, List[str]]]:
    """(title, command, lines) for each "------ TITLE (cmd) ------" section."""
    title, cmd, buf = None, None, []
    for line in text.splitlines():
        m = RE_SECTION.match(line)
        if m:
            if title is not None:
                yield title, cmd, buf
            title, cmd, buf = m.group(1), m.group(2), []
            continue
        if RE_SECTION_END.match(line):
            if title is not None:
                yield title, cmd, buf
            title, cmd, buf = None, None, []
            continue
        if title is not None:
            buf.append(line)
    if title is not None:
        yield title, cmd, buf


def parse_bugreport_text(text: str, name: str) -> Session:
    cov = Coverage(mode="bugreport")
    s = Session(coverage=cov)
    m = re.search(r"^Build fingerprint: '([^']+)'", text[:20000], re.M)
    if m:
        cov.build_fingerprint = m.group(1)
    m = re.search(r"^== dumpstate: (\S+ \S+)", text[:2000], re.M)
    if m:
        s.meta["dumpstate_time"] = m.group(1)
    for title, cmd, lines in sections(text):
        base = title.split(" (")[0]
        if base in LOG_SECTIONS:
            s.sources.append(TextSource(name="%s#%s" % (name, base), text="\n".join(lines),
                                        buffer=LOG_SECTIONS[base]))
        elif base == "SYSTEM PROPERTIES":
            for line in lines:
                pm = RE_PROP.match(line)
                if pm:
                    s.props[pm.group(1)] = pm.group(2)
        elif base.startswith("PROCESSES") or base == "PROCESSES AND THREADS":
            s.processes.update(parse_ps(lines))
        elif base == "VM TRACES AT LAST ANR":
            # dumpstate's copy of the last ANR dump; "VM TRACES JUST NOW" is its own snapshot, not an ANR
            if any(l.startswith("----- pid ") for l in lines):
                s.artifacts.append(("anr", "%s#%s" % (name, base), "\n".join(lines)))
        elif "boot_id" in cmd:
            ids = [l.strip() for l in lines if re.match(r"^[0-9a-f-]{36}$", l.strip())]
            cov.boot_ids.extend(ids)
    apply_props(s)
    if not s.sources:
        cov.notes.append("no log sections found in the bug report")
    cov.notes.append("bug report: holds only what was still in the buffers when it was taken")
    return s


def apply_props(s: Session) -> None:
    cov = s.coverage
    cov.build_type = s.props.get("ro.build.type", cov.build_type)
    cov.build_fingerprint = s.props.get("ro.build.fingerprint", cov.build_fingerprint)
    for k, v in s.props.items():
        if k.startswith(LEVEL_PROP_PREFIXES):
            cov.level_props[k] = v
        if k.startswith("persist.logd.size") or k == "ro.logd.size":
            cov.buffer_sizes[k] = v


def parse_ps(lines: List[str]) -> Dict[int, str]:
    """pid -> name from `ps -A` style output (header gives the PID and NAME columns)."""
    out: Dict[int, str] = {}
    pid_col = tid_col = None
    for line in lines:
        cols = line.split()
        if not cols:
            continue
        if "PID" in cols and cols[-1] in ("NAME", "CMD", "CMDLINE", "COMMAND", "ARGS"):
            pid_col = cols.index("PID")
            tid_col = cols.index("TID") if "TID" in cols else None
            continue
        if pid_col is not None and len(cols) > pid_col + 1 and cols[pid_col].isdigit():
            if tid_col is not None and (len(cols) <= tid_col or cols[tid_col] != cols[pid_col]):
                continue  # `ps -T`: keep the main thread row only
            out[int(cols[pid_col])] = cols[-1]
    return out
