"""Slice 1 tests: registry + file protocol. All [rev3-only].

Real temp dirs, real filesystem operations; no mocks of the
filesystem (the one patch below simulates a crash by making the
rename itself fail, which is the failure being tested).
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_tracking.registry import RunRegistry  # noqa: E402

REQ = {
    "id": "run-1",
    "kind": "codex",
    "command": ["codex", "exec", "noop"],
    "workdir": "/tmp/work",
    "products": [{"path": "/tmp/work/out.md"}],
    "created_at": "2026-12-07T00:00:00Z",
}

TERMINAL = {
    "id": "run-1",
    "ended_at": "2026-12-07T00:10:00Z",
    "exit_code": 0,
    "products": [{"path": "/tmp/work/out.md", "status": "ok"}],
}


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "runs"
        self.reg = RunRegistry(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_register_created_then_exists_same(self):
        status, _ = self.reg.register("run-1", REQ)
        self.assertEqual(status, "created")
        status, _ = self.reg.register("run-1", dict(REQ))
        self.assertEqual(status, "exists_same")
        self.assertEqual(self.reg.read_request("run-1")["kind"], "codex")

    def test_register_conflict_keeps_original(self):
        self.reg.register("run-1", REQ)
        changed = dict(REQ, workdir="/tmp/other")
        status, _ = self.reg.register("run-1", changed)
        self.assertEqual(status, "conflict")
        self.assertEqual(self.reg.read_request("run-1")["workdir"], "/tmp/work")

    def test_register_completes_dir_left_by_dead_registrar(self):
        # A directory whose registrar died before linking its request
        # holds no recorded request; the retry completes it.
        (self.root / "run-1").mkdir(parents=True)
        status, _ = self.reg.register("run-1", REQ)
        self.assertEqual(status, "created")
        self.assertEqual(self.reg.read_request("run-1")["kind"], "codex")

    def test_register_torn_request_is_incomplete_and_untouched(self):
        run_dir = self.root / "run-1"
        run_dir.mkdir(parents=True)
        (run_dir / "request.json").write_bytes(b'{"id": "run-1", "kind')
        status, _ = self.reg.register("run-1", REQ)
        self.assertEqual(status, "incomplete")
        self.assertEqual(
            (run_dir / "request.json").read_bytes(), b'{"id": "run-1", "kind'
        )

    def test_register_id_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            self.reg.register("run-2", REQ)

    def test_request_write_crash_leaves_no_partial(self):
        # A failure at the link step of registration must not leave a
        # visible partial request.json, and a retry must succeed.
        with mock.patch.object(os, "link", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                self.reg.register("run-1", REQ)
        run_dir = self.root / "run-1"
        self.assertFalse((run_dir / "request.json").exists())
        status, _ = self.reg.register("run-1", REQ)
        self.assertEqual(status, "created")

    def test_terminal_written_then_already_same(self):
        self.reg.register("run-1", REQ)
        self.assertEqual(self.reg.write_terminal("run-1", TERMINAL), "written")
        self.assertEqual(
            self.reg.write_terminal("run-1", dict(TERMINAL)), "already_same"
        )
        status, obj = self.reg.read_terminal("run-1")
        self.assertEqual(status, "ok")
        self.assertEqual(obj["exit_code"], 0)

    def test_terminal_conflict_preserves_original(self):
        self.reg.register("run-1", REQ)
        self.reg.write_terminal("run-1", TERMINAL)
        differing = dict(TERMINAL, exit_code=3)
        self.assertEqual(self.reg.write_terminal("run-1", differing), "conflict")
        status, obj = self.reg.read_terminal("run-1")
        self.assertEqual(status, "ok")
        self.assertEqual(obj["exit_code"], 0)
        conflict = json.loads(
            (self.root / "run-1" / "terminal-conflict.json").read_text()
        )
        self.assertEqual(conflict["exit_code"], 3)

    def test_h3_torn_terminal_never_success(self):
        self.reg.register("run-1", REQ)
        path = self.root / "run-1" / "terminal.json"
        path.write_bytes(b'{"id": "run-1", "ended_at": "2026-12-0')
        status, _ = self.reg.read_terminal("run-1")
        self.assertEqual(status, "torn")
        # Valid JSON but missing a required field is also torn.
        path.write_text(json.dumps({"id": "run-1"}))
        status, _ = self.reg.read_terminal("run-1")
        self.assertEqual(status, "torn")

    def test_terminal_absent(self):
        self.reg.register("run-1", REQ)
        status, obj = self.reg.read_terminal("run-1")
        self.assertEqual(status, "absent")
        self.assertIsNone(obj)


if __name__ == "__main__":
    unittest.main()
