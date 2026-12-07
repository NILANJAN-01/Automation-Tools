"""Build a knowledge pack for one component from its source folders.

Rebuilds are incremental: a file whose content hash is unchanged keeps its statements from
the previous pack, unless the component's tag constants changed.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from typing import Dict, List, Optional

from ..core.pack import KnowledgePack, LogStatement
from ..core.plugins import INDEXERS, ComponentSpec, Profile
from . import cpp, java_kotlin, manifests  # noqa: F401  (register indexers)

SKIP_DIRS = {".git", "build", "out", ".gradle", ".idea", "node_modules", "tests", "test", "androidTest"}
CONSTS_KEY = "__constants__"


def _walk(roots: List[str]):
    for root in roots:
        if os.path.isfile(root):
            yield root, os.path.dirname(root)
            continue
        for d, dirs, files in os.walk(root):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
            for f in sorted(files):
                yield os.path.join(d, f), root


def _read(path: str) -> str:
    with open(path, "rb") as f:
        return f.read().decode("utf-8", "replace")


def git_commit(path: str) -> Optional[str]:
    try:
        p = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.stdout.strip() or None if p.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def build_pack(spec: ComponentSpec, profile: Optional[Profile] = None, previous: Optional[KnowledgePack] = None,
               base_dir: str = "", rel_base: Optional[str] = None) -> KnowledgePack:
    """`rel_base`: folder that statement paths are made relative to (default: the parent of
    each source folder). The code engine passes the checkout folder so paths start with the
    repo key and can be looked up in memory."""
    wrappers = profile.log_wrappers if profile else []
    roots = [p if os.path.isabs(p) else os.path.join(base_dir, p) for p in spec.sources]
    missing = [r for r in roots if not os.path.exists(r)]
    if missing:
        raise FileNotFoundError("source folder not found: %s" % ", ".join(missing))

    files = []
    for path, root in _walk(roots):
        ext = os.path.splitext(path)[1]
        name = os.path.basename(path)
        if ext in INDEXERS or name in ("AndroidManifest.xml", "Android.bp") or ext in (".rc", ".aidl"):
            files.append((path, os.path.relpath(path, rel_base or os.path.dirname(root)).replace("\\", "/")))

    texts = {p: _read(p) for p, _ in files}
    glob_consts: Dict[str, str] = {}
    for p, _ in files:
        if p.endswith((".java", ".kt")):
            glob_consts.update(java_kotlin.collect_constants(p, texts[p]))
    consts_hash = hashlib.sha1(json.dumps(glob_consts, sort_keys=True).encode()).hexdigest()

    reuse = previous is not None and previous.file_hashes.get(CONSTS_KEY) == consts_hash
    prev_by_file: Dict[str, List[LogStatement]] = {}
    if reuse:
        for st in previous.log_catalogue:
            prev_by_file.setdefault(st.file, []).append(st)

    ident = manifests.empty()
    pack = KnowledgePack(component=spec.name, owner=spec.owner)
    indexers = {}
    seen_ids = set()
    for path, rel in files:
        text = texts[path]
        h = hashlib.sha1(text.encode("utf-8")).hexdigest()
        pack.file_hashes[rel] = h
        name = os.path.basename(path)
        ext = os.path.splitext(path)[1]
        if name == "AndroidManifest.xml":
            manifests.read_manifest(text, ident)
            continue
        if name == "Android.bp":
            manifests.read_bp(text, ident)
            continue
        if ext == ".rc":
            manifests.read_rc(text, ident)
            continue
        if ext == ".aidl":
            manifests.read_aidl(text, ident)
            continue
        manifests.read_code_uses(text, ident)
        if reuse and previous.file_hashes.get(rel) == h:
            stmts = prev_by_file.get(rel, [])
        else:
            if ext not in indexers:
                indexers[ext] = INDEXERS[ext](wrappers)
            stmts = indexers[ext].index_file(path, rel, text, glob_consts)
        for st in stmts:
            base, k = st.id, 1
            while st.id in seen_ids:
                st.id = "%s-%d" % (base, k)
                k += 1
            seen_ids.add(st.id)
            pack.log_catalogue.append(st)
    pack.file_hashes[CONSTS_KEY] = consts_hash

    # The profile's own lists win; the source adds to them.
    for key, extra in (("packages", spec.packages), ("processes", spec.processes)):
        ident[key] = list(dict.fromkeys(list(extra) + ident[key]))
    tags = list(spec.tags) + sorted({s.tag for s in pack.log_catalogue if s.tag})
    pack.identity = {"packages": ident["packages"], "processes": ident["processes"],
                     "binaries": ident["binaries"], "tags": list(dict.fromkeys(tags)), "users": ident["users"]}
    pack.interfaces = {"services_offered": ident["services_offered"], "services_used": ident["services_used"],
                       "hals": ident["hals"], "vehicle_properties": ident["vehicle_properties"],
                       "permissions": ident["permissions"], "depends_on": list(spec.depends_on)}

    # Expected startup: profile fragments, plus source candidates confirmed by baselines.
    pack.expected_startup = []
    for frag in spec.expected_startup:
        for st in pack.log_catalogue:
            if frag in st.template and st.id not in pack.expected_startup:
                pack.expected_startup.append(st.id)
    if previous is not None:
        pack.baseline = previous.baseline
        refresh_expected(pack)
    pack.source_commit = next((c for c in (git_commit(r) for r in roots if os.path.isdir(r)) if c), None)
    return pack


def refresh_expected(pack: KnowledgePack) -> None:
    """A startup candidate becomes expected once every healthy run logged it (at least 2 runs)."""
    b = pack.baseline
    if b.runs < 2:
        return
    for st in pack.log_catalogue:
        if st.startup and b.seen_in_runs.get(st.id, 0) == b.runs and st.id not in pack.expected_startup:
            pack.expected_startup.append(st.id)
