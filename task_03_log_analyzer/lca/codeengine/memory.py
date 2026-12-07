"""Open the source memory: the Rust `remem` server when it can run, else the Python engine.

Both expose the same methods (ping, ingest_dir, repos, search, find_file, read, stats, forget,
gc, close) over the same store on disk, so callers never care which one they got.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from typing import Any, List, Optional

from .pyremem import PyRemem, RememError

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
EXE = "remem.exe" if os.name == "nt" else "remem"
# A windowed app must not flash a console window for each helper process it starts.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_binary() -> Optional[str]:
    env = os.environ.get("LCA_REMEM_BIN")
    cands = [env] if env else []
    if getattr(sys, "frozen", False):  # packaged build: remem.exe ships next to the exe or in _internal
        cands += [os.path.join(getattr(sys, "_MEIPASS", ""), EXE), os.path.join(os.path.dirname(sys.executable), EXE)]
    cands += [os.path.join(ROOT, "remem", "target", "release", EXE), os.path.join(ROOT, "bin", EXE)]
    return next((c for c in cands if c and os.path.isfile(c)), None)


class RustRemem:
    """Client for `remem serve`. One request at a time (a lock keeps threads apart)."""

    engine = "rust"

    def __init__(self, binary: str, store: str):
        os.makedirs(store, exist_ok=True)
        self.proc = subprocess.Popen([binary, "serve", "--store", store], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     encoding="utf-8", bufsize=1, creationflags=NO_WINDOW)
        self.lock = threading.Lock()
        self.next_id = 0
        self.ping()

    def _call(self, op: str, **args) -> Any:
        with self.lock:
            if self.proc.poll() is not None:
                raise RememError("remem exited: %s" % (self.proc.stderr.read() or self.proc.returncode))
            self.next_id += 1
            req = dict(args, id=self.next_id, op=op)
            self.proc.stdin.write(json.dumps({k: v for k, v in req.items() if v is not None}) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
        if not line:
            raise RememError("remem closed the connection")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise RememError(resp.get("error", "remem error"))
        return resp.get("result")

    def ping(self):
        return self._call("ping")

    def ingest_dir(self, root, repo, project="", ref="", commit="", role="component"):
        return self._call("ingest_dir", root=os.path.abspath(root), repo=repo, project=project, ref=ref,
                          commit=commit, role=role)

    def repos(self):
        return self._call("repos")

    def search(self, query, repos: Optional[List[str]] = None, case=False, limit=100, per_file=20):
        return self._call("search", query=query, repos=repos, case=case, limit=limit, per_file=per_file)

    def find_file(self, name, repos=None, limit=50):
        return self._call("find_file", name=name, repos=repos, limit=limit)

    def read(self, repo, path, start=1, end=10 ** 9):
        return self._call("read", repo=repo, path=path, start=start, end=end)

    def stats(self):
        return self._call("stats")

    def forget(self, repo):
        return self._call("forget", repo=repo)

    def gc(self):
        return self._call("gc")

    def close(self):
        try:
            self._call("shutdown")
        except (RememError, OSError, ValueError):
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def open_memory(store: str, prefer: str = "auto"):
    """Returns (engine, note). `prefer`: auto | rust | python."""
    if prefer in ("auto", "rust"):
        binary = find_binary()
        if binary:
            try:
                return RustRemem(binary, store), "Rust engine: %s" % binary
            except (OSError, RememError) as e:
                why = str(e)
                if "4551" in why or "Application Control" in why:
                    why = "Windows Application Control blocked the unsigned remem binary"
                if prefer == "rust":
                    raise RememError("cannot start the Rust engine: %s" % why)
                return PyRemem(store), "Python engine (Rust engine unavailable: %s)" % why
        if prefer == "rust":
            raise RememError("remem binary not found; build it with: cargo build --release (in remem/)")
        return PyRemem(store), "Python engine (Rust binary not built)"
    return PyRemem(store), "Python engine"
