"""Render an analysis result as text, JSON or a single self-contained HTML page."""
from __future__ import annotations

import datetime
import html
import json
from typing import Any, Dict, List, Optional

VERDICT_CLASS = {"Problem": "problem", "Suspicious": "suspicious", "No problem seen": "ok", "Cannot tell": "unknown"}


def _ts(epoch) -> str:
    if epoch is None:
        return "?"
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def to_json(result: Dict[str, Any]) -> str:
    return json.dumps(result, indent=1, default=str)


def _finding_text(f: Dict[str, Any], indent: str = "    ") -> List[str]:
    out = ["%s[%s] %s%s" % (indent, f["severity"], f["title"], ("  (x%d)" % f["count"]) if f["count"] > 1 else "")]
    rc = f["data"].get("root_cause")
    if rc:
        out.append("%s  root cause: %s (%s)" % (indent, rc["title"], rc.get("component") or rc.get("process")))
    if f.get("explanation"):
        out.append("%s  why: %s" % (indent, f["explanation"]))
    if f["data"].get("anr_trace"):
        out.append("%s  thread dump: %s" % (indent, f["data"]["anr_trace"]["summary"]))
    for e in f["evidence"][:6]:
        out.append("%s  | %s%s" % (indent, e["line"][:200], ("   <- " + e["source"]) if e.get("source") else ""))
    if len(f["evidence"]) > 6:
        out.append("%s  | ... %d more lines" % (indent, len(f["evidence"]) - 6))
    for r in f.get("code_refs", [])[:3]:
        out.append("%s  code: %s %s:%d (%s)" % (indent, r["project"] or r["repo"], r["path"], r["line"], r["why"]))
    return out


def to_text(result: Dict[str, Any], show_info: bool = False) -> str:
    cov = result["coverage"]
    first, last = result["time_range"]
    out = ["LogAnalyzer %s: %s" % (result["version"], result["input"]),
           "capture: %s, %s to %s, %d/%d lines parsed, buffers: %s" % (
               cov["mode"], _ts(first), _ts(last), result["parse"]["parsed"], result["parse"]["lines"],
               ", ".join("%s(%d)" % (k, v["count"]) for k, v in sorted(cov["buffers"].items())) or "none")]
    if cov.get("build_fingerprint"):
        out.append("build: %s" % cov["build_fingerprint"])
    for n in cov.get("notes", []):
        out.append("note: %s" % n)
    out.append("")
    cmp_ = result.get("comparison")
    if cmp_:
        out.append("COMPARED WITH %s: %s" % (cmp_["good"], cmp_["summary"]))
        for v in cmp_["verdicts"]:
            if v["before"] != v["after"]:
                out.append("  verdict %s: %s -> %s" % (v["component"], v["before"], v["after"]))
        for f in cmp_["new"]:
            out.append("  new:   [%s] %s" % (f["severity"], f["title"]))
        for m in cmp_["more_often"]:
            out.append("  more:  %s (%d -> %d)" % (m["finding"]["title"], m["before"], m["after"]))
        for f in cmp_["gone"]:
            out.append("  gone:  [%s] %s" % (f["severity"], f["title"]))
        out.append("")
    for r in result.get("rca", []):
        out.append("RCA %s: %s" % (r["component"], r["verdict"].upper()))
        out.append("  root cause: %s%s" % (r["root_cause"]["title"],
                                         " (outside this component)" if r["root_cause"]["outside_component"] else ""))
        out.append("  route to:   %s   suspected repo: %s" % (r["suggested_owner"], r["suspected_repo"] or "unknown"))
        for x in r["code_refs"][:3]:
            out.append("  code:       %s %s:%d  %s" % (x["project"] or x["repo"], x["path"], x["line"], x["why"]))
        for n in r["next_steps"]:
            out.append("  next:       %s" % n)
        out.append("")
    for c in result["components"]:
        mr = "%.0f%%" % (100 * c["match_rate"]) if c["match_rate"] is not None else "n/a"
        out.append("== %s: %s   (lines %d, matched to source %s%s)" % (
            c["component"], c["verdict"].upper(), c["lines_seen"], mr, (", owner " + c["owner"]) if c["owner"] else ""))
        for r in c["reasons"]:
            out.append("    cannot fully see: %s" % r)
        for f in c["findings"]:
            if f["severity"] != "info" or show_info:
                out.extend(_finding_text(f))
        out.append("")
    other = [f for f in result["other_findings"] if f["severity"] != "info" or show_info]
    if other:
        out.append("== Other processes (no knowledge pack)")
        for f in other:
            out.extend(_finding_text(f))
        out.append("")
    out.append("Limits:")
    out.extend("  - " + l for l in result["limits"])
    return "\n".join(out)


