"""Tests for the gate-signal relay core (store, receiver, engine, poller).

Stdlib unittest only. File-backed stores live in a per-test unique
scratch directory under the runtime area (never /tmp): pid, test
method and a random suffix, so concurrent suite processes can
never share or delete each other's databases (fix round 2,
hermeticity). Teardown removes only the test's own directory.
Run: python3 -m unittest discover -s tests -p 'test_gate_signal.py' -v
"""

import fcntl
import hashlib
import hmac
import http.client
import json
import os
import shutil
import sqlite3
import sys
import threading
import unittest
import uuid
from unittest import mock
from datetime import timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine as engine_mod
import poller
import receiver
import registration as registration_mod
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
        # Scratch databases live OUTSIDE the repo tree (runtime
        # area), so a test run can never dirty the worktree.
        # Hermeticity (round 2): the directory is unique per test -
        # pid, method name and a random suffix - because the old
        # shared root let concurrent suite processes rmtree each
        # other's live databases (disk I/O errors, 38/49 flakes).
        base = Path(os.environ.get(
            "GATE_SIGNAL_TEST_SCRATCH",
            os.path.expanduser(
                "~/workspace/gate-signal-relay/test-scratch")))
        self.scratch = base / ("%d-%s-%s" % (
            os.getpid(), self._testMethodName, uuid.uuid4().hex[:8]))
        self.scratch.mkdir(parents=True, exist_ok=True)
        self.stores = []

    def tearDown(self):
        for st in self.stores:
            try:
                st.close()
            except Exception:
                pass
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

    def _post_raw(self, server, body_text, event="check_run"):
        conn = http.client.HTTPConnection(
            "127.0.0.1", server.server_address[1], timeout=10)
        conn.request("POST", "/webhook", body_text,
                     {"X-GitHub-Event": event,
                      "Content-Type": "application/json",
                      "X-Hub-Signature-256": sign(body_text)})
        response = conn.getresponse()
        response.read()
        conn.close()
        return response.status

    def test_m16_malformed_payload_shapes(self):
        # Fix M16: non-object payloads and malformed PR entries get
        # a clean 400, never a crashed handler thread; oversized
        # bodies get a 413.
        st = self.make_store()
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET))
        try:
            for body in ("[1,2]", "null", '"hello"', "42"):
                with self.subTest(body=body):
                    self.assertEqual(self._post_raw(server, body), 400)
            bad_pr = check_run_payload(pull_requests=[{}])
            self.assertEqual(self._post(server, bad_pr), 400)
            big = json.dumps({"pad": "x" * (receiver.MAX_BODY + 1)})
            self.assertEqual(self._post_raw(server, big), 413)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(st.count_incidents(), 0)

    def test_m11_drain_bounded_and_server_survives(self):
        # Round-4 M11: the round-3 drain read the DECLARED
        # Content-Length with no cap and no timeout, before
        # authentication - a client claiming a huge length and
        # trickling pinned the handler thread forever. The
        # drain is now capped at MAX_BODY under a socket
        # timeout; a fully-sent oversized body still gets its
        # deterministic 413 and the server stays responsive.
        st = self.make_store()
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET))
        try:
            big = "x" * (receiver.MAX_BODY + 100000)
            self.assertEqual(self._post_raw(server, big), 413)
            self.assertEqual(
                self._post(server, check_run_payload()), 200)
        finally:
            server.shutdown()
            server.server_close()

    def test_m11_drain_trickle_times_out(self):
        # Round-4 M11: headers claim an astronomical length and
        # no body ever arrives - the handler must still resolve
        # the connection (413) within the drain timeout instead
        # of blocking on rfile.read forever.
        import socket
        st = self.make_store()
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET))
        try:
            with mock.patch.object(receiver, "DRAIN_TIMEOUT_SECONDS",
                                   1):
                sock = socket.create_connection(
                    ("127.0.0.1", server.server_address[1]),
                    timeout=10)
                try:
                    sock.sendall(
                        b"POST /webhook HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Content-Length: 1099511627776\r\n"
                        b"\r\n")
                    sock.settimeout(10)
                    data = b""
                    try:
                        while b"\r\n\r\n" not in data:
                            chunk = sock.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                    except socket.timeout:
                        self.fail("drain did not time out; the"
                                  " handler thread stayed pinned")
                    self.assertIn(b"413", data.split(b"\r\n")[0])
                finally:
                    sock.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_mf_drain_slow_dribble_hits_total_deadline(self):
        # Round-5 M-F (MAJOR): the drain timeout was PER-READ,
        # so a client dribbling one byte per interval (each
        # read inside its own timeout) pinned the handler
        # thread indefinitely; and the normal-path body read
        # had no timeout at all. The drain is bounded by a
        # total deadline now, and the normal read carries the
        # same bound.
        import socket
        import time
        st = self.make_store()
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET))
        try:
            with mock.patch.object(receiver, "DRAIN_TIMEOUT_SECONDS",
                                   2):
                # (a) Oversized body, slow-dribbled: the 413
                # must arrive at the total deadline (~2s), not
                # after the whole dribble.
                sock = socket.create_connection(
                    ("127.0.0.1", server.server_address[1]),
                    timeout=10)
                try:
                    sock.sendall(
                        b"POST /webhook HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Content-Length: %d\r\n\r\n"
                        % (receiver.MAX_BODY + 1000))
                    stop = threading.Event()

                    def dribble():
                        while not stop.is_set():
                            try:
                                sock.sendall(b"x")
                            except OSError:
                                return
                            time.sleep(0.25)

                    thread = threading.Thread(target=dribble,
                                              daemon=True)
                    thread.start()
                    sock.settimeout(8)
                    started = time.monotonic()
                    data = b""
                    try:
                        while b"\r\n\r\n" not in data:
                            chunk = sock.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                    except socket.timeout:
                        self.fail("slow-dribble drain was not"
                                  " bounded by a total deadline")
                    elapsed = time.monotonic() - started
                    stop.set()
                    self.assertIn(b"413", data.split(b"\r\n")[0])
                    self.assertLess(elapsed, 6)
                finally:
                    stop.set()
                    sock.close()
                # (b) Normal-path body that stalls mid-send:
                # the connection must resolve (drop) within the
                # bound instead of pinning the thread.
                sock = socket.create_connection(
                    ("127.0.0.1", server.server_address[1]),
                    timeout=10)
                try:
                    sock.sendall(
                        b"POST /webhook HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Content-Length: 100\r\n\r\n"
                        b"0123456789")
                    sock.settimeout(8)
                    started = time.monotonic()
                    try:
                        data = sock.recv(4096)
                    except (ConnectionResetError, BrokenPipeError):
                        data = b""
                    except socket.timeout:
                        self.fail("stalled body read had no"
                                  " timeout; the handler thread"
                                  " stayed pinned")
                    self.assertEqual(data, b"")
                    self.assertLess(time.monotonic() - started, 6)
                finally:
                    sock.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_r7m6_body_read_timeout_drops_cleanly(self):
        # Round-7 R7-m6 (MINOR): round-6 n8 fixed the receiver
        # body-read path (a read that misses the total deadline
        # is caught and logged as a clean warning, dropping the
        # connection, instead of the TimeoutError propagating
        # out of do_POST as a handler traceback) but shipped
        # with live-probe evidence only - no suite pin. This is
        # the pin: a stalled normal-path body drops at the
        # deadline WITH the warning logged, and the server
        # keeps serving afterwards.
        import socket
        import time
        st = self.make_store()
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET))
        try:
            with mock.patch.object(receiver,
                                   "DRAIN_TIMEOUT_SECONDS", 1):
                sock = socket.create_connection(
                    ("127.0.0.1", server.server_address[1]),
                    timeout=10)
                try:
                    sock.sendall(
                        b"POST /webhook HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Content-Length: 100\r\n\r\n"
                        b"0123456789")
                    sock.settimeout(8)
                    started = time.monotonic()
                    with self.assertLogs(
                            "gate-signal.receiver",
                            level="WARNING") as logs:
                        try:
                            data = sock.recv(4096)
                        except (ConnectionResetError,
                                BrokenPipeError):
                            data = b""
                        except socket.timeout:
                            self.fail("stalled body read was not"
                                      " bounded by the deadline")
                    self.assertEqual(data, b"")
                    self.assertLess(time.monotonic() - started, 6)
                    self.assertTrue(any(
                        "did not complete" in line
                        for line in logs.output), logs.output)
                finally:
                    sock.close()
            # The server survived the drop and still serves.
            status = self._post(server, check_run_payload())
            self.assertEqual(status, 200)
        finally:
            server.shutdown()
            server.server_close()

    def test_r7m6_reply_resets_socket_timeout(self):
        # Round-7 R7-m6 (MINOR), the other half of n8: _reply
        # resets the socket timeout the body reads left at the
        # deadline remainder, so a reply written just inside
        # its deadline is not lost to the leftover timeout.
        import io
        st = self.make_store()
        handler_class = receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET)
        handler = object.__new__(handler_class)
        timeouts = []

        class FakeConnection:
            def settimeout(self, value):
                timeouts.append(value)

        handler.connection = FakeConnection()
        handler.wfile = io.BytesIO()
        handler.send_response = lambda code: None
        handler.send_header = lambda *args: None
        handler.end_headers = lambda: None
        handler._reply(200, {"status": "created"})
        self.assertEqual(timeouts,
                         [receiver.DRAIN_TIMEOUT_SECONDS])
        self.assertIn(b"created", handler.wfile.getvalue())

    def test_mh_app_id_range_validated(self):
        # Round-5 M-H (MAJOR): app_id got the type check but
        # not the range check the other id fields get - a
        # negative app_id, or one past SQLite's int64, passed
        # validation.
        for bad in (-1, 2 ** 63):
            with self.subTest(app_id=bad):
                self.assertIsNotNone(
                    receiver.validate_event(make_event(app_id=bad)))
        self.assertIsNone(
            receiver.validate_event(make_event(app_id=2 ** 63 - 1)))

    def test_m37_webhook_path_ignores_query_string(self):
        # Round-5 minor: do_POST matched the path exactly, so
        # a delivery to /webhook?delivery=... 404ed. The path
        # component is compared now.
        st = self.make_store()
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET))
        try:
            body = json.dumps(check_run_payload())
            conn = http.client.HTTPConnection(
                "127.0.0.1", server.server_address[1], timeout=10)
            conn.request(
                "POST", "/webhook?delivery=abc", body,
                {"X-GitHub-Event": "check_run",
                 "Content-Type": "application/json",
                 "X-Hub-Signature-256": sign(body)})
            response = conn.getresponse()
            response.read()
            conn.close()
            self.assertEqual(response.status, 200)
            self.assertEqual(st.count_incidents(), 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_m29_padded_secret_is_stripped_at_load(self):
        # Round-5 minor: a secret pasted with a trailing
        # newline loaded fine and then failed every HMAC
        # comparison - every delivery 401ed and (until this
        # round) nothing logged why. The secret is stripped
        # at load, both branches.
        with mock.patch.dict(
                os.environ,
                {"GATE_SIGNAL_WEBHOOK_SECRET": SECRET + "\n"}):
            self.assertEqual(receiver.webhook_secret(), SECRET)
        config = self.scratch / "config.json"
        config.write_text(json.dumps(
            {"webhook_secret": "  " + SECRET + "\n"}),
            encoding="utf-8")
        with mock.patch.dict(os.environ,
                             {"GATE_SIGNAL_WEBHOOK_SECRET": ""}):
            self.assertEqual(
                receiver.webhook_secret(str(config)), SECRET)

    def test_m38_missing_run_attempt_defaults_to_1(self):
        # Round-5 minor: a workflow_run payload without
        # run_attempt produced attempt=None, which
        # validate_event then dropped as malformed - a real
        # red lost. Both converters default it to 1 now.
        payload = {
            "repository": {"id": REPO_ID, "full_name": REPO},
            "workflow_run": {
                "id": 777, "name": "arch-guard", "head_sha": SHA,
                "check_suite_id": 778, "status": "completed",
                "conclusion": "failure", "created_at": T0,
                "updated_at": T0,
                "html_url": "https://example.invalid/run",
                "pull_requests": [{"number": 1372}]}}
        events, problem = receiver.payload_to_events(
            "workflow_run", payload)
        self.assertIsNone(problem)
        self.assertEqual(events[0]["attempt"], 1)
        event = poller.workflow_run_event(
            {"id": REPO_ID, "full_name": REPO}, 1372,
            {"head_sha": SHA, "name": "arch-guard",
             "check_suite_id": 778, "id": 777,
             "status": "completed", "conclusion": "failure",
             "updated_at": T0})
        self.assertEqual(event["attempt"], 1)

    def test_m8_nonstring_webhook_secret_fails_closed(self):
        # Round-3 M8: {"webhook_secret": 123} used to pass
        # webhook_secret() unchecked; signature_ok then raised
        # AttributeError on .encode() out of do_POST and every
        # delivery was dropped with NO response. A non-string or
        # empty secret now fails closed (None -> 503).
        st = self.make_store()
        for payload in ({"webhook_secret": 123},
                        {"webhook_secret": ""},
                        {"webhook_secret": ["x"]}):
            with self.subTest(payload=payload):
                config = self.scratch / "webhook-config.json"
                config.write_text(json.dumps(payload),
                                  encoding="utf-8")
                with mock.patch.dict(os.environ):
                    os.environ.pop("GATE_SIGNAL_WEBHOOK_SECRET",
                                   None)
                    self.assertIsNone(
                        receiver.webhook_secret(str(config)))
        config = self.scratch / "webhook-config.json"
        config.write_text(json.dumps({"webhook_secret": 123}),
                          encoding="utf-8")
        with mock.patch.dict(os.environ):
            os.environ.pop("GATE_SIGNAL_WEBHOOK_SECRET", None)
            secret = receiver.webhook_secret(str(config))
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=secret))
        try:
            code = self._post(server, check_run_payload())
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(code, 503)
        self.assertEqual(st.count_incidents(), 0)

    def test_m9_status_webhook_without_pr_ignored(self):
        # Round-3 M9: receiver.main wires no pr_resolver, so every
        # status delivery used to 400 as malformed and GitHub
        # retried it forever. It is now ignored with a 200 (the
        # poller covers status reds); with a resolver, the same
        # payload creates its incident.
        st = self.make_store()
        server = self._serve(receiver.make_handler(
            st, REQUIRED, REGISTRATION, secret=SECRET))
        payload = {
            "repository": {"id": REPO_ID, "full_name": REPO},
            "sha": SHA, "state": "failure", "context": "arch-guard",
            "id": 501, "created_at": T0, "updated_at": T0,
            "target_url": "https://example.com/1",
        }
        try:
            code = self._post_raw(server, json.dumps(payload),
                                  event="status")
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(code, 200)
        self.assertEqual(st.count_incidents(), 0)
        resolved = receiver.handle_event(
            st, "status", payload, REQUIRED, REGISTRATION,
            pr_resolver=lambda p: 1372, now=T0)
        self.assertEqual(resolved["status"], "created")
        self.assertEqual(st.count_incidents(), 1)

    def test_m14_concurrent_first_open_fresh_db(self):
        # Round-3 M14: journal_mode=WAL ran BEFORE busy_timeout
        # was set, so concurrent first-open of a fresh database
        # raced the WAL switch without a busy timeout and failed
        # with "database is locked" (~1 in 3 runs of 8 threads).
        # The timeout is now set first; 8 threads x 5 rounds must
        # all open cleanly.
        import threading

        for round_no in range(5):
            path = self.scratch / ("fresh-%d.db" % round_no)
            errors = []

            def open_one():
                try:
                    Store(path).close()
                except Exception as exc:  # noqa: BLE001 - collected
                    errors.append(exc)

            threads = [threading.Thread(target=open_one)
                       for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [],
                             "round %d: %r" % (round_no, errors))

    def test_m12_receiver_main_with_registration_file(self):
        # Round-3 M12: no test drove receiver.main itself - the
        # production entry point (env secret, env registration
        # file, real socket). A signed delivery against the
        # subprocess creates an incident carrying the registered
        # author/chat, and the registered author's ACK is then
        # accepted against it.
        import socket
        import subprocess
        import time

        reg_file = self.scratch / "registration.json"
        reg_file.write_text(json.dumps(
            {"%d:1372" % REPO_ID: {"author": "momo",
                                   "target_chat": "momo-main"}}),
            encoding="utf-8")
        db = self.scratch / "prod.db"
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        env = dict(os.environ,
                   GATE_SIGNAL_WEBHOOK_SECRET=SECRET,
                   GATE_SIGNAL_REGISTRATION_FILE=str(reg_file),
                   GATE_SIGNAL_REQUIRED_CHECKS="arch-guard")
        receiver_py = (Path(__file__).resolve().parent.parent
                       / "receiver.py")
        proc = subprocess.Popen(
            [sys.executable, str(receiver_py), "--db", str(db),
             "--port", str(port)],
            env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT)
        try:
            body = json.dumps(check_run_payload()).encode()
            signature = "sha256=" + hmac.new(
                SECRET.encode(), body, hashlib.sha256).hexdigest()
            code = None
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", port, timeout=5)
                    conn.request(
                        "POST", "/webhook", body=body,
                        headers={"X-GitHub-Event": "check_run",
                                 "X-Hub-Signature-256": signature,
                                 "Content-Type": "application/json"})
                    resp = conn.getresponse()
                    resp.read()
                    code = resp.status
                    conn.close()
                    break
                except OSError:
                    time.sleep(0.2)
            self.assertEqual(code, 200)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        st = Store(db)
        self.stores.append(st)
        self.assertEqual(st.count_incidents(), 1)
        inc = st.conn.execute("SELECT * FROM incidents").fetchone()
        self.assertEqual(inc["author"], "momo")
        self.assertEqual(inc["target_chat"], "momo-main")
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        eng.tick(inc["detected_at"])
        sent_at = st.get_incident(inc["id"])["sent_at"]
        self.assertIsNotNone(sent_at)
        # Round-5 setup change (ACK gate call): the bridge
        # receipt must be on file before the ACK is accepted.
        st.record_delivery(inc["id"], "receipt", sent_at)
        # The subprocess stamped real-time values; the ACK must
        # be strictly after sent_at (second resolution).
        ack_ts = store_mod.fmt_ts(
            store_mod.parse_ts(sent_at) + timedelta(seconds=2))
        accepted, _reason = st.record_ack(
            inc["id"], text="ACK " + inc["id"],
            chat_id="momo-main", sender_id="momo",
            sender_verified=True, msg_ts=ack_ts)
        self.assertTrue(accepted)

    def test_m12_ack_accepted_via_engine_main(self):
        # Round-3 M12: the ACK path is exercised end-to-end
        # through a production entry point - engine.main --once
        # twice: the first run sends the incident (default outbox
        # sender), the bridge outbox then carries the author's
        # ACK, and the second --once run accepts it. (The
        # incident is created with receiver.ingest, the same call
        # poller.main makes; poller.main itself needs a live
        # GitHub client and cannot run hermetically.)
        st = self.make_store()
        db = str(st.path)
        created = receiver.ingest(st, make_event(), REQUIRED,
                                  REGISTRATION, now=T0)
        self.assertEqual(created["status"], "created")
        iid = created["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        argv = ["engine.py", "--db", db, "--once",
                "--bridge-outbox", str(outbox)]
        with mock.patch.object(sys, "argv", argv):
            self.assertEqual(engine_mod.main(), 0)
        sent_at = st.get_incident(iid)["sent_at"]
        self.assertIsNotNone(sent_at)
        # The ACK rule requires msg_ts strictly after sent_at;
        # both are second-resolution, so stamp the ACK 2s past
        # the recorded send instead of racing the same second.
        ack_ts = store_mod.fmt_ts(
            store_mod.parse_ts(sent_at) + timedelta(seconds=2))
        # Round-5 setup change (ACK gate call): the bridge
        # writes its delivery receipt before the author's ACK;
        # record_ack requires it on file.
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": sent_at}) + "\n" + json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ack_ts}) + "\n", encoding="utf-8")
        with mock.patch.object(sys, "argv", argv):
            self.assertEqual(engine_mod.main(), 0)
        self.assertEqual(st.get_incident(iid)["status"], "acked")

    def test_minors_round3_batch(self):
        # Round-3 MINORs 1, 2, 3, 7, 8, 9, 11, 12, 14, 15 (the
        # rest are pinned by their own tests: 4/5/6/10/16/18 in
        # fixes 1, 2, 5 and 7; 17 is a docstring correction; 19 is
        # the draft amendment; 13 is the lock-handle close on the
        # --once paths).
        # (1) receiver persisted requiredness: a string-typed
        # cache entry is skipped, not exploded into characters.
        st = self.make_store("minors-1.db")
        st.set_cursor("required:%d:main" % REPO_ID, json.dumps(
            {"contexts": "arch-guard", "at": T0}))
        self.assertIsNone(receiver.persisted_required_checks(
            st, REPO_ID))
        st.set_cursor("required:%d:main" % REPO_ID, json.dumps(
            {"contexts": ["arch-guard"], "at": T0}))
        self.assertEqual(receiver.persisted_required_checks(
            st, REPO_ID), {"arch-guard"})
        # (2) documented asymmetry (see mark_green): an app-less
        # green DOES close a known app's incident - lanes with no
        # app identity must still resolve - while a green naming
        # the WRONG app stays blocked (fix N4). Pinned as the
        # deliberate behavior.
        st = self.make_store("minors-2.db")
        red = receiver.ingest(st, make_event(
            source="check_run", provider_id=90000000001, run_id=222,
            attempt=0, app_id=123), REQUIRED, REGISTRATION, now=T0)
        iid = red["incident"]["id"]
        outcome = receiver.ingest(st, make_event(
            source="check_run", provider_id=90000000001, run_id=222,
            attempt=0, app_id=999, outcome="green", red_at=ts(300)),
            REQUIRED, REGISTRATION, now=ts(300))
        self.assertEqual(outcome["matched"], 0)
        self.assertEqual(st.get_incident(iid)["status"], "open")
        outcome = receiver.ingest(st, make_event(
            source="check_run", provider_id=90000000001, run_id=222,
            attempt=0, app_id=None, outcome="green", red_at=ts(300)),
            REQUIRED, REGISTRATION, now=ts(300))
        self.assertEqual(outcome["matched"], 1)
        # (3) a 304 on a non-first page ends the list with the
        # items so far instead of failing the fetch.
        class PageClient:
            def __init__(self):
                self.calls = 0

            def get(self, url, etag=None):
                self.calls += 1
                if self.calls == 1:
                    return 200, [{"number": 1}], None, {
                        "Link": '<https://x/page2>; rel="next"'}
                return 304, None, None, {}

        st = self.make_store("minors-3.db")
        ok, items, _etags = poller._fetch_pages(
            st, PageClient(), "https://x/page1")
        self.assertTrue(ok)
        self.assertEqual(items, [{"number": 1}])
        # (7) no repo and no URL: no double-slash fallback.
        self.assertEqual(engine_mod._url_line(
            {"url": None, "repo": None, "pr_number": 1372}),
            "(no URL available)")
        self.assertEqual(engine_mod._url_line(
            {"url": None, "repo": REPO, "pr_number": 1372}),
            "https://github.com/%s/pull/1372" % REPO)
        # (8) record_ack logs instead of raising on non-bindable
        # field types.
        st = self.make_store("minors-8.db")
        inc, _ = self.make_sent_incident(st)
        before = st.conn.execute(
            "SELECT COUNT(*) FROM acks").fetchone()[0]
        accepted, _reason = st.record_ack(
            inc["id"], text="ACK " + inc["id"],
            chat_id={"x": 1}, sender_id={"y": 2},
            sender_verified=True, msg_ts=ts(3600))
        self.assertFalse(accepted)
        after = st.conn.execute(
            "SELECT COUNT(*) FROM acks").fetchone()[0]
        self.assertEqual(after, before + 1)
        # (9) + (15) undeliverable firings are counted per tick,
        # and their audit rows are capped at one per
        # incident+stage per hour.
        st = self.make_store("minors-9.db")
        created = receiver.ingest(st, make_event(), REQUIRED, None,
                                  now=T0)
        self.assertEqual(created["status"], "created")
        eng = engine_mod.Engine(st, sender=lambda a: None)
        for moment in (T0, ts(30), ts(60), ts(120), ts(300),
                       ts(600), ts(900)):
            eng.tick(moment)
        self.assertGreaterEqual(eng.last_undeliverable, 1)
        rows = st.conn.execute(
            "SELECT kind, COUNT(*) FROM deliveries"
            " WHERE detail LIKE '%:undeliverable%'"
            " GROUP BY kind").fetchall()
        counts = {row[0]: row[1] for row in rows}
        self.assertEqual(counts.get("backup"), 1)
        self.assertEqual(sum(counts.values()), 5)
        # (14) a parseable red-anchored due is re-anchored to
        # detected_at at store open (N9 partial).
        st = self.make_store("minors-14.db")
        created = receiver.ingest(st, make_event(), REQUIRED,
                                  REGISTRATION, now=T0)
        iid = created["incident"]["id"]
        st.conn.execute(
            "UPDATE incidents SET detected_at = ?, stage = 'resend',"
            " next_action_due = ? WHERE id = ?",
            (ts(120), ts(30), iid))
        st.conn.commit()
        st.close()
        reopened = Store(st.path)
        self.stores.append(reopened)
        self.assertEqual(
            reopened.get_incident(iid)["next_action_due"], ts(150))
        # (11) engine.main --takeover under a held lock: rc 3 and
        # no DB file created (the flock now precedes the Store).
        db = self.scratch / "locked.db"
        handle = open(str(db) + ".lock", "a+")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with mock.patch.object(
                    sys, "argv",
                    ["engine.py", "--db", str(db), "--takeover",
                     "gs-x", "--by", "coord"]):
                self.assertEqual(engine_mod.main(), 3)
        finally:
            handle.close()
        self.assertFalse(db.exists())
        # (12) a bare --db filename no longer crashes engine.main.
        cwd = os.getcwd()
        os.chdir(self.scratch)
        try:
            with mock.patch.object(
                    sys, "argv",
                    ["engine.py", "--db", "bare.db", "--once"]):
                self.assertEqual(engine_mod.main(), 0)
        finally:
            os.chdir(cwd)
        self.assertTrue((self.scratch / "bare.db").exists())

    def test_m12_validate_event_type_checks(self):
        # Round-4 M12: validate_event never type-checked
        # app_id/url/conclusion/repo - a string app_id stored
        # TEXT in the provider-matching column (silently
        # disabling app matching), a dict url raised TypeError
        # at the store insert (500 / dropped handler thread).
        # All four are None-or-typed now, else malformed.
        st = self.make_store()
        for field, value in (("app_id", "abc"), ("app_id", True),
                             ("app_id", 1.5),
                             ("url", {"x": 1}), ("url", 42),
                             ("conclusion", ["failure"]),
                             ("repo", {"full": "name"})):
            with self.subTest(field=field, value=repr(value)):
                event = make_event()
                event[field] = value
                result = receiver.ingest(st, event, REQUIRED,
                                         REGISTRATION, now=T0)
                self.assertEqual(result["status"], "malformed")
        self.assertEqual(st.count_incidents(), 0)
        ok = receiver.ingest(st, make_event(), REQUIRED,
                             REGISTRATION, now=T0)
        self.assertEqual(ok["status"], "created")

    def test_m11_two_prs_two_incidents(self):
        # Fix M11: one webhook payload naming two PRs yields one
        # incident per PR, not just the first.
        st = self.make_store()
        payload = check_run_payload(
            pull_requests=[{"number": 1372}, {"number": 1373}])
        result = receiver.handle_event(st, "check_run", payload,
                                       REQUIRED, REGISTRATION, now=T0)
        self.assertEqual(result["status"], "created")
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(st.count_incidents(), 2)

    def test_m1_concurrent_duplicate_ingest(self):
        # Fix M1: concurrent duplicate ingest from separate
        # connections yields exactly one row and no exceptions.
        st = self.make_store()
        db_path = st.path
        events, _ = receiver.payload_to_events("check_run",
                                               check_run_payload())
        barrier = threading.Barrier(8)
        outcomes = []
        errors = []

        def worker():
            other = Store(db_path)
            try:
                barrier.wait(timeout=15)
                result = receiver.ingest(other, dict(events[0]), REQUIRED,
                                         REGISTRATION, now=T0)
                outcomes.append(result["status"])
            except Exception as exc:  # collected, asserted below
                errors.append(exc)
            finally:
                other.close()

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(outcomes.count("created"), 1)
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
        # Round-5 setup change (coordinator ACK gate call
        # 2026-12-06): record_ack now also requires a bridge
        # receipt on file; the bridge's receipt is recorded
        # explicitly here and in the other ACK-acceptance tests.
        st.record_delivery(inc["id"], "receipt", ts(10))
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
            # Round-5 M-K expectation change: this case used to
            # pass msg_ts=T0 (the SAME second as sent_at) and
            # expect rejection under the old strict-> rule. The
            # coordinator's round-5 ruling accepts same-second
            # ACKs (>=), so the rejection case now uses a
            # strictly earlier message; the same-second
            # acceptance is pinned by
            # test_mk_same_second_ack_accepted.
            ("before sent_at", {"msg_ts": ts(-1)}),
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
        st.record_delivery(inc["id"], "receipt", ts(10))
        kwargs = {"text": "ACK " + inc["id"], "chat_id": "momo-main",
                  "sender_id": "momo", "sender_verified": True}
        accepted, _ = st.record_ack(inc["id"], msg_ts=ts(42), **kwargs)
        self.assertTrue(accepted)
        accepted, reason = st.record_ack(inc["id"], msg_ts=ts(50), **kwargs)
        self.assertFalse(accepted)
        self.assertEqual(reason, "incident no longer open")

    def test_ack_gate_requires_bridge_receipt(self):
        # Coordinator ACK gate call (2026-12-06): the any-stage
        # sent_at stamp stands, but record_ack requires BOTH
        # sent_at set AND a bridge receipt on file (the receipt
        # is the proof of actual delivery). With sent_at set
        # but no receipt, the ACK is rejected; once the receipt
        # lands, the same ACK is accepted.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        self.assertIsNotNone(inc["sent_at"])
        accepted, reason = st.record_ack(
            inc["id"], text="ACK " + inc["id"], chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertFalse(accepted)
        self.assertEqual(reason, "no bridge receipt on file")
        st.record_delivery(inc["id"], "receipt", ts(10))
        accepted, reason = st.record_ack(
            inc["id"], text="ACK " + inc["id"], chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertTrue(accepted, reason)

    def test_mk_same_second_ack_accepted(self):
        # Round-5 M-K (MAJOR, coordinator ruling): an ACK in
        # the SAME second as sent_at used to be rejected by the
        # strict > comparison, although second-resolution chat
        # timestamps make it a genuine ACK. The comparison is
        # >= now: msg_ts == sent_at is accepted (with the
        # receipt the ACK gate also requires).
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        st.record_delivery(inc["id"], "receipt", T0)
        accepted, reason = st.record_ack(
            inc["id"], text="ACK " + inc["id"], chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=T0)
        self.assertTrue(accepted, reason)
        self.assertEqual(st.get_incident(inc["id"])["owner_ack_at"],
                         T0)

    def test_b3_garbage_receipt_timestamp_cannot_poison(self):
        # Round-5 B3 (BLOCKING): a receipt with a malformed
        # `at` used to be stored raw; the resend-skip stamp
        # copied it into sent_at, and record_ack's parse then
        # raised on every genuine ACK - the obligation could
        # never close.
        # Round-6 N2 (expectation change, named): round 5's
        # intake fallback converted the garbage stamp into the
        # intake time and STORED it - fresh delivery proof
        # manufactured from a corrupt line. A non-string or
        # unparseable `at` is now SKIPPED, never stored (the
        # B3 property - it can neither poison sent_at nor
        # raise in record_ack - is preserved and strengthened);
        # a parseable future stamp is still clamped, and
        # record_ack itself never raises on a stored sent_at
        # that does not parse.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": inc["id"],
             "at": "not-a-timestamp"}) + "\n", encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result["receipts"], 0)
        row = st.conn.execute(
            "SELECT at FROM deliveries WHERE kind = 'receipt'"
        ).fetchone()
        self.assertIsNone(row)
        # A future-stamped receipt is clamped to intake time.
        outbox2 = self.scratch / "bridge-outbox2.jsonl"
        outbox2.write_text(json.dumps(
            {"type": "receipt", "incident_id": inc["id"],
             "at": "2999-01-01T00:00:00Z"}) + "\n", encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox2)
        # Structural round: exactly one receipt is recorded in this pass.
        # The garbage-stamped receipt above was skipped at intake and
        # never stored (round-6 N2): "not-a-timestamp" can never become
        # parseable, so under C1 the rejection is provably invariant and
        # final - it is never held provisionally and can never attest.
        # The sibling-attestation shape (a held receipt attesting in the
        # driver alongside a recording one) is the scenario of test_n2,
        # not this one; the earlier expectation of 2 was a transplant
        # error from that scenario, corrected per the ruling by mei
        # on 2026-12-07.
        self.assertEqual(result["receipts"], 1)
        stamps = [r["at"] for r in st.conn.execute(
            "SELECT at FROM deliveries WHERE kind = 'receipt'")]
        self.assertTrue(
            all(not s.startswith("2999") for s in stamps), stamps)
        self.assertTrue(all(
            store_mod._parse_iso(s) is not None for s in stamps))
        # And even a sent_at corrupted directly in the store
        # (pre-fix rows) cannot make record_ack raise: it is
        # treated as unset and the ACK is judged, not crashed.
        st.conn.execute(
            "UPDATE incidents SET sent_at = 'garbage'"
            " WHERE id = ?", (inc["id"],))
        st.conn.commit()
        accepted, reason = st.record_ack(
            inc["id"], text="ACK " + inc["id"], chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertFalse(accepted)
        self.assertEqual(reason, "ack not after sent_at")

    def test_n2_receipt_without_delivery_attests_nothing(self):
        # Round-6 N2 (MAJOR), variant (a): a receipt recorded
        # BEFORE any delivery exists used to be stored
        # permanently and later armed the ACK gate for a send
        # it never attested. A receipt now counts only when a
        # real delivery row backs it; a pre-delivery receipt is
        # skipped, and the gate stays closed until a receipt
        # that follows an actual send lands.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": T0}) + "\n", encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result["receipts"], 0)
        self.assertFalse(st.delivery_exists(iid, "receipt"))
        # The genuine send happens; the pre-delivery receipt
        # must not satisfy the gate retroactively.
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        self.assertEqual([a["kind"] for a in eng.tick(T0)],
                         ["send"])
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertFalse(accepted)
        self.assertEqual(reason, "no bridge receipt on file")
        # A receipt that follows the delivery is stored, and
        # the same ACK is then accepted.
        outbox2 = self.scratch / "bridge-outbox2.jsonl"
        outbox2.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(10)}) + "\n", encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox2)
        # Structural round: the pre-delivery receipt was held provisionally and
        # is NOT cleared when the ts(10) receipt records; it attests on its own
        # in the same pass's driver (an earlier receipt can lower the
        # receipt-governs bar), so two receipt rows are recorded in that pass.
        self.assertEqual(result["receipts"], 2)
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertTrue(accepted, reason)

    def test_n2_garbage_receipt_manufactures_no_gate(self):
        # Round-6 N2 (MAJOR), variant (b) - redteam repro R3:
        # an incident born unregistered fires every stage
        # undeliverable (the engine sender is NEVER called);
        # one outbox receipt line with a garbage `at` used to
        # be normalized into fresh proof, stamp sent_at via
        # the resend-skip, and satisfy BOTH halves of the ACK
        # gate once registration healed. The garbage receipt
        # is now skipped at intake: no receipt row, no stamp,
        # no gate.
        st = self.make_store()
        result = receiver.ingest(
            st, make_event(), REQUIRED,
            registration_mod.NullRegistrationSource(), now=T0)
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": "GARBAGE"}) + "\n", encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result["receipts"], 0)
        self.assertFalse(st.delivery_exists(iid, "receipt"))
        calls = []
        eng = engine_mod.Engine(st, sender=calls.append)
        eng.tick(ts(3600))
        self.assertEqual(calls, [])
        inc = st.get_incident(iid)
        self.assertIsNone(inc["sent_at"])
        # Registration heals; the ACK is still judged - and
        # rejected, because no delivery ever happened.
        st.update_incident(iid, author="momo",
                           target_chat="momo-main")
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="momo", sender_verified=True,
            msg_ts=store_mod.now_ts())
        self.assertFalse(accepted)
        self.assertEqual(reason, "ack not after sent_at")

    def test_n3_ack_before_receipt_same_pass_rejudged(self):
        # Round-6 N3 (MAJOR): one outbox file, ACK line FIRST,
        # receipt line second. Round 5 applied entries strictly
        # in file order: the ACK was rejected (no receipt yet)
        # and the cursor advanced past it - permanently
        # consumed, never re-judged, the author never told to
        # re-ACK. A no-receipt rejection is now held as a provisional judgement
        # at first judgement and re-judged by the driver at the end of the same
        # pass, after the pass's receipts are recorded.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        iid = inc["id"]
        ack_line = json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)})
        receipt_line = json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(10)})
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(ack_line + "\n" + receipt_line + "\n",
                          encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result["receipts"], 1)
        self.assertEqual(result["acks"], 1)
        self.assertEqual(result["acks_rejected"], 0)
        self.assertEqual(st.get_incident(iid)["status"], "acked")
        # A second consume reads nothing new and changes
        # nothing (the ACK is not double-judged into a late).
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result, {"acks": 0, "receipts": 0,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        self.assertEqual(st.get_incident(iid)["status"], "acked")

    def test_rt92_ack_no_receipt_pends_across_passes(self):
        # Round-9 RT9-2 (MAJOR per redteam, MINOR per Seat 2):
        # the N3 deferral is pass-scoped. An ACK judged in a
        # pass where sent_at exists but its receipt has not
        # been consumed yet (it lands in a LATER pass - bridge
        # write latency across a pass boundary) was counted
        # final in its own pass and the line consumed; when
        # the receipt arrived, the genuine ACK was gone.
        # _ack_not_yet_final already classified the no-receipt
        # reason as not-yet-final. A first judgement now is held
        # as a provisional judgement on that reason too, under the
        # same bounded discipline, and resolves exactly once when
        # the receipt attests - no second ACK from the author.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        iid = inc["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)}) + "\n", encoding="utf-8")
        # Pass 1: the ACK is held as a provisional judgement, re-judged by the
        # driver, still finds no receipt - and stays waiting instead of
        # counting a rejection.
        first = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(first, {"acks": 0, "receipts": 0,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(len(st.list_provisional("ack")), 1)
        self.assertEqual(st.get_incident(iid)["status"], "open")
        # Pass 2: the receipt line lands (appended after the
        # consumed ACK line). It attests against the delivery
        # row, then the provisional ACK is re-judged and accepted.
        with open(outbox, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(
                {"type": "receipt", "incident_id": iid,
                 "at": ts(10)}) + "\n")
        second = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(second["receipts"], 1)
        self.assertEqual(second["acks"], 1)
        self.assertEqual(second["acks_rejected"], 0)
        self.assertEqual(st.get_incident(iid)["status"], "acked")
        self.assertEqual(st.list_provisional("ack"), [])
        # Pass 3: nothing is re-judged or double-counted.
        third = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(third, {"acks": 0, "receipts": 0,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(st.get_incident(iid)["status"], "acked")

    def test_s2r71_deferred_ack_survives_early_stop(self):
        # Round-7 S2-R7-1 (MAJOR), variant (a): ACK (deferred,
        # no receipt yet) / receipt / a second incident's ACK
        # whose record_ack fails transiently ONCE. Round 6
        # skipped the re-judge when the pass stopped early, but
        # the cursor had already passed the deferred ACK's
        # line: the ACK was counted in NO pass and never
        # re-read - a genuine ACK lost silently, worse than
        # round 5's counted rejection.
        # Structural round: the deferred-ACK mechanism is gone; the ACK is a
        # durable provisional row from first judgement, and the driver runs
        # even on the stopped pass, so because the receipt line was consumed
        # BEFORE the transient stop, the ACK now resolves in pass 1 itself
        # (never lost, counted exactly once, and no longer dependent on a
        # cursor rollback).
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        iid = inc["id"]
        second = receiver.ingest(st, make_event(run_id=777),
                                 REQUIRED, REGISTRATION, now=T0)
        self.assertEqual(second["status"], "created")
        engine_mod.Engine(st, sender=lambda action: None).tick(T0)
        iid2 = second["incident"]["id"]
        ack_line = json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)})
        receipt_line = json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(10)})
        ack2_line = json.dumps(
            {"type": "ack", "incident_id": iid2,
             "text": "ACK " + iid2, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)})
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(ack_line + "\n" + receipt_line + "\n"
                          + ack2_line + "\n", encoding="utf-8")
        real_ack = st.record_ack
        calls = {"n": 0}

        def flaky_ack(ack_iid, **kwargs):
            if ack_iid == iid2:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise sqlite3.OperationalError(
                        "database is locked")
            return real_ack(ack_iid, **kwargs)

        st.record_ack = flaky_ack
        try:
            first = engine_mod.consume_bridge_outbox(st, outbox)
        finally:
            st.record_ack = real_ack
        # Pass 1: the receipt landed, the driver resolved the provisional ACK
        # on the stopped pass itself, and the second incident's ACK stopped
        # before being consumed.
        self.assertEqual(first, {"acks": 1, "receipts": 1,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(st.get_incident(iid)["status"], "acked")
        self.assertTrue(st.delivery_exists(iid, "receipt"))
        # Pass 2: the second incident's ACK line is re-read and held
        # provisionally (never receipted); the first incident stays acked.
        second_result = engine_mod.consume_bridge_outbox(
            st, outbox)
        self.assertEqual(second_result["acks"], 0)
        self.assertEqual(second_result["acks_rejected"], 0)
        pending = st.list_provisional("ack")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["incident_id"], iid2)
        self.assertEqual(st.get_incident(iid)["status"], "acked")

    def test_s2r71_deferred_ack_survives_tail_transient(self):
        # Round-7 S2-R7-1 (MAJOR), variant (b): the ACK's
        # receipt is the unterminated TAIL line and its
        # record_delivery fails transiently ONCE. Round 6's
        # tail path did not set `stopped`, so the deferred ACK
        # was re-judged immediately - before its receipt had
        # landed - and the rejection counted final; the next
        # pass recorded the receipt but the ACK line was behind
        # the cursor. A transient tail failure now holds the
        # cursor at the deferred ACK line like any other stop.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        iid = inc["id"]
        ack_line = json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)})
        receipt_line = json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(10)})
        outbox = self.scratch / "bridge-outbox.jsonl"
        # ACK line terminated; the receipt is the tail.
        outbox.write_text(ack_line + "\n" + receipt_line,
                          encoding="utf-8")
        real_delivery = st.record_delivery
        calls = {"n": 0}

        def flaky_delivery(d_iid, kind, at, detail=None):
            if kind == "receipt":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise sqlite3.OperationalError(
                        "database is locked")
            return real_delivery(d_iid, kind, at, detail)

        st.record_delivery = flaky_delivery
        try:
            first = engine_mod.consume_bridge_outbox(st, outbox)
        finally:
            st.record_delivery = real_delivery
        # Pass 1: the ACK was already a durable provisional row when the tail
        # receipt failed transiently, so the driver simply could not resolve it
        # yet; the tail stays unconsumed and lands next pass.
        self.assertEqual(first, {"acks": 0, "receipts": 0,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(st.get_incident(iid)["status"], "open")
        self.assertFalse(st.delivery_exists(iid, "receipt"))
        # Pass 2: the tail receipt lands and the provisional ACK is accepted.
        second_result = engine_mod.consume_bridge_outbox(
            st, outbox)
        self.assertEqual(second_result["acks"], 1)
        self.assertEqual(second_result["receipts"], 1)
        self.assertEqual(st.get_incident(iid)["status"], "acked")
        self.assertTrue(st.delivery_exists(iid, "receipt"))

    def test_s2r72_pending_receipt_attests_after_crash_window(self):
        # Round-7 S2-R7-2 (MAJOR; coordinator ruling 2026-12-06:
        # non-final skip, bounded): the accepted send-then-crash
        # window (fix M-G) - the sender succeeded, the process
        # died before record_delivery, and the bridge's receipt
        # reaches intake with NO delivery row behind it. Round
        # 6 skipped that receipt for good: the retry re-sent and
        # stamped sent_at, but the ACK was rejected "no bridge
        # receipt on file" unless the bridge issued a second
        # receipt for the duplicate send. The receipt now waits
        # PENDING and attests once the retry's delivery row
        # exists - no second receipt needed.
        st = self.make_store()
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(5)}) + "\n", encoding="utf-8")
        first = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(first["receipts"], 0)
        self.assertFalse(st.delivery_exists(iid, "receipt"))
        self.assertEqual(len(st.list_provisional("receipt")), 1)
        # While pending it proves nothing: no receipt row, no
        # sent_at stamp, and the ACK is judged and rejected.
        accepted, _reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertFalse(accepted)
        self.assertIsNone(st.get_incident(iid)["sent_at"])
        # The retry tick re-sends (the accepted duplicate) and
        # records the delivery row; the next consume attests
        # the pending receipt, and the ACK goes through.
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        self.assertEqual([a["kind"] for a in eng.tick(T0)],
                         ["send"])
        second = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(second["receipts"], 1)
        self.assertTrue(st.delivery_exists(iid, "receipt"))
        self.assertEqual(st.list_provisional("receipt"), [])
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertTrue(accepted, reason)

    def test_s2r72_pending_receipt_arms_nothing(self):
        # Round-7 S2-R7-2: a pending receipt is not proof even
        # once sent_at is stamped by a later real send - until
        # a consume pass attests it against the delivery row,
        # record_ack still rejects with "no bridge receipt on
        # file" (N2's gate stays intact).
        st = self.make_store()
        result = receiver.ingest(
            st, make_event(), REQUIRED,
            registration_mod.NullRegistrationSource(), now=T0)
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(5)}) + "\n", encoding="utf-8")
        engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(len(st.list_provisional("receipt")), 1)
        # Registration heals and the send delivers for real:
        # sent_at is stamped, a delivery row exists - but the
        # receipt is still only provisional.
        st.update_incident(iid, author="momo",
                           target_chat="momo-main")
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        eng.tick(T0)
        self.assertIsNotNone(st.get_incident(iid)["sent_at"])
        self.assertFalse(st.delivery_exists(iid, "receipt"))
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertFalse(accepted)
        self.assertEqual(reason, "no bridge receipt on file")
        # The next consume attests the pending receipt; the
        # same ACK is then accepted.
        engine_mod.consume_bridge_outbox(st, outbox)
        self.assertTrue(st.delivery_exists(iid, "receipt"))
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertTrue(accepted, reason)

    def test_s2r72_pending_receipt_expires_uncounted(self):
        # Structural round (RT10-1 + Sol C3/C5): the provisional hold is
        # BOUNDED, and at the bound the row TRANSITIONS to `unresolved` - it is
        # not dropped, and ladder completion no longer expires it either. The
        # pin is now: still waiting after 20 total passes; at the 21st it
        # transitions to unresolved, uncounted at every step; never becomes a
        # delivery row.
        st = self.make_store()
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(5)}) + "\n", encoding="utf-8")
        engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(len(st.list_provisional("receipt", "waiting")), 1)
        total = 0
        for _ in range(engine_mod.PROVISIONAL_MAX_WAITING_PASSES - 2):
            total += engine_mod.consume_bridge_outbox(
                st, outbox)["receipts"]
        # 20 consume passes in total: still waiting, uncounted.
        self.assertEqual(total, 0)
        self.assertEqual(len(st.list_provisional("receipt", "waiting")), 1)
        # The 21st pass transitions it to unresolved, still uncounted.
        total += engine_mod.consume_bridge_outbox(
            st, outbox)["receipts"]
        self.assertEqual(total, 0)
        self.assertEqual(st.list_provisional("receipt", "waiting"), [])
        self.assertEqual(len(st.list_provisional("receipt", "unresolved")), 1)
        self.assertFalse(st.delivery_exists(iid, "receipt"))
        # Ladder completion never deletes an undecided provisional row.
        result2 = receiver.ingest(st, make_event(run_id=778),
                                   REQUIRED, REGISTRATION, now=T0)
        iid2 = result2["incident"]["id"]
        outbox2 = self.scratch / "bridge-outbox2.jsonl"
        outbox2.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid2,
             "at": ts(5)}) + "\n", encoding="utf-8")
        engine_mod.consume_bridge_outbox(st, outbox2)
        self.assertEqual(len(st.list_provisional("receipt", "waiting")), 1)
        st.update_incident(iid2, green_at=ts(60),
                           status="self_resolved")
        engine_mod.consume_bridge_outbox(st, outbox2)
        self.assertEqual(len(st.list_provisional("receipt", "waiting")), 1)
        self.assertFalse(st.delivery_exists(iid2, "receipt"))

    def test_rt81_ack_in_crash_window_deferred_until_retry(self):
        # Round-8 RT8-1 (MAJOR): the ACK side of the
        # send-then-crash window. The bridge's receipt AND the
        # author's genuine ACK are consumed BEFORE the retry
        # tick re-sends: no delivery row, no sent_at yet.
        # Round 7 healed the receipt side (it pends and later
        # attests), but the ACK was rejected "ack not after
        # sent_at" - a reason the round-6 N3 deferral does not
        # cover - counted final and permanently lost, so the
        # incident attested and then stayed open forever. The
        # ACK now pends on that reason too and is re-judged
        # once sent_at and the receipt have both landed; it is
        # never accepted before both gate halves hold.
        st = self.make_store()
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(5)}) + "\n" + json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)}) + "\n", encoding="utf-8")
        first = engine_mod.consume_bridge_outbox(st, outbox)
        # Pass 1: the receipt pends and the ACK pends - neither
        # is counted, and the incident is still open.
        self.assertEqual(first, {"acks": 0, "receipts": 0,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(len(st.list_provisional("receipt")), 1)
        self.assertEqual(len(st.list_provisional("ack")), 1)
        self.assertEqual(st.get_incident(iid)["status"], "open")
        self.assertIsNone(st.get_incident(iid)["sent_at"])
        # The retry tick re-sends (the accepted duplicate) and
        # stamps sent_at.
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        self.assertEqual([a["kind"] for a in eng.tick(T0)],
                         ["send"])
        self.assertIsNotNone(st.get_incident(iid)["sent_at"])
        # Pass 2: the pending receipt attests first, then the
        # pending ACK is re-judged and accepted - exactly one
        # ack across all passes, and the incident closes.
        second = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(second["receipts"], 1)
        self.assertEqual(second["acks"], 1)
        self.assertEqual(second["acks_rejected"], 0)
        self.assertEqual(st.get_incident(iid)["status"], "acked")
        self.assertEqual(st.list_provisional("ack"), [])
        # Pass 3: nothing is re-judged or double-counted.
        third = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(third, {"acks": 0, "receipts": 0,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(st.get_incident(iid)["status"], "acked")

    def test_rt91_pending_ack_rejudged_at_production_timing(self):
        # Round-9 RT9-1 (MAJOR): the RT8-1 pin above ticks the
        # retry at T0, so sent_at lands BEFORE the ACK's
        # msg_ts and the re-judge passes. A real driver ticks
        # with wall-clock now: the retry re-sends and stamps
        # sent_at AFTER any genuine ACK that answered the
        # original send. Round 8's re-judge compared the
        # pending ACK against that retry stamp and finally
        # rejected it - the incident attested and stayed open
        # forever, RT8-1's exact consequence one clock later.
        # The re-judge now times the ACK against the delivery
        # it answered: the attested receipt (ts(5)) proves the
        # original delivery predates the ACK (ts(42)), so the
        # ACK is accepted even though the retry stamped
        # sent_at at ts(120).
        # Structural round (Sol C1/C7): an ACK stamped ts(3)
        # predates the earliest attested receipt (ts(5)) but
        # does NOT predate detected_at (ts(0)), and the receipt
        # set is not provably closed (an earlier receipt can
        # still arrive), so the verdict is NOT a final
        # rejection: the ACK waits as a provisional judgement.
        # It is never accepted unless an attested receipt at
        # or before ts(3) arrives - the gate does not weaken;
        # only the finality changes.
        st = self.make_store()
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(5)}) + "\n" + json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(3)}) + "\n" + json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)}) + "\n", encoding="utf-8")
        first = engine_mod.consume_bridge_outbox(st, outbox)
        # Pass 1 (pre-retry): the receipt and both ACKs pend;
        # nothing is counted.
        self.assertEqual(first, {"acks": 0, "receipts": 0,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(len(st.list_provisional("receipt")), 1)
        self.assertEqual(len(st.list_provisional("ack")), 2)
        self.assertIsNone(st.get_incident(iid)["sent_at"])
        # The retry tick runs at wall-clock ts(120) - AFTER
        # both ACKs' msg_ts - and stamps sent_at then. (The
        # tick also catches up the resend/escalate stages that
        # fell due in the interval; the stamp that matters is
        # the first one, at the tick's own time.)
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        kinds = [a["kind"] for a in eng.tick(ts(120))]
        self.assertIn("send", kinds)
        self.assertEqual(st.get_incident(iid)["sent_at"],
                         ts(120))
        # Pass 2: the receipt attests; the ts(3) ACK waits as a
        # provisional judgement (predates ts(5) but not
        # detected_at), the ts(42) ACK is accepted against the
        # delivery it answered, and the incident closes.
        second = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(second["receipts"], 1)
        self.assertEqual(second["acks"], 1)
        self.assertEqual(second["acks_rejected"], 0)
        self.assertEqual(st.get_incident(iid)["status"], "acked")
        self.assertEqual(len(st.list_provisional("ack")), 1)
        # Pass 3: nothing is re-judged or double-counted; the
        # ts(3) row is still waiting.
        third = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(third, {"acks": 0, "receipts": 0,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(len(st.list_provisional("ack")), 1)
        self.assertEqual(st.get_incident(iid)["status"], "acked")

    def test_s2r81_pending_receipt_attests_before_completion(self):
        # Round-8 S2-R8-1 (MINOR): _attest_pending_receipts
        # checked ladder completion BEFORE attestation, so a
        # pending receipt whose delivery row EXISTED at the
        # re-check was dropped uncounted when the incident had
        # gone green or been superseded in the same interval.
        # Expiry is for receipts whose row never comes; a
        # receipt whose row is already there attests. Both
        # variants are pinned here.
        for variant in ("green", "superseded"):
            st = self.make_store(name="relay-%s.db" % variant)
            result = receiver.ingest(st, make_event(), REQUIRED,
                                     REGISTRATION, now=T0)
            iid = result["incident"]["id"]
            outbox = self.scratch / (
                "bridge-outbox-%s.jsonl" % variant)
            outbox.write_text(json.dumps(
                {"type": "receipt", "incident_id": iid,
                 "at": ts(5)}) + "\n", encoding="utf-8")
            engine_mod.consume_bridge_outbox(st, outbox)
            self.assertEqual(len(st.list_provisional("receipt")), 1)
            # The retry's delivery row lands and the incident
            # closes in the same interval, before the next
            # consume re-checks the provisional receipt.
            sent = []
            eng = engine_mod.Engine(st, sender=sent.append)
            eng.tick(T0)
            self.assertTrue(st.has_attested_delivery(iid))
            if variant == "green":
                st.update_incident(iid, green_at=ts(60),
                                   status="self_resolved")
            else:
                st.update_incident(iid, superseded_by="gs-x")
            result = engine_mod.consume_bridge_outbox(st, outbox)
            self.assertEqual(result["receipts"], 1, variant)
            self.assertTrue(st.delivery_exists(iid, "receipt"))
            self.assertEqual(st.list_provisional("receipt"), [])

    def test_rt83_pending_recheck_runs_without_outbox(self):
        # Round-8 RT8-3 (MINOR): a missing outbox file
        # returned before _attest_pending_receipts, so on that
        # pass shape pending receipts neither attested nor
        # aged - contrary to the S2-R7-2 ruling's "re-checked
        # at the end of every consume pass". The re-check is
        # store-side and needs no outbox; it now runs on the
        # missing-file path too.
        st = self.make_store()
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(5)}) + "\n", encoding="utf-8")
        engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(len(st.list_provisional("receipt")), 1)
        # The delivery row lands (retry re-send), then the
        # outbox disappears: the missing-file pass still
        # attests the provisional receipt.
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        eng.tick(T0)
        outbox.unlink()
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result["receipts"], 1)
        self.assertTrue(st.delivery_exists(iid, "receipt"))
        self.assertEqual(st.list_provisional("receipt"), [])
        # And a still-unattested pending receipt AGES by one
        # on a missing-file pass - it does not freeze.
        result2 = receiver.ingest(st, make_event(run_id=779),
                                   REQUIRED, REGISTRATION, now=T0)
        iid2 = result2["incident"]["id"]
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid2,
             "at": ts(5)}) + "\n", encoding="utf-8")
        engine_mod.consume_bridge_outbox(st, outbox)
        rows = st.list_provisional("receipt")
        self.assertEqual(len(rows), 1)
        aged_before = rows[0]["passes"]
        outbox.unlink()
        engine_mod.consume_bridge_outbox(st, outbox)
        rows = st.list_provisional("receipt")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["passes"], aged_before + 1)

    def test_rt93_pending_recheck_runs_before_oserror_reraise(self):
        # Round-9 RT9-3 (MINOR): RT8-3's sibling. A
        # non-FileNotFound OSError at open (the outbox path is
        # a directory) propagated BEFORE either pending
        # re-check, so on that pass shape a pending receipt
        # with its delivery row on file neither attested nor
        # aged - the one pass shape where "re-checked at the
        # end of every consume pass" did not hold. The failure
        # stays loud (the OSError still propagates, fix M7),
        # but the store-side re-checks now run first.
        st = self.make_store()
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(5)}) + "\n" + json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)}) + "\n", encoding="utf-8")
        engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(len(st.list_provisional("receipt")), 1)
        self.assertEqual(len(st.list_provisional("ack")), 1)
        # The retry tick runs at wall-clock ts(120), after the ACK's msg_ts
        # (structural round rider RT10-2: no T0 tick remains as a timing
        # example); the acceptance on the OSError pass is against the attested
        # receipt (ts(5)) under the receipt-governs bar, not against the
        # ts(120) stamp.
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        eng.tick(ts(120))
        self.assertEqual(st.get_incident(iid)["sent_at"], ts(120))
        # The consume path is a directory: open() raises
        # IsADirectoryError, which still propagates...
        outbox_dir = self.scratch / "bridge-outbox-dir"
        outbox_dir.mkdir()
        with self.assertRaises(OSError):
            engine_mod.consume_bridge_outbox(st, outbox_dir)
        # ...but the driver ran before the re-raise: the provisional receipt
        # attested and the provisional ACK was re-judged and accepted.
        self.assertTrue(st.delivery_exists(iid, "receipt"))
        self.assertEqual(st.get_incident(iid)["status"], "acked")
        self.assertEqual(st.list_provisional("receipt"), [])
        self.assertEqual(st.list_provisional("ack"), [])

    def test_s2r93_pending_ack_expires_at_exact_bound(self):
        # Round-9 S2-R9-3 (MINOR): exact-boundary pin for the transition
        # (Sol C3: passes >= 21 after the increment), uncounted at every step:
        # the creating pass is the first counted pass, so the ACK is still
        # waiting after 20 consume passes in total and transitions to
        # `unresolved` at the 21st, with no ack or rejection ever landing in a
        # pass summary, and the incident stays open.
        st = self.make_store()
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        iid = result["incident"]["id"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)}) + "\n", encoding="utf-8")
        first = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(first, {"acks": 0, "receipts": 0,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(len(st.list_provisional("ack", "waiting")), 1)
        totals = {"acks": 0, "receipts": 0, "acks_rejected": 0}
        for _ in range(engine_mod.PROVISIONAL_MAX_WAITING_PASSES - 2):
            result = engine_mod.consume_bridge_outbox(
                st, outbox)
            for key in totals:
                totals[key] += result[key]
        # 20 consume passes in total: still waiting, uncounted.
        self.assertEqual(totals, {"acks": 0, "receipts": 0,
                                  "acks_rejected": 0})
        self.assertEqual(len(st.list_provisional("ack", "waiting")), 1)
        # The 21st pass transitions it to unresolved, still uncounted.
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result, {"acks": 0, "receipts": 0,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 1,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 1})
        self.assertEqual(st.list_provisional("ack", "waiting"), [])
        self.assertEqual(len(st.list_provisional("ack", "unresolved")), 1)
        self.assertEqual(st.get_incident(iid)["status"], "open")
        self.assertIsNone(st.get_incident(iid)["owner_ack_at"])

    def test_r7m3_replayed_receipt_not_recounted(self):
        # Round-7 R7-m3 (MINOR): a replayed receipt is not recounted; only an
        # actual recording counts (record_delivery reports it). Mechanism now:
        # durable provisional row + store-level receipt dedupe.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        iid = inc["id"]
        second = receiver.ingest(st, make_event(run_id=777),
                                 REQUIRED, REGISTRATION, now=T0)
        iid2 = second["incident"]["id"]
        engine_mod.Engine(st, sender=lambda action: None).tick(T0)
        lines = [
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)},
            {"type": "receipt", "incident_id": iid,
             "at": ts(10)},
            {"type": "ack", "incident_id": iid2,
             "text": "ACK " + iid2, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)},
        ]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text("".join(
            json.dumps(e) + "\n" for e in lines),
            encoding="utf-8")
        real_ack = st.record_ack
        calls = {"n": 0}

        def flaky_ack(ack_iid, **kwargs):
            if ack_iid == iid:
                calls["n"] += 1
                if calls["n"] == 2:
                    # The driver's re-judge of the provisional ACK fails
                    # transiently once: the row stays waiting, unaged for
                    # that pass.
                    raise sqlite3.OperationalError(
                        "database is locked")
            return real_ack(ack_iid, **kwargs)

        st.record_ack = flaky_ack
        try:
            first = engine_mod.consume_bridge_outbox(st, outbox)
        finally:
            st.record_ack = real_ack
        self.assertEqual(first, {"acks": 0, "receipts": 1,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        st.delete_cursor("bridge_outbox_cursor")
        replay = engine_mod.consume_bridge_outbox(st, outbox)
        # The receipt line replays but is NOT counted again (record_delivery
        # dedupe), the ACK line re-judges at intake and is accepted, and
        # exactly one receipt row exists.
        self.assertEqual(replay["receipts"], 0)
        self.assertEqual(replay["acks"], 1)
        rows = st.conn.execute(
            "SELECT COUNT(*) AS n FROM deliveries"
            " WHERE incident_id = ? AND kind = 'receipt'",
            (iid,)).fetchone()
        self.assertEqual(rows["n"], 1)

    def test_r7m2_duplicate_ack_against_acked_not_counted(self):
        # Round-7 R7-m2 (MINOR): the pass summaries counted a
        # REJECTION for a duplicate ACK judged against an
        # incident an earlier ACK already closed - a twin ACK
        # re-judged after its sibling won, and a replay of an
        # accepted ACK after a crash between the re-judge and
        # the cursor write. The obligation was met in both
        # shapes, so neither counts as a rejection now; a late
        # ACK against a green-closed incident still does.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        iid = inc["id"]
        ack1 = {"type": "ack", "incident_id": iid,
                "text": "ACK " + iid, "chat_id": "momo-main",
                "sender_id": "momo", "sender_verified": True,
                "msg_ts": ts(42)}
        receipt = {"type": "receipt", "incident_id": iid,
                   "at": ts(10)}
        ack2 = dict(ack1, msg_ts=ts(50))
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text("".join(
            json.dumps(e) + "\n" for e in (ack1, receipt, ack2)),
            encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result, {"acks": 1, "receipts": 1,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        self.assertEqual(st.get_incident(iid)["status"], "acked")
        # Replay shape: the cursor is lost (the crash window,
        # simulated by deleting it) and the whole file is
        # re-read; the accepted ACK and the receipt both replay
        # and neither is counted.
        st.delete_cursor("bridge_outbox_cursor")
        replay = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(replay, {"acks": 0, "receipts": 0,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        # A late ACK against a GREEN-closed incident is a real
        # rejection and still counts.
        second = receiver.ingest(st, make_event(run_id=777),
                                 REQUIRED, REGISTRATION, now=T0)
        iid2 = second["incident"]["id"]
        engine_mod.Engine(st, sender=lambda action: None).tick(T0)
        st.record_delivery(iid2, "receipt", ts(10))
        st.update_incident(iid2, green_at=ts(60),
                           status="self_resolved")
        outbox2 = self.scratch / "bridge-outbox2.jsonl"
        outbox2.write_text(json.dumps(
            {"type": "ack", "incident_id": iid2,
             "text": "ACK " + iid2, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(70)}) + "\n", encoding="utf-8")
        late = engine_mod.consume_bridge_outbox(st, outbox2)
        self.assertEqual(late["acks_rejected"], 1)

    def test_n4_slug_collision_keeps_both_reds(self):
        # Round-6 N4 (MAJOR): two distinct check names that
        # slugify identically ("Arch Guard!" and "arch-guard")
        # used to mint the SAME incident id; the id lookup in
        # insert_incident returned the first row as a
        # duplicate and the second check's red was never
        # recorded - the collision could ignore a red, the
        # opposite of the round-5 README residual's claim. The
        # id now carries a hash of the raw check name.
        st = self.make_store()
        first = receiver.ingest(
            st, make_event(check_name="Arch Guard!"),
            {"Arch Guard!", "arch-guard"}, REGISTRATION, now=T0)
        second = receiver.ingest(
            st, make_event(check_name="arch-guard"),
            {"Arch Guard!", "arch-guard"}, REGISTRATION, now=T0)
        self.assertEqual(first["status"], "created")
        self.assertEqual(second["status"], "created")
        self.assertNotEqual(first["incident"]["id"],
                            second["incident"]["id"])
        self.assertEqual(st.count_incidents(), 2)

    def test_n6_delivery_time_any_compares_parsed(self):
        # Round-6 n6 (MINOR): delivery_time_any used string
        # MIN, which sorts a fractional-second stamp before an
        # EARLIER whole-second one. The earliest is picked by
        # parsed time now.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        st.record_delivery(inc["id"], "receipt",
                           "2026-12-05T13:38:00.500Z")
        st.record_delivery(inc["id"], "receipt", T0)
        self.assertEqual(
            st.delivery_time_any(inc["id"], "receipt"), T0)

    def test_n9_same_id_coercion_int_str_only(self):
        # Round-6 n9 (MINOR): record_ack's same_id string
        # coercion matched across unrelated types - a float
        # sender 42.0 compared equal to the stored author
        # "42.0", and True to "True". The coercion is
        # int<->str only now; exact matches still work.
        st = self.make_store()
        reg = registration_mod.MappingRegistrationSource(
            {(REPO_ID, 1372): {"author": "42.0",
                               "target_chat": "momo-main"}})
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 reg, now=T0)
        iid = result["incident"]["id"]
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        eng.tick(T0)
        st.record_delivery(iid, "receipt", ts(10))
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id=42.0, sender_verified=True, msg_ts=ts(42))
        self.assertFalse(accepted)
        self.assertEqual(reason,
                         "sender is not the verified author")
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="42.0", sender_verified=True,
            msg_ts=ts(42))
        self.assertTrue(accepted, reason)

    def test_n5_corrupt_sent_at_restamped_on_delivery(self):
        # Round-6 n5 (MINOR, second half): _advance stamped
        # sent_at only when the stored value was falsy, so a
        # sent_at corrupted in-session (a truthy garbage
        # string) was never re-stamped and the incident stayed
        # un-ACKable until a reopen's repair cleared it. An
        # unparseable stamp counts as unset now: the next real
        # delivery re-stamps it.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        iid = inc["id"]
        st.conn.execute(
            "UPDATE incidents SET sent_at = 'garbage'"
            " WHERE id = ?", (iid,))
        st.conn.commit()
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append,
                                coordinator_chat="coord-main")
        actions = eng.tick(ts(30))
        self.assertEqual([a["kind"] for a in actions], ["resend"])
        inc = st.get_incident(iid)
        self.assertEqual(inc["sent_at"], ts(30))

    def test_mb_heal_after_escalate_first_delivery(self):
        # Round-5 M-B companion pin: the incident's FIRST
        # successful delivery is the ESCALATE stage (the author
        # is registered but has no chat, so send/resend are
        # undeliverable; the escalate goes to the coordinator
        # chat). The any-stage stamp (round-4 B1) sets sent_at
        # from the escalate; the ACK gate then still requires
        # the bridge receipt - stamped alone is not enough -
        # and once registration heals (a chat appears) and the
        # receipt lands, the author's ACK closes the incident.
        st = self.make_store()
        no_chat = registration_mod.MappingRegistrationSource(
            {(REPO_ID, 1372): {"author": "momo",
                               "target_chat": None}})
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 no_chat, now=T0)
        iid = result["incident"]["id"]
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append,
                                coordinator_chat="coord-main",
                                registration=no_chat)
        self.assertEqual(eng.tick(T0), [])
        self.assertEqual(eng.tick(ts(30)), [])
        actions = eng.tick(ts(60))
        self.assertEqual([a["kind"] for a in actions], ["escalate"])
        inc = st.get_incident(iid)
        self.assertEqual(inc["sent_at"], ts(60))
        # Registration heals (a chat appears); the ACK is
        # judged against it at intake - and rejected while no
        # receipt is on file.
        healed = registration_mod.MappingRegistrationSource(
            REGISTRATION)
        outbox = self.scratch / "bridge-outbox.jsonl"
        ack_line = json.dumps(
            {"type": "ack", "incident_id": iid,
             "text": "ACK " + iid, "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(90)})
        outbox.write_text(ack_line + "\n", encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(
            st, outbox, registration=healed)
        self.assertEqual(result["acks"], 0)
        # Round-9 RT9-2 expectation change (named): this
        # no-receipt rejection used to count as acks_rejected
        # 1 here; an ACK whose only missing gate half is the
        # receipt is now held as a provisional judgement instead
        # of counting final, so the count is 0 (it resolves
        # uncounted when the fresh ACK below closes the incident
        # - the driver re-judges it to the late outcome against
        # the acked incident, which the R7-m2 rule does not
        # count). The gate property this test pins - stamped
        # alone is not enough, a receipt is required - is
        # unchanged.
        self.assertEqual(result["acks_rejected"], 0)
        self.assertEqual(len(st.list_provisional("ack")), 1)
        self.assertEqual(st.get_incident(iid)["status"], "open")
        # With the receipt on file the same ACK is accepted.
        outbox2 = self.scratch / "bridge-outbox2.jsonl"
        outbox2.write_text(json.dumps(
            {"type": "receipt", "incident_id": iid,
             "at": ts(60)}) + "\n" + ack_line + "\n",
            encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(
            st, outbox2, registration=healed)
        self.assertEqual(result["acks"], 1)
        self.assertEqual(st.get_incident(iid)["status"], "acked")

    def test_mc_undeliverable_advance_stamps_from_row(self):
        # Round-5 M-C (MAJOR): the crash window on the
        # UNDELIVERABLE branch - a delivery row for this firing
        # exists (an earlier tick sent it, then the chat
        # vanished before the advance committed). The advance
        # used to pass no delivered_at, so sent_at was never
        # stamped and the incident stayed un-ACKable. It now
        # stamps from the existing row like the delivered
        # branch.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        st.record_delivery(iid, "send", T0, detail="due:" + T0)
        st.update_incident(iid, target_chat=None)
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        eng.tick(T0)
        inc = st.get_incident(iid)
        self.assertEqual(sent, [])
        self.assertEqual(inc["sent_at"], T0)
        self.assertEqual(inc["stage"], "resend")

    def test_m23_driver_lock_follows_db_inode(self):
        # Round-6 m23 (MINOR, round-5 PARTIAL): the driver
        # lock was only the <db>.lock sidecar, keyed by path -
        # the same DB reached through a hardlink alias has a
        # different sidecar, so two drivers could tick one
        # store. acquire_driver_lock also flocks the DB file
        # itself (device/inode-keyed): an alias contends.
        db = self.scratch / "inode-lock.db"
        alias = self.scratch / "inode-lock-alias.db"
        first = store_mod.acquire_driver_lock(str(db))
        self.assertIsNotNone(first)
        os.link(str(db), str(alias))
        second = store_mod.acquire_driver_lock(str(alias))
        self.assertIsNone(second)
        first.close()
        third = store_mod.acquire_driver_lock(str(alias))
        self.assertIsNotNone(third)
        third.close()

    def test_n4_engine_failure_summary_undeliverable_unknown(self):
        # Round-6 n4 (MINOR): engine.main's tick-failure
        # summary printed the PREVIOUS tick's
        # last_undeliverable as current (poller.main reported
        # None for the same case since round 5; the engine
        # side was missed). It reports None (unknown) now.
        import contextlib
        import io
        st = self.make_store()
        receiver.ingest(st, make_event(), REQUIRED, REGISTRATION,
                        now=T0)
        argv = ["engine.py", "--db", str(st.path), "--once",
                "--bridge-outbox",
                str(self.scratch / "bridge-outbox.jsonl")]
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(engine_mod.Engine, "tick",
                                  side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(buf):
            rc = engine_mod.main()
        self.assertEqual(rc, 1)
        summary = json.loads(
            [ln for ln in buf.getvalue().splitlines()
             if ln.strip()][-1])
        self.assertTrue(summary["tick_error"])
        self.assertIsNone(summary["undeliverable"])

    def test_mg_engine_main_prints_failure_summary(self):
        # Round-5 M-G (MAJOR): engine.main printed NOTHING when
        # the tick raised - the one run a supervisor inspects
        # had no machine-readable record. It now prints a
        # failure summary with tick_error, mirroring
        # poller.main, and --once still returns 1.
        import contextlib
        import io
        st = self.make_store()
        receiver.ingest(st, make_event(), REQUIRED, REGISTRATION,
                        now=T0)
        argv = ["engine.py", "--db", str(st.path), "--once",
                "--bridge-outbox",
                str(self.scratch / "bridge-outbox.jsonl")]
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(engine_mod.Engine, "tick",
                                  side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(buf):
            rc = engine_mod.main()
        self.assertEqual(rc, 1)
        lines = [ln for ln in buf.getvalue().splitlines()
                 if ln.strip()]
        summary = json.loads(lines[-1])
        self.assertTrue(summary["tick_error"])
        self.assertEqual(summary["actions"], 0)

    def test_m25_nontransient_database_error_skips_entry(self):
        # Round-5 minor: a NON-transient DatabaseError
        # (IntegrityError) on one outbox entry used to stop the
        # consume without advancing - intake wedged behind the
        # entry forever. It is permanent for that entry now:
        # skipped, and later entries still apply.
        import sqlite3 as sql3
        st2 = self.make_store()
        inc_b, _ = self.make_sent_incident(st2)
        result = receiver.ingest(
            st2, make_event(provider_id=77, run_id=777), REQUIRED,
            REGISTRATION, now=T0)
        inc_b2 = result["incident"]
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(
            json.dumps({"type": "receipt",
                        "incident_id": inc_b2["id"],
                        "at": ts(10)}) + "\n" +
            json.dumps({"type": "receipt",
                        "incident_id": inc_b["id"],
                        "at": ts(10)}) + "\n", encoding="utf-8")
        real_record = store_mod.Store.record_delivery

        def flaky(self, iid, kind, at, detail=None):
            if iid == inc_b2["id"]:
                raise sql3.IntegrityError("constraint failed")
            return real_record(self, iid, kind, at, detail)

        with mock.patch.object(store_mod.Store, "record_delivery",
                               flaky):
            result = engine_mod.consume_bridge_outbox(st2, outbox)
        self.assertEqual(result["receipts"], 1)
        self.assertTrue(st2.delivery_exists(inc_b["id"], "receipt"))
        self.assertFalse(
            st2.delivery_exists(inc_b2["id"], "receipt"))
        again = engine_mod.consume_bridge_outbox(st2, outbox)
        self.assertEqual(again["receipts"], 0)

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
        st.record_delivery(inc["id"], "receipt", ts(10))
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
        st.record_delivery(inc["id"], "receipt", ts(10))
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
        eng = engine_mod.Engine(st, sender=sent.append,
                                coordinator_chat="coord-main",
                                oncall_chat="oncall-main")
        self.assertEqual([a["kind"] for a in eng.tick(T0)], ["send"])
        self.assertEqual(eng.tick(ts(29)), [])
        self.assertEqual([a["kind"] for a in eng.tick(ts(30))], ["resend"])
        self.assertEqual([a["kind"] for a in eng.tick(ts(60))], ["escalate"])
        self.assertEqual([a["kind"] for a in eng.tick(ts(120))], ["takeover"])
        # Fix M15: the escalation clock never stamps takeover_at;
        # only an explicit record_takeover event does.
        self.assertIsNone(st.get_incident(iid)["takeover_at"])

    def test_late_tick_executes_all_due_in_order(self):
        st = self.make_store()
        ingest_payload(st, check_run_payload())
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append,
                                coordinator_chat="coord-main",
                                oncall_chat="oncall-main")
        kinds = [a["kind"] for a in eng.tick(ts(400))]
        self.assertEqual(kinds, ["send", "resend", "escalate", "takeover",
                                 "backup"])

    def test_m13_ladder_anchored_to_detected_at(self):
        # Ruling 2026-12-06: the ladder measures from detected_at.
        # A red detected 240s late starts its ladder at detection;
        # anchored to red_at, every stage would fire in one tick.
        st = self.make_store()
        result = receiver.ingest(st, make_event(red_at=T0), REQUIRED,
                                 REGISTRATION, now=ts(240))
        self.assertEqual(result["status"], "created")
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append,
                                coordinator_chat="coord-main",
                                oncall_chat="oncall-main")
        self.assertEqual([a["kind"] for a in eng.tick(ts(240))], ["send"])
        self.assertEqual(eng.tick(ts(269)), [])
        self.assertEqual([a["kind"] for a in eng.tick(ts(270))], ["resend"])
        self.assertEqual([a["kind"] for a in eng.tick(ts(300))],
                         ["escalate"])
        # red_at still anchors the red-to-ACK done-bar measurement.
        inc = st.get_incident(result["incident"]["id"])
        self.assertEqual(inc["red_at"], T0)
        self.assertEqual(inc["detected_at"], ts(240))

    def test_mg_sender_failure_retries_and_sent_at_only_on_success(self):
        # Round-2 M-G: REPLACES test_m6_no_double_send_after_sender_
        # failure, whose expectations encoded the record-first
        # trade-off (lost send, false sent_at). Under the reversed
        # semantics a sender failure writes a "<stage>_failed" audit
        # row, does not advance, does not stamp sent_at, and the
        # same firing retries next tick, landing exactly once.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        calls = []

        def flaky(action):
            calls.append(action)
            raise RuntimeError("sender died")

        eng = engine_mod.Engine(st, sender=flaky)
        self.assertEqual(eng.tick(T0), [])
        self.assertEqual(len(calls), 1)
        inc = st.get_incident(iid)
        self.assertEqual(inc["stage"], "send")
        self.assertIsNone(inc["sent_at"])
        self.assertTrue(st.delivery_exists(iid, "send_failed"))
        good = []
        eng2 = engine_mod.Engine(st, sender=good.append)
        actions = eng2.tick(T0)
        self.assertEqual([a["kind"] for a in actions], ["send"])
        self.assertEqual(len(good), 1)
        inc = st.get_incident(iid)
        self.assertEqual(inc["stage"], "resend")
        self.assertEqual(inc["sent_at"], T0)
        self.assertEqual(eng2.tick(T0), [])

    def test_mb_notice_failure_does_not_abort_tick(self):
        # Round-2 M-B: a sender failure inside _emit_notices used
        # to propagate out of tick() before any due incident was
        # processed (and killed poller.main's process). The notice
        # now stays pending for a retry and the tick proceeds.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        green = check_run_payload(id=90000000009, conclusion="success",
                                  completed_at=ts(300))
        ingest_payload(st, green, now=ts(300))
        other = ingest_payload(st, check_run_payload(
            id=90000000041, check_suite={"id": 90000000042}))
        self.assertEqual(other["status"], "created")

        def flaky(action):
            if action["kind"] in ("resolved_notice", "summary_notice"):
                raise RuntimeError("notice sender died")
            sent.append(action)

        sent = []
        eng = engine_mod.Engine(st, sender=flaky)
        actions = eng.tick(ts(300))
        # The due incident still ran (its whole ladder is due by
        # ts(300); the point is the tick was not aborted).
        self.assertIn("send", [a["kind"] for a in actions])
        self.assertEqual(len(st.pending_notices()), 1)
        good = []
        eng2 = engine_mod.Engine(st, sender=good.append)
        actions = eng2.tick(ts(400))
        self.assertEqual([a["kind"] for a in actions],
                         ["resolved_notice"])
        self.assertEqual(st.pending_notices(), [])

    def test_m7_resend_skipped_with_receipt(self):
        # Fix M7: with a bridge delivery receipt on file, the +30s
        # stage does not resend; the ladder still advances.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        st.record_delivery(inc["id"], "receipt", ts(10))
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append,
                                coordinator_chat="coord-main")
        self.assertEqual(eng.tick(ts(30)), [])
        self.assertEqual(st.get_incident(inc["id"])["stage"], "escalate")
        kinds = [a["kind"] for a in eng.tick(ts(60))]
        self.assertEqual(kinds, ["escalate"])

    def test_m14_backup_catchup_one_per_tick(self):
        # Fix M14: a very late tick emits at most one backup action.
        st = self.make_store()
        ingest_payload(st, check_run_payload())
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append,
                                coordinator_chat="coord-main",
                                oncall_chat="oncall-main")
        kinds = [a["kind"] for a in eng.tick(ts(3 * 3600))]
        self.assertEqual(kinds, ["send", "resend", "escalate",
                                 "takeover", "backup"])
        self.assertEqual(eng.tick(ts(3 * 3600 + 299)), [])
        self.assertEqual([a["kind"] for a in eng.tick(ts(3 * 3600 + 300))],
                         ["backup"])

    def test_mf_escalation_never_falls_back_to_author_chat(self):
        # Round-2 M-F: with no coordinator/on-call chat configured,
        # escalate/takeover stages used to be silently addressed to
        # the author's own chat. Now they are undeliverable (the
        # ladder still advances internally), the author only ever
        # receives send/resend/remind, and Engine warns at startup.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        sent = []
        with self.assertLogs("gate-signal.engine", level="WARNING"):
            eng = engine_mod.Engine(st, sender=sent.append)
        self.assertEqual([a["kind"] for a in eng.tick(T0)], ["send"])
        self.assertEqual([a["kind"] for a in eng.tick(ts(30))],
                         ["resend"])
        self.assertEqual(eng.tick(ts(60)), [])   # escalate: no target
        self.assertEqual(eng.tick(ts(120)), [])  # takeover: no target
        self.assertEqual([a["kind"] for a in sent], ["send", "resend"])
        self.assertTrue(all(a["target_chat"] == "momo-main"
                            for a in sent))
        inc = st.get_incident(iid)
        self.assertEqual(inc["stage"], "backup")
        self.assertTrue(st.delivery_exists_for(
            iid, "escalate", "due:" + ts(60) + ":undeliverable"))

    def test_m15_takeover_targets_and_explicit_event(self):
        # Fix M15: escalate routes to the coordinator, takeover to
        # on-call, both carry message text; takeover_at is set only
        # by record_takeover, which stops the ladder.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append,
                                coordinator_chat="coord-main",
                                oncall_chat="oncall-main")
        eng.tick(T0)
        escalate = [a for a in eng.tick(ts(60)) if a["kind"] == "escalate"]
        self.assertEqual(len(escalate), 1)
        self.assertEqual(escalate[0]["target_chat"], "coord-main")
        self.assertIn("GATE ESCALATED", escalate[0]["message"])
        takeover = eng.tick(ts(120))
        self.assertEqual(takeover[0]["target_chat"], "oncall-main")
        self.assertIn("GATE TAKEOVER OFFER", takeover[0]["message"])
        self.assertIsNone(st.get_incident(iid)["takeover_at"])
        row = st.record_takeover(iid, ts(200), by="muse")
        self.assertEqual(row["takeover_at"], ts(200))
        self.assertEqual(row["status"], "taken_over")
        self.assertEqual(eng.tick(ts(10000)), [])

    def test_m8_resolved_and_summary_notices_emitted(self):
        # Fix M8: the delivery consumer emits the queued
        # resolved_notice (sent incident) and summary_notice
        # (self-resolved incident), exactly once each.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        green = check_run_payload(id=90000000009, conclusion="success",
                                  completed_at=ts(300))
        outcome = ingest_payload(st, green, now=ts(300))
        self.assertEqual(outcome["status"], "green")
        self.assertEqual(st.get_incident(inc["id"])["status"], "resolved")
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        actions = eng.tick(ts(300))
        notices = [a for a in actions if a["kind"] == "resolved_notice"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["message"],
                         "RESOLVED %s green, no action needed" % inc["id"])
        self.assertEqual(eng.tick(ts(400)), [])
        # Unsent incident: summary, not a wake.
        result = ingest_payload(st, check_run_payload(
            id=90000000021, check_suite={"id": 90000000022}))
        iid2 = result["incident"]["id"]
        green2 = check_run_payload(
            id=90000000023, check_suite={"id": 90000000022},
            conclusion="success", completed_at=ts(500))
        ingest_payload(st, green2, now=ts(500))
        self.assertEqual(st.get_incident(iid2)["status"], "self_resolved")
        actions = eng.tick(ts(500))
        summaries = [a for a in actions if a["kind"] == "summary_notice"]
        self.assertEqual(len(summaries), 1)
        self.assertIn("RESOLVED " + iid2, summaries[0]["message"])

    def test_rb2_null_registration_records_undeliverable(self):
        # Round-2 RB2 + coordinator B2 ruling: with the null
        # registration source the incident is still recorded (never
        # silently dropped) but undeliverable: the engine never
        # calls the sender, never stamps sent_at, and the ladder
        # keeps advancing internally to backup.
        st = self.make_store()
        result = receiver.ingest(
            st, make_event(), REQUIRED,
            registration_mod.NullRegistrationSource(), now=T0)
        self.assertEqual(result["status"], "created")
        inc = result["incident"]
        self.assertIsNone(inc["author"])
        self.assertIsNone(inc["target_chat"])
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        self.assertEqual(eng.tick(T0), [])
        self.assertEqual(eng.tick(ts(400)), [])
        self.assertEqual(sent, [])
        after = st.get_incident(inc["id"])
        self.assertEqual(after["status"], "open")
        self.assertEqual(after["stage"], "backup")
        self.assertIsNone(after["sent_at"])
        self.assertTrue(st.delivery_exists_for(
            inc["id"], "send", "due:" + T0 + ":undeliverable"))

    def test_rb2_json_file_registration_source(self):
        # Round-2 RB2: the generic JSON-file registration source
        # (contents supplied locally, never committed) resolves the
        # author and chat, and the incident becomes deliverable.
        st = self.make_store()
        reg_file = self.scratch / "registration.json"
        reg_file.write_text(json.dumps(
            {"%d:1372" % REPO_ID: {"author": "momo",
                                   "target_chat": "momo-main"}}),
            encoding="utf-8")
        source = registration_mod.JsonFileRegistrationSource(reg_file)
        result = receiver.handle_event(
            st, "check_run", check_run_payload(), REQUIRED, source,
            now=T0)
        self.assertEqual(result["status"], "created")
        inc = result["incident"]
        self.assertEqual(inc["author"], "momo")
        self.assertEqual(inc["target_chat"], "momo-main")
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        actions = eng.tick(T0)
        self.assertEqual([a["kind"] for a in actions], ["send"])
        self.assertEqual(actions[0]["target_chat"], "momo-main")

    def test_m2_missing_registration_file_fails_loud(self):
        # Round-3 M2 (ruling 2026-12-06): a configured registration
        # file that is missing used to degrade silently - the JSON
        # source returned without a log line, neither main warned
        # (the warning covered only the null source), and every
        # incident was quietly undeliverable. Now the load failure
        # is logged, startup_problem() names it for the mains'
        # loud warning, and lookups still resolve (to None).
        missing = self.scratch / "no-such-registration.json"
        source = registration_mod.JsonFileRegistrationSource(missing)
        self.assertIsNotNone(source.startup_problem())
        with self.assertLogs("gate-signal.registration",
                             level="ERROR"):
            self.assertEqual(source.lookup(REPO_ID, 1372),
                             (None, None))
        with mock.patch.dict(
                os.environ,
                {"GATE_SIGNAL_REGISTRATION_FILE": str(missing)}):
            with self.assertLogs("gate-signal.registration",
                                 level="ERROR"):
                defaulted = registration_mod.default_registration()
        self.assertIsInstance(
            defaulted, registration_mod.JsonFileRegistrationSource)

    def test_m3_malformed_registration_entry_skips_only_that_pr(self):
        # Round-3 M3 (ruling 2026-12-06): one malformed entry used
        # to lose the red for its PR on both lanes - a string entry
        # raised AttributeError out of ingest, a list target_chat
        # raised sqlite InterfaceError at insert, an int author
        # was stored coerced and no ACK could ever match. Now the
        # entry loses only its own registration; every red is
        # still recorded.
        st = self.make_store()
        reg_file = self.scratch / "registration-mixed.json"
        reg_file.write_text(json.dumps({
            "%d:1372" % REPO_ID: {"author": "momo",
                                  "target_chat": "momo-main"},
            "%d:2002" % REPO_ID: "momo",
            "%d:2003" % REPO_ID: {"author": "x",
                                  "target_chat": ["a", "list"]},
            "%d:2004" % REPO_ID: {"author": 123,
                                  "target_chat": "chat"},
        }), encoding="utf-8")
        source = registration_mod.JsonFileRegistrationSource(reg_file)
        good = receiver.ingest(st, make_event(), REQUIRED, source,
                               now=T0)
        self.assertEqual(good["status"], "created")
        self.assertEqual(good["incident"]["author"], "momo")
        for pr in (2002, 2003, 2004):
            with self.subTest(pr=pr):
                result = receiver.ingest(
                    st, make_event(pr=pr, provider_id=50 + pr),
                    REQUIRED, source, now=T0)
                self.assertEqual(result["status"], "created")
                self.assertIsNone(result["incident"]["author"])
                self.assertIsNone(result["incident"]["target_chat"])
        self.assertEqual(st.count_incidents(), 4)
        # The raw-mapping path (receiver._registration) validates
        # the same way instead of raising.
        via_map = receiver.ingest(
            st, make_event(pr=2005, provider_id=99), REQUIRED,
            {(REPO_ID, 2005): "momo"}, now=T0)
        self.assertEqual(via_map["status"], "created")
        self.assertIsNone(via_map["incident"]["author"])

    def test_m4_registration_reresolves_at_delivery(self):
        # Round-3 M4 (ruling 2026-12-06): registration used to be
        # consulted exactly once, at insert - an incident created
        # while unregistered stayed undeliverable forever even
        # after the map appeared. The engine now re-resolves at
        # tick (delivery) time: the late registration heals it.
        st = self.make_store()
        result = receiver.ingest(
            st, make_event(), REQUIRED,
            registration_mod.NullRegistrationSource(), now=T0)
        self.assertEqual(result["status"], "created")
        iid = result["incident"]["id"]
        sent = []
        eng = engine_mod.Engine(
            st, sender=sent.append,
            registration=registration_mod.MappingRegistrationSource(
                REGISTRATION))
        actions = eng.tick(T0)
        self.assertEqual([a["kind"] for a in actions], ["send"])
        self.assertEqual(actions[0]["target_chat"], "momo-main")
        inc = st.get_incident(iid)
        self.assertEqual(inc["author"], "momo")
        self.assertEqual(inc["target_chat"], "momo-main")
        self.assertEqual(inc["sent_at"], T0)

    def test_m4_reassignment_revokes_former_author(self):
        # Round-3 M4: after a reassignment, ACK power follows the
        # CURRENT registration. Intake re-resolves before judging
        # the ACK: the former author's ACK is rejected, the new
        # author's is accepted.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        st.record_delivery(inc["id"], "receipt", ts(10))
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "ack", "incident_id": inc["id"],
             "text": "ACK " + inc["id"], "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)}) + "\n", encoding="utf-8")
        reassigned = registration_mod.MappingRegistrationSource(
            {(REPO_ID, 1372): {"author": "mallory",
                               "target_chat": "mallory-main"}})
        result = engine_mod.consume_bridge_outbox(
            st, outbox, registration=reassigned)
        # Round-5 expectation change (intake counts): the
        # former author's ACK is REJECTED (that is the point of
        # this test), and rejected ACKs are no longer counted
        # as applied - they are counted as acks_rejected.
        self.assertEqual(result["acks"], 0)
        self.assertEqual(result["acks_rejected"], 1)
        after = st.get_incident(inc["id"])
        self.assertEqual(after["author"], "mallory")
        self.assertEqual(after["status"], "open")
        self.assertIsNone(after["owner_ack_at"])
        accepted, reason = st.record_ack(
            inc["id"], text="ACK " + inc["id"],
            chat_id="mallory-main", sender_id="mallory",
            sender_verified=True, msg_ts=ts(50))
        self.assertTrue(accepted, reason)

    def test_b1_heal_after_undeliverable_send_keeps_ack(self):
        # Round-4 B1 (BLOCKING): sent_at used to be stamped only
        # by the SEND stage's advance. An incident born
        # unregistered fires its send stage undeliverable - the
        # stage advances but sent_at stays None - and when the
        # registration later heals, the resend really delivers,
        # yet record_ack rejects every ACK while sent_at is None:
        # the incident could never be ACKed and paged backup
        # every 300s forever. sent_at is now stamped on the
        # first successful delivery of ANY stage.
        st = self.make_store()
        result = receiver.ingest(
            st, make_event(), REQUIRED,
            registration_mod.NullRegistrationSource(), now=T0)
        self.assertEqual(result["status"], "created")
        iid = result["incident"]["id"]
        sent = []
        eng = engine_mod.Engine(
            st, sender=sent.append,
            registration=registration_mod.MappingRegistrationSource(
                {}))
        # First tick: the send stage fires undeliverable.
        self.assertEqual(eng.tick(T0), [])
        self.assertEqual(sent, [])
        inc = st.get_incident(iid)
        self.assertEqual(inc["stage"], "resend")
        self.assertIsNone(inc["sent_at"])
        # The registration appears; the resend at +30s delivers.
        eng.registration = \
            registration_mod.MappingRegistrationSource(REGISTRATION)
        actions = eng.tick(ts(30))
        self.assertEqual([a["kind"] for a in actions], ["resend"])
        inc = st.get_incident(iid)
        self.assertEqual(inc["sent_at"], ts(30))
        # Round-5 setup change (ACK gate call): the bridge
        # receipt for the resend must be on file too.
        st.record_delivery(iid, "receipt", ts(30))
        # And the author's ACK is accepted, closing the obligation.
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertTrue(accepted, reason)
        self.assertEqual(st.get_incident(iid)["owner_ack_at"],
                         ts(42))

    def test_m7_record_advance_crash_window_keeps_send_time(self):
        # Round-4 M7: a crash AFTER the delivery-record commit
        # but BEFORE the stage-advance commit left the incident
        # at the send stage with a delivery row on file. The
        # recovering tick skipped the send and advanced - but
        # stamped sent_at with the NEW tick's now, up to a full
        # poll interval after the message went out, so a genuine
        # ACK sent in between was rejected as "not after
        # sent_at". The advance now stamps sent_at from the
        # delivery row's own time.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        # Simulate the crashed tick: the send happened at T0 and
        # its row committed; the advance never did.
        st.record_delivery(iid, "send", T0, detail="due:" + T0)
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        eng.tick(ts(300))
        inc = st.get_incident(iid)
        self.assertEqual(inc["sent_at"], T0)
        # Round-5 setup change (ACK gate call): the bridge
        # receipt must be on file before the ACK is accepted.
        st.record_delivery(iid, "receipt", T0)
        # An ACK sent between the real send and the recovery
        # tick is accepted.
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main",
            sender_id="momo", sender_verified=True, msg_ts=ts(42))
        self.assertTrue(accepted, reason)

    def test_m5_blank_chat_targets_undeliverable(self):
        # Round-3 M5: an empty-string chat target (a set-but-empty
        # env var, or a blank registration entry) used to count as
        # deliverable - the stage "sent" to "" and stamped a false
        # sent_at. Blank is unset everywhere.
        st = self.make_store()
        result = receiver.ingest(
            st, make_event(), REQUIRED,
            {(REPO_ID, 1372): {"author": "momo", "target_chat": "  "}},
            now=T0)
        self.assertEqual(result["status"], "created")
        self.assertIsNone(result["incident"]["target_chat"])
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append,
                                coordinator_chat="",
                                oncall_chat="")
        self.assertIsNone(eng.coordinator_chat)
        self.assertEqual(eng.tick(T0), [])
        self.assertEqual(sent, [])
        # Escalation chats blank via env behave the same: with a
        # deliverable author chat, send/resend fire but escalate
        # (coordinator target "") is undeliverable.
        st2 = self.make_store("m5b")
        inc2, _ = self.make_sent_incident(st2)
        sent2 = []
        eng2 = engine_mod.Engine(st2, sender=sent2.append,
                                 coordinator_chat="")
        self.assertEqual([a["kind"] for a in eng2.tick(ts(30))],
                         ["resend"])
        self.assertEqual(eng2.tick(ts(60)), [])
        self.assertTrue(st2.delivery_exists_for(
            inc2["id"], "escalate",
            "due:" + ts(60) + ":undeliverable"))

    def test_m4_lookup_results_validated_and_guarded(self):
        # Round-4 M4: resolve() returned a RegistrationSource
        # lookup result completely unguarded - None raised
        # TypeError at the ingest unpack, a bare string unpacked
        # into single characters, a dict with an int author /
        # list chat stored coerced or raised at insert, and a
        # raising callable raised straight out of ingest. The
        # lookup path is now validated like every other path:
        # malformed resolves to unregistered, the red is still
        # recorded.
        st = self.make_store()

        class Source:
            def __init__(self, result):
                self.result = result

            def lookup(self, repo_id, pr):
                if isinstance(self.result, Exception):
                    raise self.result
                return self.result

        bad_results = [None, "ab",
                       {"author": 123, "target_chat": ["x"]},
                       {"author": "momo", "target_chat": ["x"]},
                       RuntimeError("source exploded"),
                       ("momo", ["x"]), 42]
        for i, bad in enumerate(bad_results):
            with self.subTest(result=repr(bad)):
                result = receiver.ingest(
                    st, make_event(pr=3000 + i,
                                   provider_id=60 + i),
                    REQUIRED, Source(bad), now=T0)
                self.assertEqual(result["status"], "created")
                self.assertIsNone(result["incident"]["author"])
                self.assertIsNone(
                    result["incident"]["target_chat"])
        # A raising mapping callable is contained the same way.
        raising = registration_mod.MappingRegistrationSource(
            lambda repo_id, pr: 1 / 0)
        result = receiver.ingest(
            st, make_event(pr=3100, provider_id=70), REQUIRED,
            raising, now=T0)
        self.assertEqual(result["status"], "created")
        self.assertIsNone(result["incident"]["author"])
        # A well-formed lookup result still passes through.
        good = receiver.ingest(
            st, make_event(pr=3101, provider_id=71), REQUIRED,
            Source(("momo", "momo-main")), now=T0)
        self.assertEqual(good["incident"]["author"], "momo")
        self.assertEqual(good["incident"]["target_chat"],
                         "momo-main")

    def test_m5_deleted_or_corrupt_registration_file_revokes(self):
        # Round-4 M5: deleting (or corrupting) the registration
        # file after a successful load used to pin the stale
        # in-memory map forever - _mtime was set BEFORE the
        # read, and a stat failure returned with the map
        # untouched - so revocation-by-deletion never revoked
        # and the former author kept ACK power. A failed load
        # now clears the map; a fixed file heals on next lookup.
        reg_file = self.scratch / "registration-revoke.json"
        source = registration_mod.JsonFileRegistrationSource(
            reg_file)
        stamp = [1700000000]

        def write(text):
            reg_file.write_text(text, encoding="utf-8")
            stamp[0] += 10
            os.utime(reg_file, (stamp[0], stamp[0]))

        write(json.dumps({"%d:1372" % REPO_ID:
                          {"author": "momo",
                           "target_chat": "momo-main"}}))
        self.assertEqual(source.lookup(REPO_ID, 1372),
                         ("momo", "momo-main"))
        reg_file.unlink()
        self.assertEqual(source.lookup(REPO_ID, 1372),
                         (None, None))
        write("{not json")
        self.assertEqual(source.lookup(REPO_ID, 1372),
                         (None, None))
        write(json.dumps({"%d:1372" % REPO_ID:
                          {"author": "mallory",
                           "target_chat": "mallory-main"}}))
        self.assertEqual(source.lookup(REPO_ID, 1372),
                         ("mallory", "mallory-main"))

    def test_m6_chat_without_author_is_unregistered(self):
        # Round-4 M6: an entry with a target_chat but no author
        # passed validation - deliverable (the send stage needs
        # only the chat) but un-ACKable forever (record_ack
        # requires the author). The pair is unregistered now.
        st = self.make_store()
        result = receiver.ingest(
            st, make_event(), REQUIRED,
            {(REPO_ID, 1372): {"target_chat": "momo-main"}},
            now=T0)
        self.assertEqual(result["status"], "created")
        self.assertIsNone(result["incident"]["author"])
        self.assertIsNone(result["incident"]["target_chat"])
        author, chat = registration_mod.clean_entry(
            {"author": None, "target_chat": "chat-x"})
        self.assertEqual((author, chat), (None, None))

    def test_ma_resolve_guards_callable_and_mapping(self):
        # Round-5 M-A (MAJOR): resolve()'s bare-callable and
        # plain-mapping branches were unguarded - a raising
        # callable propagated into ingest, and a callable
        # returning an (author, chat) PAIR was silently
        # unregistered. Both are guarded now and route through
        # _clean_lookup_result, like the lookup path.
        def boom(repo_id, pr):
            raise RuntimeError("source down")

        self.assertEqual(
            registration_mod.resolve(boom, REPO_ID, 1372),
            (None, None))
        pair = lambda repo_id, pr: ("momo", "momo-main")
        self.assertEqual(
            registration_mod.resolve(pair, REPO_ID, 1372),
            ("momo", "momo-main"))
        self.assertEqual(
            registration_mod.resolve(
                registration_mod.MappingRegistrationSource(pair),
                REPO_ID, 1372),
            ("momo", "momo-main"))

        class BadMapping:
            def get(self, key):
                raise RuntimeError("no get")

        self.assertEqual(
            registration_mod.resolve(BadMapping(), REPO_ID, 1372),
            (None, None))
        # A malformed raw result resolves to unregistered,
        # never raises.
        weird = lambda repo_id, pr: 42
        self.assertEqual(
            registration_mod.resolve(weird, REPO_ID, 1372),
            (None, None))

    def test_m31_registration_keys_validated(self):
        # Round-5 minor: registration file keys were never
        # validated - a typo'd key loaded cleanly, matched
        # nothing at lookup, and failed silently. Malformed
        # keys are dropped at load and counted by
        # startup_problem.
        reg_file = self.scratch / "registration.json"
        reg_file.write_text(json.dumps({
            "not-a-key": {"author": "mallory",
                          "target_chat": "mallory-main"},
            "%d:1372" % REPO_ID: {"author": "momo",
                                  "target_chat": "momo-main"}}),
            encoding="utf-8")
        source = registration_mod.JsonFileRegistrationSource(
            reg_file)
        problem = source.startup_problem()
        self.assertIsNotNone(problem)
        self.assertIn("1 malformed", problem)
        self.assertEqual(source.lookup(REPO_ID, 1372),
                         ("momo", "momo-main"))

    def test_m8_registration_stamp_includes_size(self):
        # Round-5 minor: the reload stamp was mtime alone - a
        # same-mtime rewrite (one-second granularity) of a
        # different size was served stale. The stamp is now
        # (mtime, size), and a failed load clears it.
        reg_file = self.scratch / "registration.json"
        reg_file.write_text(json.dumps(
            {"%d:1372" % REPO_ID: {"author": "momo",
                                   "target_chat": "momo-main"}}),
            encoding="utf-8")
        fixed = 1700000000  # identical mtime for both versions
        os.utime(reg_file, (fixed, fixed))
        source = registration_mod.JsonFileRegistrationSource(
            reg_file)
        self.assertEqual(source.lookup(REPO_ID, 1372),
                         ("momo", "momo-main"))
        reg_file.write_text(json.dumps(
            {"%d:1372" % REPO_ID: {"author": "marin",
                                   "target_chat": "marin-main"},
             "%d:2000" % REPO_ID: {"author": "momo",
                                   "target_chat": "momo-main"}}),
            encoding="utf-8")
        os.utime(reg_file, (fixed, fixed))
        self.assertEqual(source.lookup(REPO_ID, 1372),
                         ("marin", "marin-main"))

    def test_m35_json_registration_source_thread_safe(self):
        # Round-5 minor: one JsonFileRegistrationSource is
        # shared between the receiver's request threads and
        # the poller, and _load mutated the map unlocked - a
        # lookup could observe a half-replaced map. Lookups
        # serialize on a lock now: under concurrent rewrites
        # every lookup returns one of the two whole pairs and
        # nothing raises.
        reg_file = self.scratch / "registration.json"
        pair_a = {"author": "momo", "target_chat": "momo-main"}
        pair_b = {"author": "marin", "target_chat": "marin-main"}

        def write(pair):
            reg_file.write_text(json.dumps(
                {"%d:1372" % REPO_ID: pair}), encoding="utf-8")

        write(pair_a)
        source = registration_mod.JsonFileRegistrationSource(
            reg_file)
        errors = []
        results = []

        def worker():
            try:
                for _ in range(50):
                    results.append(source.lookup(REPO_ID, 1372))
            except Exception as exc:  # collected, asserted below
                errors.append(exc)

        threads = [threading.Thread(target=worker)
                   for _ in range(6)]
        for thread in threads:
            thread.start()
        for i in range(30):
            write(pair_b if i % 2 else pair_a)
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        allowed = {("momo", "momo-main"), ("marin", "marin-main"),
                   (None, None)}  # a mid-write read may fail loud
        self.assertTrue(all(r in allowed for r in results),
                        results[:5])

    def test_m26_registration_deep_nesting_fails_loud(self):
        # Round-5 minor: a deeply nested registration file
        # raises RecursionError out of json.loads - not a
        # ValueError - and it used to escape startup_problem
        # (and _load) and crash the caller. It is a loud
        # problem string / undeliverable lookup now.
        reg_file = self.scratch / "registration.json"
        # Round-6 n7 (fixture change, named): the depth-5000
        # fixture parses as a list on Python 3.12, so the test
        # never exercised the RecursionError branch there;
        # depth 20000 raises it for real (the code handles it
        # correctly, verified by the round-6 council at this
        # depth).
        reg_file.write_text("[" * 20000 + "]" * 20000,
                            encoding="utf-8")
        source = registration_mod.JsonFileRegistrationSource(
            reg_file)
        problem = source.startup_problem()
        self.assertIsNotNone(problem)
        self.assertEqual(source.lookup(REPO_ID, 1372),
                         (None, None))

    def test_me_poller_main_once(self):
        # Round-2 M-E: the production entry point itself - flock,
        # token, registration wiring, cycle + intake + tick - runs
        # end to end against a fake client. (Before round 2 no test
        # called any main().)
        db = self.scratch / "poller-main.db"
        reg_file = self.scratch / "registration.json"
        reg_file.write_text(json.dumps(
            {"%d:1372" % REPO_ID: {"author": "momo",
                                   "target_chat": "momo-main"}}),
            encoding="utf-8")
        cr = check_run_payload()["check_run"]
        client = FakeClient(repo_routes([pr_obj(1372)], crs=[cr]))
        argv = ["poller.py", "--db", str(db), "--repo",
                "%d=%s" % (REPO_ID, REPO), "--once"]
        env = {"GITHUB_TOKEN": "test-token",
               "GATE_SIGNAL_REGISTRATION_FILE": str(reg_file)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(poller, "GitHubClient",
                                  lambda store, token: client), \
                mock.patch.object(sys, "argv", argv):
            rc = poller.main()
        self.assertEqual(rc, 0)
        st = Store(db)
        self.stores.append(st)
        self.assertEqual(st.count_incidents(), 1)
        inc = st.get_incident(
            st.conn.execute("SELECT id FROM incidents").fetchone()["id"])
        # The registration source was really wired in (fix RB2)...
        self.assertEqual(inc["author"], "momo")
        self.assertEqual(inc["target_chat"], "momo-main")
        # ...and the tick really ran in main: the send was emitted
        # to the default outbox and sent_at was stamped.
        self.assertIsNotNone(inc["sent_at"])
        outbox = Path(db).parent / "outbox.jsonl"
        self.assertIn(inc["id"], outbox.read_text(encoding="utf-8"))

    def test_me_engine_main_once(self):
        # Round-2 M-E: the standalone driver entry point ticks a
        # real store once and exits 0.
        db = self.scratch / "engine-main.db"
        st = Store(db)
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=store_mod.now_ts())
        iid = result["incident"]["id"]
        st.close()
        argv = ["engine.py", "--db", str(db), "--once"]
        with mock.patch.object(sys, "argv", argv):
            rc = engine_mod.main()
        self.assertEqual(rc, 0)
        outbox = Path(db).parent / "outbox.jsonl"
        self.assertIn(iid, outbox.read_text(encoding="utf-8"))
        st2 = Store(db)
        self.stores.append(st2)
        self.assertIsNotNone(st2.get_incident(iid)["sent_at"])

    def test_mc_engine_main_refuses_when_locked(self):
        # Round-2 M-C: the standalone driver takes the same flock
        # as the poller and refuses to start (exit 3) while another
        # driver holds it - two drivers never tick one store.
        db = self.scratch / "engine-locked.db"
        handle = open(str(db) + ".lock", "a+")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            argv = ["engine.py", "--db", str(db), "--once"]
            with mock.patch.object(sys, "argv", argv):
                rc = engine_mod.main()
        finally:
            handle.close()
        self.assertEqual(rc, 3)

    def test_m9_tick_failure_fails_once(self):
        # Round-4 M9: when eng.tick() raised, poller.main
        # defaulted tick_actions to 0 and --once returned 0 -
        # the supervisor saw success while the escalation
        # ladder was down - and when the poll itself raised, no
        # JSON summary was printed at all. A failed tick now
        # fails --once, and a summary prints on every pass.
        import contextlib
        import io
        routes = repo_routes([pr_obj(1372)])

        class FakeGitHubClient(poller.GitHubClient):
            def __init__(self, store_, token_):
                self.fake = FakeClient(routes)

            def get(self, url, etag=None):
                return self.fake.get(url, etag)

        db = str(self.scratch / "poller.db")
        argv = ["poller", "--db", db, "--once", "--repo",
                "%d=%s" % (REPO_ID, REPO)]
        env = {"GITHUB_TOKEN": "tok",
               "GATE_SIGNAL_REGISTRATION_FILE": "/nonexistent.json"}
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.dict(os.environ, env), \
                mock.patch.object(poller, "GitHubClient",
                                  FakeGitHubClient), \
                mock.patch.object(engine_mod.Engine, "tick",
                                  side_effect=RuntimeError("down")), \
                contextlib.redirect_stdout(out):
            rc = poller.main()
        self.assertEqual(rc, 1)
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["tick_actions"], 0)
        self.assertIn("intake", summary)

    def test_m10_no_token_still_intakes_and_ticks(self):
        # Round-4 M10: the token check returned 2 BEFORE the
        # store/lock/engine were built, so a token-less run did
        # no local work at all - pending outbox ACKs and due
        # escalations stalled until a human restored the token,
        # although neither needs the network. The pass now runs
        # first; the exit code still reports the missing token.
        import contextlib
        import io
        db = str(self.scratch / "poller.db")
        st = store_mod.Store(db)
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        inc = result["incident"]
        # Round-6 N2 (expectation change, named): a receipt is
        # stored only when it attests a real delivery, so the
        # setup records the send the receipt attests (the old
        # setup had the receipt precede any delivery - exactly
        # the unattested shape N2 now skips at intake).
        st.record_delivery(inc["id"], "send", T0,
                           detail="due:" + T0)
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps({
            "type": "receipt", "incident_id": inc["id"],
            "at": ts(30)}) + "\n", encoding="utf-8")
        st.close()
        argv = ["poller", "--db", db, "--once", "--repo",
                "%d=%s" % (REPO_ID, REPO)]
        env = {"GATE_SIGNAL_REGISTRATION_FILE": "/nonexistent.json"}
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.dict(os.environ, env), \
                mock.patch.object(poller, "get_token",
                                  return_value=None), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = poller.main()
        self.assertEqual(rc, 2)
        st2 = store_mod.Store(db)
        # The receipt was consumed despite the missing token:
        # intake ran, and the delivery row exists.
        self.assertIsNotNone(st2.delivery_time_for(
            inc["id"], "receipt", None))
        st2.close()

    def test_m10_malformed_repo_spec_is_usage_error(self):
        # Round-4 M10: a malformed --repo spec passed parsing
        # and raised an uncaught ValueError from int() deep in
        # main (traceback, dead driver). argparse now owns the
        # shape: clean usage error, exit 2, no traceback.
        import contextlib
        import io
        for spec in ("not-a-spec", "abc=owner/name", "123="):
            with self.subTest(spec=spec):
                argv = ["poller", "--db", str(self.scratch / "x.db"),
                        "--once", "--repo", spec]
                with mock.patch.object(sys, "argv", argv), \
                        contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        poller.main()
                self.assertEqual(cm.exception.code, 2)

    def test_mb_poller_main_survives_cycle_failure(self):
        # Round-2 M-B: a client that raises on every call must not
        # kill the driver. EXPECTATION CHANGED in round 3 (named):
        # the old test expected exit 1 because the raising client
        # propagated out of poll_cycle; with list-level containment
        # (round-3 minor fix) the cycle now COMPLETES in degraded
        # form - list fetches fall back to the persisted PR list -
        # so --once exits 0, the failure is in the logs and the
        # summary's request counts, and the driver lives on. The
        # M-B property (no propagation, no death) is unchanged.
        class RaisingClient:
            calls = 0

            def get(self, url, etag=None):
                raise RuntimeError("network exploded")

        db = self.scratch / "poller-raising.db"
        argv = ["poller.py", "--db", str(db), "--repo",
                "%d=%s" % (REPO_ID, REPO), "--once"]
        with mock.patch.dict(os.environ,
                             {"GITHUB_TOKEN": "test-token"}), \
                mock.patch.object(poller, "GitHubClient",
                                  lambda store, token: RaisingClient()), \
                mock.patch.object(sys, "argv", argv):
            rc = poller.main()
        self.assertEqual(rc, 0)

    def test_m6_poll_failure_still_ticks(self):
        # Round-3 M6: intake + tick used to live inside
        # `if summary is not None`, so a poll_cycle that raised
        # skipped the tick for that cycle even though the tick
        # needs no network - during an outage the ladder stalled
        # and outbox ACKs waited a full interval. Now the tick
        # runs even with summary None; the exit code still
        # reports the failed cycle.
        db = self.scratch / "poller-m6.db"
        st = Store(db)
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        iid = result["incident"]["id"]
        st.close()
        argv = ["poller.py", "--db", str(db), "--repo",
                "%d=%s" % (REPO_ID, REPO), "--once"]
        with mock.patch.dict(os.environ,
                             {"GITHUB_TOKEN": "test-token"}), \
                mock.patch.object(poller, "poll_cycle",
                                  side_effect=RuntimeError(
                                      "cycle exploded")), \
                mock.patch.object(sys, "argv", argv):
            rc = poller.main()
        self.assertEqual(rc, 1)
        st2 = Store(db)
        self.stores.append(st2)
        self.assertIsNotNone(st2.get_incident(iid)["sent_at"])
        outbox = Path(db).parent / "outbox.jsonl"
        self.assertIn(iid, outbox.read_text(encoding="utf-8"))

    def test_m6_degraded_cycle_still_ticks(self):
        # Round-3 M6 + list containment: with the network fully
        # down the cycle completes degraded (rc 0) and the tick
        # still sends due incidents - the driver never stalls.
        class RaisingClient:
            calls = 0

            def get(self, url, etag=None):
                raise RuntimeError("network exploded")

        db = self.scratch / "poller-m6b.db"
        st = Store(db)
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION, now=T0)
        iid = result["incident"]["id"]
        st.close()
        argv = ["poller.py", "--db", str(db), "--repo",
                "%d=%s" % (REPO_ID, REPO), "--once"]
        with mock.patch.dict(os.environ,
                             {"GITHUB_TOKEN": "test-token"}), \
                mock.patch.object(poller, "GitHubClient",
                                  lambda store, token: RaisingClient()), \
                mock.patch.object(sys, "argv", argv):
            rc = poller.main()
        self.assertEqual(rc, 0)
        st2 = Store(db)
        self.stores.append(st2)
        self.assertIsNotNone(st2.get_incident(iid)["sent_at"])

    def test_m7_engine_intake_failure_does_not_block_tick(self):
        # Round-3 M7: engine.main wrapped intake AND tick in one
        # try, so a broken outbox (here: a directory) skipped the
        # tick and the due incident was never sent - poller.main,
        # separately guarded, did not have the defect. Now the
        # tick runs and the intake failure shows in the exit code.
        db = self.scratch / "engine-m7.db"
        st = Store(db)
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 REGISTRATION,
                                 now=store_mod.now_ts())
        iid = result["incident"]["id"]
        st.close()
        argv = ["engine.py", "--db", str(db), "--bridge-outbox",
                str(self.scratch), "--once"]
        with mock.patch.object(sys, "argv", argv):
            rc = engine_mod.main()
        self.assertEqual(rc, 1)
        outbox = Path(db).parent / "outbox.jsonl"
        self.assertIn(iid, outbox.read_text(encoding="utf-8"))
        st2 = Store(db)
        self.stores.append(st2)
        self.assertIsNotNone(st2.get_incident(iid)["sent_at"])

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

    def test_b1_pulls_304_still_reconciles(self):
        # Fix B1/M2: with the pulls list answering 304, the cycle
        # still re-fetches the PR's checks: a new check-run red is
        # created and a status green closes the earlier red.
        st = self.make_store()
        failure = {"id": 501, "context": "arch-guard", "state": "failure",
                   "updated_at": T0, "target_url": "https://example.com/1"}
        routes = repo_routes([pr_obj(1372)], statuses=[failure],
                             pulls_etag="P1")
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        first = poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(first["created"], 1)
        cr = check_run_payload()["check_run"]
        # Round-2 RB4 scenario note: a status green now closes only
        # its own provider's incident, so the success post carries
        # the red's provider id (501). The B1 property under test
        # (a pulls 304 still reconciles the PR) is unchanged.
        success = {"id": 501, "context": "arch-guard", "state": "success",
                   "updated_at": ts(300), "target_url": "https://x/2"}
        routes.update(repo_routes([pr_obj(1372)], crs=[cr],
                                  statuses=[success], pulls_etag="P1"))
        client.routes = routes
        second = poller.poll_cycle(st, client, repos, ts(300),
                                   REGISTRATION)
        self.assertEqual(second["created"], 1)
        self.assertEqual(second["greens"], 1)
        self.assertEqual(st.count_incidents(), 2)

    def test_b1_legacy_etag_without_persisted_list(self):
        # Fix B1 follow-on, found by the fix-round live cycle: a
        # pre-fix DB holds a pulls ETag but no persisted PR list, so
        # a 304 would reconcile nothing forever. The cycle must make
        # one unconditional fetch and restore the list.
        st = self.make_store()
        pulls_url = "%s/repos/%s/pulls?state=open&per_page=100" \
            % (API, REPO)
        st.set_cursor("etag:" + pulls_url, "P1")
        failure = {"id": 501, "context": "arch-guard", "state": "failure",
                   "updated_at": T0, "target_url": "https://example.com/1"}
        routes = repo_routes([pr_obj(1372)], statuses=[failure],
                             pulls_etag="P1")
        client = FakeClient(routes)
        summary = poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        self.assertEqual(summary["created"], 1)
        cached = st.get_cursor("prs:%s" % REPO_ID)
        self.assertIsNotNone(cached)
        self.assertEqual(json.loads(cached)[0]["number"], 1372)

    def test_rb1_second_status_provider_no_crash(self):
        # Round-2 RB1: two status reds for one context+SHA from
        # different providers are two incidents (draft section 1);
        # the second ingest used to raise IndexError inside
        # _later_in_lineage (sqlite3.Row has no "source" key and no
        # .get) and crash-loop the poller on every restart.
        st = self.make_store()
        first = receiver.ingest(st, make_event(
            source="status", provider_id=111, run_id=0, attempt=0,
            app_id=None), REQUIRED, REGISTRATION, now=T0)
        second = receiver.ingest(st, make_event(
            source="status", provider_id=222, run_id=0, attempt=0,
            app_id=None, red_at=ts(60)), REQUIRED, REGISTRATION,
            now=ts(60))
        self.assertEqual(first["status"], "created")
        self.assertEqual(second["status"], "created")
        self.assertEqual(st.count_incidents(), 2)
        self.assertEqual(st.get_incident(first["incident"]["id"])["status"],
                         "open")
        self.assertEqual(st.get_incident(second["incident"]["id"])["status"],
                         "open")

    def test_b6_sha_cursor_not_advanced_on_failure(self):
        # Fix B6: a failed observation leaves the SHA cursor alone,
        # so the PR is retried next cycle instead of lost forever.
        st = self.make_store()
        routes = repo_routes([pr_obj(1372)])
        cr_url = "%s/repos/%s/commits/%s/check-runs?per_page=100" \
            % (API, REPO, SHA)
        routes[cr_url] = (500, None, None)
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        first = poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(first["created"], 0)
        self.assertEqual(first["failed_prs"], 1)
        sha_key = "pr_sha:%s:1372" % REPO_ID
        self.assertIsNone(st.get_cursor(sha_key))
        cr = check_run_payload()["check_run"]
        routes[cr_url] = (200, {"check_runs": [cr]}, None)
        second = poller.poll_cycle(st, client, repos, ts(300),
                                   REGISTRATION)
        self.assertEqual(second["created"], 1)
        self.assertEqual(st.get_cursor(sha_key), SHA)

    def test_b7_etag_persisted_after_ingest(self):
        # Fix B7: if ingest crashes mid-cycle, the check-runs ETag
        # is not persisted, so the red is re-fetched next cycle.
        st = self.make_store()
        cr = check_run_payload()["check_run"]
        routes = repo_routes([pr_obj(1372)], crs=[cr], cr_etag="CR-ETAG")
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        cr_url = "%s/repos/%s/commits/%s/check-runs?per_page=100" \
            % (API, REPO, SHA)
        real_ingest = receiver.ingest

        def boom(*args, **kwargs):
            raise RuntimeError("ingest crashed")

        receiver.ingest = boom
        try:
            crashed = poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        finally:
            receiver.ingest = real_ingest
        # Round-2 RB1 changes this expectation: the per-PR guard now
        # contains an ingest crash (the cycle completes and counts
        # the PR failed) instead of propagating it. The B7 property
        # itself is unchanged: the ETag is still not persisted.
        self.assertEqual(crashed["failed_prs"], 1)
        self.assertIsNone(st.get_cursor("etag:" + cr_url))
        second = poller.poll_cycle(st, client, repos, ts(300),
                                   REGISTRATION)
        self.assertEqual(second["created"], 1)
        self.assertEqual(st.get_cursor("etag:" + cr_url), "CR-ETAG")

    def test_b4_budget_projection_enforced_midcycle(self):
        # Fix B4: the projection is re-checked per PR batch; once the
        # charged count crosses the hard cap mid-cycle, non-open PRs
        # are skipped while open-red PRs are still checked (M3).
        # Round-5 expectation change (fix M-E): PR 2001's batch
        # used to complete its status fetch past the cap and
        # advance its SHA cursor. The status fetch is gated now,
        # so the batch that reaches the cap FAILS its observation
        # (status refused at 900) and the cursor does not
        # advance - the PR is retried next cycle. The B4
        # properties stand: 2002 is skipped outright, the open
        # 2003 is still re-checked (cap-exempt).
        st = self.make_store()
        open_inc = receiver.ingest(st, make_event(pr=2003),
                                   REQUIRED, REGISTRATION, now=T0)
        self.assertEqual(open_inc["status"], "created")
        self.fill_rate_log(st, 895)
        routes = repo_routes([pr_obj(2001), pr_obj(2002), pr_obj(2003)])
        client = ChargingFakeClient(routes, st)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        summary = poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(summary["budget"], "stop")
        self.assertIsNone(st.get_cursor("pr_sha:%s:2001" % REPO_ID))
        self.assertIsNone(st.get_cursor("pr_sha:%s:2002" % REPO_ID))
        self.assertEqual(st.get_cursor("pr_sha:%s:2003" % REPO_ID), SHA)

    def test_ruling2_charged_counting_and_remaining_floor(self):
        # Ruling 2026-12-06: GitHubClient charges only non-304
        # responses and records X-RateLimit-Remaining; the guard
        # hard-stops when remaining drops below the fleet floor.
        import urllib.error

        class Resp:
            def __init__(self, payload, headers):
                self.status = 200
                self.headers = headers
                self._body = json.dumps(payload).encode()

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        st = self.make_store()
        client = poller.GitHubClient(st, "token")
        resp = Resp({"ok": True}, {"X-RateLimit-Remaining": "4321",
                                   "ETag": "e1"})
        with mock.patch("urllib.request.urlopen", return_value=resp):
            status, _, etag, _ = client.get("https://api.github.com/x")
        self.assertEqual(status, 200)
        self.assertEqual(etag, "e1")
        self.assertEqual(st.count_requests_total(), 1)
        self.assertEqual(st.get_cursor("ratelimit:remaining"), "4321")
        error = urllib.error.HTTPError(
            "https://api.github.com/x", 304, "Not Modified", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=error):
            status, _, _, _ = client.get("https://api.github.com/x",
                                         etag="e1")
        self.assertEqual(status, 304)
        self.assertEqual(st.count_requests_total(), 1)
        st.set_cursor("ratelimit:remaining", "400")
        self.assertEqual(poller.budget_state(st, T0), "stop")

    def test_rb5_remaining_floor_reprobes_after_ttl(self):
        # Round-2 RB5 (Seat 2 P4): a below-floor remaining reading
        # used to latch the guard in stop forever - in stop mode
        # the cycle issued zero requests, so the cursor never
        # refreshed, even after the quota window reset. The reading
        # now goes stale after the TTL and the guard re-probes.
        st = self.make_store()
        st.set_cursor("ratelimit:remaining", "400")
        st.set_cursor("ratelimit:remaining_at", T0)
        self.assertEqual(poller.budget_state(st, T0), "stop")
        self.assertEqual(poller.budget_state(st, ts(700)), "ok")
        # Cycle level: a stale below-floor reading does not blind
        # the cycle; it observes and creates as usual.
        st2 = self.make_store("reprobe.db")
        st2.set_cursor("ratelimit:remaining", "100")
        st2.set_cursor("ratelimit:remaining_at", ts(-700))
        failure = {"id": 501, "context": "arch-guard",
                   "state": "failure", "updated_at": T0,
                   "target_url": "https://example.com/1"}
        client = FakeClient(repo_routes([pr_obj(1372)],
                                        statuses=[failure]))
        summary = poller.poll_cycle(
            st2, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        self.assertGreater(summary["requests"], 0)
        self.assertEqual(summary["created"], 1)

    def test_m3_stop_mode_checks_open_red_only(self):
        # Fix M3: at the hard cap the cycle degrades to open-red-only
        # over the persisted PR list instead of going blind.
        sha2 = "a" * 40
        st = self.make_store()
        routes = repo_routes([pr_obj(1372), pr_obj(2002, sha2)])
        for key, data in (("check-runs?per_page=100", {"check_runs": []}),
                          ("status", {"statuses": []})):
            routes["%s/repos/%s/commits/%s/%s" % (API, REPO, sha2, key)] = \
                (200, data, None)
        routes["%s/repos/%s/actions/runs?head_sha=%s&per_page=100"
               % (API, REPO, sha2)] = (200, {"workflow_runs": []}, None)
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        failure = {"id": 501, "context": "arch-guard", "state": "failure",
                   "updated_at": T0, "target_url": "https://example.com/1"}
        routes["%s/repos/%s/commits/%s/status" % (API, REPO, SHA)] = \
            (200, {"statuses": [failure]}, None)
        first = poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(first["created"], 1)
        self.fill_rate_log(st, 900)
        client.fetched.clear()
        second = poller.poll_cycle(st, client, repos, ts(300),
                                   REGISTRATION)
        self.assertEqual(second["budget"], "stop")
        status1 = "%s/repos/%s/commits/%s/status" % (API, REPO, SHA)
        status2 = "%s/repos/%s/commits/%s/status" % (API, REPO, sha2)
        self.assertIn(status1, client.fetched)
        self.assertNotIn(status2, client.fetched)

    def test_m9_pagination_followed(self):
        # Fix M9: Link pagination is followed on the pulls list.
        st = self.make_store()
        page2 = "%s/repos/%s/pulls?state=open&per_page=100&page=2" \
            % (API, REPO)
        routes = repo_routes([pr_obj(1372)])
        pulls_url = "%s/repos/%s/pulls?state=open&per_page=100" \
            % (API, REPO)
        routes[pulls_url] = (200, [pr_obj(1372)], None,
                             {"Link": '<%s>; rel="next"' % page2})
        routes[page2] = (200, [pr_obj(2002)], None)
        client = FakeClient(routes)
        summary = poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        self.assertIn(page2, client.fetched)
        self.assertEqual(st.get_cursor("pr_sha:%s:1372" % REPO_ID), SHA)
        self.assertEqual(st.get_cursor("pr_sha:%s:2002" % REPO_ID), SHA)

    def test_m13_cap_admission_bound(self):
        # Round-3 M13 + ruling (3): 900 is a work-ADMISSION cap,
        # and the module docstring now says exactly that (the
        # round-2 "never overshot" claim was false: cycles ended
        # at 901-904). Admission is checked before every list
        # request; admitted work may finish past the cap by at
        # most one batch (BATCH_PROJECTION).
        # (a) No open incidents: from 899 charged, the pulls fetch
        # is admitted (899 -> 900) and everything after - the
        # closed walk, per-PR work - is refused. Total lands
        # exactly on the cap.
        repos = [{"id": REPO_ID, "full_name": REPO}]
        st = self.make_store("cap-a.db")
        self.fill_rate_log(st, 899)
        client = ChargingFakeClient(repo_routes([pr_obj(1372)]), st)
        summary = poller.poll_cycle(st, client, repos, T0,
                                    REGISTRATION)
        self.assertEqual(st.count_requests_total(), 900)
        self.assertEqual(summary["budget"], "stop")
        self.assertIsNone(st.get_cursor("pr_sha:%s:1372" % REPO_ID))
        # (b) An already-open red is re-checked even at the cap
        # (fix M3): from 897, the exempt batch completes - pulls,
        # closed walk, protection, check-runs, runs, status - and
        # the total overshoots by less than one batch projection.
        st = self.make_store("cap-b.db")
        created = receiver.ingest(st, make_event(), REQUIRED,
                                  REGISTRATION, now=T0)
        self.assertEqual(created["status"], "created")
        self.fill_rate_log(st, 897)
        cr = check_run_payload()["check_run"]
        client = ChargingFakeClient(
            repo_routes([pr_obj(1372)], crs=[cr]), st)
        poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        total = st.count_requests_total()
        self.assertEqual(total, 903)
        self.assertLessEqual(total, 900 + poller.BATCH_PROJECTION)
        self.assertEqual(st.get_cursor("pr_sha:%s:1372" % REPO_ID),
                         SHA)

    def test_mh_closed_walk_bounded(self):
        # Round-3 M-H (coordinator ruling): REPLACES the round-2
        # test, which routed on the exact "&since=" URL - GitHub's
        # GET /pulls has no since parameter and silently ignores
        # it, so the old test verified intent, not the API. The
        # real bound: the closed list is sorted updated-desc; the
        # walk stops after the first page that is entirely older
        # than the last_poll cursor and never fetches past it.
        # First cycle (no cursor): a closed PR reconciles only
        # when it carries an open incident.
        st = self.make_store()
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        page2 = closed_url + "&page=2"
        page3 = closed_url + "&page=3"

        def closed_pr(number, updated):
            return {"number": number, "head": {"sha": SHA},
                    "base": {"ref": "main"}, "updated_at": updated}

        routes = repo_routes([pr_obj(1372)])
        routes[closed_url] = (200, [closed_pr(3001, T0)], None)
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertIsNone(st.get_cursor("pr_sha:%s:3001" % REPO_ID))
        # Second cycle: last_poll is T0. Page 1 mixes newer items;
        # page 2 is entirely older than T0, so page 3 (which the
        # Link header offers) is never fetched.
        routes[closed_url] = (
            200, [closed_pr(3002, ts(200)), closed_pr(3003, ts(100))],
            None, {"Link": '<%s>; rel="next"' % page2})
        routes[page2] = (200, [closed_pr(3004, ts(-1000))], None,
                         {"Link": '<%s>; rel="next"' % page3})
        routes[page3] = (200, [closed_pr(3005, ts(-2000))], None)
        client.routes = routes
        client.fetched.clear()
        poller.poll_cycle(st, client, repos, ts(300), REGISTRATION)
        self.assertIn(page2, client.fetched)
        self.assertNotIn(page3, client.fetched)
        # The newer close reconciled; the older one did not.
        self.assertEqual(st.get_cursor("pr_sha:%s:3002" % REPO_ID),
                         SHA)
        self.assertIsNone(st.get_cursor("pr_sha:%s:3004" % REPO_ID))

    def test_mh_closed_walk_page_cap(self):
        # Round-3 minor (first-cycle pages uncapped): with no
        # cursor and an endless Link chain, the walk stops at the
        # hard page cap instead of paging the whole history.
        st = self.make_store()
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        routes = repo_routes([pr_obj(1372)])
        url = closed_url
        for page_no in range(1, poller.CLOSED_MAX_PAGES + 3):
            nxt = closed_url + "&page=%d" % (page_no + 1)
            routes[url] = (200, [{"number": 4000 + page_no,
                                  "head": {"sha": SHA},
                                  "base": {"ref": "main"},
                                  "updated_at": T0}], None,
                           {"Link": '<%s>; rel="next"' % nxt})
            url = nxt
        client = FakeClient(routes)
        poller.poll_cycle(st, client,
                          [{"id": REPO_ID, "full_name": REPO}], T0,
                          REGISTRATION)
        closed_fetches = [u for u in client.fetched
                          if "state=closed" in u]
        self.assertEqual(len(closed_fetches),
                         poller.CLOSED_MAX_PAGES)

    def test_m1_closed_walk_per_page_cap_gate(self):
        # Round-4 M1: the closed walk checked the budget cap
        # once before starting, then paged up to CLOSED_MAX_PAGES
        # past it - the documented "admission before every list
        # request" bound was false on this path (899 + pulls 1 +
        # walk 10 = 909 was reachable). Every page now passes the
        # admission gate: from 898 charged, the pulls fetch lands
        # on 899, ONE closed page lands exactly on 900, and the
        # gate refuses the second page.
        st = self.make_store()
        self.fill_rate_log(st, 898)
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        routes = repo_routes([pr_obj(1372)])
        url = closed_url
        for page_no in range(1, 6):
            nxt = closed_url + "&page=%d" % (page_no + 1)
            routes[url] = (200, [{"number": 5000 + page_no,
                                  "head": {"sha": SHA},
                                  "base": {"ref": "main"},
                                  "updated_at": T0}], None,
                           {"Link": '<%s>; rel="next"' % nxt})
            url = nxt
        client = ChargingFakeClient(routes, st)
        poller.poll_cycle(st, client,
                          [{"id": REPO_ID, "full_name": REPO}], T0,
                          REGISTRATION)
        self.assertEqual(st.count_requests_total(), 900)
        closed_fetches = [u for u in client.fetched
                          if "state=closed" in u]
        self.assertEqual(len(closed_fetches), 1)

    def test_m2_last_poll_not_advanced_on_failed_walk(self):
        # Round-4 M2: last_poll advanced at the end of EVERY
        # cycle, including cycles whose closed walk failed or
        # was skipped - a PR that went red and closed inside
        # such a window fell behind the advanced cursor and was
        # never reconciled by any later cycle. The cursor now
        # advances only when the walk actually ran successfully.
        st = self.make_store()
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        routes = repo_routes([pr_obj(1372)])
        routes[closed_url] = (200, [], None)
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         T0)
        # Cycle 2: the closed walk fails outright (500).
        routes[closed_url] = (500, None, None)
        client.routes = routes
        poller.poll_cycle(st, client, repos, ts(100),
                          REGISTRATION)
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         T0)
        # A PR closed at ts(50), inside the failed window...
        routes[closed_url] = (200, [{"number": 6001,
                                     "head": {"sha": SHA},
                                     "base": {"ref": "main"},
                                     "updated_at": ts(50)}], None)
        client.routes = routes
        poller.poll_cycle(st, client, repos, ts(200),
                          REGISTRATION)
        # ...is still reconciled by the next successful walk,
        # because the cursor never jumped past it.
        self.assertEqual(st.get_cursor("pr_sha:%s:6001" % REPO_ID),
                         SHA)
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         ts(200))

    def test_m3_truncated_walk_cursor_stops_at_oldest_visited(self):
        # Round-4 M3: when the closed walk truncated at the page
        # cap, last_poll still advanced to now, and the next
        # cycle's stop rule stranded every unvisited page
        # forever. The cursor now advances only to the oldest
        # updated_at actually visited, so the tail stays ahead
        # of the cursor and the next walk re-walks the frontier
        # instead of stopping at page 1.
        st = self.make_store()
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        routes = repo_routes([pr_obj(1372)])
        url = closed_url
        for page_no in range(1, 13):
            nxt = closed_url + "&page=%d" % (page_no + 1)
            routes[url] = (200, [{"number": 7000 + page_no,
                                  "head": {"sha": SHA},
                                  "base": {"ref": "main"},
                                  "updated_at":
                                      ts(100 * (13 - page_no))}],
                           None,
                           {"Link": '<%s>; rel="next"' % nxt})
            url = nxt
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        poller.poll_cycle(st, client, repos, ts(5000),
                          REGISTRATION)
        # 10 pages visited (ts(1200) down to ts(300)); the
        # cursor stops at the oldest VISITED stamp, not now.
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         ts(300))
        client.fetched.clear()
        poller.poll_cycle(st, client, repos, ts(6000),
                          REGISTRATION)
        closed_fetches = [u for u in client.fetched
                          if "state=closed" in u]
        self.assertEqual(len(closed_fetches),
                         poller.CLOSED_MAX_PAGES)
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         ts(300))

    def test_b1_failed_closed_walk_persists_no_etags(self):
        # Round-5 B1 (BLOCKING, round-4 M1 regression): the
        # closed walk returned the ETags of the pages fetched
        # before a failure, the caller persisted them, and the
        # next cycle 304ed on exactly those pages and ended
        # "complete" - the closed red on the failed page was
        # never reconciled. A failed walk now returns no ETags.
        st = self.make_store()
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        page2 = closed_url + "&page=2"
        routes = repo_routes([pr_obj(1372)])
        routes[closed_url] = (200, [], None)
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         T0)
        # Cycle 2: page 1 carries a closed red PR and an ETag;
        # page 2 fails outright.
        cr = check_run_payload()["check_run"]
        routes = repo_routes([pr_obj(1372)], crs=[cr])
        routes[closed_url] = (
            200, [{"number": 6001, "head": {"sha": SHA},
                   "base": {"ref": "main"}, "updated_at": ts(50)}],
            "E1", {"Link": '<%s>; rel="next"' % page2})
        routes[page2] = (500, None, None)
        client = FakeClient(routes)
        poller.poll_cycle(st, client, repos, ts(100), REGISTRATION)
        self.assertIsNone(st.get_cursor("etag:" + closed_url))
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         T0)
        self.assertFalse(st.has_open_incident(REPO_ID, 6001))
        # Cycle 3: the walk is healthy; the red is reconciled
        # because page 1 is really fetched again (no stored
        # ETag to 304 against).
        routes[page2] = (200, [], None)
        client = FakeClient(routes)
        poller.poll_cycle(st, client, repos, ts(200), REGISTRATION)
        self.assertIn(closed_url, client.fetched)
        self.assertTrue(st.has_open_incident(REPO_ID, 6001))

    def test_b2_transient_closed_failure_not_stranded(self):
        # Round-5 B2 (BLOCKING): a transient per-PR failure on
        # a closed PR used to strand it forever: the walk had
        # succeeded, so last_poll advanced past the PR's
        # updated_at and its page ETag persisted, and no later
        # cycle ever offered it again. The cursor now stops at
        # the failed PR and the cycle's closed ETags are
        # dropped, so the next cycle retries it.
        st = self.make_store()
        sha2 = "f" * 40
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        routes = repo_routes([pr_obj(1372)])
        routes[closed_url] = (200, [], None)
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         T0)
        cr_url2 = ("%s/repos/%s/commits/%s/check-runs?per_page=100"
                   % (API, REPO, sha2))
        routes[closed_url] = (
            200, [{"number": 6001, "head": {"sha": sha2},
                   "base": {"ref": "main"}, "updated_at": ts(50)}],
            "E9")
        routes[cr_url2] = (500, None, None)  # transient failure
        routes["%s/repos/%s/actions/runs?head_sha=%s&per_page=100"
               % (API, REPO, sha2)] = \
            (200, {"workflow_runs": []}, None)
        routes["%s/repos/%s/commits/%s/status" % (API, REPO, sha2)] \
            = (200, {"statuses": []}, None)
        client = FakeClient(routes)
        summary = poller.poll_cycle(st, client, repos, ts(100),
                                    REGISTRATION)
        self.assertEqual(summary["failed_prs"], 1)
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         ts(50))
        self.assertIsNone(st.get_cursor("etag:" + closed_url))
        self.assertFalse(st.has_open_incident(REPO_ID, 6001))
        # Next cycle, healthy: the PR is offered again and its
        # red is recorded.
        cr = dict(check_run_payload()["check_run"], head_sha=sha2)
        routes[cr_url2] = (200, {"check_runs": [cr]}, None)
        client = FakeClient(routes)
        poller.poll_cycle(st, client, repos, ts(200), REGISTRATION)
        self.assertTrue(st.has_open_incident(REPO_ID, 6001))

    def test_n1_closed_pr_budget_skip_not_stranded(self):
        # Round-6 N1 (MAJOR): the round-5 B2 floor only counted
        # FAILURES. A closed PR whose observation was SKIPPED by
        # the budget gate (restricted/stop early return in
        # _process_pr: unchanged SHA, no open incident yet - the
        # very case the closed walk exists to catch) recorded no
        # failure, so last_poll advanced past it and the red was
        # stranded permanently and silently. A designed skip now
        # engages the same floor as a failure. (Seat 1's round-6
        # repro, adopted as the pin.)
        st = self.make_store()
        repos = [{"id": REPO_ID, "full_name": REPO}]
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        # Cycle 1 (healthy): 6001 open, observed, no red yet.
        routes = repo_routes([pr_obj(1372), pr_obj(6001)])
        routes[closed_url] = (200, [], None)
        client = FakeClient(routes)
        poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(st.get_cursor("pr_sha:%s:6001" % REPO_ID),
                         SHA)
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID), T0)
        # Cycle 2 (restricted budget): 6001 has closed with the
        # same head SHA and its red now exists, updated ts(50).
        self.fill_rate_log(st, 805)
        cr = check_run_payload()["check_run"]
        routes = repo_routes([pr_obj(1372)], crs=[cr])
        routes[closed_url] = (
            200, [{"number": 6001, "head": {"sha": SHA},
                   "base": {"ref": "main"}, "updated_at": ts(50)}],
            "E9")
        client = ChargingFakeClient(routes, st)
        summary = poller.poll_cycle(st, client, repos, ts(100),
                                    REGISTRATION)
        # The skip is not a failure - but the floor engages: the
        # cursor stops at the skipped PR and the cycle's closed
        # ETags are dropped, exactly as for a failure.
        self.assertEqual(summary["failed_prs"], 0)
        self.assertEqual(st.get_cursor("last_poll:%s" % REPO_ID),
                         ts(50))
        self.assertIsNone(st.get_cursor("etag:" + closed_url))
        self.assertFalse(st.has_open_incident(REPO_ID, 6001))
        # Cycle 3 (healthy, rate window expired): the PR is
        # offered again and its red is finally recorded.
        client = FakeClient(routes)
        poller.poll_cycle(st, client, repos, ts(3700), REGISTRATION)
        self.assertTrue(st.has_open_incident(REPO_ID, 6001))

    def test_md_304_page_without_link_pages_onward(self):
        # Round-5 M-D (MAJOR): a 304 page used to end the
        # closed walk as complete - but GitHub sends no Link
        # header on a 304 (verified live 2026-12-06), so the
        # walk "finished" without ever looking at later pages
        # and last_poll advanced past them. The walk now pages
        # onward with a constructed next-page URL.
        st = self.make_store()
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        page2 = closed_url + "&page=2"
        routes = repo_routes([pr_obj(1372)])
        routes[closed_url] = (
            200, [{"number": 6001, "head": {"sha": SHA},
                   "base": {"ref": "main"}, "updated_at": T0}], "E1")
        client = FakeClient(routes)
        repos = [{"id": REPO_ID, "full_name": REPO}]
        poller.poll_cycle(st, client, repos, T0, REGISTRATION)
        self.assertEqual(st.get_cursor("etag:" + closed_url), "E1")
        # Cycle 2: page 1 is unchanged (304, no Link header -
        # FakeClient models exactly that); page 2 carries a
        # freshly closed red the walk must still reach.
        cr = check_run_payload()["check_run"]
        routes = repo_routes([pr_obj(1372)], crs=[cr])
        routes[closed_url] = (
            200, [{"number": 6001, "head": {"sha": SHA},
                   "base": {"ref": "main"}, "updated_at": T0}], "E1")
        routes[page2] = (
            200, [{"number": 6002, "head": {"sha": SHA},
                   "base": {"ref": "main"}, "updated_at": ts(10)}],
            None)
        client = FakeClient(routes)
        poller.poll_cycle(st, client, repos, ts(100), REGISTRATION)
        self.assertIn(page2, client.fetched)
        self.assertTrue(st.has_open_incident(REPO_ID, 6002))

    def test_mj_requests_cap_exit_is_truncated(self):
        # Round-5 M-J (MAJOR): a closed walk cut by the
        # requests cap used to report ok=True, truncated=False,
        # so last_poll jumped to now past unvisited pages. The
        # exit is now reported as truncated, and a truncated
        # walk that visited no timestamped page leaves the
        # cursor untouched.
        class Endless304Client(FakeClient):
            def get(self, url, etag=None):
                if "state=closed" in url:
                    self.calls += 1
                    self.fetched.append(url)
                    nxt = poller._constructed_next_page(url)
                    return 304, None, "E", {
                        "Link": '<%s>; rel="next"' % nxt}
                return super().get(url, etag)

        st = self.make_store()
        closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                      "&direction=desc&per_page=100" % (API, REPO))
        client = Endless304Client({})
        walk = poller._fetch_closed_pages(st, client, closed_url,
                                          None, T0)
        self.assertTrue(walk["ok"])
        self.assertTrue(walk["truncated"])
        self.assertEqual(client.calls, poller.CLOSED_MAX_REQUESTS)
        client = Endless304Client(repo_routes([pr_obj(1372)]))
        poller.poll_cycle(st, client,
                          [{"id": REPO_ID, "full_name": REPO}], T0,
                          REGISTRATION)
        self.assertIsNone(st.get_cursor("last_poll:%s" % REPO_ID))

    def test_me_status_fetch_gated_and_exempt_bound(self):
        # Round-5 M-E (MAJOR): the combined-status fetch was
        # the one charged request in the per-PR batch with no
        # admission gate, and the documented stop-mode bound
        # (7 per open PR) forgot the protection fetch - the
        # true bound is 8 per open PR.
        # (a) The gate: from 896 charged, the batch spends
        # pulls/closed/protection/check-runs up to exactly 900;
        # the workflow-runs fetch is refused by its own gate
        # and the status fetch must now be refused too - the
        # total lands ON the cap, not past it.
        st = self.make_store()
        self.fill_rate_log(st, 896)
        cr = check_run_payload()["check_run"]
        routes = repo_routes([pr_obj(1372)], crs=[cr])
        client = ChargingFakeClient(routes, st)
        summary = poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        self.assertEqual(st.count_requests_total(), 900)
        status_url = "%s/repos/%s/commits/%s/status" % (API, REPO,
                                                        SHA)
        self.assertNotIn(status_url, client.fetched)
        self.assertEqual(summary["failed_prs"], 1)
        # (b) The bound: two already-open reds are re-checked
        # even at the cap (cap-exempt), 3-page lists each -
        # the exempt spend past 900 stays within 8 per open
        # PR, status fetches included.
        st = self.make_store("me-bound.db")
        receiver.ingest(st, make_event(), REQUIRED, REGISTRATION,
                        now=T0)
        receiver.ingest(st, make_event(pr=2000, provider_id=88,
                                       run_id=888),
                        REQUIRED, REGISTRATION, now=T0)
        self.fill_rate_log(st, 897)
        sha2 = "e" * 40
        routes = repo_routes([pr_obj(1372), pr_obj(2000, sha2)])
        for sha, crs in ((SHA, [cr]),
                         (sha2, [dict(cr, head_sha=sha2)])):
            base = "%s/repos/%s/commits/%s/check-runs?per_page=100" \
                % (API, REPO, sha)
            routes[base] = (200, {"check_runs": crs}, None,
                            {"Link": '<%s&page=2>; rel="next"'
                             % base})
            routes[base + "&page=2"] = (
                200, {"check_runs": []}, None,
                {"Link": '<%s&page=3>; rel="next"' % base})
            routes[base + "&page=3"] = (200, {"check_runs": []},
                                        None)
            rbase = "%s/repos/%s/actions/runs?head_sha=%s" \
                "&per_page=100" % (API, REPO, sha)
            routes[rbase] = (200, {"workflow_runs": []}, None,
                             {"Link": '<%s&page=2>; rel="next"'
                              % rbase})
            routes[rbase + "&page=2"] = (
                200, {"workflow_runs": []}, None,
                {"Link": '<%s&page=3>; rel="next"' % rbase})
            routes[rbase + "&page=3"] = (200, {"workflow_runs": []},
                                         None)
            routes["%s/repos/%s/commits/%s/status"
                   % (API, REPO, sha)] = (200, {"statuses": []},
                                          None)
        client = ChargingFakeClient(routes, st)
        poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        total = st.count_requests_total()
        self.assertGreater(total, 900)
        self.assertLessEqual(total, 900 + 2 * 8)
        for sha in (SHA, sha2):
            self.assertIn(
                "%s/repos/%s/commits/%s/status" % (API, REPO, sha),
                client.fetched)

    def test_n6_noniterable_containers_degrade(self):
        # Round-6 N6 (MAJOR): M-I guarded list ITEMS, but a
        # non-iterable list CONTAINER raised TypeError outside
        # the guard and bricked the PR's whole observation:
        # (a) statuses as an int raised at the convert loop's
        # iteration itself, losing the check-run events too;
        # (b) an int page payload raised at items.extend in
        # _fetch_pages; (c) a scalar `checks` raised out of
        # required_contexts (round-5 m24 residual). Containers
        # are validated before iteration now: a non-list page
        # is a failed fetch, a non-list statuses/checks value
        # degrades that leg only.
        st = self.make_store()
        cr = check_run_payload()["check_run"]
        routes = repo_routes([pr_obj(1372)], crs=[cr],
                             statuses=123)
        client = FakeClient(routes)
        summary = poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        # The check-run leg survived the broken statuses leg:
        # the red was observed and the SHA cursor advanced.
        self.assertEqual(summary["failed_prs"], 0)
        self.assertTrue(st.has_open_incident(REPO_ID, 1372))
        self.assertEqual(st.get_cursor("pr_sha:%s:1372" % REPO_ID),
                         SHA)
        # (b) A non-list page payload is a failed fetch, not a
        # raise.
        st2 = self.make_store("n6-pages.db")
        client2 = FakeClient({
            "%s/repos/%s/pulls?state=open&per_page=100"
            % (API, REPO): (200, 12345, None)})
        ok, items, _etags = poller._fetch_pages(
            st2, client2,
            "%s/repos/%s/pulls?state=open&per_page=100"
            % (API, REPO), now=T0)
        self.assertFalse(ok)
        self.assertIsNone(items)
        # (c) A scalar `checks` in the protection payload no
        # longer raises out of required_contexts.
        st3 = self.make_store("n6-checks.db")
        prot_url = ("%s/repos/%s/branches/main/protection/"
                    "required_status_checks" % (API, REPO))
        client3 = FakeClient({prot_url: (
            200, {"contexts": ["arch-guard"], "checks": 123},
            None)})
        contexts = poller.required_contexts(
            st3, client3, {"id": REPO_ID, "full_name": REPO},
            "main", T0)
        self.assertEqual(contexts, {"arch-guard"})

    def test_mi_malformed_list_item_loses_only_itself(self):
        # Round-5 M-I (MAJOR): one malformed item in a
        # check-runs list used to raise out of the conversion
        # comprehension and brick the PR's whole observation
        # for the cycle. The bad item loses only itself now.
        st = self.make_store()
        cr = check_run_payload()["check_run"]
        routes = repo_routes([pr_obj(1372)],
                             crs=["garbage-item", cr])
        client = FakeClient(routes)
        summary = poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        self.assertEqual(summary["created"], 1)
        self.assertEqual(summary["failed_prs"], 0)

    def test_m2_truncated_list_ingested_without_cursor(self):
        # Round-5 minor: a cap-exempt list truncated at the
        # 3-page bound returned ok=True, so its items were
        # ingested AND the PR's SHA cursor advanced as if the
        # whole list had been seen. Truncated items are still
        # ingested (real observations), but the fetch counts as
        # failed for cursor purposes.
        st = self.make_store()
        receiver.ingest(st, make_event(), REQUIRED, REGISTRATION,
                        now=T0)
        cr = dict(check_run_payload()["check_run"], id=999,
                  check_suite={"id": 999})
        base = "%s/repos/%s/commits/%s/check-runs?per_page=100" \
            % (API, REPO, SHA)
        routes = repo_routes([pr_obj(1372)])
        routes[base] = (200, {"check_runs": [cr]}, None,
                        {"Link": '<%s&page=2>; rel="next"' % base})
        routes[base + "&page=2"] = (
            200, {"check_runs": []}, None,
            {"Link": '<%s&page=3>; rel="next"' % base})
        routes[base + "&page=3"] = (
            200, {"check_runs": []}, None,
            {"Link": '<%s&page=4>; rel="next"' % base})
        routes[base + "&page=4"] = (200, {"check_runs": []}, None)
        client = FakeClient(routes)
        poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        # The page-1 red (a new run) was ingested...
        self.assertEqual(st.count_incidents(), 2)
        # ...but the SHA cursor did not advance past a
        # truncated list.
        self.assertIsNone(
            st.get_cursor("pr_sha:%s:1372" % REPO_ID))

    def test_minor_fractional_timestamps_compare_as_datetimes(self):
        # Round-4 minor: the closed-walk stop rule and filter
        # compared timestamps as strings; a fractional-second
        # stamp sorts BEFORE the whole-second cursor
        # lexicographically ("." < "Z") although it is NEWER.
        cursor = store_mod.parse_ts(T0)
        frac = "2026-12-05T13:38:00.123Z"
        self.assertFalse(poller._updated_before(
            {"updated_at": frac}, cursor))
        self.assertTrue(poller._at_or_after(frac, cursor))
        self.assertTrue(poller._updated_before(
            {"updated_at": T0}, store_mod.parse_ts(ts(1))))
        self.assertFalse(poller._updated_before(
            {"updated_at": None}, cursor))
        self.assertFalse(poller._updated_before(
            {"updated_at": "garbage"}, cursor))

    def test_minor_notice_reresolves_registration(self):
        # Round-4 minor: a queued resolved/summary notice was
        # emitted to the chat pinned at insert, although stage
        # delivery re-resolves (fix M4) - after a registration
        # move the notice landed in a chat the author no longer
        # owns. _emit_one_notice re-resolves first now.
        st = self.make_store()
        mapping = {(REPO_ID, 1372): {"author": "momo",
                                     "target_chat": "old-chat"}}
        result = receiver.ingest(st, make_event(), REQUIRED,
                                 mapping, now=T0)
        self.assertEqual(result["status"], "created")
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append,
                                registration=mapping)
        eng.tick(T0)
        self.assertEqual(sent[0]["target_chat"], "old-chat")
        receiver.ingest(
            st, make_event(outcome="green", conclusion="success",
                           red_at=ts(300)), REQUIRED, mapping,
            now=ts(300))
        self.assertEqual(len(st.pending_notices()), 1)
        mapping[(REPO_ID, 1372)] = {"author": "momo",
                                    "target_chat": "new-chat"}
        sent.clear()
        eng.tick(ts(400))
        notices = [a for a in sent
                   if a["kind"] == "resolved_notice"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["target_chat"], "new-chat")

    def test_minor_failed_audit_row_once_per_firing(self):
        # Round-4 minor: a permanently failing sender added one
        # identical "<stage>_failed" audit row per tick,
        # forever. The row is now written once per firing
        # (keyed by the stage's due time, like the success row).
        import sqlite3 as sql3
        st = self.make_store()
        receiver.ingest(st, make_event(), REQUIRED, REGISTRATION,
                        now=T0)

        def dead(action):
            raise RuntimeError("sender down")

        eng = engine_mod.Engine(st, sender=dead)
        eng.tick(T0)
        eng.tick(T0)
        eng.tick(ts(10))
        conn = sql3.connect(st.path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM deliveries"
                " WHERE kind = 'send_failed'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)

    def test_minor_outbox_cursor_requires_integrity_fields(self):
        # Round-4 minor: a round-2 cursor (inode+offset only)
        # was still honored although, without size+tail, it
        # cannot detect the copytruncate regrow; a negative
        # offset was honored too. Both now replay from 0
        # (safe: ACKs first-wins, receipts idempotent).
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        outbox = self.scratch / "bridge-outbox.jsonl"
        # Round-5 setup change (ACK gate call): receipt first,
        # so the first consume's ACK is accepted.
        outbox.write_text(json.dumps({
            "type": "receipt", "incident_id": inc["id"],
            "at": ts(10)}) + "\n" + json.dumps({
            "type": "ack", "incident_id": inc["id"],
            "text": "ACK " + inc["id"], "chat_id": "momo-main",
            "sender_id": "momo", "sender_verified": True,
            "msg_ts": ts(42)}) + "\n", encoding="utf-8")
        first = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(first["acks"], 1)

        def ack_rows():
            return st.conn.execute(
                "SELECT COUNT(*) AS n FROM acks"
                " WHERE incident_id = ?",
                (inc["id"],)).fetchone()["n"]

        self.assertEqual(ack_rows(), 1)
        cursor = json.loads(st.get_cursor("bridge_outbox_cursor"))
        st.set_cursor("bridge_outbox_cursor", json.dumps(
            {"inode": cursor["inode"], "offset": cursor["offset"]}))
        replay = engine_mod.consume_bridge_outbox(st, outbox)
        # Round-5 expectation change (intake counts): the
        # replayed ACK is judged again and rejected as late -
        # visible as acks_rejected, no longer counted as an
        # applied ack. The replay itself is what this test pins.
        # Round-7 expectation change (R7-m2): a replayed ACK
        # whose incident the original ACK already closed no
        # longer counts as a rejection in the summary - the
        # obligation was met; the attempt still lands in the
        # acks table. Both replays below therefore report 0.
        # Round-8 assertion change (RT8-2): those summaries
        # are now identical to a no-read consume ({0,0,0}
        # either way), so the summaries alone can no longer
        # prove the replay happened. The replay IS observable
        # in the acks table - record_ack logs every judgement -
        # so each replay below also asserts the row count grew
        # by exactly one. The summary assertions are unchanged.
        self.assertEqual(replay["acks"], 0)
        self.assertEqual(replay["acks_rejected"], 0)
        self.assertEqual(ack_rows(), 2)
        st.set_cursor("bridge_outbox_cursor", json.dumps(
            {"inode": cursor["inode"], "offset": -5,
             "size": cursor["size"], "tail": cursor["tail"],
             "head": cursor["head"]}))
        replay2 = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(replay2["acks"], 0)
        self.assertEqual(replay2["acks_rejected"], 0)
        self.assertEqual(ack_rows(), 3)

    def test_minor_outbox_error_classification(self):
        # Round-4 minor: the transient/permanent split keyed
        # only on OperationalError - a plain DatabaseError fell
        # into the generic handler and the entry was SKIPPED
        # (lost), while InterfaceError/ProgrammingError are
        # permanent and must skip. DatabaseError now stops the
        # consume without advancing (retried next time);
        # ProgrammingError skips and advances.
        # Round-5 expectation change (fix for the coarse
        # classification minor): the round-4 form stopped the
        # consume for EVERY DatabaseError, so a non-transient
        # one (IntegrityError, malformed DB) wedged intake
        # behind one entry forever. Only OperationalError is
        # transient now; other DatabaseErrors skip like
        # ProgrammingError. The transient half below therefore
        # raises OperationalError (it raised a plain
        # DatabaseError in round 4).
        import sqlite3 as sql3
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps({
            "type": "receipt", "incident_id": inc["id"],
            "at": ts(10)}) + "\n", encoding="utf-8")
        with mock.patch.object(
                store_mod.Store, "record_delivery",
                side_effect=sql3.OperationalError("database is locked")):
            stopped = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(stopped["receipts"], 0)
        retried = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(retried["receipts"], 1)
        outbox.write_text(json.dumps({
            "type": "receipt", "incident_id": inc["id"],
            "at": ts(20)}) + "\n", encoding="utf-8")
        st.set_cursor("bridge_outbox_cursor", None)
        with mock.patch.object(
                store_mod.Store, "record_delivery",
                side_effect=sql3.ProgrammingError("closed db")):
            skipped = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(skipped["receipts"], 0)
        after = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(after["receipts"], 0)

    def test_minor_tick_survives_notice_failure(self):
        # Round-4 minor: a raise out of _emit_notices aborted
        # the whole tick (due incidents starved) and froze
        # last_undeliverable at its previous value. The step is
        # contained now, like every other tick step.
        st = self.make_store()
        receiver.ingest(st, make_event(), REQUIRED, REGISTRATION,
                        now=T0)
        sent = []
        eng = engine_mod.Engine(st, sender=sent.append)
        with mock.patch.object(engine_mod.Engine, "_emit_notices",
                               side_effect=RuntimeError("boom")):
            actions = eng.tick(T0)
        self.assertIn("send", [a["kind"] for a in actions])
        self.assertEqual(eng.last_undeliverable, 0)

    def test_minor_contexts_validated(self):
        # Round-4 minor: required_contexts accepted non-string
        # entries - in the cached list and in a fresh protection
        # payload - and persisted them, polluting every later
        # requiredness comparison. Only strings survive now,
        # on both paths.
        st = self.make_store()
        key = "required:%s:main" % REPO_ID
        st.set_cursor(key, json.dumps(
            {"contexts": [42, "arch-guard"], "at": T0}))
        protection_url = (
            "%s/repos/%s/branches/main/protection/"
            "required_status_checks" % (API, REPO))
        routes = repo_routes([pr_obj(1372)])
        routes[protection_url] = (200, {
            "contexts": ["arch-guard", 7],
            "checks": [{"context": "suite-arch-guard"},
                       {"context": 9}]}, None)
        client = FakeClient(routes)
        contexts = poller.required_contexts(
            st, client, {"id": REPO_ID, "full_name": REPO},
            "main", T0)
        self.assertEqual(contexts,
                         {"arch-guard", "suite-arch-guard"})
        persisted = json.loads(st.get_cursor(key))["contexts"]
        self.assertTrue(all(isinstance(c, str)
                            for c in persisted))
        # A bare STRING contexts value on the fresh path is not
        # a set of characters either (the N15 bug, fresh side).
        st.delete_cursor(key)
        routes[protection_url] = (200, {
            "contexts": "arch-guard", "checks": []}, None)
        contexts = poller.required_contexts(
            st, client, {"id": REPO_ID, "full_name": REPO},
            "main", T0)
        self.assertEqual(contexts, set())

    def test_minor_cap_exempt_pages_bounded(self):
        # Round-4 minor: cap-exempt (stop-mode) list fetches
        # paginated without any bound, falsifying the module
        # docstring's stop-mode bound. _fetch_pages now takes
        # max_pages; a truncated walk returns usable items but
        # NO etags (a partial list is never persisted as whole).
        # Round-5 expectation change (the truncated-list minor):
        # the truncated walk now returns ok=False WITH its
        # items - ok=True hid the truncation, so the caller
        # advanced the SHA cursor over a partial list. Items
        # and the no-etags property are unchanged.
        st = self.make_store()
        base_url = "%s/repos/%s/commits/%s/check-runs?per_page=100" \
            % (API, REPO, SHA)
        routes = {}
        url = base_url
        for page_no in range(1, 6):
            nxt = base_url + "&page=%d" % (page_no + 1)
            headers = {"Link": '<%s>; rel="next"' % nxt} \
                if page_no < 5 else {}
            routes[url] = (200, {"check_runs": [{"id": page_no}]},
                           "etag-%d" % page_no, headers)
            url = nxt
        client = FakeClient(routes)
        ok, items, etags = poller._fetch_pages(
            st, client, base_url, "check_runs", cap_exempt=True,
            max_pages=3)
        self.assertFalse(ok)
        self.assertEqual(len(items), 3)
        self.assertEqual(etags, {})
        self.assertEqual(len(client.fetched), 3)
        ok, items, etags = poller._fetch_pages(
            st, client, base_url, "check_runs", cap_exempt=True)
        self.assertTrue(ok)
        self.assertEqual(len(items), 5)

    def test_mi_corrupt_prs_cursor_degrades(self):
        # Round-2 M-I: a corrupt cached PR-list cursor used to crash
        # poll_cycle on every cycle. It now degrades: the stop-mode
        # recheck treats the cache as empty and the open-list 304
        # fallback yields no views instead of raising.
        st = self.make_store()
        st.set_cursor("prs:%s" % REPO_ID, "{not json")
        st.set_cursor("ratelimit:remaining", "100")
        client = FakeClient(repo_routes([pr_obj(1372)]))
        repos = [{"id": REPO_ID, "full_name": REPO}]
        result = poller.poll_cycle(st, client, repos, T0,
                                   REGISTRATION)
        self.assertEqual(result["budget"], "stop")
        st2 = self.make_store("mi2")
        st2.set_cursor("prs:%s" % REPO_ID, "42")
        routes = repo_routes([pr_obj(1372)])
        pulls_url = ("%s/repos/%s/pulls?state=open&per_page=100"
                     % (API, REPO))
        routes[pulls_url] = (304, None, None)
        client2 = FakeClient(routes)
        result2 = poller.poll_cycle(st2, client2, repos, T0,
                                    REGISTRATION)
        self.assertEqual(result2["requests"], 3)

    def test_s2b1_prs_cursor_non_dict_items(self):
        # Round-3 S2-B1 (BLOCKING): a prs: cursor holding non-dict
        # items ([1, 2]) passed the M-I list check, reached
        # _process_pr, raised on pr["number"] - and the per-PR
        # guard's own log line raised again on pr.get("number"),
        # so every cycle died identically and intake + tick never
        # ran. Malformed items are now dropped at the cursor read;
        # the surviving views still reconcile.
        st = self.make_store()
        st.set_cursor("prs:%s" % REPO_ID, json.dumps([1, 2]))
        st.set_cursor("ratelimit:remaining", "100")
        st.set_cursor("ratelimit:remaining_at", T0)
        client = FakeClient(repo_routes([pr_obj(1372)]))
        repos = [{"id": REPO_ID, "full_name": REPO}]
        summary = poller.poll_cycle(st, client, repos, T0,
                                    REGISTRATION)
        self.assertEqual(summary["budget"], "stop")
        # Mixed cursor on the 304 fallback path: the bad items are
        # dropped, the one valid view is still reconciled.
        st2 = self.make_store("s2b1b")
        view = {"number": 1372, "sha": SHA, "base": "main",
                "updated_at": T0}
        st2.set_cursor("prs:%s" % REPO_ID, json.dumps([1, view, "x"]))
        pulls_url = ("%s/repos/%s/pulls?state=open&per_page=100"
                     % (API, REPO))
        st2.set_cursor("etag:" + pulls_url, "P1")
        failure = {"id": 501, "context": "arch-guard",
                   "state": "failure", "updated_at": T0,
                   "target_url": "https://example.com/1"}
        routes = repo_routes([pr_obj(1372)], statuses=[failure],
                             pulls_etag="P1")
        client2 = FakeClient(routes)
        summary2 = poller.poll_cycle(st2, client2, repos, T0,
                                     REGISTRATION)
        self.assertEqual(summary2["created"], 1)
        self.assertEqual(summary2["failed_prs"], 0)

    def test_m8_cached_views_full_shape_validated(self):
        # Round-4 M8: _cached_views validated only `number`, so
        # a cached view with a missing/non-string sha or base
        # passed, _process_pr raised every cycle, the SHA
        # cursor never advanced, and the PR stayed dark while
        # pulls kept 304ing (stop mode feeds this path exactly
        # such cached views). The full shape _pr_view produces
        # is now required; malformed entries drop, good ones
        # survive.
        st = self.make_store()
        good = {"number": 1372, "sha": SHA, "base": "main",
                "updated_at": T0}
        st.set_cursor("prs:%s" % REPO_ID, json.dumps([
            good,
            {"number": 2001, "base": "main"},          # no sha
            {"number": 2002, "sha": 42, "base": "main"},
            {"number": 2003, "sha": SHA},              # no base
            {"number": 2004, "sha": SHA, "base": 7},
        ]))
        views = poller._cached_views(st, REPO_ID)
        self.assertEqual(views, [good])

    def test_minor_list_level_exception_contained(self):
        # Round-3 minor (fix item 1 residual): a pulls entry
        # missing head/base used to KeyError out of the views
        # comprehension, abort the cycle and leave last_poll
        # unset, so every later cycle failed identically. The bad
        # entry now loses only itself.
        st = self.make_store()
        routes = repo_routes([pr_obj(2002)])
        pulls_url = ("%s/repos/%s/pulls?state=open&per_page=100"
                     % (API, REPO))
        routes[pulls_url] = (200, [{"number": 1372}, pr_obj(2002)],
                             None)
        client = FakeClient(routes)
        summary = poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        self.assertEqual(st.get_cursor("pr_sha:%s:2002" % REPO_ID),
                         SHA)
        self.assertIsNone(st.get_cursor("pr_sha:%s:1372" % REPO_ID))
        # EXPECTATION CHANGED in round 4 (named): this assertion
        # used to pin last_poll == T0 (the cycle completed). The
        # FakeClient has no closed-walk route, so the walk fails
        # (404) - and under fix M2 a failed walk must NOT advance
        # last_poll, or a red closing in that window is lost. The
        # containment property under test here is unchanged.
        self.assertIsNone(st.get_cursor("last_poll:%s" % REPO_ID))
        self.assertEqual(summary["failed_prs"], 0)

    def test_m2_multipage_list_skips_first_page_etag(self):
        # Round-2 residual (Seat 2 m2): a page-1 304 used to hide
        # changes on pages 2+ of a multi-page list. After a fetch
        # that spanned 2 pages, the next fetch sends no first-page
        # ETag and re-reads in full; a single-page list keeps its
        # conditional request.
        class CondClient:
            def __init__(self, paged):
                self.paged = paged
                self.etags_seen = []

            def get(self, url, etag=None):
                self.etags_seen.append(etag)
                if url.endswith("page=2"):
                    return 200, [{"n": 2}], None, {}
                if etag is not None:
                    return 304, None, None, {}
                headers = {}
                if self.paged:
                    headers = {"Link": '<%s>; rel="next"'
                               % (url + "&page=2")}
                return 200, [{"n": 1}], "E1", headers

        st = self.make_store()
        url = "%s/repos/%s/pulls?state=open&per_page=100" % (API, REPO)
        client = CondClient(paged=True)
        ok, items, etags = poller._fetch_pages(st, client, url)
        self.assertTrue(ok)
        self.assertEqual(len(items), 2)
        poller._persist_etags(st, etags)
        client.etags_seen.clear()
        ok, items, _ = poller._fetch_pages(st, client, url)
        self.assertTrue(ok)
        self.assertEqual(len(items), 2)
        self.assertIsNone(client.etags_seen[0])
        st2 = self.make_store("m2b")
        client2 = CondClient(paged=False)
        ok, items, etags = poller._fetch_pages(st2, client2, url)
        self.assertEqual(len(items), 1)
        poller._persist_etags(st2, etags)
        ok, items, _ = poller._fetch_pages(st2, client2, url)
        self.assertTrue(ok)
        self.assertIsNone(items)

    def test_m19_slow_cycle_opens_investigation(self):
        # Fix M19: a cycle that cannot finish in 10 minutes opens an
        # investigation with the missing hour range.
        st = self.make_store()
        client = FakeClient(repo_routes([pr_obj(1372)]))
        summary = poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION, clock=lambda: ts(700))
        self.assertTrue(summary["investigation"])
        investigations = st.list_investigations()
        self.assertEqual(len(investigations), 1)
        self.assertEqual(investigations[0]["range_start"], T0)
        self.assertEqual(investigations[0]["range_end"], ts(700))

    def test_md_m19_fires_with_real_clock(self):
        # Round-2 M-D: poller.main never passes a clock, and the old
        # code then measured an elapsed of exactly 0, so the M19
        # slow-cycle investigation was dead in production. With the
        # threshold forced to 0 and no clock injected, a real cycle
        # must open the investigation.
        st = self.make_store()
        client = FakeClient(repo_routes([pr_obj(1372)]))
        with mock.patch.object(poller, "MAX_CYCLE_SECONDS", 0):
            summary = poller.poll_cycle(
                st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
                REGISTRATION)
        self.assertTrue(summary["investigation"])
        self.assertEqual(len(st.list_investigations()), 1)

    def test_m7_bridge_outbox_intake(self):
        # Fix M7/B3 driver intake: ACK and receipt entries from the
        # bridge outbox are applied once, durably.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(
            json.dumps({"type": "receipt", "incident_id": inc["id"],
                        "at": ts(10)}) + "\n" +
            json.dumps({"type": "ack", "incident_id": inc["id"],
                        "text": "ACK " + inc["id"],
                        "chat_id": "momo-main", "sender_id": "momo",
                        "sender_verified": True, "msg_ts": ts(42)}) + "\n",
            encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        # Round-5 expectation change: the intake summary now
        # always carries acks_rejected (rejected ACKs are no
        # longer counted as applied).
        self.assertEqual(result, {"acks": 1, "receipts": 1,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        after = st.get_incident(inc["id"])
        self.assertEqual(after["status"], "acked")
        self.assertTrue(st.delivery_exists(inc["id"], "receipt"))
        again = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(again, {"acks": 0, "receipts": 0,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})

    def test_rb3_outbox_poison_and_rotation(self):
        # Round-2 RB3: one malformed bridge-outbox line used to
        # brick the poller forever (the cursor advanced only after a
        # fully successful consume). Now bad entries are skipped,
        # the cursor advances past them, the string "false" is not
        # a verified sender (N14), and a replaced file restarts
        # cleanly (N3). (Round-5: a torn final line that already
        # parses as a complete object is consumed immediately -
        # see the assertions below.)
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        outbox = self.scratch / "bridge-outbox.jsonl"
        good_ack = {"type": "ack", "incident_id": inc["id"],
                    "text": "ACK " + inc["id"], "chat_id": "momo-main",
                    "sender_id": "momo", "sender_verified": True,
                    "msg_ts": ts(42)}
        lines = [
            "[1,2]",  # valid JSON, not an object
            json.dumps({"type": "ack", "incident_id": inc["id"],
                        "text": 123}),  # non-string text
            json.dumps(dict(good_ack, sender_verified="false")),
            json.dumps({"type": "receipt", "incident_id": inc["id"],
                        "at": ts(10)}),
        ]
        outbox.write_text("\n".join(lines) + "\n" +
                          json.dumps(good_ack),  # torn: no newline
                          encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        # Round-5 expectation changes: (a) the "false"-verified
        # ACK is counted as acks_rejected, not as an applied ack
        # (intake counts); (b) the torn final line already
        # parses as a complete JSON object, so it is consumed
        # NOW instead of waiting for the next line (the
        # stranded-final-ACK minor) - the incident is acked by
        # the first consume already.
        self.assertEqual(result, {"acks": 1, "receipts": 1,
                                  "acks_rejected": 1,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        self.assertEqual(st.get_incident(inc["id"])["status"], "acked")
        with open(outbox, "a", encoding="utf-8") as handle:
            handle.write("\n")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result, {"acks": 0, "receipts": 0,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        self.assertEqual(st.get_incident(inc["id"])["status"], "acked")
        # Rotation: a replaced file (new inode) restarts from 0.
        rotated = self.scratch / "bridge-outbox.new"
        rotated.write_text(json.dumps(
            {"type": "receipt", "incident_id": inc["id"],
             "at": ts(20)}) + "\n", encoding="utf-8")
        rotated.replace(outbox)
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result, {"acks": 0, "receipts": 1,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})

    def test_m10_outbox_truncate_regrow_same_inode(self):
        # Round-3 M10: copytruncate rotation keeps the inode,
        # truncates in place and regrows PAST the old offset. The
        # round-2 cursor (inode + offset) resumed mid-line in the
        # new file, the fragment failed JSON parsing, and the ACK
        # in the new head was skipped forever. The cursor now
        # carries the size and a hash of the consumed prefix's
        # tail; a rewritten prefix restarts the consume at 0.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        outbox = self.scratch / "bridge-outbox.jsonl"
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": inc["id"],
             "at": ts(10)}) + "\n", encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result, {"acks": 0, "receipts": 1,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        inode_before = outbox.stat().st_ino
        ack = {"type": "ack", "incident_id": inc["id"],
               "text": "ACK " + inc["id"], "chat_id": "momo-main",
               "sender_id": "momo", "sender_verified": True,
               "msg_ts": ts(42), "pad": "x" * 600}
        with open(outbox, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(ack) + "\n")
        self.assertEqual(outbox.stat().st_ino, inode_before)
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result, {"acks": 1, "receipts": 0,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        self.assertEqual(st.get_incident(inc["id"])["status"],
                         "acked")

    def test_minor_outbox_transient_failure_retried(self):
        # Round-3 minor: the blanket per-entry skip advanced the
        # cursor past a valid ACK when the failure was TRANSIENT
        # (DB briefly locked past busy_timeout) - the ACK was lost
        # forever. A sqlite OperationalError now stops the consume
        # without advancing; the next consume retries the entry.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        outbox = self.scratch / "bridge-outbox.jsonl"
        # Round-5 setup change (ACK gate call): the bridge
        # receipt precedes the ACK in the outbox, as in
        # production; the flaky failure hits the ACK entry only.
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": inc["id"],
             "at": ts(10)}) + "\n" + json.dumps(
            {"type": "ack", "incident_id": inc["id"],
             "text": "ACK " + inc["id"], "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)}) + "\n", encoding="utf-8")
        real_ack = st.record_ack
        calls = {"n": 0}

        def flaky_ack(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_ack(*args, **kwargs)

        st.record_ack = flaky_ack
        try:
            first = engine_mod.consume_bridge_outbox(st, outbox)
        finally:
            st.record_ack = real_ack
        self.assertEqual(first, {"acks": 0, "receipts": 1,
                                 "acks_rejected": 0,
                                 "provisional_transitioned": 0,
                                 "resolved_from_unresolved": 0,
                                 "unresolved_total": 0})
        self.assertEqual(st.get_incident(inc["id"])["status"],
                         "open")
        second = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(second, {"acks": 1, "receipts": 0,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        self.assertEqual(st.get_incident(inc["id"])["status"],
                         "acked")

    def test_minor_legacy_outbox_cursor_replayed(self):
        # Round-3 minor: a legacy line-count cursor (pre-round-2)
        # combined with a rotated file skipped fresh lines - the
        # count pointed into a different file. The legacy cursor
        # is now ignored and the file replayed from 0; replay is
        # safe because ACKs are first-wins.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        st.set_cursor("bridge_outbox_lines", "1")
        outbox = self.scratch / "bridge-outbox.jsonl"
        # Round-5 setup change (ACK gate call): receipt first.
        outbox.write_text(json.dumps(
            {"type": "receipt", "incident_id": inc["id"],
             "at": ts(10)}) + "\n" + json.dumps(
            {"type": "ack", "incident_id": inc["id"],
             "text": "ACK " + inc["id"], "chat_id": "momo-main",
             "sender_id": "momo", "sender_verified": True,
             "msg_ts": ts(42)}) + "\n", encoding="utf-8")
        result = engine_mod.consume_bridge_outbox(st, outbox)
        self.assertEqual(result, {"acks": 1, "receipts": 1,
                                  "acks_rejected": 0,
                                  "provisional_transitioned": 0,
                                  "resolved_from_unresolved": 0,
                                  "unresolved_total": 0})
        self.assertEqual(st.get_incident(inc["id"])["status"],
                         "acked")

    def test_m10_checks_array_and_gate_list(self):
        # Fix M10: requiredness reads the protection `checks` array
        # as well as `contexts`, and the local gate list alone is a
        # valid requiredness source when protection is unavailable.
        st = self.make_store()
        routes = repo_routes([pr_obj(1372)])
        protection_url = "%s/repos/%s/branches/main/protection/" \
            "required_status_checks" % (API, REPO)
        routes[protection_url] = (200, {
            "contexts": [],
            "checks": [{"context": "arch-guard", "app_id": 123}]}, None)
        cr = check_run_payload()["check_run"]
        routes["%s/repos/%s/commits/%s/check-runs?per_page=100"
               % (API, REPO, SHA)] = (200, {"check_runs": [cr]}, None)
        client = FakeClient(routes)
        summary = poller.poll_cycle(
            st, client, [{"id": REPO_ID, "full_name": REPO}], T0,
            REGISTRATION)
        self.assertEqual(summary["created"], 1)
        # Gate list only: protection now 404s on a fresh store.
        st2 = self.make_store("gate.db")
        routes[protection_url] = (404, None, None)
        client2 = FakeClient(routes)
        with mock.patch.dict(os.environ,
                             {"GATE_SIGNAL_REQUIRED_CHECKS": "arch-guard"}):
            summary2 = poller.poll_cycle(
                st2, client2, [{"id": REPO_ID, "full_name": REPO}], T0,
                REGISTRATION)
        self.assertEqual(summary2["created"], 1)

    def test_m18_required_contexts_ttl_and_corrupt_cache(self):
        # Fix M18: the protection cache is revalidated after its
        # TTL; a corrupt entry is ignored, not a crash.
        st = self.make_store()
        routes = repo_routes([pr_obj(1372)])
        client = FakeClient(routes)
        repo = {"id": REPO_ID, "full_name": REPO}
        protection_url = "%s/repos/%s/branches/main/protection/" \
            "required_status_checks" % (API, REPO)
        first = poller.required_contexts(st, client, repo, "main", T0)
        self.assertEqual(first, {"arch-guard"})
        calls = client.fetched.count(protection_url)
        again = poller.required_contexts(st, client, repo, "main",
                                         ts(100))
        self.assertEqual(again, {"arch-guard"})
        self.assertEqual(client.fetched.count(protection_url), calls)
        later = poller.required_contexts(st, client, repo, "main",
                                         ts(400))
        self.assertEqual(later, {"arch-guard"})
        self.assertEqual(client.fetched.count(protection_url), calls + 1)
        st.set_cursor("required:%s:main" % REPO_ID, "not json {")
        recovered = poller.required_contexts(st, client, repo, "main",
                                             ts(500))
        self.assertEqual(recovered, {"arch-guard"})

    def test_minor_green_closes_when_requiredness_undetermined(self):
        # Minor fix: a green closes its incident even when
        # requiredness can no longer be determined at green time.
        st = self.make_store()
        red = receiver.ingest(st, make_event(), REQUIRED, REGISTRATION,
                              now=T0)
        self.assertEqual(red["status"], "created")
        green = receiver.ingest(
            st, make_event(outcome="green", red_at=ts(300)), None,
            REGISTRATION, now=ts(300))
        self.assertEqual(green["status"], "green")
        self.assertEqual(green["matched"], 1)
        self.assertEqual(st.get_incident(red["incident"]["id"])["status"],
                         "self_resolved")

    def test_minor_slug_and_event_validation(self):
        # Minor batch: slug truncation never leaves a trailing '-';
        # empty check names and bad integer shapes are malformed.
        slug = store_mod.check_slug("x" * 47 + " y")
        self.assertFalse(slug.endswith("-"))
        self.assertEqual(len(slug), 47)
        st = self.make_store()
        for override in ({"check_name": ""}, {"check_name": "  "},
                         {"pr": 1372.9}, {"pr": 2 ** 70}, {"pr": -1},
                         {"pr": True}):
            with self.subTest(override=override):
                result = receiver.ingest(st, make_event(**override),
                                         REQUIRED, REGISTRATION, now=T0)
                self.assertEqual(result["status"], "malformed")
        self.assertEqual(st.count_incidents(), 0)

    def test_minor_green_predating_red_closes_nothing(self):
        # Minor fix: a green earlier than its red is not a resolution.
        st = self.make_store()
        red = receiver.ingest(st, make_event(), REQUIRED, REGISTRATION,
                              now=T0)
        self.assertEqual(red["status"], "created")
        green = receiver.ingest(
            st, make_event(outcome="green", red_at=ts(-60)), REQUIRED,
            REGISTRATION, now=ts(-60))
        self.assertEqual(green["matched"], 0)
        self.assertEqual(st.get_incident(red["incident"]["id"])["status"],
                         "open")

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

    def test_ma_supersede_race_single_open(self):
        # Round-2 M-A: two lanes inserting attempts 2 and 3 of one
        # run at the same moment used to both see an empty lineage
        # and both land `open`. Under BEGIN IMMEDIATE they
        # serialize: exactly one stays open, the other is
        # superseded (or born superseded). Repeated rounds.
        for round_no in range(5):
            st = self.make_store("race%d.db" % round_no)
            db_path = st.path
            barrier = threading.Barrier(2)
            errors = []

            def worker(event):
                other = Store(db_path)
                try:
                    barrier.wait(timeout=15)
                    receiver.ingest(other, event, REQUIRED,
                                    REGISTRATION, now=T0)
                except Exception as exc:  # collected, asserted below
                    errors.append(exc)
                finally:
                    other.close()

            threads = [
                threading.Thread(target=worker, args=(make_event(
                    attempt=2, provider_id=44, red_at=ts(60)),)),
                threading.Thread(target=worker, args=(make_event(
                    attempt=3, provider_id=45, red_at=ts(120)),)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
            self.assertEqual(errors, [])
            cur = st.conn.execute(
                "SELECT status FROM incidents ORDER BY attempt")
            self.assertEqual([r["status"] for r in cur.fetchall()],
                             ["superseded", "open"])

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

    def test_rb4_status_green_matches_provider(self):
        # Round-2 RB4: a status green used to close EVERY provider's
        # incident for the same context+SHA (run_id and attempt are
        # always 0 for status, and mark_green never matched
        # provider_id). Now it closes only its own provider's.
        st = self.make_store()
        red_a = receiver.ingest(st, make_event(
            source="status", provider_id=111, run_id=0, attempt=0,
            app_id=None), REQUIRED, REGISTRATION, now=T0)
        red_b = receiver.ingest(st, make_event(
            source="status", provider_id=222, run_id=0, attempt=0,
            app_id=None, red_at=ts(60)), REQUIRED, REGISTRATION,
            now=ts(60))
        self.assertEqual(red_a["status"], "created")
        self.assertEqual(red_b["status"], "created")
        green = receiver.ingest(st, make_event(
            source="status", provider_id=111, run_id=0, attempt=0,
            app_id=None, outcome="green", red_at=ts(300)),
            REQUIRED, REGISTRATION, now=ts(300))
        self.assertEqual(green["matched"], 1)
        self.assertEqual(st.get_incident(red_a["incident"]["id"])["status"],
                         "self_resolved")
        self.assertEqual(st.get_incident(red_b["incident"]["id"])["status"],
                         "open")

    def test_mk_concurrent_green_single_notice(self):
        # Round-2 M-K: two concurrent greens of the same incident
        # (separate connections, barrier-aligned) flip it exactly
        # once and queue exactly one notice row.
        st = self.make_store()
        red = receiver.ingest(st, make_event(), REQUIRED, REGISTRATION,
                              now=T0)
        iid = red["incident"]["id"]
        db_path = st.path
        barrier = threading.Barrier(2)
        closed_counts = []

        def green():
            other = Store(db_path)
            try:
                barrier.wait(timeout=10)
                closed = other.mark_green(
                    repo_id=REPO_ID, pr=1372, sha=SHA,
                    check_name="arch-guard", green_at=ts(300),
                    source="suite", run_id=555, attempt=1, app_id=None,
                    provider_id=42)
                closed_counts.append(len(closed))
            finally:
                other.close()

        threads = [threading.Thread(target=green) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(sum(closed_counts), 1)
        self.assertEqual(len(st.pending_notices()), 1)
        self.assertEqual(st.get_incident(iid)["status"], "self_resolved")

    def test_mj_webhook_uses_poller_persisted_requiredness(self):
        # Round-2 M-J: the webhook lane used to depend solely on
        # GATE_SIGNAL_REQUIRED_CHECKS; with the env list unset it
        # created zero incidents even where the poller had already
        # persisted the repo's required contexts. The persisted set
        # now resolves requiredness per event.
        st = self.make_store()
        st.set_cursor("required:%s:main" % REPO_ID, json.dumps(
            {"contexts": ["arch-guard"], "at": T0}))
        result = receiver.handle_event(
            st, "check_run", check_run_payload(), None, REGISTRATION,
            required_resolver=receiver.persisted_required_checks)
        self.assertEqual(result["status"], "created")
        st2 = self.make_store("mj2")
        st2.set_cursor("required:%s:main" % REPO_ID, json.dumps(
            {"contexts": ["arch-guard"], "at": T0}))
        result2 = receiver.handle_event(st2, "check_run",
                                        check_run_payload(), None,
                                        REGISTRATION)
        self.assertEqual(result2["status"], "not-required")

    def test_malformed_and_not_required(self):
        st = self.make_store()
        no_pr = check_run_payload(pull_requests=[])
        # Fix N6 (round 2): a zero-PR delivery is ignored (200),
        # no longer reported malformed.
        self.assertEqual(ingest_payload(st, no_pr)["status"], "ignored")
        events, _ = receiver.payload_to_events("check_run",
                                               check_run_payload())
        result = receiver.ingest(st, events[0], {"other-check"},
                                 REGISTRATION, now=T0)
        self.assertEqual(result["status"], "not-required")
        result = receiver.ingest(st, events[0], None, REGISTRATION, now=T0)
        self.assertEqual(result["status"], "not-required")
        self.assertEqual(st.count_incidents(), 0)

    def test_n9_legacy_timestamps_repaired_on_open(self):
        # Round-2 N9: a pre-B9 row with unparseable timestamps used
        # to crash every later parse. Opening the store repairs it:
        # detected_at falls back to red_at, an unparseable sent_at
        # becomes None, and the open incident's due time is
        # recomputed from detected_at + the stage offset (send: 0).
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        st.conn.execute(
            "UPDATE incidents SET detected_at = 'garbage',"
            " sent_at = 'junk', next_action_due = 'whenever'"
            " WHERE id = ?", (iid,))
        st.conn.commit()
        st.close()
        st2 = Store(st.path)
        self.stores.append(st2)
        inc = st2.get_incident(iid)
        self.assertEqual(inc["detected_at"], T0)
        self.assertIsNone(inc["sent_at"])
        self.assertEqual(inc["next_action_due"], T0)

    def test_minor_repair_anchors_remind_and_backup(self):
        # Round-4 minor: the legacy repair recomputed EVERY
        # stage's unparseable due as detected_at + offset - but
        # the remind offset runs from owner_ack_at and backup
        # repeats from its last firing, so a repaired remind
        # could fire before its ACK existed and a repaired
        # backup landed in the distant past. Remind now anchors
        # to the (normalized) owner_ack_at + 600; backup to one
        # interval after the repair itself.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        st.conn.execute(
            "UPDATE incidents SET status = 'acked',"
            " stage = 'remind', owner_ack_at = ?,"
            " next_action_due = 'whenever' WHERE id = ?",
            (ts(1000), iid))
        st.conn.commit()
        st.close()
        st2 = Store(st.path)
        self.stores.append(st2)
        inc = st2.get_incident(iid)
        self.assertEqual(inc["next_action_due"], ts(1600))
        st2.conn.execute(
            "UPDATE incidents SET status = 'open',"
            " stage = 'backup', next_action_due = 'whenever'"
            " WHERE id = ?", (iid,))
        st2.conn.commit()
        st2.close()
        before = store_mod.parse_ts(store_mod.now_ts())
        st3 = Store(st.path)
        self.stores.append(st3)
        due = store_mod.parse_ts(
            st3.get_incident(iid)["next_action_due"])
        self.assertGreaterEqual((due - before).total_seconds(), 250)
        self.assertLessEqual((due - before).total_seconds(), 360)

    def test_n5_repeated_opens_do_not_move_live_backup_due(self):
        # Round-6 N5 (MAJOR): the m6/m14 legacy repair reset a
        # parseable past backup due to repair-time + 300 on
        # EVERY Store() open whose probe saw it - and a past
        # backup due is the normal state of a live incident
        # awaiting a tick. The receiver opens a Store per
        # webhook request, so webhook traffic postponed the
        # last-resort backup page indefinitely (redteam repro
        # R1). The repair now touches a backup due only on the
        # legacy anchor (red_at + 300 with red_at !=
        # detected_at); a live due survives repeated opens.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        path = st.path
        # Live overdue backup: red_at == detected_at (T0), the
        # first backup due is detected_at + 300 - already past.
        st.update_incident(iid, stage="backup",
                           next_action_due=ts(300))
        st.close()
        for _ in range(3):
            st2 = Store(path)
            self.stores.append(st2)
            self.assertEqual(
                st2.get_incident(iid)["next_action_due"], ts(300))
            st2.close()
        # A genuinely legacy backup row (anchored to red_at,
        # red_at != detected_at) is still repaired on open.
        st3 = Store(path)
        self.stores.append(st3)
        st3.conn.execute(
            "UPDATE incidents SET red_at = ?, detected_at = ?,"
            " next_action_due = ? WHERE id = ?",
            (T0, ts(600), ts(300), iid))
        st3.conn.commit()
        st3.close()
        before = store_mod.parse_ts(store_mod.now_ts())
        st4 = Store(path)
        self.stores.append(st4)
        due = store_mod.parse_ts(
            st4.get_incident(iid)["next_action_due"])
        self.assertGreaterEqual((due - before).total_seconds(),
                                250)
        self.assertLessEqual((due - before).total_seconds(), 360)

    def test_n3_canonical_shaped_invalid_date_repaired(self):
        # Round-6 n3 (MINOR): the legacy-repair probe keyed on
        # timestamp SHAPE only, so a canonical-shaped invalid
        # date (2026-13-45T99:99:99Z) passed every probe and
        # was never repaired. The probe now range-checks the
        # canonical fields; the repair normalizes the value
        # (sent_at becomes None) instead of leaving a stuck
        # obligation.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        path = st.path
        st.conn.execute(
            "UPDATE incidents SET sent_at ="
            " '2026-13-45T99:99:99Z' WHERE id = ?", (iid,))
        st.conn.commit()
        st.close()
        st2 = Store(path)
        self.stores.append(st2)
        self.assertIsNone(st2.get_incident(iid)["sent_at"])

    def test_r7m1_calendar_invalid_dates_repaired(self):
        # Round-7 R7-m1 (MINOR; the n3/m14/round-4-item-13
        # sliver): probe (a) range-checked the canonical fields
        # but not CALENDAR validity - Feb 30, Apr 31, Feb 29 in
        # a non-leap year and second=60 all passed (day <= 31,
        # second <= 60) although none of them parses, so the
        # rows were never repaired. The probe now checks
        # day-per-month with the leap-year rule, and the second
        # bound is 59.
        for index, bad in enumerate((
                "2026-02-30T00:00:00Z", "2026-04-31T00:00:00Z",
                "2025-02-29T00:00:00Z", "2026-01-01T00:00:60Z")):
            with self.subTest(bad=bad):
                st = self.make_store("cal%d.db" % index)
                result = ingest_payload(st, check_run_payload())
                iid = result["incident"]["id"]
                path = st.path
                st.conn.execute(
                    "UPDATE incidents SET sent_at = ?"
                    " WHERE id = ?", (bad, iid))
                st.conn.commit()
                st.close()
                st2 = Store(path)
                self.stores.append(st2)
                self.assertIsNone(
                    st2.get_incident(iid)["sent_at"])
        # A leap-valid Feb 29 is a real timestamp: it survives
        # the reopen in normalized form, unchanged.
        st = self.make_store("cal-leap.db")
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        path = st.path
        st.conn.execute(
            "UPDATE incidents SET sent_at ="
            " '2024-02-29T00:00:00Z' WHERE id = ?", (iid,))
        st.conn.commit()
        st.close()
        st2 = Store(path)
        self.stores.append(st2)
        self.assertEqual(st2.get_incident(iid)["sent_at"],
                         "2024-02-29T00:00:00Z")
        # And a Feb-30 stamp in green_at - a field with no
        # self-healing path - is cleared by the repair too.
        st = self.make_store("cal-green.db")
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        path = st.path
        st.conn.execute(
            "UPDATE incidents SET green_at ="
            " '2026-02-30T00:00:00Z' WHERE id = ?", (iid,))
        st.conn.commit()
        st.close()
        st2 = Store(path)
        self.stores.append(st2)
        self.assertIsNone(st2.get_incident(iid)["green_at"])

    def test_m36_undeliverable_notice_not_pruned(self):
        # Round-6 m36 (MINOR, round-5 PARTIAL): prune_history
        # exempted un-emitted notices only when detail IS
        # NULL; a notice marked 'undeliverable' was never
        # sent, is still returned by pending_notices, yet
        # could be pruned after 30 days while still owed. The
        # exemption covers the 'undeliverable' marker too.
        st = self.make_store()
        result = ingest_payload(st, check_run_payload())
        iid = result["incident"]["id"]
        green = check_run_payload(id=90000000009,
                                  conclusion="success",
                                  completed_at=ts(300))
        outcome = ingest_payload(st, green, now=ts(300))
        self.assertEqual(outcome["status"], "green")
        self.assertEqual(st.get_incident(iid)["status"],
                         "self_resolved")
        rows = st.pending_notices()
        self.assertEqual(len(rows), 1)
        st.mark_notice_emitted(rows[0]["id"], "undeliverable")
        # Age the notice row well past the prune horizon.
        st.conn.execute(
            "UPDATE deliveries SET at = ? WHERE id = ?",
            ("2026-01-01T00:00:00Z", rows[0]["id"]))
        st.conn.commit()
        st.prune_history(ts(4000))
        remaining = st.pending_notices()
        self.assertEqual([r["id"] for r in remaining],
                         [rows[0]["id"]])

    def test_minor_prune_orphans_and_investigations(self):
        # Round-4 minors: prune_history kept ack/delivery rows
        # whose incident_id names NO incident (the IN-subquery
        # form), and never pruned investigations at all. Both
        # are bounded now.
        st = self.make_store()
        st.conn.execute(
            "INSERT INTO acks (incident_id, at, result)"
            " VALUES ('gs-no-such-incident', ?, 'rejected')", (T0,))
        st.conn.commit()
        st.add_investigation(REPO_ID, T0, T0, T0, "old investigation")
        st.add_investigation(REPO_ID, ts(999999), ts(999999),
                             ts(999999), "fresh investigation")
        deleted = st.prune_history(ts(4000))
        self.assertGreaterEqual(deleted, 2)
        remaining = st.conn.execute(
            "SELECT COUNT(*) FROM acks").fetchone()[0]
        self.assertEqual(remaining, 0)
        investigations = st.list_investigations()
        self.assertEqual(len(investigations), 1)
        self.assertEqual(investigations[0]["reason"],
                         "fresh investigation")

    def test_minor_concurrent_first_open(self):
        # Round-4 minor: Store.__init__ ran the schema and
        # migration statements outside the journal-mode retry,
        # so concurrent first-openers of a fresh DB could crash
        # with "database is locked". All openers now land.
        import threading
        path = str(self.scratch / "fresh.db")
        errors = []

        def open_one():
            try:
                Store(path).close()
            except Exception as exc:  # collected, asserted below
                errors.append(exc)

        threads = [threading.Thread(target=open_one)
                   for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])

    def test_n5_takeover_requires_by_and_open_state(self):
        # Round-2 N5: record_takeover without an actor raises, and
        # on a closed incident it is a no-op.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        with self.assertRaises(ValueError):
            st.record_takeover(inc["id"], T0)
        taken = st.record_takeover(inc["id"], ts(200), by="muse")
        self.assertEqual(taken["status"], "taken_over")
        self.assertIsNone(st.record_takeover(inc["id"], ts(300),
                                             by="muse"))

    def test_n7_string_ids_are_malformed(self):
        # Round-2 N7: string-typed id fields used to be coerced by
        # int(); they are malformed now.
        events, error = receiver.payload_to_events(
            "check_run", check_run_payload())
        event = dict(events[0], run_id="90000000002")
        self.assertIn("non-integer", receiver.validate_event(event))

    def test_n12_prune_history_bounds_growth(self):
        # Round-2 N12: prune_history removes old acks/deliveries of
        # closed incidents and old rate_log rows, and keeps rows of
        # still-open incidents.
        st = self.make_store()
        inc, _ = self.make_sent_incident(st)
        st.record_delivery(inc["id"], "send", T0, detail="due:x")
        st.log_request(at=T0)
        deleted = st.prune_history(ts(40 * 24 * 3600))
        self.assertEqual(deleted, 1)  # only the rate_log row
        self.assertTrue(st.delivery_exists(inc["id"], "send"))
        receiver.ingest(st, {"repo_id": REPO_ID, "pr": 1372,
                             "sha": SHA, "source": "check_run",
                             "check_name": "arch-guard",
                             "provider_id": 90000000001,
                             "run_id": 90000000002, "attempt": 0,
                             "outcome": "green", "red_at": ts(50)},
                        REQUIRED, REGISTRATION, now=ts(50))
        deleted = st.prune_history(ts(40 * 24 * 3600))
        self.assertGreaterEqual(deleted, 1)
        self.assertFalse(st.delivery_exists(inc["id"], "send"))

    def test_n13_url_line_fallback_and_n15_contexts_shape(self):
        # Round-2 N13: the chat message never has a blank URL line.
        # Round-2 N15: a string "contexts" cache entry is corrupt,
        # not a set of characters.
        inc = {"id": "gs-x", "repo": REPO, "pr_number": 1372,
               "check_name": "arch-guard", "head_sha": SHA,
               "url": None}
        lines = engine_mod.chat_message(inc).split("\n")
        self.assertEqual(lines[2],
                         "https://github.com/%s/pull/1372" % REPO)
        st = self.make_store()
        st.set_cursor("required:%s:main" % REPO_ID, json.dumps(
            {"contexts": "arch-guard", "at": T0}))
        client = FakeClient(repo_routes([pr_obj(1372)]))
        repo = {"id": REPO_ID, "full_name": REPO}
        contexts = poller.required_contexts(st, client, repo, "main",
                                            ts(4000))
        self.assertEqual(contexts, {"arch-guard"})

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
        # Round-5 setup change (ACK gate call): receipt on file.
        st.record_delivery(iid, "receipt", T0)
        accepted, reason = st.record_ack(
            iid, text="ACK " + iid, chat_id="momo-main", sender_id="momo",
            sender_verified=True, msg_ts=ts(42),
            replied_to_id="msg-1")
        self.assertTrue(accepted, reason)
        inc = st.get_incident(iid)
        self.assertEqual(inc["owner_ack_at"], ts(42))
        self.assertEqual(st.ack_latency_seconds(iid), 42.0)


class FakeClient:
    """Routes map URL -> (status, data, etag[, headers]). Called
    with the route's own etag it answers 304, like GitHub."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = 0
        self.fetched = []

    def get(self, url, etag=None):
        self.calls += 1
        self.fetched.append(url)
        route = self.routes.get(url)
        if route is None:
            return 404, None, None, {}
        headers = route[3] if len(route) > 3 else {}
        if etag is not None and route[2] is not None \
                and etag == route[2]:
            return 304, None, etag, {}
        return route[0], route[1], route[2], headers


class ChargingFakeClient(FakeClient):
    """Mimics GitHubClient's charged accounting (ruling 2026-12-06):
    every non-304 response is charged to the store's rate_log."""

    def __init__(self, routes, store):
        super().__init__(routes)
        self.store = store

    def get(self, url, etag=None):
        result = super().get(url, etag)
        if result[0] != 304:
            self.store.log_request()
        return result


def pr_obj(number, sha=SHA):
    return {"number": number, "head": {"sha": sha},
            "base": {"ref": "main"}, "updated_at": T0}


def repo_routes(prs, crs=None, statuses=None, pulls_etag=None,
                contexts=("arch-guard",), cr_etag=None, sha=SHA):
    return {
        "%s/repos/%s/pulls?state=open&per_page=100" % (API, REPO):
            (200, prs, pulls_etag),
        "%s/repos/%s/branches/main/protection/required_status_checks"
        % (API, REPO): (200, {"contexts": list(contexts)}, None),
        "%s/repos/%s/commits/%s/check-runs?per_page=100" % (API, REPO, sha):
            (200, {"check_runs": crs or []}, cr_etag),
        "%s/repos/%s/actions/runs?head_sha=%s&per_page=100"
        % (API, REPO, sha): (200, {"workflow_runs": []}, None),
        "%s/repos/%s/commits/%s/status" % (API, REPO, sha):
            (200, {"statuses": statuses or []}, None),
    }


if __name__ == "__main__":
    unittest.main()
