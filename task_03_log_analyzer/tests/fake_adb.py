"""A stand-in for adb, driven by a scenario file, so live capture can be tested without a device.

    python fake_adb.py SCENARIO.json [adb arguments...]

The scenario (JSON) gives the boot id, getprop values, what `logcat -d` returns, one list of
log lines per `logcat` connection, the process lists returned one after another, and the
/data/anr files (or that reading them is denied). Every call is appended to SCENARIO.calls,
so a test can check what was run and in which order.
"""
import json
import os
import sys
import time


def main() -> int:
    scen_path, args = sys.argv[1], sys.argv[2:]
    with open(scen_path, encoding="utf-8") as f:
        sc = json.load(f)
    calls_path = scen_path + ".calls"
    prior = []
    if os.path.exists(calls_path):
        with open(calls_path, encoding="utf-8") as f:
            prior = [line.rstrip("\n") for line in f]
    cmd = " ".join(args)
    with open(calls_path, "a", encoding="utf-8") as f:
        f.write(cmd + "\n")
    out = sys.stdout

    if args[:1] == ["wait-for-device"]:
        return 0
    if args == ["shell", "cat", "/proc/sys/kernel/random/boot_id"]:
        out.write(sc["boot_id"] + "\n")
        return 0
    if args == ["shell", "getprop"]:
        out.write("".join("[%s]: [%s]\n" % kv for kv in sc.get("props", {}).items()))
        return 0
    if args[:1] == ["shell"] and len(args) == 2 and "ps -A" in args[1]:
        k = sum(1 for p in prior if p.startswith("shell ") and "ps -A" in p)
        snap = sc["ps"][min(k, len(sc["ps"]) - 1)]
        out.write("%s\n%d\n" % (sc["boot_id"], snap["epoch"]))
        out.write("USER           PID  PPID     VSZ    RSS WCHAN            ADDR S NAME\n")
        for pid, name in snap["procs"]:
            out.write("root          %4d     1  100000   2000 0                   0 S %s\n" % (pid, name))
        return 0
    if args == ["shell", "ps", "-A"]:
        snap = sc["ps"][0]
        out.write("USER           PID  PPID     VSZ    RSS WCHAN            ADDR S NAME\n")
        for pid, name in snap["procs"]:
            out.write("root          %4d     1  100000   2000 0                   0 S %s\n" % (pid, name))
        return 0
    if args == ["shell", "date", "+%s"]:
        out.write("%d\n" % sc["ps"][0]["epoch"])
        return 0
    if args[:2] == ["shell", "ls"] and "/data/anr" in args:
        if sc.get("anr_denied"):
            sys.stderr.write("ls: /data/anr: Permission denied\n")
            return 1
        out.write("\n".join(sorted(sc.get("anr", {}), reverse=True)) + "\n")
        return 0
    if args[:2] == ["shell", "cat"] and args[2].startswith("/data/anr/"):
        out.write(sc["anr"][args[2].rsplit("/", 1)[1]])
        return 0
    if args[:1] == ["logcat"]:
        if "-g" in args:
            out.write("main: ring buffer is 256 KiB (100 KiB consumed), max entry is 5120 B, max payload is 4068 B\n")
            return 0
        if "-G" in args:
            return 0
        if "-c" in args:
            if sc.get("clear_fails"):
                sys.stderr.write("failed to clear the 'all' log\n")
                return 1
            return 0
        if "-L" in args:
            return 1
        if "-d" in args:
            if sc.get("dump_fails"):
                sys.stderr.write("logcat read failure\n")
                return 1
            out.write("\n".join(sc.get("dump", [])) + "\n")
            return 0
        # a streaming connection
        k = sum(1 for p in prior if p.startswith("logcat -b all -v") and "-d" not in p.split() and "-L" not in p.split())
        conns = sc.get("connections", [])
        if k >= len(conns):
            time.sleep(0.3)
            return 0
        for line in conns[k]:
            out.write(line + "\n")
            out.flush()
            time.sleep(sc.get("line_delay", 0.0))
        time.sleep(sc.get("hold", 0.0))
        return 0
    sys.stderr.write("fake adb: unknown command %s\n" % cmd)
    return 1


if __name__ == "__main__":
    sys.exit(main())
