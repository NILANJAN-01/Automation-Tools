"""Index log statements in Java and Kotlin source.

Handles android.util.Log, Slog, Slogf and Timber out of the box, plus wrappers an OEM
profile declares. Tags written as constants are resolved within the file and then across
the component (two passes, see build.py).
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Dict, List, Optional

from ..core.pack import LogStatement
from ..core.plugins import register_indexer
from . import source_scan as ss

LEVELS = {"v": "V", "d": "D", "i": "I", "w": "W", "e": "E", "wtf": "E"}

DEFAULT_WRAPPERS = [
    {"call": r"(?:android\.util\.)?Log", "tag_arg": 0, "msg_arg": 1, "format": False},
    {"call": r"(?:android\.util\.)?Slog", "tag_arg": 0, "msg_arg": 1, "format": False},
    {"call": r"Slogf", "tag_arg": 0, "msg_arg": 1, "format": True},
    {"call": r"Timber", "tag_arg": None, "msg_arg": 0, "format": True},
]

LIFECYCLE = {"onCreate", "onStart", "onBootPhase", "init", "start", "onStartUser", "onUserStarting",
             "onServiceConnected", "onCarServiceReady", "onCarServiceConnected"}

RE_CONST = re.compile(
    r"(?:static\s+final|final\s+static|const\s+val|private\s+val|val)\s+(?:String\s+)?(\w+)\s*(?::\s*String)?\s*=\s*"
    r"(\"(?:[^\"\\]|\\.)*\"|[\w.]+(?:\.class\.getSimpleName\(\)|::class\.java\.simpleName)|[\w.]+)\s*;?")
RE_SIMPLE_NAME = re.compile(r"^(?:(\w+)\.class\.getSimpleName\(\)|(\w+)::class(?:\.java)?\.simpleName|getClass\(\)\.getSimpleName\(\)|javaClass\.simpleName|this::class\.java\.simpleName)$")
RE_PACKAGE = re.compile(r"^\s*package\s+([\w.]+)", re.M)


def collect_constants(path: str, src: str) -> Dict[str, str]:
    """NAME -> raw value expression, for this file. Keys are also given as Class.NAME."""
    consts: Dict[str, str] = {}
    cls = os.path.splitext(os.path.basename(path))[0]
    for m in RE_CONST.finditer(src):
        consts[m.group(1)] = m.group(2)
        consts["%s.%s" % (cls, m.group(1))] = m.group(2)
    return consts


class CallIndexer:
    """Finds wrapper calls and turns their arguments into LogStatements."""

    kotlin = False
    language = "java"

    def __init__(self, wrappers: Optional[List[dict]] = None):
        self.specs = []
        for w in list(DEFAULT_WRAPPERS) + list(wrappers or []):
            if "level" in w:  # one fixed method, e.g. "CarLog.e"
                rx = re.compile(r"(?<![\w.])%s\s*\(" % re.escape(w["call"]).replace(r"\.", r"\s*\.\s*"))
                self.specs.append((rx, w, lambda m, lv=w["level"]: lv))
            else:
                rx = re.compile(r"(?<![\w.])%s\s*\.\s*(v|d|i|w|e|wtf)\s*\(" % w["call"])
                self.specs.append((rx, w, lambda m: LEVELS[m.group(1)]))

    def resolve_tag(self, expr: str, local: Dict[str, str], glob: Dict[str, str], cls: Optional[str], depth=0) -> Optional[str]:
        e = expr.strip()
        m = ss.RE_STRING_LIT.match(e)
        if m:
            return ss.unescape(m.group(1))
        m = RE_SIMPLE_NAME.match(e)
        if m:
            return m.group(1) or m.group(2) or cls
        if depth > 3 or not re.match(r"^[\w.]+$", e):
            return None
        val = local.get(e) or glob.get(e)
        if val is None and "." in e:
            val = glob.get(".".join(e.split(".")[-2:]))
        if val is None:
            return None
        return self.resolve_tag(val, local, glob, cls, depth + 1)

    def index_file(self, path: str, rel: str, src: str, glob_consts: Dict[str, str]) -> List[LogStatement]:
        masked = ss.mask(src)
        blks = ss.blocks(masked)
        local = collect_constants(path, src)
        out: List[LogStatement] = []
        for rx, spec, level_of in self.specs:
            for m in rx.finditer(masked):
                open_pos = m.end() - 1
                close = ss.closing_paren(masked, open_pos)
                if close < 0:
                    continue
                args = ss.split_top(masked, src, open_pos + 1, close, ",")
                st = self._statement(spec, level_of(m), args, m.start(), path, rel, src, blks, local, glob_consts)
                if st:
                    out.append(st)
        return out

    def _statement(self, spec, level, args, pos, path, rel, src, blks, local, glob):
        enc = ss.enclosing(blks, pos)
        method_blk = next((b for b in enc if b.kind == "method"), None)
        class_blk = next((b for b in enc if b.kind == "class" and b.name), None)
        cls = class_blk.name if class_blk else os.path.splitext(os.path.basename(path))[0]

        tag_arg = spec.get("tag_arg")
        if tag_arg is None:
            tag = cls  # Timber's DebugTree tags with the calling class
        elif tag_arg < len(args):
            tag = self.resolve_tag(args[tag_arg], local, glob, cls)
        else:
            return None

        mi = spec.get("msg_arg", 1)
        if mi >= len(args):
            return None
        msg = args[mi]
        if spec.get("format") and '"' not in msg:
            # Slogf.e(tag, throwable, fmt, args...): use the first literal after the tag.
            for a in args[mi + 1:]:
                if '"' in a:
                    msg = a
                    break
        parts = ss.expr_parts(msg, self.kotlin, bool(spec.get("format")))
        display, regex, fixed = ss.to_template(parts)

        inner = []
        for b in enc:
            if b is method_blk:
                break
            inner.append(b.kind)
        in_catch = "catch" in inner
        conditional = any(k in ("cond", "catch", "block", "class") for k in inner)
        mname = method_blk.name if method_blk else None
        startup = bool(mname and (mname in LIFECYCLE or mname == cls) and not conditional and level in "IWE")
        line = ss.line_of(src, pos)
        key = "%s|%s.%s|%s|%s|%s" % (rel, cls, mname, tag, level, display)
        sid = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
        return LogStatement(
            id=sid, tag=tag, level=level, template=display, regex=regex, file=rel, line=line,
            method=("%s.%s" % (cls, mname)) if mname else cls,
            error_path=level == "E" or in_catch, startup=startup, literal_chars=fixed)


@register_indexer(".java")
class JavaIndexer(CallIndexer):
    pass


@register_indexer(".kt")
class KotlinIndexer(CallIndexer):
    kotlin = True
    language = "kotlin"
