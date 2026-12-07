"""Connect the log engine to the code engine: turn findings into a root-cause analysis.

For each Problem or Suspicious finding, code references are found in memory from:
  1. the source location the knowledge pack matched ("repo/path:line")
  2. Java/Kotlin stack frames  ("at a.b.C.m(C.java:29)")
  3. native backtrace frames  ("(Ns::Class::method(int)+44)")
  4. the exception message, to find where it is thrown ("HAL not available")
  5. the log text itself, searched across the component's and its dependencies' repos
Then, when a GitLab client is given, recent commits touching each referenced file are added.
Each component with a problem gets a summary: root cause, chain, code, suspected repo and owner.
Nothing here guesses: every reference is a line that exists in the stored source.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional

RE_JAVA_FRAME = re.compile(r"\bat ([\w$.]+)\.([\w$<>]+)\(([\w$]+\.(?:java|kt)):(\d+)\)")
RE_NATIVE_FRAME = re.compile(r"#\d+ pc [0-9a-fA-F]+\s+\S+ \(((?:[\w~]+::)+[\w~]+)\(")
RE_EXC_MSG = re.compile(r"(?:[\w$]+\.)+[A-Z][\w$]*(?:Exception|Error)(?::\s+(.+))?$")
RE_HEADER = re.compile(r"^.*? [VDIWEF] [^:]*?: ")
RE_SPLIT = re.compile(r"0x[0-9a-fA-F]+|\d+(?:\.\d+)?|[\"'`]|\s{2,}|/data/\S+|\S+@\S+")
PLATFORM = ("android.", "androidx.", "java.", "javax.", "kotlin.", "kotlinx.", "com.android.internal.", "dalvik.",
            "libcore.", "sun.", "jdk.")
CONTEXT = 6
MAX_REFS = 6


def _msg(line: str) -> str:
    return RE_HEADER.sub("", line, count=1)


def literal_chunks(msg: str, min_len: int = 10) -> List[str]:
    """Fixed parts of a runtime message, longest first (numbers, paths, quotes removed)."""
    parts = [p.strip(" :=,;()[]{}") for p in RE_SPLIT.split(msg)]
    parts = [p for p in parts if len(p) >= min_len]
    return sorted(set(parts), key=len, reverse=True)


class RcaEngine:
    def __init__(self, memory, repo_info: Optional[Dict[str, Dict[str, str]]] = None, gitlab=None,
                 log: Callable[[str], None] = lambda s: None):
        self.mem = memory
        self.repo_info = repo_info or {}
        self.gitlab = gitlab
        self.log = log
        self.known_repos = {r["repo"] for r in memory.repos()}
        self._commit_cache: Dict[tuple, List[Dict]] = {}
        self._pid_cache: Dict[str, Any] = {}

    # --- references -------------------------------------------------------------------------

    def _ref(self, kind: str, repo: str, path: str, line: int, why: str) -> Optional[Dict[str, Any]]:
        try:
            snip = self.mem.read(repo, path, max(1, line - CONTEXT), line + CONTEXT)
        except Exception:
            return None
        info = self.repo_info.get(repo, {})
        return {"kind": kind, "why": why, "repo": repo, "project": info.get("project", ""), "path": path, "line": line,
                "start": snip["start"], "end": snip["end"], "snippet": snip["text"],
                "component": info.get("component", ""), "owner": info.get("owner", "")}

    def _from_source(self, src: str) -> Optional[Dict]:
        path, _, line = src.rpartition(":")
        repo, _, rel = path.partition("/")
        if repo in self.known_repos and line.isdigit():
            return self._ref("log statement", repo, rel, int(line), "matched log statement")
        return None

    def _java_frames(self, lines: List[str]) -> List[Dict]:
        out = []
        for line in lines:
            m = RE_JAVA_FRAME.search(line)
            if not m:
                continue
            cls, method, fname, ln = m.groups()
            pkg = cls.split("$")[0].rsplit(".", 1)[0] if "." in cls else ""
            hits = self.mem.find_file("%s/%s" % (pkg.replace(".", "/"), fname) if pkg else fname, limit=3)
            if not hits and not cls.startswith(PLATFORM):
                hits = self.mem.find_file(fname, limit=3)
            for h in hits[:1]:
                r = self._ref("stack frame", h["repo"], h["path"], int(ln), "frame %s.%s" % (cls.rsplit(".", 1)[-1], method))
                if r:
                    out.append(r)
            if len(out) >= 3:
                break
        return out

    def _native_frames(self, lines: List[str]) -> List[Dict]:
        out = []
        for line in lines:
            m = RE_NATIVE_FRAME.search(line)
            if not m:
                continue
            sym = m.group(1)
            for h in self.mem.search(sym + "(", limit=3, per_file=1):
                r = self._ref("native frame", h["repo"], h["path"], h["line"], "definition or use of %s" % sym)
                if r:
                    out.append(r)
                    break
            if len(out) >= 2:
                break
        return out

    def _text_search(self, msg: str, why: str, repos: Optional[List[str]] = None) -> List[Dict]:
        for chunk in literal_chunks(msg)[:3]:
            hits = self.mem.search(chunk, repos=repos, limit=4, per_file=1)
            if hits:
                return [r for r in (self._ref("text match", h["repo"], h["path"], h["line"], why + ": \"%s\"" % chunk)
                                    for h in hits[:2]) if r]
        return []

    def refs_for(self, f: Dict[str, Any]) -> List[Dict]:
        lines = [e["line"] for e in f.get("evidence", [])]
        refs: List[Dict] = []
        for e in f.get("evidence", []):
            if e.get("source"):
                r = self._from_source(e["source"])
                if r:
                    refs.append(r)
                    break
        if f["kind"] == "startup_missing" and f["data"].get("source"):
            r = self._from_source(f["data"]["source"])
            if r:
                refs.append(r)
        refs += self._java_frames(lines)
        refs += self._native_frames(lines)
        if f["kind"] == "java_crash":
            for line in lines:
                m = RE_EXC_MSG.search(_msg(line).strip())
                if m and m.group(1):
                    refs += self._text_search(m.group(1), "exception message")
        if not refs and lines and not lines[0].startswith("("):
            refs += self._text_search(_msg(lines[0]), "log text")
        seen, uniq = set(), []
        for r in refs:
            k = (r["repo"], r["path"], r["line"])
            if k not in seen:
                seen.add(k)
                uniq.append(r)
        return uniq[:MAX_REFS]

    # --- GitLab history ---------------------------------------------------------------------

    def _recent_commits(self, ref: Dict) -> List[Dict]:
        if self.gitlab is None or not ref.get("project"):
            return []
        key = (ref["project"], ref["path"])
        if key not in self._commit_cache:
            try:
                info = self.repo_info.get(ref["repo"], {})
                self._commit_cache[key] = self.gitlab.file_commits(ref["project"], ref["path"], info.get("ref") or "HEAD", 3)
            except Exception as e:
                self.log("recent commits for %s: %s" % (ref["path"], e))
                self._commit_cache[key] = []
        return self._commit_cache[key]

    # --- whole result -------------------------------------------------------------------------

    def enrich(self, result: Dict[str, Any]) -> Dict[str, Any]:
        all_findings = [f for c in result["components"] for f in c["findings"]] + result["other_findings"]
        by_id = {f["id"]: f for f in all_findings}
        for f in all_findings:
            if f["severity"] == "info":
                continue
            f["code_refs"] = self.refs_for(f)
            for r in f["code_refs"][:2]:
                r["recent_commits"] = self._recent_commits(r)
        summaries = []
        for c in result["components"]:
            if c["verdict"] not in ("Problem", "Suspicious"):
                continue
            ranked = [f for f in c["findings"] if f["severity"] != "info"]
            ranked.sort(key=lambda f: (f["severity"] != "problem", f.get("caused_by") is not None, f["seq"]))
            top = ranked[0]
            root = top
            while root.get("caused_by") and root["caused_by"] in by_id and root is not by_id[root["caused_by"]]:
                root = by_id[root["caused_by"]]
            refs = (root.get("code_refs") or []) + [r for f in ranked[:4] for r in f.get("code_refs", [])]
            seen, code = set(), []
            for r in refs:
                k = (r["repo"], r["path"], r["line"])
                if k not in seen:
                    seen.add(k)
                    code.append(r)
            suspect = code[0] if code else None
            chain = [root["title"]] + [f["title"] for f in ranked if f is not root and f.get("caused_by")][:4]
            if suspect and suspect.get("owner"):
                owner = suspect["owner"]
            elif suspect:
                owner = "maintainers of %s (no owner configured)" % (suspect["project"] or suspect["repo"])
            else:
                owner = c.get("owner")
            summaries.append({
                "component": c["component"], "verdict": c["verdict"],
                "root_cause": {"title": root["title"], "component": root.get("component"), "process": root.get("process"),
                               "kind": root["kind"], "outside_component": root.get("component") != c["component"]},
                "chain": chain,
                "code_refs": code[:MAX_REFS],
                "suspected_repo": suspect["project"] or suspect["repo"] if suspect else None,
                "suggested_owner": owner or "unknown",
                "next_steps": self._next_steps(root, suspect),
            })
        result["rca"] = summaries
        return result

    @staticmethod
    def _next_steps(root: Dict, suspect: Optional[Dict]) -> List[str]:
        steps = []
        tr = (root.get("data") or {}).get("anr_trace")
        if tr:
            steps.append("Thread dump: %s" % tr["summary"])
        if root.get("explanation"):
            steps.append(root["explanation"])
        if suspect:
            steps.append("Start at %s line %d in %s." % (suspect["path"], suspect["line"], suspect["project"] or suspect["repo"]))
            rc = suspect.get("recent_commits") or []
            if rc:
                steps.append("Recent changes to that file: %s." % "; ".join("%s %s (%s)" % (x["id"], x["title"][:60], x["author"]) for x in rc))
        else:
            steps.append("No code for this finding is in memory yet: sync the owning repo, or add it as a dependency.")
        return steps
