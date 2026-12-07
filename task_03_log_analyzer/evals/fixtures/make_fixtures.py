"""Generate the labelled log fixtures. Run from anywhere; files are written next to this script.

Each faulty case lists its known answer in EXPECTED, which tests/test_evals.py checks.
Format: `logcat -v threadtime,uid,usec,year,UTC`, as the collector captures it.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
DAY = "2026-12-07"


def L(t, uid, pid, tid, lvl, tag, msg):
    return "%s %s %5s %5d %5d %s %-8s: %s" % (DAY, t, uid, pid, tid, lvl, tag, msg)


def ts(sec):
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return "%02d:%02d:%02d.%06d" % (10 + h, m, s, int(round((sec - int(sec)) * 1e6)))


def startup(t, pid, trip, ok=True):
    out = [L(ts(t), "1000", 1500, 1533, "I", "ActivityManager",
             "Start proc %d:com.example.cardemo/u0a50 for service {com.example.cardemo/com.example.cardemo.CarDemoService}" % pid),
           L(ts(t + 0.1), "10050", pid, pid, "I", "CarDemoService", "onCreate: connecting to vehicle HAL")]
    if ok:
        out += [L(ts(t + 0.2), "10050", pid, pid, "I", "CarDemoService", "Vehicle HAL connected, version 2"),
                L(ts(t + 0.3), "10050", pid, pid, "I", "CarDemoService", "CarDemoService ready"),
                L(ts(t + 1.0), "10050", pid, pid + 19, "I", "TripRecorder", "Trip %d started" % trip)]
    else:
        out += [L(ts(t + 0.2), "10050", pid, pid, "E", "CarDemoService", "Failed to connect to vehicle HAL"),
                L(ts(t + 0.2), "10050", pid, pid, "E", "CarDemoService", "android.os.DeadObjectException"),
                L(ts(t + 0.3), "10050", pid, pid, "I", "CarDemoService", "CarDemoService ready")]
    return out


def healthy(trip, retry_at, extra_seconds=120):
    lines = ["--------- beginning of main"]
    lines += [L(ts(0), "1000", 1500, 1533, "I", "ActivityManager", "System now ready")]
    lines += startup(1, 3001, trip)
    for i in range(10):
        lines.append(L(ts(5 + i * 10), "10050", 3001, 3001, "D", "CarDemoService", "speed=%.1f" % (i * 3.5)))
    lines.append(L(ts(retry_at), "10050", 3001, 3001, "W", "CarDemoService", "Retrying HAL call, attempt 1"))
    lines.append(L(ts(extra_seconds), "1000", 1500, 1533, "I", "ActivityManager", "idle maintenance done"))
    return lines


def processes(names):
    out = ["------ PROCESSES AND THREADS (ps -A -T -Z -O pri,nice,rtprio,sched,pcy,time) ------",
           "LABEL                          USER           PID   TID  PPID     VSZ    RSS WCHAN            ADDR S PRI  NI RTPRIO SCH  PCY     TIME CMD"]
    for pid, name in names:
        out.append("u:r:untrusted_app:s0           u0_a50        %4d  %4d   700  100000  20000 0                   0 S  19   0      -   0   fg 00:00:01 %s" % (pid, pid, name))
    out.append("------ 0.050s was the duration of 'PROCESSES AND THREADS' ------")
    return out


def bugreport(log_lines, event_lines, procs, props):
    out = ["========================================================",
           "== dumpstate: %s 10:05:00" % DAY,
           "========================================================",
           "",
           "Build: demo-userdebug 15 AP1A.000 eng.demo",
           "Build fingerprint: 'demo/car_x86_64/car:15/AP1A/1:userdebug/test-keys'",
           "",
           "------ SYSTEM PROPERTIES (getprop) ------"]
    out += ["[%s]: [%s]" % kv for kv in sorted(props.items())]
    out += ["------ 0.010s was the duration of 'SYSTEM PROPERTIES' ------"]
    out += processes(procs)
    out += ["------ SYSTEM LOG (logcat -v threadtime -v printable -v uid -d *:v) ------"]
    out += log_lines
    out += ["------ 0.300s was the duration of 'SYSTEM LOG' ------",
            "------ EVENT LOG (logcat -b events -v threadtime -v printable -v uid -d *:v) ------"]
    out += event_lines
    out += ["------ 0.100s was the duration of 'EVENT LOG' ------"]
    return out


PROPS = {"ro.build.type": "userdebug", "ro.build.fingerprint": "demo/car_x86_64/car:15/AP1A/1:userdebug/test-keys",
         "persist.logd.size": "1M", "log.tag.TripRecorder": "I"}
PROCS = [(700, "zygote64"), (900, "vendor.demo-vhal"), (1500, "system_server"), (3001, "com.example.cardemo")]


def faulty():
    """Known answers:
    F1 DemoVhal native crash (SIGSEGV)                        -> DemoVhal: Problem
    F2 CarDemoService loses its binder to the HAL             -> correlated to F1
    F3 CarDemoService Java crash in onSpeedChanged             -> CarDemoService: Problem, root cause F1
    F4 restarted CarDemoService misses startup lines           -> startup_missing
    F5 error path "Failed to connect to vehicle HAL"           -> error_path (Problem)
    F6 retry loop: "Retrying HAL call" 30x                     -> rate (Suspicious)
    F7 TripRecorder "Could not save trip" never seen before    -> error_path (Suspicious, W level)
    F8 SELinux denial for the HAL                              -> selinux_denial
    F9 ANR in com.example.player (no pack)                     -> other findings
    F10 liblog dropped 12 lines                                -> coverage drop
    """
    lines = ["--------- beginning of main"]
    lines += startup(1, 3001, 41)
    lines.append(L(ts(10), "10050", 3001, 3020, "W", "TripRecorder", "Could not save trip to /data/user/0/trip.db: No space left on device"))
    lines.append(L(ts(12), "1000", 900, 900, "W", "audit", 'type=1400 audit(0.0:41): avc:  denied  { read } for  pid=900 comm="demo-vhal" name="speed" dev="sysfs" ino=1234 scontext=u:r:hal_vehicle_default:s0 tcontext=u:object_r:sysfs:s0 tclass=file permissive=0'))
    for i in range(30):
        lines.append(L(ts(13 + i * 0.2), "10050", 3001, 3001, "W", "CarDemoService", "Retrying HAL call, attempt %d" % (i + 1)))
    # F1: native crash of the HAL
    lines += ["--------- beginning of crash"]
    lines.append(L(ts(20.0), "1076", 900, 905, "F", "libc", "Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0 in tid 905 (demo-vhal), pid 900 (demo-vhal)"))
    dbg = ["*** *** *** *** *** *** *** *** *** *** *** *** *** *** *** ***",
           "Build fingerprint: 'demo/car_x86_64/car:15/AP1A/1:userdebug/test-keys'",
           "pid: 900, tid: 905, name: demo-vhal  >>> vendor.demo-vhal <<<",
           "signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0000000000000000",
           "Cause: null pointer dereference",
           "backtrace:",
           "      #00 pc 0000000000012a4c  /vendor/bin/hw/android.hardware.automotive.vehicle-demo (DemoVhal::get(int)+44)",
           "      #01 pc 0000000000013f10  /vendor/bin/hw/android.hardware.automotive.vehicle-demo (main+128)"]
    lines += [L(ts(20.2), "0", 960, 960, "F", "DEBUG", d) for d in dbg]
    lines += ["--------- switch to main"]
    lines.append(L(ts(20.4), "0", 1, 1, "I", "init", "Service 'vendor.demo-vhal' (pid 900) received signal 11"))
    # F2: binder death seen by CarDemoService
    lines.append(L(ts(20.5), "10050", 3001, 3010, "W", "CarDemoService", "binderDied: vehicle HAL died"))
    # F3: Java crash
    crash = ["FATAL EXCEPTION: main",
             "Process: com.example.cardemo, PID: 3001",
             "java.lang.IllegalStateException: HAL not available",
             "\tat com.example.cardemo.CarDemoService.onSpeedChanged(CarDemoService.java:29)",
             "\tat android.os.Handler.dispatchMessage(Handler.java:106)"]
    lines += ["--------- switch to crash"]
    lines += [L(ts(21.0), "10050", 3001, 3001, "E", "AndroidRuntime", c) for c in crash]
    lines += ["--------- switch to system"]
    lines.append(L(ts(21.2), "1000", 1500, 1600, "I", "ActivityManager", "Process com.example.cardemo (pid 3001) has died: fg  SVC"))
    lines.append(L(ts(21.3), "1000", 1500, 1600, "W", "ActivityManager", "Scheduling restart of crashed service com.example.cardemo/.CarDemoService in 1000ms for start-requested"))
    # F4/F5: restart without the HAL
    lines += ["--------- switch to main"]
    lines += startup(22.5, 3101, 0, ok=False)
    # F9: unrelated ANR
    lines += ["--------- switch to system"]
    anr = ["ANR in com.example.player (com.example.player/.ui.PlayerActivity)", "PID: 5001",
           "Reason: Input dispatching timed out (Waited 5001ms for MotionEvent)"]
    lines += [L(ts(60), "1000", 1500, 1700, "E", "ActivityManager", a) for a in anr]
    lines.append(L(ts(120), "1000", 1500, 1533, "I", "ActivityManager", "idle maintenance done"))
    events = ["--------- beginning of events",
              L(ts(15), "10050", 3001, 3001, "I", "liblog", "12"),
              L(ts(22.5), "1000", 1500, 1533, "I", "am_proc_start", "[0,3101,10050,com.example.cardemo,service,{com.example.cardemo/com.example.cardemo.CarDemoService}]")]
    return bugreport(lines, events, PROCS, PROPS)


def write(name, lines):
    with open(os.path.join(HERE, name), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    write("healthy1.txt", healthy(trip=17, retry_at=60))
    write("healthy2.txt", healthy(trip=18, retry_at=90))
    write("healthy_bugreport.txt", bugreport(healthy(trip=19, retry_at=70), ["--------- beginning of events"], PROCS, PROPS))
    write("faulty_bugreport.txt", faulty())
    print("fixtures written to", HERE)
