"""Slice 3 tests: reader (read/ack commands, consumption).
Real runs are built with the wrapper where a run is needed."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_tracking.ledger import Conflict, Ledger  # noqa: E402
from run_tracking.reader import (  # noqa: E402
    EXIT_STARTING_UNCONFIRMED,
    EXIT_TERMINAL,
    EXIT_UNKNOWN,
    ack,
    consume_product,
    read_run,
)
from run_tracking.registry import RunRegistry  # noqa: E402
from run_tracking.wrapper import SHIM_PATH, Supervisor  # noqa: E402
from test_wrapper import git_repo  # noqa: E402

NOW = "2026-12-07T00:00:00Z"
ROSTER = {"owner": "momo", "on_duty": "coord", "coordinator": "coord"}


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.workdir = self.dir / "work"
        git_repo(self.workdir)
        self.registry = RunRegistry(self.dir / "runs")
        self.ledger = Ledger(self.dir / "ledger.sqlite")
        self.supervisor = Supervisor(self.registry, self.ledger)

    def tearDown(self):
        self.ledger.close()
        self._tmp.cleanup()

    def _completed_run(self):
        staging = self.dir / "stage" / "r.txt"
        staging.parent.mkdir(parents=True, exist_ok=True)
        promised = self.dir / "out" / "r.txt"
        promised.parent.mkdir(parents=True, exist_ok=True)
        products = [{"path": str(promised), "staging": str(staging)}]
        cmd = [sys.executable, "-c",
               f"import sys; open(sys.argv[1], 'w').write('data')",
               str(staging)]
        self.supervisor.register_run("r1", cmd, str(self.workdir), products,
                                     "momo", actor="momo")
        self.supervisor.start("r1", actor="momo").wait()
        return promised

    def test_read_terminal_run_exit_0(self):
        self._completed_run()
        view, code = read_run(self.registry, self.ledger, "r1", SHIM_PATH)
        self.assertEqual(code, EXIT_TERMINAL)
        self.assertEqual(view["lifecycle"], "terminal")
        self.assertEqual(view["supervision"], "terminal")
        self.assertEqual(view["product"][0]["status"], "ok")

    def test_read_starting_unconfirmed(self):
        self.supervisor.register_run("r1", ["true"], str(self.workdir), [],
                                     "momo", actor="momo")
        view, code = read_run(self.registry, self.ledger, "r1", SHIM_PATH)
        self.assertEqual(code, EXIT_STARTING_UNCONFIRMED)
        self.assertEqual(view["lifecycle"], "registered")
        self.assertIn("ack_command", view)

    def test_read_unknown(self):
        view, code = read_run(self.registry, self.ledger, "nope", SHIM_PATH)
        self.assertEqual(code, EXIT_UNKNOWN)

    def test_consume_product_checks(self):
        promised = self._completed_run()
        self.assertTrue(consume_product(self.ledger, "r1", str(promised)))
        promised.write_text("tampered")
        self.assertFalse(consume_product(self.ledger, "r1", str(promised)))

    def test_ack_authorized_strength_and_roster(self):
        self.supervisor.register_run("r1", ["true"], str(self.workdir), [],
                                     "momo", actor="momo")
        receipt = ack(self.ledger, "r1", "momo", roster=ROSTER,
                      channel="bound", named_party=True, now=NOW)
        self.assertTrue(receipt["satisfies"])
        receipt = ack(self.ledger, "r1", "coord", roster=ROSTER,
                      channel="asserted", named_party=True, now=NOW)
        self.assertFalse(receipt["satisfies"])  # recorded, not satisfying
        with self.assertRaises(Conflict):
            ack(self.ledger, "r1", "mallory", roster=ROSTER,
                channel="bound", named_party=True, now=NOW)

    def test_ack_bounded_retry(self):
        self.supervisor.register_run("r1", ["true"], str(self.workdir), [],
                                     "momo", actor="momo")
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("database is locked")

        receipt = ack(self.ledger, "r1", "momo", roster=ROSTER,
                      channel="bound", named_party=False, now=NOW,
                      event_fn=flaky)
        self.assertEqual(receipt["attempts"], 3)

        def always_fail():
            raise RuntimeError("database is locked")

        with self.assertRaises(Conflict):
            ack(self.ledger, "r1", "momo", roster=ROSTER, channel="bound",
                named_party=False, now=NOW, max_attempts=2,
                event_fn=always_fail)


if __name__ == "__main__":
    unittest.main()
