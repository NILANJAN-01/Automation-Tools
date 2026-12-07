"""Heuristic rules for Android Automotive. They match wording, not exact AOSP strings, so
they report "Suspicious" only; exact rules belong in component packs or OEM profiles."""
from __future__ import annotations

import re
from typing import Dict, List

from ..core.model import SEV_SUSPICIOUS, Finding, LogEvent
from ..core.plugins import register_detector
from .base import Context, Detector, make_finding

RE_CAR_TAG = re.compile(r"(?i)^(?:car|vhal|vehicle|carservice|car\.|evs|carpower|carwatchdog)")
RE_CAR_TROUBLE = re.compile(r"(?i)\b(?:died|not ready|timed? ?out|failed to connect|unavailable|not responding|disconnected)\b")
RE_PROP_ERROR = re.compile(r"(?i)(?:property|prop(?:Id)?)\b.*\b(?:not (?:supported|available)|try_again|status_(?:try_again|not_available|internal_error)|invalid arg)")


@register_detector("automotive")
class AutomotiveDetector(Detector):
    name = "automotive"

    def __init__(self, ctx: Context):
        super().__init__(ctx)
        self.groups: Dict[str, Finding] = {}

    def feed(self, ev: LogEvent) -> None:
        if ev.level not in "WEF" or not RE_CAR_TAG.match(ev.tag):
            return
        if RE_CAR_TROUBLE.search(ev.msg):
            kind, title = "car_service_trouble", "Automotive service trouble (%s)" % ev.tag
        elif RE_PROP_ERROR.search(ev.msg):
            kind, title = "vehicle_property_error", "Vehicle property error (%s)" % ev.tag
        else:
            return
        shape = re.sub(r"\d+", "<n>", ev.msg)[:100]
        key = "%s|%s|%s" % (kind, ev.tag, shape)
        f = self.groups.get(key)
        if f:
            f.count += 1
            return
        f = make_finding(self.ctx, kind, SEV_SUSPICIOUS, title + ": " + ev.msg[:100], ev, [ev],
                         component=self.ctx.component, signature=shape)
        self.groups[key] = f

    def finish(self) -> List[Finding]:
        return list(self.groups.values())
