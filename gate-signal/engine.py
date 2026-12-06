"""Escalation engine for the gate-signal relay (draft section 4).

tick(now) scans the durable next_action_due of every open incident
and emits each due stage through a sender callable, in order; a late
tick executes every already-due step at once.

Clock anchor (coordinator ruling 2026-12-06): the 30/60/120/300
escalation ladder measures from relay receipt time (detected_at),
never from red_at — anchoring to red_at can fire resend or escalate
before the first send when detection lags. red_at remains the start
point only for measuring the 60s red-to-ACK done-bar
(Store.ack_latency_seconds). After an ACK, one remind fires at
owner_ack_at + 600s if the check is still red (the due time is set
by Store.record_ack).

Production driver (fix B3): poller.main consumes the bridge outbox
and calls tick every cycle; `python3 engine.py` runs the same tick
on a short local loop for the pilot, and `--takeover <id>` records a
real coordinator takeover (fix M15: takeover_at is stamped only by
that explicit event, never by the clock).

Send semantics (fix M6, reversed by fix M-G in round 2): a
delivery row records a SUCCESSFUL send only. The sender runs first;
on success the row is written, keyed by (incident, stage, due time),
and the stage advances, stamping sent_at on the first successful
delivery of ANY stage (fix B1, round 4: an incident whose send
stage fired undeliverable must still become ACK-able when a later
stage delivers); on sender failure a "<stage>_failed" audit row is
written, the stage does not advance, sent_at is not stamped, and
the same firing retries on the next tick. This accepts a narrow duplicate-send
window - a crash between a successful send and its record can
re-send that firing once - in exchange for never losing a wake
silently and never asserting a sent_at for a message that was not
sent: a duplicate wake is visible and recoverable, a lost wake
with a false audit trail is not. The outbox sender flushes and
fsyncs. The adjacent crash window - after the record commit,
before the advance commit - is closed by fix M7 (round 4): the
recovering tick stamps sent_at from the delivery row's own time,
so an ACK sent in between still compares against the true send
time.

Resend gate (fix M7): at the resend stage the engine re-reads the
bridge delivery receipt; when a receipt row exists for the incident
the message is known visible and the resend is skipped.

The default sender appends JSON lines to an outbox file next to the
store; momo's bridge plugs in later by replacing the callable. This
build sends nothing to any chat.

Single writer (fix M-C, round 2): the standalone driver takes the
same driver lock as poller.main (sidecar + inode-keyed DB flock,
fix round-6 m23) and refuses to start while
another driver holds it, so exactly one process ever ticks a given
store; that is what closes the check-then-record double-send
window between two drivers. (The webhook lane never ticks; it only
ingests, under WAL + busy_timeout.)
"""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import sys
import time
from datetime import timedelta
from pathlib import Path

import registration as registration_mod
import store as store_mod

log = logging.getLogger("gate-signal.engine")

# Stage -> seconds after detected_at at which the NEXT stage falls due.
NEXT_DUE = {"send": 30, "resend": 60, "escalate": 120, "takeover": 300}
NEXT_STAGE = {"send": "resend", "resend": "escalate",
              "escalate": "takeover", "takeover": "backup",
              "backup": "backup"}
BACKUP_EVERY = 300

# Round-4 minor: the bridge-outbox cursor hashes this many
# bytes of the consumed prefix's tail, on BOTH the write side
# (consume_bridge_outbox) and the read side (_outbox_offset) -
# the window used to be a literal 64 in two places that could
# drift apart. Cursors written with the old 64-byte window
# simply fail the hash check and replay from 0, which is safe
# (ACKs are first-wins, receipts idempotent).
TAIL_WINDOW = 256

# Round-7 S2-R7-2 (coordinator ruling 2026-12-06): a bridge
# receipt with no attested delivery row yet is held PENDING and
# re-checked on later consume passes instead of being
# discarded; it expires uncounted when the incident's ladder
# completes or after this many consume passes without its
# delivery row. It arms nothing while pending.
# Round-8 S2-R8-2: the creating pass is the first COUNTED pass
# (the end-of-pass re-check ages a row created moments earlier
# in the same pass), so the effective lifetime is this bound
# plus one: a row is dropped at the re-check where its pass
# count exceeds the bound, i.e. after at most 21 consume
# passes in total.
PENDING_RECEIPT_MAX_PASSES = 20

# Round-8 RT8-1: a genuine ACK judged before any sent_at
# exists (the send-then-crash window) is held PENDING under
# the same discipline as pending receipts - same bound, same
# counting (the creating pass counts), expiry uncounted at
# ladder completion or past the bound. It is never accepted
# before both ACK-gate halves (sent_at AND a receipt on file)
# hold.
PENDING_ACK_MAX_PASSES = PENDING_RECEIPT_MAX_PASSES


def _url_line(inc):
    """Fix N13 (round 2): never emit a blank URL line; fall back to
    the PR's canonical URL when the event carried none. Round-3
    minor: with no repo either, the fallback URL was a
    double-slash https://github.com//pull/N - say so instead."""
    if inc.get("url"):
        return inc["url"]
    if not inc.get("repo"):
        return "(no URL available)"
    return "https://github.com/%s/pull/%s" % (inc["repo"],
                                              inc["pr_number"])


def chat_message(inc):
    """The exact 4-line bridge message from draft section 2."""
    repo_short = (inc.get("repo") or "").split("/")[-1]
    return "\n".join([
        "GATE RED " + inc["id"],
        "%s#%s %s failed on %s" % (repo_short, inc["pr_number"],
                                   inc["check_name"], inc["head_sha"][:7]),
        _url_line(inc),
        "Reply exactly: ACK " + inc["id"],
    ])


def stage_message(inc, stage):
    repo_short = (inc.get("repo") or "").split("/")[-1]
    line2 = "%s#%s %s failed on %s" % (
        repo_short, inc["pr_number"], inc["check_name"],
        inc["head_sha"][:7])
    if stage in ("send", "resend"):
        return chat_message(inc)
    if stage == "escalate":
        return "\n".join([
            "GATE ESCALATED " + inc["id"], line2,
            _url_line(inc),
            "No ACK within 60s of detection. Reply exactly: ACK "
            + inc["id"]])
    if stage == "takeover":
        return "\n".join([
            "GATE TAKEOVER OFFER " + inc["id"], line2,
            _url_line(inc),
            "Unowned 120s after detection. A coordinator takeover is"
            " a separate logged event, never an author ACK."])
    if stage == "backup":
        return "\n".join([
            "GATE BACKUP " + inc["id"], line2, _url_line(inc),
            "Still unowned; backup on-call paged."])
    if stage == "remind":
        return "\n".join([
            "GATE REMIND " + inc["id"], line2, _url_line(inc),
            "ACKed but still red 10 minutes later."])
    return line2


