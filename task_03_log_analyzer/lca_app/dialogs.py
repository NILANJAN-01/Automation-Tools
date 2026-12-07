"""Settings and component dialogs."""
from __future__ import annotations

from typing import Optional

from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QMessageBox, QPushButton, QWidget)

from lca.codeengine import secrets
from lca.codeengine.gitlab import GitLabClient, GitLabError
from lca.codeengine.workspace import ComponentConfig, Workspace


def _split(text: str):
    return [x.strip() for x in text.replace("\n", ",").split(",") if x.strip()]


class SettingsDialog(QDialog):
    def __init__(self, ws: Workspace, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.ws = ws
        self.setWindowTitle("Settings")
        self.setMinimumWidth(560)
        f = QFormLayout(self)
        c = ws.config
        self.url = QLineEdit(c.gitlab_url)
        self.url.setPlaceholderText("https://gitlab.example.com")
        f.addRow("GitLab URL", self.url)
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.Password)
        have = bool(c.gitlab_url and secrets.load_token(c.gitlab_url))
        self.token.setPlaceholderText("saved (leave empty to keep)" if have else "personal access token: read_api, read_repository")
        f.addRow("Access token", self.token)
        self.persist = QCheckBox("Remember the token in %s" % (secrets.BACKEND or "this session only"))
        self.persist.setChecked(secrets.BACKEND is not None)
        self.persist.setEnabled(secrets.BACKEND is not None)
        f.addRow("", self.persist)
        row = QHBoxLayout()
        self.ca = QLineEdit(c.ca_bundle)
        self.ca.setPlaceholderText("optional: company CA bundle (.pem)")
        b = QPushButton("Browse")
        b.clicked.connect(lambda: self.ca.setText(QFileDialog.getOpenFileName(self, "CA bundle", "", "PEM (*.pem *.crt);;All (*)")[0] or self.ca.text()))
        row.addWidget(self.ca)
        row.addWidget(b)
        f.addRow("CA bundle", row)
        test = QPushButton("Test connection")
        test.clicked.connect(self.test)
        forget = QPushButton("Forget saved token")
        forget.clicked.connect(self.forget)
        r2 = QHBoxLayout()
        r2.addWidget(test)
        r2.addWidget(forget)
        r2.addStretch()
        f.addRow("", r2)
        self.engine = QComboBox()
        self.engine.addItems(["auto", "rust", "python"])
        self.engine.setCurrentText(c.engine)
        f.addRow("Memory engine", self.engine)
        f.addRow("", QLabel(ws.memory_note or "(engine opens on first use)"))
        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.save)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    def _token(self) -> Optional[str]:
        return self.token.text().strip() or secrets.load_token(self.url.text().strip())

    def test(self) -> None:
        try:
            gl = GitLabClient(self.url.text(), self._token() or "", self.ca.text().strip() or None, timeout=20)
            u = gl.current_user()
            QMessageBox.information(self, "GitLab", "Connected as %s (%s)." % (u["username"], u["name"]))
        except GitLabError as e:
            QMessageBox.warning(self, "GitLab", str(e))

    def forget(self) -> None:
        if self.url.text().strip():
            secrets.delete_token(self.url.text().strip())
            self.token.setPlaceholderText("personal access token: read_api, read_repository")
            QMessageBox.information(self, "GitLab", "Saved token removed.")

    def save(self) -> None:
        c = self.ws.config
        url = self.url.text().strip().rstrip("/")
        engine_changed = c.engine != self.engine.currentText()
        c.gitlab_url, c.ca_bundle, c.engine = url, self.ca.text().strip(), self.engine.currentText()
        self.ws.save()
        if self.token.text().strip() and url:
            where = secrets.save_token(url, self.token.text().strip(), self.persist.isChecked())
            QMessageBox.information(self, "Token", "Token kept in: %s." % where)
        if engine_changed:
            self.ws.close()
        self.accept()


