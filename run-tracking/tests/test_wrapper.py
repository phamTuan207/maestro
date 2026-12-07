"""Slice 3 tests: wrapper, shim, resolver, breaker.

Real subprocesses, real signals, real /proc reads throughout
(test honesty rule). Citations are the design's A10 entries or
named component tests of [needs C2] entries.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_tracking import resolver  # noqa: E402
from run_tracking.ledger import Conflict, Ledger  # noqa: E402
from run_tracking.registry import RunRegistry  # noqa: E402
from run_tracking.wrapper import SHIM_PATH, Supervisor, verify_release  # noqa: E402

PKG = Path(__file__).resolve().parents[1]


def git_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "seed.txt").write_text("seed\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "seed"], cwd=path, check=True)


class WrapperTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.workdir = self.dir / "work"
        git_repo(self.workdir)
        self.registry = RunRegistry(self.dir / "runs")
        self.ledger = Ledger(self.dir / "ledger.sqlite")
        self.supervisor = Supervisor(self.registry, self.ledger)
        self.staging = self.dir / "stage" / "result.txt"
        self.staging.parent.mkdir(parents=True)
        self.promised = self.dir / "out" / "result.txt"
        self.promised.parent.mkdir(parents=True)
        self.products = [{"path": str(self.promised), "staging": str(self.staging)}]

    def tearDown(self):
        self.ledger.close()
        self._tmp.cleanup()

    def write_cmd(self, text="hello", code=0):
        return [
            sys.executable, "-c",
            f"import sys; open(sys.argv[1], 'w').write({text!r});"
            f" sys.exit({code})",
            str(self.staging),
        ]

    def test_full_cycle_success(self):
        self.supervisor.register_run("r1", self.write_cmd(), str(self.workdir),
                                     self.products, "momo", actor="momo")
        handle = self.supervisor.start("r1", actor="momo")
        terminal = handle.wait()
        self.assertEqual(terminal["outcome"], "published")
        self.assertEqual(terminal["exit_code"], 0)
        self.assertEqual(self.promised.read_text(), "hello")
        self.assertEqual(terminal["products"][0]["status"], "ok")
        record = self.ledger.publish_record_for(str(self.promised))
        self.assertEqual(record["state"], "published")
        status, _ = self.registry.read_terminal("r1")
        self.assertEqual(status, "ok")

    def test_child_failure(self):
        self.supervisor.register_run("r1", self.write_cmd(code=3),
                                     str(self.workdir), [], "momo", actor="momo")
        terminal = self.supervisor.start("r1", actor="momo").wait()
        self.assertEqual(terminal["exit_code"], 3)
        self.assertEqual(terminal["outcome"], "failed")

    def test_missing_product_is_output_error(self):
        cmd = [sys.executable, "-c", "import sys; sys.exit(0)"]
        self.supervisor.register_run("r1", cmd, str(self.workdir),
                                     self.products, "momo", actor="momo")
        terminal = self.supervisor.start("r1", actor="momo").wait()
        self.assertEqual(terminal["products"][0]["status"], "missing")
        self.assertEqual(terminal["outcome"], "publish_failed")

    def test_digest_mismatch_aborts_before_exec(self):
        heads = iter([("aaa", "d1"), ("bbb", "d1")])
        supervisor = Supervisor(self.registry, self.ledger,
                                head_provider=lambda wd: next(heads))
        marker = self.workdir / "exec-marker"
        cmd = [sys.executable, "-c",
               f"open({str(marker)!r}, 'w').write('ran')"]
        supervisor.register_run("r1", cmd, str(self.workdir), [], "momo",
                                actor="momo")
        handle = supervisor.start("r1", actor="momo")
        terminal = handle.wait()
        self.assertEqual(terminal["outcome"], "start_aborted")
        self.assertFalse(marker.exists())  # the child never exec'd

    def test_spawn_claim_refuses_other_nonce(self):
        self.supervisor.register_run("r1", self.write_cmd(), str(self.workdir),
                                     self.products, "momo", actor="momo")
        claim = self.registry.run_dir("r1") / "spawn-claim.json"
        claim.write_text(json.dumps({"run_id": "r1", "nonce": "other",
                                     "generation": 1}))
        with self.assertRaises(Conflict):
            self.supervisor.start("r1", actor="momo")

    # H4 fork-write window, against a real driver process that is
    # SIGKILLed after the fork, before the spawning record.
    def test_fork_write_window_shim_exits_pre_exec(self):
        marker = self.workdir / "exec-marker"
        driver = self.dir / "driver.py"
        driver.write_text(f"""