def outbox_sender(db_path):
    outbox = Path(db_path).parent / "outbox.jsonl"

    def send(action):
        with open(outbox, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(action) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    return send


def _sender_verified(value):
    """Fix N14 (round 2): only a real boolean True (or the string
    "true") counts as verified. The string "false" must not be
    truthy here - the reader never trusts an entry's types."""
    return value is True or (isinstance(value, str)
                             and value.strip().lower() == "true")


def _reresolve_registration(store, registration, iid):
    """Fix M4 (round 3): re-resolve one incident's registration
    against the current source and persist any change. Shared by
    ACK intake (below) and Engine tick: a late-appearing
    registration heals the incident, and a reassignment revokes
    the former author's ACK power, because record_ack compares
    against the refreshed row.

    The null source is exempt: it means "no registration system
    is configured in this process", not "this PR is registered
    to nobody" - re-resolving against it would strip every
    stored registration and make deliverable incidents
    undeliverable. A real source (file, mapping) returning
    (None, None) DOES revoke: the PR is no longer registered."""
    if registration is None or isinstance(
            registration, registration_mod.NullRegistrationSource):
        return
    inc = store.get_incident(iid)
    if inc is None or inc["status"] not in ("open", "acked"):
        return
    try:
        author, chat = registration_mod.resolve(
            registration, inc["repo_id"], inc["pr_number"])
    except Exception:
        log.exception("registration re-resolution failed for %s;"
                      " keeping the stored values", iid)
        return
    if (author, chat) != (inc["author"], inc["target_chat"]):
        log.info("registration for %s changed: %r/%r -> %r/%r",
                 iid, inc["author"], inc["target_chat"], author, chat)
        store.update_incident(iid, author=author, target_chat=chat)


def _apply_outbox_entry(store, entry, registration=None):
    """Validate and apply one bridge outbox entry (fix RB3).
    Returns "ack", "ack_rejected", "receipt", or None when the
    entry is skipped. Round-5 minor: a REJECTED ack used to
    return "ack" too, so the intake summary counted it as
    applied - rejected ACKs are now counted separately."""
    applied, _reason = _apply_outbox_entry_detailed(
        store, entry, registration)
    return applied


def _apply_outbox_entry_detailed(store, entry, registration=None):
    """_apply_outbox_entry plus the record_ack rejection reason
    (round-6 N3: the consumer defers a no-receipt rejection to
    the end of the pass, which needs to tell it apart from a
    final rejection). Returns (applied, reason)."""
    if not isinstance(entry, dict):
        log.warning("bridge outbox: skipping non-object entry")
        return None, None
    iid = entry.get("incident_id")
    if not isinstance(iid, str) or not iid:
        log.warning("bridge outbox: entry without a string"
                    " incident_id, skipping")
        return None, None
    kind = entry.get("type")
    if kind == "ack":
        text = entry.get("text")
        if not isinstance(text, str):
            # Round-4 minor: the text type is validated BEFORE
            # the re-resolution below - the old order ran the
            # store-writing re-resolve for an entry that was
            # then discarded as malformed.
            log.warning("bridge outbox: ack for %s has non-string"
                        " text, skipping", iid)
            return None, None
        # Fix M4: the ACK is judged against the CURRENT
        # registration, not the one pinned at insert.
        _reresolve_registration(store, registration, iid)
        accepted, reason = store.record_ack(
            iid, text=text,
            chat_id=entry.get("chat_id"),
            sender_id=entry.get("sender_id"),
            sender_verified=_sender_verified(
                entry.get("sender_verified")),
            msg_ts=entry.get("msg_ts"),
            replied_to_id=entry.get("reply_to"))
        return ("ack" if accepted else "ack_rejected"), reason
    if kind == "receipt":
        # Fix B3 (round 5): the receipt timestamp is validated
        # HERE, at intake. A non-string or unparseable `at`
        # used to be stored raw (or crash the stamp later): the
        # resend-skip path stamped it into sent_at, and
        # record_ack then raised ValueError on every genuine
        # ACK for the incident - the obligation could never
        # close. A receipt for an unknown incident is logged
        # and skipped, never stored.
        # Round-6 N2: round 5's fallback (an unparseable `at`
        # becomes the intake time) overshot - it converted a
        # garbage receipt into FRESH delivery proof: the
        # resend-skip stamped sent_at from it and the ACK gate
        # accepted, with zero engine sender calls behind it. A
        # receipt whose timestamp cannot be parsed is evidence
        # of nothing and is now SKIPPED, never stored. A
        # receipt also counts only when it corresponds to a
        # real delivery (Store.has_attested_delivery), so a
        # stray or pre-delivery receipt can never arm the ACK
        # gate for a send it did not attest. A parseable stamp
        # before the incident's detected_at cannot attest its
        # delivery either. A future stamp is still clamped to
        # the intake time (a receipt cannot prove a delivery
        # that has not happened yet).
        # Round-7 S2-R7-2 (coordinator ruling 2026-12-06): the
        # no-delivery-row skip is NON-FINAL now - in the
        # accepted send-then-crash window (fix M-G: sender
        # first, record after) the bridge's legitimate receipt
        # legitimately precedes its delivery row, and round 6's
        # final skip left the ACK gate dependent on the bridge
        # re-receipting the duplicate send. The receipt is held
        # PENDING and re-checked on later consume passes (see
        # _attest_pending_receipts); it arms nothing while
        # pending and expires uncounted, bounded.
        at = entry.get("at")
        normalized = store_mod.normalize_ts(at) \
            if isinstance(at, str) else None
        if normalized is None:
            log.warning("bridge outbox: receipt for %s has a"
                        " non-string or unparseable at %r;"
                        " skipping it (a receipt that cannot be"
                        " dated attests no delivery)", iid, at)
            return None, None
        inc = store.get_incident(iid)
        if inc is None:
            log.warning("bridge outbox: receipt for unknown"
                        " incident %s, skipping", iid)
            return None, None
        if inc["detected_at"] and store_mod._ts_before(
                normalized, inc["detected_at"]):
            # Round-7 R7-m4: the pre-detection check used to
            # compare raw strings; both sides are compared as
            # parsed times now (a fractional or offset form of
            # the receipt stamp could sort before a canonical
            # detected_at although it is not earlier).
            log.warning("bridge outbox: receipt for %s is"
                        " stamped %s, before the incident was"
                        " detected (%s); skipping it",
                        iid, normalized, inc["detected_at"])
            return None, None
        if normalized > store_mod.now_ts():
            log.warning("bridge outbox: receipt for %s is"
                        " stamped in the future (%s); clamping"
                        " to the intake time", iid, normalized)
            normalized = store_mod.now_ts()
        if not store.has_attested_delivery(iid):
            store.add_pending_receipt(iid, normalized)
            log.warning("bridge outbox: receipt for %s has no"
                        " delivery to attest yet (no delivery"
                        " row on file); holding it pending",
                        iid)
            return None, None
        recorded = store.record_delivery(
            iid, "receipt", normalized)
        store.clear_pending_receipts(iid)
        if recorded:
            return "receipt", None
        # Round-7 R7-m3: an identical receipt is already on
        # file (a replay after a cursor rollback or rotation).
        # The row-level dedupe kept the STATE correct, but the
        # pass summary counted the replay as a fresh receipt;
        # only an actual recording counts now.
        log.info("bridge outbox: receipt for %s already on"
                 " file; not counted again", iid)
        return None, None
    log.warning("bridge outbox: unknown entry type %r, skipping", kind)
    return None, None


def _outbox_offset(store, raw, inode):
    """Byte offset to resume from (fix RB3/N3, hardened round 3).

    The durable cursor carries the file identity (inode), a byte
    offset, the file size when the cursor was written, and a hash
    of the consumed prefix's tail. Resume is refused (restart at
    0) when: the inode changed (rotation); the offset lies past
    the end; the file is smaller than the stored size; or the
    prefix tail no longer hashes to the stored value. That last
    check is fix M10: copytruncate rotation keeps the inode,
    truncates in place and regrows past the old offset - the
    round-2 inode+offset cursor resumed mid-line in the NEW file
    and silently skipped its head, losing ACKs. Replaying from 0
    is safe: ACKs are first-wins and receipts are
    existence-checked.

    A legacy line-count cursor (pre-round-2) is ignored, also a
    restart at 0 (round-3 minor): after a rotation its line count
    points into a different file and skipped fresh lines; replay
    is safe for the same reason. A round-2 cursor (inode+offset
    only) is refused too (round-4 minor): without the size and
    tail it cannot detect the copytruncate regrow it was
    accepted under, so honoring it kept the exact hole M10
    closed. A negative offset is likewise refused.

    Round-5 minor: the cursor also carries a hash of the file's
    HEAD window. The tail hash covers only the last TAIL_WINDOW
    bytes before the offset, so a rewrite confined to bytes
    below offset-256 with the length preserved passed every
    check and the rewritten head lines were never re-read; a
    negative stored size is refused too. A cursor without the
    head field (pre-round-5) is refused like the round-2 one."""
    raw_cursor = store.get_cursor("bridge_outbox_cursor")
    if raw_cursor:
        try:
            data = json.loads(raw_cursor)
            if int(data["inode"]) != inode:
                return 0
            offset = int(data["offset"])
            if offset < 0 or offset > len(raw):
                return 0
            size = data.get("size")
            tail = data.get("tail")
            head = data.get("head")
            if size is None or tail is None or head is None:
                log.warning("bridge outbox cursor lacks the"
                            " size/tail/head integrity fields;"
                            " replaying from 0")
                return 0
            if int(size) < 0 or len(raw) < int(size):
                return 0
            window = raw[max(0, offset - TAIL_WINDOW):offset]
            if hashlib.sha256(window).hexdigest() != tail:
                return 0
            if hashlib.sha256(
                    raw[:TAIL_WINDOW]).hexdigest() != head:
                return 0
            return offset
        except (ValueError, KeyError, TypeError):
            return 0
    if store.get_cursor("bridge_outbox_lines"):
        log.warning("ignoring legacy line-count bridge outbox"
                    " cursor; replaying from 0 (ACKs are"
                    " first-wins, receipts idempotent)")
    return 0


def _attest_pending_receipts(store, result):
    """Round-7 S2-R7-2: re-check receipts held pending for
    their delivery row (coordinator ruling 2026-12-06:
    non-final skip, bounded).

    A pending receipt attests - becomes a real receipt row,
    counted once in this pass's summary - as soon as an
    attested delivery row for its incident exists. It expires
    UNCOUNTED when the incident's ladder completes (no longer
    open, green, or superseded), when the incident is gone, or
    when its pass count exceeds PENDING_RECEIPT_MAX_PASSES
    without its delivery row (the creating pass counts, so
    the effective lifetime is the bound plus one: 21 consume
    passes - round-8 S2-R8-2). While pending it arms nothing: the ACK
    gate and the resend-skip read delivery rows only, and no
    sent_at is stamped from a pending receipt.

    Round-8 S2-R8-1: attestation is checked BEFORE the
    ladder-completion expiry. Round 7 checked completion
    first, so a receipt whose delivery row EXISTED at the
    re-check was dropped uncounted when the incident had gone
    green or been superseded in the same interval - expiry is
    for receipts whose row never comes, not for ones whose
    row is already there."""
    attested = set()
    for row in store.list_pending_receipts():
        iid, at = row["incident_id"], row["at"]
        if iid in attested:
            continue  # one receipt on file moots the rest
        inc = store.get_incident(iid)
        if inc is not None \
                and store.has_attested_delivery(iid):
            if store.record_delivery(iid, "receipt", at):
                result["receipts"] += 1
            store.clear_pending_receipts(iid)
            attested.add(iid)
            log.info("bridge outbox: pending receipt for %s"
                     " attested by its delivery row", iid)
            continue
        if inc is None or inc["status"] != "open" \
                or inc["green_at"] or inc["superseded_by"]:
            store.drop_pending_receipt(iid, at)
            log.info("bridge outbox: pending receipt for %s"
                     " expired uncounted (incident %s)",
                     iid, "gone" if inc is None else "closed")
            continue
        passes = store.age_pending_receipt(iid, at)
        if passes > PENDING_RECEIPT_MAX_PASSES:
            store.drop_pending_receipt(iid, at)
            log.warning("bridge outbox: pending receipt for %s"
                        " expired uncounted after %d passes"
                        " without a delivery row (bound %d;"
                        " the creating pass counts, so the"
                        " effective lifetime is %d passes)",
                        iid, passes, PENDING_RECEIPT_MAX_PASSES,
                        PENDING_RECEIPT_MAX_PASSES + 1)


def _sent_at_missing(store, iid):
    """Round-8 RT8-1: True when the incident has no usable
    sent_at yet - the stamp is absent or unparseable (an
    unparseable stamp reads as unset in record_ack too, fix
    B3). Only then is an "ack not after sent_at" rejection
    not-yet-final: the delivery that stamps sent_at is
    plausibly still in flight. With a parseable sent_at the
    same reason is final (the message genuinely predates the
    send, or its own timestamp is unusable)."""
    inc = store.get_incident(iid)
    if inc is None or not inc["sent_at"]:
        return inc is not None
    return store_mod._parse_iso(inc["sent_at"]) is None


def _ack_not_yet_final(store, iid, reason):
    """Round-8 RT8-1: the rejection reasons a pending ACK can
    still outgrow on a later pass - its receipt has not landed
    yet, or no sent_at exists yet for it to be after. Any
    other reason is a final judgement."""
    if reason == "no bridge receipt on file":
        return True
    if reason == "ack not after sent_at":
        return _sent_at_missing(store, iid)
    return False


def _rejudge_pending_acks(store, result, registration=None):
    """Round-8 RT8-1: re-judge ACKs held pending because they
    were judged before any sent_at existed (the send-then-
    crash window - round 7's pending receipts healed the
    receipt side of that window, but the companion ACK was
    rejected "ack not after sent_at", a reason the round-6 N3
    deferral does not cover, counted final and lost, so the
    incident stayed open forever).

    Runs at the end of every consume pass, AFTER
    _attest_pending_receipts, so a receipt attested by a
    delivery row that landed since the last pass is on file
    before the ACK is re-judged. A pending ACK resolves
    exactly once: accepted (counted here), finally rejected
    (counted here, with the round-7 R7-m2 duplicate rule), or
    expired UNCOUNTED when the incident's ladder completes
    (closed, green, superseded, or gone) or after
    PENDING_ACK_MAX_PASSES passes - the same bounded
    discipline as pending receipts. It is never accepted
    before both gate halves hold: the re-judge is a plain
    record_ack, which enforces sent_at AND the receipt.

    Round-9 RT9-1: record_ack times the ACK against the
    delivery it answered (the earlier of the sent_at stamp
    and the earliest attested receipt time), so a pending
    ACK whose msg_ts predates the RETRY's stamp but follows
    the attested original delivery is accepted here; round
    8's re-judge compared it against the retry's stamp
    alone and finally rejected it under production timing.
    """
    for row in store.list_pending_acks():
        iid = row["incident_id"]
        inc = store.get_incident(iid)
        if inc is None or inc["status"] != "open" \
                or inc["green_at"] or inc["superseded_by"]:
            store.drop_pending_ack(row["id"])
            log.info("bridge outbox: pending ack for %s expired"
                     " uncounted (incident %s)",
                     iid, "gone" if inc is None else "closed")
            continue
        try:
            entry = json.loads(row["entry"])
        except ValueError:
            store.drop_pending_ack(row["id"])
            log.warning("bridge outbox: pending ack for %s is"
                        " not JSON, dropping it", iid)
            continue
        try:
            applied, reason = _apply_outbox_entry_detailed(
                store, entry, registration)
        except sqlite3.OperationalError:
            # Transient: leave the row pending for the next
            # pass, unaged - the re-judge never happened.
            log.exception("bridge outbox: transient store"
                          " failure re-judging pending ack for"
                          " %s; retried next consume", iid)
            continue
        except Exception:
            # Permanent for this entry (mirrors apply_entry's
            # classification): drop it rather than wedge every
            # later pass behind it.
            log.exception("bridge outbox: pending ack for %s"
                          " hit a permanent error, dropping it",
                          iid)
            store.drop_pending_ack(row["id"])
            continue
        if applied == "ack":
            result["acks"] += 1
            store.drop_pending_ack(row["id"])
        elif applied == "ack_rejected" \
                and _ack_not_yet_final(store, iid, reason):
            passes = store.age_pending_ack(row["id"])
            if passes > PENDING_ACK_MAX_PASSES:
                store.drop_pending_ack(row["id"])
                log.warning("bridge outbox: pending ack for %s"
                            " expired uncounted after %d passes"
                            " without both ACK-gate halves"
                            " (bound %d; the creating pass"
                            " counts, so the effective lifetime"
                            " is %d passes)",
                            iid, passes, PENDING_ACK_MAX_PASSES,
                            PENDING_ACK_MAX_PASSES + 1)
        elif applied == "ack_rejected":
            inc = store.get_incident(iid)
            if not (reason == "incident no longer open"
                    and inc is not None
                    and inc["status"] == "acked"):
                # Round-7 R7-m2, mirrored: a duplicate against
                # an already-acked incident is not a rejection.
                result["acks_rejected"] += 1
            store.drop_pending_ack(row["id"])
        else:
            # The entry no longer applies at all (e.g. its
            # shape fails validation on re-judge): drop it.
            store.drop_pending_ack(row["id"])


def consume_bridge_outbox(store, path, registration=None):
    """Bridge intake (fix M7): read new lines of the bridge outbox
    JSONL and apply them - ACK entries go through the five-condition
    rule in Store.record_ack, receipt entries record that the bridge
    confirms the message is visible (the resend stage re-reads
    them). Entry shapes:
      {"type": "ack", "incident_id": ..., "text": ..., "chat_id": ...,
       "sender_id": ..., "sender_verified": bool, "msg_ts": ...,
       "reply_to": ...}
      {"type": "receipt", "incident_id": ..., "at": ...}

    Fix RB3 (round 2): every entry is shape-validated and applied
    under a per-entry guard - one malformed line is logged and
    skipped, never a crash, and the cursor (file inode + byte
    offset, fix N3) advances past it, so a poisoned line cannot
    brick the poller on every restart. A torn final line (the
    bridge is mid-append) is held back until it is completed.

    Round-3 hardening: the cursor also carries the file size and
    a hash of the consumed prefix's tail, so an in-place
    truncate+regrow (copytruncate) restarts at 0 instead of
    skipping the new head (fix M10); the file is snapshotted
    (opened first, then fstat on the handle - round-4 minor -
    and exactly that many bytes read) so a rotation mid-read
    cannot store a cursor describing different bytes;
    and a TRANSIENT store failure (sqlite OperationalError, e.g.
    the DB briefly locked past busy_timeout) stops the consume
    WITHOUT advancing past the entry, so a valid ACK is retried
    next consume instead of being lost like a poisoned line.

    Round-6 N3: an ACK rejected only because its bridge receipt
    has not been recorded yet is deferred to the end of the
    pass and re-judged after all receipts in the pass are on
    file, so an ACK line that precedes its receipt line in the
    same file is not permanently lost.

    Round-7 S2-R7-1: the deferral holds only on a COMPLETED
    pass. When the pass stops early (a transient failure on a
    later entry) or the tail entry fails transiently, the
    cursor is rolled back to the earliest deferred ACK line
    instead of abandoning the deferrals - round 6 skipped the
    re-judge on an early stop with the cursor already past the
    ACK line (counted in no pass, never re-read), and ran the
    re-judge after a transient tail failure, rejecting the ACK
    before its tail receipt had landed.

    Round-7 S2-R7-2: receipts with no attested delivery row
    yet are held pending (Store.add_pending_receipt) and
    re-checked at the end of every pass, BEFORE the deferred
    re-judge, so a receipt attested by a delivery row that
    landed since the last pass can satisfy a deferred ACK in
    the same pass.

    Round-8 RT8-1: an ACK rejected only because no sent_at
    exists yet (the same send-then-crash window, ACK side) is
    held pending (Store.add_pending_ack) instead of counted
    final, and re-judged at the end of every pass after the
    pending receipts - see _rejudge_pending_acks.

    Round-9 RT9-2: the same hold now covers a re-judged ACK
    whose only missing gate half is the receipt - the N3
    deferral is pass-scoped, so a receipt landing in a later
    pass used to come too late for an ACK already counted
    final in its own pass. It pends under the same bounded
    pending_acks discipline and resolves exactly once when
    the receipt attests.
    """
    result = {"acks": 0, "receipts": 0, "acks_rejected": 0}
    path = Path(path)
    try:
        handle = open(path, "rb")
    except FileNotFoundError:
        # Round-8 RT8-3: a missing outbox used to return
        # before the pending re-checks, so on this pass shape
        # pending receipts neither attested nor aged and
        # pending ACKs were not re-judged - contrary to the
        # ruling's "re-checked at the end of every consume
        # pass". The re-checks are store-side and need no
        # outbox; run them here too.
        _attest_pending_receipts(store, result)
        _rejudge_pending_acks(store, result, registration)
        return result
    except OSError:
        # Round-9 RT9-3: any other OSError (e.g. the path is a
        # directory) still propagates - intake must fail loudly
        # so the drivers report it (fix M7), not silently
        # consume nothing - but round 8's RT8-3 sibling stood:
        # the raise happened BEFORE either pending re-check, so
        # on this pass shape pending rows neither attested nor
        # aged, and the ruling's "re-checked at the end of
        # every consume pass" did not hold. The re-checks are
        # store-side like the missing-file path; run them
        # first, then re-raise.
        _attest_pending_receipts(store, result)
        _rejudge_pending_acks(store, result, registration)
        raise
    with handle:
        # Round-4 minor: stat the OPEN handle - the old
        # stat-then-open pair had a TOCTOU window where a
        # rotation between the two paired the old inode/size
        # with the new file's bytes, and the cursor then
        # described a file that was never read.
        snapshot = os.fstat(handle.fileno())
        inode = snapshot.st_ino
        raw = handle.read(snapshot.st_size)
    offset = _outbox_offset(store, raw, inode)
    deferred_acks = []  # round-6 N3, see apply_entry

    def apply_entry(entry, allow_defer=True, line_start=0):
        """Apply one parsed entry and count it. Returns False
        when the consume must stop WITHOUT advancing past the
        entry (a transient store failure; the entry is retried
        next consume).

        Round-6 N3: an ACK rejected ONLY for "no bridge receipt
        on file" is not final on first sight - when the ACK
        line precedes its receipt line in the same pass, the
        round-5 order (apply strictly in file order, advance
        the cursor past the rejection) lost a genuine ACK
        permanently and silently. Such ACKs are deferred and
        re-judged once at the end of the pass, after every
        receipt in the pass has been recorded; only the
        re-judged verdict is counted. (record_ack logs each
        attempt in the acks table, so both judgements stay
        auditable.)"""
        try:
            applied, reason = _apply_outbox_entry_detailed(
                store, entry, registration)
        except (sqlite3.InterfaceError, sqlite3.ProgrammingError):
            # Round-4 minor: a closed connection or cross-thread
            # misuse is deterministic for this entry, not
            # transient - treating it as transient wedged intake
            # behind the same entry on every consume forever.
            log.exception("bridge outbox: entry hit a permanent"
                          " store error, skipping")
            return True
        except sqlite3.OperationalError:
            # Locked past busy_timeout: stop WITHOUT advancing,
            # so the entry is retried next consume.
            log.exception("bridge outbox: transient store failure;"
                          " this entry is retried next consume")
            return False
        except sqlite3.DatabaseError:
            # Round-5 minor: the round-4 code stopped the
            # consume for EVERY DatabaseError, so a NON-transient
            # one (IntegrityError, a malformed database) wedged
            # intake behind the same entry forever. Only
            # OperationalError is transient; the rest are
            # permanent for this entry and skipped.
            log.exception("bridge outbox: entry hit a permanent"
                          " store error, skipping")
            return True
        except Exception:
            log.exception("bridge outbox: entry failed, skipping")
            return True
        if applied == "ack_rejected" \
                and reason == "ack not after sent_at" \
                and _sent_at_missing(
                    store, entry.get("incident_id")):
            # Round-8 RT8-1: the ACK was judged before any
            # sent_at existed (send-then-crash window). That
            # rejection is not final - the retry tick has not
            # re-sent yet - but round 6's deferral covers only
            # the no-receipt reason, so the ACK was counted
            # rejected and consumed for good. Hold it PENDING
            # instead (Store.add_pending_ack), re-judged on
            # later passes by _rejudge_pending_acks; it counts
            # only when it resolves there.
            store.add_pending_ack(
                entry.get("incident_id"),
                json.dumps(entry, sort_keys=True))
            log.warning("bridge outbox: ack for %s judged"
                        " before any sent_at exists; holding"
                        " it pending for the retry",
                        entry.get("incident_id"))
            return True
        if allow_defer and applied == "ack_rejected" \
                and reason == "no bridge receipt on file":
            deferred_acks.append((entry, line_start))
            return True
        if not allow_defer and applied == "ack_rejected" \
                and reason == "no bridge receipt on file":
            # Round-9 RT9-2: this judgement is a RE-judge (the
            # end-of-pass deferred re-judge, or the tail entry)
            # and the receipt STILL has not landed - e.g. it
            # reaches the outbox in a LATER pass (bridge write
            # latency across a pass boundary). The N3 deferral
            # is pass-scoped and the RT8-1 pend triggered only
            # on the not-after reason, so this rejection was
            # counted final here and the line consumed; when
            # the receipt landed in the next pass the genuine
            # ACK was gone for good. _ack_not_yet_final already
            # classifies the no-receipt reason as not-yet-final
            # for rows already pending; a first judgement now
            # gets the same discipline - hold it PENDING
            # (Store.add_pending_ack), re-judged on later
            # passes by _rejudge_pending_acks, resolving
            # exactly once when the receipt attests and
            # expiring uncounted at the bound or ladder
            # completion.
            store.add_pending_ack(
                entry.get("incident_id"),
                json.dumps(entry, sort_keys=True))
            log.warning("bridge outbox: ack for %s still has"
                        " no bridge receipt at the re-judge;"
                        " holding it pending for a later pass",
                        entry.get("incident_id"))
            return True
        if applied == "ack":
            result["acks"] += 1
        elif applied == "ack_rejected":
            inc = store.get_incident(entry.get("incident_id"))
            if reason == "incident no longer open" \
                    and inc is not None \
                    and inc["status"] == "acked":
                # Round-7 R7-m2: a duplicate ACK judged against
                # an incident an earlier ACK already closed - a
                # twin ACK re-judged after its sibling won, or a
                # replay of an accepted ACK after a crash
                # between the re-judge and the cursor write.
                # The obligation WAS met; counting a rejection
                # misleads anyone summing the pass summaries.
                # (record_ack still logs every attempt in the
                # acks table, so both judgements stay
                # auditable. A late ACK against a green-closed
                # or superseded incident still counts.)
                pass
            else:
                result["acks_rejected"] += 1
        elif applied == "receipt":
            result["receipts"] += 1
        return True

    chunk = raw[offset:]
    tail = b""
    if chunk and not chunk.endswith(b"\n"):
        cut = chunk.rfind(b"\n")
        tail = chunk[cut + 1:] if cut >= 0 else chunk
        chunk = chunk[:cut + 1] if cut >= 0 else b""
    consumed = 0
    pos = 0
    stopped = False
    while pos < len(chunk):
        nl = chunk.find(b"\n", pos)
        if nl < 0:
            break  # defensive: chunk was trimmed to whole lines
        raw_line = chunk[pos:nl]
        line_end = nl + 1
        pos = line_end
        line = raw_line.decode("utf-8", "replace").strip()
        if not line:
            consumed = line_end
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            log.warning("bridge outbox: skipping non-JSON line")
            consumed = line_end
            continue
        if not apply_entry(entry, line_start=consumed):
            stopped = True
            break
        consumed = line_end
    new_offset = offset + consumed
    tail_stopped = False
    if tail and not stopped:
        # Round-5 minor: the torn final line used to be held
        # until the NEXT line arrived - for a quiet bridge that
        # can be forever, stranding a complete final ACK. When
        # the unterminated tail already parses as a complete
        # JSON object it is consumed now (application is
        # idempotent: ACKs are first-wins, receipts deduped);
        # an unparseable tail is a mid-append write and stays
        # held.
        try:
            entry = json.loads(
                tail.decode("utf-8", "replace").strip())
        except ValueError:
            entry = None
        if isinstance(entry, dict):
            if apply_entry(entry, allow_defer=False):
                new_offset = len(raw)
            else:
                # Round-7 S2-R7-1: a transient tail failure did
                # not set `stopped`, so the deferred re-judge
                # below ran anyway - before the tail receipt the
                # ACK was waiting for had been recorded - and
                # the rejection was counted final. A transient
                # tail failure now counts as a stop for the
                # re-judge (the tail itself stays unconsumed:
                # new_offset was not advanced past it).
                tail_stopped = True
    # Round-7 S2-R7-2: re-check pending receipts before the
    # deferred re-judge, on every pass (even a stopped one -
    # attestation is store-side and cursor-independent).
    _attest_pending_receipts(store, result)
    if deferred_acks and (stopped or tail_stopped):
        # Round-7 S2-R7-1: the pass did not complete - a later
        # entry stopped it, or the tail entry failed
        # transiently. Round 6 abandoned the deferrals in both
        # shapes: on an early stop the re-judge never ran and
        # the cursor had already passed the ACK lines, so a
        # genuine ACK was counted in NO pass and never re-read;
        # on a tail failure the re-judge ran and rejected the
        # ACK before its receipt landed. Hold the cursor at the
        # earliest deferred ACK line instead: the remainder of
        # the pass is re-read next consume, where the ACK
        # defers and re-judges again. Replays are safe: receipt
        # rows are deduped at the store and ACKs are first-wins.
        new_offset = offset + min(
            line_start for _entry, line_start in deferred_acks)
    elif deferred_acks:
        # Round-6 N3: re-judge the deferred ACKs now that every
        # receipt in this pass (including a complete tail line)
        # is on file. A transient failure here rolls the cursor
        # back to the first unretried ACK line, so it is retried
        # next consume like any other transient entry.
        for entry, line_start in deferred_acks:
            if not apply_entry(entry, allow_defer=False):
                new_offset = offset + line_start
                stopped = True
                break
    # Round-8 RT8-1: re-judge ACKs held pending for a missing
    # sent_at, after the pending receipts above - a receipt
    # attested this pass can satisfy a pending ACK in the same
    # pass. Store-side like the attestation, so it also runs
    # on a stopped pass.
    _rejudge_pending_acks(store, result, registration)
    store.set_cursor("bridge_outbox_cursor", json.dumps(
        {"inode": inode, "offset": new_offset, "size": len(raw),
         "tail": hashlib.sha256(
             raw[max(0, new_offset - TAIL_WINDOW):new_offset]
         ).hexdigest(),
         "head": hashlib.sha256(raw[:TAIL_WINDOW]).hexdigest()}))
    return result


def _clean_chat(value):
    """Fix M5 (round 3): a blank chat target (empty or whitespace
    only, e.g. a set-but-empty env var) is unset, never a
    deliverable target - the old None-only check let "" through,
    producing a false sent_at for a message sent nowhere."""
    if isinstance(value, str) and not value.strip():
        return None
    return value


class Engine:
    def __init__(self, store, sender=None, coordinator_chat=None,
                 oncall_chat=None, registration=None):
        self.store = store
        self.last_undeliverable = 0
        self.sender = sender if sender is not None \
            else outbox_sender(store.path)
        # Fix M4 (round 3): when a registration source is wired in,
        # tick re-resolves each due incident's author/target_chat
        # at delivery time (ruling 2026-12-06).
        self.registration = registration
        # Fix M15: escalation actions carry a coordinator/on-call
        # target, never just the author's chat.
        self.coordinator_chat = _clean_chat(
            coordinator_chat or os.environ.get(
                "GATE_SIGNAL_COORDINATOR_CHAT"))
        self.oncall_chat = _clean_chat(
            oncall_chat or os.environ.get(
                "GATE_SIGNAL_ONCALL_CHAT")) or self.coordinator_chat
        if self.coordinator_chat is None \
                and self.oncall_chat is None:
            # Fix M-F (round 2): fail loud - with no coordinator (or
            # on-call) chat configured, escalation stages are
            # undeliverable; they are never silently re-targeted to
            # the author's chat. Round-4 minor: the warning used
            # to fire whenever the coordinator chat alone was
            # unset, claiming takeover/backup undeliverable even
            # when an on-call chat WAS configured and those
            # stages deliver fine.
            log.warning("GATE_SIGNAL_COORDINATOR_CHAT is not set:"
                        " escalate/takeover/backup stages will be"
                        " UNDELIVERABLE")

    def _target(self, inc, stage):
        if stage in ("send", "resend", "remind"):
            return _clean_chat(inc["target_chat"])
        if stage == "escalate":
            return self.coordinator_chat
        return self.oncall_chat

    def tick(self, now=None):
        now = store_mod.coerce_ts(now or store_mod.now_ts())
        actions = []
        # Round-3 minor: undeliverable firings were invisible in
        # driver output (tick_actions=0 looked like "nothing
        # due"). The count is tracked per tick and surfaced by
        # both mains.
        self._undeliverable_count = 0
        # Round-4 minor: _emit_notices is wrapped like every
        # other tick step - a raise out of it used to skip the
        # due-incident loop AND the last_undeliverable update,
        # so the drivers reported a stale count (or none).
        try:
            actions.extend(self._emit_notices(now))
        except Exception:
            log.exception("tick: notice emission failed,"
                          " continuing with due incidents")
        for inc in self.store.due_incidents(now):
            # Fix B9: per-incident isolation — one poisoned row must
            # never abort the tick and starve every other incident.
            try:
                _reresolve_registration(self.store,
                                        self.registration,
                                        inc["id"])
                inc = self.store.get_incident(inc["id"]) or inc
                actions.extend(self._run_due(inc, now))
            except Exception:
                log.exception("tick: incident %s failed, continuing",
                              inc.get("id"))
        self.last_undeliverable = self._undeliverable_count
        return actions

    def _emit_notices(self, now):
        """Delivery consumer (fix M8): emit queued resolved_notice
        and summary_notice rows exactly once each - modulo the
        send-then-mark crash window accepted for stage sends
        (fix M-G, round-3 minor): a crash between the send and
        mark_notice_emitted can re-emit a notice once, so the
        honest claim is exactly-once absent a crash,
        at-least-once under one."""
        out = []
        for row in self.store.pending_notices():
            # Fix M-B (round 2): per-notice isolation - a sender
            # failure on one notice is logged and retried next tick;
            # it must never abort the tick before due incidents run.
            try:
                action = self._emit_one_notice(row, now)
            except Exception:
                log.exception("notice %s for %s failed, continuing",
                              row["kind"], row["incident_id"])
                continue
            if action is not None:
                out.append(action)
        return out

    def _emit_one_notice(self, row, now):
        inc = self.store.get_incident(row["incident_id"])
        if inc is None:
            self.store.mark_notice_emitted(row["id"])
            return None
        # Round-4 minor: the notice goes to the registration
        # CURRENT at emission, not the chat pinned at insert -
        # after a registration move it landed in a chat the
        # author no longer owns. (_reresolve_registration does
        # not apply here: it maintains only open/acked rows,
        # whose ACK power is live; a resolved incident's notice
        # still needs the current target. The null source stays
        # exempt, as there.)
        target_chat = inc["target_chat"]
        author = inc["author"]
        if self.registration is not None and not isinstance(
                self.registration,
                registration_mod.NullRegistrationSource):
            try:
                # Round-5 minor: the re-resolved AUTHOR is used
                # for the action too - the notice target moved
                # to the current chat (round-4 fix) while the
                # author stayed the stored one, so the bridge
                # combined a new chat with a stale author.
                author, target_chat = registration_mod.resolve(
                    self.registration, inc["repo_id"],
                    inc["pr_number"])
            except Exception:
                log.exception("notice for %s: registration"
                              " resolution failed; using the"
                              " stored target", inc["id"])
                author = inc["author"]
                target_chat = inc["target_chat"]
        if row["kind"] == "resolved_notice":
            message = "RESOLVED %s green, no action needed" % inc["id"]
        else:
            message = ("RESOLVED %s green before first send,"
                       " no action needed" % inc["id"])
        action = {
            "incident_id": inc["id"], "kind": row["kind"],
            "author": author, "target_chat": target_chat,
            "repo": inc["repo"], "pr": inc["pr_number"],
            "check": inc["check_name"], "at": now,
            "message": message,
        }
        if _clean_chat(target_chat) is None:
            # Undeliverable (B2 ruling): no chat to notify; the
            # notice is recorded as such, never sent nowhere.
            # (Fix M5: a blank stored chat is no chat.)
            # Round-5 minor: the 'undeliverable' marker no
            # longer consumes the notice - pending_notices
            # returns it again next tick, so a registration that
            # appears later still gets the notice delivered.
            # The warning fires on the first attempt only.
            if row["detail"] != "undeliverable":
                log.warning("notice %s for %s undeliverable: no"
                            " target chat", row["kind"], inc["id"])
            self.store.mark_notice_emitted(row["id"],
                                           "undeliverable")
            return None
        self.sender(action)
        self.store.mark_notice_emitted(row["id"])
        return action

    def _run_due(self, inc, now):
        out = []
        while inc is not None and inc["next_action_due"] \
                and inc["next_action_due"] <= now \
                and inc["status"] in ("open", "acked"):
            stage = inc["stage"]
            if stage not in ("send", "resend", "escalate",
                             "takeover", "backup", "remind"):
                # Round-5 minor: a corrupt stage value (a bad
                # manual edit, a torn write) used to spin this
                # loop forever - _advance's if-chain fell
                # through, the row never changed, and the tick
                # never returned, starving every other incident
                # and the drivers' --once. Park the row (clear
                # its due) and stop working it.
                log.error("incident %s has unknown stage %r;"
                          " parking it", inc["id"], stage)
                self.store.update_incident(
                    inc["id"], next_action_due=None)
                break
            if inc["status"] == "acked" and stage != "remind":
                break
            if stage == "resend" and self.store.delivery_exists(
                    inc["id"], "receipt"):
                # Fix M7: the bridge receipt says the message is
                # visible; resending would be a duplicate wake.
                # The receipt row's time is the delivery evidence
                # for the sent_at stamp (fix B1/M7, round 4).
                # Round-5 minor: the stamp reads the earliest
                # receipt with ANY detail (delivery_time_any) -
                # the old NULL-detail-only lookup missed receipts
                # recorded with a detail, while record_ack's
                # gate accepted them.
                log.info("resend skipped for %s: receipt on file",
                         inc["id"])
                self._advance(
                    inc, stage, now,
                    delivered_at=self.store.delivery_time_any(
                        inc["id"], "receipt"))
                inc = self.store.get_incident(inc["id"])
                continue
            action = {
                "incident_id": inc["id"], "kind": stage,
                "author": inc["author"],
                "target_chat": self._target(inc, stage),
                "coordinator_chat": self.coordinator_chat,
                "repo": inc["repo"], "pr": inc["pr_number"],
                "check": inc["check_name"], "at": now,
                "message": stage_message(inc, stage),
            }
            due_key = "due:" + inc["next_action_due"]
            if _clean_chat(action["target_chat"]) is None:
                # Undeliverable (coordinator B2 ruling, round 2):
                # the incident is recorded but has no author/chat
                # (or the stage's escalation chat is unset). Never
                # call the sender, never stamp sent_at, never drop
                # the incident: record the firing internally and let
                # the ladder advance, so it keeps escalating.
                self._undeliverable_count = getattr(
                    self, "_undeliverable_count", 0) + 1
                if not self.store.delivery_exists_for(
                        inc["id"], stage, due_key + ":undeliverable"):
                    # Round-3 minor: cap the audit growth - an
                    # open undeliverable incident otherwise gains a
                    # row per firing (~288/day on the backup stage).
                    # One row per incident+stage per hour is kept;
                    # the firing itself still counts and advances.
                    hour_ago = store_mod.fmt_ts(
                        store_mod.parse_ts(now)
                        - timedelta(hours=1))
                    if not self.store.undeliverable_recorded_since(
                            inc["id"], stage, hour_ago):
                        self.store.record_delivery(
                            inc["id"], stage, now,
                            detail=due_key + ":undeliverable")
                        log.warning("undeliverable %s for %s: no"
                                    " target chat", stage, inc["id"])
                # Round-5 M-C: when a delivery row for this exact
                # firing already exists (the crash window: the
                # send and its record committed, the advance did
                # not, and the chat has since vanished), the
                # advance stamps sent_at from that row like the
                # delivered branch does - the undeliverable
                # branch used to pass no delivered_at, so the
                # stamp was lost and the healed incident stayed
                # un-ACKable.
                self._advance(
                    inc, stage, now,
                    delivered_at=self.store.delivery_time_for(
                        inc["id"], stage, due_key))
                inc = self.store.get_incident(inc["id"])
                continue
            # DECISION (fix M-G, round 2): record-first is
            # REVERSED. The delivery row records a successful send
            # only: the sender runs first; on success the row is
            # written with the (incident, stage, due-time)
            # idempotency key and _advance stamps sent_at; on
            # sender failure a "<stage>_failed" audit row is
            # written, the stage does NOT advance, sent_at is NOT
            # stamped, and the same firing retries next tick. The
            # accepted cost is a narrow duplicate-send window (a
            # crash between a successful send and its record can
            # re-send once); the rejected alternative was
            # record-first's lost send with a false sent_at - a
            # duplicate wake is visible and recoverable, a lost
            # wake with a false audit trail is not.
            # Fix M7 (round 4): the adjacent window - a crash
            # AFTER the record commit but BEFORE the advance
            # commit - is closed by stamping sent_at from the
            # delivery row's own `at` when the row already exists,
            # never from the recovering tick's `now`: the row's
            # time is when the message actually went out, and an
            # ACK sent in between must compare against that.
            delivered_at = now
            if not self.store.delivery_exists_for(inc["id"], stage,
                                                  due_key):
                try:
                    self.sender(action)
                except Exception:
                    log.exception("send failed for %s stage %s;"
                                  " firing will retry next tick",
                                  inc["id"], stage)
                    # Round-4 minor: the failure audit row is
                    # written once per firing - a permanently
                    # failing sender used to add one identical
                    # row per tick, forever.
                    if not self.store.delivery_exists_for(
                            inc["id"], stage + "_failed", due_key):
                        self.store.record_delivery(
                            inc["id"], stage + "_failed", now,
                            detail=due_key)
                    break
                self.store.record_delivery(inc["id"], stage, now,
                                           detail=due_key)
                out.append(action)
            else:
                delivered_at = self.store.delivery_time_for(
                    inc["id"], stage, due_key) or now
            self._advance(inc, stage, now, delivered_at=delivered_at)
            inc = self.store.get_incident(inc["id"])
        return out

    def _advance(self, inc, stage, now, delivered_at=None):
        # Ruling 2026-12-06: the ladder is anchored to detected_at
        # (relay receipt), not red_at.
        # Fix B1 (round 4): sent_at is stamped on the FIRST
        # successful delivery of ANY stage, not only the send
        # stage. An incident born unregistered fires its send
        # stage undeliverable (delivered_at None, no stamp); when
        # the registration heals and the resend really delivers,
        # the incident must become ACK-able - record_ack rejects
        # every ACK while sent_at is None, so the send-only stamp
        # left healed incidents permanently un-ACKable, paging
        # backup every 300s forever. delivered_at is passed only
        # by a firing that actually sent: an undeliverable firing
        # never stamps, so sent_at is never asserted for a
        # message that was not sent (fix M-G invariant).
        anchor = store_mod.parse_ts(inc["detected_at"] or inc["red_at"])
        if stage == "send":
            fields = {"stage": "resend",
                      "next_action_due": store_mod.fmt_ts(
                          anchor + timedelta(seconds=NEXT_DUE["send"]))}
        elif stage in ("resend", "escalate"):
            fields = {"stage": NEXT_STAGE[stage],
                      "next_action_due": store_mod.fmt_ts(
                          anchor + timedelta(seconds=NEXT_DUE[stage]))}
        elif stage == "takeover":
            # Fix M15: the clock never stamps takeover_at; only
            # Store.record_takeover (an explicit event) does.
            fields = {"stage": "backup",
                      "next_action_due": store_mod.fmt_ts(
                          anchor + timedelta(
                              seconds=NEXT_DUE["takeover"]))}
        elif stage == "backup":
            # Fix M14: at most one backup per tick — when far behind,
            # the next backup is due one interval from now, not from
            # the stale due time.
            fields = {"stage": "backup",
                      "next_action_due": store_mod.fmt_ts(
                          store_mod.parse_ts(now)
                          + timedelta(seconds=BACKUP_EVERY))}
        elif stage == "remind":
            fields = {"stage": "done", "next_action_due": None}
        else:
            return
        if delivered_at is not None \
                and not store_mod._parse_iso(inc.get("sent_at")
                                             or ""):
            # Round-6 n5: an UNPARSEABLE sent_at counts as
            # unset for the stamp - the old truthiness check
            # left a corrupted stamp ('garbage' is truthy) in
            # place forever in-session, so the incident stayed
            # un-ACKable until a reopen's repair cleared it.
            fields["sent_at"] = delivered_at
        self.store.update_incident(inc["id"], **fields)


def main():
    parser = argparse.ArgumentParser(
        description="gate-signal escalation driver")
    parser.add_argument("--db", default=os.path.expanduser(
        "~/workspace/gate-signal-relay/data/relay.db"))
    parser.add_argument("--interval", type=int, default=5,
                        help="seconds between ticks (default 5)")
    parser.add_argument("--bridge-outbox", default=None,
                        help="bridge outbox JSONL (default: next to the db)")
    parser.add_argument("--takeover", default=None,
                        help="record a coordinator takeover for this"
                             " incident id and exit")
    parser.add_argument("--by", default=None,
                        help="who took over (with --takeover)")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.interval <= 0:
        # Round-5 minor: a zero/negative interval was accepted
        # silently and busy-looped the driver (or crashed
        # time.sleep in the poller). argparse owns CLI-shape
        # errors.
        parser.error("--interval must be positive")
    # Round-4 minor: resolve symlinks once so the db, its lock
    # and the default outbox all name the same real files.
    # Round-5 minor: an explicitly passed --bridge-outbox is
    # resolved too - it used to bypass the realpath the db
    # gets, so the same file could be named two ways.
    args.db = os.path.realpath(args.db)
    if args.bridge_outbox:
        args.bridge_outbox = os.path.realpath(args.bridge_outbox)
    logging.basicConfig(level=logging.INFO)
    # Round-3 minor: a bare --db filename has dirname "" and
    # makedirs("") raised; only create a directory when named.
    _db_dir = os.path.dirname(args.db)
    if _db_dir:
        os.makedirs(_db_dir, exist_ok=True)
    if args.takeover and not args.by:
        parser.error("--takeover requires --by (fix N5)")
    # Fix M-C: same single-writer flock as poller.main - a second
    # driver (poller or standalone engine) refuses to start.
    # Round-3 minor: the flock is taken BEFORE the Store is built
    # and --takeover no longer bypasses it - a locked-out run used
    # to create the DB file anyway (rc 3 with side effects) and a
    # takeover recorded under a running driver (rc 0), leaving the
    # M-C double-action window open on this path.
    # Round-6 m23: the lock is store.acquire_driver_lock -
    # sidecar flock plus an inode-keyed flock on the DB file
    # itself, so a hardlink/bind-mount alias cannot run a
    # second driver on the same store.
    lock_handle = store_mod.acquire_driver_lock(args.db)
    if lock_handle is None:
        # Round-5 minor: diagnostics go to stderr (poller.main
        # already did); on stdout the refusal line corrupted
        # the JSON summary stream a supervisor parses.
        print("another gate-signal driver holds %s.lock; exiting"
              % args.db, file=sys.stderr)
        return 3
    try:
        store = store_mod.Store(args.db)
    except Exception:
        # Round-5 minor: Store() sat outside any guard in both
        # mains, so a corrupt DB or a schema failure killed the
        # driver with a traceback and no JSON record.
        log.exception("cannot open the store at %s", args.db)
        lock_handle.close()
        return 2
    if args.takeover:
        row = store.record_takeover(args.takeover, store_mod.now_ts(),
                                    by=args.by)
        print(json.dumps(row))
        lock_handle.close()
        return 0 if row else 2
    registration = registration_mod.default_registration()
    if isinstance(registration,
                  registration_mod.NullRegistrationSource):
        print("WARNING: no registration source configured (env"
              " GATE_SIGNAL_REGISTRATION_FILE); incidents will be"
              " recorded but UNDELIVERABLE (fix RB2)",
              file=sys.stderr)
    # Round-4 minor: startup_problem() is called ONCE (it logs
    # and re-reads the file; the old code called it twice).
    problem = registration.startup_problem() \
        if hasattr(registration, "startup_problem") else None
    if problem:
        print("WARNING: %s; incidents will be recorded but"
              " UNDELIVERABLE until it is fixed" % problem,
              file=sys.stderr)
    eng = Engine(store, registration=registration)
    outbox = args.bridge_outbox or str(
        Path(args.db).parent / "bridge-outbox.jsonl")
    while True:
        # Fix M7 (round 3): intake and tick are contained
        # SEPARATELY - they used to share one try, so one bad
        # intake step (e.g. the outbox path is a directory) skipped
        # the tick entirely, unlike poller.main. A failure in
        # either is reported in the --once exit code, never hidden.
        failed = False
        try:
            intake = consume_bridge_outbox(store, outbox,
                                           registration)
        except Exception:
            log.exception("bridge intake failed, continuing")
            intake = {"acks": 0, "receipts": 0, "acks_rejected": 0}
            failed = True
        try:
            actions = eng.tick()
            print(json.dumps({"intake": intake,
                              "actions": len(actions),
                              "undeliverable":
                                  eng.last_undeliverable}))
        except Exception:
            # Round-5 M-G: a failed tick used to print NOTHING -
            # the one run a supervisor inspects had no
            # machine-readable record (poller.main prints a
            # failure summary since round 4). Mirror it.
            # Round-6 n4: the failure summary reports
            # undeliverable as None (unknown) - the old text
            # printed the PREVIOUS tick's count as if current;
            # poller.main already did this, the engine side of
            # the same defect was missed in round 5.
            log.exception("escalation tick failed, continuing")
            print(json.dumps({"intake": intake, "actions": 0,
                              "undeliverable": None,
                              "tick_error": True}))
            failed = True
        if args.once:
            lock_handle.close()
            return 1 if failed else 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
