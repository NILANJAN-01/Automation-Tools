"""Language-neutral helpers for C-like source: masking, blocks, call arguments, templates.

No parser for Java, Kotlin or C++ is needed for what the pack holds. The scanner blanks
comments and string contents (keeping every offset), so braces, parentheses and commas
can be counted on the masked text while literals are read from the original.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple


def mask(src: str) -> str:
    """Same length as `src`; comments and the inside of string and char literals become
    spaces (newlines kept). Handles // and /* */ comments, "..." '...', and triple-quoted
    Kotlin raw strings / Java text blocks."""
    out = list(src)
    i, n = 0, len(src)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif c == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif src.startswith('"""', i):
            j = src.find('"""', i + 3)
            j = n if j < 0 else j + 3
            blank(i + 3, max(i + 3, j - 3))
            i = j
        elif c in "\"'":
            j = i + 1
            while j < n and src[j] != c and src[j] != "\n":
                j += 2 if src[j] == "\\" else 1
            j = min(j, n - 1)
            blank(i + 1, j)
            i = j + 1
        else:
            i += 1
    return "".join(out)


@dataclass
class Block:
    start: int
    end: int
    kind: str  # class | method | catch | cond | try | block
    name: Optional[str] = None


_KEYWORDS = {"if", "for", "while", "switch", "catch", "synchronized", "return", "new", "else",
             "do", "try", "when", "finally", "throw", "super", "this"}
RE_CLASS = re.compile(r"\b(?:class|interface|object|enum)\s+(\w+)")
RE_COMPANION = re.compile(r"\bcompanion\s+object\b")
RE_ANON = re.compile(r"\bnew\s+[\w.<>, ?]+\s*\([^()]*\)\s*$|\bobject\s*:\s*[\w.<>]+(?:\([^()]*\))?\s*$")
RE_KT_FUN = re.compile(r"\bfun\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?(\w+)\s*\(")
RE_J_METHOD = re.compile(r"(\w+)\s*\([^;{}]*\)\s*(?:const\s*)?(?:throws\s+[\w.,\s]+)?(?:override\s*)?(?::[^{;]*)?\s*$")
RE_COND = re.compile(r"^\s*(?:\}\s*)?(?:if|else|for|while|do|switch|when|case|default)\b|\?\.\w+\s*$|\belse\s*$|->\s*$")
RE_CATCH = re.compile(r"\bcatch\s*\(")
RE_TRY = re.compile(r"^\s*(?:\}\s*)?(?:try|finally)\b")
RE_INIT = re.compile(r"^\s*(?:init|static)\s*$")


def blocks(masked: str) -> List[Block]:
    """Every {...} with a guess at what opens it."""
    res: List[Block] = []
    stack: List[Tuple[int, str, Optional[str]]] = []
    boundary = 0
    for i, c in enumerate(masked):
        if c in ";":
            boundary = i + 1
        elif c == "{":
            header = masked[boundary:i]
            header_s = " ".join(header.split())
            kind, name = "block", None
            if RE_CATCH.search(header_s):
                kind = "catch"
            elif RE_TRY.search(header_s):
                kind = "try"
            elif RE_COND.search(header_s):
                kind = "cond"
            elif RE_COMPANION.search(header_s) or RE_ANON.search(header_s):
                kind = "class"
            elif RE_CLASS.search(header_s):
                kind, name = "class", RE_CLASS.search(header_s).group(1)
            elif RE_KT_FUN.search(header_s):
                kind, name = "method", RE_KT_FUN.search(header_s).group(1)
            elif RE_INIT.match(header_s):
                kind, name = "method", "init"
            else:
                m = RE_J_METHOD.search(header_s)
                if m and m.group(1) not in _KEYWORDS:
                    kind, name = "method", m.group(1)
            stack.append((i, kind, name))
            boundary = i + 1
        elif c == "}":
            if stack:
                s, kind, name = stack.pop()
                res.append(Block(s, i, kind, name))
            boundary = i + 1
    return res


def enclosing(all_blocks: List[Block], pos: int) -> List[Block]:
    """Blocks containing `pos`, innermost first."""
    inside = [b for b in all_blocks if b.start < pos < b.end]
    inside.sort(key=lambda b: b.start, reverse=True)
    return inside


