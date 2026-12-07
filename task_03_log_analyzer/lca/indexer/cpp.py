"""Index native log statements: ALOGx(fmt, ...), __android_log_print(prio, tag, fmt, ...)
and base's LOG(SEVERITY) << ... streams. The tag comes from `#define LOG_TAG`."""
from __future__ import annotations

import hashlib
import os
import re
from typing import Dict, List

from ..core.pack import LogStatement
from ..core.plugins import register_indexer
from . import source_scan as ss

RE_LOG_TAG = re.compile(r'^\s*#\s*define\s+LOG_TAG\s+"([^"]*)"', re.M)
RE_ALOG = re.compile(r"(?<![\w])ALOG([VDIWE])(?:_IF)?\s*\(")
RE_PRINT = re.compile(r"(?<![\w])__android_log_print\s*\(\s*ANDROID_LOG_(VERBOSE|DEBUG|INFO|WARN|ERROR|FATAL)\s*,")
RE_STREAM = re.compile(r"(?<![\w])(?:P?LOG)\s*\(\s*(VERBOSE|DEBUG|INFO|WARNING|ERROR|FATAL(?:_WITHOUT_ABORT)?)\s*\)\s*<<")
SEV = {"VERBOSE": "V", "DEBUG": "D", "INFO": "I", "WARN": "W", "WARNING": "W", "ERROR": "E",
       "FATAL": "F", "FATAL_WITHOUT_ABORT": "F"}


@register_indexer(".cpp", ".cc", ".c", ".h")
class CppIndexer:
    def __init__(self, wrappers=None):
        pass

    def index_file(self, path: str, rel: str, src: str, glob_consts: Dict[str, str]) -> List[LogStatement]:
        masked = ss.mask(src)
        m_tag = RE_LOG_TAG.search(src)
        file_tag = m_tag.group(1) if m_tag else None
        blks = ss.blocks(masked)
        found = []  # (pos, level, tag, parts)
        for m in RE_ALOG.finditer(masked):
            close = ss.closing_paren(masked, m.end() - 1)
            if close < 0:
                continue
            args = ss.split_top(masked, src, m.end(), close, ",")
            if "_IF" in m.group(0):
                args = args[1:]
            if args:
                found.append((m.start(), m.group(1), file_tag, ss.expr_parts(args[0], False, True)))
        for m in RE_PRINT.finditer(masked):
            close = ss.closing_paren(masked, src.index("(", m.start()))
            args = ss.split_top(masked, src, m.end(), close, ",") if close > 0 else []
            if len(args) >= 2:
                lit = ss.RE_STRING_LIT.match(args[0])
                tag = ss.unescape(lit.group(1)) if lit else file_tag
                found.append((m.start(), SEV[m.group(1)], tag, ss.expr_parts(args[1], False, True)))
        for m in RE_STREAM.finditer(masked):
            end = masked.find(";", m.end())
            if end < 0:
                continue
            pieces = [p for p in _split_stream(masked, src, m.end(), end)]
            parts = []
            for p in pieces:
                parts.extend(ss.expr_parts(p, False, False))
            found.append((m.start(), SEV[m.group(1)], file_tag, parts))

        out = []
        for pos, level, tag, parts in found:
            display, regex, fixed = ss.to_template(parts)
            enc = ss.enclosing(blks, pos)
            fn = next((b.name for b in enc if b.kind == "method"), None)
            key = "%s|%s|%s|%s|%s" % (rel, fn, tag, level, display)
            out.append(LogStatement(
                id=hashlib.sha1(key.encode("utf-8")).hexdigest()[:12], tag=tag, level=level,
                template=display, regex=regex, file=rel, line=ss.line_of(src, pos), method=fn,
                error_path=level in "EF", startup=False, literal_chars=fixed))
        return out


def _split_stream(masked, src, a, b):
    """Split `x << "lit" << y` at top-level '<<'."""
    parts, depth, last, i = [], 0, a, a
    while i < b:
        c = masked[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and masked.startswith("<<", i):
            parts.append(src[last:i])
            last = i + 2
            i += 2
            continue
        i += 1
    parts.append(src[last:b])
    return [p for p in parts if p.strip()]