class ComponentDialog(QDialog):
    def __init__(self, comp: Optional[ComponentConfig] = None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("Component")
        self.setMinimumWidth(560)
        c = comp or ComponentConfig(name="", project="")
        self._tags = list(c.tags)
        f = QFormLayout(self)
        self.name = QLineEdit(c.name)
        self.name.setPlaceholderText("e.g. TestPilot")
        self.project = QLineEdit(c.project)
        self.project.setPlaceholderText("GitLab path, e.g. group/subgroup/repo")
        self.ref = QLineEdit(c.ref)
        self.ref.setPlaceholderText("branch, tag or commit (empty = default branch)")
        self.owner = QLineEdit(c.owner)
        self.packages = QLineEdit(", ".join(c.packages))
        self.packages.setPlaceholderText("e.g. com.vendor.testpilot*  (wildcards allowed)")
        self.processes = QLineEdit(", ".join(c.processes))
        self.depends = QLineEdit(", ".join(c.depends_on))
        self.depends.setPlaceholderText("processes that must be running, e.g. vendor.vehicle-hal")
        self.deps = QLineEdit(", ".join(c.dependencies))
        self.deps.setPlaceholderText("extra GitLab projects to remember (dependencies)")
        self.subdir = QLineEdit(c.source_subdir)
        self.subdir.setPlaceholderText("optional: only index this folder for log statements")
        for label, w in (("Name", self.name), ("GitLab project", self.project), ("Ref", self.ref), ("Owner team", self.owner),
                         ("Packages", self.packages), ("Processes", self.processes), ("Needs running", self.depends),
                         ("Dependency repos", self.deps), ("Source folder", self.subdir)):
            f.addRow(label, w)
        self.name.setReadOnly(comp is not None)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    def _ok(self) -> None:
        if not self.name.text().strip() or not self.project.text().strip():
            QMessageBox.warning(self, "Component", "Name and GitLab project are required.")
            return
        self.accept()

    def value(self) -> ComponentConfig:
        return ComponentConfig(name=self.name.text().strip(), project=self.project.text().strip().strip("/"),
                               ref=self.ref.text().strip(), owner=self.owner.text().strip(),
                               packages=_split(self.packages.text()), processes=_split(self.processes.text()),
                               depends_on=_split(self.depends.text()), dependencies=_split(self.deps.text()),
                               source_subdir=self.subdir.text().strip().strip("/\\"), tags=self._tags)


class CaptureDialog(QDialog):
    """Options for a live capture. Only "Clear" and "Raise buffers" change the device."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        from PySide6.QtWidgets import QDoubleSpinBox, QSpinBox
        self.setWindowTitle("Capture from device")
        self.setMinimumWidth(520)
        f = QFormLayout(self)
        self.serial = QLineEdit()
        self.serial.setPlaceholderText("empty = the only connected device")
        f.addRow("Device serial", self.serial)
        self.duration = QSpinBox()
        self.duration.setRange(0, 7 * 86400)
        self.duration.setValue(600)
        self.duration.setSuffix(" s")
        self.duration.setSpecialValueText("until I press Stop")
        f.addRow("Duration", self.duration)
        self.clear = QCheckBox("Clear the log buffers first (what they hold is saved to pre_clear.txt before clearing)")
        f.addRow("Clean start", self.clear)
        self.buffer = QLineEdit()
        self.buffer.setPlaceholderText("e.g. 16M: raise buffers with logcat -G (restored afterwards); empty = leave")
        f.addRow("Buffer size", self.buffer)
        self.ps = QSpinBox()
        self.ps.setRange(0, 900)
        self.ps.setValue(60)
        self.ps.setSuffix(" s")
        self.ps.setSpecialValueText("off")
        f.addRow("Process list every", self.ps)
        self.segment = QSpinBox()
        self.segment.setRange(1, 1024)
        self.segment.setValue(64)
        self.segment.setSuffix(" MB")
        f.addRow("Segment size", self.segment)
        self.max_gb = QDoubleSpinBox()
        self.max_gb.setRange(0, 10000)
        self.max_gb.setValue(20)
        self.max_gb.setSuffix(" GB")
        self.max_gb.setSpecialValueText("no limit")
        f.addRow("Raw log disk budget", self.max_gb)
        f.addRow("", QLabel("Past the budget the oldest raw segments are deleted; their index and the lines of\n"
                            "your synced components are kept, so analysis still works."))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Start capture")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    def options(self) -> dict:
        return {"serial": self.serial.text().strip() or None, "duration": self.duration.value() or None,
                "clear": self.clear.isChecked(), "buffer_size": self.buffer.text().strip() or None,
                "ps_interval": float(self.ps.value()), "segment_mb": float(self.segment.value()),
                "max_gb": self.max_gb.value() or None}
