# Brief: integrate the GitLab auto-updater into this app

You are working in the repository of a PySide6 desktop app for Windows and
Linux. It is built with PyInstaller (onedir: the exe plus bundled Python, adb
and scrcpy), zipped in GitLab CI, and published on GitLab Releases. Today
users download the zip by hand. Your job is to make the app update itself
using the **vendored** `update_manager` package.

The design is settled and tested (57 tests, plus a real-process update and
rollback on Windows). Your work is integration. `update_manager/` is
vendored code: you configure it through `UpdaterConfig` and connect it at the
app's startup. If the package itself seems to need a change, write it up in
the final report so the owner can decide.

The reference is **`README.md` of the update manager**. It is the single source
of truth for the flow, runtime paths, the UI signal contract (§2.4), GitLab
setup (§3), rollout (§4) and troubleshooting (§6). Read it before step 3.

Source of the files to vendor, if they are not in this repo yet: the
`task_02_gitlab_auto_updater/` folder of
<https://github.com/NILANJAN-01/Automation-Tools> (clone it, or use the folder
this brief sits in). Copy from there; the paths below are relative to that folder.

---

## Steps

### 1. Survey the repo

Fill in this **facts table**, with a `file:line` (or command output) as
evidence for every row:

| Fact | Used for |
|---|---|
| App entry point: where `QApplication` is created and the main window is shown | step 5 |
| Every place the app's version string is defined or displayed | step 4 |
| PyInstaller spec file(s) / build command; resulting `dist/<Folder>/` and exe name | steps 5, 7 |
| Bundled adb/scrcpy location inside the dist folder | sanity check only |
| `.gitlab-ci.yml` (and includes): build job names, runner type per job (Windows PowerShell / Linux docker), the step that makes the zip, current zip name | step 8 |
| GitLab base URL and project path (`git remote -v`) | step 5 |
| Python version used in CI and locally; test runner and test folder | steps 3, 9 |
| Any file the app writes next to its exe or into its install folder (search for `sys.executable`, `__file__`, `_MEIPASS`, relative paths in open/write) | invariant 6 |
| Existing settings dialog / menu / status-bar patterns the UI step can reuse | step 6 |

**Done when** every row has evidence, or is moved to the question list for step 2.

### 2. Ask the owner

Ask once, in one message: every unresolved row from step 1, plus these. Give
your proposed default for each.

- `app_name` (folder and shortcut name) and `package_name` (GitLab generic package; lowercase, e.g. the repo name).
- `oauth_client_id`: do they already have a GitLab OAuth application (README §3.1)? The default `None` means pasted personal tokens only, which works on day one.
- UI: should you build the update UI (step 6), or only connect the signals to stub handlers for the owner to finish? The owner previously said they would do the UI.

**Done when** every question has an answer or an accepted default.

### 3. Vendor the files

Copy to these places in this repo:

| From | To |
|---|---|
| `update_manager/` | `update_manager/` (repo root, next to the app package) |
| `updater_helper.py` | repo root |
| `ci/release.gitlab-ci.yml`, `ci/scripts/*.py` | `ci/` (merge if `ci/` exists) |
| `tests/*.py` | `tests/update_manager_tests/` |
| `examples/integration_example.py` | read it as a model; leave it out of the repo |
| `main.py` | optional: `tools/update_check.py`. A diagnostics CLI (`check` asks GitLab what the app would see) |

Add `requests>=2.28`, `packaging>=21`, `keyring>=24`, `psutil>=5.9` to the
app's requirements (keep its pinning style). Install them.

**Done when** `python -m unittest discover -s tests/update_manager_tests`
passes in the app's environment (one skip on Windows is expected; pytest runs
the same tests if the app uses pytest), and the app's own test suite still
passes. `test_main_cli.py` imports `main`, so leave it out if `main.py` isn't
vendored.

### 4. Version from the git tag

- Create `<app_package>/_version.py` with `__version__ = "0.0.0.dev0"` and commit it.
- Make every version site from step 1 read `__version__` from it. Leave
  exactly one hard-coded version: the dev default in that file.

**Done when** a search for the old version string finds only history/changelog
entries, and the app shows `0.0.0.dev0` when run from source.

### 5. Connect the updater at startup

Create `<app_package>/updater_setup.py` with one function that builds the
`UpdaterConfig` from the step 1/2 facts. Then, in the entry point, in this order:

