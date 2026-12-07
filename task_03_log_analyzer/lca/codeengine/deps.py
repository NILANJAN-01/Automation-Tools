"""Find what a repo depends on, from files in its checkout.

- .gitmodules: submodules on the same GitLab resolve to a project path automatically.
- Android.bp: static_libs, libs, shared_libs, header_libs, required (module names).
- Gradle: "group:artifact:version" coordinates (external libraries).
- package.json / Cargo.toml are not read yet.

Module names and artifacts become project paths through the workspace's module_map. Anything
left unresolved is shown to the user, who can map it once.
"""
from __future__ import annotations

import os
import posixpath
import re
import urllib.parse
from typing import Dict, List, Optional

RE_SUBMODULE = re.compile(r'^\s*\[submodule\s+"([^"]+)"\](.*?)(?=^\s*\[|\Z)', re.M | re.S)
RE_URL = re.compile(r"^\s*url\s*=\s*(\S+)", re.M)
RE_BP_LIST = re.compile(r"\b(static_libs|libs|shared_libs|header_libs|required)\s*:\s*\[([^\]]*)\]", re.S)
RE_QUOTED = re.compile(r'"([^"]+)"')
RE_GRADLE = re.compile(r"""(?:implementation|api|compileOnly|runtimeOnly)\s*\(?\s*['"]([\w.\-]+):([\w.\-]+):[^'"]+['"]""")
SKIP = {".git", "build", "out", "node_modules", ".gradle"}


def _project_from_url(url: str, host: str, own_project: str) -> Optional[str]:
    """Map a submodule URL to a GitLab project path, if it is on the same host."""
    if url.startswith(("../", "./")):
        # Git resolves a relative submodule URL against the superproject's own URL.
        return posixpath.normpath(posixpath.join(own_project, url)).removesuffix(".git").lstrip("/")
    m = re.match(r"^(?:git@|ssh://git@)([^:/]+)[:/](.+?)(?:\.git)?/?$", url)
    if m:
        return m.group(2) if m.group(1) == host else None
    u = urllib.parse.urlparse(url)
    if u.hostname == host:
        return u.path.strip("/").removesuffix(".git")
    return None


def detect(root: str, host: str = "", own_project: str = "", module_map: Optional[Dict[str, str]] = None) -> List[Dict]:
    module_map = module_map or {}
    found: Dict[tuple, Dict] = {}

    def add(kind, name, project=None, where=""):
        project = project or module_map.get(name)
        key = (kind, name)
        if key not in found:
            found[key] = {"kind": kind, "name": name, "project": project, "where": where}

    gm = os.path.join(root, ".gitmodules")
    if os.path.isfile(gm):
        with open(gm, encoding="utf-8", errors="replace") as f:
            text = f.read()
        for name, body in RE_SUBMODULE.findall(text):
            m = RE_URL.search(body)
            if m:
                add("submodule", name, _project_from_url(m.group(1), host, own_project), ".gitmodules")

    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP]
        for fn in files:
            p = os.path.join(d, fn)
            rel = os.path.relpath(p, root).replace("\\", "/")
            if fn == "Android.bp":
                with open(p, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                for kind, body in RE_BP_LIST.findall(text):
                    for name in RE_QUOTED.findall(body):
                        add("module", name, where=rel)
            elif fn in ("build.gradle", "build.gradle.kts"):
                with open(p, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                for group, artifact in RE_GRADLE.findall(text):
                    add("artifact", "%s:%s" % (group, artifact), where=rel)
    # Modules defined in this same repo are not external dependencies.
    own_modules = set()
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP]
        if "Android.bp" in files:
            with open(os.path.join(d, "Android.bp"), encoding="utf-8", errors="replace") as f:
                own_modules.update(re.findall(r'\bname\s*:\s*"([^"]+)"', f.read()))
    return [v for (k, n), v in sorted(found.items()) if not (k == "module" and n in own_modules)]
