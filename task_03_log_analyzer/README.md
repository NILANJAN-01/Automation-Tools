# LogAnalyzer

Per-component verdicts (**Problem**, **Suspicious**, **No problem seen**, **Cannot tell**) from
Android logs, backed by facts indexed from the component's source, with root-cause analysis that links
each finding to the code (pulled from GitLab) and to who should fix it. Design: [`docs/PLAN.md`](docs/PLAN.md).

## Download (Windows, nothing to install)

[`release/LogAnalyzer-0.1.0-windows-x64.zip`](release/LogAnalyzer-0.1.0-windows-x64.zip): unzip it anywhere and run
`LogAnalyzer\LogAnalyzer.exe` (desktop app) or `LogAnalyzer\lca.exe` (command line, e.g. `lca.exe doctor`).
Python, Qt and the Rust memory engine (`remem.exe`) are inside. Keep the whole folder together.

The exes are not code-signed. Windows SmartScreen asks first ("More info" > "Run anyway"); Smart App Control
or a company application policy blocks them until they are signed. To build the package yourself:
`powershell -ExecutionPolicy Bypass -File packaginguild.ps1` (needs Python 3.11+ and Rust).

## From source

Python 3.11+. The engines use only the standard library; the desktop app needs PySide6. Run from this folder.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py                  # desktop app
.\.venv\Scripts\python.exe main.py analyze --help   # command line (same as python -m lca)
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

Command line:

```
python -m lca index    --profile evals/fixtures/profile.json --out packs/        # source -> knowledge packs
python -m lca baseline --pack packs/CarDemoService.json healthy1.txt healthy2.txt # learn healthy runs
python -m lca capture  --out session/ --duration 600 [--serial X] [--buffer-size 16M]
python -m lca analyze  bugreport.zip --packs packs/ --format html -o report.html
python -m unittest discover -s tests
```

`analyze` reads a plain logcat file, a bug report (`.zip` or `.txt`), or a `capture` session
folder. It exits with 3 when any component has a Problem, so CI can gate on it.

## Desktop app: RCA before a developer picks it up

```
pip install -r requirements.txt
python -m lca_app [--workspace DIR]
```

Two engines, connected in one workspace:

```
 GitLab ──(token)──► Code engine ──► remem memory (component + dependency source, all commits deduplicated)
                          │                 ▲
                          └─► knowledge pack │ code lookups
                                     ▼       │
 bug report / log / device ──► Log engine ──► findings ──► RCA: root cause, chain, code, recent commits, owner
```

1. **Settings**: GitLab URL and a personal access token (`read_api`, `read_repository`). The token goes
   to Windows Credential Manager (or stays in memory for the session), never into the workspace files.
   Plain http is refused except for localhost. A company CA bundle can be set.
2. **Components**: add each component (name, GitLab project, ref, owner, package patterns, processes it
   needs). **Sync** downloads the repo archive at the ref, follows dependencies (git submodules on the same
   GitLab, plus `Android.bp` modules and Gradle artifacts you map once to a project), stores everything in
   memory and rebuilds the knowledge pack, keeping its learned baseline. Re-syncing an unchanged commit
   downloads nothing.
3. **RCA**: choose a bug report, log or capture session, or capture from a device over adb. You get
   per-component verdicts, the root cause (even when it is in another component or a dependency), the
   chain of effects, the exact source lines (matched log statements, Java/Kotlin and native stack frames,
   exception throw sites, log text found in dependency code), recent commits to those files, and who to
   route it to. Reports are saved as HTML and JSON under `<workspace>/reports/`.
   **Mark this run as healthy** adds a log to a component's baseline.
4. **Code memory**: everything remembered, with literal search across all repos and a file viewer.

The same flow without the GUI: `python -m lca sync --workspace W NAME`, `python -m lca rca --workspace W bugreport.zip`,
`python -m lca search --workspace W "text"` (token from `LCA_GITLAB_TOKEN` or the credential store).

### remem: the memory engine (Rust)

`remem/` is a standard-library-only Rust program: content-addressed blobs (SHA-256), one snapshot per repo
and commit, and a trigram index saved to disk, served as JSON lines over stdin/stdout (`remem/FORMAT.md`).
`lca/codeengine/pyremem.py` implements the same store and protocol in Python; the app uses the Rust
engine when it can start it and otherwise falls back, saying why in the status bar. Either engine
opens a store the other wrote; `tests/test_codeengine.py` runs the same contract test against every
engine that can run.

```
cd remem && cargo build --release        # app finds remem/target/release/remem(.exe), or set LCA_REMEM_BIN
```

On a PC with Windows Smart App Control or WDAC, unsigned programs you build are blocked: sign `remem.exe`
with a code-signing certificate your policy trusts, or build it in CI and ship it signed. Until then the
Python engine is used.

## Live capture, ANRs, services, several runs

```
python -m lca capture --out S --duration 3600 --clear --ps-interval 60 --max-gb 20 --packs packs/
python -m lca analyze S --packs packs/ --since 2026-12-07T10:00 --until 2026-12-07T10:30
python -m lca analyze testpc_logcat.txt bugreport.zip --packs packs/        # one incident, two inputs
python -m lca analyze failing.zip --compare-with good.zip --packs packs/    # what is new in the failing run
python -m lca ingest  --out STORE huge1.log huge2.log.gz                    # index big existing logs once
```

- **Clear (opt-in)**: `--clear` (or the checkbox in the app) saves the buffers to `pre_clear.txt`, then
  clears them, once, before the capture. If the save fails nothing is cleared, and it never clears after a
  reconnect or reboot. Capture is otherwise read-only; `-G` buffer sizes are restored at the end.
