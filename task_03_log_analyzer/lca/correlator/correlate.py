"""Order findings and link effects to causes.

Within a boot the arrival order (`seq`) is trusted, not the wall clock. A death (crash,
native service exit, low-memory kill, watchdog) is taken as the cause of a later effect
(binder death, crash, ANR, error path) in another process when it came shortly before and:
- the effect's component declares the dead process as a dependency, or
- the effect's evidence names the dead process or component, or
- the effect is a binder death that followed within a few seconds.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from ..core.model import Finding
from ..core.pack import KnowledgePack

DEATHS = {"native_crash", "java_crash", "native_service_exit", "lmk_kill", "watchdog", "process_died", "restart_loop",
          "process_gone"}
EFFECTS = {"binder_death", "java_crash", "anr", "error_path", "never_seen", "car_service_trouble",
           "startup_missing", "restart_loop", "native_crash", "vehicle_property_error",
           "dependency_missing", "process_restarted", "process_gone"}
DEATH_RANK = {"native_crash": 3, "java_crash": 3, "watchdog": 3, "restart_loop": 2, "native_service_exit": 2,
              "lmk_kill": 2, "process_died": 1, "process_gone": 1}
WINDOW_S = 10.0
WINDOW_SEQ = 3000
BINDER_WINDOW_S = 3.0
PS_EFFECTS = {"process_gone", "process_restarted"}
PS_WINDOW_S = 900.0  # longest process-list interval offered


def _close_enough(cause: Finding, effect: Finding, window: float) -> bool:
    if cause.boot != effect.boot or cause.seq >= effect.seq:
        return False
    if cause.epoch is not None and effect.epoch is not None:
        return 0 <= effect.epoch - cause.epoch <= window
    return effect.seq - cause.seq <= WINDOW_SEQ


def correlate(findings: List[Finding], packs: Dict[str, KnowledgePack]) -> List[Finding]:
    findings.sort(key=lambda f: (f.boot, f.seq))
    deaths = [f for f in findings if f.kind in DEATHS and f.process]
    for eff in findings:
        if eff.kind not in EFFECTS:
            continue
        pack = packs.get(eff.component) if eff.component else None
        deps = set(pack.interfaces.get("depends_on", [])) if pack else set()
        text = " ".join(e.line for e in eff.evidence[:20])
        best: Optional[Finding] = None
        for d in deaths:
            if d is eff:
                continue
            if eff.kind in PS_EFFECTS:
                # Seen in a process list up to one interval later: the same process's own death explains it.
                if d.process != eff.process or d.kind in PS_EFFECTS or not _close_enough(d, eff, PS_WINDOW_S):
                    continue
                named, binder = True, False
            else:
                if d.process == eff.process or not _close_enough(d, eff, WINDOW_S):
                    continue
                if d.kind == "process_died" and eff.kind == "java_crash":
                    continue  # the death line usually follows the crash it reports
                named = d.process in deps or d.process in text or (d.component and d.component in text)
                binder = eff.kind == "binder_death" and _close_enough(d, eff, BINDER_WINDOW_S)
            # Prefer a full crash report over an exit or "has died" line, then the latest.
            if (named or binder) and (best is None or (DEATH_RANK[d.kind], d.seq) > (DEATH_RANK[best.kind], best.seq)):
                best = d
        if best is not None:
            eff.caused_by = best.id
    return findings


def root_of(f: Finding, by_id: Dict[str, Finding]) -> Finding:
    seen = set()
    while f.caused_by and f.caused_by in by_id and f.id not in seen:
        seen.add(f.id)
        f = by_id[f.caused_by]
    return f


def fold(findings: List[Finding]) -> List[Finding]:
    """One repeated problem becomes one finding with a count."""
    out: Dict[str, Finding] = {}
    for f in findings:
        k = f.fold_key()
        if k in out:
            out[k].count += f.count
            out[k].data.setdefault("also_at_seq", []).append(f.seq)
        else:
            out[k] = f
    return list(out.values())


# When several detectors fire on the same line, the most specific finding keeps it.
LINE_RANK = {"java_crash": 0, "native_crash": 0, "anr": 0, "watchdog": 0, "restart_loop": 0,
             "native_service_exit": 0, "lmk_kill": 0, "selinux_denial": 0, "startup_missing": 0,
             "dependency_missing": 0, "error_path": 1, "rate": 1, "error_path_known": 1,
             "binder_death": 2, "binder_failure": 2, "permission_error": 2, "process_died": 2}


def _rank(f: Finding) -> int:
    if f.kind == "never_seen":
        return 3 if f.data.get("unmatched") else 1
    return LINE_RANK.get(f.kind, 4)


def dedupe_lines(findings: List[Finding]) -> List[Finding]:
    claimed = set()
    keep = []
    for f in sorted(findings, key=_rank):
        seqs = {e.seq for e in f.evidence if e.seq >= 0}
        if seqs and seqs <= claimed:
            continue
        claimed |= seqs
        keep.append(f)
    keep.sort(key=lambda f: (f.boot, f.seq))
    return keep
