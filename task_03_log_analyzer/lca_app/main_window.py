"""LogAnalyzer desktop app: one place to run RCA on logs before a developer picks it up.

Tabs:
  RCA          pick a bug report, log file or capture from a device; see verdicts, the root cause,
               the chain of effects and the code behind each finding; open or save the report.
  Components   the components you own: GitLab project, ref, packages, owner. Sync pulls the repo
               and its dependency repos into memory and rebuilds the component's knowledge pack.
  Code memory  what is remembered; search all of it; open any file.
"""
from __future__ import annotations

import datetime
import os
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QSettings, Qt, QUrl
from PySide6.QtGui import QAction, QBrush, QColor, QDesktopServices, QFont, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDockWidget, QFileDialog, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
                               QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QTableWidget, QTableWidgetItem,
                               QTabWidget, QTextBrowser, QTextEdit, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from lca.codeengine import secrets
from lca.codeengine.pipeline import learn, run_rca
from lca.codeengine.workspace import Workspace
from lca.report import render

from .dialogs import CaptureDialog, ComponentDialog, SettingsDialog
from .workers import Runner

VERDICT_COLOURS = {"Problem": "#9b1c1c", "Suspicious": "#7a4b00", "No problem seen": "#1e5b2f", "Cannot tell": "#555"}
SEVERITY_COLOURS = {"problem": "#9b1c1c", "suspicious": "#7a4b00", "info": "#666"}


def default_workspace() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    new = os.path.join(base, "LogAnalyzer", "workspace")
    if not os.path.isdir(new):
        for old in ("LogAnalyser", "logcatAnalizer"):  # earlier names
            p = os.path.join(base, old, "workspace")
            if os.path.isdir(p):
                return p
    return new


def _html(body: str) -> str:
    return render.page(body, "detail")


