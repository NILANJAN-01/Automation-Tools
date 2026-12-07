"""Rules that come from the knowledge packs: error paths, missing startup lines, unusual
rates, lines never seen in healthy runs, and dependencies that are not running."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Dict, List, Tuple

from ..core.model import SEV_INFO, SEV_PROBLEM, SEV_SUSPICIOUS, Evidence, Finding, LogEvent, level_rank
from ..core.names import any_matches
from ..core.pack import KnowledgePack, LogStatement, line_shape
from ..core.plugins import register_detector
from .base import Context, Detector

GENERIC_TAGS = {"AndroidRuntime", "DEBUG", "libc", "System.err", "ActivityManager", "chatty", "audit", "auditd"}
RATE_FACTOR = 5.0
RATE_MIN_COUNT = 20
STARTUP_GRACE_S = 30.0
STARTUP_GRACE_LINES = 2000
MAX_NEW_LINES = 20


def _ev_evidence(ev: LogEvent, st: LogStatement = None) -> Evidence:
    return Evidence(seq=ev.seq, line=ev.text(), source=st.source if st else None)


@register_detector("component")
class ComponentDetector(Detector):
    name = "component"

    def __init__(self, ctx: Context):
        super().__init__(ctx)
        self.stmt: Dict[str, Tuple[KnowledgePack, LogStatement]] = {}
        for pack in ctx.packs.values():
            for st in pack.log_catalogue:
                self.stmt[st.id] = (pack, st)
        self.counts: Counter = Counter()
        self.samples: Dict[str, List[LogEvent]] = defaultdict(list)
        self.last_seen: Dict[Tuple[str, int], int] = {}  # (sid, boot) -> last seq
        self.new_lines: Dict[Tuple[str, str], List] = {}

    def feed(self, ev: LogEvent) -> None:
        m = self.ctx.match
        if m:
            st, _ = m
            self.counts[st.id] += 1
            if len(self.samples[st.id]) < 5:
                self.samples[st.id].append(ev)
            self.last_seen[(st.id, ev.boot)] = ev.seq
            return
        comp = self.ctx.component
        if comp is None or ev.level not in "WEF" or ev.tag in GENERIC_TAGS:
            return
        pack = self.ctx.packs.get(comp)
        if pack is None or pack.baseline.runs == 0:
            return
        shape = line_shape(ev.tag, ev.msg)
        if shape in pack.baseline.shapes:
            return
        key = (comp, shape)
        if key in self.new_lines:
            self.new_lines[key][1] += 1
        elif sum(1 for k in self.new_lines if k[0] == comp) < MAX_NEW_LINES:
            self.new_lines[key] = [ev, 1]

    def _session_minutes(self) -> float:
        first, last = self.ctx.coverage.time_range()
        return max((last - first) / 60.0, 0.0) if first is not None and last is not None else 0.0

    def finish(self) -> List[Finding]:
        out: List[Finding] = []
        minutes = self._session_minutes()
        for sid, count in self.counts.items():
            pack, st = self.stmt[sid]
            b = pack.baseline
            evs = self.samples[sid]
            ev = evs[0]
            in_base = b.seen_in_runs.get(sid, 0) > 0
            data = {"statement": sid, "template": st.template, "source": st.source, "method": st.method,
                    "signature": sid}
            if not in_base and st.error_path:
                sev = SEV_PROBLEM if (st.level in "EF" and b.runs > 0) else SEV_SUSPICIOUS
                kind, title = "error_path", "Error path logged in %s: %s" % (st.method, st.template[:100])
            elif not in_base and b.runs > 0 and level_rank(st.level) >= level_rank("W"):
                sev, kind = SEV_SUSPICIOUS, "never_seen"
                title = "Warning never seen in %d healthy runs: %s" % (b.runs, st.template[:100])
            elif in_base and b.minutes > 0 and minutes > 0 and count >= RATE_MIN_COUNT:
                base_rate = b.counts.get(sid, 0) / b.minutes
                rate = count / minutes
                if rate <= RATE_FACTOR * base_rate:
                    continue
                sev, kind = SEV_SUSPICIOUS, "rate"
                title = "Logged %.1f/min, healthy runs %.2f/min: %s" % (rate, base_rate, st.template[:100])
                data.update(rate=rate, baseline_rate=base_rate)
            elif in_base and st.error_path:
                sev, kind = SEV_INFO, "error_path_known"
                title = "Error path also seen in healthy runs: %s" % st.template[:100]
            else:
                continue
            f = Finding(kind=kind, severity=sev, title=title, component=pack.component,
                        process=self.ctx.process_of(ev.boot, ev.pid), pid=ev.pid, seq=ev.seq, epoch=ev.epoch,
                        boot=ev.boot, evidence=[_ev_evidence(e, st) for e in evs], data=data, count=count)
            out.append(f)

        for (comp, shape), (ev, n) in self.new_lines.items():
            out.append(Finding(kind="never_seen", severity=SEV_SUSPICIOUS,
                               title="Line never seen in healthy runs: %s" % shape[:120], component=comp,
                               process=self.ctx.process_of(ev.boot, ev.pid), pid=ev.pid, seq=ev.seq, epoch=ev.epoch,
                               boot=ev.boot, evidence=[_ev_evidence(ev)], data={"shape": shape, "signature": shape,
                                                                                 "unmatched": True}, count=n))

        for pack in self.ctx.packs.values():
            out.extend(self._startup(pack))
            out.extend(self._dependencies(pack))
        return out

    def _startup(self, pack: KnowledgePack) -> List[Finding]:
        if not pack.expected_startup:
            return []
        patterns = pack.identity.get("processes", []) + pack.identity.get("packages", [])
        starts = []
        for name, lst in self.ctx.proc_starts.items():
            if any_matches(patterns, name):
                starts.extend(lst)
        if not starts:
            self.ctx.cannot_tell[pack.component].append(
                "component start is not in the captured window, so expected startup lines were not checked")
            return []
        out = []
        for boot, seq, epoch in starts:
            long_enough = (epoch is not None and self.ctx.last_epoch is not None
                           and self.ctx.last_epoch - epoch >= STARTUP_GRACE_S) or self.ctx.last_seq - seq >= STARTUP_GRACE_LINES
            if not long_enough:
                self.ctx.cannot_tell[pack.component].append("capture ended too soon after the component started")
                continue
            missing = [sid for sid in pack.expected_startup if self.last_seen.get((sid, boot), -1) < seq]
            for sid in missing:
                st = pack.statement(sid)
                if st is None:
                    continue
                out.append(Finding(kind="startup_missing", severity=SEV_PROBLEM,
                                   title="Expected startup line missing: %s" % st.template[:100],
                                   component=pack.component, seq=seq, epoch=epoch, boot=boot,
                                   evidence=[Evidence(seq=-1, line="(expected after the process start at seq %d)" % seq + " %s/%s: %s" % (st.level, st.tag, st.template), source=st.source)],
                                   data={"statement": sid, "source": st.source, "signature": sid}))
        return out

    def _dependencies(self, pack: KnowledgePack) -> List[Finding]:
        out = []
        last = max(self.ctx.ps_timeline, key=lambda s: (s["boot"], s["epoch"])) if self.ctx.ps_timeline else None
        for dep in pack.interfaces.get("depends_on", []):
            if last is not None:
                # The latest process list decides: running earlier is not running now.
                if not any(any_matches([dep], n) for n in last["procs"].values()):
                    out.append(Finding(kind="dependency_missing", severity=SEV_PROBLEM,
                                       title="Dependency %s is not running (last process list)" % dep, component=pack.component,
                                       seq=self.ctx.last_seq, epoch=last["epoch"], boot=last["boot"],
                                       evidence=[Evidence(seq=-1, line="%s absent from the process list taken at the end" % dep)],
                                       data={"dependency": dep, "signature": dep}))
                continue
            seen = self.ctx.is_running([dep])
            if seen:
                continue
            if self.ctx.ps_snapshot:
                out.append(Finding(kind="dependency_missing", severity=SEV_PROBLEM,
                                   title="Dependency %s is not running" % dep, component=pack.component,
                                   seq=0, evidence=[Evidence(seq=0, line="%s absent from the process list and the logs" % dep)],
                                   data={"dependency": dep, "signature": dep}))
            else:
                self.ctx.cannot_tell[pack.component].append(
                    "no process list in this capture: could not check that %s is running" % dep)
        return out