CSS = """
body{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1d1d1f;max-width:1200px}
h1{font-size:20px} h2{font-size:16px;margin:24px 0 8px}
.v{display:inline-block;padding:2px 8px;border-radius:4px;font-weight:600;font-size:12px}
.problem{background:#fde2e1;color:#9b1c1c}.suspicious{background:#fdf1d6;color:#7a4b00}
.ok{background:#dff3e4;color:#1e5b2f}.unknown{background:#e8e8ed;color:#3a3a3c}
table{border-collapse:collapse;width:100%} td,th{border-bottom:1px solid #e5e5ea;padding:6px 8px;text-align:left;vertical-align:top}
pre{background:#f5f5f7;padding:8px;overflow-x:auto;font-size:12px;margin:4px 0}
.rca{border:1px solid #e5e5ea;border-radius:8px;padding:4px 14px;margin:10px 0}
.code{margin:6px 0 12px} h3{font-size:15px}
details{margin:6px 0 10px} summary{cursor:pointer} .muted{color:#6e6e73} .src{color:#0a58ca}
"""


_e = html.escape


def code_ref_html(r: Dict[str, Any]) -> str:
    e = _e
    lines = r["snippet"].split("\n")
    body = "\n".join(("<b>%5d &gt; %s</b>" if n == r["line"] else "%5d   %s") % (n, e(t))
                     for n, t in zip(range(r["start"], r["start"] + len(lines)), lines))
    commits = "".join("<li>%s %s &middot; %s %s</li>" % (e(c["id"]), e(c["title"]), e(c["author"]), e(c["date"]))
                      for c in r.get("recent_commits", []))
    return ("<div class='code'><div class='muted'>%s &middot; <b>%s:%d</b> &middot; %s</div><pre>%s</pre>%s</div>" % (
        e(r["project"] or r["repo"]), e(r["path"]), r["line"], e(r["why"]), body,
        ("<ul class='muted'>%s</ul>" % commits) if commits else ""))


def rca_html(r: Dict[str, Any]) -> str:
    e = _e
    p = ["<div class='rca'><h3>%s <span class='v %s'>%s</span></h3>" % (
        e(r["component"]), VERDICT_CLASS[r["verdict"]], e(r["verdict"]))]
    p.append("<p><b>Root cause:</b> %s%s</p>" % (e(r["root_cause"]["title"]),
             " <i>(outside this component)</i>" if r["root_cause"]["outside_component"] else ""))
    if len(r["chain"]) > 1:
        p.append("<p><b>Chain:</b> %s</p>" % " &rarr; ".join(e(x) for x in r["chain"]))
    p.append("<p><b>Route to:</b> %s &middot; <b>Suspected repo:</b> %s</p>" % (
        e(r["suggested_owner"]), e(r["suspected_repo"] or "unknown")))
    p.append("<ul>%s</ul>" % "".join("<li>%s</li>" % e(n) for n in r["next_steps"]))
    p.extend(code_ref_html(x) for x in r["code_refs"][:3])
    p.append("</div>")
    return "".join(p)


def finding_html(f: Dict[str, Any], open_: Optional[bool] = None) -> str:
    e = _e
    cls = {"problem": "problem", "suspicious": "suspicious"}.get(f["severity"], "unknown")
    is_open = f["severity"] == "problem" if open_ is None else open_
    s = ["<details%s><summary><span class='v %s'>%s</span> %s%s</summary>" % (
        " open" if is_open else "", cls, e(f["severity"]), e(f["title"]),
        (" <span class='muted'>&times;%d</span>" % f["count"]) if f["count"] > 1 else "")]
    rc = f["data"].get("root_cause")
    if rc:
        s.append("<p>Root cause: %s</p>" % e(rc["title"]))
    if f.get("explanation"):
        s.append("<p>%s</p>" % e(f["explanation"]))
    tr = f["data"].get("anr_trace")
    if tr:
        s.append("<p><b>Thread dump:</b> %s <span class='muted'>(%s)</span></p>" % (e(tr["summary"]), e(tr["source"])))
    s.append("<pre>%s</pre>" % "\n".join(
        e(x["line"]) + ("  <span class='src'>&larr; %s</span>" % e(x["source"]) if x.get("source") else "")
        for x in f["evidence"][:40]))
    s.extend(code_ref_html(r) for r in f.get("code_refs", []))
    s.append("</details>")
    return "".join(s)