- **Services not running**: a process list (`ps -A`, with boot id and device time) is taken every
  `--ps-interval` seconds. A component's process or a dependency that disappears between two lists, or comes
  back with a new pid, is reported even when it died without logging it, and linked to its crash when there
  was one. "Dependency not running" uses the latest list, not "was seen once".
- **ANRs**: the ANR thread dump (`/data/anr/anr_*` in a bug report, "VM TRACES AT LAST ANR", or pulled live on
  userdebug/eng builds) is read: the main thread's state, the lock it waits for and the thread holding it
  (deadlocks found), and binder calls it is stuck in. The RCA opens the code at those frames. A dump whose
  log lines have wrapped away still becomes an ANR finding.
- **Several inputs**: merged by time; lines present in more than one input are kept once; inputs from the
  same boot (same boot id, or overlapping times) share process names.
- **Compare**: new, gone and much more frequent findings, and verdict changes, against a good run.

### Millions and billions of lines

Every raw line is parsed exactly once, when its segment closes (about 165,000 lines/s here, including
compression; a busy head unit logs a few thousand per second). That one pass keeps, per segment, an index
(time range, buffers, lines per process and per tag, crash/ANR "anchors", the pid map) and extracts: every
line a generic rule needs, plus the lines of the chosen components and their dependencies. Analysis reads
only the extracts (in the test, 32 of 150,000 lines) and skips segments outside `--since/--until`.
A component added later gets its own extract, built only from segments whose index shows its processes or
tags. Raw segments are gzipped and, past `--max-gb`, deleted oldest first (segments with anchors last);
indexes and extracts stay, and a component whose raw lines were deleted before it was added gets
"Cannot tell" for that time. Plain log files of any size are streamed, never loaded whole. Layout:
`lca/collector/logstore.py`.

## Adding your own (OEM) components

Write a profile in your own repo (the core holds no OEM names) and pass its path to `--profile`.
`packages` and `processes` accept wildcards (`com.vendor.app*`), and a package also owns its
sub-processes (`com.vendor.app:remote`). A component without `sources` still works: it is matched by
name, and the generic rules and healthy-run baselines apply; with sources you also get
source-located findings. See `tests/test_oem_profile.py`.

## Layout

| Folder | Module in the plan | What it does |
|---|---|---|
| `lca/core` | core | Versioned event and finding model, coverage record, pack schema, plugin registry, profiles |
| `lca/indexer` | 1 Indexer | Java/Kotlin (`Log`, `Slog`, `Slogf`, `Timber`, profile wrappers), C/C++ (`ALOGx`, `__android_log_print`, `LOG() <<`), `AndroidManifest.xml`, `Android.bp`, init `.rc`, AIDL, vehicle property use. Incremental by file hash |
| `lca/collector` | 2 Collector | Bug report reader (sections, props, `ps`, tombstones, ANR files); live adb supervisor |
| `lca/parser` | 3 Parser and Matcher | `threadtime[,uid,usec,year,zone]` and `time` formats, streaming; template matcher |
| `lca/detectors` | 4 Detectors | `generic`, `component` (pack-driven), `automotive` (heuristic) |
| `lca/correlator` | 5 Correlator | Cause links (HAL died → binder lost → crash), folding of repeats, one finding per line |
| `lca/explainer` | 6 Explainer | Redaction, untrusted-log prompt, `template` (offline) or `command` (local program) provider |
| `lca/report` | report | Text, JSON, single-file HTML |
| `lca/profiles/aosp` | profiles | AOSP car components (paths only; no OEM names in core) |
| `evals/fixtures` | evals | Sample component source, healthy runs, a faulty bug report with 10 labelled faults |

## How the plan's limits are handled

- **Missing evidence is not health.** Gaps, drops (`liblog` counter, chatty `expire`), tags hidden by
  `log.tag.*`, a dependency that could not be checked, or a component start outside the window all
  become reasons, and a component without findings then gets "Cannot tell".
- **Buffers wrap / adb disconnects.** Live capture streams `-b all` to disk unparsed, resumes with
  `-T <epoch>` after a disconnect, removes the overlap when reading, and records a gap when there was
  none to remove. A new boot id triggers `logcat -L`, re-applies `-G`, and records the reboot.
  `-G` is only used when asked and is restored at the end.
- **Clock jumps.** Order is arrival order within a boot. Bug report sections (one per buffer) are
  merged by time, because that is the only order they share.
- **Matching is imperfect.** Each component shows its match rate; profiles can declare wrappers.
- **Privacy and untrusted logs.** Redaction runs on message text before any model; the prompt marks
  logs as data, and the model gets no tools.

## Status against the plan's phases

| Phase | State |
|---|---|
| 0 Fault set | Synthetic fixtures with known answers (`evals/fixtures`, `make_fixtures.py`). **Not yet** an AAOS emulator with real CarService and injected faults. |
| 1 Indexer + pack schema | Done for Java/Kotlin/manifests. The 80%-of-CarService target is **not measured**: needs CarService source. |
| 2 Collector, parser, generic detectors, report | Done. Live adb capture is **untested against a device**. |
| 3 Component detectors and baselines | Done: error path, missing startup line, rate, never-seen line, dependency not running. |
| 4 Correlator and explainer | Correlator done. Explainer has the interface, redaction and an offline template; no model is wired in until open question 2 (cloud or local) is answered. |
| 5 C++, AIDL/HAL, rc, SELinux | C++, AIDL and rc started; HIDL and SELinux policy not read yet. |
| 6 OEM profile, CI, web view | Profile format and CI exit code exist; no web view. |

Not built yet: on-device recorder, binary/`--proto` readers, SQLite storage, R8 mapping files.