import os, signal, sys
sys.path.insert(0, {str(PKG)!r})
from run_tracking.ledger import Ledger
from run_tracking.registry import RunRegistry
from run_tracking.wrapper import Supervisor

def die(handle):
    os.kill(os.getpid(), signal.SIGKILL)

registry = RunRegistry({str(self.dir / 'runs')!r})
ledger = Ledger({str(self.dir / 'ledger.sqlite')!r})
sup = Supervisor(registry, ledger, pre_record_hook=die)
sup.register_run("r1", [sys.executable, "-c",
    "open({str(marker)!r}, 'w').write('ran')"],
    {str(self.workdir)!r}, [], "momo", actor="momo")
sup.start("r1", actor="momo")
""")
        proc = subprocess.run([sys.executable, str(driver)],
                              capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        deadline = time.time() + 5
        while time.time() < deadline and resolver.find_shims("r1", SHIM_PATH):
            time.sleep(0.1)
        self.assertEqual(resolver.find_shims("r1", SHIM_PATH), [])
        self.assertFalse(marker.exists())

    # H5/H6 machinery: supervisor SIGKILLed, child survives in its
    # own session; classification says running, never interrupted.
    def test_supervisor_killed_child_survives(self):
        driver = self.dir / "driver2.py"
        driver.write_text(f"""
import sys, time
sys.path.insert(0, {str(PKG)!r})
from run_tracking.ledger import Ledger
from run_tracking.registry import RunRegistry
from run_tracking.wrapper import Supervisor
registry = RunRegistry({str(self.dir / 'runs')!r})
ledger = Ledger({str(self.dir / 'ledger.sqlite')!r})
sup = Supervisor(registry, ledger)
sup.register_run("r1", ["sleep", "30"], {str(self.workdir)!r}, [],
                 "momo", actor="momo")
sup.start("r1", actor="momo")
time.sleep(30)
""")
        proc = subprocess.Popen([sys.executable, str(driver)])
        child_pid = None
        try:
            started_path = self.dir / "runs" / "r1" / "started.json"
            deadline = time.time() + 10
            while time.time() < deadline and not started_path.exists():
                time.sleep(0.1)
            started = json.loads(started_path.read_text())
            child_pid = started["child"]["pid"]
            # Wait until the shim has actually exec'd: its cmdline
            # no longer names run-shim (the pre-exec cmdline already
            # contains "sleep" as an argument, so that cannot be the
            # signal). Killing the driver before the release would
            # correctly EOF the shim instead.
            cmdline_path = Path(f"/proc/{child_pid}/cmdline")
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    if b"run-shim" not in cmdline_path.read_bytes():
                        break
                except FileNotFoundError:
                    break
                time.sleep(0.05)
            proc.kill()
            proc.wait(timeout=5)
            time.sleep(0.2)
            self.assertTrue(resolver.tuple_alive(started["child"]))
            view = resolver.classify(self.registry, "r1", SHIM_PATH)
            self.assertEqual(view["supervision"], "running")
        finally:
            proc.kill()
            if child_pid:
                try:
                    os.killpg(child_pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

    # H5 classification: an unverifiable tuple is never interrupted
    def test_unverifiable_tuple_classification(self):
        self.supervisor.register_run("r1", self.write_cmd(), str(self.workdir),
                                     [], "momo", actor="momo")
        started = {
            "run_id": "r1", "nonce": "n", "generation": 1,
            "supervisor": {"boot_id": "other-boot", "pid": 1, "start_ticks": 1},
            "child": {"boot_id": "other-boot", "pid": 424242, "start_ticks": 1},
            "started_at": "2026-12-07T00:00:00Z",
        }
        self.registry.write_started("r1", started)
        view = resolver.classify(self.registry, "r1", SHIM_PATH)
        self.assertEqual(view["supervision"], "supervision_unverifiable")


class BreakerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.lock = self.dir / "resource.lock"
        self.lock.write_text("")

    def tearDown(self):
        self._tmp.cleanup()

    def _holder(self, script):
        return subprocess.Popen([sys.executable, "-c", script])

    def test_verify_release_held_then_free(self):
        holder = self._holder(
            f"import time; f = open({str(self.lock)!r}); time.sleep(30)"
        )
        try:
            time.sleep(0.5)
            tup = resolver.proc_tuple(holder.pid)
            record = {"boot_id": tup[0], "pid": tup[1], "start_ticks": tup[2]}
            self.assertFalse(verify_release(self.lock, record))
            holder.kill()
            holder.wait()
            self.assertTrue(verify_release(self.lock, record))
        finally:
            holder.kill()

    def test_verify_release_leaked_fd_in_grandchild(self):
        pidfile = self.dir / "child.pid"
        script = f"""
