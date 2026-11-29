"""Signals from the worker thread must arrive on the GUI thread. Skipped without PySide6."""

import threading
import time
import unittest

from um_testkit import PLATFORM, GitLabCase, make_install

try:
    from PySide6.QtCore import QCoreApplication

    from update_manager.qt_bridge import QtUpdateBridge
except ImportError:  # PySide6 not installed
    QCoreApplication = None


@unittest.skipIf(QCoreApplication is None, "PySide6 not installed")
class QtBridgeTests(GitLabCase):
    def wait_until(self, cond, timeout=10):
        app = QCoreApplication.instance() or QCoreApplication([])
        end = time.monotonic() + timeout
        while not cond() and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)
        return cond()

    def test_signals_delivered_on_gui_thread(self):
        QCoreApplication.instance() or QCoreApplication([])
        self.publish("1.5.0")
        cfg = self.make_config("1.0.0")
        make_install(cfg.install_dir, "1.0.0")
        bridge = QtUpdateBridge(cfg, auth=self.signed_in_auth(cfg), platform_key=PLATFORM)
        self.addCleanup(bridge.stop)
        got, states, progress = {}, [], []
        main_thread = threading.current_thread()

        def on_available(info):
            got["info"] = info
            got["thread_ok"] = threading.current_thread() is main_thread

        bridge.update_available.connect(on_available)
        bridge.state_changed.connect(states.append)
        bridge.ready_to_install.connect(lambda info: got.setdefault("ready", info))
        bridge.progress.connect(lambda d, t: progress.append((d, t)))

        bridge.check_now()
        self.assertTrue(self.wait_until(lambda: "info" in got))
        self.assertEqual(got["info"].version, "1.5.0")
        self.assertTrue(got["thread_ok"])
        self.assertIn("checking", states)
        self.assertIn("update_available", states)

        bridge.download()
        self.assertTrue(self.wait_until(lambda: "ready" in got))
        self.assertEqual(progress[-1][0], progress[-1][1])


if __name__ == "__main__":
    unittest.main()
