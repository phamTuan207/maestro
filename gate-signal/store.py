"""SQLite store for the gate-signal relay.

One SQLite file, stdlib sqlite3 only. The file lives at a runtime path
only (never in git). Implements the incident identity, dedupe, ACK match
rule and durable escalation state from the G1.1 agreement draft
(sections 1, 3, 4 and 5 of gate-signal-incident-ack-draft.md).
"""

import fcntl
import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SOURCES = ("check_run", "status", "suite")

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def fmt_ts(dt):
    return dt.astimezone(timezone.utc).strftime(TS_FORMAT)


def _parse_iso(text):
    """Tolerant ISO-8601 parse (fix B9): fractional seconds and
    numeric offsets accepted; naive values read as UTC. None when
    unparseable."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(
            text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        try:
            dt = datetime.strptime(text, TS_FORMAT)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_ts(text):
    dt = _parse_iso(text)
    if dt is None:
        raise ValueError("bad timestamp: %r" % (text,))
    return dt


def normalize_ts(value):
    """Canonical stored form (fix B9), or None when unparseable."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return fmt_ts(value)
    dt = _parse_iso(value)
    return fmt_ts(dt) if dt is not None else None


def now_ts():
    return fmt_ts(datetime.now(timezone.utc))


def coerce_ts(value):
    """Accept a datetime or an already formatted string; return a string."""
    if isinstance(value, datetime):
        return fmt_ts(value)
    return value


def _ts_before(a, b):
    """True when timestamp a is before b, comparing parsed
    datetimes (round-5 minor: the string compare sorted a
    fractional-second stamp before a whole-second one). When
    either side does not parse, fall back to the string
    compare so garbage keeps its old verdict."""
    da = _parse_iso(a or "")
    db = _parse_iso(b or "")
    if da is not None and db is not None:
        return da < db
    return (a or "") < (b or "")


def check_slug(name):
    """Draft section 1: lowercase, runs of non [a-z0-9] become one '-',
    leading/trailing '-' stripped, truncated to 48 chars. Minor fix:
    the truncation itself can expose a trailing '-', strip it too."""
    return _NON_ALNUM.sub("-", name.lower()).strip("-")[:48].rstrip("-")


def incident_id(repo_id, pr, sha, source, check_name, provider_id, run_id, attempt):
    # Round-6 N4: the id's check segment carries a short hash
    # of the RAW check name next to the slug. Two distinct
    # names that slugify identically ("Arch Guard!" and
    # "arch-guard") used to mint the SAME id; insert_incident's
    # id lookup then returned the first row as a "duplicate"
    # and the second check's red was never recorded - the
    # collision could ignore a red, the opposite of what the
    # round-5 README residual claimed. The hash keeps distinct
    # names distinct, matching the UNIQUE constraint, which
    # always keyed on the raw name.
    # Round-7 R7-m8: the segment is widened from 8 to 12 hex
    # chars (48 bits) - at 32 bits a true collision needed
    # only ~2^16 same-slug names; the wider margin is nearly
    # free. Ids are opaque exact keys everywhere (minted here,
    # echoed by the bridge, matched verbatim), so the format
    # change is contained to this one mint site.
    name_hash = hashlib.sha256(
        check_name.encode("utf-8")).hexdigest()[:12]
    return "gs-%s-%s-%s-%s-%s-%s-%s-%s-%s" % (
        repo_id, pr, sha, source, check_slug(check_name),
        name_hash, provider_id, run_id, attempt)


INCIDENTS_SQL = """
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
  UNIQUE (repo_id, pr_number, head_sha, source_type, check_name, provider_id, run_id, attempt)
)
"""

# Fix B10: pre-fix databases carry this dedupe key without `attempt`.
_OLD_DEDUPE_COLS = ["repo_id", "pr_number", "head_sha", "source_type",
                    "check_name", "provider_id", "run_id"]

