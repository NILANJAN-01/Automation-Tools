"""Rules that hold on any Android device: crashes, ANRs, watchdog, restart loops, low-memory
kills, binder deaths and failures, SELinux denials and permission errors."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

from ..core.model import SEV_INFO, SEV_PROBLEM, SEV_SUSPICIOUS, Evidence, Finding, LogEvent
from ..core.plugins import register_detector
from .base import Context, Detector, make_finding

PLATFORM_FRAME = re.compile(r"^at (?:android\.|androidx\.|java\.|javax\.|kotlin\.|kotlinx\.|com\.android\.internal\.|dalvik\.|libcore\.|sun\.|jdk\.)")
RE_EXC = re.compile(r"((?:[a-zA-Z_][\w$]*\.)+[A-Z][\w$]*(?:Exception|Error|Throwable))")
RE_NATIVE_PROC = re.compile(r"pid: (\d+), tid: (\d+), name: (.*?)\s+>>> (.*?) <<<")
RE_SIGNAL = re.compile(r"signal (\d+) \((\w+)\)")
RE_FRAME0 = re.compile(r"#00 pc [0-9a-f]+\s+(\S+)(?: \(((?:[^()]|\([^()]*\))+)\))?")
RE_FATAL_SIGNAL = re.compile(r"Fatal signal (\d+) \((\w+)\).*?pid (\d+) \(([^)]*)\)")
RE_ANR_IN = re.compile(r"^ANR in ([\w.:]+)")
RE_AM_ANR = re.compile(r"^\[\d+,(\d+),([^,]+),[^,]*,(.*)\]$")
RE_RESTART = re.compile(r"Scheduling restart of crashed service ([\w./$]+) in (\d+)ms")
RE_INIT_EXIT = re.compile(r"Service '([^']+)' \(pid (\d+)\) (exited with status (\d+)|received signal (\d+)|killed by signal (\d+))")
RE_UPDATABLE = re.compile(r"process with updatable components '([^']+)' exited (\d+) times")
RE_LMK = re.compile(r"Kill '([^']+)' \((\d+)\), uid \d+, oom_score_adj (-?\d+)")
RE_AM_KILL = re.compile(r"^\[\d+,(\d+),([^,]+),(-?\d+),(.*)\]$")
RE_BINDER_FAIL = re.compile(r"FAILED BINDER TRANSACTION|Binder transaction failure|TransactionTooLargeException|binder: \d+:\d+ transaction failed")
RE_BINDER_DEATH = re.compile(r"(?i)DeadObjectException|binder ?died|death recipient|\bservice (?:has )?died\b|\bhal(?: service)? (?:has )?died\b|\bdied\b.*\bbinder\b")
RE_PROC_DIED = re.compile(r"^Process ([\w.:]+) \(pid (\d+)\) has died")
RE_AVC = re.compile(r"avc:\s+denied\s+\{ ([^}]+) \}")
RE_PERMISSION = re.compile(r"java\.lang\.SecurityException|Permission Denial")
RE_FROM_PID = re.compile(r"from pid=(\d+)")


def _kv(msg: str, key: str) -> Optional[str]:
    m = re.search(r"\b%s=(\"[^\"]*\"|\S+)" % key, msg)
    return m.group(1).strip('"') if m else None


class Blocks:
    """Collect consecutive lines of one multi-line report (same boot, pid, tid and tag).
    A block closes when its thread logs under another tag, or after `idle` other lines."""

    def __init__(self, on_close, idle=400):
        self.open: Dict[Tuple[int, int, int, str], List[LogEvent]] = {}
        self.on_close = on_close
        self.idle = idle

    def start(self, ev: LogEvent):
        key = (ev.boot, ev.pid, ev.tid, ev.tag)
        if key in self.open:
            self.on_close(self.open.pop(key))
        self.open[key] = [ev]

    def feed(self, ev: LogEvent) -> bool:
        key = (ev.boot, ev.pid, ev.tid, ev.tag)
        if key in self.open:
            self.open[key].append(ev)
            return True
        for k in [k for k, lines in self.open.items()
                  if (k[0] == ev.boot and k[1] == ev.pid and k[2] == ev.tid) or ev.seq - lines[-1].seq > self.idle]:
            self.on_close(self.open.pop(k))
        return False

    def close_all(self):
        for k in list(self.open):
            self.on_close(self.open.pop(k))


@register_detector("generic")
class GenericDetector(Detector):
    name = "generic"

    def __init__(self, ctx: Context):
        super().__init__(ctx)
        self.findings: List[Finding] = []
        self.blocks = Blocks(self._close)
        self.native_pids = set()
        self.fatal_signals: Dict[Tuple[int, int], LogEvent] = {}
        self.anr_pids = set()
        self.am_anrs: List[Tuple[LogEvent, int, str, str]] = []
        self.restarts: Dict[str, List[LogEvent]] = defaultdict(list)
        self.init_exits: Dict[str, List[LogEvent]] = defaultdict(list)
        self.grouped: Dict[str, Finding] = {}

    # --- streaming --------------------------------------------------------------------

    def feed(self, ev: LogEvent) -> None:
        if self.blocks.feed(ev):
            return
        tag, msg = ev.tag, ev.msg
        if tag == "AndroidRuntime" and "FATAL EXCEPTION" in msg:
            self.blocks.start(ev)
        elif tag == "DEBUG" and "*** *** ***" in msg:
            self.blocks.start(ev)
        elif tag == "ActivityManager" and RE_ANR_IN.match(msg):
            self.blocks.start(ev)
        elif tag == "Watchdog" and "WATCHDOG KILLING SYSTEM PROCESS" in msg:
            self.blocks.start(ev)
        elif tag == "libc" and "Fatal signal" in msg:
            m = RE_FATAL_SIGNAL.search(msg)
            if m:
                self.fatal_signals[(ev.boot, int(m.group(3)))] = ev
        elif tag == "am_anr":
            m = RE_AM_ANR.match(msg)
            if m:
                self.am_anrs.append((ev, int(m.group(1)), m.group(2), m.group(3)))
        elif tag == "ActivityManager" and "Scheduling restart of crashed service" in msg:
            m = RE_RESTART.search(msg)
            if m:
                self.restarts[m.group(1)].append(ev)
        elif tag == "init" and ("Service '" in msg or "updatable components" in msg):
            m = RE_INIT_EXIT.search(msg)
            if m and m.group(4) != "0":
                self.init_exits[m.group(1)].append(ev)
            m = RE_UPDATABLE.search(msg)
            if m:
                self.findings.append(make_finding(self.ctx, "restart_loop", SEV_PROBLEM,
                                                  "%s is crash-looping (init gave up)" % m.group(1), ev, [ev],
                                                  process=m.group(1), signature=m.group(1)))
        elif tag == "lowmemorykiller" and msg.startswith("Kill '"):
            m = RE_LMK.search(msg)
            if m:
                self._lmk(ev, m.group(1), int(m.group(2)), int(m.group(3)))
        elif tag == "am_kill":
            m = RE_AM_KILL.match(msg)
            if m and re.search(r"(?i)lmk|low ?mem", m.group(4)):
                self._lmk(ev, m.group(2), int(m.group(1)), int(m.group(3)))
        if "avc:" in msg and "denied" in msg:
            self._avc(ev)
        elif RE_BINDER_FAIL.search(msg):
            self._group(ev, "binder_failure", SEV_SUSPICIOUS, "Binder transaction failed")
        elif RE_PERMISSION.search(msg) and ev.level in "WEF":
            m = RE_FROM_PID.search(msg)
            pid = int(m.group(1)) if m else ev.pid
            self._group(ev, "permission_error", SEV_SUSPICIOUS, "Permission error", pid=pid)
        elif tag == "ActivityManager" and RE_PROC_DIED.match(msg):
            m = RE_PROC_DIED.match(msg)
            self.findings.append(make_finding(self.ctx, "process_died", SEV_INFO, "%s died" % m.group(1), ev, [ev],
                                              process=m.group(1), pid=int(m.group(2)), signature=m.group(1)))
        elif ev.level in "WEF" and RE_BINDER_DEATH.search(msg):
            self._group(ev, "binder_death", SEV_SUSPICIOUS, "Lost a binder connection (remote side died)")

    def _group(self, ev, kind, sev, title, pid=None):
        proc = self.ctx.process_of(ev.boot, pid if pid is not None else ev.pid)
        shape = re.sub(r"\d+", "<n>", ev.msg)[:120]
        key = "%s|%s|%s" % (kind, proc, shape)
        f = self.grouped.get(key)
        if f is None:
            f = make_finding(self.ctx, kind, sev, title, ev, [ev], pid=pid, signature=shape)
            self.grouped[key] = f
            self.findings.append(f)
        else:
            f.count += 1

    def _lmk(self, ev, proc, pid, adj):
        sev = SEV_PROBLEM if adj <= 200 else SEV_SUSPICIOUS if adj <= 700 else SEV_INFO
        what = "foreground or perceptible" if adj <= 200 else "service" if adj <= 700 else "cached"
        f = make_finding(self.ctx, "lmk_kill", sev, "Low-memory kill of %s process %s (adj %d)" % (what, proc, adj),
                         ev, [ev], process=proc, pid=pid, signature="%s|%s" % (proc, sev))
        self.findings.append(f)

    def _avc(self, ev):
        m = RE_AVC.search(ev.msg)
        if not m:
            return
        perms = m.group(1).strip()
        scon, tcon, tclass = _kv(ev.msg, "scontext"), _kv(ev.msg, "tcontext"), _kv(ev.msg, "tclass")
        permissive = _kv(ev.msg, "permissive") == "1"
        pid_s = _kv(ev.msg, "pid")
        pid = int(pid_s) if pid_s and pid_s.isdigit() else ev.pid
        comm = _kv(ev.msg, "comm")
        proc = self.ctx.process_of(ev.boot, pid) or comm
        key = "avc|%s|%s|%s|%s" % (scon, tcon, tclass, perms)
        f = self.grouped.get(key)
        if f is None:
            f = make_finding(self.ctx, "selinux_denial", SEV_INFO if permissive else SEV_SUSPICIOUS,
                             "SELinux denied { %s } %s -> %s:%s%s" % (perms, scon, tcon, tclass, " (permissive)" if permissive else ""),
                             ev, [ev], process=proc, pid=pid, signature=key)
            self.grouped[key] = f
            self.findings.append(f)
        else:
            f.count += 1

    # --- multi-line reports -------------------------------------------------------------

    def _close(self, lines: List[LogEvent]) -> None:
        first = lines[0]
        text = [e.msg for e in lines]
        if first.tag == "AndroidRuntime":
            self._java_crash(lines, text)
        elif first.tag == "DEBUG":
            self._native_crash(lines, text)
        elif first.tag == "ActivityManager":
            self._anr(lines, text)
        elif first.tag == "Watchdog":
            self.findings.append(make_finding(self.ctx, "watchdog", SEV_PROBLEM,
                                              "Watchdog killed system_server: %s" % first.msg.split(":", 1)[-1].strip()[:120],
                                              first, lines, process="system_server", signature="watchdog"))

    def _java_crash(self, lines, text):
        first = lines[0]
        proc, pid = None, first.pid
        for t in text:
            m = re.search(r"Process: ([\w.:]+), PID: (\d+)", t)
            if m:
                proc, pid = m.group(1), int(m.group(2))
                break
        if "SYSTEM PROCESS" in first.msg:
            proc = "system_server"
        exc, cause, frame = None, None, None
        for t in text[1:]:
            s = t.strip()
            if s.startswith("Caused by: "):
                m = RE_EXC.search(s)
                cause = m.group(1) if m else s[11:80]
            elif not s.startswith("at ") and exc is None:
                m = RE_EXC.search(s)
                if m:
                    exc = m.group(1)
            elif s.startswith("at ") and frame is None and not PLATFORM_FRAME.match(s):
                frame = s[3:]
        root = cause or exc or "unknown exception"
        title = "Java crash: %s%s" % (root, (" at " + frame) if frame else "")
        self.findings.append(make_finding(self.ctx, "java_crash", SEV_PROBLEM, title, first, lines,
                                          process=proc, pid=pid, exception=exc, caused_by_exception=cause, frame=frame,
                                          signature="%s|%s" % (root, frame)))

    def _native_crash(self, lines, text):
        parse_native(self, lines[0], lines, text)

    def _anr(self, lines, text):
        first = lines[0]
        proc = RE_ANR_IN.match(first.msg).group(1)
        pid, reason = None, None
        for t in text[1:]:
            if t.startswith("PID: "):
                pid = int(t[5:].strip()) if t[5:].strip().isdigit() else None
            elif t.startswith("Reason: "):
                reason = t[8:]
        self.anr_pids.add((first.boot, pid))
        title = "ANR in %s: %s" % (proc, (reason or "")[:120])
        self.findings.append(make_finding(self.ctx, "anr", SEV_PROBLEM, title, first, lines, process=proc,
                                          pid=pid, reason=reason, signature="%s|%s" % (proc, re.sub(r"\d+", "", reason or "")[:60])))

    def finish(self) -> List[Finding]:
        self.blocks.close_all()
        for (boot, pid), ev in self.fatal_signals.items():
            if (boot, pid) not in self.native_pids:
                m = RE_FATAL_SIGNAL.search(ev.msg)
                proc = self.ctx.process_of(boot, pid) or m.group(4)
                self.findings.append(make_finding(self.ctx, "native_crash", SEV_PROBLEM,
                                                  "Native crash: %s in %s" % (m.group(2), proc), ev, [ev],
                                                  process=proc, pid=pid, signal=m.group(2), signature="%s|%s" % (proc, m.group(2))))
        for ev, pid, proc, reason in self.am_anrs:
            if (ev.boot, pid) not in self.anr_pids:
                self.findings.append(make_finding(self.ctx, "anr", SEV_PROBLEM, "ANR in %s: %s" % (proc, reason[:120]),
                                                  ev, [ev], process=proc, pid=pid, reason=reason,
                                                  signature="%s|%s" % (proc, re.sub(r"\d+", "", reason)[:60])))
        for svc, evs in self.restarts.items():
            if len(evs) >= 3:
                self.findings.append(make_finding(self.ctx, "restart_loop", SEV_PROBLEM,
                                                  "Service %s restarted %d times after crashing" % (svc, len(evs)),
                                                  evs[0], evs, process=svc.split("/")[0], component=self.ctx.component_of_name(svc.split("/")[0]),
                                                  signature=svc))
        crashed = {f.process for f in self.findings if f.kind == "native_crash"}
        for name, evs in self.init_exits.items():
            if len(evs) < 3 and name in crashed:
                continue  # init reporting the crash already found; not a second problem
            sev = SEV_PROBLEM if len(evs) >= 3 else SEV_SUSPICIOUS
            title = ("Native service %s exited %d times" % (name, len(evs))) if len(evs) > 1 else \
                    ("Native service %s exited: %s" % (name, RE_INIT_EXIT.search(evs[0].msg).group(3)))
            self.findings.append(make_finding(self.ctx, "native_service_exit", sev, title, evs[0], evs,
                                              process=name, pid=int(RE_INIT_EXIT.search(evs[0].msg).group(2)),
                                              signature=name))
        return self.findings


def parse_native(det: "GenericDetector", first: LogEvent, lines: List[LogEvent], text: List[str]) -> None:
    pid, proc, sig, frame, abort, cause = first.pid, None, None, None, None, None
    for t in text:
        m = RE_NATIVE_PROC.search(t)
        if m and proc is None:
            pid, proc = int(m.group(1)), m.group(4)
        m = RE_SIGNAL.search(t)
        if m and sig is None and t.lstrip().startswith("signal"):
            sig = m.group(2)
        m = RE_FRAME0.search(t)
        if m and frame is None:
            frame = (m.group(2) or m.group(1)).split("+")[0]
        if t.strip().startswith("Abort message:"):
            abort = t.split(":", 1)[1].strip().strip("'")[:160]
        if t.strip().startswith("Cause:"):
            cause = t.split(":", 1)[1].strip()
    det.native_pids.add((first.boot, pid))
    title = "Native crash: %s in %s%s" % (sig or "signal", proc or "pid %d" % pid, (" at " + frame) if frame else "")
    det.findings.append(make_finding(det.ctx, "native_crash", SEV_PROBLEM, title, first, lines, process=proc, pid=pid,
                                     signal=sig, frame=frame, abort=abort, cause=cause,
                                     signature="%s|%s|%s" % (proc, sig, frame)))


def attach_anr_traces(ctx: Context, findings: List[Finding], artifacts) -> List[Finding]:
    """Add the thread dump to each ANR finding (matched by pid, else by process name), and
    report dumps whose ANR is no longer in the logs (the buffer wrapped) as ANRs of their own."""
    from ..collector.anr_traces import summaries_from_artifacts
    traces = summaries_from_artifacts(artifacts)
    if not traces:
        return findings
    anrs = [f for f in findings if f.kind == "anr"]
    for t in traces:
        hit = next((f for f in anrs if f.pid == t["pid"] and "anr_trace" not in f.data), None) or               next((f for f in anrs if f.process == t["process"] and "anr_trace" not in f.data), None)
        lines = [Evidence(seq=-1, line="(ANR trace %s) %s" % (t["source"].rsplit("/", 1)[-1], t["summary"]))]
        for c in t["chain"]:
            lines.append(Evidence(seq=-1, line='(thread "%s" tid=%s %s)' % (c["thread"], c["tid"], c["state"])))
        lines += [Evidence(seq=-1, line=("  " if f.startswith("#") else "  at ") + f) for f in t["frames"]]
        if hit is None:
            proc = t["process"]
            hit = Finding(kind="anr", severity=SEV_PROBLEM, title="ANR in %s: %s" % (proc, (t["subject"] or "from a thread dump")[:120]),
                          component=ctx.component_of_name(proc), process=proc, pid=t["pid"], seq=-1, boot=0,
                          data={"reason": t["subject"], "signature": "%s|%s" % (proc, re.sub(r"\d+", "", t["subject"] or "")[:60]),
                                "from_trace_only": True})
            findings.append(hit)
            anrs.append(hit)
        hit.data["anr_trace"] = {k: t[k] for k in ("source", "summary", "deadlock", "binder_call", "chain", "time", "subject")}
        hit.evidence = (hit.evidence + lines)[:90]
    return findings


def tombstone_findings(ctx: Context, artifacts, known_pids) -> List[Finding]:
    """Tombstones in a bug report survive when the crash buffer has wrapped."""
    out = []
    det = type("T", (), {})()
    det.ctx, det.findings, det.native_pids = ctx, out, set()
    for kind, name, text in artifacts:
        if kind != "tombstone":
            continue
        lines = text.splitlines()[:200]
        m = next((RE_NATIVE_PROC.search(l) for l in lines if RE_NATIVE_PROC.search(l)), None)
        if m and any(p == int(m.group(1)) for _, p in known_pids):
            continue
        fake = LogEvent(seq=-1, buffer="tombstone", date=None, time="", epoch=None, uid=None,
                        pid=int(m.group(1)) if m else 0, tid=0, level="F", tag="DEBUG", msg=name, origin=name)
        evs = [LogEvent(seq=-1, buffer="tombstone", date=None, time="", epoch=None, uid=None, pid=fake.pid, tid=0,
                        level="F", tag="DEBUG", msg=l, origin=name) for l in lines[:60]]
        parse_native(det, fake, evs, lines)
        out[-1].data["tombstone"] = name
    return out
