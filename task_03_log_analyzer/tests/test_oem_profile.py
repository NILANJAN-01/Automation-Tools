"""An OEM component described only by package patterns, with no source (the plan's
"no source for a supplier component" case)."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lca.analyze import analyze  # noqa: E402
from lca.collector.session import Session, TextSource  # noqa: E402
from lca.core.model import Coverage  # noqa: E402
from lca.core.names import name_matches  # noqa: E402
from lca.core.plugins import ComponentSpec  # noqa: E402
from lca.indexer.build import build_pack  # noqa: E402

LOG = """--------- beginning of main
2026-12-07 10:00:00.000000  1000  1500  1533 I ActivityManager: Start proc 4001:com.example.oem.testpilot/u0a90 for service {com.example.oem.testpilot/.PilotService}
2026-12-07 10:00:00.500000  1000  1500  1533 I ActivityManager: Start proc 4002:com.example.oem.testpilot.ui:remote/u0a91 for activity {x/y}
2026-12-07 10:00:01.000000 10090  4001  4001 I PilotService: ready
2026-12-07 10:00:02.000000 10091  4002  4002 E AndroidRuntime: FATAL EXCEPTION: main
2026-12-07 10:00:02.000000 10091  4002  4002 E AndroidRuntime: Process: com.example.oem.testpilot.ui:remote, PID: 4002
2026-12-07 10:00:02.000000 10091  4002  4002 E AndroidRuntime: java.lang.IllegalStateException: boom
2026-12-07 10:00:02.000000 10091  4002  4002 E AndroidRuntime: \tat com.example.oem.testpilot.ui.Main.onCreate(Main.kt:10)
2026-12-07 10:00:03.000000  1000  1500  1533 I ActivityManager: unrelated
"""


class OemProfileTest(unittest.TestCase):
    def test_name_rules(self):
        self.assertTrue(name_matches("com.x.pilot", "com.x.pilot:remote"))
        self.assertTrue(name_matches("com.x.pilot*", "com.x.pilot.ui"))
        self.assertTrue(name_matches("com.x.pilot*", "com.x.pilot.ui:svc"))
        self.assertFalse(name_matches("com.x.pilot", "com.x.pilotx"))
        self.assertTrue(name_matches("com.example.oem.testpilot", "com.example.oem"))  # ps cut to 15 chars

    def test_wildcard_component_without_source(self):
        specs = [ComponentSpec(name="TestPilot", packages=["com.example.oem.testpilot*"], owner="pilot-team"),
                 ComponentSpec(name="TestPilotCore", packages=["com.example.oem.testpilot"])]
        packs = [build_pack(s) for s in specs]
        self.assertEqual(packs[0].log_catalogue, [])
        s = Session(coverage=Coverage(mode="file"))
        s.sources.append(TextSource(name="log", text=LOG))
        r = analyze(s, packs)
        by = {c["component"]: c for c in r["components"]}
        # The crash in ...testpilot.ui:remote belongs to the wildcard component, not the exact one.
        self.assertEqual(by["TestPilot"]["verdict"], "Problem")
        self.assertEqual(by["TestPilot"]["findings"][0]["kind"], "java_crash")
        self.assertNotEqual(by["TestPilotCore"]["verdict"], "Problem")
        self.assertEqual(by["TestPilotCore"]["lines_seen"], 1)
        self.assertEqual(r["other_findings"], [])


if __name__ == "__main__":
    unittest.main()