1. `ensure_standard_location(config)`. If `needs_restart`, exit before the window is created.
2. Create and show the main window.
3. `bridge = QtUpdateBridge(config, parent=main_window)`.
4. `bridge.report_healthy()`.
5. `bridge.consume_last_update_result()`, and pass it to the UI (step 6).
6. Connect `bridge.quit_requested` to `app.quit` and `app.aboutToQuit` to `bridge.stop`.
7. `bridge.start()`.

Model it on `examples/integration_example.py`.

**Done when** the app starts from source without errors, the existing
behaviour is unchanged, and with no stored token the `auth_required` signal fires
(visible in logs) about 10 s after start.

### 6. UI (as decided in step 2)

Every signal in README §2.4 gets a handler. Reuse the app's own patterns from
step 1, so the update UI looks native. The `ready_to_install` prompt warns
that connected devices disconnect during the restart. For a mandatory update,
the prompt offers only "Update". Add a "Check for updates" action that calls
`bridge.check_now()` next to the app's About/Help items.

**Done when** each §2.4 row is connected to a handler, either real or a stub
marked `# TODO(owner)`, as agreed in step 2.

### 7. PyInstaller: ship the helper

Wherever the app is built (spec, script or CI job), add these after the main build:

```
pyinstaller --noconfirm --onefile [--noconsole on Windows] --name updater_helper \
            --distpath dist/helper --workpath build/helper updater_helper.py
copy/cp dist/helper/updater_helper[.exe]  dist/<Folder>/
```

**Done when** a local build produces `dist/<Folder>/updater_helper[.exe]`
next to the main exe, and the built app still starts.

### 8. CI

Follow README §2.6: include `ci/release.gitlab-ci.yml`, set `APP_NAME` /
`PACKAGE_NAME`, and point `publish_update_package.needs` at the real build
jobs. Merge the three marked steps of `.build_*_example` (stamp version → build
and copy the helper → `make_zip.py` with the `<APP>-<ver>-<platform>.zip` name)
into the existing build jobs, in each runner's shell syntax.

**Done when** the merged config passes GitLab CI Lint (`glab ci lint`, or
*Build → Pipeline editor → Validate*), the build jobs on release tags
produce `dist/release/<APP>-<ver>-windows-x86_64.zip` /
`...-linux-x86_64.zip`, and branch pipelines behave as before.

### 9. Report

Give the owner:

- Files added or changed, one line each.
- The facts table.
- Anything in `update_manager/` you think should change, with the reason.
- The manual release test from README §5 (scratch tags `v0.9.0` → `v0.9.1` →
  broken `v0.9.2` that must roll back), written as steps for the owner to run.
  The owner creates and pushes tags.

**Done when** the report covers every item above.

---

## Invariants (each one comes from a real failure mode)

1. **Call `report_healthy()` after the main window is shown.** The helper keeps
   a new version only after that call arrives, within 90 s (`health_timeout_s`).
   Without it, every update rolls back.
2. **Import from submodules**: `update_manager.config`, `.qt_bridge`,
   `.relocate`. The package root uses lazy imports (it keeps the helper exe
   small), and PyInstaller only bundles what it can see.
3. **`updater_helper` is its own `--onefile` exe**, copied into the app folder.
   The app copies it to a temp folder and runs it from there, because the app
   folder is about to be renamed.
4. **Quit right after `install_and_restart()`.** The helper waits for the app's
   process to exit. Save user work before calling it.
5. **Callbacks run on the updater's worker thread.** UI code connects to
   `QtUpdateBridge` signals, which Qt delivers on the GUI thread.
6. **The app folder is replaced on every update.** Everything the app writes
   belongs in a per-user location (`QStandardPaths`, `%APPDATA%`,
   `~/.config`). Report any file written next to the exe.
7. **Zip with `ci/scripts/make_zip.py`** on both platforms. It keeps the Linux
   executable bits and symlinks that `Compress-Archive` and plain `zipfile` lose.
8. **Tokens come only from the user at runtime** (browser sign-in or pasted
   token, stored in the OS keychain). CI uploads with `CI_JOB_TOKEN`. The repo
   and CI variables stay free of personal tokens.
9. **Windows Smart App Control can block unsigned exes** (`WinError 4551`).
   This was seen while testing on Windows 11. If it shows up in local runs,
   report it; it is the code-signing decision in README §7.
