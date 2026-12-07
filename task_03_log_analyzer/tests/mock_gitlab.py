"""A tiny GitLab API stand-in for tests: serves fixture folders as projects over http on localhost."""
import io
import json
import os
import threading
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "glpat-test-token"


class MockGitLab:
    """projects: {"group/name": folder}. Commit ids are fixed per project."""

    def __init__(self, projects):
        self.projects = {}
        for i, (path, folder) in enumerate(sorted(projects.items()), 1):
            self.projects[path] = {"id": i, "path": path, "folder": folder, "sha": ("%040x" % (0xabc000 + i))}
        self.requests = []
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                mock.requests.append(self.path)
                if self.headers.get("PRIVATE-TOKEN") != TOKEN:
                    return self._send(401, {"message": "401 Unauthorized"})
                u = urllib.parse.urlparse(self.path)
                q = urllib.parse.parse_qs(u.query)
                parts = [urllib.parse.unquote(p) for p in u.path.split("/")[3:]]  # after /api/v4
                if parts == ["user"]:
                    return self._send(200, {"username": "tester", "name": "Test User"})
                if parts[:1] != ["projects"] or len(parts) < 2:
                    return self._send(404, {"message": "404"})
                p = mock.find(parts[1])
                if p is None:
                    return self._send(404, {"message": "404 Project Not Found"})
                rest = parts[2:]
                if not rest:
                    return self._send(200, {"id": p["id"], "path_with_namespace": p["path"], "default_branch": "main"})
                if rest[:2] == ["repository", "commits"] and len(rest) == 3:
                    return self._send(200, {"id": p["sha"]})
                if rest[:2] == ["repository", "commits"]:
                    return self._send(200, [{"short_id": p["sha"][:8], "title": "Change %s" % q.get("path", ["?"])[0],
                                             "author_name": "Dev One", "created_at": "2026-12-01T10:00:00Z"}])
                if rest == ["repository", "archive.zip"]:
                    return self._send(200, mock.archive(p), "application/zip")
                return self._send(404, {"message": "404"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def find(self, key):
        for p in self.projects.values():
            if key == p["path"] or key == str(p["id"]):
                return p
        return None

    @staticmethod
    def archive(p):
        buf = io.BytesIO()
        top = "%s-%s" % (p["path"].rsplit("/", 1)[-1], p["sha"])
        with zipfile.ZipFile(buf, "w") as z:
            for d, _dirs, files in os.walk(p["folder"]):
                for f in files:
                    full = os.path.join(d, f)
                    z.write(full, top + "/" + os.path.relpath(full, p["folder"]).replace("\\", "/"))
        return buf.getvalue()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
