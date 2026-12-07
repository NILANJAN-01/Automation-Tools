"""A workspace ties the two engines together on disk.

    <workspace>/config.json   GitLab URL, components, module map (never the token)
    <workspace>/memory/       remem store (source of components and their dependencies)
    <workspace>/checkouts/    extracted repos, read by the log engine's indexer
    <workspace>/packs/        knowledge packs, one per component
    <workspace>/reports/      saved RCA reports

`sync_component` fetches a component's repo at a ref, its dependency repos, stores all of them
in memory, and rebuilds the component's knowledge pack (keeping its learned baseline).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional

from ..core.pack import KnowledgePack
from ..core.plugins import ComponentSpec
from ..indexer.build import build_pack
from . import deps as deps_mod
from .gitlab import GitLabClient
from .memory import open_memory

Progress = Callable[[str], None]


@dataclass
class ComponentConfig:
    name: str
    project: str  # GitLab path, e.g. group/sub/repo
    ref: str = ""  # branch, tag or commit; empty = default branch
    owner: str = ""
    packages: List[str] = field(default_factory=list)
    processes: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)  # processes that must be running
    dependencies: List[str] = field(default_factory=list)  # extra GitLab projects to remember
    source_subdir: str = ""  # index only this folder of the repo for the pack ("" = whole repo)


@dataclass
class Config:
    gitlab_url: str = ""
    ca_bundle: str = ""
    engine: str = "auto"  # auto | rust | python
    components: List[ComponentConfig] = field(default_factory=list)
    module_map: Dict[str, str] = field(default_factory=dict)  # module or artifact -> GitLab project


def repo_key(project: str) -> str:
    k = re.sub(r"[^A-Za-z0-9._-]+", "__", project.strip("/").replace("/", "__"))
    return k[:200] or "repo"


def safe_extract(zip_path: str, dest: str) -> str:
    """Extract a GitLab archive (one top folder) into `dest`, refusing paths that escape it
    and skipping symlinks. Returns `dest`."""
    os.makedirs(dest, exist_ok=True)
    real = os.path.realpath(dest)
    with zipfile.ZipFile(zip_path) as z:
        names = [i for i in z.infolist() if not i.is_dir()]
        tops = {i.filename.split("/", 1)[0] for i in names if "/" in i.filename}
        strip = len(tops) == 1 and all("/" in i.filename for i in names)
        for info in names:
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                continue  # symlink
            name = info.filename.split("/", 1)[1] if strip else info.filename
            if not name:
                continue
            target = os.path.realpath(os.path.join(dest, name))
            if not target.startswith(real + os.sep):
                raise ValueError("archive entry escapes the folder: %s" % info.filename)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    return dest


class Workspace:
    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        for sub in ("memory", "checkouts", "packs", "reports"):
            os.makedirs(os.path.join(self.path, sub), exist_ok=True)
        self.config = self._load()
        self._memory = None
        self.memory_note = ""

    # --- config ---------------------------------------------------------------------------

    def _cfg_path(self) -> str:
        return os.path.join(self.path, "config.json")

    def _load(self) -> Config:
        try:
            with open(self._cfg_path(), encoding="utf-8") as f:
                d = json.load(f)
        except FileNotFoundError:
            return Config()
        comps = [ComponentConfig(**c) for c in d.pop("components", [])]
        return Config(components=comps, **{k: v for k, v in d.items() if k in Config.__dataclass_fields__})

    def save(self) -> None:
        tmp = self._cfg_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(asdict(self.config), f, indent=1)
        os.replace(tmp, self._cfg_path())

    def component(self, name: str) -> Optional[ComponentConfig]:
        return next((c for c in self.config.components if c.name == name), None)

    def upsert_component(self, comp: ComponentConfig) -> None:
        self.config.components = [c for c in self.config.components if c.name != comp.name] + [comp]
        self.save()

    def remove_component(self, name: str) -> None:
        self.config.components = [c for c in self.config.components if c.name != name]
        self.save()
        p = self.pack_path(name)
        if os.path.exists(p):
            os.remove(p)

    # --- engines ----------------------------------------------------------------------------

    @property
    def memory(self):
        if self._memory is None:
            self._memory, self.memory_note = open_memory(os.path.join(self.path, "memory"), self.config.engine)
        return self._memory

    def close(self) -> None:
        if self._memory is not None:
            self._memory.close()
            self._memory = None

    def gitlab(self, token: str) -> GitLabClient:
        return GitLabClient(self.config.gitlab_url, token, self.config.ca_bundle or None)

    def pack_path(self, name: str) -> str:
        return os.path.join(self.path, "packs", "%s.json" % re.sub(r"[^\w.-]+", "_", name))

    def packs(self) -> List[KnowledgePack]:
        out = []
        for c in self.config.components:
            p = self.pack_path(c.name)
            if os.path.isfile(p):
                out.append(KnowledgePack.load(p))
        return out

    def checkout_root(self, key: str, commit: str) -> str:
        return os.path.join(self.path, "checkouts", commit[:12], key)

    # --- sync -------------------------------------------------------------------------------

    def sync_project(self, gl: GitLabClient, project: str, ref: str = "", role: str = "component",
                     progress: Progress = lambda s: None) -> Dict:
        info = gl.project(project)
        ref = ref or info.get("default_branch") or "main"
        sha = gl.resolve_commit(info["id"], ref)
        key = repo_key(info.get("path_with_namespace", project))
        root = self.checkout_root(key, sha)
        if not os.path.isdir(root):
            progress("%s: downloading %s @ %s" % (project, ref, sha[:10]))
            fd, tmp = tempfile.mkstemp(suffix=".zip", dir=os.path.join(self.path, "checkouts"))
            os.close(fd)
            try:
                size = gl.download_archive(info["id"], sha, tmp)
                progress("%s: %.1f MB downloaded, extracting" % (project, size / 1e6))
                part = root + ".part"
                shutil.rmtree(part, ignore_errors=True)
                safe_extract(tmp, part)
                os.makedirs(os.path.dirname(root), exist_ok=True)
                os.replace(part, root)
            finally:
                os.remove(tmp)
        known = {r["repo"]: r for r in self.memory.repos()}
        prev = known.get(key, {})
        # Same commit: nothing to store, unless a dependency repo is now a component of its own.
        if prev.get("commit") == sha and (prev.get("role") == role or prev.get("role") == "component"):
            progress("%s: already in memory at %s" % (project, sha[:10]))
            report = {"files": known[key].get("files", 0), "new_blobs": 0, "skipped": 0, "bytes": 0}
        else:
            progress("%s: storing in memory" % project)
            report = self.memory.ingest_dir(root, key, info.get("path_with_namespace", project), ref, sha, role)
        self._prune_checkouts(key, keep=sha)
        found = deps_mod.detect(root, gl.host, info.get("path_with_namespace", project), self.config.module_map)
        return {"project": info.get("path_with_namespace", project), "project_id": info["id"], "repo": key,
                "ref": ref, "commit": sha, "root": root, "report": report, "deps": found}

    def _prune_checkouts(self, key: str, keep: str) -> None:
        base = os.path.join(self.path, "checkouts")
        for d in os.listdir(base):
            p = os.path.join(base, d, key)
            if d != keep[:12] and os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)

    def sync_component(self, name: str, gl: GitLabClient, progress: Progress = lambda s: None,
                       follow_depth: int = 2) -> Dict:
        comp = self.component(name)
        if comp is None:
            raise KeyError("no component %s" % name)
        main = self.sync_project(gl, comp.project, comp.ref, "component", progress)
        synced, unresolved = [main], []
        seen = {main["project"]}
        queue = [(p, 1) for p in comp.dependencies] + [(d["project"], 1) for d in main["deps"] if d["project"]]
        unresolved += [d for d in main["deps"] if not d["project"]]
        while queue:
            proj, depth = queue.pop(0)
            if proj in seen:
                continue
            seen.add(proj)
            try:
                s = self.sync_project(gl, proj, "", "dependency", progress)
            except Exception as e:  # one missing dependency must not stop the rest
                progress("%s: skipped (%s)" % (proj, e))
                unresolved.append({"kind": "project", "name": proj, "project": None, "where": str(e)})
                continue
            synced.append(s)
            if depth < follow_depth:
                queue += [(d["project"], depth + 1) for d in s["deps"] if d["project"]]

        progress("%s: building knowledge pack" % name)
        src = os.path.join(main["root"], comp.source_subdir) if comp.source_subdir else main["root"]
        spec = ComponentSpec(name=comp.name, sources=[src], owner=comp.owner or None, packages=comp.packages,
                             processes=comp.processes, tags=comp.tags, depends_on=comp.depends_on)
        path = self.pack_path(name)
        previous = KnowledgePack.load(path) if os.path.isfile(path) else None
        pack = build_pack(spec, None, previous, rel_base=os.path.dirname(main["root"]))
        pack.source_commit = main["commit"]
        pack.identity["repos"] = [s["repo"] for s in synced]
        pack.save(path)
        progress("%s: %d log statements indexed, %d repos in memory" % (name, len(pack.log_catalogue), len(synced)))
        return {"component": name, "synced": [{k: s[k] for k in ("project", "repo", "ref", "commit", "report")} for s in synced],
                "unresolved": unresolved, "statements": len(pack.log_catalogue)}

    def repo_owner(self) -> Dict[str, Dict[str, str]]:
        """repo key -> {component, owner, project, ref} for components and their dependency repos."""
        out = {}
        for c in self.config.components:
            out.setdefault(repo_key(c.project), {"component": c.name, "owner": c.owner, "project": c.project, "ref": c.ref})
        for r in self.memory.repos():
            out.setdefault(r["repo"], {"component": "", "owner": "", "project": r["project"], "ref": r["ref"]})
        return out
