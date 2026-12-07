"""Desktop app smoke test (offscreen): sync from a mock GitLab, run RCA from the RCA tab,
search the code memory. Set LCA_SHOTS=folder to save screenshots of each tab."""
import os
import shutil
import sys
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mock_gitlab import TOKEN, MockGitLab  # noqa: E402

try:
    from PySide6.QtCore import QCoreApplication, Qt
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

FIX = os.path.join(ROOT, "evals", "fixtures")


def pump(cond, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        QCoreApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class AppTest(unittest.TestCase):
    def test_end_to_end(self):
        from lca.codeengine.pipeline import learn
        from lca.codeengine.workspace import ComponentConfig, Workspace
        from lca_app.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        mock = MockGitLab({"cars/cardemo": os.path.join(FIX, "src", "cardemo"),
                           "cars/demovhal": os.path.join(FIX, "src", "demovhal")})
        d = tempfile.mkdtemp()
        os.environ["LCA_GITLAB_TOKEN"] = TOKEN
        w = None
        try:
            ws = Workspace(d)
            ws.config.gitlab_url = mock.url
            ws.upsert_component(ComponentConfig(name="CarDemoService", project="cars/cardemo", owner="demo-car-team",
                                                packages=["com.example.cardemo*"], depends_on=["vendor.demo-vhal"]))
            ws.upsert_component(ComponentConfig(name="DemoVhal", project="cars/demovhal", owner="demo-hal-team"))
            ws.close()

            w = MainWindow(d)
            w.resize(1400, 900)
            w.show()
            # Sync everything through the Components tab.
            w.components_tab.sync_all()
            self.assertTrue(pump(lambda: len(w.components_tab.last_sync) == 2), "sync did not finish")
            for name in ("CarDemoService", "DemoVhal"):
                learn(w.ws, name, [os.path.join(FIX, "healthy1.txt"), os.path.join(FIX, "healthy2.txt")])
            w.components_tab.list.setCurrentRow(0)
            w.components_tab.show_info()
            self.assertIn("Knowledge pack", w.components_tab.info.toPlainText())

            # RCA tab.
            w.rca_tab.input.setText(os.path.join(FIX, "faulty_bugreport.txt"))
            w.rca_tab.run()
            self.assertTrue(pump(lambda: w.rca_tab.result is not None), "RCA did not finish")
            tree = w.rca_tab.tree
            self.assertEqual(tree.topLevelItem(0).text(0), "Root-cause summary")
            first = tree.topLevelItem(0).child(0)
            tree.setCurrentItem(first)
            text = w.rca_tab.detail.toPlainText()
            self.assertIn("Root cause", text)
            self.assertIn("DemoVhal::get", text)
            self.assertTrue(w.rca_tab.b_report.isEnabled())

            # Compare with a good run: what is new appears first.
            w.rca_tab.good.setText(os.path.join(FIX, "healthy_bugreport.txt"))
            w.rca_tab.result = None
            w.rca_tab.run()
            self.assertTrue(pump(lambda: w.rca_tab.result is not None), "comparison did not finish")
            top = tree.topLevelItem(0)
            self.assertTrue(top.text(0).startswith("Compared with healthy_bugreport.txt"))
            self.assertTrue(any("Native crash" in top.child(i).text(0) for i in range(top.childCount())))
            tree.setCurrentItem(top)
            self.assertIn("Compared with a good run", w.rca_tab.detail.toPlainText())
            first = tree.topLevelItem(1).child(0)  # first RCA summary, for the screenshot

            # Capture options (the capture itself is tested with a simulated device).
            from lca_app.dialogs import CaptureDialog
            dlg = CaptureDialog()
            dlg.clear.setChecked(True)
            o = dlg.options()
            self.assertTrue(o["clear"])
            self.assertEqual((o["ps_interval"], o["segment_mb"], o["max_gb"]), (60.0, 64.0, 20.0))

            # Code memory tab.
            w.tabs.setCurrentWidget(w.memory_tab)
            w.memory_tab.refresh()
            self.assertTrue(pump(lambda: w.memory_tab.table.rowCount() == 2))
            w.memory_tab.query.setText("called before init")
            w.memory_tab.search()
            self.assertTrue(pump(lambda: w.memory_tab.results.count() == 1))
            w.memory_tab.results.setCurrentRow(0)
            self.assertTrue(pump(lambda: "ALOGE" in w.memory_tab.viewer.toPlainText()))

            shots = os.environ.get("LCA_SHOTS")
            if shots:
                os.makedirs(shots, exist_ok=True)
                w.tabs.setCurrentWidget(w.rca_tab)
                tree.setCurrentItem(first)
                pump(lambda: False, 0.3)
                w.grab().save(os.path.join(shots, "rca.png"))
                w.tabs.setCurrentWidget(w.components_tab)
                pump(lambda: False, 0.3)
                w.grab().save(os.path.join(shots, "components.png"))
                w.tabs.setCurrentWidget(w.memory_tab)
                pump(lambda: False, 0.3)
                w.grab().save(os.path.join(shots, "memory.png"))
        finally:
            del os.environ["LCA_GITLAB_TOKEN"]
            if w is not None:
                w.close()
            mock.close()
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
