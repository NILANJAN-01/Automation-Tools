"""Configuration: the only thing you should need to edit when copying this package."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from . import platform_utils


@dataclass
class UpdaterConfig:
    # --- identity -----------------------------------------------------------
    app_name: str
    """Display/folder name, e.g. ``"MyApp"``. Used for the install folder,
    data folder, keychain entry and shortcuts."""

    exe_name: str
    """Main executable inside the app folder *without* ``.exe``, e.g. ``"MyApp"``."""

    current_version: str
    """Version of the running build. Pass ``yourapp._version.__version__``."""

    # --- GitLab -------------------------------------------------------------
    gitlab_url: str
    """e.g. ``"https://gitlab.example.com"`` or ``"https://gitlab.com"``."""

    project_id: str | int
    """Numeric project ID (Settings > General) or ``"group/subgroup/project"``."""

    package_name: str
    """Generic package name used by the CI publish job (``PACKAGE_NAME``)."""

    manifest_filename: str = "manifest.json"

    # --- auth ---------------------------------------------------------------
    oauth_client_id: str | None = None
    """Application ID of a GitLab OAuth application (non-confidential, scope
    ``read_api``). Leave ``None`` to only allow pasted personal access tokens."""

    oauth_redirect_port: int = 53682
    """Loopback port for the OAuth redirect. The OAuth application in GitLab
    must have exactly ``http://127.0.0.1:<port>/callback`` as redirect URI."""

    # --- network ------------------------------------------------------------
    request_timeout: float = 30.0
    verify_tls: bool | str = True
    """``True``, ``False`` (don't!) or a path to a corporate CA bundle (.pem)."""

    # --- behaviour ----------------------------------------------------------
    auto_download: bool = False
    """False: notify first, download when the user clicks Update.
    True: download + unpack in the background, then notify "ready to install"."""

    check_interval_hours: float = 6.0
    initial_check_delay_s: float = 10.0
    health_timeout_s: float = 90.0
    """How long the helper waits for the new version to call ``report_healthy()``
    before rolling back."""

    stop_processes_in_install_dir: bool = True
    """Kill adb/scrcpy/etc. that run *from the app folder* before swapping."""

    helper_exe_name: str = "updater_helper"
    """Name (without .exe) of the helper executable shipped inside the app folder."""

    # --- paths (normally auto-detected) -------------------------------------
    install_dir: Path | None = None
    """Folder being updated. Default: folder of the running executable. Must be
    set explicitly to test updates when running from source."""

    data_dir: Path | None = None
    """Downloads, state and logs. Default: per-user folder outside the install dir."""

    extra_launch_args: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------------
    def __post_init__(self) -> None:
        self.gitlab_url = self.gitlab_url.rstrip("/")
        if self.data_dir is None:
            self.data_dir = platform_utils.default_data_dir(self.app_name)
        self.data_dir = Path(self.data_dir)
        if self.install_dir is not None:
            self.install_dir = Path(self.install_dir)

    # derived values ---------------------------------------------------------
    @property
    def api_url(self) -> str:
        return f"{self.gitlab_url}/api/v4"

    @property
    def project_ref(self) -> str:
        return quote(str(self.project_id), safe="")

    def resolved_install_dir(self) -> Path | None:
        return self.install_dir or platform_utils.running_install_dir()

    @property
    def exe_file(self) -> str:
        return platform_utils.exe_filename(self.exe_name)

    @property
    def helper_file(self) -> str:
        return platform_utils.exe_filename(self.helper_exe_name)

    @property
    def downloads_dir(self) -> Path:
        return self.data_dir / "downloads"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def health_file(self) -> Path:
        return self.state_dir / "health.json"

    @property
    def result_file(self) -> Path:
        return self.state_dir / "last_update.json"

    @property
    def keyring_service(self) -> str:
        return f"{self.app_name}-updater"
