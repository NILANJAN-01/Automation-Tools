"""Live capture against a simulated device (tests/fake_adb.py), ANR thread dumps, process
lists, clearing, segment rotation with indexes and retention, several inputs as one incident,
run comparison, and reading large logs through the index."""
import calendar
import json
import os
import random
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from lca.analyze import analyze, learn_baseline  # noqa: E402
from lca.collector.adb import AdbCapture  # noqa: E402
from lca.collector.anr_traces import parse_traces, summarize  # noqa: E402
from lca.collector.bugreport import parse_bugreport_text, read_input, sections  # noqa: E402
from lca.collector.inputs import compare, open_for_analysis, open_inputs  # noqa: E402
from lca.collector.logstore import Focus, import_files, load_index  # noqa: E402
from lca.collector.session import Session  # noqa: E402
from lca.core.plugins import load_profile  # noqa: E402
from lca.indexer.build import build_pack  # noqa: E402

FIX = os.path.join(ROOT, "evals", "fixtures")
DAY = calendar.timegm((2026, 12, 7, 0, 0, 0, 0, 0, 0))
T10 = DAY + 10 * 3600  # 10:00:00

ANR_DUMP = """Subject: Input dispatching timed out (Waited 5001ms for MotionEvent)

----- pid 5001 at 2026-12-07 10:01:00.123456789+0000 -----
Cmd line: com.example.player

DALVIK THREADS (3):
"main" prio=5 tid=1 Blocked
  | group="main" sCount=1 ucsCount=0 flags=1 obj=0x72a3 self=0xb400
  | sysTid=5001 nice=-10 cgrp=top-app sched=0/0 handle=0x7f
  at com.example.player.ui.PlayerActivity.onTouch(PlayerActivity.java:88)
  - waiting to lock <0x0d2c3a1e> (a java.lang.Object) held by thread 14
  at android.view.View.dispatchTouchEvent(View.java:15000)

"Binder:5001_2" prio=5 tid=14 Native
  | group="main" sCount=1 ucsCount=0 flags=1 obj=0x12c self=0xb401
  | sysTid=5020 nice=0 cgrp=top-app sched=0/0 handle=0x7e
  native: #00 pc 000000000009aa34  /apex/com.android.runtime/lib64/bionic/libc.so (__ioctl+4)
  native: #01 pc 0000000000058a2c  /system/lib64/libbinder.so (android::IPCThreadState::transact(int, unsigned int, android::Parcel const&, android::Parcel*, unsigned int)+300)
  at android.os.BinderProxy.transactNative(Native method)
  at android.os.BinderProxy.transact(BinderProxy.java:571)
  at android.hardware.automotive.vehicle.IVehicle$Stub$Proxy.get(IVehicle.java:1234)
  at com.example.player.VehicleSpeed.read(VehicleSpeed.java:41)
  - locked <0x0d2c3a1e> (a java.lang.Object)
  at com.example.player.VehicleSpeed.poll(VehicleSpeed.java:30)

----- end 5001 -----
"""

DEADLOCK_DUMP = """----- pid 6001 at 2026-12-07 10:01:00 -----
Cmd line: com.example.nav
"main" prio=5 tid=1 Blocked
  at com.example.nav.Map.draw(Map.java:10)
  - waiting to lock <0x1> (a java.lang.Object) held by thread 9
"Worker" prio=5 tid=9 Blocked
  at com.example.nav.Route.update(Route.java:20)
  - waiting to lock <0x2> (a java.lang.Object) held by thread 1
----- end 6001 -----
"""


def faulty_log_lines():
    with open(os.path.join(FIX, "faulty_bugreport.txt"), encoding="utf-8") as f:
        text = f.read()
    for title, cmd, lines in sections(text):
        if title.startswith("SYSTEM LOG"):
            return lines
    raise AssertionError("no system log in fixture")


def packs():
    prof = load_profile(os.path.join(FIX, "profile.json"))
    out = []
    for spec in prof.components:
        p = build_pack(spec, prof, base_dir=FIX)
        learn_baseline(p, [read_input(os.path.join(FIX, h)) for h in ("healthy1.txt", "healthy2.txt")])
        out.append(p)
    return out


PACKS = None


def get_packs():
    global PACKS
    if PACKS is None:
        PACKS = packs()
    return PACKS


def comp(result, name):
    return next(c for c in result["components"] if c["component"] == name)


def all_findings(result):
    out = list(result["other_findings"])
    for c in result["components"]:
        out += c["findings"]
    return out