def closing_paren(masked: str, open_pos: int) -> int:
    depth = 0
    for i in range(open_pos, len(masked)):
        c = masked[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def split_top(masked: str, raw: str, a: int, b: int, sep: str) -> List[str]:
    """Split raw[a:b] at `sep` characters that are not nested or inside literals."""
    parts, depth, last = [], 0, a
    for i in range(a, b):
        c = masked[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == sep and depth == 0:
            # '+' in "a ++ b" or "+=" is not concatenation; rare in log args, accept.
            parts.append(raw[last:i])
            last = i + 1
    parts.append(raw[last:b])
    return parts


def line_of(src: str, pos: int) -> int:
    return src.count("\n", 0, pos) + 1


# --- templates ---------------------------------------------------------------------

VAR = None  # marker for a runtime part

RE_STRING_LIT = re.compile(r'^\s*(?:L|u8|u)?"((?:[^"\\]|\\.)*)"\s*$', re.DOTALL)
RE_RAW_LIT = re.compile(r'^\s*"""(.*)"""\s*$', re.DOTALL)
RE_PRINTF = re.compile(r"%(?:\d+\$)?[-#+ 0,(<]*\d*(?:\.\d+)?(?:hh|h|ll|l|z|j|t|L|q)?[a-zA-Z%]")
RE_KT_TEMPLATE = re.compile(r"\$\{[^}]*\}|\$[A-Za-z_]\w*")
_ESC = {"n": "\n", "t": "\t", "\\": "\\", '"': '"', "'": "'", "r": "\r", "0": "\0"}


def unescape(s: str) -> str:
    return re.sub(r"\\(.)", lambda m: _ESC.get(m.group(1), m.group(1)), s)


def literal_parts(text: str, kotlin: bool, printf: bool) -> List[Optional[str]]:
    """Split one literal's text into fixed strings and VAR markers."""
    parts: List[Optional[str]] = []
    pattern = []
    if printf:
        pattern.append(RE_PRINTF.pattern)
    if kotlin:
        pattern.append(RE_KT_TEMPLATE.pattern)
    if not pattern:
        return [text]
    rx = re.compile("|".join(pattern))
    last = 0
    for m in rx.finditer(text):
        parts.append(text[last:m.start()])
        parts.append("%" if m.group(0) == "%%" else VAR)
        last = m.end()
    parts.append(text[last:])
    return parts


RE_FORMAT_CALL = re.compile(r"^\s*(?:String\.format|TextUtils\.formatSimple|StringUtils\.format|formatSimple)\s*\(", re.DOTALL)
RE_KT_FORMAT = re.compile(r'^\s*("(?:[^"\\]|\\.)*")\s*\.\s*(?:format|formatted)\s*\(', re.DOTALL)


def expr_parts(expr: str, kotlin: bool, printf: bool) -> List[Optional[str]]:
    """Template parts of a message expression: concatenations, format calls, literals."""
    m_lit = RE_STRING_LIT.match(expr) or RE_RAW_LIT.match(expr)
    if m_lit:
        text = m_lit.group(1) if m_lit.re is RE_RAW_LIT else unescape(m_lit.group(1))
        return literal_parts(text, kotlin, printf)
    if RE_FORMAT_CALL.match(expr):
        inner = expr[expr.index("(") + 1: expr.rstrip().rfind(")")]
        mk = mask(inner)
        args = split_top(mk, inner, 0, len(inner), ",")
        # String.format(Locale, fmt, ...) puts the format second.
        for a in args[:2]:
            if RE_STRING_LIT.match(a):
                return expr_parts(a, kotlin, True)
        return [VAR]
    m_kf = RE_KT_FORMAT.match(expr)
    if m_kf:
        return expr_parts(m_kf.group(1), kotlin, True)
    mk = mask(expr)
    pieces = split_top(mk, expr, 0, len(expr), "+")
    if len(pieces) > 1:
        out: List[Optional[str]] = []
        for p in pieces:
            out.extend(expr_parts(p, kotlin, False))
        return out
    return [VAR]


def to_template(parts: List[Optional[str]]) -> Tuple[str, str, int]:
    """(display template, anchored regex, fixed-text length). Only the first line counts:
    logcat prints each line of a message as its own entry."""
    merged: List[Optional[str]] = []
    for p in parts:
        if p == "":
            continue
        if p is VAR and merged and merged[-1] is VAR:
            continue
        if isinstance(p, str) and merged and isinstance(merged[-1], str):
            merged[-1] += p
        else:
            merged.append(p)
    cut: List[Optional[str]] = []
    for p in merged:
        if isinstance(p, str) and "\n" in p:
            cut.append(p.split("\n", 1)[0])
            break
        cut.append(p)
    while cut and isinstance(cut[-1], str) and not cut[-1].strip():
        cut.pop()
    display = "".join("{}" if p is VAR else p for p in cut)
    rx = ["^"]
    for i, p in enumerate(cut):
        if p is VAR:
            rx.append(".*" if i == len(cut) - 1 else ".*?")
        else:
            rx.append(re.escape(p.rstrip()) if i == len(cut) - 1 else re.escape(p))
    if not cut or cut[-1] is not VAR:
        rx.append(r"\s*$")
    fixed = sum(len(p.strip()) for p in cut if isinstance(p, str))
    return display, "".join(rx), fixed
