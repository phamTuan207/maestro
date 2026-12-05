"""Tests for the gate-signal relay core (store, receiver, engine, poller).

Stdlib unittest only. File-backed stores live in a scratch directory
next to this file (never /tmp) and are removed on teardown.
Run: python3 -m unittest discover -s tests -p 'test_gate_signal.py' -v
"""

import hashlib
import hmac
import http.client
import json
import shutil
import sys
import threading
import unittest
from datetime import timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine as engine_mod
import poller
import receiver
import store as store_mod
from store import Store

REPO_ID = 1411568962
REPO = "phamTuan207/computer-use-wayland"
SHA = "de2431935a95268f49df5a5a7144e5b96938d655"
T0 = "2026-12-05T13:38:00Z"
REQUIRED = {"arch-guard"}
REGISTRATION = {(REPO_ID, 1372): {"author": "momo", "target_chat": "momo-main"}}
API = "https://api.github.com"
SECRET = "test-webhook-secret"


def sign(body_text, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode("utf-8"),
                                body_text.encode("utf-8"),
                                hashlib.sha256).hexdigest()


def ts(seconds):
    return store_mod.fmt_ts(store_mod.parse_ts(T0) + timedelta(seconds=seconds))


def check_run_payload(**overrides):
    cr = {
        "id": 90000000001, "name": "arch-guard", "head_sha": SHA,
        "status": "completed", "conclusion": "failure",
        "started_at": T0, "completed_at": T0,
        "check_suite": {"id": 90000000002}, "app": {"id": 123},
        "html_url": "https://github.com/%s/pull/1372/checks"
                    "?check_run_id=90000000001" % REPO,
        "pull_requests": [{"number": 1372}],
    }
    cr.update(overrides)
    return {"repository": {"id": REPO_ID, "full_name": REPO},
            "check_run": cr}


def ingest_payload(store, payload, now=T0):
    return receiver.handle_event(store, "check_run", payload,
                                 REQUIRED, REGISTRATION, now=now)


def make_event(**overrides):
    event = {
        "repo_id": REPO_ID, "repo": REPO, "pr": 1372, "sha": SHA,
        "source": "suite", "check_name": "arch-guard", "provider_id": 42,
        "run_id": 555, "attempt": 1, "app_id": None,
        "conclusion": "failure", "outcome": "red", "red_at": T0,
        "url": "https://github.com/%s/pull/1372" % REPO,
    }
    event.update(overrides)
    return event


