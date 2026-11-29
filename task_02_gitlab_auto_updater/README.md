# GitLab auto-updater (`update_manager`)

Backend only: no UI. Your UI talks to it through Qt signals (`QtUpdateBridge`)
or plain callbacks (`UpdateManager`).

```
update_manager/          <- copy into your app repo (package)
  config.py              UpdaterConfig: the only thing you edit
  service.py             UpdateManager: check / download / install, background thread
  qt_bridge.py           QtUpdateBridge: same thing as PySide6 signals
  auth.py                GitLab sign-in: pasted token or browser (OAuth+PKCE), OS keychain
  gitlab_client.py       Releases API + Generic Package Registry
  downloader.py          resumable download + SHA-256 check
  staging.py             safe unzip into <install>.new (keeps Linux exec bits/symlinks)
  swap.py                folder swap + health check + rollback (runs in the helper)
  helper_main.py         entry point of the helper exe
  relocate.py            first-run move to the standard folder + shortcuts
  manifest.py, version.py, errors.py, platform_utils.py
updater_helper.py        <- copy: PyInstaller entry script for the helper exe
ci/release.gitlab-ci.yml <- copy: publish + release jobs (include it)
ci/scripts/              <- copy: version_stamp.py, make_zip.py, publish_release.py
examples/integration_example.py   reference wiring for your main()
main.py                  diagnostics CLI: platform / check (ask GitLab) / verify-manifest
tests/                   unittest suite (fake GitLab server, no network needed); copy to
                         tests/update_manager_tests/ in the app repo (helpers live in
                         um_testkit.py, so they don't clash with the app's own test helpers)
AGENT_BRIEF.md           step-by-step brief for an AI agent doing the integration
requirements.txt         runtime dependencies
```

