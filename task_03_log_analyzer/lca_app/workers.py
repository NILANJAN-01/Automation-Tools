"""Background jobs for the desktop app.

All jobs that touch the workspace (sync, RCA, search) run on one worker thread, one after
another, so the memory engine is never used by two threads at once and the UI never blocks.
Device capture runs on its own thread because it only talks to adb.
"""
from __future__ import annotations

import traceback
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal


class JobSignals(QObject):
    log = Signal(str)
    done = Signal(object)
    failed = Signal(str)


class Job(QRunnable):
    def __init__(self, fn: Callable[[Callable[[str], None]], Any]):
        super().__init__()
        self.fn = fn
        self.signals = JobSignals()

    def run(self) -> None:
        try:
            result = self.fn(self.signals.log.emit)
        except Exception as e:  # report every failure to the UI, never crash the app
            self.signals.log.emit(traceback.format_exc(limit=3))
            self.signals.failed.emit(str(e) or e.__class__.__name__)
            return
        self.signals.done.emit(result)


class Runner:
    def __init__(self):
        self.workspace_pool = QThreadPool()
        self.workspace_pool.setMaxThreadCount(1)
        self.device_pool = QThreadPool()
        self.device_pool.setMaxThreadCount(1)
        self._active = set()

    def submit(self, fn, on_done=None, on_failed=None, on_log=None, device: bool = False) -> Job:
        job = Job(fn)
        # The pool must not delete the job before its result reaches the GUI thread, so the
        # runner holds it until then. Queued connections run the callbacks on the GUI thread
        # (the thread the signals object was created in).
        job.setAutoDelete(False)
        self._active.add(job)
        q = Qt.QueuedConnection
        if on_log:
            job.signals.log.connect(on_log, q)
        job.signals.done.connect(lambda r, j=job: self._finish(j, on_done, r), q)
        job.signals.failed.connect(lambda e, j=job: self._finish(j, on_failed, e), q)
        (self.device_pool if device else self.workspace_pool).start(job)
        return job

    def _finish(self, job: Job, callback, value) -> None:
        self._active.discard(job)
        if callback:
            callback(value)

    def busy(self) -> bool:
        return bool(self._active)

    def wait(self, ms: int = 60000) -> bool:
        return self.workspace_pool.waitForDone(ms) and self.device_pool.waitForDone(ms)
