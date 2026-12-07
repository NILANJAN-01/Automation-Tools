"""Knowledge pack: facts extracted from one component's source, for one build.

A pack is plain JSON so it can be diffed, cached by source commit and built inside the
OEM's own network. Nothing in it is learned by a model.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

PACK_FORMAT_VERSION = 1


@dataclass
class LogStatement:
    id: str  # stable: hash of file, tag, level and template
    tag: Optional[str]  # None when the tag could not be resolved statically
    level: str
    template: str  # human readable, '{}' for each runtime part
    regex: str  # anchored pattern for the message text
    file: str
    line: int
    method: Optional[str] = None
    error_path: bool = False  # error level, or inside a catch block
    startup: bool = False  # unconditional statement in a lifecycle method
    literal_chars: int = 0  # how much fixed text the template has (match confidence)

    @property
    def source(self) -> str:
        return "%s:%d" % (self.file, self.line)


@dataclass
class Baseline:
    runs: int = 0
    minutes: float = 0.0
    counts: Dict[str, int] = field(default_factory=dict)  # statement id -> total lines
    seen_in_runs: Dict[str, int] = field(default_factory=dict)  # statement id -> runs it appeared in
    shapes: Dict[str, int] = field(default_factory=dict)  # normalised unmatched line -> count


@dataclass
class KnowledgePack:
    component: str
    identity: Dict[str, List[str]] = field(default_factory=lambda: {
        "packages": [], "processes": [], "binaries": [], "tags": [], "users": []})
    interfaces: Dict[str, List[str]] = field(default_factory=lambda: {
        "services_offered": [], "services_used": [], "hals": [], "vehicle_properties": [],
        "permissions": [], "depends_on": []})
    log_catalogue: List[LogStatement] = field(default_factory=list)
    expected_startup: List[str] = field(default_factory=list)  # statement ids
    baseline: Baseline = field(default_factory=Baseline)
    owner: Optional[str] = None
    source_commit: Optional[str] = None
    build_fingerprint: Optional[str] = None
    file_hashes: Dict[str, str] = field(default_factory=dict)  # for incremental rebuilds
    version: int = PACK_FORMAT_VERSION

    def statement(self, sid: str) -> Optional[LogStatement]:
        for s in self.log_catalogue:
            if s.id == sid:
                return s
        return None

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=1, sort_keys=True)

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.to_json())

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "KnowledgePack":
        if d.get("version") != PACK_FORMAT_VERSION:
            raise ValueError("unsupported pack version %r" % d.get("version"))
        d = dict(d)
        d["log_catalogue"] = [LogStatement(**s) for s in d.get("log_catalogue", [])]
        d["baseline"] = Baseline(**d.get("baseline", {}))
        return cls(**d)

    @classmethod
    def load(cls, path: str) -> "KnowledgePack":
        with open(path, encoding="utf-8") as f:
            return cls.from_dict(json.load(f))


_SHAPE_SUBS = [
    (re.compile(r"0x[0-9a-fA-F]+"), "<hex>"),
    (re.compile(r"\b[0-9a-fA-F]{8,}\b"), "<hex>"),
    (re.compile(r"\d+"), "<n>"),
]


def line_shape(tag: str, msg: str) -> str:
    """A line with its numbers removed, used to tell "seen before" from "new"."""
    s = msg.strip()[:160]
    for rx, rep in _SHAPE_SUBS:
        s = rx.sub(rep, s)
    return "%s: %s" % (tag, s)
