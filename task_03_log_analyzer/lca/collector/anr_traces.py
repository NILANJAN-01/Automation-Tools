"""ANR thread dumps (/data/anr/anr_*, or "VM TRACES AT LAST ANR" in a bug report).

When an app does not respond, system_server asks it to dump every thread's stack. The log
line only says *that* the app hung; the dump says *where*: which thread was blocked, on
which lock, held by which thread, or which binder call it was waiting for.

`parse_traces` reads the dump into processes and threads; `summarize` follows the main
thread's lock chain (with deadlock detection) and binder calls into one sentence plus the
frames that matter, so the RCA step can open the code at those frames.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

RE_PROC_START = re.compile(r"^----- pid (\d+) at (\S+ \S+?)(?:[+-]\d{4})? -----")
RE_PROC_END = re.compile(r"^----- end (\d+) -----")
RE_CMDLINE = re.compile(r"^Cmd line: (.*)")
RE_THREAD = re.compile(r'^"(.*)"(?: daemon)?(?: prio=\d+)? (?:tid=(\d+) )?(\w[\w ()]*?)\s*$')
RE_NATIVE_THREAD = re.compile(r'^"(.*)" sysTid=(\d+)')
RE_SYSTID = re.compile(r"\bsysTid=(\d+)")
RE_JAVA_AT = re.compile(r"^\s+at (.+)$")
RE_NATIVE_AT = re.compile(r"^\s+(?:native: )?(#\d+ pc [0-9a-f]+\s+.*)$")
RE_WAIT_LOCK = re.compile(r"^\s+- waiting to lock <(0x[0-9a-f]+)>.*?held by thread (\d+)")
RE_LOCKED = re.compile(r"^\s+- locked <(0x[0-9a-f]+)>")
RE_SUBJECT = re.compile(r"^Subject: (.*)")
RE_BINDER_PROXY = re.compile(r"([\w$.]+?)(?:\$Stub)?\$Proxy\.(\w+)\(")
PLATFORM = ("android.", "androidx.", "java.", "javax.", "kotlin.", "kotlinx.", "com.android.internal.",
            "dalvik.", "libcore.", "sun.", "jdk.", "com.android.server.")


@dataclass
class Thread:
    name: str
    tid: Optional[int]
    state: str
    sys_tid: Optional[int] = None
    frames: List[str] = field(default_factory=list)  # "at ..." frames and native frames, top first
    waiting_lock: Optional[str] = None
    waiting_on_tid: Optional[int] = None
    locked: List[str] = field(default_factory=list)


@dataclass
class ProcessDump:
    pid: int
    time: str
    cmdline: str = ""
    threads: List[Thread] = field(default_factory=list)

    def thread(self, tid: int) -> Optional[Thread]:
        return next((t for t in self.threads if t.tid == tid), None)

    def main(self) -> Optional[Thread]:
        return next((t for t in self.threads if t.name == "main"), None) or (self.threads[0] if self.threads else None)


def parse_traces(text: str) -> (Optional[str], List[ProcessDump]):
    """Returns (subject, processes). The subject is the ANR reason in anr_* files."""
    subject, procs = None, []
    cur: Optional[ProcessDump] = None
    th: Optional[Thread] = None
    for line in text.splitlines():
        if subject is None and cur is None:
            m = RE_SUBJECT.match(line)
            if m:
                subject = m.group(1).strip()
                continue
        m = RE_PROC_START.match(line)
        if m:
            cur = ProcessDump(pid=int(m.group(1)), time=m.group(2))
            procs.append(cur)
            th = None
            continue
        if cur is None:
            continue
        if RE_PROC_END.match(line):
            cur, th = None, None
            continue
        m = RE_CMDLINE.match(line)
        if m:
            cur.cmdline = m.group(1).strip()
            continue
        if line.startswith('"'):
            m = RE_NATIVE_THREAD.match(line)
            if m:
                th = Thread(name=m.group(1), tid=None, state="Native", sys_tid=int(m.group(2)))
            else:
                m = RE_THREAD.match(line)
                if not m:
                    th = None
                    continue
                th = Thread(name=m.group(1), tid=int(m.group(2)) if m.group(2) else None, state=m.group(3).strip())
            cur.threads.append(th)
            continue
        if th is None:
            continue
        if line.lstrip().startswith("|"):
            m = RE_SYSTID.search(line)
            if m:
                th.sys_tid = int(m.group(1))
            continue
        m = RE_WAIT_LOCK.match(line)
        if m:
            th.waiting_lock, th.waiting_on_tid = m.group(1), int(m.group(2))
            continue
        m = RE_LOCKED.match(line)
        if m:
            th.locked.append(m.group(1))
            continue
        m = RE_JAVA_AT.match(line) or RE_NATIVE_AT.match(line)
        if m and len(th.frames) < 60:
            th.frames.append(m.group(1).strip())
    return subject, procs


def _app_frame(frames: List[str]) -> Optional[str]:
    for f in frames:
        if "(" in f and not f.startswith(PLATFORM + ("#",)) and "Native method" not in f:
            return f
    return None


def _binder_call(frames: List[str]) -> Optional[str]:
    if not any("BinderProxy.transact" in f or "IPCThreadState::transact" in f for f in frames[:12]):
        return None
    for f in frames:
        m = RE_BINDER_PROXY.search(f)
        if m:
            return "%s.%s" % (m.group(1).rsplit(".", 1)[-1], m.group(2))
    return "an unknown binder interface"


def _describe(t: Thread) -> str:
    call = _binder_call(t.frames)
    if call:
        return "is waiting on a binder call to %s (the other side is slow, blocked or dead)" % call
    app = _app_frame(t.frames)
    if t.state in ("Runnable", "Native") and app:
        return "is busy in %s (state %s)" % (app, t.state)
    if app:
        return "is %s at %s" % (t.state.lower(), app)
    return "is %s%s" % (t.state.lower(), (" at " + t.frames[0]) if t.frames else "")


def summarize(proc: ProcessDump, subject: Optional[str] = None, source: str = "") -> Dict:
    """Follow the main thread: lock chain (up to 6 hops, deadlocks found), binder waits."""
    main = proc.main()
    out = {"source": source, "pid": proc.pid, "process": proc.cmdline or "pid %d" % proc.pid,
           "time": proc.time, "subject": subject, "threads": len(proc.threads)}
    if main is None:
        out.update(summary="The trace has no threads for this process.", frames=[], chain=[])
        return out
    chain, seen, t, deadlock = [main], {id(main)}, main, False
    while t.waiting_on_tid is not None and len(chain) < 6:
        nxt = proc.thread(t.waiting_on_tid)
        if nxt is None:
            break
        if id(nxt) in seen:
            deadlock = True
            break
        chain.append(nxt)
        seen.add(id(nxt))
        t = nxt
    out["chain"] = [{"thread": c.name, "tid": c.tid, "state": c.state, "app_frame": _app_frame(c.frames),
                     "binder_call": _binder_call(c.frames), "frames": c.frames[:12]} for c in chain]
    out["deadlock"] = deadlock
    out["binder_call"] = next((c["binder_call"] for c in out["chain"] if c["binder_call"]), None)
    last = chain[-1]
    if deadlock:
        names = " -> ".join('"%s"' % c.name for c in chain) + ' -> "%s"' % chain[0].name if len(chain) > 1 else '"main"'
        s = "Deadlock: %s each wait for a lock the next one holds." % names
    elif len(chain) > 1:
        s = 'The main thread is %s, waiting for a lock held by "%s" (tid %s), which %s.' % (
            main.state.lower(), last.name, last.tid, _describe(last))
    else:
        s = "The main thread %s." % _describe(main)
    out["summary"] = s
    # The frames worth opening, culprit first: the last thread in the chain, then main.
    frames, seen_f = [], set()
    for c in reversed(chain):
        for f in c.frames[:12]:
            if f not in seen_f:
                seen_f.add(f)
                frames.append(f)
    out["frames"] = frames[:24]
    return out


def summaries_from_artifacts(artifacts) -> List[Dict]:
    """Every ANR dump among a session's artifacts, one summary per dumped process that
    looks like the ANR target (the first process in each dump), without duplicates."""
    out, seen = [], set()
    for kind, name, text in artifacts:
        if kind != "anr":
            continue
        subject, procs = parse_traces(text)
        if not procs:
            continue
        p = procs[0]
        key = (p.pid, p.time)
        if key in seen:
            continue
        seen.add(key)
        out.append(summarize(p, subject, name))
    return out
