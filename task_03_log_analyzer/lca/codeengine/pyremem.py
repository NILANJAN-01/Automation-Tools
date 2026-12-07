"""Python implementation of the remem store (see remem/FORMAT.md).

Same files on disk and the same operations as the Rust engine, so the app works where the Rust
binary cannot run (for example when Windows Application Control blocks unsigned programs).
Search is a literal substring match with ASCII case folding, like the Rust engine.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

MAX_FILE = 4 * 1024 * 1024
SKIP_DIRS = {".git", ".gradle", ".idea", "node_modules", ".svn"}
RE_KEY = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
VERSION = "0.1.0"


class RememError(Exception):
    pass


def valid_key(k: str) -> bool:
    return bool(RE_KEY.match(k or "")) and k not in (".", "..")


def _write_atomic(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class PyRemem:
    engine = "python"

    def __init__(self, store: str):
        self.dir = store
        for sub in ("blobs", "snapshots", "index"):
            os.makedirs(os.path.join(store, sub), exist_ok=True)
        self.refs: List[Dict[str, Any]] = self._read_refs()
        self.files: List[Tuple[str, str, str, int]] = []  # repo, path, blob, size
        self._lower_cache: Dict[str, bytes] = {}
        self._load_files()

    # --- disk ---------------------------------------------------------------------------

    def _blob_path(self, h: str) -> str:
        return os.path.join(self.dir, "blobs", h[:2], h)

    def _manifest_path(self, repo: str, commit: str) -> str:
        return os.path.join(self.dir, "snapshots", repo, commit + ".tsv")

    def _read_refs(self) -> List[Dict[str, Any]]:
        out = []
        try:
            with open(os.path.join(self.dir, "refs.tsv"), encoding="utf-8") as f:
                for line in f:
                    p = line.rstrip("\n").split("\t")
                    if len(p) >= 6 and valid_key(p[0]):
                        out.append({"repo": p[0], "project": p[1], "ref": p[2], "commit": p[3], "role": p[4],
                                    "synced": int(p[5]) if p[5].isdigit() else 0})
        except FileNotFoundError:
            pass
        return out

    def _save_refs(self) -> None:
        text = "".join("%s\t%s\t%s\t%s\t%s\t%d\n" % (r["repo"], r["project"], r["ref"], r["commit"], r["role"], r["synced"])
                       for r in self.refs)
        _write_atomic(os.path.join(self.dir, "refs.tsv"), text.encode("utf-8"))

    def _read_manifest(self, repo: str, commit: str):
        try:
            with open(self._manifest_path(repo, commit), encoding="utf-8") as f:
                for line in f:
                    p = line.rstrip("\n").split("\t", 2)
                    if len(p) == 3:
                        yield p[0], int(p[1]), p[2]
        except FileNotFoundError:
            return

    def _load_files(self) -> None:
        self.files = []
        for r in self.refs:
            for h, size, path in self._read_manifest(r["repo"], r["commit"]):
                self.files.append((r["repo"], path, h, size))

    def _blob(self, h: str) -> bytes:
        with open(self._blob_path(h), "rb") as f:
            return f.read()

    def _lower(self, h: str) -> bytes:
        b = self._lower_cache.get(h)
        if b is None:
            b = self._blob(h).lower()  # bytes.lower folds ASCII only, like the Rust engine
            if len(self._lower_cache) > 20000:
                self._lower_cache.clear()
            self._lower_cache[h] = b
        return b

    # --- operations -----------------------------------------------------------------------

    def ping(self) -> Dict[str, str]:
        return {"engine": "python", "version": VERSION}

    def ingest_dir(self, root: str, repo: str, project: str = "", ref: str = "", commit: str = "",
                   role: str = "component") -> Dict[str, int]:
        if not valid_key(repo) or not valid_key(commit):
            raise RememError("key and commit may hold only letters, digits, '.', '_' and '-'")
        if not os.path.isdir(root):
            raise RememError("not a folder: %s" % root)
        rep = {"files": 0, "bytes": 0, "new_blobs": 0, "skipped": 0}
        manifest = []
        for d, dirs, files in os.walk(root, followlinks=False):
            keep = []
            for x in sorted(dirs):
                if os.path.islink(os.path.join(d, x)):
                    rep["skipped"] += 1
                elif x not in SKIP_DIRS:
                    keep.append(x)
            dirs[:] = keep
            for name in sorted(files):
                p = os.path.join(d, name)
                rel = os.path.relpath(p, root).replace("\\", "/")
                if os.path.islink(p) or os.path.getsize(p) > MAX_FILE or "\t" in rel or "\n" in rel:
                    rep["skipped"] += 1
                    continue
                with open(p, "rb") as f:
                    data = f.read()
                if b"\x00" in data[:8000]:
                    rep["skipped"] += 1
                    continue
                h = hashlib.sha256(data).hexdigest()
                bp = self._blob_path(h)
                if not os.path.exists(bp):
                    _write_atomic(bp, data)
                    rep["new_blobs"] += 1
                rep["files"] += 1
                rep["bytes"] += len(data)
                manifest.append((h, len(data), rel))
        manifest.sort(key=lambda m: m[2])
        _write_atomic(self._manifest_path(repo, commit),
                      "".join("%s\t%d\t%s\n" % m for m in manifest).encode("utf-8"))
        self.refs = [r for r in self.refs if r["repo"] != repo]
        self.refs.append({"repo": repo, "project": project, "ref": ref, "commit": commit, "role": role,
                          "synced": int(time.time())})
        self.refs.sort(key=lambda r: r["repo"])
        self._save_refs()
        self._load_files()
        return rep

    def repos(self) -> List[Dict[str, Any]]:
        counts: Dict[str, int] = {}
        for repo, _p, _h, _s in self.files:
            counts[repo] = counts.get(repo, 0) + 1
        return [dict(r, files=counts.get(r["repo"], 0)) for r in self.refs]

    def search(self, query: str, repos: Optional[List[str]] = None, case: bool = False, limit: int = 100,
               per_file: int = 20) -> List[Dict[str, Any]]:
        q = query.encode("utf-8")
        if not q:
            return []
        ql = q if case else q.lower()
        allowed = set(repos) if repos else None
        out = []
        for repo, path, h, _size in self.files:
            if allowed is not None and repo not in allowed:
                continue
            try:
                hay = self._blob(h) if case else self._lower(h)
            except OSError:
                continue
            if ql not in hay:
                continue
            raw = self._blob(h)
            n_in_file = 0
            for n, line in enumerate(hay.split(b"\n"), 1):
                if ql in line:
                    text = raw.split(b"\n")[n - 1].decode("utf-8", "replace").rstrip("\r")[:300]
                    out.append({"repo": repo, "path": path, "line": n, "text": text})
                    n_in_file += 1
                    if len(out) >= limit:
                        return out
                    if n_in_file >= per_file:
                        break
        return out

    def find_file(self, name: str, repos: Optional[List[str]] = None, limit: int = 50) -> List[Dict[str, str]]:
        name = name.lstrip("/")
        suffix = "/" + name
        allowed = set(repos) if repos else None
        out = []
        for repo, path, _h, _s in self.files:
            if (allowed is None or repo in allowed) and (path == name or path.endswith(suffix)):
                out.append({"repo": repo, "path": path})
                if len(out) >= limit:
                    break
        return out

    def read(self, repo: str, path: str, start: int = 1, end: int = 10 ** 9) -> Dict[str, Any]:
        for r, p, h, _s in self.files:
            if r == repo and p == path:
                text = self._blob(h).decode("utf-8", "replace")
                lines = text.split("\n")
                total = len(lines) - 1 if text.endswith("\n") else len(lines)
                s = min(max(start, 1), max(total, 1))
                e = min(max(end, s), max(total, 1))
                body = "\n".join(l.rstrip("\r") for l in lines[s - 1:e]) if total else ""
                return {"text": body, "start": s, "end": e, "total": total}
        raise RememError("file not in memory")

    def stats(self) -> Dict[str, Any]:
        return {"engine": "python", "repos": len(self.refs), "files": len(self.files),
                "blobs": len({f[2] for f in self.files}), "bytes": sum(f[3] for f in self.files), "trigrams": 0}

    def forget(self, repo: str) -> bool:
        before = len(self.refs)
        self.refs = [r for r in self.refs if r["repo"] != repo]
        if len(self.refs) == before:
            return False
        self._save_refs()
        self._load_files()
        return True

    def gc(self) -> int:
        keep = set()
        snaps = os.path.join(self.dir, "snapshots")
        for repo in os.listdir(snaps):
            rd = os.path.join(snaps, repo)
            for m in os.listdir(rd):
                with open(os.path.join(rd, m), encoding="utf-8") as f:
                    keep.update(line.split("\t", 1)[0] for line in f)
        removed = 0
        blobs = os.path.join(self.dir, "blobs")
        for sub in os.listdir(blobs):
            sd = os.path.join(blobs, sub)
            if not os.path.isdir(sd):
                continue
            for b in os.listdir(sd):
                if b not in keep:
                    os.remove(os.path.join(sd, b))
                    removed += 1
        return removed

    def close(self) -> None:
        pass
