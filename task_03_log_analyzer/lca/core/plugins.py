"""Plugin points: detectors, source indexers and OEM profiles.

The core names no OEM. An OEM adds detectors or indexers by importing a module that calls
`register_detector` / `register_indexer`, and describes its build in a profile JSON file.
"""
from __future__ import annotations

import importlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

DETECTORS: Dict[str, Callable] = {}
INDEXERS: Dict[str, Any] = {}  # file extension -> indexer object with .index_file()


def register_detector(name: str):
    def deco(fn):
        DETECTORS[name] = fn
        return fn
    return deco


def register_indexer(*extensions: str):
    def deco(obj):
        for ext in extensions:
            INDEXERS[ext] = obj
        return obj
    return deco


@dataclass
class ComponentSpec:
    name: str
    sources: List[str] = field(default_factory=list)
    owner: Optional[str] = None
    packages: List[str] = field(default_factory=list)
    processes: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)
    expected_startup: List[str] = field(default_factory=list)  # literal message fragments


@dataclass
class Profile:
    name: str
    components: List[ComponentSpec] = field(default_factory=list)
    # Extra logging functions, e.g. {"call": "CarLog.e", "level": "E", "tag_arg": 0, "msg_arg": 1}
    log_wrappers: List[Dict[str, Any]] = field(default_factory=list)
    redaction: List[Dict[str, str]] = field(default_factory=list)  # {"name", "pattern"}
    plugins: List[str] = field(default_factory=list)  # python modules to import
    root: str = ""  # folder the profile file is in; component sources are relative to it

    def component(self, name: str) -> Optional[ComponentSpec]:
        for c in self.components:
            if c.name == name:
                return c
        return None


PROFILES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "profiles")


def load_profile(name_or_path: str) -> Profile:
    path = name_or_path
    if not os.path.isfile(path):
        path = os.path.join(PROFILES_DIR, name_or_path, "profile.json")
    if not os.path.isfile(path):
        raise FileNotFoundError("profile not found: %s" % name_or_path)
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    comps = [ComponentSpec(**c) for c in d.pop("components", [])]
    prof = Profile(components=comps, root=os.path.dirname(os.path.abspath(path)), **d)
    for mod in prof.plugins:
        importlib.import_module(mod)
    return prof