class RcaTab(QWidget):
    def __init__(self, main: "MainWindow"):
        super().__init__()
        self.main = main
        self.result: Optional[Dict[str, Any]] = None
        self.capture = None
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText("Bug report (.zip/.txt), logcat file or capture folder; several separated by ; "
                                      "are analysed as one incident")
        b_file = QPushButton("Files…")
        b_file.clicked.connect(self.pick_file)
        b_add = QPushButton("Add…")
        b_add.setToolTip("Add another file to analyse with the others as one incident")
        b_add.clicked.connect(self.add_file)
        b_dir = QPushButton("Session folder…")
        b_dir.clicked.connect(self.pick_dir)
        self.b_capture = QPushButton("Capture from device…")
        self.b_capture.clicked.connect(self.toggle_capture)
        self.b_run = QPushButton("Run RCA")
        self.b_run.setDefault(True)
        self.b_run.clicked.connect(self.run)
        for w in (self.input, b_file, b_add, b_dir, self.b_capture, self.b_run):
            row.addWidget(w)
        v.addLayout(row)
        row1 = QHBoxLayout()
        self.good = QLineEdit()
        self.good.setPlaceholderText("optional: a good run to compare with (shows what is new in this one)")
        b_good = QPushButton("Good run…")
        b_good.clicked.connect(self.pick_good)
        self.since = QLineEdit()
        self.since.setPlaceholderText("since (UTC) 2026-12-07T10:00")
        self.until = QLineEdit()
        self.until.setPlaceholderText("until (UTC)")
        for w in (QLabel("Compare with"), self.good, b_good, QLabel("Window"), self.since, self.until):
            row1.addWidget(w)
        v.addLayout(row1)

        split = QSplitter(Qt.Horizontal)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Finding", "Verdict / severity"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.currentItemChanged.connect(self.show_item)
        self.detail = QTextBrowser()
        self.detail.setOpenLinks(False)
        split.addWidget(self.tree)
        split.addWidget(self.detail)
        split.setSizes([420, 700])
        v.addWidget(split, 1)

        row2 = QHBoxLayout()
        self.b_report = QPushButton("Open full report")
        self.b_report.clicked.connect(self.open_report)
        self.b_report.setEnabled(False)
        self.b_learn = QPushButton("Mark this run as healthy…")
        self.b_learn.setToolTip("Add this log to a component's baseline of healthy runs")
        self.b_learn.clicked.connect(self.learn_healthy)
        row2.addWidget(self.b_report)
        row2.addWidget(self.b_learn)
        row2.addStretch()
        self.summary = QLabel("")
        row2.addWidget(self.summary)
        v.addLayout(row2)

    # --- input --------------------------------------------------------------------------

    LOG_FILTER = "Logs (*.txt *.log *.zip *.gz);;All (*)"

    def paths(self) -> List[str]:
        return [p.strip() for p in self.input.text().split(";") if p.strip()]

    def pick_file(self) -> None:
        ps, _ = QFileDialog.getOpenFileNames(self, "Logs or bug reports (several = one incident)", "", self.LOG_FILTER)
        if ps:
            self.input.setText(" ; ".join(ps))

    def add_file(self) -> None:
        ps, _ = QFileDialog.getOpenFileNames(self, "Add to this incident", "", self.LOG_FILTER)
        if ps:
            self.input.setText(" ; ".join(self.paths() + ps))

    def pick_dir(self) -> None:
        p = QFileDialog.getExistingDirectory(self, "Capture session folder")
        if p:
            self.input.setText(p)

    def pick_good(self) -> None:
        p, _ = QFileDialog.getOpenFileName(self, "A good run", "", self.LOG_FILTER)
        if p:
            self.good.setText(p)

    def toggle_capture(self) -> None:
        if self.capture is not None:
            self.capture.stop()
            self.b_capture.setText("Stopping…")
            self.b_capture.setEnabled(False)
            return
        d = CaptureDialog(self)
        if not d.exec():
            return
        o = d.options()
        if o["clear"] and QMessageBox.question(
                self, "Clear buffers", "Clear the device's log buffers before capturing?\n\nWhat they hold now is "
                "saved to pre_clear.txt first; if that fails nothing is cleared.") != QMessageBox.Yes:
            return
        from lca.collector.adb import AdbCapture
        from lca.collector.logstore import Focus
        out = os.path.join(self.main.ws.path, "sessions", datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
        packs = self.main.ws.packs()
        self.capture = AdbCapture(out, serial=o["serial"], buffer_size=o["buffer_size"], log=lambda s: None,
                                  clear=o["clear"], ps_interval=o["ps_interval"], segment_mb=o["segment_mb"],
                                  max_gb=o["max_gb"], focus=Focus.from_packs(packs) if packs else None)
        cap = self.capture

        def job(log):
            cap.log = log
            cap.run(duration=o["duration"])
            return out

        self.b_capture.setText("Stop capture")
        self.main.runner.submit(job, self._capture_done, self._capture_failed, self.main.log, device=True)

    def _capture_done(self, folder: str) -> None:
        self.capture = None
        self.b_capture.setText("Capture from device…")
        self.b_capture.setEnabled(True)
        self.input.setText(folder)
        self.main.log("capture saved in %s" % folder)

    def _capture_failed(self, err: str) -> None:
        self.capture = None
        self.b_capture.setText("Capture from device…")
        self.b_capture.setEnabled(True)
        QMessageBox.warning(self, "Capture", err)

    # --- run ----------------------------------------------------------------------------

    def run(self) -> None:
        from lca.cli import parse_time
        paths = self.paths()
        missing = [p for p in paths if not os.path.exists(p)]
        if not paths or missing:
            QMessageBox.warning(self, "RCA", "Not found: %s" % ", ".join(missing) if missing else
                                "Choose a log file, bug report or session folder first.")
            return
        good = self.good.text().strip() or None
        if good and not os.path.exists(good):
            QMessageBox.warning(self, "RCA", "Good run not found: %s" % good)
            return
        try:
            since, until = parse_time(self.since.text().strip()), parse_time(self.until.text().strip())
        except SystemExit as e:
            QMessageBox.warning(self, "RCA", str(e).replace("lca: ", ""))
            return
        self.b_run.setEnabled(False)
        self.summary.setText("running…")
        ws = self.main.ws
        self.main.runner.submit(lambda log: run_rca(ws, paths, log=log, since=since, until=until, compare_with=good),
                                self.show_result, self._failed, self.main.log)

    def _failed(self, err: str) -> None:
        self.b_run.setEnabled(True)
        self.summary.setText("failed")
        QMessageBox.warning(self, "RCA", err)

    def show_result(self, result: Dict[str, Any]) -> None:
        self.b_run.setEnabled(True)
        self.main.refresh_status()
        self.result = result
        self.b_report.setEnabled(bool(result.get("saved_to")))
        t = self.tree
        t.clear()
        bold = QFont()
        bold.setBold(True)
        cmp_ = result.get("comparison")
        if cmp_:
            top = QTreeWidgetItem(["Compared with %s" % cmp_["good"], cmp_["summary"]])
            top.setFont(0, bold)
            top.setData(0, Qt.UserRole, ("comparison", cmp_))
            t.addTopLevelItem(top)
            for f in cmp_["new"]:
                ch = QTreeWidgetItem(["new: " + f["title"], f["severity"]])
                ch.setForeground(1, QBrush(QColor(SEVERITY_COLOURS.get(f["severity"], "#666"))))
                ch.setData(0, Qt.UserRole, ("finding", f))
                top.addChild(ch)
        if result.get("rca"):
            top = QTreeWidgetItem(["Root-cause summary", ""])
            top.setFont(0, bold)
            t.addTopLevelItem(top)
            for r in result["rca"]:
                it = QTreeWidgetItem(["%s: %s" % (r["component"], r["root_cause"]["title"]), r["verdict"]])
                it.setForeground(1, QBrush(QColor(VERDICT_COLOURS[r["verdict"]])))
                it.setData(0, Qt.UserRole, ("rca", r))
                top.addChild(it)
            top.setExpanded(True)
        for c in result["components"]:
            it = QTreeWidgetItem([c["component"], c["verdict"]])
            it.setFont(0, bold)
            it.setForeground(1, QBrush(QColor(VERDICT_COLOURS[c["verdict"]])))
            it.setData(0, Qt.UserRole, ("component", c))
            t.addTopLevelItem(it)
            for f in c["findings"]:
                if f["severity"] == "info":
                    continue
                ch = QTreeWidgetItem([f["title"] + ("  ×%d" % f["count"] if f["count"] > 1 else ""), f["severity"]])
                ch.setForeground(1, QBrush(QColor(SEVERITY_COLOURS[f["severity"]])))
                ch.setData(0, Qt.UserRole, ("finding", f))
                it.addChild(ch)
            it.setExpanded(c["verdict"] in ("Problem", "Suspicious"))
        other = [f for f in result["other_findings"] if f["severity"] != "info"]
        if other:
            it = QTreeWidgetItem(["Other processes (no component configured)", ""])
            it.setFont(0, bold)
            t.addTopLevelItem(it)
            for f in other:
                ch = QTreeWidgetItem([f["title"], f["severity"]])
                ch.setForeground(1, QBrush(QColor(SEVERITY_COLOURS[f["severity"]])))
                ch.setData(0, Qt.UserRole, ("finding", f))
                it.addChild(ch)
        counts = {}
        for c in result["components"]:
            counts[c["verdict"]] = counts.get(c["verdict"], 0) + 1
        self.summary.setText("  ".join("%s: %d" % kv for kv in counts.items()) or "no components configured")
        first = t.topLevelItem(0)
        if first is not None:
            t.setCurrentItem(first.child(0) or first)

    def show_item(self, item: Optional[QTreeWidgetItem], _prev=None) -> None:
        if item is None:
            return
        data = item.data(0, Qt.UserRole)
        if not data:
            self.detail.setHtml(_html("<p class='muted'>Select a finding.</p>"))
            return
        kind, obj = data
        if kind == "rca":
            self.detail.setHtml(_html(render.rca_html(obj)))
        elif kind == "comparison":
            self.detail.setHtml(_html(render.comparison_html(obj)))
        elif kind == "finding":
            self.detail.setHtml(_html(render.finding_html(obj, open_=True)))
        else:
            e = render._e
            mr = "%.0f%%" % (100 * obj["match_rate"]) if obj["match_rate"] is not None else "n/a"
            body = ["<h3>%s <span class='v %s'>%s</span></h3>" % (e(obj["component"]), render.VERDICT_CLASS[obj["verdict"]], e(obj["verdict"])),
                    "<p>Lines from this component: %d &middot; matched to source: %s &middot; owner: %s</p>" % (
                        obj["lines_seen"], mr, e(obj["owner"] or "not set"))]
            if obj["reasons"]:
                body.append("<p><b>What the capture could not show:</b></p><ul>%s</ul>" % "".join("<li>%s</li>" % e(r) for r in obj["reasons"]))
            self.detail.setHtml(_html("".join(body)))

    def open_report(self) -> None:
        if self.result and self.result.get("saved_to"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.result["saved_to"]))

    def learn_healthy(self) -> None:
        path = (self.paths() or [""])[0]
        names = [c.name for c in self.main.ws.config.components if os.path.isfile(self.main.ws.pack_path(c.name))]
        if not path or not names:
            QMessageBox.information(self, "Baseline", "Choose a log and sync at least one component first.")
            return
        name, ok = QInputDialog.getItem(self, "Baseline", "This run was healthy for component:", names, 0, False)
        if not ok:
            return
        ws = self.main.ws
        self.main.runner.submit(lambda log: learn(ws, name, [path]),
                                lambda p: self.main.log("%s: baseline now has %d healthy runs" % (name, p.baseline.runs)),
                                lambda e: QMessageBox.warning(self, "Baseline", e), self.main.log)