import os, time
f = open({str(self.lock)!r})
pid = os.fork()
if pid == 0:
    open({str(pidfile)!r}, 'w').write(str(os.getpid()))
    time.sleep(30)
os._exit(0)
"""
        parent = self._holder(script)
        parent.wait(timeout=5)
        deadline = time.time() + 5
        while time.time() < deadline and not pidfile.exists():
            time.sleep(0.1)
        child_pid = int(pidfile.read_text())
        try:
            tup = resolver.proc_tuple(child_pid)
            record = {"boot_id": tup[0], "pid": child_pid,
                      "start_ticks": tup[2]}
            # The recorded holder (the parent) is dead, but the fd
            # leaked to a live non-writer: release must NOT verify.
            self.assertFalse(verify_release(self.lock, record))
        finally:
            os.kill(child_pid, signal.SIGKILL)


class ShimScanTest(unittest.TestCase):
    """H4 positive tests for resolver.find_shims / classify: the
    existing fork-window test only asserts an EMPTY scan after
    the shim dies, which passes vacuously if the matcher never
    matches anything. These spawn a real blocked shim (the
    supervisor's own spawn shape) and assert the scan FINDS it.
    The shim is a shebang script, so its /proc cmdline carries
    the interpreter elements before the run-shim element."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _blocked_shim(self, run_id):
        read_fd, write_fd = os.pipe()
        proc = subprocess.Popen(
            [SHIM_PATH, "--run-id", run_id, "--release-fd", str(read_fd),
             "--", "true"],
            pass_fds=(read_fd,), start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(read_fd)
        return proc, write_fd

    def _find_settled(self, run_id):
        # A just-exec'd process's /proc cmdline is briefly empty
        # during the exec transition (~1 in 10 spawns), so a scan
        # issued in the first milliseconds can miss a live shim.
        # Poll until the process settles, as any later reader
        # would observe it.
        deadline = time.time() + 5
        found = resolver.find_shims(run_id, SHIM_PATH)
        while not found and time.time() < deadline:
            time.sleep(0.05)
            found = resolver.find_shims(run_id, SHIM_PATH)
        return found

    def test_find_shims_matches_live_blocked_shim(self):
        proc, write_fd = self._blocked_shim("scanrun1")
        try:
            found = self._find_settled("scanrun1")
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["pid"], proc.pid)
            self.assertEqual(resolver.find_shims("other-run", SHIM_PATH), [])
        finally:
            os.close(write_fd)  # EOF: the shim exits pre-exec (75)
            self.assertEqual(proc.wait(timeout=5), 75)

    def test_classify_start_unverifiable_window(self):
        registry = RunRegistry(self.dir / "runs")
        status, _ = registry.register("scanrun2", {"id": "scanrun2"})
        self.assertEqual(status, "created")
        proc, write_fd = self._blocked_shim("scanrun2")
        try:
            self.assertTrue(self._find_settled("scanrun2"))
            view = resolver.classify(registry, "scanrun2", SHIM_PATH)
            self.assertEqual(view["supervision"], "start_unverifiable_window")
            self.assertEqual(view["shims"][0]["pid"], proc.pid)
        finally:
            os.close(write_fd)
            self.assertEqual(proc.wait(timeout=5), 75)
        # The window closes once the shim is gone.
        view = resolver.classify(registry, "scanrun2", SHIM_PATH)
        self.assertEqual(view["supervision"], "intent_only")

    def test_find_shims_ignores_bare_token_decoy(self):
        # Regression (adversarial review of the H4 fix): an
        # unrelated process whose argv merely carries a bare
        # 'run-shim' token plus '--run-id' + the exact run id as
        # arguments to another program is NOT a surviving shim.
        # The matcher requires the shim element in path form
        # (== shim_path or ending '/run-shim'); a bare token
        # must not match.
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)",
             "run-shim", "--run-id", "scanrun3"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            # Wait until the decoy's argv is observable in /proc
            # (it is briefly empty during the exec transition).
            deadline = time.time() + 5
            raw = b""
            while time.time() < deadline:
                raw = Path(f"/proc/{proc.pid}/cmdline").read_bytes()
                if b"run-shim" in raw:
                    break
                time.sleep(0.05)
            self.assertIn(b"run-shim", raw)
            self.assertEqual(resolver.find_shims("scanrun3", SHIM_PATH), [])
        finally:
            proc.kill()
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
