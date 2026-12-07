"""Run the pipeline on one session: parse, match, detect, correlate, explain, judge."""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Dict, List, Optional

from .collector.session import Session
from .core.model import (CANNOT_TELL, NO_PROBLEM, PROBLEM, SEV_INFO, SEV_PROBLEM, SEV_SUSPICIOUS, SEVERITY_RANK,
                         SUSPICIOUS, ComponentResult, Finding, LogEvent)
from .core.pack import KnowledgePack, line_shape
from .core.plugins import DETECTORS
from .correlator.correlate import correlate, dedupe_lines, fold, root_of
from .detectors import automotive, component, generic, processes  # noqa: F401  (register detectors)
from .detectors.base import Context
from .detectors.generic import attach_anr_traces, tombstone_findings
from .explainer.explain import Explainer
from .indexer.build import refresh_expected
from .parser.formats import LineParser

VERSION = "0.1.0"
LIMITS = [
    "Silent faults (a wrong value with no log line) cannot be found from logs.",
    "Lines are matched to source by template; logging wrappers, concatenated strings and "
    "obfuscated (R8) code lower the match rate shown for each component.",
    "Production (user) builds expose less than userdebug: some buffers, tombstones and ANR traces may be missing.",
]
RE_DROP_CHATTY = re.compile(r"expire (\d+) lines?")
HIDING = {"S": "all lines", "SUPPRESS": "all lines", "E": "warnings and below", "ERROR": "warnings and below",
          "F": "errors and below", "FATAL": "errors and below", "A": "errors and below", "ASSERT": "errors and below"}


def _note_drop(ev: LogEvent, session: Session) -> None:
    if ev.tag == "liblog" and ev.msg.strip().isdigit():
        session.coverage.drops.append({"epoch": ev.epoch, "seq": ev.seq, "count": int(ev.msg.strip()),
                                       "how": "liblog could not write to logd (dropped counter)"})
    elif ev.tag == "chatty" and "expire" in ev.msg:
        m = RE_DROP_CHATTY.search(ev.msg)
        if m:
            session.coverage.drops.append({"epoch": ev.epoch, "seq": ev.seq, "count": int(m.group(1)),
                                           "how": "logd pruned lines from a busy uid"})


def hidden_tags(pack: KnowledgePack, props: Dict[str, str]) -> List[str]:
    out = []
    for key in ("log.tag", "persist.log.tag"):
        v = props.get(key, "").upper()
        if v in HIDING:
            out.append("%s=%s hides %s for every tag" % (key, v, HIDING[v]))
    for tag in pack.identity.get("tags", []):
        for key in ("log.tag." + tag, "persist.log.tag." + tag):
            v = props.get(key, "").upper()
            if v in HIDING:
                out.append("%s=%s hides %s" % (key, v, HIDING[v]))
    return out


def global_reasons(session: Session, parser: LineParser) -> List[str]:
    cov = session.coverage
    out = []
    if parser.parsed == 0:
        out.append("no log lines could be read from the input")
    for g in cov.gaps:
        out.append("logs missing (%s) from %s to %s" % (g.reason, g.start, g.end if g.end is not None else "the next boot"))
    if cov.drops:
        out.append("%d log lines were dropped or pruned during the capture" % sum(d["count"] for d in cov.drops))
    return out


def run_pipeline(session: Session, packs: List[KnowledgePack]):
    ctx = Context(packs, session.coverage, session.processes, session.ps_timeline)
    dets = [cls(ctx) for cls in DETECTORS.values()]
    parser = LineParser(default_year=_year_hint(session))
    comp_lines, comp_matched = Counter(), Counter()
    for ev in session.events(parser):
        ctx.track(ev)
        ctx.match = ctx.matcher.match(ev)
        comp = ctx.component_of_event(ev)
        ctx.component = comp
        if comp:
            comp_lines[comp] += 1
            if ctx.match:
                comp_matched[comp] += 1
        _note_drop(ev, session)
        for d in dets:
            d.feed(ev)
        ctx.recent.append(ev)
        ctx.last_seq = ev.seq
        if ev.epoch is not None and (ctx.last_epoch is None or ev.epoch > ctx.last_epoch):
            ctx.last_epoch = ev.epoch
    ctx.match = ctx.component = None
    findings: List[Finding] = []
    for d in dets:
        findings.extend(d.finish())
    known = {(f.boot, f.pid) for f in findings if f.kind == "native_crash"}
    findings.extend(tombstone_findings(ctx, session.artifacts, known))
    findings = attach_anr_traces(ctx, findings, session.artifacts)
    return ctx, parser, findings, comp_lines, comp_matched


