"""Slice 4 tests: profile shapes. Shapes only: rendering an argv
never invokes anything."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_tracking.profiles import CHECK_DEADLINE_S, PROFILES, render_command  # noqa: E402


class ProfilesTest(unittest.TestCase):
    def test_all_four_kinds_present_with_default_deadline(self):
        self.assertEqual(set(PROFILES), {"codex", "opencode", "agy", "fcc"})
        for profile in PROFILES.values():
            self.assertEqual(profile["check_deadline_s"], CHECK_DEADLINE_S)
            self.assertEqual(CHECK_DEADLINE_S, 3600)

    def test_render_codex(self):
        argv = render_command("codex", model="m1", prompt="do it")
        self.assertEqual(
            argv,
            ["codex", "exec", "--sandbox", "workspace-write",
             "-c", 'approval_policy="never"', "-m", "m1", "do it"],
        )

    def test_render_codex_sandbox_override(self):
        argv = render_command("codex", model="m1", prompt="do it",
                              sandbox="read-only")
        self.assertEqual(argv[3], "read-only")

    def test_render_missing_param_is_an_error(self):
        with self.assertRaises(ValueError):
            render_command("codex", model="m1")

    def test_render_unknown_kind_is_an_error(self):
        with self.assertRaises(KeyError):
            render_command("nope", prompt="x")


if __name__ == "__main__":
    unittest.main()