class ComponentsTab(QWidget):
    def __init__(self, main: "MainWindow"):
        super().__init__()
        self.main = main
        self.last_sync: Dict[str, Dict] = {}
        h = QHBoxLayout(self)
        left = QVBoxLayout()
        self.list = QListWidget()
        self.list.currentItemChanged.connect(lambda *_: self.show_info())
        left.addWidget(self.list, 1)
        for text, fn in (("Add…", self.add), ("Edit…", self.edit), ("Remove", self.remove), ("Sync from GitLab", self.sync),
                         ("Sync all", self.sync_all), ("Map a dependency…", self.map_dependency)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            left.addWidget(b)
        h.addLayout(left, 1)
        self.info = QTextBrowser()
        h.addWidget(self.info, 3)
        self.reload()

    def reload(self) -> None:
        cur = self.current()
        self.list.clear()
        for c in self.main.ws.config.components:
            it = QListWidgetItem(c.name)
            self.list.addItem(it)
            if c.name == cur:
                self.list.setCurrentItem(it)
        if self.list.currentItem() is None and self.list.count():
            self.list.setCurrentRow(0)
        self.show_info()

    def current(self) -> Optional[str]:
        it = self.list.currentItem()
        return it.text() if it else None

    def show_info(self) -> None:
        name = self.current()
        e = render._e
        if not name:
            self.info.setHtml(_html("<p>No components yet. Use <b>Add…</b> and give the GitLab project of a component "
                                    "you want logs analysed against, then <b>Sync from GitLab</b>.</p>"))
            return
        c = self.main.ws.component(name)
        rows = [("GitLab project", c.project), ("Ref", c.ref or "default branch"), ("Owner", c.owner or "not set"),
                ("Packages", ", ".join(c.packages) or "-"), ("Processes", ", ".join(c.processes) or "-"),
                ("Needs running", ", ".join(c.depends_on) or "-"), ("Dependency repos", ", ".join(c.dependencies) or "auto-detected only")]
        body = ["<h3>%s</h3><table>%s</table>" % (e(name), "".join("<tr><td class='muted'>%s</td><td>%s</td></tr>" % (e(k), e(v)) for k, v in rows))]
        pp = self.main.ws.pack_path(name)
        if os.path.isfile(pp):
            from lca.core.pack import KnowledgePack
            p = KnowledgePack.load(pp)
            body.append("<p><b>Knowledge pack:</b> %d log statements, %d tags, commit %s, %d healthy runs learned, %d expected startup lines.</p>" % (
                len(p.log_catalogue), len(p.identity.get("tags", [])), e((p.source_commit or "?")[:10]), p.baseline.runs, len(p.expected_startup)))
            body.append("<p><b>Repos in memory for it:</b> %s</p>" % e(", ".join(p.identity.get("repos", [])) or "-"))
        else:
            body.append("<p class='muted'>Not synced yet.</p>")
        s = self.last_sync.get(name)
        if s:
            body.append("<p><b>Last sync:</b></p><ul>%s</ul>" % "".join(
                "<li>%s @ %s (%s): %d files</li>" % (e(x["project"]), e(x["ref"]), e(x["commit"][:10]), x["report"].get("files", 0)) for x in s["synced"]))
            if s["unresolved"]:
                body.append("<p><b>Dependencies not resolved to a repo</b> (use <i>Map a dependency…</i>):</p><ul>%s</ul>" % "".join(
                    "<li>%s <b>%s</b> <span class='muted'>%s</span></li>" % (e(u["kind"]), e(u["name"]), e(u.get("where") or "")) for u in s["unresolved"][:60]))
        self.info.setHtml(_html("".join(body)))

    def add(self) -> None:
        d = ComponentDialog(parent=self)
        if d.exec():
            v = d.value()
            if self.main.ws.component(v.name):
                QMessageBox.warning(self, "Component", "A component named %s exists already." % v.name)
                return
            self.main.ws.upsert_component(v)
            self.reload()

    def edit(self) -> None:
        name = self.current()
        if name:
            d = ComponentDialog(self.main.ws.component(name), self)
            if d.exec():
                self.main.ws.upsert_component(d.value())
                self.reload()

    def remove(self) -> None:
        name = self.current()
        if name and QMessageBox.question(self, "Remove", "Remove component %s and its knowledge pack? "
                                         "Its code stays in memory." % name) == QMessageBox.Yes:
            self.main.ws.remove_component(name)
            self.reload()

    def _client(self):
        ws = self.main.ws
        token = secrets.load_token(ws.config.gitlab_url) if ws.config.gitlab_url else None
        if not token:
            QMessageBox.information(self, "GitLab", "Set the GitLab URL and access token in Settings first.")
            self.main.open_settings()
            token = secrets.load_token(ws.config.gitlab_url) if ws.config.gitlab_url else None
            if not token:
                return None
        try:
            return ws.gitlab(token)
        except Exception as e:
            QMessageBox.warning(self, "GitLab", str(e))
            return None

    def _sync(self, names) -> None:
        gl = self._client()
        if gl is None:
            return
        ws = self.main.ws

        def job(log):
            out = []
            for n in names:
                out.append(ws.sync_component(n, gl, progress=log))
            return out

        def done(results):
            for r in results:
                self.last_sync[r["component"]] = r
            self.main.refresh_status()
            self.main.memory_tab.refresh()
            self.show_info()

        self.main.runner.submit(job, done, lambda e: QMessageBox.warning(self, "Sync", e), self.main.log)

    def sync(self) -> None:
        if self.current():
            self._sync([self.current()])

    def sync_all(self) -> None:
        names = [c.name for c in self.main.ws.config.components]
        if names:
            self._sync(names)

    def map_dependency(self) -> None:
        name = self.current()
        unresolved = [u["name"] for u in self.last_sync.get(name or "", {}).get("unresolved", []) if u["kind"] != "project"]
        if unresolved:
            dep, ok = QInputDialog.getItem(self, "Map a dependency", "Dependency:", unresolved, 0, True)
        else:
            dep, ok = QInputDialog.getText(self, "Map a dependency", "Module or artifact name (e.g. libfoo, com.x:lib):")
        if not ok or not dep.strip():
            return
        proj, ok = QInputDialog.getText(self, "Map a dependency", "GitLab project that holds %s:" % dep,
                                        text=self.main.ws.config.module_map.get(dep, ""))
        if ok and proj.strip():
            self.main.ws.config.module_map[dep.strip()] = proj.strip().strip("/")
            self.main.ws.save()
            self.main.log("mapped %s -> %s; sync again to remember it" % (dep, proj))


class MemoryTab(QWidget):
    def __init__(self, main: "MainWindow"):
        super().__init__()
        self.main = main
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.stats = QLabel("")
        row.addWidget(self.stats, 1)
        for text, fn in (("Refresh", self.refresh), ("Forget repo", self.forget), ("Clean unused files", self.gc)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        v.addLayout(row)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Repo", "Project", "Ref", "Commit", "Role", "Files"])
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setMaximumHeight(170)
        v.addWidget(self.table)
        srow = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("Search all remembered code (literal text, e.g. a log message or a function name)")
        self.query.returnPressed.connect(self.search)
        self.repo = QComboBox()
        self.case = QCheckBox("Match case")
        b = QPushButton("Search")
        b.clicked.connect(self.search)
        for w in (self.query, self.repo, self.case, b):
            srow.addWidget(w)
        v.addLayout(srow)
        split = QSplitter(Qt.Horizontal)
        self.results = QListWidget()
        self.results.currentItemChanged.connect(self.open_hit)
        self.viewer = QPlainTextEdit()
        self.viewer.setReadOnly(True)
        self.viewer.setFont(QFont("Consolas", 10))
        split.addWidget(self.results)
        split.addWidget(self.viewer)
        split.setSizes([450, 650])
        v.addWidget(split, 1)

    def refresh(self) -> None:
        ws = self.main.ws
        self.main.runner.submit(lambda log: (ws.memory.stats(), ws.memory.repos()), self._show, None, self.main.log)

    def _show(self, data) -> None:
        stats, repos = data
        self.main.refresh_status()
        self.stats.setText("%d repos · %d files · %.1f MB · engine: %s" % (stats["repos"], stats["files"], stats["bytes"] / 1e6, stats["engine"]))
        self.table.setRowCount(len(repos))
        for i, r in enumerate(repos):
            for j, v in enumerate((r["repo"], r["project"], r["ref"], r["commit"][:10], r["role"], str(r.get("files", "")))):
                self.table.setItem(i, j, QTableWidgetItem(v))
        cur = self.repo.currentText()
        self.repo.clear()
        self.repo.addItem("All repos")
        self.repo.addItems([r["repo"] for r in repos])
        if cur:
            self.repo.setCurrentText(cur)

    def search(self) -> None:
        q = self.query.text()
        if not q.strip():
            return
        repos = None if self.repo.currentIndex() <= 0 else [self.repo.currentText()]
        case = self.case.isChecked()
        ws = self.main.ws
        self.results.clear()
        self.main.runner.submit(lambda log: ws.memory.search(q, repos=repos, case=case, limit=500), self._hits, None, self.main.log)

    def _hits(self, hits) -> None:
        self.results.clear()
        for h in hits:
            it = QListWidgetItem("%s/%s:%d  %s" % (h["repo"], h["path"], h["line"], h["text"].strip()[:120]))
            it.setData(Qt.UserRole, h)
            self.results.addItem(it)
        self.main.log("%d matches" % len(hits))

    def open_hit(self, item, _prev=None) -> None:
        if item is None:
            return
        h = item.data(Qt.UserRole)
        ws = self.main.ws
        self.main.runner.submit(lambda log: (h, ws.memory.read(h["repo"], h["path"])), self._view, None, self.main.log)

    def _view(self, data) -> None:
        h, doc = data
        self.viewer.setPlainText(doc["text"])
        block = self.viewer.document().findBlockByLineNumber(h["line"] - 1)
        cur = QTextCursor(block)
        cur.select(QTextCursor.LineUnderCursor)
        sel = QTextEdit.ExtraSelection()
        sel.cursor = cur
        fmt = QTextCharFormat()
        fmt.setBackground(QColor("#fff3b0"))
        sel.format = fmt
        self.viewer.setExtraSelections([sel])
        self.viewer.setTextCursor(QTextCursor(block))
        self.viewer.centerCursor()

    def forget(self) -> None:
        rows = {i.row() for i in self.table.selectedItems()}
        if not rows:
            return
        repo = self.table.item(min(rows), 0).text()
        if QMessageBox.question(self, "Forget", "Remove %s from memory? Its files stay on disk until you clean unused files." % repo) == QMessageBox.Yes:
            ws = self.main.ws
            self.main.runner.submit(lambda log: ws.memory.forget(repo), lambda _: self.refresh(), None, self.main.log)

    def gc(self) -> None:
        ws = self.main.ws
        self.main.runner.submit(lambda log: ws.memory.gc(), lambda n: self.main.log("removed %d unused files" % n), None, self.main.log)


class MainWindow(QMainWindow):
    def __init__(self, workspace_dir: Optional[str] = None):
        super().__init__()
        self.settings = QSettings("LogAnalyzer", "desktop")
        self.runner = Runner()
        path = workspace_dir or self.settings.value("workspace") or default_workspace()
        self.ws = Workspace(path)
        self.setWindowTitle("LogAnalyzer – RCA workbench")
        self.resize(1280, 820)

        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setMaximumBlockCount(5000)
        dock = QDockWidget("Activity", self)
        dock.setWidget(self.console)
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)

        self.tabs = QTabWidget()
        self.rca_tab = RcaTab(self)
        self.components_tab = ComponentsTab(self)
        self.memory_tab = MemoryTab(self)
        self.tabs.addTab(self.rca_tab, "RCA")
        self.tabs.addTab(self.components_tab, "Components")
        self.tabs.addTab(self.memory_tab, "Code memory")
        self.setCentralWidget(self.tabs)

        m = self.menuBar().addMenu("&File")
        for text, fn in (("Open workspace…", self.open_workspace), ("Settings…", self.open_settings), ("Quit", self.close)):
            a = QAction(text, self)
            a.triggered.connect(fn)
            m.addAction(a)
        self.status = QLabel()
        self.statusBar().addPermanentWidget(self.status)
        self.refresh_status()
        self.log("workspace: %s" % self.ws.path)
        self.memory_tab.refresh()

    def log(self, text: str) -> None:
        self.console.appendPlainText(text.rstrip())

    def refresh_status(self) -> None:
        gl = self.ws.config.gitlab_url or "GitLab not set"
        self.status.setText("%s  ·  %s  ·  %s" % (self.ws.path, gl, self.ws.memory_note or "memory not opened yet"))

    def open_settings(self) -> None:
        if SettingsDialog(self.ws, self).exec():
            self.refresh_status()
            self.memory_tab.refresh()

    def open_workspace(self) -> None:
        p = QFileDialog.getExistingDirectory(self, "Workspace folder", self.ws.path)
        if not p:
            return
        self.runner.wait()
        self.ws.close()
        self.ws = Workspace(p)
        self.settings.setValue("workspace", p)
        self.components_tab.reload()
        self.memory_tab.refresh()
        self.refresh_status()
        self.log("workspace: %s" % p)

    def closeEvent(self, event) -> None:
        if self.rca_tab.capture is not None:
            self.rca_tab.capture.stop()
        self.runner.wait(15000)
        self.ws.close()
        super().closeEvent(event)