def _year_hint(session: Session) -> Optional[int]:
    ts = session.meta.get("dumpstate_time")
    return int(ts[:4]) if ts and ts[:4].isdigit() else None


def analyze(session: Session, packs: List[KnowledgePack], explainer: Optional[Explainer] = None,
            input_name: str = "") -> Dict[str, Any]:
    ctx, parser, findings, comp_lines, comp_matched = run_pipeline(session, packs)
    packs_by = {p.component: p for p in packs}
    findings = correlate(findings, packs_by)
    findings = dedupe_lines(fold(findings))
    (explainer or Explainer()).explain_all(findings)
    by_id = {f.id: f for f in findings}
    g_reasons = global_reasons(session, parser)

    results: List[ComponentResult] = []
    for pack in packs:
        mine = [f for f in findings if f.component == pack.component]
        mine.sort(key=lambda f: (SEVERITY_RANK[f.severity], f.boot, f.seq))
        lines = comp_lines[pack.component]
        res = ComponentResult(component=pack.component, verdict=NO_PROBLEM, findings=mine,
                              lines_seen=lines, owner=pack.owner, pack_commit=pack.source_commit,
                              match_rate=(comp_matched[pack.component] / lines) if lines else None)
        reasons = (list(g_reasons) + hidden_tags(pack, session.coverage.level_props) + ctx.cannot_tell.get(pack.component, [])
                   + session.meta.get("component_reasons", {}).get(pack.component, []))
        running = ctx.is_running(pack.identity.get("processes", []) + pack.identity.get("packages", []))
        if lines == 0 and not running:
            reasons.append("no log lines from this component and no sign its process ran")
        sev = {f.severity for f in mine}
        if SEV_PROBLEM in sev:
            res.verdict = PROBLEM
        elif SEV_SUSPICIOUS in sev:
            res.verdict = SUSPICIOUS
        elif reasons:
            res.verdict = CANNOT_TELL
        res.reasons = list(dict.fromkeys(reasons))
        for f in mine:
            root = root_of(f, by_id)
            if root is not f:
                f.data["root_cause"] = {"id": root.id, "title": root.title, "component": root.component,
                                        "process": root.process}
        results.append(res)

    owned = {p.component for p in packs}
    other = [f for f in findings if f.component not in owned]
    other.sort(key=lambda f: (SEVERITY_RANK[f.severity], f.boot, f.seq))
    cov = session.coverage
    first, last = cov.time_range()
    return {
        "tool": "LogAnalyzer", "version": VERSION, "input": input_name,
        "coverage": cov.to_dict(), "time_range": [first, last],
        "parse": {"lines": parser.total, "parsed": parser.parsed, "unparsed_samples": parser.unparsed_samples},
        "components": [{"component": r.component, "verdict": r.verdict, "reasons": r.reasons,
                        "match_rate": r.match_rate, "lines_seen": r.lines_seen, "owner": r.owner,
                        "pack_commit": r.pack_commit, "findings": [f.to_dict() for f in r.findings]}
                       for r in results],
        "other_findings": [f.to_dict() for f in other],
        "limits": LIMITS + (["The capture holds only what was still in the buffers; earlier lines may have wrapped away."]
                            if cov.mode in ("bugreport", "file") else []),
    }


def learn_baseline(pack: KnowledgePack, sessions: List[Session]) -> KnowledgePack:
    """Add healthy runs to a pack's baseline: how often each statement is logged, and the
    shapes of warning lines no statement matched."""
    for s in sessions:
        ctx = Context([pack], s.coverage, s.processes)
        counts, shapes = Counter(), Counter()
        for ev in s.events(LineParser(default_year=_year_hint(s))):
            ctx.track(ev)
            ctx.match = ctx.matcher.match(ev)
            if ctx.match:
                counts[ctx.match[0].id] += 1
                continue
            if ctx.component_of_event(ev) == pack.component and ev.level in "WEF":
                shapes[line_shape(ev.tag, ev.msg)] += 1
        first, last = s.coverage.time_range()
        b = pack.baseline
        b.runs += 1
        b.minutes += max((last - first) / 60.0, 0.0) if first is not None and last is not None else 0.0
        for sid, n in counts.items():
            b.counts[sid] = b.counts.get(sid, 0) + n
            b.seen_in_runs[sid] = b.seen_in_runs.get(sid, 0) + 1
        for sh, n in shapes.items():
            b.shapes[sh] = b.shapes.get(sh, 0) + n
    refresh_expected(pack)
    return pack
