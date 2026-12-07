"""Remove personal data before any model sees log text.

Defaults cover what car logs commonly hold; an OEM profile adds its own patterns.
Redaction keeps the kind of value ("<vin>") so an explanation can still refer to it.
"""
from __future__ import annotations

import re
from typing import Dict, Iterable, List, Tuple

DEFAULT_RULES: List[Tuple[str, str]] = [
    ("email", r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    ("vin", r"\b[A-HJ-NPR-Z0-9]{17}\b"),
    ("latlon", r"[-+]?\d{1,2}\.\d{4,}\s*,\s*[-+]?\d{1,3}\.\d{4,}"),
    ("phone", r"(?<![\w.])\+?\d[\d -]{8,}\d(?![\w.])"),
    ("mac", r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b"),
    ("ipv4", r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    ("imei", r"\b\d{15}\b"),
    ("account", r"(?i)(?:(?<=account[=:])|(?<=account )|(?<=user=)|(?<=username=))[^\s,}]+"),
]


class Redactor:
    def __init__(self, extra: Iterable[Dict[str, str]] = ()):
        rules = list(DEFAULT_RULES) + [(r["name"], r["pattern"]) for r in extra]
        self.rules = [(name, re.compile(p)) for name, p in rules]

    def __call__(self, text: str) -> str:
        for name, rx in self.rules:
            text = rx.sub("<%s>" % name, text)
        return text

    def line(self, line: str) -> str:
        """Redact the message of a log line and keep its header (time, pid, tag) intact,
        so timestamps and ids are not mistaken for phone numbers."""
        m = _HEADER.match(line)
        return m.group(1) + self(line[m.end(1):]) if m else self(line)


_HEADER = re.compile(r"^(.*? [VDIWEF] [^:]*?: )")