class GateSignalTest(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(__file__).resolve().parent / ".scratch"
        self.scratch.mkdir(exist_ok=True)
        self.stores = []

    def tearDown(self):
        for st in self.stores:
            st.close()
        shutil.rmtree(self.scratch, ignore_errors=True)

    def make_store(self, name="relay.db"):
        st = Store(self.scratch / (self._testMethodName + "-" + name))
        self.stores.append(st)
        return st

    def make_sent_incident(self, st):
        result = ingest_payload(st, check_run_payload())
        self.assertEqual(result["status"], "created")
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        actions = eng.tick(T0)
        self.assertEqual([a["kind"] for a in actions], ["send"])
        inc = st.get_incident(result["incident"]["id"])
        self.assertEqual(inc["sent_at"], T0)
        return inc, sent

    # -- dedupe ---------------------------------------------------------

    def test_dedupe_webhook_poll_replay(self):
        st = self.make_store()
        payload = check_run_payload()
        events, error = receiver.payload_to_events("check_run", payload)
        self.assertIsNone(error)
        first = receiver.ingest(st, events[0], REQUIRED, REGISTRATION, now=T0)
        self.assertEqual(first["status"], "created")
        # Poll lane: the same normalized event again.
        second = receiver.ingest(st, dict(events[0]), REQUIRED,
                                 REGISTRATION, now=ts(10))
        self.assertEqual(second["status"], "duplicate")
        # Replay lane: the webhook payload redelivered.
        third = ingest_payload(st, payload, now=ts(20))
        self.assertEqual(third["status"], "duplicate")
        self.assertEqual(st.count_incidents(), 1)

    # -- durable before 200 ----------------------------------------------

    def _serve(self, handler_class):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_class)
        server.handle_error = lambda *args: None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server

    def _post(self, server, payload, secret=SECRET, signature=None):
        body = json.dumps(payload)
        headers = {"X-GitHub-Event": "check_run",
                   "Content-Type": "application/json"}
        if signature is not None:
            headers["X-Hub-Signature-256"] = signature
        elif secret is not None:
            headers["X-Hub-Signature-256"] = sign(body, secret)
        conn = http.client.HTTPConnection(
            "127.0.0.1", server.server_address[1], timeout=10)
        conn.request("POST", "/webhook", body, headers)
        response = conn.getresponse()
        response.read()
        conn.close()
        return response.status

    def test_webhook_200_after_write(self):
        st = self.make_store()
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET))
        try:
            code = self._post(server, check_run_payload())
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(code, 200)
        self.assertEqual(st.count_incidents(), 1)

    def test_b5_webhook_hmac_required(self):
        # Fix B5: unsigned, badly signed and forged deliveries are
        # rejected before ingest; no secret configured fails closed.
        st = self.make_store()
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET))
        try:
            unsigned = self._post(server, check_run_payload(),
                                  secret=None)
            forged = self._post(server, check_run_payload(),
                                secret="attacker-secret")
            wrong_body = self._post(
                server, check_run_payload(id=90000000007),
                signature=sign(json.dumps(check_run_payload())))
            good = self._post(server, check_run_payload())
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(unsigned, 401)
        self.assertEqual(forged, 401)
        self.assertEqual(wrong_body, 401)
        self.assertEqual(good, 200)
        self.assertEqual(st.count_incidents(), 1)
        closed = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=None))
        try:
            refused = self._post(closed, check_run_payload())
        finally:
            closed.shutdown()
            closed.server_close()
        self.assertEqual(refused, 503)
        self.assertEqual(st.count_incidents(), 1)

    def test_durable_before_response_crash(self):
        db = self.scratch / (self._testMethodName + "-crash.db")
        st = Store(db)
        self.stores.append(st)

        class BoomHandler(receiver.make_handler(
                st, REQUIRED, REGISTRATION, secret=SECRET)):
            def send_response(self, code, message=None):
                raise RuntimeError("response step crashed")

        server = self._serve(BoomHandler)
        try:
            with self.assertRaises(Exception):
                self._post(server, check_run_payload())
        finally:
            server.shutdown()
            server.server_close()
        fresh = Store(db)
        self.stores.append(fresh)
        self.assertEqual(fresh.count_incidents(), 1)

    # -- ACK match rule ----------------------------------------------------

    def test_ack_valid_closes_and_latency(self):
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        accepted, reason = st.record_ack(
            inc["id"], text="ACK " + inc["id"], chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertTrue(accepted, reason)
        after = st.get_incident(inc["id"])
        self.assertEqual(after["owner_ack_at"], ts(42))
        self.assertEqual(after["status"], "acked")
        self.assertEqual(st.ack_latency_seconds(inc["id"]), 42.0)

    def test_ack_rejections(self):
        cases = [
            ("wrong sender", {"sender_id": "morgiana"}),
            ("wrong chat", {"chat_id": "other-chat"}),
            ("unverified sender", {"sender_verified": False}),
            ("not after sent_at", {"msg_ts": T0}),
            ("extra words", {"text": None}),  # replaced below
        ]
        for name, override in cases:
            with self.subTest(case=name):
                st = self.make_store(name.replace(" ", "_") + ".db")
                inc, _ = self.make_sent_incident(st)
                kwargs = {"text": "ACK " + inc["id"], "chat_id": "momo-main",
                          "sender_id": "momo", "sender_verified": True,
                          "msg_ts": ts(42)}
                kwargs.update(override)
                if name == "extra words":
                    kwargs["text"] = "ACK " + inc["id"] + " thanks"
                accepted, _ = st.record_ack(inc["id"], **kwargs)
                self.assertFalse(accepted)
                after = st.get_incident(inc["id"])
                self.assertEqual(after["status"], "open")
                self.assertIsNone(after["owner_ack_at"])

    def test_ack_second_reply_is_late(self):
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        kwargs = {"text": "ACK " + inc["id"], "chat_id": "momo-main",
                  "sender_id": "momo", "sender_verified": True}
        accepted, _ = st.record_ack(inc["id"], msg_ts=ts(42), **kwargs)
        self.assertTrue(accepted)
        accepted, reason = st.record_ack(inc["id"], msg_ts=ts(50), **kwargs)
        self.assertFalse(accepted)
        self.assertEqual(reason, "incident no longer open")

    def test_b9_fractional_red_at_normalized(self):
        # Fix B9: fractional-seconds and offset red_at forms are
        # accepted and stored canonically instead of poisoning tick.
        st = self.make_store()
        frac = receiver.ingest(
            st, make_event(red_at="2026-12-05T13:38:00.500Z"),
            REQUIRED, REGISTRATION, now=T0)
        self.assertEqual(frac["status"], "created")
        self.assertEqual(frac["incident"]["red_at"], T0)
        offset = receiver.ingest(
            st, make_event(provider_id=45, run_id=556,
                           red_at="2026-12-05T20:38:00+07:00"),
            REQUIRED, REGISTRATION, now=T0)
        self.assertEqual(offset["status"], "created")
        self.assertEqual(offset["incident"]["red_at"], T0)
        bad = receiver.ingest(st, make_event(provider_id=46, run_id=557,
                                             red_at="not-a-date"),
                              REQUIRED, REGISTRATION, now=T0)
        self.assertEqual(bad["status"], "malformed")
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        kinds = [a["kind"] for a in eng.tick(T0)]
        self.assertEqual(kinds, ["send", "send"])

    def test_b9_poisoned_row_does_not_starve_tick(self):
        # Fix B9: a legacy row with an unparseable timestamp (written
        # directly, bypassing ingest validation) cannot abort tick.
        st = self.make_store()
        good, _ = self.make_sent_incident(st)
        st.conn.execute(
            "INSERT INTO incidents (id, repo_id, pr_number, head_sha,"
            " source_type, check_name, provider_id, run_id, attempt,"
            " red_at, detected_at, status, stage, next_action_due)"
            " VALUES ('gs-poisoned', ?, 1372, ?, 'suite', 'arch-guard',"
            " 99, 999, 1, 'not-a-date', 'also-bad', 'open', 'send', ?)",
            (REPO_ID, SHA, T0))
        st.conn.commit()
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        actions = eng.tick(ts(30))
        self.assertEqual([a["kind"] for a in actions], ["resend"])
        self.assertEqual(actions[0]["incident_id"], good["id"])

    def test_minor_ack_fractional_msg_ts(self):
        # Fix (minor): an ACK 500ms after a later send is fresh; the
        # old lexicographic compare rejected fractional msg_ts.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        accepted, reason = st.record_ack(
            inc["id"], text="ACK " + inc["id"], chat_id="momo-main",
            sender_id="momo", sender_verified=True,
            msg_ts="2026-12-05T13:38:42.500Z")
        self.assertTrue(accepted, reason)
        self.assertEqual(st.get_incident(inc["id"])["owner_ack_at"], ts(42))

    def test_minor_concurrent_ack_first_wins(self):
        # Fix (minor): two concurrent valid ACKs — exactly one wins.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        db_path = st.path
        results = []
        barrier = threading.Barrier(2)

        def ack():
            other = Store(db_path)
            try:
                barrier.wait(timeout=10)
                results.append(other.record_ack(
                    inc["id"], text="ACK " + inc["id"],
                    chat_id="momo-main", sender_id="momo",
                    sender_verified=True, msg_ts=ts(42)))
            finally:
                other.close()

        threads = [threading.Thread(target=ack) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        accepted = [r for r in results if r[0]]
        self.assertEqual(len(results), 2)
        self.assertEqual(len(accepted), 1)

    # -- escalation clock ---------------------------------------------------

    def test_escalation_clock_order(self):
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        self.assertEqual([a["kind"] for a in eng.tick(T0)], ["send"])
        self.assertEqual(eng.tick(ts(29)), [])
        self.assertEqual([a["kind"] for a in eng.tick(ts(30))], ["resend"])
        self.assertEqual([a["kind"] for a in eng.tick(ts(60))], ["escalate"])
        self.assertEqual([a["kind"] for a in eng.tick(ts(120))], ["takeover"])
        self.assertEqual(st.get_incident(iid)["takeover_at"], ts(120))

    def test_late_tick_executes_all_due_in_order(self):
        st = self.make_store()
        ingest_payload(st, check_run_payload())
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        kinds = [a["kind"] for a in eng.tick(ts(400))]
        self.assertEqual(kinds, ["send", "resend", "escalate", "takeover",
                                 "backup"])

    # -- budget guard ---------------------------------------------------------

    @staticmethod
    def fill_rate_log(st, count, at=T0):
        # One transaction: per-row commits are fsync-bound and slow.
        st.conn.executemany("INSERT INTO rate_log (at) VALUES (?)",
                            [(at,)] * count)
        st.conn.commit()

    def test_budget_states(self):
        st = self.make_store()
        self.fill_rate_log(st, 100)
        self.assertEqual(poller.budget_state(st, T0), "ok")
        self.fill_rate_log(st, 750)
        self.assertEqual(poller.budget_state(st, T0), "restricted")
        self.fill_rate_log(st, 50)
        self.assertEqual(poller.budget_state(st, T0), "stop")

    def test_budget_stop_skips_cycle(self):
        st = self.make_store()
        self.fill_rate_log(st, 900)
        client = FakeClient({})
        summary = poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        self.assertEqual(summary["budget"], "stop")
        self.assertEqual(client.calls, 0)

    # -- poller ----------------------------------------------------------------

    def test_poll_cycle_creates_then_dedupes(self):
        st = self.make_store()
        cr = check_run_payload()["check_run"]
        routes = {
            "%s/repos/%s/pulls?state=open&per_page=100" % (API, REPO):
                (200, [{"number": 1372, "head": {"sha": SHA},
                        "base": {"ref": "main"}}], None),
            "%s/repos/%s/branches/main/protection/required_status_checks"
            % (API, REPO): (200, {"contexts": ["arch-guard"]}, None),
            "%s/repos/%s/commits/%s/check-runs?per_page=100" % (API, REPO, SHA):
                (200, {"check_runs": [cr]}, None),
            "%s/repos/%s/actions/runs?head_sha=%s&per_page=100"
            % (API, REPO, SHA): (200, {"workflow_runs": []}, None),
            "%s/repos/%s/commits/%s/status" % (API, REPO, SHA):
                (200, {"statuses": []}, None),
        }
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        first = poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(first["created"], 1)
        second = poller.poll_cycle(st, client, repos, ts(300), REGISTRATION)
        self.assertEqual(second["created"], 0)
        self.assertGreaterEqual(second["duplicates"], 1)
        self.assertEqual(st.count_incidents(), 1)

    # -- green, supersede, malformed, requiredness ------------------------------

    def test_green_self_resolves_unsent_incident(self):
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        green = check_run_payload(id=90000000009, conclusion="success",
                                  completed_at=ts(300))
        outcome = ingest_payload(st, green, now=ts(300))
        self.assertEqual(outcome["status"], "green")
        inc = st.get_incident(iid)
        self.assertEqual(inc["green_at"], ts(300))
        self.assertEqual(inc["status"], "self_resolved")
        self.assertIsNone(inc["next_action_due"])

    def test_b8_check_run_rerun_supersede_rules(self):
        # Fix B8 (supersedes the old same-provider test, whose second
        # payload used a NEW suite: an independent run must NOT be
        # superseded — that expectation was the B8 defect). A re-run
        # inside the same suite by the same app supersedes; a new
        # suite is an independent run and supersedes nothing.
        st = self.make_store()
        first = ingest_payload(st, check_run_payload())
        second = ingest_payload(st, check_run_payload(
            id=90000000003, completed_at=ts(120)), now=ts(120))
        self.assertEqual(second["status"], "created")
        old = st.get_incident(first["incident"]["id"])
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], second["incident"]["id"])
        third = ingest_payload(st, check_run_payload(
            id=90000000005, check_suite={"id": 90000000006},
            app={"id": 999}, completed_at=ts(180)), now=ts(180))
        self.assertEqual(third["status"], "created")
        self.assertEqual(st.get_incident(second["incident"]["id"])["status"],
                         "open")
        self.assertEqual(st.count_incidents(), 3)

    def test_b8_independent_runs_do_not_supersede(self):
        st = self.make_store()
        run_a = receiver.ingest(st, make_event(run_id=555, attempt=1),
                                REQUIRED, REGISTRATION, now=T0)
        run_b = receiver.ingest(
            st, make_event(run_id=777, attempt=1, provider_id=43,
                           red_at=ts(60)),
            REQUIRED, REGISTRATION, now=ts(60))
        self.assertEqual(run_a["status"], "created")
        self.assertEqual(run_b["status"], "created")
        self.assertEqual(st.get_incident(run_a["incident"]["id"])["status"],
                         "open")
        self.assertEqual(st.get_incident(run_b["incident"]["id"])["status"],
                         "open")

    def test_b10_new_attempt_new_incident(self):
        # Fix B10: attempt is part of the identity; attempt 2 of the
        # same run is a new incident and supersedes attempt 1.
        st = self.make_store()
        first = receiver.ingest(st, make_event(attempt=1),
                                REQUIRED, REGISTRATION, now=T0)
        dupe = receiver.ingest(st, make_event(attempt=1),
                               REQUIRED, REGISTRATION, now=ts(10))
        second = receiver.ingest(
            st, make_event(attempt=2, provider_id=44, red_at=ts(120)),
            REQUIRED, REGISTRATION, now=ts(120))
        self.assertEqual(first["status"], "created")
        self.assertEqual(dupe["status"], "duplicate")
        self.assertEqual(second["status"], "created")
        self.assertEqual(st.count_incidents(), 2)
        old = st.get_incident(first["incident"]["id"])
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], second["incident"]["id"])

    def test_m17_late_older_attempt_born_superseded(self):
        # Fix M17: attempt 2 arrives first; attempt 1 arriving later
        # is born superseded and never wakes anyone.
        st = self.make_store()
        second = receiver.ingest(
            st, make_event(attempt=2, provider_id=44, red_at=ts(120)),
            REQUIRED, REGISTRATION, now=ts(120))
        first = receiver.ingest(st, make_event(attempt=1),
                                 REQUIRED, REGISTRATION, now=ts(180))
        self.assertEqual(second["status"], "created")
        self.assertEqual(first["status"], "created")
        late = st.get_incident(first["incident"]["id"])
        self.assertEqual(late["status"], "superseded")
        self.assertEqual(late["superseded_by"], second["incident"]["id"])
        self.assertIsNone(late["next_action_due"])
        self.assertEqual(st.get_incident(second["incident"]["id"])["status"],
                         "open")

    def test_b10_migration_old_schema(self):
        # Fix B10 migration: a pre-fix DB (UNIQUE without attempt) is
        # rebuilt on open and then accepts two attempts of one run.
        import sqlite3
        db = self.scratch / (self._testMethodName + "-old.db")
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE incidents ("
            " id TEXT PRIMARY KEY, repo_id INTEGER NOT NULL, repo TEXT,"
            " pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL,"
            " source_type TEXT NOT NULL, check_name TEXT NOT NULL,"
            " provider_id INTEGER NOT NULL, run_id INTEGER NOT NULL,"
            " attempt INTEGER NOT NULL, app_id INTEGER, conclusion TEXT,"
            " author TEXT, target_chat TEXT, url TEXT, red_at TEXT,"
            " detected_at TEXT, sent_at TEXT, owner_ack_at TEXT,"
            " takeover_at TEXT, green_at TEXT,"
            " status TEXT NOT NULL DEFAULT 'open',"
            " stage TEXT NOT NULL DEFAULT 'send', next_action_due TEXT,"
            " superseded_by TEXT,"
            " UNIQUE (repo_id, pr_number, head_sha, source_type,"
            " check_name, provider_id, run_id))")
        conn.commit()
        conn.close()
        st = Store(db)
        self.stores.append(st)
        first = receiver.ingest(st, make_event(attempt=1),
                                REQUIRED, REGISTRATION, now=T0)
        second = receiver.ingest(
            st, make_event(attempt=2, provider_id=44, red_at=ts(60)),
            REQUIRED, REGISTRATION, now=ts(60))
        self.assertEqual(first["status"], "created")
        self.assertEqual(second["status"], "created")
        self.assertEqual(st.count_incidents(), 2)

    def test_b2_green_matches_full_lineage(self):
        # Fix B2: a green closes only its own lineage.
        st = self.make_store()
        red = receiver.ingest(st, make_event(
            source="check_run", provider_id=90000000001, run_id=222,
            attempt=0, app_id=123), REQUIRED, REGISTRATION, now=T0)
        self.assertEqual(red["status"], "created")
        iid = red["incident"]["id"]
        # A status green with the same check name: different source.
        outcome = receiver.ingest(st, make_event(
            source="status", provider_id=777, run_id=0, attempt=0,
            app_id=None, outcome="green", red_at=ts(300)),
            REQUIRED, REGISTRATION, now=ts(300))
        self.assertEqual(outcome["matched"], 0)
        # A suite green from a different run.
        outcome = receiver.ingest(st, make_event(
            source="suite", provider_id=90000000009, run_id=999,
            attempt=1, app_id=None, outcome="green", red_at=ts(300)),
            REQUIRED, REGISTRATION, now=ts(300))
        self.assertEqual(outcome["matched"], 0)
        # A check_run green from a different app in the same suite.
        outcome = receiver.ingest(st, make_event(
            source="check_run", provider_id=90000000010, run_id=222,
            attempt=0, app_id=999, outcome="green", red_at=ts(300)),
            REQUIRED, REGISTRATION, now=ts(300))
        self.assertEqual(outcome["matched"], 0)
        self.assertEqual(st.get_incident(iid)["status"], "open")
        # The matching green: same suite, same app, new check_run id.
        outcome = receiver.ingest(st, make_event(
            source="check_run", provider_id=90000000011, run_id=222,
            attempt=0, app_id=123, outcome="green", red_at=ts(300)),
            REQUIRED, REGISTRATION, now=ts(300))
        self.assertEqual(outcome["matched"], 1)
        self.assertEqual(st.get_incident(iid)["status"], "self_resolved")

    def test_malformed_and_not_required(self):
        st = self.make_store()
        no_pr = check_run_payload(pull_requests=[])
        self.assertEqual(ingest_payload(st, no_pr)["status"], "malformed")
        events, _ = receiver.payload_to_events("check_run",
                                               check_run_payload())
        result = receiver.ingest(st, events[0], {"other-check"},
                                 REGISTRATION, now=T0)
        self.assertEqual(result["status"], "not-required")
        result = receiver.ingest(st, events[0], None, REGISTRATION, now=T0)
        self.assertEqual(result["status"], "not-required")
        self.assertEqual(st.count_incidents(), 0)

    # -- end to end ---------------------------------------------------------------

    def test_end_to_end_lifecycle(self):
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        self.assertEqual(result["status"], "created")
        iid = result["incident"]["id"]
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        actions = eng.tick(T0)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["kind"], "send")
        self.assertIn("Reply exactly: ACK " + iid, actions[0]["message"])
        inc = st.get_incident(iid)
        self.assertEqual(inc["sent_at"], T0)
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main", sender_id="momo",
            sender_verified=True, msg_ts=ts(42),
            replied_to_id="msg-1")
        self.assertTrue(accepted, reason)
        inc = st.get_incident(iid)
        self.assertEqual(inc["owner_ack_at"], ts(42))
        self.assertEqual(st.ack_latency_seconds(iid), 42.0)


class FakeClient:
    def __init__(self, routes):
        self.routes = routes
        self.calls = 0

    def get(self, url, etag=None):
        self.calls += 1
        return self.routes.get(url, (404, None, None))


if __name__ == "__main__":
    unittest.main()
