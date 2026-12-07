"""Live capture over adb with a supervisor, built for long runs.

Reading
- Streams `logcat -b all` continuously instead of dumping afterwards, so wraps matter less.
- The reader only writes raw bytes to disk. Everything slow (indexing, gzip, retention) runs
  on a separate worker thread, so the reader never falls behind and logd never cuts it off.
- Raw lines are rotated into segments of `segment_mb`; each closed segment is indexed once
  (see logstore.py) and gzipped. With `max_gb`, the oldest raw segments are deleted past the
  budget; their indexes and extracts stay.
- `adb logcat` does not reconnect by itself: when the stream ends the supervisor waits for the
  device and resumes with `-T <epoch of last line>`. The overlap is removed when reading.
- A new boot id means a reboot: the previous boot's `logcat -L` (pstore) is collected, buffer
  sizes are applied again (`-G` does not survive a reboot) and the gap is recorded.

Changing the device (only when asked)
- `buffer_size` raises the buffers with `logcat -G`; the old sizes are restored at the end.
- `clear` empties the buffers once, before the capture starts, so a test run starts clean.
  What they held is saved first to pre_clear.txt; if that save fails nothing is cleared.
  It never clears after a reconnect or a reboot: that would destroy lines not yet read.

Watching
- Every `ps_interval` seconds: boot id, device time and `ps -A`, appended to ps.jsonl, so a
  service that stops or restarts without logging it is still found.
- After an "ANR in" line, the newest /data/anr dumps are pulled when the build allows it
  (userdebug/eng, or root); otherwise the report says to take a bug report.
"""
from __future__ import annotations

import collections
import json
import os
import queue
import re
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional, Sequence, Union

from ..core.model import Coverage, Gap
from ..parser.formats import RE_THREADTIME, to_epoch
from .bugreport import apply_props, decode, parse_ps
from .logstore import Focus, apply_retention, gzip_file, ingest_segment, open_text, raw_lines
from .session import Session, TextSource

LOGCAT_FORMAT = ["-v", "threadtime", "-v", "uid", "-v", "usec", "-v", "year", "-v", "UTC"]
RE_PROP = re.compile(r"^\[([^\]]+)\]: \[(.*)\]$")
RE_SIZE = re.compile(r"^(\w+): ring buffer is ([\d.]+\s*\w+)")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console flash from the windowed app
CLEARABLE = ("main", "system", "crash", "events", "radio", "kernel")
PS_COMMAND = "cat /proc/sys/kernel/random/boot_id; date +%s; ps -A"


class AdbError(RuntimeError):
    pass


