"""SQLite store for the gate-signal relay.

One SQLite file, stdlib sqlite3 only. The file lives at a runtime path
only (never in git). Implements the incident identity, dedupe, ACK match
rule and durable escalation state from the G1.1 agreement draft
(sections 1, 3, 4 and 5 of gate-signal-incident-ack-draft.md).
"""

import re
import sqlite3
from datetime import datetime, timedelta, timezone

TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SOURCES = ("check_run", "status", "suite")

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def fmt_ts(dt):
    return dt.astimezone(timezone.utc).strftime(TS_FORMAT)


def parse_ts(text):
    return datetime.strptime(text, TS_FORMAT).replace(tzinfo=timezone.utc)


def now_ts():
    return fmt_ts(datetime.now(timezone.utc))


def coerce_ts(value):
    """Accept a datetime or an already formatted string; return a string."""
    if isinstance(value, datetime):
        return fmt_ts(value)
    return value


def check_slug(name):
    """Draft section 1: lowercase, runs of non [a-z0-9] become one '-',
    leading/trailing '-' stripped, truncated to 48 chars."""
    return _NON_ALNUM.sub("-", name.lower()).strip("-")[:48]


def incident_id(repo_id, pr, sha, source, check_name, provider_id, run_id, attempt):
    return "gs-%s-%s-%s-%s-%s-%s-%s-%s" % (
        repo_id, pr, sha, source, check_slug(check_name),
        provider_id, run_id, attempt)


SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  id TEXT PRIMARY KEY,
  repo_id INTEGER NOT NULL,
  repo TEXT,
  pr_number INTEGER NOT NULL,
  head_sha TEXT NOT NULL,
  source_type TEXT NOT NULL,
  check_name TEXT NOT NULL,
  provider_id INTEGER NOT NULL,
  run_id INTEGER NOT NULL,
  attempt INTEGER NOT NULL,
  app_id INTEGER,
  conclusion TEXT,
  author TEXT,
  target_chat TEXT,
  url TEXT,
  red_at TEXT,
  detected_at TEXT,
  sent_at TEXT,
  owner_ack_at TEXT,
  takeover_at TEXT,
  green_at TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  stage TEXT NOT NULL DEFAULT 'send',
  next_action_due TEXT,
  superseded_by TEXT,
  UNIQUE (repo_id, pr_number, head_sha, source_type, check_name, provider_id, run_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  incident_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  at TEXT NOT NULL,
  detail TEXT
);
CREATE TABLE IF NOT EXISTS acks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  incident_id TEXT NOT NULL,
  at TEXT NOT NULL,
  msg_ts TEXT,
  chat_id TEXT,
  sender_id TEXT,
  sender_verified INTEGER,
  reply_to TEXT,
  result TEXT NOT NULL,
  reason TEXT
);
CREATE TABLE IF NOT EXISTS cursor (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS rate_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rate_log_at ON rate_log (at);
CREATE INDEX IF NOT EXISTS idx_incidents_due ON incidents (next_action_due);
"""

_EDITABLE = {
    "sent_at", "owner_ack_at", "takeover_at", "green_at", "status",
    "stage", "next_action_due", "superseded_by", "conclusion",
}


class Store:
    def __init__(self, path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    @staticmethod
    def _row(row):
        return dict(row) if row is not None else None

    def get_incident(self, iid):
        cur = self.conn.execute("SELECT * FROM incidents WHERE id = ?", (iid,))
        return self._row(cur.fetchone())

    def count_incidents(self):
        cur = self.conn.execute("SELECT COUNT(*) AS n FROM incidents")
        return cur.fetchone()["n"]

    def insert_incident(self, inc):
        """Insert a red incident, deduped by incident id (draft section 1).

        inc keys: repo_id, repo, pr, sha, source, check_name, provider_id,
        run_id, attempt, app_id, conclusion, author, target_chat, url,
        red_at, detected_at. Returns (row, created). The same incident
        arriving via webhook, poll or replay yields exactly one row.
        A newer red from the same provider lineage (same repo, PR, SHA,
        source, check name and app) supersedes the older open incident.
        """
        iid = inc.get("id") or incident_id(
            inc["repo_id"], inc["pr"], inc["sha"], inc["source"],
            inc["check_name"], inc["provider_id"], inc["run_id"], inc["attempt"])
        existing = self.get_incident(iid)
        if existing is not None:
            return existing, False
        cur = self.conn.execute(
            "SELECT * FROM incidents WHERE repo_id = ? AND pr_number = ?"
            " AND head_sha = ? AND source_type = ? AND check_name = ?"
            " AND provider_id = ? AND run_id = ?",
            (inc["repo_id"], inc["pr"], inc["sha"], inc["source"],
             inc["check_name"], inc["provider_id"], inc["run_id"]))
        existing = self._row(cur.fetchone())
        if existing is not None:
            return existing, False
        self.conn.execute(
            "INSERT INTO incidents (id, repo_id, repo, pr_number, head_sha,"
            " source_type, check_name, provider_id, run_id, attempt, app_id,"
            " conclusion, author, target_chat, url, red_at, detected_at,"
            " status, stage, next_action_due) VALUES"
            " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open',"
            " 'send', ?)",
            (iid, inc["repo_id"], inc.get("repo"), inc["pr"], inc["sha"],
             inc["source"], inc["check_name"], inc["provider_id"],
             inc["run_id"], inc["attempt"], inc.get("app_id"),
             inc.get("conclusion"), inc.get("author"), inc.get("target_chat"),
             inc.get("url"), inc.get("red_at"), inc.get("detected_at"),
             inc.get("red_at")))
        # Draft section 5: incident and first delivery row in one transaction.
        self.conn.execute(
            "INSERT INTO deliveries (incident_id, kind, at, detail)"
            " VALUES (?, 'created', ?, NULL)", (iid, inc.get("detected_at")))
        olds = self.conn.execute(
            "SELECT id FROM incidents WHERE repo_id = ? AND pr_number = ?"
            " AND head_sha = ? AND source_type = ? AND check_name = ?"
            " AND app_id IS ? AND id != ? AND status IN ('open', 'acked')"
            " AND red_at <= ?",
            (inc["repo_id"], inc["pr"], inc["sha"], inc["source"],
             inc["check_name"], inc.get("app_id"), iid, inc.get("red_at"))
            ).fetchall()
        for old in olds:
            self.conn.execute(
                "UPDATE incidents SET status = 'superseded',"
                " superseded_by = ?, next_action_due = NULL WHERE id = ?",
                (iid, old["id"]))
        self.conn.commit()
        return self.get_incident(iid), True

    def update_incident(self, iid, **fields):
        bad = set(fields) - _EDITABLE
        if bad:
            raise ValueError("fields not editable: %s" % sorted(bad))
        if not fields:
            return
        assignments = ", ".join("%s = ?" % name for name in fields)
        self.conn.execute(
            "UPDATE incidents SET %s WHERE id = ?" % assignments,
            tuple(fields.values()) + (iid,))
        self.conn.commit()

    def record_delivery(self, iid, kind, at, detail=None):
        self.conn.execute(
            "INSERT INTO deliveries (incident_id, kind, at, detail)"
            " VALUES (?, ?, ?, ?)", (iid, kind, at, detail))
        self.conn.commit()

    def record_ack(self, iid, *, text, chat_id, sender_id, sender_verified,
                   msg_ts, replied_to_id=None):
        """Apply the five-condition ACK match rule (draft section 3).

        Returns (accepted, reason). Every attempt is logged in acks.
        On a match, owner_ack_at is the message timestamp and the
        delivery obligation closes; the post-ACK reminder is scheduled.
        """
        inc = self.get_incident(iid)

        def done(result, reason):
            self.conn.execute(
                "INSERT INTO acks (incident_id, at, msg_ts, chat_id,"
                " sender_id, sender_verified, reply_to, result, reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (iid, now_ts(), msg_ts, chat_id, sender_id,
                 1 if sender_verified else 0, replied_to_id, result, reason))
            self.conn.commit()
            return result == "accepted", reason

        if inc is None:
            return done("invalid", "unknown incident")
        if text is None or text.strip() != "ACK " + iid:
            return done("invalid", "text mismatch")
        if chat_id != inc["target_chat"]:
            return done("invalid", "wrong chat")
        if not sender_verified or inc["author"] is None \
                or sender_id != inc["author"]:
            return done("invalid", "sender is not the verified author")
        if inc["sent_at"] is None or msg_ts is None \
                or msg_ts <= inc["sent_at"]:
            return done("invalid", "ack not after sent_at")
        if inc["status"] != "open" or inc["green_at"] or inc["superseded_by"]:
            return done("late", "incident no longer open")
        remind_due = fmt_ts(parse_ts(msg_ts) + timedelta(seconds=600))
        self.conn.execute(
            "UPDATE incidents SET owner_ack_at = ?, status = 'acked',"
            " stage = 'remind', next_action_due = ? WHERE id = ?",
            (msg_ts, remind_due, iid))
        return done("accepted", "ok")

    def mark_green(self, *, repo_id, pr, sha, check_name, green_at):
        """Close open incidents for a check that went green (draft section 5).

        Returns the list of incidents closed. One that was never sent is
        self_resolved; one that was sent is resolved and gets a queued
        resolved_notice delivery row for the bridge leg.
        """
        cur = self.conn.execute(
            "SELECT * FROM incidents WHERE repo_id = ? AND pr_number = ?"
            " AND head_sha = ? AND check_name = ?"
            " AND status IN ('open', 'acked') AND green_at IS NULL",
            (repo_id, pr, sha, check_name))
        closed = []
        for row in cur.fetchall():
            status = "resolved" if row["sent_at"] else "self_resolved"
            self.conn.execute(
                "UPDATE incidents SET green_at = ?, status = ?,"
                " next_action_due = NULL WHERE id = ?",
                (green_at, status, row["id"]))
            if row["sent_at"]:
                self.conn.execute(
                    "INSERT INTO deliveries (incident_id, kind, at, detail)"
                    " VALUES (?, 'resolved_notice', ?, NULL)",
                    (row["id"], green_at))
            closed.append(self.get_incident(row["id"]))
        self.conn.commit()
        return closed

    def has_open_incident(self, repo_id, pr):
        cur = self.conn.execute(
            "SELECT 1 FROM incidents WHERE repo_id = ? AND pr_number = ?"
            " AND status IN ('open', 'acked') LIMIT 1", (repo_id, pr))
        return cur.fetchone() is not None

    def due_incidents(self, now):
        cur = self.conn.execute(
            "SELECT * FROM incidents WHERE next_action_due IS NOT NULL"
            " AND next_action_due <= ? AND status IN ('open', 'acked')"
            " ORDER BY next_action_due", (now,))
        return [dict(r) for r in cur.fetchall()]

    def ack_latency_seconds(self, iid):
        """Red-to-ACK duration from stored timestamps, or None."""
        inc = self.get_incident(iid)
        if not inc or not inc["owner_ack_at"] or not inc["red_at"]:
            return None
        return (parse_ts(inc["owner_ack_at"]) - parse_ts(inc["red_at"])
                ).total_seconds()

    def get_cursor(self, key, default=None):
        cur = self.conn.execute("SELECT value FROM cursor WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row is not None else default

    def set_cursor(self, key, value):
        self.conn.execute(
            "INSERT INTO cursor (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value))
        self.conn.commit()

    def log_request(self, at=None):
        self.conn.execute(
            "INSERT INTO rate_log (at) VALUES (?)", (at or now_ts(),))
        self.conn.commit()

    def count_requests_since(self, since_ts):
        cur = self.conn.execute(
            "SELECT COUNT(*) AS n FROM rate_log WHERE at > ?", (since_ts,))
        return cur.fetchone()["n"]
