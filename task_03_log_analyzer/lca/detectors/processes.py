"""Services that stop or restart, seen from process lists taken during the capture.

Logs only show a death when something logs it. A live capture also takes `ps -A` every
minute (or as configured), so a watched process that disappears between two lists, or comes
back with a new pid, is found even when it died silently. Watched processes are each
component's own processes and packages and the processes it depends on.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from ..core.model import SEV_PROBLEM, SEV_SUSPICIOUS, Evidence, Finding, LogEvent
from ..core.names import name_matches
from ..core.plugins import register_detector
from .base import Context, Detector


def _clock(epoch: float) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%H:%M:%S")


def _pids(procs: Dict[int, str], pattern: str) -> Dict[int, str]:
    return {pid: n for pid, n in procs.items() if name_matches(pattern, n)}


@register_detector("processes")
class ProcessWatch(Detector):
    name = "processes"

    def __init__(self, ctx: Context):
        super().__init__(ctx)
        self.snaps = sorted(ctx.ps_timeline, key=lambda s: (s["boot"], s["epoch"]))
        self.seq_at: Dict[int, Tuple[int, int]] = {}  # snapshot index -> (seq, boot) of the first line after it
        self._next = 0

    def feed(self, ev: LogEvent) -> None:
        while self._next < len(self.snaps):
            s = self.snaps[self._next]
            if ev.epoch is None or (ev.boot, ev.epoch) < (s["boot"], s["epoch"]):
                break
            self.seq_at[self._next] = (ev.seq, ev.boot)
            self._next += 1

    def _watched(self) -> List[Tuple[str, str, str]]:
        """(pattern, component, role) for every watched name."""
        out = []
        for p in self.ctx.packs.values():
            for n in p.identity.get("processes", []) + p.identity.get("packages", []):
                out.append((n, p.component, "own"))
            for n in p.interfaces.get("depends_on", []):
                out.append((n, p.component, "dependency"))
        return out

    def finish(self) -> List[Finding]:
        out: List[Finding] = []
        if len(self.snaps) < 2:
            return out
        watched = self._watched()
        for i in range(1, len(self.snaps)):
            a, b = self.snaps[i - 1], self.snaps[i]
            if a["boot"] != b["boot"]:
                continue  # a reboot is reported as a gap, not as every process stopping
            seq, boot = self.seq_at.get(i, (self.ctx.last_seq, b["boot"]))
            for pattern, comp, role in watched:
                before, after = _pids(a["procs"], pattern), _pids(b["procs"], pattern)
                if not before:
                    continue
                when = "between %s and %s" % (_clock(a["epoch"]), _clock(b["epoch"]))
                ev = [Evidence(seq=-1, line="(ps at %s) %s" % (_clock(a["epoch"]), ", ".join(
                          "%s pid %d" % (n, p) for p, n in sorted(before.items())))),
                      Evidence(seq=-1, line="(ps at %s) %s" % (_clock(b["epoch"]), ", ".join(
                          "%s pid %d" % (n, p) for p, n in sorted(after.items())) or "%s not running" % pattern))]
                name = next(iter(before.values()))
                if not after:
                    sev = SEV_PROBLEM if role == "dependency" else SEV_SUSPICIOUS
                    out.append(Finding(kind="process_gone", severity=sev, component=comp, process=name,
                                       pid=next(iter(before)), seq=seq, epoch=b["epoch"], boot=boot,
                                       title="%s stopped running %s%s" % (name, when,
                                             " (a dependency of %s)" % comp if role == "dependency" else ""),
                                       evidence=ev, data={"signature": "gone|%s" % pattern, "role": role}))
                elif not set(after) & set(before):
                    out.append(Finding(kind="process_restarted", severity=SEV_SUSPICIOUS, component=comp, process=name,
                                       pid=next(iter(after)), seq=seq, epoch=b["epoch"], boot=boot,
                                       title="%s restarted %s (pid %s -> %s)" % (
                                           name, when, ",".join(map(str, sorted(before))), ",".join(map(str, sorted(after)))),
                                       evidence=ev, data={"signature": "restart|%s" % pattern, "role": role}))
        return out

    @staticmethod
    def last_list(ctx: Context) -> Optional[Dict]:
        return max(ctx.ps_timeline, key=lambda s: (s["boot"], s["epoch"])) if ctx.ps_timeline else None
