# LogAnalyzer: product plan

## Goal

Given an app or service's source code and a device (or a bug report), report for each component:
**Problem**, **Suspicious**, **No problem seen** or **Cannot tell**, with the log lines and source
locations that support the verdict. It must work for any OEM's Android Automotive (AAOS) build.

## Key decision: index the code, do not train on it

Do not fine-tune a model on each OEM's code. Scripts extract facts from the source into a
**knowledge pack**, and a model reads only the relevant facts when explaining a finding.

- A pack is rebuilt in minutes for every software release. A trained model goes stale.
- Every claim can be traced to a file and line.
- One product serves every OEM. Only the pack differs.
- OEM code and logs stay on the customer's own machines.

Reconsider fine-tuning only if measurements later show retrieval is not enough.

## Architecture

```
 source repos --> [1 Indexer] --> knowledge pack --+
                                                   v
 device / bugreport --> [2 Collector] --> [3 Parser+Matcher] --> [4 Detectors]
                                                                      |
                                             report <-- [6 Explainer] <-- [5 Correlator]
```

| Module | Does | AI? |
|---|---|---|
| 1 Indexer | Reads manifests, `Android.bp`/Gradle, `init *.rc`, AIDL/HIDL, SELinux policy, vehicle property use, and every log statement (tag, level, message template, file, line) | No |
| 2 Collector | Read-only capture: all log buffers, `dumpsys`, processes, properties, tombstones, ANR traces; also accepts a bug report zip | No |
| 3 Parser and Matcher | Turns text into events and maps each line to the source statement that wrote it | No |
| 4 Detectors | Generic and component rules (below) | No |
| 5 Correlator | Orders events and follows dependencies: HAL died, then service lost binder, then app crashed | No |
| 6 Explainer | Writes cause and next step from the evidence only | Yes |

Five of the six modules work without a model, so results are repeatable and testable.

## Knowledge pack

One per component per build:

- identity: packages, processes, users, binaries, log tags
- interfaces: services offered and used, HALs, vehicle properties, permissions
- log catalogue: template, level, source location, enclosing method, whether it is on an error path
- expected behaviour: startup order and lines that should appear
- baseline: what a healthy run logs, and how often (learned from good runs)
- owner: team to notify
- the source commit and build fingerprint it was made from

## Detectors

**Generic (any Android device):** Java and native crashes, ANR, watchdog, service restart loops,
low-memory kills, binder deaths and transaction failures, SELinux denials, permission errors.

**Component (from the pack):**
- an error-path log statement fired
- an expected startup line is missing
- a message appears far more often than in the baseline
- a line that has never been seen in healthy runs
- a declared dependency is not running

## Limits to design around

- **Missing evidence is not health.** Buffers wrap (often 256 KiB), writes are dropped under load,
  and level properties hide lines. Check these first and answer "Cannot tell" when they apply.
- **Matching is imperfect.** Logging wrappers, strings built by concatenation, and R8 obfuscation
  need extra handling and mapping files. Report the match rate for each component.
- **Access differs.** Production (`user`) builds expose less than `userdebug`.
- **Silent faults** (wrong value, no log) will not be found. Say so in the report.
- **Privacy.** Logs can hold location, VIN, phone numbers and account names. Redact before any
  model sees them.
- **Logs are untrusted input.** An app can log text that looks like instructions. The model gets no
  tools and cannot change the device.

## Handling logd and the log buffers

We do not replace or modify `logd`. We read from it as early and continuously as possible, and
record what we could not see.

| Problem | Handling |
|---|---|
| Buffers are small (default 256 KiB) and wrap | Stream continuously instead of dumping afterwards; raise with `logcat -G 16M` where allowed, restore later |
| `-G` does not survive a reboot, and size properties are ignored on ordinary builds | Apply again after every boot |
| Default view omits some buffers | Capture `-b all`; the permissions of the reader decide what actually arrives |
| `adb logcat` does not reconnect | Supervisor restarts it, resumes with `-T <last time>`, removes the overlap |
| Writes are dropped when `logd` is overloaded | Read the `liblog` dropped counter in the events buffer and mark the time window |
| A slow reader is cut off ("Unexpected EOF") | Reader only writes raw data to disk; parsing happens separately |
| Level properties hide lines at the source | Record them at session start; raise a tag only if the user asks |
| Reboot, crash or lost USB | Record the boot ID, collect `logcat -L` (pstore) and tombstones where available |
| Car clock changes while running | Order by arrival within a boot; do not trust wall-clock time alone |
| Faults early in boot or with no host attached | Later: capture on the device with `logcat -f -r -n` as a service (needs a build that permits it) |

