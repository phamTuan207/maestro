"""Sender-side durable outbox (design H2/H15/H16).

Every admission attempt appends an outbox entry BEFORE sending:
the ticket id, the content hash, the deadline set as sent, and
sent_at; the admission receipt is recorded when it returns. The
evaluator's reconciliation reads this as its second source:

- entry present + no admission past the threshold: never-admitted
  (the incident opens on the outbox evidence);
- no entry: never sent by this sender;
- an unreadable outbox is a source-degraded observation and
  concludes nothing (the caller checks readable() first).

Supersede records live here too: the sender appends the durable
supersede record BEFORE the new ticket is admitted (design H16).

Storage is an append-only JSONL file with fsync per append;
entries are keyed by ticket id, latest state wins on read.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


class Outbox:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _append(self, entry: dict):
        line = json.dumps(entry, sort_keys=True) + "\n"
        with open(self.path, "a") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

    def readable(self) -> bool:
        try:
            if self.path.exists():
                with open(self.path) as f:
                    for line in f:
                        if line.strip():
                            json.loads(line)
            return True
        except (OSError, ValueError):
            return False

    def record_attempt(self, ticket_id, content_hash, deadlines: dict, sent_at):
        self._append(
            {
                "type": "attempt",
                "ticket_id": ticket_id,
                "content_hash": content_hash,
                "deadlines": deadlines,
                "sent_at": sent_at,
                "receipt": None,
            }
        )

    def record_receipt(self, ticket_id, receipt: dict, received_at):
        self._append(
            {
                "type": "receipt",
                "ticket_id": ticket_id,
                "receipt": receipt,
                "received_at": received_at,
            }
        )

    def record_supersede(self, old_id, new_id, authority, reason, ts):
        self._append(
            {
                "type": "supersede",
                "old_id": old_id,
                "new_id": new_id,
                "authority": authority,
                "reason": reason,
                "ts": ts,
            }
        )

    def _entries(self):
        if not self.path.exists():
            return
        with open(self.path) as f:
            for line in f:
                if line.strip():
                    yield json.loads(line)

    def entry_for(self, ticket_id) -> dict | None:
        """The reconciled view of one ticket: its attempt with any
        receipt folded in, or None if this sender never attempted
        it."""
        attempt = None
        for entry in self._entries():
            if entry.get("ticket_id") != ticket_id:
                continue
            if entry["type"] == "attempt":
                attempt = dict(entry)
            elif entry["type"] == "receipt" and attempt is not None:
                attempt["receipt"] = entry["receipt"]
                attempt["received_at"] = entry["received_at"]
        return attempt

    def supersede_record(self, old_id) -> dict | None:
        found = None
        for entry in self._entries():
            if entry.get("type") == "supersede" and entry.get("old_id") == old_id:
                found = entry
        return found
