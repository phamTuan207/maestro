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

    def test_new_attempt_supersedes_same_provider_only(self):
        st = self.make_store()
        first = ingest_payload(st, check_run_payload())
        second = ingest_payload(st, check_run_payload(
            id=90000000003, check_suite={"id": 90000000004},
            completed_at=ts(120)), now=ts(120))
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
