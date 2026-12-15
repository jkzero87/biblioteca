#!/usr/bin/env python3
"""Tests for the startup arbol_update in src/library_server.py.

The server refreshes at startup and then runs src/arbol_update.py in a
background daemon thread (subprocess with .venv's python). These tests
build a shadow tree like test_server_stdio.py does - copies of
data/library.db, data/char_ratio.json and the server modules under
<tmp>/src - plus a FAKE arbol_update.py, and spawn <tmp>/src/
library_server.py over stdio. The real data/ is only read (to make the
copies), never written.

Cases:
  (a) a slow update (mock: the fake sleeps) never blocks startup: the
      initialize/tools/call replies come back while the update runs;
  (b) the lock file prevents two concurrent runs: acquire_update_lock
      returns None while a live pid holds it (and reclaims a dead pid's
      lock), and a second server start logs "skipped" instead of queueing;
  (c) Basalt down (mock: the fake exits 1 with a connection-refused
      traceback) -> one "failed" log line, the server still serves tool
      calls and exits cleanly;
  (d) the cap: when the fake reports more pending cards than the limit,
      one WARNING line recommends a full rebuild and names the pending
      count; the lock is released after the run.

Run: python3 src/test_arbol_startup.py  (stdlib only; also works with
.venv/bin/python).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

FAKE_SLEEP = """#!/usr/bin/env python3
\"\"\"Fake arbol_update: marker file, long sleep, then a no-op stats line.\"\"\"
import json
import os
import time

marker = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "..", "update_started.marker")
with open(marker, "w") as f:
    f.write("started")
time.sleep(10)
print(json.dumps({"new_cards": 0, "linked": 0, "pending": 0,
                  "needs_review": [], "integrity_problems": []}))
"""

FAKE_FAIL = """#!/usr/bin/env python3
\"\"\"Fake arbol_update: Basalt is down - traceback on stderr, rc 1.\"\"\"
import sys

sys.stderr.write("Traceback (most recent call last):\\n")
sys.stderr.write("  ...\\n")
sys.stderr.write("urllib.error.URLError: <urlopen error "
                 "[Errno 111] Connection refused>\\n")
sys.exit(1)
"""

FAKE_CAP = """#!/usr/bin/env python3
\"\"\"Fake arbol_update: processed the 20-card cap, 35 still pending.\"\"\"
import json

print(json.dumps({"new_cards": 20, "linked": 20, "pending": 35,
                  "needs_review": [], "integrity_problems": []}))
