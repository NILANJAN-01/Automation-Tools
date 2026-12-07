"""Code engine: memory contract (both engines), dependency detection, archive safety,
GitLab sync, and the bridge from log findings to code (RCA)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mock_gitlab import TOKEN, MockGitLab  # noqa: E402

from lca.codeengine import deps  # noqa: E402
from lca.codeengine.gitlab import GitLabClient, GitLabError  # noqa: E402
from lca.codeengine.memory import RustRemem, find_binary, open_memory  # noqa: E402
from lca.codeengine.pipeline import learn, run_rca  # noqa: E402
from lca.codeengine.pyremem import PyRemem, RememError  # noqa: E402
from lca.codeengine.rca import literal_chunks  # noqa: E402
from lca.codeengine.workspace import ComponentConfig, Workspace, repo_key, safe_extract  # noqa: E402

FIX = os.path.join(ROOT, "evals", "fixtures")


def engines():
    """Every engine that can run here. The Rust one is skipped when blocked or not built."""
    out = [("python", PyRemem)]
    b = find_binary()
    if b:
        try:
            probe = tempfile.mkdtemp()
            RustRemem(b, probe).close()
            shutil.rmtree(probe, ignore_errors=True)
            out.append(("rust", lambda store: RustRemem(b, store)))
        except Exception:
            pass
    return out


class MemoryContractTest(unittest.TestCase):
    """The same checks for every engine, so the Rust and Python engines stay interchangeable."""

    def check(self, make):
        d = tempfile.mkdtemp()
        try:
            src = os.path.join(d, "src")
            os.makedirs(os.path.join(src, "a", "b"))
            os.makedirs(os.path.join(src, ".git"))
            with open(os.path.join(src, "a", "b", "Foo.java"), "w", newline="\n") as f:
                f.write('class Foo {\n  void f() { Log.e(TAG, "Failed to connect"); }\n}\n')
            with open(os.path.join(src, "bin.dat"), "wb") as f:
                f.write(b"\x00\x01")
            with open(os.path.join(src, ".git", "HEAD"), "w") as f:
                f.write("ref")
            store = os.path.join(d, "store")
            m = make(store)
            rep = m.ingest_dir(src, "grp__app", "grp/app", "main", "abc123", "component")
            self.assertEqual((rep["files"], rep["skipped"]), (1, 1))
            hits = m.search("failed TO connect")
            self.assertEqual([(h["path"], h["line"]) for h in hits], [("a/b/Foo.java", 2)])
            self.assertEqual(m.search("failed TO connect", case=True), [])
            self.assertEqual(m.search("Failed", repos=["other"]), [])
            self.assertEqual(m.find_file("b/Foo.java"), [{"repo": "grp__app", "path": "a/b/Foo.java"}])
            r = m.read("grp__app", "a/b/Foo.java", 2, 2)
            self.assertEqual((r["start"], r["end"], r["total"]), (2, 2, 3))
            self.assertIn("Failed to connect", r["text"])
            self.assertEqual(m.repos()[0]["commit"], "abc123")
            with self.assertRaises(RememError):
                m.ingest_dir(src, "../evil", "", "", "abc", "component")
            m.close()
            # Re-open: the memory persists, and the other engine reads the same store.
            for again in (make(store), PyRemem(store)):
                self.assertEqual(len(again.search("Failed to connect")), 1)
                again.close()
            m = make(store)
            self.assertTrue(m.forget("grp__app"))
            self.assertEqual(m.search("Failed"), [])
            self.assertEqual(m.gc(), 0)  # the old snapshot still refers to the blob
            m.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_engines(self):
        for name, make in engines():
            with self.subTest(engine=name):
                self.check(make)

    def test_open_memory_falls_back(self):
        d = tempfile.mkdtemp()
        try:
            m, note = open_memory(d, "auto")
            self.assertIn(m.engine, ("rust", "python"))
            self.assertTrue(note)
            m.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


class DepsAndArchiveTest(unittest.TestCase):
    def test_detect(self):
        d = tempfile.mkdtemp()
        try:
            with open(os.path.join(d, ".gitmodules"), "w") as f:
                f.write('[submodule "a"]\n\tpath = a\n\turl = ../liba.git\n'
                        '[submodule "b"]\n\tpath = b\n\turl = git@gitlab.example.com:other/libb.git\n'
                        '[submodule "c"]\n\tpath = c\n\turl = https://github.com/x/c.git\n')
            with open(os.path.join(d, "Android.bp"), "w") as f:
                f.write('cc_binary { name: "svc", shared_libs: ["libfoo", "libself"], static_libs: ["libbar"] }\n'
                        'cc_library { name: "libself" }\n')
            with open(os.path.join(d, "build.gradle"), "w") as f:
                f.write('dependencies { implementation "com.vendor:carlib:1.2.3" }\n')
            got = {(x["kind"], x["name"]): x["project"] for x in
                   deps.detect(d, "gitlab.example.com", "grp/app", {"libbar": "grp/libbar"})}
            self.assertEqual(got[("submodule", "a")], "grp/liba")
            self.assertEqual(got[("submodule", "b")], "other/libb")
            self.assertIsNone(got[("submodule", "c")])  # another host
            self.assertEqual(got[("module", "libbar")], "grp/libbar")  # from the module map
            self.assertIn(("module", "libfoo"), got)
            self.assertNotIn(("module", "libself"), got)  # defined in this repo
            self.assertIn(("artifact", "com.vendor:carlib"), got)
        finally:
            shutil.rmtree(d)

    def test_zip_slip_refused(self):
        d = tempfile.mkdtemp()
        try:
            z = os.path.join(d, "a.zip")
            with zipfile.ZipFile(z, "w") as zf:
                zf.writestr("top/ok.txt", "ok")
                zf.writestr("top/../../evil.txt", "bad")
            with self.assertRaises(ValueError):
                safe_extract(z, os.path.join(d, "out"))
            self.assertFalse(os.path.exists(os.path.join(d, "evil.txt")))
        finally:
            shutil.rmtree(d)

    def test_literal_chunks(self):
        self.assertEqual(literal_chunks("Could not save trip to /data/x.db: No space left on device")[0],
                         "No space left on device")

    def test_repo_key(self):
        self.assertEqual(repo_key("grp/sub/app"), "grp__sub__app")


class GitLabClientTest(unittest.TestCase):
    def test_http_refused_except_localhost_and_token_hidden(self):
        with self.assertRaises(GitLabError):
            GitLabClient("http://gitlab.example.com", "secret")
        c = GitLabClient("http://127.0.0.1:1", "secret-token-value")
        self.assertNotIn("secret-token-value", repr(c))
        with self.assertRaises(GitLabError) as cm:
            c.project("x")
        self.assertNotIn("secret-token-value", str(cm.exception))


class SyncAndRcaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gl_mock = MockGitLab({"cars/cardemo": os.path.join(FIX, "src", "cardemo"),
                                  "cars/demovhal": os.path.join(FIX, "src", "demovhal")})
        cls.dir = tempfile.mkdtemp()
        cls.ws = Workspace(cls.dir)
        cls.ws.config.gitlab_url = cls.gl_mock.url
        cls.ws.upsert_component(ComponentConfig(name="CarDemoService", project="cars/cardemo", owner="demo-car-team",
                                                depends_on=["vendor.demo-vhal"]))
        cls.ws.upsert_component(ComponentConfig(name="DemoVhal", project="cars/demovhal", owner="demo-hal-team"))
        gl = cls.ws.gitlab(TOKEN)
        cls.sync = cls.ws.sync_component("CarDemoService", gl)
        cls.ws.sync_component("DemoVhal", gl)
        for name in ("CarDemoService", "DemoVhal"):
            learn(cls.ws, name, [os.path.join(FIX, "healthy1.txt"), os.path.join(FIX, "healthy2.txt")])
        os.environ["LCA_GITLAB_TOKEN"] = TOKEN
        try:
            cls.result = run_rca(cls.ws, os.path.join(FIX, "faulty_bugreport.txt"))
        finally:
            del os.environ["LCA_GITLAB_TOKEN"]

    @classmethod
    def tearDownClass(cls):
        cls.ws.close()
        cls.gl_mock.close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def test_sync_follows_submodule_dependency(self):
        self.assertEqual([s["project"] for s in self.sync["synced"]], ["cars/cardemo", "cars/demovhal"])
        roles = {r["repo"]: r["role"] for r in self.ws.memory.repos()}
        self.assertEqual(roles["cars__cardemo"], "component")
        self.assertEqual(roles["cars__demovhal"], "component")  # synced later as its own component

    def test_token_never_saved_in_workspace(self):
        with open(os.path.join(self.dir, "config.json"), encoding="utf-8") as f:
            self.assertNotIn(TOKEN, f.read())

    def test_resync_is_incremental(self):
        r = self.ws.sync_project(self.ws.gitlab(TOKEN), "cars/cardemo")
        self.assertEqual(r["report"]["new_blobs"], 0)
        archives = [p for p in self.gl_mock.requests if "archive.zip" in p and "/projects/1/" in p]
        self.assertEqual(len(archives), 1)  # same commit: no second download

    def test_rca_links_findings_to_code(self):
        rca = {r["component"]: r for r in self.result["rca"]}
        car = rca["CarDemoService"]
        self.assertTrue(car["root_cause"]["outside_component"])
        self.assertEqual(car["root_cause"]["component"], "DemoVhal")
        self.assertEqual(car["suspected_repo"], "cars/demovhal")
        self.assertEqual(car["suggested_owner"], "demo-hal-team")
        first = car["code_refs"][0]
        self.assertEqual((first["path"], first["line"], first["kind"]), ("DemoVhal.cpp", 5, "native frame"))
        self.assertIn("DemoVhal::get", first["snippet"])
        self.assertTrue(first["recent_commits"])  # from the GitLab API

        crash = next(f for f in next(c for c in self.result["components"] if c["component"] == "CarDemoService")["findings"]
                     if f["kind"] == "java_crash")
        paths = {(r["path"], r["line"]) for r in crash["code_refs"]}
        self.assertIn(("src/com/example/cardemo/CarDemoService.java", 29), paths)  # stack frame

    def test_report_saved_and_renders_code(self):
        self.assertTrue(os.path.isfile(self.result["saved_to"]))
        with open(self.result["saved_to"], encoding="utf-8") as f:
            html = f.read()
        self.assertIn("Root-cause analysis", html)
        self.assertIn("DemoVhal::get", html)
        with open(self.result["saved_to"][:-5] + ".json", encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["rca"]), 2)


if __name__ == "__main__":
    unittest.main()