def comparison_html(c: Dict[str, Any]) -> str:
    e = _e
    p = ["<h2>Compared with a good run</h2><p class='muted'>good: %s &middot; %s</p>" % (e(c["good"]), e(c["summary"]))]
    changed = [v for v in c["verdicts"] if v["before"] != v["after"]]
    if changed:
        p.append("<table><tr><th>Component</th><th>Good run</th><th>This run</th></tr>%s</table>" % "".join(
            "<tr><td>%s</td><td><span class='v %s'>%s</span></td><td><span class='v %s'>%s</span></td></tr>" % (
                e(v["component"]), VERDICT_CLASS.get(v["before"], "unknown"), e(v["before"]),
                VERDICT_CLASS.get(v["after"], "unknown"), e(v["after"])) for v in changed))
    for title, items in (("New in this run", c["new"]), ("No longer seen", c["gone"])):
        if items:
            p.append("<h3>%s</h3><ul>%s</ul>" % (title, "".join(
                "<li><span class='v %s'>%s</span> %s</li>" % ({"problem": "problem"}.get(f["severity"], "suspicious"),
                                                              e(f["severity"]), e(f["title"])) for f in items)))
    if c["more_often"]:
        p.append("<h3>Much more frequent</h3><ul>%s</ul>" % "".join(
            "<li>%s: %d &rarr; %d</li>" % (e(m["finding"]["title"]), m["before"], m["after"]) for m in c["more_often"]))
    return "".join(p)


def page(body: str, title: str = "LogAnalyzer report") -> str:
    return "<!DOCTYPE html><html><head><meta charset='utf-8'><title>%s</title><style>%s</style></head><body>%s</body></html>" % (
        _e(title), CSS, body)


def to_html(result: Dict[str, Any]) -> str:
    e = _e
    cov = result["coverage"]
    first, last = result["time_range"]
    p = ["<h1>LogAnalyzer report</h1>",
         "<p class='muted'>%s &middot; %s capture &middot; %s to %s &middot; %d of %d lines parsed</p>" % (
             e(result["input"]), e(cov["mode"]), _ts(first), _ts(last), result["parse"]["parsed"], result["parse"]["lines"])]
    p.append("<table><tr><th>Component</th><th>Verdict</th><th>Lines</th><th>Matched to source</th><th>Owner</th></tr>")
    for c in result["components"]:
        mr = "%.0f%%" % (100 * c["match_rate"]) if c["match_rate"] is not None else "n/a"
        p.append("<tr><td><a href='#%s'>%s</a></td><td><span class='v %s'>%s</span></td><td>%d</td><td>%s</td><td>%s</td></tr>" % (
            e(c["component"]), e(c["component"]), VERDICT_CLASS[c["verdict"]], e(c["verdict"]), c["lines_seen"], mr, e(c["owner"] or "")))
    p.append("</table>")
    if result.get("comparison"):
        p.append(comparison_html(result["comparison"]))
    if result.get("rca"):
        p.append("<h2>Root-cause analysis</h2>")
        p.extend(rca_html(r) for r in result["rca"])
    for c in result["components"]:
        p.append("<h2 id='%s'>%s <span class='v %s'>%s</span></h2>" % (e(c["component"]), e(c["component"]),
                                                                      VERDICT_CLASS[c["verdict"]], e(c["verdict"])))
        for r in c["reasons"]:
            p.append("<p class='muted'>Cannot fully see: %s</p>" % e(r))
        p.extend(finding_html(f) for f in c["findings"])
    if result["other_findings"]:
        p.append("<h2>Other processes (no knowledge pack)</h2>")
        p.extend(finding_html(f) for f in result["other_findings"])
    p.append("<h2>Coverage</h2><pre>%s</pre>" % e(json.dumps(cov, indent=1, default=str)))
    p.append("<h2>Limits</h2><ul>%s</ul>" % "".join("<li>%s</li>" % e(l) for l in result["limits"]))
    return page("\n".join(p))