"""


def build_shadow(tmp, fake_update):
    """Shadow tree under tmp (layout of test_server_stdio.py) plus a fake
    arbol_update.py; returns the shadow db path."""
    os.makedirs(os.path.join(tmp, "data"))
    os.makedirs(os.path.join(tmp, "src"))
    for name in ("library.db", "char_ratio.json"):
        shutil.copyfile(os.path.join(ROOT, "data", name),
                        os.path.join(tmp, "data", name))
    for name in ("library_server", "search", "extract", "extract_cc", "refresh",
                 "build_index"):
        shutil.copyfile(os.path.join(ROOT, "src", name + ".py"),
                        os.path.join(tmp, "src", name + ".py"))
    with open(os.path.join(tmp, "src", "arbol_update.py"), "w") as f:
        f.write(fake_update)
    return os.path.join(tmp, "data", "library.db")


def spawn(tmp):
    env = dict(os.environ)
    env.pop("BIBLIOTECA_READONLY", None)
    # 2026-12-10: the startup tree update is opt-in; these tests exercise
    # the update path, so they opt in explicitly.
    env["BIBLIOTECA_ARBOL_AUTOUPDATE"] = "1"
    return subprocess.Popen(
        [sys.executable, os.path.join(tmp, "src", "library_server.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env)


def call(proc, method, mid, params=None):
    msg = {"jsonrpc": "2.0", "method": method, "id": mid}
    if params is not None:
        msg["params"] = params
    t0 = time.monotonic()
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    return json.loads(line), (time.monotonic() - t0) * 1000


def initialize(proc):
    msg, _ = call(proc, "initialize", 1, {
        "protocolVersion": "2025-11-25", "capabilities": {},
        "clientInfo": {"name": "test_arbol_startup", "version": "0.1.0"}})
    assert msg.get("result", {}).get("protocolVersion") == "2025-11-25", msg


def wait_for(path, timeout):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if os.path.exists(path):
            return True
        time.sleep(0.1)
    return False


def stderr_watch(proc, needles, timeout=25):
    """Read the server's stderr in a thread until any line matches one of
    the needles (or the timeout). Returns (lines, matched, thread). The
    server must stay alive until the background update finishes its log
    line: the update thread is a daemon and dies when the process exits."""
    lines = []
    found = threading.Event()

    def run():
        for line in proc.stderr:
            lines.append(line)
            if any(n in line for n in needles):
                found.set()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return lines, found.wait(timeout), t


def _kill(proc):
    """Best-effort teardown: close stdin, then kill if still alive."""
    if proc.poll() is None:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=10)


def shutdown(proc, watch=None):
    """Close stdin, wait for the clean exit, join the stderr watcher."""
    try:
        proc.stdin.close()
    except OSError:
        pass
    rc = proc.wait(timeout=20)
    if watch is not None:
        watch[2].join(timeout=5)
    return rc


class TestLock(unittest.TestCase):
    """(b, unit) the lock file allows only one update at a time."""

    def test_second_acquire_skips_and_dead_lock_is_reclaimed(self):
        import library_server as ls
        tmp = tempfile.mkdtemp(prefix="arbol-lock-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        lock = os.path.join(tmp, "arbol_update.lock")
        self.assertTrue(ls.acquire_update_lock(lock))
        with open(lock) as f:
            self.assertEqual(int(f.read()), os.getpid())
        # a second acquire while our live process holds it: skip, not queue
        self.assertIsNone(ls.acquire_update_lock(lock))
        # a lock left by a dead pid is reclaimed
        dead = subprocess.Popen(["true"])
        dead.wait()
        with open(lock, "w") as f:
            f.write(str(dead.pid))
        self.assertTrue(ls.acquire_update_lock(lock))
        ls.release_update_lock(lock)
        self.assertFalse(os.path.exists(lock))
        self.assertTrue(ls.acquire_update_lock(lock))
        ls.release_update_lock(lock)


class TestStartupUpdate(unittest.TestCase):
    """(a), (c), (d): end-to-end over stdio on shadow trees."""

    def _shadow(self, fake):
        tmp = tempfile.mkdtemp(prefix="arbol-startup-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        build_shadow(tmp, fake)
        return tmp

    def test_slow_update_does_not_block_startup(self):
        """(a) the update takes 10 s (mock); initialize and a tools/call
        still answer immediately."""
        tmp = self._shadow(FAKE_SLEEP)
        proc = spawn(tmp)
        try:
            initialize(proc)
            msg, ms = call(proc, "tools/call", 2,
                           {"name": "library_browse", "arguments": {}})
            res = msg.get("result", {})
            self.assertFalse(res.get("isError"), msg)
            self.assertLess(ms, 4000,
                            "tools/call took %.0f ms while the mock update "
                            "runs" % ms)
            # the update really started in the background
            marker = os.path.join(tmp, "update_started.marker")
            self.assertTrue(wait_for(marker, 20),
                            "the update subprocess never started")
        finally:
            _kill(proc)

    def test_basalt_down_server_still_serves(self):
        """(c) the update subprocess fails like a down Basalt: one log
        line, tool calls keep working, clean exit."""
        tmp = self._shadow(FAKE_FAIL)
        proc = spawn(tmp)
        try:
            initialize(proc)
            msg, ms = call(proc, "tools/call", 2,
                           {"name": "library_browse", "arguments": {}})
            res = msg.get("result", {})
            self.assertFalse(res.get("isError"), msg)
            self.assertLess(ms, 4000)
            watch = stderr_watch(proc, ["arbol_update: failed"])
            self.assertTrue(watch[1], "no 'arbol_update: failed' line:\n"
                            + "".join(watch[0]))
            rc = shutdown(proc, watch)
        finally:
            _kill(proc)
        self.assertEqual(rc, 0)
        failed = [l for l in watch[0] if "arbol_update: failed" in l]
        self.assertEqual(len(failed), 1, watch[0])
        self.assertIn("Connection refused", failed[0])
        self.assertTrue(any("arbol_update: start" in l for l in watch[0]),
                        watch[0])
        # the lock is released after the failed run
        lock = os.path.join(tmp, "data", "arbol_update.lock")
        t0 = time.monotonic()
        while os.path.exists(lock) and time.monotonic() - t0 < 5:
            time.sleep(0.1)
        self.assertFalse(os.path.exists(lock), "lock not released")

    def test_cap_warning_when_more_pending(self):
        """(d) pending > limit: one WARNING line recommending a full
        rebuild, naming the pending count."""
        tmp = self._shadow(FAKE_CAP)
        proc = spawn(tmp)
        try:
            initialize(proc)
            call(proc, "tools/list", 2)
            watch = stderr_watch(proc, ["arbol_update: WARNING"])
            self.assertTrue(watch[1], "no WARNING line:\n"
                            + "".join(watch[0]))
            rc = shutdown(proc, watch)
        finally:
            _kill(proc)
        self.assertEqual(rc, 0)
        warns = [l for l in watch[0] if "arbol_update: WARNING" in l]
        self.assertEqual(len(warns), 1, watch[0])
        self.assertIn("35 cards pending", warns[0])
        self.assertIn("full rebuild recommended", warns[0])
        done = [l for l in watch[0] if "arbol_update: done: 20 cards" in l]
        self.assertEqual(len(done), 1, watch[0])


class TestNonReadonlyShadowStillBoots(unittest.TestCase):
    """The existing shadow trees (test_server_stdio.py) have no
    arbol_update.py: the worker must log and skip, never crash the
    server, and read-only mode must not start it at all."""

    def test_missing_script_skips_and_readonly_skips(self):
        tmp = tempfile.mkdtemp(prefix="arbol-noscript-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        os.makedirs(os.path.join(tmp, "data"))
        os.makedirs(os.path.join(tmp, "src"))
        for name in ("library.db", "char_ratio.json"):
            shutil.copyfile(os.path.join(ROOT, "data", name),
                            os.path.join(tmp, "data", name))
        for name in ("library_server", "search", "extract", "extract_cc", "refresh",
                     "build_index"):
            shutil.copyfile(os.path.join(ROOT, "src", name + ".py"),
                            os.path.join(tmp, "src", name + ".py"))
        # read-only: no update thread, no lock file
        env = dict(os.environ)
        env["BIBLIOTECA_READONLY"] = "1"
        proc = subprocess.Popen(
            [sys.executable, os.path.join(tmp, "src", "library_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env)
        # The request goes through communicate(input=...): it writes it,
        # closes stdin (the server exits on EOF) and reaps the process,
        # returning stdout/stderr. A manual stdin.close() before
        # communicate() raises ValueError on Python 3.12 (flush of a
        # closed file), so the close is communicate's job.
        msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-11-25",
                          "capabilities": {},
                          "clientInfo": {"name": "t", "version": "0"}}}
        stdout, stderr = proc.communicate(json.dumps(msg) + "\n", timeout=20)
        self.assertIn("result", json.loads(stdout.splitlines()[0]))
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertNotIn("arbol_update", stderr)
        self.assertFalse(os.path.exists(
            os.path.join(tmp, "data", "arbol_update.lock")))
        # non-read-only without the script: one skip line, clean exit
        env.pop("BIBLIOTECA_READONLY", None)
        proc = spawn(tmp)
        try:
            initialize(proc)
            call(proc, "tools/list", 2)
            watch = stderr_watch(proc, ["arbol_update:"])
            self.assertTrue(watch[1], "no arbol_update line:\n"
                            + "".join(watch[0]))
            rc = shutdown(proc, watch)
        finally:
            _kill(proc)
        self.assertEqual(rc, 0)
        self.assertTrue(any("arbol_update:" in l and "skipping" in l
                            for l in watch[0]), watch[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)