PS = [
    {"epoch": T10 + 0, "procs": [[1, "init"], [900, "vendor.demo-vhal"], [1500, "system_server"], [3001, "com.example.cardemo"]]},
    {"epoch": T10 + 10, "procs": [[1, "init"], [900, "vendor.demo-vhal"], [1500, "system_server"], [3001, "com.example.cardemo"]]},
    {"epoch": T10 + 30, "procs": [[1, "init"], [1500, "system_server"], [3101, "com.example.cardemo"]]},
    {"epoch": T10 + 90, "procs": [[1, "init"], [1500, "system_server"], [3101, "com.example.cardemo"]]},
]


class CaptureTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.out = os.path.join(self.dir, "session")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def scenario(self, **kw):
        sc = {"boot_id": "boot-aaaa", "props": {"ro.build.type": "userdebug"}, "ps": PS,
              "connections": [faulty_log_lines()], "line_delay": 0.005, "hold": 1.2,
              "anr": {"anr_2026-12-07-10-01-00-123": ANR_DUMP}, "dump": ["old line 1", "old line 2"]}
        sc.update(kw)
        path = os.path.join(self.dir, "scenario.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(sc, f)
        return path

    def capture(self, scen, **kw):
        cap = AdbCapture(self.out, adb=[sys.executable, os.path.join(HERE, "fake_adb.py"), scen], log=lambda s: None,
                         ps_interval=0.15, **kw)
        cap.anr_delay = 0.2
        cap.run(duration=4.0)
        with open(scen + ".calls", encoding="utf-8") as f:
            calls = [c.strip() for c in f]
        return cap, calls

    def test_live_capture_end_to_end(self):
        scen = self.scenario()
        focus = Focus.from_packs([p for p in get_packs() if p.component == "CarDemoService"])
        cap, calls = self.capture(scen, clear=True, segment_mb=0.002, focus=focus)

        # clear: saved first, then cleared, exactly once
        dump_i = next(i for i, c in enumerate(calls) if c.startswith("logcat -b all -d"))
        clear_i = [i for i, c in enumerate(calls) if c == "logcat -b all -c"]
        self.assertEqual(len(clear_i), 1)
        self.assertLess(dump_i, clear_i[0])
        with open(os.path.join(self.out, "pre_clear.txt"), encoding="utf-8") as f:
            self.assertIn("old line 1", f.read())

        # rotation: several gzipped segments, each indexed once with a signal extract
        s = Session.load(self.out)
        raw = [x for x in s.sources if x.buffer != "last"]
        self.assertGreater(len(raw), 3)
        self.assertTrue(all(x.path.endswith(".gz") for x in raw))
        idx = [load_index(self.out, x.name) for x in raw]
        self.assertTrue(all(i is not None for i in idx))
        self.assertEqual(sum(i["lines"] for i in idx), sum(1 for l in faulty_log_lines() if not l.startswith("---------")))
        self.assertTrue(any(i["pinned"] for i in idx))  # the crash segment
        self.assertGreaterEqual(len(s.ps_timeline), 4)

        # the ANR dump was pulled
        self.assertTrue(os.path.isfile(os.path.join(self.out, "anr", "anr_2026-12-07-10-01-00-123")))

        result = analyze(open_for_analysis(self.out, get_packs()), get_packs(), input_name="live")
        car, hal = comp(result, "CarDemoService"), comp(result, "DemoVhal")
        self.assertEqual(car["verdict"], "Problem")
        self.assertEqual(hal["verdict"], "Problem")
        f_all = all_findings(result)
        gone = [f for f in car["findings"] if f["kind"] == "process_gone"]
        self.assertTrue(gone, [f["title"] for f in car["findings"]])
        self.assertEqual(gone[0]["severity"], "problem")
        self.assertIn("vendor.demo-vhal stopped running between 10:00:10 and 10:00:30", gone[0]["title"])
        self.assertIsNotNone(gone[0]["caused_by"])  # linked to the HAL's native crash
        self.assertTrue(any(f["kind"] == "process_restarted" and "3001 -> 3101" in f["title"] for f in car["findings"]))
        self.assertTrue(any(f["kind"] == "dependency_missing" and "last process list" in f["title"] for f in car["findings"]))
        anr = next(f for f in f_all if f["kind"] == "anr")
        tr = anr["data"]["anr_trace"]
        self.assertIn('held by "Binder:5001_2"', tr["summary"])
        self.assertEqual(tr["binder_call"], "IVehicle.get")
        self.assertTrue(any("VehicleSpeed.read(VehicleSpeed.java:41)" in e["line"] for e in anr["evidence"]))

        # the indexed view gives the same answers as reading every raw line
        full = analyze(Session.load(self.out), get_packs(), input_name="full")
        for name in ("CarDemoService", "DemoVhal"):
            self.assertEqual(comp(full, name)["verdict"], comp(result, name)["verdict"])
            self.assertEqual({f["kind"] for f in comp(full, name)["findings"]},
                             {f["kind"] for f in comp(result, name)["findings"]})

    def test_clear_skipped_when_save_fails(self):
        cap, calls = self.capture(self.scenario(dump_fails=True, connections=[]), clear=True)
        self.assertNotIn("logcat -b all -c", calls)
        self.assertTrue(any("NOT cleared" in n for n in cap.session.coverage.notes))

    def test_anr_dumps_denied_is_reported(self):
        cap, calls = self.capture(self.scenario(anr_denied=True))
        self.assertTrue(any("take a bug report" in n for n in cap.session.coverage.notes))

    def test_retention_keeps_indexes_and_flags_late_components(self):
        scen = self.scenario(hold=0.5)
        focus = Focus.from_packs([p for p in get_packs() if p.component == "CarDemoService"])
        cap, _ = self.capture(scen, segment_mb=0.002, max_gb=1e-6, focus=focus)  # about 1 KB of gzipped raw lines
        s = Session.load(self.out)
        deleted = s.meta.get("deleted_raw", [])
        self.assertTrue(deleted)
        for d in deleted:
            self.assertIsNotNone(load_index(self.out, d["segment"]))
        result = analyze(open_for_analysis(self.out, get_packs()), get_packs(), input_name="ret")
        car = comp(result, "CarDemoService")
        self.assertEqual(car["verdict"], "Problem")  # its lines were extracted before deletion
        hal = comp(result, "DemoVhal")
        self.assertTrue(any("deleted by retention before this component was added" in r for r in hal["reasons"]))


class AnrTraceTest(unittest.TestCase):
    def test_lock_chain_and_binder(self):
        subject, procs = parse_traces(ANR_DUMP)
        self.assertTrue(subject.startswith("Input dispatching timed out"))
        s = summarize(procs[0], subject)
        self.assertEqual(s["process"], "com.example.player")
        self.assertEqual([c["thread"] for c in s["chain"]], ["main", "Binder:5001_2"])
        self.assertEqual(s["binder_call"], "IVehicle.get")
        self.assertFalse(s["deadlock"])
        self.assertEqual(s["frames"][0], "#00 pc 000000000009aa34  /apex/com.android.runtime/lib64/bionic/libc.so (__ioctl+4)")

    def test_deadlock(self):
        _, procs = parse_traces(DEADLOCK_DUMP)
        s = summarize(procs[0])
        self.assertTrue(s["deadlock"])
        self.assertIn("Deadlock", s["summary"])

    def test_bugreport_section_and_trace_only_anr(self):
        text = ("== dumpstate: 2026-12-07 10:05:00\n"
                "------ SYSTEM LOG (logcat -d) ------\n"
                "2026-12-07 10:00:00.000000  1000  1500  1533 I ActivityManager: System now ready\n"
                "------ 0.1s was the duration of 'SYSTEM LOG' ------\n"
                "------ VM TRACES JUST NOW (/data/anr/dumptrace_x: 2026-12-07 10:05:00) ------\n"
                + DEADLOCK_DUMP +
                "------ 0.1s was the duration of 'VM TRACES JUST NOW' ------\n"
                "------ VM TRACES AT LAST ANR (/data/anr/anr_1: 2026-12-07 10:01:00) ------\n"
                + ANR_DUMP +
                "------ 0.1s was the duration of 'VM TRACES AT LAST ANR' ------\n")
        s = parse_bugreport_text(text, "br.txt")
        self.assertEqual([a[0] for a in s.artifacts], ["anr"])  # "JUST NOW" is not an ANR
        result = analyze(s, [], input_name="br")
        anr = [f for f in result["other_findings"] if f["kind"] == "anr"]
        self.assertEqual(len(anr), 1)
        self.assertTrue(anr[0]["data"].get("from_trace_only"))  # the log line wrapped away


class InputsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, lines, encoding="utf-8"):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding=encoding, newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        return p

    def test_several_inputs_as_one_incident(self):
        lines = faulty_log_lines()
        one = self.write("all.txt", lines)
        a = self.write("a.txt", lines[:45])
        b = self.write("b.txt", ["--------- beginning of main"] + lines[30:])  # overlaps a by 15 lines
        single = analyze(read_input(one), get_packs(), input_name="one")
        multi = analyze(open_inputs([a, b], get_packs()), get_packs(), input_name="two")
        self.assertEqual(multi["coverage"]["mode"], "multi")
        dup = sum(1 for l in lines[30:45] if not l.startswith("---------"))
        self.assertEqual(multi["parse"]["parsed"] - dup, single["parse"]["parsed"])  # read twice, kept once
        key = lambda r: sorted((f["kind"], f["title"], f["count"]) for f in all_findings(r))
        self.assertEqual(key(multi), key(single))

    def test_compare_runs(self):
        good = analyze(read_input(os.path.join(FIX, "healthy_bugreport.txt")), get_packs(), input_name="good")
        bad = analyze(read_input(os.path.join(FIX, "faulty_bugreport.txt")), get_packs(), input_name="bad")
        c = compare(good, bad)
        self.assertIn("native_crash", {f["kind"] for f in c["new"]})
        v = {x["component"]: (x["before"], x["after"]) for x in c["verdicts"]}
        self.assertEqual(v["CarDemoService"], ("No problem seen", "Problem"))
        self.assertEqual(compare(bad, bad)["new"], [])

    def test_utf16_file_is_streamed(self):
        with open(os.path.join(FIX, "healthy1.txt"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        p8, p16 = self.write("u8.txt", lines), self.write("u16.txt", lines, "utf-16")
        s16 = read_input(p16)
        self.assertIsNone(s16.sources[0].text)  # not loaded into memory
        n8 = sum(1 for _ in read_input(p8).events())
        self.assertEqual(sum(1 for _ in s16.events()), n8)

    def test_time_window(self):
        p = self.write("all.txt", faulty_log_lines())
        late = analyze(open_inputs(p, get_packs(), since=T10 + 30), get_packs(), input_name="late")
        self.assertNotIn("native_crash", {f["kind"] for f in all_findings(late)})
        early = analyze(open_inputs(p, get_packs(), until=T10 + 30), get_packs(), input_name="early")
        self.assertIn("native_crash", {f["kind"] for f in all_findings(early)})


class ScaleTest(unittest.TestCase):
    """A large noisy log: only a small part is read for the chosen components."""

    def test_large_log_reads_little(self):
        d = tempfile.mkdtemp()
        try:
            rnd = random.Random(7)
            path = os.path.join(d, "big.txt")
            noise = ["SurfaceFlinger", "AudioFlinger", "WifiService", "BtGatt", "NavEngine", "Camera3", "MediaCodec"]
            n = 150000
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write("--------- beginning of main\n")
                for i in range(n):
                    t = 10 * 3600 + i * 0.004
                    stamp = "2026-12-07 %02d:%02d:%09.6f" % (t // 3600, (t % 3600) // 60, t % 60)
                    if i == 100:
                        f.write("%s  1000  1500  1533 I ActivityManager: Start proc 3001:com.example.cardemo/u0a50 for service\n" % stamp)
                    elif i % 5000 == 7:
                        f.write("%s 10050  3001  3001 W CarDemoService: Retrying HAL call, attempt %d\n" % (stamp, i))
                    elif i == n // 2:
                        f.write("%s  1076   900   905 F libc    : Fatal signal 11 (SIGSEGV), code 1, fault addr 0x0 in tid 905 (demo-vhal), pid 900 (demo-vhal)\n" % stamp)
                    else:
                        pid = 2000 + rnd.randrange(40)
                        f.write("%s 10000 %5d %5d D %s: frame %d composed in %d us\n" % (stamp, pid, pid, rnd.choice(noise), i, rnd.randrange(9999)))
            store = os.path.join(d, "store")
            t0 = time.time()
            import_files([path], store, segment_mb=2)
            took = time.time() - t0
            view = open_for_analysis(store, get_packs())
            info = view.meta["store_view"]
            self.assertEqual(info["lines"], n)
            self.assertLess(info["read"], n * 0.05)
            result = analyze(view, get_packs(), input_name="big")
            self.assertIn("native_crash", {f["kind"] for f in all_findings(result)})
            self.assertGreater(comp(result, "CarDemoService")["lines_seen"], 0)
            # a second analysis reuses the index: no raw segment is read again
            for x in view.sources:
                self.assertIn(os.sep + "index" + os.sep, x.path)
            sys.stderr.write("\n  [scale] %d lines indexed in %.1fs (%.0f lines/s); analysis read %d (%.1f%%)\n" % (
                n, took, n / took, info["read"], 100.0 * info["read"] / n))
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
