"""End-to-end check against the labelled fault set in evals/fixtures (see make_fixtures.py).

Measures what the plan asks for: faults found, no false alarms on a healthy run, the right
root-cause component, and that cited source lines are real.
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lca.analyze import analyze, learn_baseline  # noqa: E402
from lca.collector.bugreport import read_input  # noqa: E402
from lca.core.plugins import load_profile  # noqa: E402
from lca.indexer.build import build_pack  # noqa: E402
from lca.report import render  # noqa: E402

FIX = os.path.join(ROOT, "evals", "fixtures")


def comp(result, name):
    return next(c for c in result["components"] if c["component"] == name)


def kinds(c, severity=None):
    return {f["kind"] for f in c["findings"] if severity is None or f["severity"] == severity}


class EvalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        prof = load_profile(os.path.join(FIX, "profile.json"))
        healthy = [os.path.join(FIX, "healthy1.txt"), os.path.join(FIX, "healthy2.txt")]
        cls.packs = []
        for spec in prof.components:
            pack = build_pack(spec, prof, base_dir=FIX)
            learn_baseline(pack, [read_input(h) for h in healthy])
            cls.packs.append(pack)
        cls.healthy = analyze(read_input(os.path.join(FIX, "healthy_bugreport.txt")), cls.packs, input_name="healthy")
        cls.faulty = analyze(read_input(os.path.join(FIX, "faulty_bugreport.txt")), cls.packs, input_name="faulty")

    def test_baseline_learned_startup(self):
        pack = self.packs[0]
        expected = {pack.statement(s).template for s in pack.expected_startup}
        self.assertEqual(expected, {"onCreate: connecting to vehicle HAL", "Vehicle HAL connected, version {}",
                                    "CarDemoService ready", "Trip {} started"})

    def test_healthy_run_has_no_false_alarms(self):
        for c in self.healthy["components"]:
            self.assertEqual(c["verdict"], "No problem seen", c)
            self.assertEqual([f for f in c["findings"] if f["severity"] != "info"], [])
        self.assertEqual(comp(self.healthy, "CarDemoService")["match_rate"], 1.0)

    def test_plain_file_without_process_list_cannot_tell(self):
        r = analyze(read_input(os.path.join(FIX, "healthy1.txt")), self.packs)
        c = comp(r, "CarDemoService")
        self.assertEqual(c["verdict"], "Cannot tell")
        self.assertTrue(any("vendor.demo-vhal" in x for x in c["reasons"]))

    def test_faulty_verdicts_and_faults_found(self):
        car, vhal = comp(self.faulty, "CarDemoService"), comp(self.faulty, "DemoVhal")
        self.assertEqual(car["verdict"], "Problem")
        self.assertEqual(vhal["verdict"], "Problem")
        self.assertTrue({"java_crash", "startup_missing", "error_path"} <= kinds(car, "problem"))  # F3 F4 F5
        self.assertTrue({"rate", "binder_death", "error_path"} <= kinds(car, "suspicious"))  # F6 F2 F7
        self.assertIn("native_crash", kinds(vhal, "problem"))  # F1
        self.assertIn("selinux_denial", kinds(vhal, "suspicious"))  # F8
        anr = [f for f in self.faulty["other_findings"] if f["kind"] == "anr"]
        self.assertEqual(anr[0]["process"], "com.example.player")  # F9
        self.assertEqual(sum(d["count"] for d in self.faulty["coverage"]["drops"]), 12)  # F10

    def test_missing_startup_lines(self):
        missing = {f["data"]["source"].rsplit("/", 1)[-1] for f in comp(self.faulty, "CarDemoService")["findings"]
                   if f["kind"] == "startup_missing"}
        self.assertEqual(missing, {"CarDemoService.java:18", "TripRecorder.kt:12"})

    def test_root_cause_is_the_hal(self):
        car = comp(self.faulty, "CarDemoService")
        crash = next(f for f in car["findings"] if f["kind"] == "java_crash")
        self.assertEqual(crash["data"]["root_cause"]["component"], "DemoVhal")
        self.assertIn("SIGSEGV", crash["data"]["root_cause"]["title"])

    def test_one_finding_per_line(self):
        seen = {}
        for c in self.faulty["components"]:
            for f in c["findings"]:
                for e in f["evidence"]:
                    if e["seq"] >= 0:
                        self.assertNotIn(e["seq"], seen, (f["title"], seen.get(e["seq"])))
                        seen[e["seq"]] = f["title"]

    def test_cited_sources_exist(self):
        for c in self.faulty["components"]:
            for f in c["findings"]:
                for e in f["evidence"]:
                    if e.get("source"):
                        path, line = e["source"].rsplit(":", 1)
                        with open(os.path.join(FIX, "src", path), encoding="utf-8") as fh:
                            self.assertRegex(fh.read().splitlines()[int(line) - 1], r"\b(?:Log|Slogf?|ALOG[VDIWE]|LOG)\b")

    def test_renderers(self):
        h = render.to_html(self.faulty)
        self.assertIn("<!DOCTYPE html>", h)
        self.assertNotIn("<<<", h)  # the native crash line is escaped
        self.assertIn("CarDemoService: PROBLEM", render.to_text(self.faulty))
        self.assertTrue(render.to_json(self.faulty).startswith("{"))


if __name__ == "__main__":
    unittest.main()