class AdbCapture:
    def __init__(self, out_dir: str, serial: Optional[str] = None, adb: Union[str, Sequence[str]] = "adb",
                 buffer_size: Optional[str] = None, log: Callable[[str], None] = print, *,
                 clear: bool = False, ps_interval: float = 60.0, segment_mb: float = 64,
                 max_gb: Optional[float] = None, focus: Optional[Focus] = None, pull_anr: bool = True):
        self.out_dir = out_dir
        self.serial = serial
        self.adb = [adb] if isinstance(adb, str) else list(adb)
        self.buffer_size = buffer_size
        self.log = log
        self.clear = clear
        self.ps_interval = ps_interval
        self.segment_bytes = int(segment_mb * 1024 * 1024)
        self.max_bytes = int(max_gb * 1024 ** 3) if max_gb else None
        self.focus = focus
        self.pull_anr = pull_anr
        self.anr_delay = 8.0  # seconds after an "ANR in" line before reading /data/anr (the dump takes time)
        self.session = Session(coverage=Coverage(mode="live"))
        self.session.meta.update({"store": True, "segment_mb": segment_mb, "ps_interval": ps_interval})
        if focus:
            self.session.meta["capture_focus"] = focus.to_dict()
        self.original_sizes: Dict[str, str] = {}
        self._proc: Optional[subprocess.Popen] = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._queue: "queue.Queue[Optional[TextSource]]" = queue.Queue()
        self._seg = 0
        self._cleared = False
        self._anr_at: Optional[float] = None
        self._pulled = set()
        self._said = set()
        os.makedirs(out_dir, exist_ok=True)

    # --- adb helpers -------------------------------------------------------------------

    def _cmd(self, *args: str) -> List[str]:
        return self.adb + (["-s", self.serial] if self.serial else []) + list(args)

    def _run(self, *args: str, timeout: float = 60) -> str:
        try:
            p = subprocess.run(self._cmd(*args), capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
        except FileNotFoundError:
            raise AdbError("adb not found; install platform-tools or pass --adb")
        except subprocess.TimeoutExpired:
            raise AdbError("adb %s timed out" % " ".join(args))
        if p.returncode != 0:
            raise AdbError("adb %s: %s" % (" ".join(args), decode(p.stderr).strip() or decode(p.stdout).strip()[:200] or p.returncode))
        return decode(p.stdout)

    def _note_once(self, key: str, text: str) -> None:
        if key not in self._said:
            self._said.add(key)
            with self._lock:
                self.session.coverage.notes.append(text)
            self.log(text)

    def _save(self) -> None:
        with self._lock:
            self.session.save_meta(self.out_dir)

    def boot_id(self) -> str:
        return self._run("shell", "cat", "/proc/sys/kernel/random/boot_id").strip()

    def buffer_sizes(self) -> Dict[str, str]:
        out = {}
        for line in self._run("logcat", "-b", "all", "-g").splitlines():
            m = RE_SIZE.match(line.strip())
            if m:
                out[m.group(1)] = m.group(2).replace(" ", "")
        return out

    def snapshot(self) -> None:
        s, cov = self.session, self.session.coverage
        for line in self._run("shell", "getprop").splitlines():
            m = RE_PROP.match(line.strip())
            if m:
                s.props[m.group(1)] = m.group(2)
        apply_props(s)
        try:
            cov.buffer_sizes.update(self.buffer_sizes())
        except AdbError as e:
            cov.notes.append("could not read buffer sizes: %s" % e)
        snap = self.take_ps()
        if snap is None:
            try:
                s.processes.update(parse_ps(self._run("shell", "ps", "-A").splitlines()))
            except AdbError as e:
                cov.notes.append("could not list processes: %s" % e)
        elif not s.processes:
            s.processes.update(snap["procs"])

    def take_ps(self) -> Optional[Dict]:
        """Boot id, device time and the process list in one adb call; appended to ps.jsonl."""
        try:
            out = self._run("shell", PS_COMMAND, timeout=30).splitlines()
        except AdbError as e:
            self._note_once("ps", "a process list could not be taken: %s" % e)
            return None
        if len(out) < 3:
            return None
        bid = out[0].strip()
        try:
            epoch = float(out[1].strip())
        except ValueError:
            return None
        procs = parse_ps(out[2:])
        if not procs:
            return None
        snap = {"epoch": epoch, "boot_id": bid, "procs": procs}
        with self._lock:
            ids = self.session.coverage.boot_ids
            if bid in ids:
                snap["boot"] = ids.index(bid)
            with open(os.path.join(self.out_dir, "ps.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({**snap, "procs": {str(k): v for k, v in procs.items()}}) + "\n")
            if "boot" in snap:
                self.session.ps_timeline.append(snap)
        return snap

    def clear_buffers(self) -> bool:
        """Save what the buffers hold, then clear them. Nothing is cleared if the save fails."""
        path = os.path.join(self.out_dir, "pre_clear.txt")
        try:
            text = self._run("logcat", "-b", "all", "-d", *LOGCAT_FORMAT, timeout=300)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except (AdbError, OSError) as e:
            self._note_once("clear", "buffers NOT cleared: saving them first failed (%s)" % e)
            return False
        failed = []
        try:
            self._run("logcat", "-b", "all", "-c")
        except AdbError:
            for b in CLEARABLE:
                try:
                    self._run("logcat", "-b", b, "-c")
                except AdbError:
                    failed.append(b)
        try:
            dev = float(self._run("shell", "date", "+%s").strip())
        except (AdbError, ValueError):
            dev = None
        self.session.meta["cleared"] = {"device_epoch": dev, "host_time": time.time(), "saved_to": "pre_clear.txt",
                                        "failed": failed}
        self.session.coverage.notes.append(
            "buffers cleared before the capture%s; what they held is saved in pre_clear.txt and not analysed" % (
                " (could not clear: %s)" % ", ".join(failed) if failed else ""))
        self.log("buffers cleared (previous contents saved to pre_clear.txt)")
        return True

    def raise_buffers(self) -> None:
        if not self.buffer_size:
            return
        if not self.original_sizes:
            self.original_sizes = dict(self.session.coverage.buffer_sizes)
        try:
            self._run("logcat", "-b", "all", "-G", self.buffer_size)
            self.session.coverage.notes.append("buffers raised to %s with logcat -G" % self.buffer_size)
            self.session.coverage.buffer_sizes.update(self.buffer_sizes())
        except AdbError as e:
            self.session.coverage.notes.append("logcat -G %s refused: %s" % (self.buffer_size, e))

    def restore_buffers(self) -> None:
        for buf, size in self.original_sizes.items():
            try:
                self._run("logcat", "-b", buf, "-G", size.replace("iB", "").replace("B", ""))
            except AdbError as e:
                self.log("could not restore %s buffer size: %s" % (buf, e))

    def collect_last_boot(self, boot: int) -> None:
        """`logcat -L` reads the previous boot's logs kept in pstore, where the build has it."""
        try:
            text = self._run("logcat", "-L", "-b", "all", "-d", *LOGCAT_FORMAT, timeout=120)
        except AdbError as e:
            self.session.coverage.notes.append("logcat -L not available after reboot: %s" % e)
            return
        if text.strip():
            path = os.path.join(self.out_dir, "last_boot_%d.txt" % boot)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            with self._lock:
                self.session.sources.append(TextSource(name=os.path.basename(path), path=path, buffer="last", boot=boot))

    def pull_anr_dumps(self) -> int:
        """Copy the newest /data/anr/anr_* files. User builds refuse; that is said once."""
        try:
            listing = self._run("shell", "ls", "-t", "/data/anr", timeout=30)
        except AdbError as e:
            self._note_once("anr", "ANR thread dumps could not be read from /data/anr (%s); take a bug report "
                                   "(adb bugreport) to get them" % str(e)[:120])
            return 0
        if "Permission denied" in listing:
            self._note_once("anr", "ANR thread dumps in /data/anr are not readable on this build; take a bug "
                                   "report (adb bugreport) to get them")
            return 0
        got = 0
        os.makedirs(os.path.join(self.out_dir, "anr"), exist_ok=True)
        for name in [n.strip() for n in listing.split() if n.strip().startswith("anr_")][:3]:
            if name in self._pulled:
                continue
            try:
                text = self._run("shell", "cat", "/data/anr/" + name, timeout=60)
            except AdbError as e:
                self._note_once("anr", "could not read /data/anr/%s: %s" % (name, str(e)[:120]))
                continue
            if "----- pid " not in text:
                continue
            with open(os.path.join(self.out_dir, "anr", name), "w", encoding="utf-8") as f:
                f.write(text)
            self._pulled.add(name)
            got += 1
            self.log("pulled ANR dump %s" % name)
        return got

    # --- threads ---------------------------------------------------------------------------

    def _poller(self) -> None:
        last_ps = time.time()
        tick = min(1.0, self.ps_interval or 1.0, self.anr_delay)
        while not self._stop.wait(tick):
            now = time.time()
            if self.ps_interval and now - last_ps >= self.ps_interval:
                last_ps = now
                self.take_ps()
            if self.pull_anr and self._anr_at is not None and now - self._anr_at >= self.anr_delay:
                self._anr_at = None  # the dump takes a few seconds to be written
                self.pull_anr_dumps()

    def _worker(self) -> None:
        pid_map: Dict[int, str] = {}
        prev_boot, buffer = None, "main"
        while True:
            src = self._queue.get()
            if src is None:
                return
            try:
                same = prev_boot == src.boot
                with self._lock:
                    timeline = list(self.session.ps_timeline)
                idx = ingest_segment(self.out_dir, src.name, raw_lines(src.path, src.resume_after), src.boot,
                                     focus=self.focus, pid_map=pid_map if same else {},
                                     start_buffer=buffer if same else "main", ps_timeline=timeline)
                pid_map = {int(k): v for k, v in idx["pid_map_end"].items()}
                prev_boot, buffer = src.boot, idx["buffer_end"]
                gz = gzip_file(src.path)
                with self._lock:
                    src.path = gz
                if self.max_bytes:
                    with self._lock:
                        apply_retention(self.out_dir, self.session, self.max_bytes, log=self.log)
                self._save()
            except Exception as e:  # the raw segment stays as it is; analysis indexes it later
                self.log("indexing %s failed: %s" % (src.name, e))

    # --- supervisor ----------------------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()
        p = self._proc
        if p and p.poll() is None:
            p.terminate()

    def run(self, duration: Optional[float] = None) -> Session:
        cov = self.session.coverage
        deadline = time.time() + duration if duration else None
        if deadline:
            timer = threading.Timer(duration, self.stop)
            timer.daemon = True
            timer.start()
        worker = threading.Thread(target=self._worker, name="lca-index", daemon=True)
        worker.start()
        poller = threading.Thread(target=self._poller, name="lca-ps", daemon=True)
        poller.start()
        boot, boot_id = 0, None
        last_line: Optional[str] = None
        last_epoch: Optional[float] = None
        try:
            while not self._stop.is_set():
                try:
                    self._run("wait-for-device", timeout=max(5, (deadline - time.time()) if deadline else 3600))
                    new_id = self.boot_id()
                except AdbError as e:
                    if self._stop.is_set():
                        break
                    self.log("waiting for device: %s" % e)
                    time.sleep(2)
                    continue
                if new_id != boot_id:
                    if boot_id is not None:
                        cov.gaps.append(Gap(last_epoch, None, "reboot", boot))
                        self.collect_last_boot(boot)
                        boot += 1
                        last_line = last_epoch = None
                    boot_id = new_id
                    with self._lock:
                        cov.boot_ids.append(new_id)
                    self.snapshot()
                    if self.clear and not self._cleared:
                        self._cleared = True  # once, at the very start; never after a reconnect or reboot
                        self.clear_buffers()
                    self.raise_buffers()
                args = ["logcat", "-b", "all"] + LOGCAT_FORMAT
                if last_epoch is not None:
                    sec = int(last_epoch)
                    args += ["-T", "%d.%09d" % (sec, int(round((last_epoch - sec) * 1e9)))]
                tail = self._stream(args, boot, last_line)
                for raw in reversed(tail):
                    m = RE_THREADTIME.match(raw)
                    if m:
                        last_line = raw
                        last_epoch = to_epoch(m.group("year"), m.group("md"), m.group("time"), m.group("zone"), time.gmtime().tm_year)
                        break
                self.session.meta["segments"] = self._seg
                self._save()
                if not self._stop.is_set():
                    self.log("logcat stream ended; reconnecting")
        finally:
            self._stop.set()
            poller.join(timeout=60)
            self._queue.put(None)
            worker.join()
            self.restore_buffers()
            self.finalize()
        return self.session

    def _new_segment(self, boot: int, resume_after: Optional[str]) -> TextSource:
        name = "seg_%04d.txt" % self._seg
        self._seg += 1
        src = TextSource(name=name, path=os.path.join(self.out_dir, name), buffer="main", boot=boot,
                         resume_after=resume_after)
        with self._lock:
            self.session.sources.append(src)
        self.log("capturing to %s" % src.path)
        return src

    def _close_segment(self, src: TextSource, size: int) -> None:
        if size == 0:
            with self._lock:
                self.session.sources.remove(src)
            os.remove(src.path)
            return
        self._queue.put(src)

    def _stream(self, args: List[str], boot: int, resume_after: Optional[str]) -> List[str]:
        """Read one adb logcat connection, rotating segments by size. Only writes bytes."""
        tail = collections.deque(maxlen=50)
        src = self._new_segment(boot, resume_after)
        out = open(src.path, "wb")
        size = 0
        try:
            self._proc = subprocess.Popen(self._cmd(*args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                          creationflags=NO_WINDOW)
            for raw in self._proc.stdout:
                out.write(raw)
                size += len(raw)
                tail.append(raw)
                if b" ANR in " in raw:
                    self._anr_at = time.time()
                if size >= self.segment_bytes:
                    out.close()
                    self._close_segment(src, size)
                    src = self._new_segment(boot, None)
                    out = open(src.path, "wb")
                    size = 0
            self._proc.wait()
        finally:
            if self._proc is not None and self._proc.stdout is not None:
                self._proc.stdout.close()
            out.close()
            self._close_segment(src, size)
        return [decode(r).rstrip("\r\n") for r in tail]

    def finalize(self) -> None:
        """Record a gap wherever a resumed connection did not overlap the previous one."""
        segs = [s for s in self.session.sources if s.buffer != "last"]
        for prev, cur in zip(segs, segs[1:]):
            if prev.boot != cur.boot or not cur.resume_after:
                continue
            m_last = RE_THREADTIME.match(cur.resume_after)
            first = _first_event_line(cur.path)
            if not (m_last and first):
                continue
            m_first = RE_THREADTIME.match(first)
            k_last = (m_last.group("year") or "", m_last.group("md"), m_last.group("time"))
            k_first = (m_first.group("year") or "", m_first.group("md"), m_first.group("time"))
            if k_first > k_last:
                y = time.gmtime().tm_year
                self.session.coverage.gaps.append(Gap(
                    to_epoch(m_last.group("year"), m_last.group("md"), m_last.group("time"), None, y),
                    to_epoch(m_first.group("year"), m_first.group("md"), m_first.group("time"), None, y),
                    "reconnect without overlap: lines may have wrapped away", cur.boot))
        self._save()


def _first_event_line(path: str) -> Optional[str]:
    if not path or not os.path.exists(path):
        return None
    with open_text(path) as f:
        for raw in f:
            s = decode(raw).rstrip("\r\n")
            if RE_THREADTIME.match(s):
                return s
    return None
