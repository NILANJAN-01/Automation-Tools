"""One call for the app and the CLI: log engine -> code engine -> saved RCA report."""
from __future__ import annotations

import datetime
import json
import os
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

from ..analyze import analyze, learn_baseline
from ..collector.inputs import compare, open_for_analysis, open_inputs
from ..core.pack import KnowledgePack
from ..explainer.explain import Explainer
from ..report import render
from .rca import RcaEngine
from .secrets import load_token
from .workspace import Workspace


def gitlab_or_none(ws: Workspace, token: Optional[str], log: Callable[[str], None]):
    if not ws.config.gitlab_url:
        return None
    token = token or load_token(ws.config.gitlab_url)
    if not token:
        log("no GitLab token: recent commits are left out")
        return None
    try:
        return ws.gitlab(token)
    except Exception as e:
        log("GitLab not used: %s" % e)
        return None


def _name(paths: Sequence[str]) -> str:
    return " + ".join(os.path.basename(p.rstrip("/\\")) for p in paths)


def run_rca(ws: Workspace, input_path: Union[str, Sequence[str]], token: Optional[str] = None,
            components: Optional[List[str]] = None, explainer: Optional[Explainer] = None,
            log: Callable[[str], None] = lambda s: None, save: bool = True, since: Optional[float] = None,
            until: Optional[float] = None, compare_with: Union[None, str, Sequence[str]] = None) -> Dict[str, Any]:
    """Analyse one input, or several as one incident, then link findings to code.
    With `compare_with` (a good run), the report also says what is new in this one."""
    paths = [input_path] if isinstance(input_path, str) else list(input_path)
    packs = [p for p in ws.packs() if not components or p.component in components]
    if not packs:
        log("no knowledge packs yet: only generic findings (sync a component first)")
    log("reading %s" % _name(paths))
    session = open_inputs(paths, packs, since, until, log)
    log("analysing logs with %d component pack(s)" % len(packs))
    result = analyze(session, packs, explainer, input_name=_name(paths))
    if compare_with:
        good_paths = [compare_with] if isinstance(compare_with, str) else list(compare_with)
        log("analysing the good run %s for comparison" % _name(good_paths))
        good = analyze(open_inputs(good_paths, packs, since=None, until=None, log=log), packs, explainer,
                       input_name=_name(good_paths))
        result["comparison"] = compare(good, result)
        log("comparison: %s" % result["comparison"]["summary"])
    log("looking up code in memory (%s)" % (ws.memory_note or "opening"))
    RcaEngine(ws.memory, ws.repo_owner(), gitlab_or_none(ws, token, log), log).enrich(result)
    if save:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]  # ms: two runs in one second must not collide
        base = os.path.join(ws.path, "reports", "rca-%s" % stamp)
        with open(base + ".json", "w", encoding="utf-8") as f:
            f.write(render.to_json(result))
        with open(base + ".html", "w", encoding="utf-8") as f:
            f.write(render.to_html(result))
        result["saved_to"] = base + ".html"
        log("report saved: %s" % result["saved_to"])
    return result


def learn(ws: Workspace, component: str, inputs: List[str]) -> KnowledgePack:
    path = ws.pack_path(component)
    pack = KnowledgePack.load(path)
    learn_baseline(pack, [open_for_analysis(p, [pack]) for p in inputs])
    pack.save(path)
    return pack