SCHEMA = INCIDENTS_SQL + ";" + """
CREATE TABLE IF NOT EXISTS investigations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo_id INTEGER,
  opened_at TEXT NOT NULL,
  range_start TEXT,
  range_end TEXT,
  reason TEXT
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
CREATE TABLE IF NOT EXISTS pending_receipts (
  incident_id TEXT NOT NULL,
  at TEXT NOT NULL,
  passes INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (incident_id, at)
);
CREATE TABLE IF NOT EXISTS pending_acks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  incident_id TEXT NOT NULL,
  entry TEXT NOT NULL,
  passes INTEGER NOT NULL DEFAULT 0,
  UNIQUE (incident_id, entry)
);
CREATE TABLE IF NOT EXISTS provisional_judgements (
  id INTEGER PRIMARY KEY,
  incident_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  payload_digest TEXT NOT NULL,
  missing TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'waiting',
  passes INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  last_judged TEXT NOT NULL,
  UNIQUE (incident_id, kind, payload_digest)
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

class _DriverLock:
    """Composite handle returned by acquire_driver_lock:
    closing it releases every flock it holds."""

    def __init__(self, handles):
        self._handles = handles

    def close(self):
        for handle in self._handles:
            try:
                handle.close()
            except Exception:
                pass


def acquire_driver_lock(db_path):
    """Take the single-driver lock for a store (fix M-C,
    round 2), or return None when another driver holds it.

    Round-6 m23: the lock used to be only the <db>.lock
    sidecar file, keyed by PATH - the same database reached
    through a different path (a hardlink, a bind mount) has a
    different sidecar, so two drivers could tick one store.
    The lock now ALSO flocks the database file itself, which
    is keyed by device/inode: every alias of the same file
    contends on the same lock. The sidecar flock is kept
    first (it preserves refusal before the DB file itself is
    opened). Round-7 R7-m7 wording note: the sidecar open
    CREATES the (empty) <db>.lock file for the path it is
    given - including an alias path whose acquire then
    refuses on contention - so "creates nothing" holds only
    for the database file, not the inert sidecar."""
    lock_handle = open(db_path + ".lock", "a+")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_handle.close()
        return None
    db_handle = open(db_path, "a+")
    try:
        fcntl.flock(db_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        db_handle.close()
        lock_handle.close()
        return None
    return _DriverLock([lock_handle, db_handle])


_EDITABLE = {
    "sent_at", "owner_ack_at", "takeover_at", "green_at", "status",
    "stage", "next_action_due", "superseded_by", "conclusion",
    # Fix M4 (round 3): registration re-resolves at delivery time,
    # so author/target_chat must be updatable after insert.
    "author", "target_chat",
}


class Store:
    def __init__(self, path):
        self.path = str(path)
        # Fix M5 (store half): WAL + a real busy timeout so the
        # webhook lane and the poller lane can share one file.
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        # Fix M14 (round 3): busy_timeout BEFORE journal_mode -
        # switching a fresh database to WAL needs an exclusive
        # lock, and with the timeout set afterwards, concurrent
        # first-open of a fresh DB failed with "database is
        # locked" about a third of the time. The reorder alone
        # did not hold on the laptop's SQLite (the journal-mode
        # switch does not reliably wait on busy_timeout while
        # another connection is mid-init), so the switch itself
        # retries briefly; once any opener lands WAL the rest
        # read it back as a no-op.
        self.conn.execute("PRAGMA busy_timeout=5000")
        deadline = time.monotonic() + 5
        while True:
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        # Round-4 minor: the schema + migration statements run
        # under the same bounded retry - they sat outside the
        # journal-mode loop above, so two processes opening a
        # fresh DB concurrently could still collide here with
        # "database is locked" and crash the opener. Rollback
        # between attempts so a half-applied migration does not
        # poison the retry.
        # Round-5 minor: the retry gets its OWN 5s deadline -
        # it used to share the journal-mode loop's, so a slow
        # journal switch ate the schema loop's whole budget.
        deadline = time.monotonic() + 5
        while True:
            try:
                self.conn.executescript(SCHEMA)
                self.conn.commit()
                self._migrate_attempt_unique()
                self._migrate_pending_tables()
                self._repair_legacy_timestamps_if_needed()
                break
            except sqlite3.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                self.conn.rollback()
                time.sleep(0.05)

    # Canonical stored timestamp shape (fmt_ts output); the
    # legacy-repair probe below keys on it.
    _CANONICAL_TS_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]" \
        "T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z"

    def _repair_legacy_timestamps_if_needed(self):
        """Round-5 minor: the full legacy repair used to run on
        EVERY Store open - including the receiver's per-request
        open and every poller tick - rescanning and renormalizing
        every row each time. Cheap probes now run the repair
        only when something it would change is actually
        present: (a) a non-canonical timestamp in a repaired
        field; (b) an open row whose parseable due still sits
        on a legacy anchor (red_at for the ladder stages,
        red_at/detected_at for remind, red_at + 300 for
        backup); (c) an inconsistent (no author, chat set)
        pair.

        Round-6 N5: probe (b)'s backup branch used to fire on
        ANY past backup due - but a past backup due is the
        NORMAL state of a live incident awaiting a tick, and
        the receiver opens a Store per webhook request, so
        webhook traffic postponed the last-resort backup page
        by 300s per request, indefinitely. The branch now
        fires only on the legacy anchor itself: a due exactly
        at red_at + 300 with red_at != detected_at (pre-ruling
        rows anchored the ladder to red_at; a live backup due
        is detected_at + 300 for its first firing and
        last-firing + 300 after that, never red_at + 300
        unless the two anchors coincide, in which case the
        row is indistinguishable from live and left alone).

        Round-6 n3: probe (a) also catches canonical-SHAPED
        invalid dates (2026-13-45T99:99:99Z): the GLOB alone
        passed them, they parse to None, and the row was never
        repaired. Month/day/hour/minute/second ranges are
        range-checked in SQL per field.

        Round-7 R7-m1: the range checks still passed
        CALENDAR-invalid dates - Feb 30, Apr 31, Feb 29 in a
        non-leap year, and second=60 (the old bound allowed
        the leap second the parser rejects). Probe (a) now
        also checks day-per-month with the leap-year rule in
        SQL, and the second bound is 59."""
        fields = ("detected_at", "red_at", "sent_at", "owner_ack_at",
                  "takeover_at", "green_at", "next_action_due")
        where = " OR ".join(
            "%s IS NOT NULL AND (%s NOT GLOB '%s'"
            " OR substr(%s, 6, 2) NOT BETWEEN '01' AND '12'"
            " OR substr(%s, 9, 2) NOT BETWEEN '01' AND '31'"
            " OR substr(%s, 12, 2) > '23'"
            " OR substr(%s, 15, 2) > '59'"
            " OR substr(%s, 18, 2) > '59'"
            " OR (substr(%s, 6, 2) IN ('04', '06', '09', '11')"
            " AND substr(%s, 9, 2) > '30')"
            " OR (substr(%s, 6, 2) = '02'"
            " AND substr(%s, 9, 2) > '29')"
            " OR (substr(%s, 6, 2) = '02'"
            " AND substr(%s, 9, 2) = '29'"
            " AND NOT (CAST(substr(%s, 1, 4) AS INTEGER) %% 4 = 0"
            " AND (CAST(substr(%s, 1, 4) AS INTEGER) %% 100 != 0"
            " OR CAST(substr(%s, 1, 4) AS INTEGER) %% 400 = 0))))"
            % ((field, field, self._CANONICAL_TS_GLOB)
               + (field,) * 14)
            for field in fields)
        row = self.conn.execute(
            "SELECT 1 FROM incidents WHERE %s LIMIT 1"
            % where).fetchone()
        if row is not None:
            self._repair_legacy_timestamps()
            return
        row = self.conn.execute(
            "SELECT 1 FROM incidents WHERE author IS NULL"
            " AND target_chat IS NOT NULL LIMIT 1").fetchone()
        if row is not None:
            self._repair_legacy_timestamps()
            return
        rows = self.conn.execute(
            "SELECT stage, red_at, detected_at, owner_ack_at,"
            " next_action_due FROM incidents"
            " WHERE status = 'open'"
            " AND next_action_due IS NOT NULL").fetchall()
        for row in rows:
            due = _parse_iso(row["next_action_due"])
            if due is None:
                continue  # probe (a) territory, already cleared
            stage = row["stage"]
            if stage in ("send", "resend", "escalate", "takeover") \
                    and row["red_at"] != row["detected_at"]:
                offset = self._STAGE_DUE_OFFSETS[stage]
                anchor = _parse_iso(row["red_at"])
                if anchor is not None and due == anchor \
                        + timedelta(seconds=offset):
                    self._repair_legacy_timestamps()
                    return
            elif stage == "remind" and row["owner_ack_at"]:
                for base in (row["red_at"], row["detected_at"]):
                    anchor = _parse_iso(base)
                    if anchor is not None and due == anchor \
                            + timedelta(seconds=600):
                        self._repair_legacy_timestamps()
                        return
            elif stage == "backup" \
                    and row["red_at"] != row["detected_at"]:
                # Round-6 N5: only the legacy anchor (red_at +
                # 300, pre-ruling) marks a backup row as legacy;
                # any other past due is a live row awaiting its
                # tick and must not be reset by an open.
                anchor = _parse_iso(row["red_at"])
                if anchor is not None and due == anchor \
                        + timedelta(seconds=300):
                    self._repair_legacy_timestamps()
                    return

    def _migrate_attempt_unique(self):
        """Fix B10 migration: rebuild `incidents` when its UNIQUE
        dedupe index still lacks `attempt` (pre-fix databases).

        Round-5 minor: the index check itself now runs inside
        the BEGIN IMMEDIATE transaction - it used to sit outside
        it, so two concurrent first-opens could both pass the
        check and then race the rebuild."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            indexes = self.conn.execute(
                "PRAGMA index_list('incidents')").fetchall()
            rebuild = False
            for index in indexes:
                if not index["unique"]:
                    continue
                cols = [row["name"] for row in self.conn.execute(
                    "PRAGMA index_info('%s')"
                    % index["name"]).fetchall()]
                if cols == _OLD_DEDUPE_COLS:
                    rebuild = True
                    break
            if not rebuild:
                self.conn.rollback()
                return
            cols = [row["name"] for row in self.conn.execute(
                "PRAGMA table_info('incidents')").fetchall()]
            collist = ", ".join(cols)
            self.conn.execute(
                "ALTER TABLE incidents RENAME TO incidents_old")
            self.conn.execute(INCIDENTS_SQL)
            self.conn.execute(
                "INSERT INTO incidents (%s) SELECT %s FROM"
                " incidents_old" % (collist, collist))
            self.conn.execute("DROP TABLE incidents_old")
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def _migrate_pending_tables(self):
        """Structural round: migrate legacy `pending_receipts` and
        `pending_acks` rows into `provisional_judgements` and drop
        the legacy tables.

        The migration is 1:1 and atomic, carries payload and pass
        count (no row gets a fresh bound, none is dropped), and runs
        on every open but is a no-op once the legacy tables are gone."""
        tables = {
            row["name"]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master"
                " WHERE type='table'"
                " AND name IN ('pending_receipts','pending_acks')"
            ).fetchall()
        }
        if not tables:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            now = now_ts()
            if "pending_receipts" in tables:
                rows = self.conn.execute(
                    "SELECT incident_id, at, passes FROM pending_receipts"
                ).fetchall()
                for row in rows:
                    self._insert_provisional(
                        row["incident_id"],
                        "receipt",
                        {"at": row["at"]},
                        ["delivery"],
                        passes=row["passes"],
                        now=now,
                    )
            if "pending_acks" in tables:
                rows = self.conn.execute(
                    "SELECT incident_id, entry, passes FROM pending_acks"
                ).fetchall()
                for row in rows:
                    try:
                        payload = json.loads(row["entry"])
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    self._insert_provisional(
                        row["incident_id"],
                        "ack",
                        payload,
                        ["sent_at", "receipt"],
                        passes=row["passes"],
                        now=now,
                    )
            self.conn.execute("DROP TABLE IF EXISTS pending_receipts")
            self.conn.execute("DROP TABLE IF EXISTS pending_acks")
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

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

        Supersede (fixes B8, M17): only inside one lineage, keyed on
        (repo, PR, SHA, source, check name, run_id). A later attempt
        supersedes an earlier open attempt of the same run; for
        check_run (attempt is always 0 and a re-run inside one suite
        mints a new check_run id) a later red_at from the same app in
        the same suite supersedes. An independent run (different
        run_id) never supersedes, and a late-arriving older attempt is
        born superseded when a later attempt is already open.
        """
        # Fix B9: timestamps are normalized at ingest; an
        # unparseable one is rejected, never stored verbatim.
        for field in ("red_at", "detected_at"):
            if inc.get(field) is not None:
                normalized = normalize_ts(inc[field])
                if normalized is None:
                    raise ValueError("bad %s: %r" % (field, inc[field]))
                inc[field] = normalized
        iid = inc.get("id") or incident_id(
            inc["repo_id"], inc["pr"], inc["sha"], inc["source"],
            inc["check_name"], inc["provider_id"], inc["run_id"], inc["attempt"])
        existing = self.get_incident(iid)
        if existing is not None:
            return existing, False
        cur = self.conn.execute(
            "SELECT * FROM incidents WHERE repo_id = ? AND pr_number = ?"
            " AND head_sha = ? AND source_type = ? AND check_name = ?"
            " AND provider_id = ? AND run_id = ? AND attempt = ?",
            (inc["repo_id"], inc["pr"], inc["sha"], inc["source"],
             inc["check_name"], inc["provider_id"], inc["run_id"],
             inc["attempt"]))
        existing = self._row(cur.fetchone())
        if existing is not None:
            return existing, False
        # Fix M-A (round 2): the lineage read, the born-superseded
        # decision, the INSERT and the supersede updates run under
        # BEGIN IMMEDIATE. The old check-then-insert let two lanes
        # arriving together both see an empty lineage and both
        # insert `open` (the supersede race).
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            return self._insert_in_lineage(inc, iid)
        except Exception:
            self.conn.rollback()
            raise

    def _insert_in_lineage(self, inc, iid):
        """The transactional half of insert_incident (fix M-A):
        runs with the write lock held; commits before returning."""
        # Fix RB1 (round 2): lineage rows become plain dicts here.
        # _later_in_lineage reads keys a sqlite3.Row does not have
        # (it has source_type, not source, and no .get); passing the
        # raw Row raised IndexError on a second provider's red and
        # crash-looped the poller.
        lineage = [dict(row) for row in self.conn.execute(
            "SELECT * FROM incidents WHERE repo_id = ? AND pr_number = ?"
            " AND head_sha = ? AND source_type = ? AND check_name = ?"
            " AND run_id = ? AND status IN ('open', 'acked')",
            (inc["repo_id"], inc["pr"], inc["sha"], inc["source"],
             inc["check_name"], inc["run_id"])).fetchall()]
        born_superseded_by = None
        supersede_ids = []
        for old in lineage:
            if self._later_in_lineage(inc, old):
                supersede_ids.append(old["id"])
            elif self._later_in_lineage(old, inc):
                born_superseded_by = old["id"]
        try:
            self.conn.execute(
                "INSERT INTO incidents (id, repo_id, repo, pr_number,"
                " head_sha, source_type, check_name, provider_id, run_id,"
                " attempt, app_id, conclusion, author, target_chat, url,"
                " red_at, detected_at, status, stage, next_action_due)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                " ?, ?, 'send', ?)",
                (iid, inc["repo_id"], inc.get("repo"), inc["pr"],
                 inc["sha"], inc["source"], inc["check_name"],
                 inc["provider_id"], inc["run_id"], inc["attempt"],
                 inc.get("app_id"), inc.get("conclusion"),
                 inc.get("author"), inc.get("target_chat"), inc.get("url"),
                 inc.get("red_at"), inc.get("detected_at"),
                 "superseded" if born_superseded_by else "open",
                 None if born_superseded_by else inc.get("detected_at")))
            # Draft section 5: incident and first delivery row in one
            # transaction.
            self.conn.execute(
                "INSERT INTO deliveries (incident_id, kind, at, detail)"
                " VALUES (?, 'created', ?, NULL)",
                (iid, inc.get("detected_at")))
            if born_superseded_by:
                self.conn.execute(
                    "UPDATE incidents SET superseded_by = ? WHERE id = ?",
                    (born_superseded_by, iid))
            for old_id in supersede_ids:
                self.conn.execute(
                    "UPDATE incidents SET status = 'superseded',"
                    " superseded_by = ?, next_action_due = NULL"
                    " WHERE id = ?", (iid, old_id))
            self.conn.commit()
        except sqlite3.IntegrityError:
            # Fix M1: a concurrent lane inserted the same incident
            # first; that is a duplicate, not an error.
            self.conn.rollback()
            existing = self.get_incident(iid)
            if existing is not None:
                return existing, False
            raise
        return self.get_incident(iid), True

    @staticmethod
    def _later_in_lineage(new, old):
        """True when event/row `new` supersedes row `old` inside one
        lineage (same run_id is enforced by the caller's query).

        Fix RB1 (round 2): both arguments are plain dicts. The event
        dict carries `source`, a stored row carries `source_type`;
        either key is accepted, never a sqlite3.Row."""
        if new["attempt"] != old["attempt"]:
            return new["attempt"] > old["attempt"]
        if (new.get("source_type") or new.get("source")) == "check_run" \
                and new["provider_id"] != old["provider_id"] \
                and new.get("app_id") is not None \
                and new.get("app_id") == old["app_id"]:
            if (new.get("red_at") or "") != (old["red_at"] or ""):
                return (new.get("red_at") or "") > (old["red_at"] or "")
            # Round-5 minor: an exact red_at tie used to make
            # supersede depend on arrival order - the same two
            # events replayed in the other order kept the other
            # row. The provider id breaks the tie
            # deterministically, so both orders agree.
            return str(new["provider_id"]) > str(old["provider_id"])
        return False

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
        """Record a delivery row. Returns True when a row was
        recorded, False when an identical receipt was already
        on file (round-7 R7-m3: the bridge intake summary
        counts recordings, not replays)."""
        if kind == "receipt":
            # Round-5 minor: receipt rows were never deduped -
            # the outbox replay paths (rotation, legacy cursor)
            # re-applied the same receipt and the deliveries
            # table grew a copy each time. An identical receipt
            # (same incident, time and detail) is recorded once.
            cur = self.conn.execute(
                "SELECT 1 FROM deliveries WHERE incident_id = ?"
                " AND kind = 'receipt' AND at IS ? AND detail IS ?"
                " LIMIT 1", (iid, at, detail))
            if cur.fetchone() is not None:
                return False
        self.conn.execute(
            "INSERT INTO deliveries (incident_id, kind, at, detail)"
            " VALUES (?, ?, ?, ?)", (iid, kind, at, detail))
        self.conn.commit()
        return True

    def add_pending_receipt(self, iid, at):
        """Round-7 S2-R7-2 (coordinator ruling 2026-12-06:
        non-final skip, bounded): hold a well-formed bridge
        receipt that has no attested delivery row YET as
        pending. A pending receipt is NOT a delivery row: it
        satisfies no gate, stamps no sent_at, and is re-checked
        by the engine on later consume passes
        (engine._attest_pending_receipts)."""
        self.conn.execute(
            "INSERT OR IGNORE INTO pending_receipts"
            " (incident_id, at, passes) VALUES (?, ?, 0)",
            (iid, at))
        self.conn.commit()

    def list_pending_receipts(self):
        cur = self.conn.execute(
            "SELECT incident_id, at, passes FROM pending_receipts"
            " ORDER BY incident_id, at")
        return cur.fetchall()

    def drop_pending_receipt(self, iid, at):
        self.conn.execute(
            "DELETE FROM pending_receipts"
            " WHERE incident_id = ? AND at = ?", (iid, at))
        self.conn.commit()

    def clear_pending_receipts(self, iid):
        """Drop every pending receipt for an incident: once one
        receipt is on file, the rest are moot (the ACK gate is
        existence-based)."""
        self.conn.execute(
            "DELETE FROM pending_receipts WHERE incident_id = ?",
            (iid,))
        self.conn.commit()

    def age_pending_receipt(self, iid, at):
        """Count one more consume pass against a pending
        receipt and return its new pass count (the engine
        expires it past its bound, uncounted)."""
        self.conn.execute(
            "UPDATE pending_receipts SET passes = passes + 1"
            " WHERE incident_id = ? AND at = ?", (iid, at))
        self.conn.commit()
        cur = self.conn.execute(
            "SELECT passes FROM pending_receipts"
            " WHERE incident_id = ? AND at = ?", (iid, at))
        row = cur.fetchone()
        return row["passes"] if row is not None else 0

    def add_pending_ack(self, iid, entry_json):
        """Round-8 RT8-1: hold a genuine ACK that was judged
        before any sent_at existed (the send-then-crash
        window: the author's reply can reach the outbox before
        the retry tick re-sends and stamps sent_at). The entry
        is stored verbatim and re-judged by the engine on later
        consume passes (engine._rejudge_pending_acks); while
        pending it closes nothing and counts nowhere. An
        identical entry pends once (UNIQUE incident_id+entry).
        """
        self.conn.execute(
            "INSERT OR IGNORE INTO pending_acks"
            " (incident_id, entry, passes) VALUES (?, ?, 0)",
            (iid, entry_json))
        self.conn.commit()

    def list_pending_acks(self):
        cur = self.conn.execute(
            "SELECT id, incident_id, entry, passes"
            " FROM pending_acks ORDER BY id")
        return cur.fetchall()

    def drop_pending_ack(self, row_id):
        self.conn.execute(
            "DELETE FROM pending_acks WHERE id = ?", (row_id,))
        self.conn.commit()

    def age_pending_ack(self, row_id):
        """Count one more consume pass against a pending ACK
        and return its new pass count (the engine expires it
        past its bound, uncounted - the same discipline as
        pending receipts)."""
        self.conn.execute(
            "UPDATE pending_acks SET passes = passes + 1"
            " WHERE id = ?", (row_id,))
        self.conn.commit()
        cur = self.conn.execute(
            "SELECT passes FROM pending_acks WHERE id = ?",
            (row_id,))
        row = cur.fetchone()
        return row["passes"] if row is not None else 0

    def _insert_provisional(self, iid, kind, payload, missing, *,
                            passes=0, now=None):
        """Insert a `provisional_judgements` row (INSERT OR IGNORE on
        the UNIQUE key) without committing."""
        canonical_json = json.dumps(payload, sort_keys=True)
        digest = hashlib.sha256(
            (kind + "\n" + iid + "\n" + canonical_json).encode("utf-8")
        ).hexdigest()
        ts = now if now is not None else now_ts()
        return self.conn.execute(
            "INSERT OR IGNORE INTO provisional_judgements"
            " (incident_id, kind, payload, payload_digest, missing,"
            " state, passes, created_at, last_judged)"
            " VALUES (?, ?, ?, ?, ?, 'waiting', ?, ?, ?)",
            (iid, kind, canonical_json, digest,
             json.dumps(list(missing)), passes, ts, ts),
        )

    def add_provisional(self, iid, kind, payload, missing):
        """Structural round: record a provisional judgement in
        `provisional_judgements`. Return True if inserted, False when
        the UNIQUE key already existed (a replay never creates a second
        row and never resets the age of an existing one)."""
        cur = self._insert_provisional(iid, kind, payload, missing)
        self.conn.commit()
        return cur.rowcount > 0

    def list_provisional(self, kind=None, state=None):
        """Return provisional judgement rows ordered by id, optionally
        filtered by kind and/or state."""
        clauses = []
        params = []
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if state is not None:
            clauses.append("state = ?")
            params.append(state)
        sql = "SELECT * FROM provisional_judgements"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        return self.conn.execute(sql, params).fetchall()

    def drop_provisional(self, row_id):
        """Delete a provisional judgement row by id."""
        self.conn.execute(
            "DELETE FROM provisional_judgements WHERE id = ?",
            (row_id,),
        )
        self.conn.commit()

    def update_provisional_missing(self, row_id, missing):
        """Update the missing-evidence list and last_judged timestamp
        for a provisional judgement row."""
        self.conn.execute(
            "UPDATE provisional_judgements"
            " SET missing = ?, last_judged = ? WHERE id = ?",
            (json.dumps(list(missing)), now_ts(), row_id),
        )
        self.conn.commit()

    def age_provisional(self, row_id):
        """Increment passes on a waiting provisional judgement and
        return the new count, or None when the row is gone or not
        waiting (unresolved rows never age)."""
        self.conn.execute(
            "UPDATE provisional_judgements"
            " SET passes = passes + 1, last_judged = ?"
            " WHERE id = ? AND state = 'waiting'",
            (now_ts(), row_id),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT passes FROM provisional_judgements"
            " WHERE id = ? AND state = 'waiting'",
            (row_id,),
        ).fetchone()
        return row["passes"] if row is not None else None

    def transition_provisional(self, row_id):
        """Transition a waiting provisional judgement to 'unresolved'
        (expiry is a transition, not a judgement: nothing is counted,
        nothing is dropped)."""
        self.conn.execute(
            "UPDATE provisional_judgements SET state = 'unresolved'"
            " WHERE id = ? AND state = 'waiting'",
            (row_id,),
        )
        self.conn.commit()

    def count_provisional(self, state=None):
        """Return the number of provisional judgement rows, optionally
        filtered by state."""
        if state is not None:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM provisional_judgements"
                " WHERE state = ?",
                (state,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM provisional_judgements"
            ).fetchone()
        return int(row[0])

    def attest_provisional_receipt(self, row_id, iid, at):
        """Structural round: atomically resolve one provisional receipt
        row. The judgement effect and the provisional row's deletion
        commit together or not at all."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if not self.has_attested_delivery(iid):
                self.conn.rollback()
                return "no_delivery"
            existing = self.conn.execute(
                "SELECT 1 FROM deliveries"
                " WHERE incident_id = ? AND kind = 'receipt'"
                " AND at IS ? AND detail IS NULL LIMIT 1",
                (iid, at),
            ).fetchone()
            if existing is not None:
                self.conn.execute(
                    "DELETE FROM provisional_judgements WHERE id = ?",
                    (row_id,),
                )
                self.conn.commit()
                return "already"
            self.conn.execute(
                "INSERT INTO deliveries (incident_id, kind, at, detail)"
                " VALUES (?, 'receipt', ?, NULL)",
                (iid, at),
            )
            self.conn.execute(
                "DELETE FROM provisional_judgements WHERE id = ?",
                (row_id,),
            )
            self.conn.commit()
            return "recorded"
        except Exception:
            self.conn.rollback()
            raise

    def record_ack(self, iid, *, text, chat_id, sender_id, sender_verified,
                   msg_ts, replied_to_id=None):
        """Apply the five-condition ACK match rule (draft section 3).

        Returns (accepted, reason). Every attempt is logged in acks.
        On a match, owner_ack_at is the message timestamp and the
        delivery obligation closes; the post-ACK reminder is scheduled.
        """
        # Round-3 minor: non-bindable field types (a dict chat_id
        # from a malformed bridge entry) used to raise
        # sqlite3.ProgrammingError out of the acks INSERT - the
        # attempt was never logged, and a direct caller saw a
        # raise instead of (False, reason). A repr is bound for
        # storage and comparison instead; a repr never equals a
        # real chat or author, so the verdict is unchanged.
        def bindable(value):
            if value is None or isinstance(value, (str, int, float)):
                return value
            return repr(value)

        chat_id = bindable(chat_id)
        sender_id = bindable(sender_id)
        msg_ts = bindable(msg_ts)
        replied_to_id = bindable(replied_to_id)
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

        def same_id(a, b):
            # Round-5 minor: the chat/sender comparisons used to
            # be strict ==, so a numeric id from one lane never
            # matched the stored string form (or the reverse).
            # When both sides are set, compare string forms too.
            # Round-6 n9: the string coercion is int<->str ONLY -
            # the old form also matched across unrelated types
            # (True vs "True", 42.0 vs "42.0"), which can make a
            # wrong sender or chat compare equal.
            if a is None or b is None:
                return a == b
            if a == b:
                return True
            if isinstance(a, bool) or isinstance(b, bool):
                return False
            if isinstance(a, (int, str)) \
                    and isinstance(b, (int, str)):
                return str(a) == str(b)
            return False

        if inc is None:
            return done("invalid", "unknown incident")
        if not isinstance(text, str) or text.strip() != "ACK " + iid:
            return done("invalid", "text mismatch")
        if not same_id(chat_id, inc["target_chat"]):
            return done("invalid", "wrong chat")
        if not sender_verified or inc["author"] is None \
                or not same_id(sender_id, inc["author"]):
            return done("invalid", "sender is not the verified author")
        # Fix (minor): timestamps compare as datetimes, never as
        # strings; fractional/offset forms are normalized first, and
        # a bad msg_ts is logged like every other attempt.
        # Round-5 (coordinator ACK gate call 2026-12-06 + fix
        # M-K): an ACK in the SAME second as sent_at is accepted
        # (the old strict > rejected genuine same-second ACKs),
        # and a stored sent_at that does not parse is treated as
        # unset instead of raising out of record_ack (fix B3: a
        # malformed receipt timestamp used to poison sent_at and
        # wedge every later ACK behind a ValueError).
        msg_ts = normalize_ts(msg_ts)
        sent_dt = _parse_iso(inc["sent_at"]) if inc["sent_at"] \
            else None
        # Structural round (Sol Q1 ruling + coordinator ruling on
        # S2-R10-1, 2026-12-06): a bridge receipt's `at` is the
        # bridge-verified delivery time; the engine corroborates a
        # receipt by delivery-row existence, never by its own stamp
        # alone, because the stamp is written after send and is
        # exactly what the send-then-crash window loses. Therefore
        # when a receipt is on file the bar is the earliest attested
        # receipt time ALONE and the stamp serves only the delivery
        # half of the gate (a parseable stamp must exist); only
        # bridge-attested delivery timestamps lower the bar; engine
        # stamps never do. Whether a "not after" rejection judged
        # against this bar is FINAL is the caller's concern
        # (engine._ack_not_yet_final): an earlier receipt can still
        # arrive and lower the bar further, so this function only
        # reports the verdict against current evidence.
        receipt_at = self.delivery_time_any(iid, "receipt")
        receipt_dt = _parse_iso(receipt_at) if receipt_at else None
        if msg_ts is None or sent_dt is None:
            return done("invalid", "ack not after sent_at")
        if receipt_dt is None:
            return done("invalid", "no bridge receipt on file")
        if parse_ts(msg_ts) < receipt_dt:
            return done("invalid", "ack not after sent_at")
        if inc["status"] != "open" or inc["green_at"] or inc["superseded_by"]:
            return done("late", "incident no longer open")
        remind_due = fmt_ts(parse_ts(msg_ts) + timedelta(seconds=600))
        # Fix (minor): first matching reply wins — the status flip is
        # conditional, so a concurrent duplicate ACK loses the race.
        # Round-5 minor: the flip and the acks-row insert now
        # commit or roll back TOGETHER - a transient failure of
        # the insert used to leave the flip uncommitted on this
        # connection, to be committed by a later unrelated write
        # with no acks row (a phantom acked state).
        try:
            cur = self.conn.execute(
                "UPDATE incidents SET owner_ack_at = ?, status = 'acked',"
                " stage = 'remind', next_action_due = ?"
                " WHERE id = ? AND status = 'open'",
                (msg_ts, remind_due, iid))
            if cur.rowcount != 1:
                self.conn.rollback()
                return done("late", "incident no longer open")
            return done("accepted", "ok")
        except Exception:
            self.conn.rollback()
            raise

    def mark_green(self, *, repo_id, pr, sha, check_name, green_at,
                   source=None, run_id=None, attempt=None, app_id=None,
                   provider_id=None):
        """Close open incidents for a check that went green (draft section 5).

        Fix B2: the green must match the incident's full lineage
        (source, run, attempt, app) — a green from another source,
        another run or another app never closes this incident. For
        check_run the provider id is per-instance (a re-run mints a
        new one), so lineage there is the suite (run_id) plus the app.

        Fix RB4 (round 2): for status the run_id and attempt are
        always 0, so the provider id is the only lineage key — a
        status green now matches provider_id exactly and can no
        longer close every provider's incident for the same context.
        Fix N4 (round 2): a green carrying a known app_id no longer
        closes a row whose app_id is unknown. Attempt semantics
        (round-2 N1, claim amended): a green closes its own attempt
        and any OLDER open attempt in the lineage — the check passes
        now, so the older incident is moot — never a later attempt.
        Fix M-K (round 2): the close is one conditional UPDATE; the
        notice row is queued only when this call actually flipped
        the row, so concurrent greens cannot double-queue it.
        Returns the list of incidents closed. One that was never sent
        is self_resolved and queues a summary_notice row; one that was
        sent is resolved and queues a resolved_notice row (fix M8:
        the engine's delivery consumer emits both).
        """
        cur = self.conn.execute(
            "SELECT * FROM incidents WHERE repo_id = ? AND pr_number = ?"
            " AND head_sha = ? AND check_name = ?"
            " AND status IN ('open', 'acked') AND green_at IS NULL",
            (repo_id, pr, sha, check_name))
        closed = []
        for row in cur.fetchall():
            if source is not None and row["source_type"] != source:
                continue
            if run_id is not None and row["run_id"] != run_id:
                continue
            if attempt is not None and row["attempt"] > attempt:
                continue
            if provider_id is not None \
                    and row["source_type"] == "status" \
                    and row["provider_id"] != provider_id:
                continue  # fix RB4: another provider's green
            if app_id is not None and row["app_id"] != app_id:
                continue  # fix N4: unknown-app rows no longer match
            # Round-3 minor (documented asymmetry, deliberate): an
            # app-LESS green still closes a known app's row. The
            # reverse of N4 is NOT applied: lanes that carry no app
            # identity at all (status and suite-level events, and
            # payloads where GitHub omits the app) must still be
            # able to resolve the incident, while a green that
            # positively asserts the WRONG app (N4) is the
            # dangerous direction and stays blocked.
            if row["red_at"] and _ts_before(green_at, row["red_at"]):
                continue  # a green predating its red closes nothing
            # Round-5 minor: "was it delivered" used to read
            # sent_at alone, so an incident delivered before its
            # sent_at stamp landed (the round-4 B1 crash window:
            # a bridge receipt on file, sent_at still None) was
            # misclassified self_resolved with a summary notice
            # instead of resolved with a resolved notice. A
            # receipt on file, or a successful (not undeliverable)
            # send/resend delivery row, is delivery too.
            delivered = bool(row["sent_at"]) \
                or self.delivery_exists(row["id"], "receipt") \
                or self._has_successful_send(row["id"])
            status = "resolved" if delivered else "self_resolved"
            cur = self.conn.execute(
                "UPDATE incidents SET green_at = ?, status = ?,"
                " next_action_due = NULL WHERE id = ?"
                " AND status IN ('open', 'acked') AND green_at IS NULL",
                (green_at, status, row["id"]))
            if cur.rowcount != 1:
                continue  # fix M-K: a concurrent green flipped it
            kind = "resolved_notice" if delivered else "summary_notice"
            self.conn.execute(
                "INSERT INTO deliveries (incident_id, kind, at, detail)"
                " VALUES (?, ?, ?, NULL)", (row["id"], kind, green_at))
            closed.append(self.get_incident(row["id"]))
        self.conn.commit()
        return closed

    def delivery_exists(self, iid, kind):
        cur = self.conn.execute(
            "SELECT 1 FROM deliveries WHERE incident_id = ? AND kind = ?"
            " LIMIT 1", (iid, kind))
        return cur.fetchone() is not None

    def _has_successful_send(self, iid):
        """True when a send/resend delivery row exists that is
        not an ':undeliverable' audit row (round-5 minor, the
        mark_green delivery classification)."""
        cur = self.conn.execute(
            "SELECT 1 FROM deliveries WHERE incident_id = ?"
            " AND kind IN ('send', 'resend')"
            " AND (detail IS NULL OR detail NOT LIKE"
            " '%:undeliverable') LIMIT 1", (iid,))
        return cur.fetchone() is not None

    def has_attested_delivery(self, iid):
        """True when a real delivery firing exists for the
        incident: a delivery row for a ladder stage that is not
        an ':undeliverable' audit row (round-6 N2). A bridge
        receipt counts as proof of delivery only when it
        corresponds to such a row - the engine records one for
        every send its sender accepted, so a receipt with no
        delivery row behind it attests nothing."""
        cur = self.conn.execute(
            "SELECT 1 FROM deliveries WHERE incident_id = ?"
            " AND kind IN ('send', 'resend', 'escalate',"
            " 'takeover', 'backup', 'remind')"
            " AND (detail IS NULL OR detail NOT LIKE"
            " '%:undeliverable') LIMIT 1", (iid,))
        return cur.fetchone() is not None

    def delivery_time_any(self, iid, kind):
        """The earliest `at` recorded for a delivery kind, any
        detail (round-5 minor: the engine's receipt stamp used
        delivery_time_for with detail=None, which matches only
        NULL-detail rows - a receipt recorded WITH a detail was
        invisible to the stamp while record_ack's receipt gate
        accepted it, so the two disagreed).

        Round-6 n6: the earliest is picked by PARSED time, not
        string MIN - a fractional-second stamp sorts before a
        whole-second one lexicographically ("...00.500Z" <
        "...00Z") although it is later. Unparseable stamps
        sort last; intake writes canonical stamps, so this is
        latent hardening for rows written directly."""
        cur = self.conn.execute(
            "SELECT at FROM deliveries"
            " WHERE incident_id = ? AND kind = ?", (iid, kind))
        stamps = [row["at"] for row in cur.fetchall()]
        if not stamps:
            return None
        epoch = datetime.min.replace(tzinfo=timezone.utc)

        def stamp_key(stamp):
            parsed = _parse_iso(stamp)
            return (parsed is None, parsed or epoch)

        return min(stamps, key=stamp_key)

    def delivery_exists_for(self, iid, kind, detail):
        """Idempotency check for one scheduled stage firing (fix M6):
        the key is (incident, kind, due timestamp), so a repeating
        stage like backup can still fire for each new due time."""
        cur = self.conn.execute(
            "SELECT 1 FROM deliveries WHERE incident_id = ? AND kind = ?"
            " AND detail = ? LIMIT 1", (iid, kind, detail))
        return cur.fetchone() is not None

    def delivery_time_for(self, iid, kind, detail):
        """The `at` of the earliest matching delivery row, or None
        (fix M7, round 4). detail=None matches rows whose detail
        IS NULL (e.g. bridge receipt rows)."""
        if detail is None:
            cur = self.conn.execute(
                "SELECT at FROM deliveries WHERE incident_id = ?"
                " AND kind = ? AND detail IS NULL ORDER BY id"
                " LIMIT 1", (iid, kind))
        else:
            cur = self.conn.execute(
                "SELECT at FROM deliveries WHERE incident_id = ?"
                " AND kind = ? AND detail = ? ORDER BY id LIMIT 1",
                (iid, kind, detail))
        row = cur.fetchone()
        return row["at"] if row is not None else None

    def pending_notices(self):
        """Delivery rows queued by mark_green, not yet emitted (M8).

        Round-5 minor: rows marked 'undeliverable' are pending
        too - the old code marked them emitted permanently, so
        when a registration later appeared the owed resolution
        notice was never retried. The engine re-attempts them
        each tick and overwrites the marker on success."""
        cur = self.conn.execute(
            "SELECT * FROM deliveries WHERE kind IN"
            " ('resolved_notice', 'summary_notice')"
            " AND (detail IS NULL OR detail = 'undeliverable')"
            " ORDER BY id")
        return [dict(r) for r in cur.fetchall()]

    def mark_notice_emitted(self, delivery_id, detail="emitted"):
        self.conn.execute(
            "UPDATE deliveries SET detail = ? WHERE id = ?",
            (detail, delivery_id))
        self.conn.commit()

    def record_takeover(self, iid, at, by=None):
        """A real coordinator takeover (fix M15): an explicit event,
        never stamped by the escalation clock and never an author ACK.
        Stops the escalation ladder for this incident."""
        if not by:
            # Fix N5 (round 2): a takeover without an actor is not a
            # takeover; the engine CLI requires --by.
            raise ValueError("record_takeover requires 'by'")
        inc = self.get_incident(iid)
        if inc is None or inc["status"] not in ("open", "acked"):
            return None
        self.conn.execute(
            "UPDATE incidents SET takeover_at = ?, status = 'taken_over',"
            " stage = 'done', next_action_due = NULL WHERE id = ?",
            (at, iid))
        self.conn.execute(
            "INSERT INTO deliveries (incident_id, kind, at, detail)"
            " VALUES (?, 'takeover', ?, ?)", (iid, at, by))
        self.conn.commit()
        return self.get_incident(iid)

    def add_investigation(self, repo_id, opened_at, range_start,
                          range_end, reason):
        self.conn.execute(
            "INSERT INTO investigations (repo_id, opened_at,"
            " range_start, range_end, reason) VALUES (?, ?, ?, ?, ?)",
            (repo_id, opened_at, range_start, range_end, reason))
        self.conn.commit()

    def list_investigations(self):
        cur = self.conn.execute("SELECT * FROM investigations ORDER BY id")
        return [dict(r) for r in cur.fetchall()]

    def prune_rate_log(self, before_ts):
        """Fix (minor): rate_log only feeds the 60-minute window;
        prune rows older than the cutoff so it cannot grow forever."""
        self.conn.execute("DELETE FROM rate_log WHERE at <= ?",
                          (before_ts,))
        self.conn.commit()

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

    # Ladder due offsets per stage, mirroring engine.NEXT_DUE
    # semantics: when the stage itself fires, relative to
    # detected_at.
    _STAGE_DUE_OFFSETS = {"send": 0, "resend": 30, "escalate": 60,
                          "takeover": 120, "backup": 300,
                          "remind": 600}

    def _repair_legacy_timestamps(self):
        """Fix N9 (round 2): rows written before the B9 ingest-time
        normalization can hold unparseable timestamps that crash
        every later parse of the row. At open, normalize what
        parses; for what does not: detected_at falls back to
        red_at, then to now; red_at falls back to detected_at;
        sent_at / owner_ack_at / takeover_at / green_at become
        None; an open incident's unparseable next_action_due is
        recomputed as detected_at + the stage's ladder offset.

        Round-6 m14: the repair runs under BEGIN IMMEDIATE -
        it used to be a full unlocked read-modify-write, so two
        openers could interleave their scans and writes."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._repair_legacy_timestamps_locked()
        except Exception:
            self.conn.rollback()
            raise
        self.conn.commit()

    def _repair_legacy_timestamps_locked(self):
        rows = self.conn.execute("SELECT * FROM incidents").fetchall()
        for row in rows:
            updates = {}
            detected = normalize_ts(row["detected_at"]) \
                if row["detected_at"] else None
            red = normalize_ts(row["red_at"]) if row["red_at"] else None
            if detected is None:
                detected = red or now_ts()
            if red is None:
                red = detected
            if row["detected_at"] != detected:
                updates["detected_at"] = detected
            if row["red_at"] != red:
                updates["red_at"] = red
            for field in ("sent_at", "owner_ack_at", "takeover_at",
                          "green_at"):
                value = normalize_ts(row[field]) if row[field] else None
                if row[field] != value:
                    updates[field] = value
            if row["author"] is None and row["target_chat"] is not None:
                # Round-5 minor: a (no author, chat set) row is
                # inconsistent - intake only ever stores the pair
                # from one lookup - and is never repaired by the
                # engine's re-resolution, which keys on the
                # author being unknown. The chat cannot be
                # trusted without its author; clear it.
                updates["target_chat"] = None
            if row["status"] in ("open", "acked") \
                    and row["next_action_due"] is not None:
                due = normalize_ts(row["next_action_due"])
                if due is None:
                    if row["stage"] == "remind":
                        # Round-4 minor: the remind offset runs
                        # from owner_ack_at (engine._advance),
                        # not detected_at - the old anchor could
                        # fire a remind before the ACK that
                        # schedules it was even possible.
                        ack_at = normalize_ts(row["owner_ack_at"]) \
                            if row["owner_ack_at"] else None
                        due = fmt_ts(parse_ts(ack_at or detected)
                                     + timedelta(seconds=600))
                    elif row["stage"] == "backup":
                        # Round-4 minor: backup repeats every
                        # 300s from its last firing; anchoring an
                        # old row to detected_at + 300 lands the
                        # due in the distant past (an immediate
                        # backup storm at first tick). One
                        # interval from the repair itself.
                        due = fmt_ts(parse_ts(now_ts())
                                     + timedelta(seconds=300))
                    else:
                        offset = self._STAGE_DUE_OFFSETS.get(
                            row["stage"], 0)
                        due = fmt_ts(parse_ts(detected)
                                     + timedelta(seconds=offset))
                elif row["status"] == "open" and red != detected \
                        and row["stage"] in (
                            "send", "resend", "escalate", "takeover"):
                    # Round-3 minor (N9 partial): a PARSEABLE due
                    # anchored to red_at (pre-ruling rows) fires
                    # early by the detection lag. When the due is
                    # exactly the red-anchored ladder value,
                    # re-anchor it to detected_at (ruling 1).
                    offset = self._STAGE_DUE_OFFSETS.get(
                        row["stage"], 0)
                    if due == fmt_ts(parse_ts(red)
                                     + timedelta(seconds=offset)):
                        due = fmt_ts(parse_ts(detected)
                                     + timedelta(seconds=offset))
                elif row["status"] == "open" \
                        and row["stage"] == "remind" \
                        and row["owner_ack_at"]:
                    # Round-5 minor: the exact-anchor re-anchor
                    # above never covered remind - a parseable
                    # remind due anchored exactly to red_at or
                    # detected_at + 600 kept the wrong anchor.
                    # Remind runs from the ACK: re-anchor an
                    # exact match to owner_ack_at + 600.
                    ack_at = normalize_ts(row["owner_ack_at"])
                    if ack_at:
                        for anchor in (red, detected):
                            if due == fmt_ts(
                                    parse_ts(anchor)
                                    + timedelta(seconds=600)):
                                due = fmt_ts(
                                    parse_ts(ack_at)
                                    + timedelta(seconds=600))
                                break
                elif row["status"] == "open" \
                        and row["stage"] == "backup" \
                        and red != detected \
                        and due == fmt_ts(parse_ts(red)
                                           + timedelta(seconds=300)):
                    # Round-5 minor: a parseable backup due in
                    # the past was never reset (only the
                    # unparseable branch was), so the first tick
                    # after the repair fired a backup storm.
                    # One interval from the repair itself, like
                    # the unparseable case.
                    # Round-6 N5: this reset now applies ONLY
                    # to the legacy anchor (red_at + 300 with
                    # red_at != detected_at). Round 5 reset
                    # EVERY past backup due, but a past due is
                    # the normal state of a live backup row -
                    # resetting it on open postponed the page
                    # indefinitely under receiver traffic.
                    due = fmt_ts(parse_ts(now_ts())
                                 + timedelta(seconds=300))
                if row["next_action_due"] != due:
                    updates["next_action_due"] = due
            if updates:
                assignments = ", ".join("%s = ?" % key
                                        for key in updates)
                self.conn.execute(
                    "UPDATE incidents SET %s WHERE id = ?" % assignments,
                    tuple(updates.values()) + (row["id"],))

    def undeliverable_recorded_since(self, iid, stage, since):
        """True when an ':undeliverable' audit row for this
        incident+stage exists at or after `since` (round-3 minor:
        caps the per-firing audit growth for open incidents)."""
        cur = self.conn.execute(
            "SELECT 1 FROM deliveries WHERE incident_id = ?"
            " AND kind = ? AND detail LIKE '%:undeliverable'"
            " AND at >= ? LIMIT 1", (iid, stage, since))
        return cur.fetchone() is not None

    def delete_cursor(self, key):
        self.conn.execute("DELETE FROM cursor WHERE key = ?",
                          (key,))
        self.conn.commit()

    def prune_history(self, before_ts):
        """Fix N12 (round 2): bound table growth. Deletes acks and
        deliveries older than before_ts that belong to incidents
        no longer open, plus rate_log rows older than before_ts.
        Returns the number of rows deleted.

        Round-4 minors: the acks/deliveries clause is NOT IN
        (open/acked incidents) rather than IN (incidents NOT
        open/acked) - the two differ for rows whose incident_id
        names no incident at all (orphan acks from rejected or
        pre-creation entries), which the old form kept forever;
        and investigations older than before_ts are pruned too
        (the table used to grow unboundedly)."""
        deleted = 0
        for table in ("acks", "deliveries"):
            # Round-5 minor: un-emitted notice rows (detail IS
            # NULL) are the only record that a resolution notice
            # is still owed; pruning one for age deleted the
            # obligation silently. They are exempt from the
            # deliveries prune until emitted (round-6 m36: the
            # 'undeliverable'-marked ones are owed too and are
            # exempt on the same terms).
            extra = ""
            if table == "deliveries":
                # Round-6 m36: notices marked 'undeliverable'
                # are still owed (pending_notices returns them
                # for retry once a registration appears), so
                # they are exempt from the prune exactly like
                # un-emitted (NULL detail) ones - the round-5
                # exemption covered only detail IS NULL, so an
                # undeliverable notice could be pruned at 30
                # days while still owed.
                extra = " AND NOT (kind IN ('resolved_notice'," \
                        " 'summary_notice') AND (detail IS NULL" \
                        " OR detail = 'undeliverable'))"
            cur = self.conn.execute(
                "DELETE FROM %s WHERE at < ? AND incident_id NOT IN"
                " (SELECT id FROM incidents WHERE status IN"
                " ('open', 'acked'))%s" % (table, extra),
                (before_ts,))
            deleted += cur.rowcount
        cur = self.conn.execute(
            "DELETE FROM investigations WHERE opened_at < ?",
            (before_ts,))
        deleted += cur.rowcount
        cur = self.conn.execute("DELETE FROM rate_log WHERE at < ?",
                                (before_ts,))
        deleted += cur.rowcount
        self.conn.commit()
        return deleted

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

    def cursor_items(self, prefix):
        """All (key, value) cursor pairs whose key starts with
        prefix (fix M-J, round 2: lets the webhook lane read the
        requiredness cursors the poller persists)."""
        cur = self.conn.execute(
            "SELECT key, value FROM cursor WHERE key LIKE ?",
            (prefix + "%",))
        return [(row["key"], row["value"]) for row in cur.fetchall()]

    def log_request(self, at=None):
        self.conn.execute(
            "INSERT INTO rate_log (at) VALUES (?)", (at or now_ts(),))
        self.conn.commit()

    def count_requests_since(self, since_ts):
        cur = self.conn.execute(
            "SELECT COUNT(*) AS n FROM rate_log WHERE at > ?", (since_ts,))
        return cur.fetchone()["n"]

    def count_requests_total(self):
        cur = self.conn.execute("SELECT COUNT(*) AS n FROM rate_log")
        return cur.fetchone()["n"]