Quick start in this folder (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests
.\.venv\Scripts\python.exe main.py platform
.\.venv\Scripts\python.exe main.py check --gitlab-url https://gitlab.example.com --project group/app --package myapp --current 1.0.0
```

`main.py check` reads the token from `GITLAB_TOKEN`, or asks for it, and never
stores it. It shows what the app would see: the latest version, whether the
update is mandatory, and the zip for each platform.

---

## 1. How it works

```
 CI (on tag v1.4.0)                         GitLab project (private)
 ──────────────────                         ─────────────────────────
 build_windows / build_linux  ──zips──►  Package Registry  myapp/1.4.0/
   (stamps _version.py,                    MyApp-1.4.0-windows-x86_64.zip
    builds updater_helper)                 MyApp-1.4.0-linux-x86_64.zip
 publish_update_package       ──────►      manifest.json  (version, sha256, size, notes, min_version)
 create_release               ──────►  Release v1.4.0 (links to the above)

 App (every user, own GitLab login)
 ──────────────────────────────────
 start ─► report_healthy() ─► consume_last_update_result()
       └► every 6 h: GET /releases  ─► GET manifest.json ─► newer?  ─► signal update_available
 user clicks Update ─► download zip (resumable) ─► verify sha256 ─► unzip to  MyApp.new\
                                                                     ─► signal ready_to_install
 user clicks Restart ─► copy updater_helper to %LOCALAPPDATA%\MyApp\updater\helper\, start it ─► app quits

 updater_helper
 ──────────────
 wait for app pid to exit ─► stop processes running FROM the app folder (bundled adb server, scrcpy)
 MyApp ─► MyApp.old ;  MyApp.new ─► MyApp ;  launch MyApp
 new app calls report_healthy() within 90 s ?  yes ─► delete MyApp.old          (status: success)
                                               no  ─► restore MyApp.old, relaunch old   (status: rolled_back)
```

Paths used at runtime:

| What | Windows | Linux |
|---|---|---|
| App (install dir) | `%LOCALAPPDATA%\Programs\MyApp\` | `~/.local/share/MyApp/` |
| Staged update | `...\Programs\MyApp.new\` | `~/.local/share/MyApp.new/` |
| Updater data (downloads, state, logs) | `%LOCALAPPDATA%\MyApp\updater\` | `~/.local/state/MyApp/updater/` |
| Helper log | `...\updater\logs\updater_helper.log` | same |
| Token | Windows Credential Manager (`MyApp-updater`) | Secret Service; fallback `updater/state/credentials.json` (0600) |

Nothing is written inside the install folder, so a swap never loses user data.
Your app already keeps its own data elsewhere (Q5).

---

## 2. Integration checklist

### 2.1 Copy files and add dependencies

Copy `update_manager/`, `updater_helper.py` and `ci/` into your app repo (repo root).
Add to your `requirements.txt`:

```
requests>=2.28
packaging>=21
keyring>=24
psutil>=5.9
```

### 2.2 Version from the git tag

Commit a default `yourapp/_version.py`:

```python
__version__ = "0.0.0.dev0"
```

CI overwrites it from the tag (`ci/scripts/version_stamp.py`). Dev builds are
`0.0.0.dev0`, which is older than every release, so a dev build always sees updates.

### 2.3 Wire it into `main()`

See `examples/integration_example.py` for a runnable version. The minimum:

```python
from update_manager.config import UpdaterConfig
from update_manager.qt_bridge import QtUpdateBridge
from update_manager.relocate import ensure_standard_location
from yourapp._version import __version__

config = UpdaterConfig(
    app_name="MyApp", exe_name="MyApp", current_version=__version__,
    gitlab_url="https://gitlab.example.com", project_id="group/myapp",
    package_name="myapp",            # == PACKAGE_NAME in ci/release.gitlab-ci.yml
    oauth_client_id=None,            # set after 3.1 to enable "Sign in with GitLab"
)

if ensure_standard_location(config).needs_restart:   # first updater version only
    sys.exit(0)

window.show()
bridge = QtUpdateBridge(config, parent=window)
bridge.report_healthy()                      # MUST be called, or the helper rolls back
last = bridge.consume_last_update_result()   # show "Updated to X" / "Update failed"
bridge.update_available.connect(...)
bridge.quit_requested.connect(app.quit)
app.aboutToQuit.connect(bridge.stop)
bridge.start()
```

Import from the submodules (`update_manager.config`, `update_manager.qt_bridge`)
and not from the package root. The root uses lazy imports so the helper exe
stays small, and PyInstaller can't see through lazy imports.

### 2.4 What your UI has to handle (the contract)

| Signal (`QtUpdateBridge`) | Meaning | Your UI should |
|---|---|---|
| `update_available(UpdateInfo)` | Newer release found | Show version, `notes`, size; buttons **Update** → `download()`, **Later**, **Skip** → `skip_version(v)`. If `info.mandatory`: don't offer Later/Skip. |
| `progress(done, total)` | Download bytes | Progress bar; **Cancel** → `cancel()` (resumes next time). |
| `ready_to_install(UpdateInfo)` | Unpacked and verified | "Restart to update. Connected devices will disconnect." → `install_and_restart()`. |
| `quit_requested()` | Helper started | Connect to `app.quit`. Save user work first if you need to. |
| `auth_required()` | No/expired/revoked token | Sign-in panel: `sign_in_with_browser()` if `bridge.oauth_available`, else token field → `set_personal_token(t)`. |
| `signed_in()` | Token accepted | Hide sign-in panel (a check runs automatically). |
| `no_update()` | Up to date | Only show for a user-initiated check. |
| `error(UpdateError)` | Something failed | Ignore when `err.quiet` or `err.kind` is `OFFLINE`/`CANCELLED`/`AUTH`; otherwise show `err.message`. |
| `state_changed(str)` | `UpdateState` value | Optional: status bar text. |

Other calls: `check_now()` (Help → Check for updates), `sign_out()`,
`bridge.available_update`, `bridge.state`.

Without Qt you can use `UpdateManager(config, UpdateCallbacks(...))` directly.
The callbacks run on the worker thread.

### 2.5 PyInstaller: build the helper

The helper has to be a separate one-file exe, because the onedir folder it
replaces can't run its own replacement.

```
pyinstaller --noconfirm yourapp.spec                       # -> dist/MyApp/  (as today)
pyinstaller --noconfirm --onefile --noconsole --name updater_helper ^
            --distpath dist/helper --workpath build/helper updater_helper.py
copy dist\helper\updater_helper.exe dist\MyApp\
```

On Linux, drop `--noconsole` and `.exe`, then `chmod +x`. Your main spec needs
no change, as long as you import the submodules as in 2.3.

### 2.6 CI

1. In `.gitlab-ci.yml`: `include: [{ local: ci/release.gitlab-ci.yml }]`.
2. In `ci/release.gitlab-ci.yml`, set `APP_NAME`, `PACKAGE_NAME`, and the build job names under `publish_update_package.needs`.
3. Make your build jobs do the three marked steps from the `.build_*_example` jobs:
   stamp the version, build and copy the helper, and run
   `make_zip.py dist/MyApp dist/release/MyApp-<ver>-<platform>.zip`.
   The platform suffix must be `windows-x86_64` / `linux-x86_64` / `linux-aarch64`.
4. Release: `git tag -a v1.4.0 -m "Release notes here" && git push origin v1.4.0`.
   The tag message becomes the release notes shown in the app.
5. Force an update: run the tag pipeline with the variable `UPDATE_MIN_VERSION=1.3.0`,
   and every client older than 1.3.0 gets `info.mandatory == True`.

Only tags matching `vX.Y.Z` publish. The zips stay in the Package Registry
permanently, while CI job artifacts expire after 1 day.

---

## 3. One-time GitLab setup

### 3.1 Browser sign-in (recommended)

Group owner: **Group → Settings → Applications → Add new application**

* Name: `MyApp updater`
* Redirect URI: `http://127.0.0.1:53682/callback` (must equal `oauth_redirect_port`)
* Confidential: **unchecked** (desktop app; PKCE replaces the secret)
* Scopes: **`read_api`**

Put the *Application ID* into `UpdaterConfig.oauth_client_id`. The ID isn't a
secret, so shipping it in the app is fine.

### 3.2 Personal-token fallback (always available)

Users: **Avatar → Edit profile → Access tokens → Add new token**, scope `read_api`,
then paste it into the app. Tokens expire, and when one does the app emits
`auth_required` again.

### 3.3 Permissions

Every user needs at least the **Reporter** role on the project (or its group)
to read releases and packages. When you remove someone from the group, their
updates stop.

---

## 4. Rollout (Q16)

1. Release `v1.0.0`, the first version with the updater, through the pipeline.
2. Tell users once: "download 1.0.0, extract, run".
   On first start it copies itself to `%LOCALAPPDATA%\Programs\MyApp`, creates
   Start Menu/Desktop shortcuts, restarts from there and asks them to sign in.
   The old extracted folder can be deleted. `relocate.remove_old_copy()` does
   this if you want to offer it in the UI.
3. Every later tag reaches them automatically.

---

## 5. Testing

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt PySide6   # PySide6 only for the Qt bridge test
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

The suite uses the standard-library `unittest`, and pytest also runs it. It runs against a local fake GitLab server. It covers version
comparison, manifest validation, resumable downloads (connection drop, server
ignoring Range, checksum mismatch, cancel), zip-slip/permissions/symlinks,
every swap branch (success, crash → rollback, hang → rollback, locked folder,
app not exiting, interrupted swap recovery), OAuth PKCE and refresh, the
keychain fallback, the CI scripts, the real helper CLI, and Qt signals
arriving on the GUI thread.

It was also run end to end on Windows 11 with real processes. Version 1.0.0
started a long-running child process from its own folder, as the bundled adb
server does, which kept files locked. It then checked, downloaded, verified and
staged the update, started the helper and exited. The helper stopped the child,
swapped the folders, and launched 2.0.0, which reported healthy and saw
"Updated 1.0.0 -> 2.0.0" (about 8 s in total). With a crashing 2.0.0, the helper
rolled back to 1.0.0 in under a second, and 1.0.0 saw `rolled_back`.

Before the first real rollout, try it against a scratch GitLab project:
tag `v0.9.0` and install it, tag `v0.9.1` and update. Then tag a deliberately
broken `v0.9.2`, one that exits before `report_healthy()`, and check that it
rolls back to 0.9.1.

---

## 6. Troubleshooting

| Symptom | Look at / fix |
|---|---|
| Update "failed"/"rolled_back" | `updater\logs\updater_helper.log`; the message is also in `consume_last_update_result()`. |
| Always rolls back | The new version never calls `report_healthy()`, or calls it more than `health_timeout_s` (90 s) after start. |
| `PERMISSION` error | App runs from a folder the user can't write (Program Files, network share). The first-run relocation fixes this. |
| TLS error | Internal CA: `UpdaterConfig(verify_tls=r"C:\path\ca.pem")`. |
| Behind a proxy | `HTTPS_PROXY` env var is honoured (requests). |
| Browser sign-in "cannot listen on port" | Another program uses 53682. Change `oauth_redirect_port` **and** the OAuth app's redirect URI. |
| Same broken version offered again? | It isn't, in background checks: a version that rolled back is auto-skipped. A manual "Check for updates" still offers it. |
| `[WinError 4551] An Application Control policy has blocked this file` | Windows 11 **Smart App Control** / WDAC blocks unsigned exes, and it hit unsigned PyInstaller builds during testing of this package. It applies to your app today too, not just the updater. Fix: code-sign `MyApp.exe` **and** `updater_helper.exe` (see 7), or have IT allow them. |
| Antivirus quarantines `updater_helper.exe` | Unsigned PyInstaller one-file exes sometimes get flagged. Whitelist it, or code-sign (see 7). |
| Linux: no keyring | Token falls back to `updater/state/credentials.json` with mode 0600. |

---

## 7. Deliberately left for later

* **Signed manifest** (`signature` field is reserved): an Ed25519 key in a protected CI variable signs `manifest.json`, and the app checks it with a built-in public key.
* **Windows code signing** (Authenticode): reduces antivirus and SmartScreen warnings.
* Delta updates, beta/stable channels, macOS.
