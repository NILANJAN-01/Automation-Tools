"""Map each log line to the source statement that wrote it.

Statements are grouped by tag, so the work per line is one dict lookup plus a few regex
tests. Statements whose tag could not be resolved are tried after the tag-specific ones.
When several templates match, the one with the most fixed text wins.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Dict, Iterable, List, Optional, Tuple

from ..core.model import LogEvent
from ..core.pack import KnowledgePack, LogStatement

MIN_LITERAL_FOR_UNTAGGED = 8  # an untagged template needs this much fixed text to be trusted


class Matcher:
    def __init__(self, packs: Iterable[KnowledgePack]):
        self.by_tag: Dict[str, List[Tuple[re.Pattern, LogStatement, str]]] = defaultdict(list)
        self.untagged: List[Tuple[re.Pattern, LogStatement, str]] = []
        self.tag_owner: Dict[str, str] = {}
        for pack in packs:
            for tag in pack.identity.get("tags", []):
                self.tag_owner.setdefault(tag, pack.component)
            for st in pack.log_catalogue:
                try:
                    rx = re.compile(st.regex, re.DOTALL)
                except re.error:
                    continue
                entry = (rx, st, pack.component)
                if st.tag:
                    self.by_tag[st.tag].append(entry)
                elif st.literal_chars >= MIN_LITERAL_FOR_UNTAGGED:
                    self.untagged.append(entry)
        for lst in list(self.by_tag.values()) + [self.untagged]:
            lst.sort(key=lambda e: -e[1].literal_chars)

    def match(self, ev: LogEvent) -> Optional[Tuple[LogStatement, str]]:
        for rx, st, comp in self.by_tag.get(ev.tag, ()):
            if (st.level == ev.level or st.level == "?") and rx.match(ev.msg):
                return st, comp
        # Level can differ when a wrapper picks it at run time; accept, with the tag agreeing.
        for rx, st, comp in self.by_tag.get(ev.tag, ()):
            if rx.match(ev.msg):
                return st, comp
        for rx, st, comp in self.untagged:
            if rx.match(ev.msg):
                return st, comp
        return None

    def owner_of_tag(self, tag: str) -> Optional[str]:
        return self.tag_owner.get(tag)