Three capture modes share one event format:

1. **Bug report** (offline): works with no setup, but only holds what survived.
2. **Live host capture** over adb: the default for development and test benches.
3. **On-device recorder**: for long drive tests, added later.

Each session writes a **coverage record**: buffers read, time range, gaps, drops, buffer sizes and
level properties. Detectors read it, so a gap produces "Cannot tell" and never "No problem seen".

Format: `-v threadtime,uid,usec,year,UTC` text first, since it works on old and new devices. Add
binary (`-B`) or `--proto` readers later behind the same interface.

## Scaling

Scale in this order, and only when a measurement calls for it.

| Level | Load | Shape |
|---|---|---|
| 1 | One developer, one device | One process, files on disk, SQLite |
| 2 | Test bench or CI, many devices | One collector per device, a queue, parallel workers, shared pack store |
| 3 | Organisation or fleet | Upload service, object storage, search database, dashboards |

Rules that make the later levels possible without a rewrite:

- every stage reads and writes a versioned event format, through an interface
- parsing is streaming, with bounded memory
- work is split by device, boot and session, with no shared state between sessions
- packs are cached by source commit and rebuilt only for changed files
- cheap rules run on every line; the model runs only on findings, grouped so one repeated crash is
  explained once
- new languages, detectors, OEM profiles and model providers are plugins

## OEM support

The core contains no OEM names. Each OEM supplies a profile:
source locations, component list and owners, custom log formats, extra rules, and redaction rules.
The OEM generates its own packs inside its network. Without source for a supplier component, the
pack is built from manifests and healthy-run baselines only, and verdicts are marked weaker.

## Repository layout

```
logcatAnalizer/
  core/          event model, pack schema, plugin interfaces
  indexer/       java_kotlin/  cpp/  aidl/  build_rc_sepolicy/
  collector/     adb/  bugreport/
  parser/        formats and matcher
  detectors/     generic/  automotive/
  correlator/
  explainer/     model providers, cloud or local, prompts, redaction
  report/        json, html
  cli/           index, capture, analyze
  profiles/      aosp/  (OEM profiles live in the OEM's own repo)
  evals/         labelled fault cases
```

Python first. Move only slow parts to a faster language after measuring.

## Phases

Effort figures are rough guesses for one developer.

| Phase | Build | Done when | Weeks |
|---|---|---|---|
| 0 | Fault set: AAOS emulator, open-source CarService, 20 to 30 injected faults plus healthy runs | Every case has a known answer | 1-2 |
| 1 | Indexer for Java/Kotlin and manifests, pack schema | At least 80% of CarService log lines map to source | 2-3 |
| 2 | Collector, parser, generic detectors, report | All injected crashes and ANRs found | 2 |
| 3 | Component detectors and baselines | Finds faults that generic rules miss | 3 |
| 4 | Correlator and explainer | Beats giving the raw log to a general model | 3 |
| 5 | C++, AIDL/HAL, `rc`, SELinux indexing | A fault crossing app, service and HAL is traced | 4 |
| 6 | OEM profile, CI integration, web view | A second codebase works with no core changes | 4+ |

## How to measure it

- faults found (recall) and false alarms on healthy runs (precision)
- correct component named as root cause
- share of log lines matched to source
- explanations whose cited lines really support them
- **comparison with a general model given the same raw log.** If logcatAnalizer does not clearly win,
  the product is not yet worth building further. Check this early, at the end of phase 2.

## What can be reused

- `adb-logcat-internals`: log pipeline facts and `log_doctor.py` (not yet run against a device)
- `android-logcat-analyzer`: an existing crash and ANR script, a candidate starting point for the
  generic detectors (review it first)

## Open questions

1. Is OEM source available to you, or only the device and logs?
2. May logs go to a cloud model, or must the model run locally?
3. Who is the first user: developers at their desk, or CI test runs?
4. Do you have the right to use any employer or OEM code for this? Settle that before indexing it.
