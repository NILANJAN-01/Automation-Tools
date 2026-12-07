"""Identity and interfaces from manifests, build files, init .rc files and AIDL.

SELinux policy and HIDL are planned for phase 5 and not read yet.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Dict, List

ANDROID_NS = "{http://schemas.android.com/apk/res/android}"
RE_BP_MODULE = re.compile(r"^\s*(android_app|cc_binary|java_library|android_library|cc_library(?:_shared)?|rust_binary)\s*\{[^}]*?\bname\s*:\s*\"([^\"]+)\"", re.M | re.S)
RE_RC_SERVICE = re.compile(r"^\s*service\s+(\S+)\s+(\S+)", re.M)
RE_RC_USER = re.compile(r"^\s*user\s+(\S+)", re.M)
RE_AIDL_IFACE = re.compile(r"^\s*(?:@\w+(?:\([^)]*\))?\s*)*(?:oneway\s+)?interface\s+(\w+)", re.M)
RE_AIDL_PKG = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.M)
RE_VEHICLE_PROP = re.compile(r"\bVehicleProperty(?:Ids)?\s*(?:\.|::)\s*([A-Z][A-Z0-9_]+)")
RE_GET_SERVICE = re.compile(r"\b(?:getService|waitForService|checkService|getCarManager)\s*\(\s*(?:Context\.|Car\.)?\"?([\w./@-]+)\"?\s*\)")


def empty() -> Dict[str, List[str]]:
    return {k: [] for k in ("packages", "processes", "binaries", "users", "services_offered",
                            "services_used", "hals", "vehicle_properties", "permissions")}


def _add(d, key, value):
    if value and value not in d[key]:
        d[key].append(value)


def read_manifest(text: str, out: Dict[str, List[str]]) -> None:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return
    pkg = root.get("package")
    _add(out, "packages", pkg)
    app = root.find("application")
    default_proc = (app.get(ANDROID_NS + "process") if app is not None else None) or pkg
    _add(out, "processes", default_proc)
    if app is not None:
        for el in app.iter():
            proc = el.get(ANDROID_NS + "process")
            if proc:
                _add(out, "processes", (pkg + proc) if proc.startswith(":") and pkg else proc)
            if el.tag == "service":
                name = el.get(ANDROID_NS + "name") or ""
                _add(out, "services_offered", (pkg + name) if name.startswith(".") and pkg else name)
    for el in root.iter("uses-permission"):
        _add(out, "permissions", el.get(ANDROID_NS + "name"))
    shared = root.get(ANDROID_NS + "sharedUserId")
    _add(out, "users", shared)


def read_bp(text: str, out) -> None:
    for kind, name in RE_BP_MODULE.findall(text):
        if kind in ("cc_binary", "rust_binary", "android_app"):
            _add(out, "binaries", name)


def read_rc(text: str, out) -> None:
    for name, path in RE_RC_SERVICE.findall(text):
        _add(out, "processes", name)
        _add(out, "binaries", path.rsplit("/", 1)[-1])
        if "hardware" in path or "/vendor/bin/hw/" in path:
            _add(out, "hals", name)
    for u in RE_RC_USER.findall(text):
        _add(out, "users", u)


def read_aidl(text: str, out) -> None:
    pkg = RE_AIDL_PKG.search(text)
    for iface in RE_AIDL_IFACE.findall(text):
        _add(out, "services_offered", "%s.%s" % (pkg.group(1), iface) if pkg else iface)


def read_code_uses(text: str, out) -> None:
    for p in RE_VEHICLE_PROP.findall(text):
        _add(out, "vehicle_properties", p)
    for s in RE_GET_SERVICE.findall(text):
        _add(out, "services_used", s)
