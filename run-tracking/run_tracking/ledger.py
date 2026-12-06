"""The unified obligation ledger (design Part I + Part II).

One SQLite database, WAL mode with synchronous=FULL; every
multi-record operation is a single transaction. Obligations are
typed records; a detached run is an obligation of kind "run".
This module is the local-ledger artifact the design's A10 tests
run against, and the C2 build imports it unchanged at the control
path: it implements storage and transitions only. It has NO scan
loop, NO deadline judgement, NO warning sets and NO delivery;
those are the evaluator's (C2).

Callers pass `now` (an ISO-8601 string) so behaviour is
deterministic under test.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from .registry import canonical

SCHEMA = """
CREATE TABLE IF NOT EXISTS obligations (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    holder TEXT,
    claim_generation INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL,
    payload TEXT NOT NULL,
    due_at TEXT,
    ack_due_at TEXT,
    progress_base TEXT,
    supersedes TEXT,
    superseded_by TEXT,
    late_vs_original INTEGER NOT NULL DEFAULT 0,
    extension_total_s REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    obligation_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    type TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS occupancy (
    resource TEXT PRIMARY KEY,
    holder_run_id TEXT NOT NULL,
    holder_tuple TEXT NOT NULL,
    state TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS dependencies (
    obligation_id TEXT NOT NULL,
    depends_on TEXT NOT NULL,
    PRIMARY KEY (obligation_id, depends_on)
);
CREATE TABLE IF NOT EXISTS publish_intents (
    run_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    product_path TEXT NOT NULL,
    staged_sha256 TEXT NOT NULL,
    PRIMARY KEY (run_id, generation, product_path)
);
CREATE TABLE IF NOT EXISTS publish_records (
    product_path TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    state TEXT NOT NULL,
    withdrawing_actor TEXT,
    quarantine_name TEXT
);
"""

TERMINAL_STATES = ("accepted", "cancelled", "superseded")
# States in which a run's publish attempt may still be recorded.
_PUBLISHABLE = ("claimed", "submitted")


class Conflict(Exception):
    """Raised when an operation is refused by a ledger rule; the
    message names the rule and the evidence."""


def _content_hash(kind: str, payload: dict, due_at, ack_due_at) -> str:
    body = canonical(
        {"kind": kind, "payload": payload, "due_at": due_at, "ack_due_at": ack_due_at}
    )
    return hashlib.sha256(body.encode()).hexdigest()


class Ledger:
    def __init__(self, path: str | Path, *, max_extension_total_s: float = 3600.0):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_extension_total_s = max_extension_total_s
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    # -- internals ---------------------------------------------------

    def _event(self, obligation_id, ts, actor, type_, data):
        self.db.execute(
            "INSERT INTO events (obligation_id, ts, actor, type, data)"
            " VALUES (?, ?, ?, ?, ?)",
            (obligation_id, ts, actor, type_, canonical(data)),
        )

    def _row(self, obligation_id) -> sqlite3.Row:
        row = self.db.execute(
            "SELECT * FROM obligations WHERE id = ?", (obligation_id,)
        ).fetchone()
        if row is None:
            raise Conflict(f"unknown obligation {obligation_id}")
        return row

    def _set_state(self, obligation_id, state):
        self.db.execute(
            "UPDATE obligations SET state = ? WHERE id = ?", (state, obligation_id)
        )

    def _require_generation(self, row, generation):
        if generation != row["claim_generation"]:
            raise Conflict(
                f"stale generation {generation} for {row['id']}"
                f" (current {row['claim_generation']})"
            )

    # -- admission ---------------------------------------------------

    def admit(self, id, kind, payload, *, due_at=None, ack_due_at=None,
              actor, now, supersedes=None) -> str:
        """Admit an obligation. Returns "admitted", or "exists_same"
        for an idempotent re-admission with identical content.
        A re-admission with ANY changed admission field is a
        conflict and changes nothing (design H1)."""
        chash = _content_hash(kind, payload, due_at, ack_due_at)
        with self.db:
            row = self.db.execute(
                "SELECT * FROM obligations WHERE id = ?", (id,)
            ).fetchone()
            if row is not None:
                if row["content_hash"] == chash:
                    return "exists_same"
                raise Conflict(
                    f"admission conflict for {id}: content differs"
                    " (design H1); original untouched"
                )
            self.db.execute(
                "INSERT INTO obligations (id, kind, state, content_hash,"
                " payload, due_at, ack_due_at, supersedes)"
                " VALUES (?, ?, 'admitted', ?, ?, ?, ?, ?)",
                (id, kind, chash, canonical(payload), due_at, ack_due_at,
                 supersedes),
            )
            self._event(id, now, actor, "admitted", {"kind": kind})
        return "admitted"

    def get(self, id) -> dict:
        row = self._row(id)
        out = dict(row)
        out["payload"] = json.loads(out["payload"])
        return out

    # -- claim lifecycle ----------------------------------------------

    def claim(self, id, holder, *, actor, now) -> int:
        """Claim (or re-claim) an obligation; returns the new claim
        generation. A re-claim bumps the generation and NEVER touches
        progress_base, due_at or ack_due_at (counterexample 6)."""
        with self.db:
            row = self._row(id)
            if row["state"] not in ("admitted", "claimed", "blocked"):
                raise Conflict(f"cannot claim {id} in state {row['state']}")
            generation = row["claim_generation"] + 1
            self.db.execute(
                "UPDATE obligations SET state = 'claimed', holder = ?,"
                " claim_generation = ? WHERE id = ?",
                (holder, generation, id),
            )
            self._event(id, now, actor, "claimed",
                        {"holder": holder, "generation": generation})
        return generation

    def checkpoint(self, id, generation, evidence_ref, *, actor, now):
        """Record milestone evidence. Only evidence moves
        progress_base, and only from the current claim generation:
        an old-generation completion is rejected and changes
        nothing (counterexample 10)."""
        if not evidence_ref:
            raise Conflict("checkpoint requires evidence; an ack or a"
                           " claim alone is not progress")
        with self.db:
            row = self._row(id)
            self._require_generation(row, generation)
            if row["state"] not in ("claimed", "blocked"):
                raise Conflict(f"cannot checkpoint {id} in state {row['state']}")
            self.db.execute(
                "UPDATE obligations SET progress_base = ? WHERE id = ?",
                (evidence_ref, id),
            )
            self._event(id, now, actor, "checkpoint",
                        {"evidence": evidence_ref, "generation": generation})

    def block(self, id, generation, blocked_on, *, actor, now):
        """Block on a set of inputs. A dependency cycle visible at
        write time is rejected (counterexample 5, write leg): if
        any input already depends on this obligation, directly or
        transitively, the block changes nothing."""
        with self.db:
            row = self._row(id)
            self._require_generation(row, generation)
            for dep in blocked_on:
                self._row(dep)
                stack, seen = [dep], set()
                while stack:
                    current = stack.pop()
                    if current == id:
                        raise Conflict(
                            f"dependency cycle: {dep} already depends"
                            f" on {id} (counterexample 5)"
                        )
                    if current in seen:
                        continue
                    seen.add(current)
                    rows = self.db.execute(
                        "SELECT depends_on FROM dependencies"
                        " WHERE obligation_id = ?",
                        (current,),
                    ).fetchall()
                    stack.extend(r["depends_on"] for r in rows)
            self._set_state(id, "blocked")
            for dep in blocked_on:
                self.db.execute(
                    "INSERT OR IGNORE INTO dependencies"
                    " (obligation_id, depends_on) VALUES (?, ?)",
                    (id, dep),
                )
            self._event(id, now, actor, "blocked",
                        {"blocked_on": list(blocked_on), "generation": generation})

    def unblock_check(self, id, *, actor, now) -> bool:
        """The unblock transition's mechanics: a blocked obligation
        whose inputs are all satisfied returns to claimed. An input
        is satisfied when it is accepted, or satisfied NEGATIVELY
        when its run outcome is a recorded suppression or
        publish_failed. The evaluator decides WHEN to run this;
        the ledger only performs the transition."""
        with self.db:
            row = self._row(id)
            if row["state"] != "blocked":
                return False
            ev = self.db.execute(
                "SELECT data FROM events WHERE obligation_id = ?"
                " AND type = 'blocked' ORDER BY seq DESC LIMIT 1",
                (id,),
            ).fetchone()
            blocked_on = json.loads(ev["data"])["blocked_on"] if ev else []
            for dep_id in blocked_on:
                dep = self._row(dep_id)
                if dep["state"] == "accepted":
                    continue
                outcome = self.db.execute(
                    "SELECT data FROM events WHERE obligation_id = ?"
                    " AND type = 'run_outcome' ORDER BY seq DESC LIMIT 1",
                    (dep_id,),
                ).fetchone()
                if outcome and json.loads(outcome["data"]).get("outcome") in (
                    "suppressed_superseded",
                    "suppressed_cancelled",
                    "publish_failed",
                ):
                    continue
                return False
            self._set_state(id, "claimed")
            self._event(id, now, actor, "unblocked", {"blocked_on": blocked_on})
            return True

    def submit(self, id, generation, receipt_ref, *, actor, now):
        with self.db:
            row = self._row(id)
            self._require_generation(row, generation)
            if row["state"] not in ("claimed", "blocked"):
                raise Conflict(f"cannot submit {id} in state {row['state']}")
            self._set_state(id, "submitted")
            self._event(id, now, actor, "submitted",
                        {"receipt": receipt_ref, "generation": generation})

    def accept(self, id, *, actor, now):
        with self.db:
            row = self._row(id)
            if row["state"] != "submitted":
                raise Conflict(f"cannot accept {id} in state {row['state']}")
            self._set_state(id, "accepted")
            self._event(id, now, actor, "accepted", {})

    def record_run_outcome(self, id, outcome, *, actor, now):
        """Record a run's terminal publish outcome (published,
        suppressed_superseded, suppressed_cancelled,
        publish_failed) as an event dependents can satisfy on."""
        with self.db:
            self._row(id)
            self._event(id, now, actor, "run_outcome", {"outcome": outcome})

    def reassign(self, id, new_holder, *, actor, now) -> int:
        with self.db:
            row = self._row(id)
            generation = row["claim_generation"] + 1
            self.db.execute(
                "UPDATE obligations SET holder = ?, claim_generation = ?"
                " WHERE id = ?",
                (new_holder, generation, id),
            )
            self._event(id, now, actor, "reassigned",
                        {"holder": new_holder, "generation": generation})
        return generation

    def cancel(self, id, *, actor, now):
        with self.db:
            self._row(id)
            self._set_state(id, "cancelled")
            self._event(id, now, actor, "cancelled", {})

    def supersede(self, old_id, new_id, *, actor, now):
        """Mark old_id superseded by new_id. Both must exist and the
        new record must carry the supersedes link (design H16);
        disagreement is a conflict, not a supersede."""
        with self.db:
            self._row(old_id)
            new = self._row(new_id)
            if new["supersedes"] != old_id:
                raise Conflict(
                    f"supersede link disagreement: {new_id} does not"
                    f" carry supersedes={old_id}"
                )
            self.db.execute(
                "UPDATE obligations SET state = 'superseded',"
                " superseded_by = ? WHERE id = ?",
                (new_id, old_id),
            )
            self._event(old_id, now, actor, "superseded", {"by": new_id})
            self._event(new_id, now, actor, "supersedes", {"old": old_id})

    def extend(self, id, new_due_at, added_s, *, actor, now):
        """Record a deadline extension as a durable record. The
        cumulative total is capped (the cap is a deployment policy,
        configured here); late_vs_original, once set, is never
        cleared."""
        with self.db:
            row = self._row(id)
            total = row["extension_total_s"] + added_s
            if total > self.max_extension_total_s:
                raise Conflict(
                    f"extension cap exceeded for {id}: cumulative"
                    f" {total}s over cap {self.max_extension_total_s}s"
                )
            self.db.execute(
                "UPDATE obligations SET due_at = ?, extension_total_s = ?,"
                " late_vs_original = 1 WHERE id = ?",
                (new_due_at, total, id),
            )
            self._event(id, now, actor, "extended",
                        {"new_due_at": new_due_at, "added_s": added_s,
                         "total_s": total})

    # -- occupancy (H7/H7b) --------------------------------------------

    def reserve(self, resource, run_id, holder_tuple, *, actor, now) -> str:
        """Atomic compare-and-create of the occupancy record.
        Returns "reserved", or raises Conflict naming the holder
        when an unreleased record exists."""
        with self.db:
            row = self.db.execute(
                "SELECT * FROM occupancy WHERE resource = ?", (resource,)
            ).fetchone()
            if row is not None and row["state"] != "released":
                raise Conflict(
                    f"resource {resource} held by {row['holder_run_id']}"
                    f" (state {row['state']})"
                )
            generation = (row["generation"] + 1) if row else 1
            self.db.execute(
                "INSERT OR REPLACE INTO occupancy (resource, holder_run_id,"
                " holder_tuple, state, generation)"
                " VALUES (?, ?, ?, 'held', ?)",
                (resource, run_id, canonical(holder_tuple), generation),
            )
            self._event(run_id, now, actor, "reserved",
                        {"resource": resource, "generation": generation})
        return "reserved"

    def occupancy(self, resource) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM occupancy WHERE resource = ?", (resource,)
        ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["holder_tuple"] = json.loads(out["holder_tuple"])
        return out

    def mark_release_pending(self, resource, run_id, *, actor, now):
        """Terminal status alone never frees a resource: the record
        moves to release_pending, never directly to released."""
        with self.db:
            row = self.db.execute(
                "SELECT * FROM occupancy WHERE resource = ?", (resource,)
            ).fetchone()
            if row is None or row["holder_run_id"] != run_id:
                raise Conflict(f"no occupancy of {resource} by {run_id}")
            self.db.execute(
                "UPDATE occupancy SET state = 'release_pending'"
                " WHERE resource = ?",
                (resource,),
            )
            self._event(run_id, now, actor, "release_pending",
                        {"resource": resource})

    def release(self, resource, run_id, *, verified: bool, actor, now):
        """Release requires positive verification (the wrapper-side
        breaker performs the fd scan and holder-death check and
        passes verified=True only on its evidence)."""
        if not verified:
            raise Conflict(
                f"release of {resource} refused: verification not positive"
            )
        with self.db:
            row = self.db.execute(
                "SELECT * FROM occupancy WHERE resource = ?", (resource,)
            ).fetchone()
            if row is None or row["holder_run_id"] != run_id:
                raise Conflict(f"no occupancy of {resource} by {run_id}")
            if row["state"] != "release_pending":
                raise Conflict(
                    f"release of {resource} from state {row['state']}"
                    " (must pass through release_pending)"
                )
            self.db.execute(
                "UPDATE occupancy SET state = 'released' WHERE resource = ?",
                (resource,),
            )
            self._event(run_id, now, actor, "released", {"resource": resource})

    # -- publish protocol (H16/A4) --------------------------------------

    def publish_intent(self, run_id, generation, products, *, actor, now):
        """Step 1: verify the claim and record the intent, in one
        transaction. products: [{path, sha256}] of the STAGED
        files."""
        with self.db:
            row = self._row(run_id)
            self._require_generation(row, generation)
            if row["state"] not in _PUBLISHABLE:
                raise Conflict(
                    f"publish intent refused for {run_id} in state"
                    f" {row['state']}"
                )
            for product in products:
                self.db.execute(
                    "INSERT OR REPLACE INTO publish_intents (run_id,"
                    " generation, product_path, staged_sha256)"
                    " VALUES (?, ?, ?, ?)",
                    (run_id, generation, product["path"], product["sha256"]),
                )
            self._event(run_id, now, actor, "publish_intent",
                        {"generation": generation,
                         "products": [p["path"] for p in products]})

    def publish_record(self, run_id, generation, path, sha256, *, actor, now) -> str:
        """Step 3: the generation-CAS publish record. If the claim
        generation has moved or the run left a publishable state,
        the product is recorded suppressed in the SAME transaction;
        a superseded run never holds a current record."""
        with self.db:
            row = self._row(run_id)
            current = (
                row["claim_generation"] == generation
                and row["state"] in _PUBLISHABLE
            )
            state = "published" if current else "suppressed"
            self.db.execute(
                "INSERT OR REPLACE INTO publish_records (product_path,"
                " run_id, generation, sha256, state) VALUES (?, ?, ?, ?, ?)",
                (path, run_id, generation, sha256, state),
            )
            self._event(run_id, now, actor, "publish_record",
                        {"path": path, "state": state,
                         "generation": generation})
        return state

    def publish_record_for(self, path) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM publish_records WHERE product_path = ?", (path,)
        ).fetchone()
        return dict(row) if row else None

    def begin_withdrawal(self, path, *, actor, now) -> str:
        """Clearance step (1): the CAS transition to withdrawing,
        naming the executing actor. Only the winner may touch the
        file; a second clearance finds the record withdrawing and
        does nothing."""
        with self.db:
            row = self.db.execute(
                "SELECT * FROM publish_records WHERE product_path = ?",
                (path,),
            ).fetchone()
            if row is None:
                raise Conflict(f"no publish record for {path}")
            if row["state"] == "withdrawing":
                return "already_withdrawing"
            if row["state"] not in ("published", "suppressed"):
                raise Conflict(
                    f"cannot withdraw {path} from state {row['state']}"
                )
            self.db.execute(
                "UPDATE publish_records SET state = 'withdrawing',"
                " withdrawing_actor = ? WHERE product_path = ?",
                (actor, path),
            )
            self._event(row["run_id"], now, actor, "withdrawal_begun",
                        {"path": path})
        return "withdrawing"

    def complete_withdrawal(self, path, quarantine_name, *, actor, now):
        """Clearance step (4): record the quarantine name and move
        the record to withdrawn."""
        with self.db:
            row = self.db.execute(
                "SELECT * FROM publish_records WHERE product_path = ?",
                (path,),
            ).fetchone()
            if row is None or row["state"] != "withdrawing":
                raise Conflict(f"no withdrawing record for {path}")
            if row["withdrawing_actor"] != actor:
                raise Conflict(
                    f"withdrawal of {path} is owned by"
                    f" {row['withdrawing_actor']}, not {actor}"
                )
            self.db.execute(
                "UPDATE publish_records SET state = 'withdrawn',"
                " quarantine_name = ? WHERE product_path = ?",
                (quarantine_name, path),
            )
            self._event(row["run_id"], now, actor, "withdrawn",
                        {"path": path, "quarantine": quarantine_name})

    # -- reads -----------------------------------------------------------

    def events_since(self, cursor: int = 0, limit: int = 500):
        rows = self.db.execute(
            "SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?",
            (cursor, limit),
        ).fetchall()
        events = []
        new_cursor = cursor
        for row in rows:
            item = dict(row)
            item["data"] = json.loads(item["data"])
            events.append(item)
            new_cursor = item["seq"]
        return events, new_cursor

    def history(self, id):
        rows = self.db.execute(
            "SELECT * FROM events WHERE obligation_id = ? ORDER BY seq",
            (id,),
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["data"] = json.loads(item["data"])
            out.append(item)
        return out
