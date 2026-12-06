"""Slice 2 tests: ledger + outbox. All [rev3-only, local ledger]
unless a test says otherwise: they run against the REAL ledger
code (SQLite, WAL, generation checks) on this machine.

Citations are the design's A10 table entries. Tests whose
assertions need the evaluator's scan loop, deadline judgement or
warning sets are [needs C2] and are NOT here.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_tracking.ledger import Conflict, Ledger  # noqa: E402
from run_tracking.outbox import Outbox  # noqa: E402

NOW = "2026-12-07T00:00:00Z"
LATER = "2026-12-07T00:05:00Z"


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.ledger = Ledger(self.dir / "ledger.sqlite", max_extension_total_s=600)

    def tearDown(self):
        self.ledger.close()
        self._tmp.cleanup()

    def admit_ticket(self, id="t1", due="2026-12-07T01:00:00Z", **kw):
        return self.ledger.admit(
            id, "ticket", {"deliverable": "report"}, due_at=due,
            actor="sender", now=NOW, **kw,
        )

    # H1 / counterexample 1
    def test_h1_ticket_conflict_and_idempotent_readmit(self):
        self.assertEqual(self.admit_ticket(), "admitted")
        self.assertEqual(self.admit_ticket(), "exists_same")
        with self.assertRaises(Conflict):
            self.admit_ticket(due="2026-12-07T02:00:00Z")
        self.assertEqual(self.ledger.get("t1")["due_at"], "2026-12-07T01:00:00Z")

    def test_h1_run_workdir_conflict(self):
        self.ledger.admit("r1", "run", {"workdir": "/a", "kind": "codex"},
                          actor="wrapper", now=NOW)
        with self.assertRaises(Conflict):
            self.ledger.admit("r1", "run", {"workdir": "/b", "kind": "codex"},
                              actor="wrapper", now=NOW)
        self.assertEqual(self.ledger.get("r1")["payload"]["workdir"], "/a")

    # Counterexample 4 + ack honesty: no evidence, no progress
    def test_checkpoint_requires_evidence_and_moves_base(self):
        self.admit_ticket()
        gen = self.ledger.claim("t1", "holder", actor="holder", now=NOW)
        with self.assertRaises(Conflict):
            self.ledger.checkpoint("t1", gen, "", actor="holder", now=NOW)
        self.assertIsNone(self.ledger.get("t1")["progress_base"])
        self.ledger.checkpoint("t1", gen, "evidence://m1", actor="holder", now=LATER)
        self.assertEqual(self.ledger.get("t1")["progress_base"], "evidence://m1")

    # Counterexample 6: re-claim gaming
    def test_reclaim_never_touches_progress_or_deadlines(self):
        self.admit_ticket()
        gen = self.ledger.claim("t1", "holder", actor="holder", now=NOW)
        self.ledger.checkpoint("t1", gen, "evidence://m1", actor="holder", now=NOW)
        before = self.ledger.get("t1")
        gen2 = self.ledger.claim("t1", "holder", actor="holder", now=LATER)
        after = self.ledger.get("t1")
        self.assertEqual(gen2, gen + 1)
        self.assertEqual(after["progress_base"], before["progress_base"])
        self.assertEqual(after["due_at"], before["due_at"])
        self.assertEqual(after["ack_due_at"], before["ack_due_at"])

    # Counterexample 10: old-generation completion rejected
    def test_old_generation_checkpoint_rejected_after_reassign(self):
        self.admit_ticket()
        gen = self.ledger.claim("t1", "alice", actor="alice", now=NOW)
        self.ledger.reassign("t1", "bob", actor="coord", now=LATER)
        with self.assertRaises(Conflict):
            self.ledger.checkpoint("t1", gen, "evidence://late",
                                   actor="alice", now=LATER)
        self.assertIsNone(self.ledger.get("t1")["progress_base"])

    # Counterexample 5, write leg: visible cycle rejected
    def test_dependency_cycle_rejected_at_write(self):
        self.admit_ticket("a")
        self.admit_ticket("b")
        ga = self.ledger.claim("a", "h", actor="h", now=NOW)
        gb = self.ledger.claim("b", "h", actor="h", now=NOW)
        self.ledger.block("a", ga, ["b"], actor="h", now=NOW)
        with self.assertRaises(Conflict):
            self.ledger.block("b", gb, ["a"], actor="h", now=NOW)
        self.assertEqual(self.ledger.get("b")["state"], "claimed")

    # Unblock transition mechanics, incl. negative satisfaction
    def test_unblock_on_accept_and_on_negative_satisfaction(self):
        for dep_outcome in ("accept", "suppressed"):
            with self.subTest(dep_outcome=dep_outcome):
                led = Ledger(self.dir / f"u-{dep_outcome}.sqlite")
                led.admit("dep", "run", {"kind": "codex"}, actor="w", now=NOW)
                led.admit("main", "ticket", {"deliverable": "x"}, actor="s", now=NOW)
                gm = led.claim("main", "h", actor="h", now=NOW)
                led.block("main", gm, ["dep"], actor="h", now=NOW)
                self.assertFalse(led.unblock_check("main", actor="ev", now=LATER))
                if dep_outcome == "accept":
                    gd = led.claim("dep", "h", actor="h", now=NOW)
                    led.submit("dep", gd, "receipt://1", actor="h", now=LATER)
                    led.accept("dep", actor="r", now=LATER)
                else:
                    led.record_run_outcome("dep", "suppressed_superseded",
                                           actor="w", now=LATER)
                self.assertTrue(led.unblock_check("main", actor="ev", now=LATER))
                self.assertEqual(led.get("main")["state"], "claimed")
                led.close()

    # Extension cap + late_vs_original never cleared
    def test_extension_cap_and_late_flag(self):
        self.admit_ticket()
        self.ledger.extend("t1", "2026-12-07T01:05:00Z", 300,
                           actor="h", now=NOW)
        self.assertEqual(self.ledger.get("t1")["late_vs_original"], 1)
        with self.assertRaises(Conflict):
            self.ledger.extend("t1", "2026-12-07T01:20:00Z", 400,
                               actor="h", now=NOW)
        self.assertEqual(self.ledger.get("t1")["extension_total_s"], 300)

    # H4 abandon leg: cancel retires the claim for publishing
    def test_cancel_retires_publish_claim(self):
        self.ledger.admit("r1", "run", {"kind": "codex"}, actor="w", now=NOW)
        gen = self.ledger.claim("r1", "sup", actor="sup", now=NOW)
        self.ledger.cancel("r1", actor="coord", now=LATER)
        with self.assertRaises(Conflict):
            self.ledger.publish_intent(
                "r1", gen, [{"path": "/p", "sha256": "x"}], actor="sup", now=LATER
            )
        # The CAS record of a cancelled run is suppressed, never published.
        state = self.ledger.publish_record("r1", gen, "/p", "x",
                                           actor="sup", now=LATER)
        self.assertEqual(state, "suppressed")

    # H5 ledger leg: an outcome record does not move the claim
    def test_run_outcome_record_leaves_claim_untouched(self):
        self.ledger.admit("r1", "run", {"kind": "codex"}, actor="w", now=NOW)
        gen = self.ledger.claim("r1", "sup", actor="sup", now=NOW)
        self.ledger.record_run_outcome("r1", "publish_failed", actor="w", now=LATER)
        row = self.ledger.get("r1")
        self.assertEqual(row["state"], "claimed")
        self.assertEqual(row["claim_generation"], gen)

    # H7/H7b ledger legs: occupancy lifecycle
    def test_occupancy_compare_create_and_release_path(self):
        self.assertEqual(
            self.ledger.reserve("gpu", "r1", {"pid": 10}, actor="w", now=NOW),
            "reserved",
        )
        with self.assertRaises(Conflict) as ctx:
            self.ledger.reserve("gpu", "r2", {"pid": 20}, actor="w", now=NOW)
        self.assertIn("r1", str(ctx.exception))
        # No direct release from held, and no release unverified.
        with self.assertRaises(Conflict):
            self.ledger.release("gpu", "r1", verified=True, actor="w", now=NOW)
        self.ledger.mark_release_pending("gpu", "r1", actor="w", now=LATER)
        with self.assertRaises(Conflict):
            self.ledger.release("gpu", "r1", verified=False, actor="w", now=LATER)
        self.assertEqual(self.ledger.occupancy("gpu")["state"], "release_pending")
        self.ledger.release("gpu", "r1", verified=True, actor="w", now=LATER)
        self.assertEqual(self.ledger.occupancy("gpu")["state"], "released")
        self.ledger.reserve("gpu", "r2", {"pid": 20}, actor="w", now=LATER)
        self.assertEqual(self.ledger.occupancy("gpu")["generation"], 2)

    # Publish protocol: intent, CAS record, withdrawal CAS
    def test_publish_intent_record_and_withdrawal(self):
        self.ledger.admit("r1", "run", {"kind": "codex"}, actor="w", now=NOW)
        gen = self.ledger.claim("r1", "sup", actor="sup", now=NOW)
        self.ledger.publish_intent("r1", gen, [{"path": "/p", "sha256": "aa"}],
                                   actor="sup", now=NOW)
        self.assertEqual(
            self.ledger.publish_record("r1", gen, "/p", "aa",
                                       actor="sup", now=NOW),
            "published",
        )
        self.assertEqual(self.ledger.begin_withdrawal("/p", actor="sup2", now=LATER),
                         "withdrawing")
        self.assertEqual(self.ledger.begin_withdrawal("/p", actor="sup3", now=LATER),
                         "already_withdrawing")
        with self.assertRaises(Conflict):
            self.ledger.complete_withdrawal("/p", "q-1", actor="sup3", now=LATER)
        self.ledger.complete_withdrawal("/p", "q-1", actor="sup2", now=LATER)
        self.assertEqual(self.ledger.publish_record_for("/p")["state"], "withdrawn")

    # H16 run leg: supersede needs the link; late publish suppressed
    def test_supersede_link_required_and_late_publish_suppressed(self):
        self.ledger.admit("old", "run", {"kind": "codex"}, actor="w", now=NOW)
        gen = self.ledger.claim("old", "sup", actor="sup", now=NOW)
        self.ledger.admit("new", "run", {"kind": "codex"}, actor="w", now=NOW)
        with self.assertRaises(Conflict):
            self.ledger.supersede("old", "new", actor="s", now=LATER)
        led2 = Ledger(self.dir / "linked.sqlite")
        led2.admit("old", "run", {"kind": "codex"}, actor="w", now=NOW)
        g2 = led2.claim("old", "sup", actor="sup", now=NOW)
        led2.admit("new", "run", {"kind": "codex"}, actor="w", now=NOW,
                   supersedes="old")
        led2.supersede("old", "new", actor="s", now=LATER)
        self.assertEqual(led2.get("old")["state"], "superseded")
        self.assertEqual(
            led2.publish_record("old", g2, "/p", "aa", actor="sup", now=LATER),
            "suppressed",
        )
        led2.close()

    # Corruption surfaces, never silently passes (H3 ledger leg)
    def test_corrupt_payload_surfaces_as_error(self):
        self.admit_ticket()
        self.ledger.db.execute(
            "UPDATE obligations SET payload = '{torn' WHERE id = 't1'"
        )
        self.ledger.db.commit()
        with self.assertRaises(json.JSONDecodeError):
            self.ledger.get("t1")

    # Sequence / cursor reads
    def test_events_cursor(self):
        self.admit_ticket()
        self.ledger.claim("t1", "h", actor="h", now=NOW)
        events, cursor = self.ledger.events_since(0)
        self.assertEqual([e["type"] for e in events], ["admitted", "claimed"])
        events2, _ = self.ledger.events_since(cursor)
        self.assertEqual(events2, [])


class OutboxTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.outbox = Outbox(self.dir / "outbox.jsonl")

    def tearDown(self):
        self._tmp.cleanup()

    # H2 source states + counterexample 8 (sender dies after commit)
    def test_attempt_receipt_and_never_sent(self):
        self.assertIsNone(self.outbox.entry_for("t1"))
        self.outbox.record_attempt("t1", "hash-1", {"due_at": "x"}, NOW)
        entry = self.outbox.entry_for("t1")
        self.assertEqual(entry["content_hash"], "hash-1")
        self.assertIsNone(entry["receipt"])
        self.outbox.record_receipt("t1", {"state": "admitted"}, LATER)
        self.assertEqual(self.outbox.entry_for("t1")["receipt"],
                         {"state": "admitted"})

    def test_supersede_record_durable(self):
        self.assertIsNone(self.outbox.supersede_record("old"))
        self.outbox.record_supersede("old", "new", "coord", "retry", NOW)
        record = self.outbox.supersede_record("old")
        self.assertEqual(record["new_id"], "new")

    def test_unreadable_outbox_detected(self):
        (self.dir / "outbox.jsonl").write_text("{not json\n")
        self.assertFalse(self.outbox.readable())


if __name__ == "__main__":
    unittest.main()
