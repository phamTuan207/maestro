"""Webhook receiver for the gate-signal relay.

A thin http.server wrapper over the shared ingest() (draft section 5):
the incident is committed to the store BEFORE any success response is
sent. Handles GitHub check_run, workflow_run and status (commit status)
webhook payloads. The poller converts API objects into the same
normalized events and calls the same ingest().

Identity choices where the draft is silent (see PR notes):
- check_run payloads carry no workflow run id or attempt, so for
  source=check_run the run_id is the check_suite id and attempt is 0,
  in both the receiver and the poller. The check_run id plus suite id
  pair is unique per attempt, so dedupe and new-attempt-new-incident
  semantics hold across lanes.
- For source=status the run_id is 0 (the draft's own fallback): the
  combined-status API has no delivery id, so 0 keeps webhook and poll
  identities identical.
- A status webhook carries no PR number; without a pr_resolver the
  delivery is ignored with a 200 (fix M9, round 3) - never a
  filler PR (draft section 1), and never a 400 either, which
  GitHub would retry forever. The poller knows the PR directly
  and covers status reds.
"""

import argparse
import hashlib
import hmac
import json
import logging
import os
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import registration as registration_mod
import store as store_mod

log = logging.getLogger("gate-signal.receiver")

MAX_BODY = 1000000

# Fix M11 (round 4): bound for the pre-auth oversized-body
# drain - at most MAX_BODY bytes are read, and the socket may
# block at most this long waiting for them. A module constant
# so tests can shrink it.
DRAIN_TIMEOUT_SECONDS = 10


def webhook_secret(config_path=None):
    """Webhook HMAC secret (fix B5). Sources, in order: the
    GATE_SIGNAL_WEBHOOK_SECRET env var, or a laptop-local JSON config
    file ({"webhook_secret": "..."}) named by GATE_SIGNAL_CONFIG or
    --config. The secret never lives in git. Returns None when no
    secret is configured; the handler then fails closed."""
    secret = os.environ.get("GATE_SIGNAL_WEBHOOK_SECRET")
    if secret and secret.strip():
        # Round-5 minor: the secret was returned UNstripped -
        # a value pasted with a trailing newline loaded fine
        # and then failed every HMAC comparison (GitHub signs
        # with the unpadded secret). Strip at load, both
        # branches.
        return secret.strip()
    if secret:
        # Round-4 minor: a whitespace-only env secret passed the
        # truthiness check here while the file branch rejected
        # blank values - an HMAC key of spaces, accepted.
        log.error("GATE_SIGNAL_WEBHOOK_SECRET is whitespace only;"
                  " failing closed")
        return None
    path = config_path or os.environ.get("GATE_SIGNAL_CONFIG")
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                config = json.load(handle)
            if not isinstance(config, dict):
                # Fix N10 (round 2): a non-object config used to
                # crash startup on .get; fail closed instead.
                log.error("webhook config %s is not a JSON object",
                          path)
                return None
            value = config.get("webhook_secret")
            if value is not None and not (isinstance(value, str)
                                          and value.strip()):
                # Fix M8 (round 3): the secret VALUE was never
                # type-checked; {"webhook_secret": 123} reached
                # signature_ok, whose .encode() raised out of
                # do_POST and dropped every delivery with no
                # response at all - not even the fail-closed 503.
                log.error("webhook secret in %s is not a non-empty"
                          " string; failing closed", path)
                return None
            return value.strip() if value else None
        except (OSError, ValueError):
            log.error("cannot read webhook config file %s", path)
    return None


def signature_ok(secret, body, header):
    """Verify X-Hub-Signature-256 over the raw body (fix B5)."""
    if not isinstance(secret, str) or not secret \
            or not header or not header.startswith("sha256="):
        # Round-4 minor: a non-string secret (defense in depth -
        # webhook_secret already type-checks) raised on .encode
        # instead of failing closed.
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.strip())

RED_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure"}


def _outcome_from_check(status, conclusion):
    if status != "completed":
        return "ignored"
    if conclusion in RED_CONCLUSIONS:
        return "red"
    if conclusion == "success":
        return "green"
    return "ignored"


def gate_list_from_env():
    """The local gate list (draft section 5): check names that are
    required by local config, shared by both lanes (fix M10)."""
    raw = os.environ.get("GATE_SIGNAL_REQUIRED_CHECKS") or ""
    return {name.strip() for name in raw.split(",") if name.strip()}


def _registration(registration, repo_id, pr):
    """Resolve (author, target_chat) through the registration
    source (fix RB2, round 2): a RegistrationSource, a callable, or
    a plain mapping. Unknown stays (None, None): the incident is
    recorded but undeliverable, never silently dropped.

    Fix M3 (round 3): a raw mapping/callable result is validated
    like a file entry - a malformed one (a bare string, a
    list-typed chat, an int author) used to raise out of ingest
    (AttributeError, sqlite InterfaceError) or store a coerced
    author no ACK could ever match, losing the red on both lanes.
    It now logs and resolves to unregistered: the incident is
    still recorded. The logic lives in registration.resolve,
    shared with the engine's delivery-time re-resolution (M4)."""
    return registration_mod.resolve(registration, repo_id, pr)


def validate_event(event):
    """Return an error string, or None. Draft section 1: all identity
    fields required; a missing field is malformed, never filled in."""
    for field in ("repo_id", "pr", "sha", "source", "check_name",
                  "provider_id", "run_id", "attempt"):
        if event.get(field) is None:
            return "missing field: %s" % field
    if event["source"] not in store_mod.SOURCES:
        return "bad source: %s" % event["source"]
    if not store_mod.SHA_RE.match(str(event["sha"])):
        return "bad sha: %s" % event["sha"]
    # Minor fixes: an empty check name and non-integral, negative,
    # boolean or SQLite-overflowing id fields are malformed, never
    # silently coerced.
    if not isinstance(event["check_name"], str) \
            or not event["check_name"].strip():
        return "empty check_name"
    for field in ("repo_id", "pr", "provider_id", "run_id", "attempt"):
        value = event[field]
        if isinstance(value, bool):
            return "non-integer field: %s" % field
        if isinstance(value, str):
            # Fix N7 (round 2): a string id is malformed, never
            # silently coerced by int().
            return "non-integer field: %s" % field
        try:
            ivalue = int(value)
        except (TypeError, ValueError, OverflowError):
            return "non-integer field: %s" % field
        if isinstance(value, float) and value != ivalue:
            return "non-integer field: %s" % field
        if ivalue < 0 or ivalue > 2 ** 63 - 1:
            return "out-of-range field: %s" % field
        event[field] = ivalue
    # Fix B9: red_at is validated and normalized at ingest; a
    # fractional-seconds or offset form is stored canonically, an
    # unparseable one makes the event malformed.
    if event.get("red_at") is not None:
        normalized = store_mod.normalize_ts(event["red_at"])
        if normalized is None:
            return "bad red_at: %s" % event["red_at"]
        event["red_at"] = normalized
    # Fix M12 (round 4): the fields validate_event never looked
    # at - app_id, url, conclusion, repo - flowed into SQL and
    # log/error paths unchecked: app_id="abc" stored TEXT in the
    # provider-matching column (silently disabling app matching
    # for that provider), url={"x": 1} raised TypeError at the
    # store insert (a 500 in the poller lane, a dropped handler
    # thread in the webhook lane). They are None-or-typed now.
    app_id = event.get("app_id")
    if app_id is not None and (isinstance(app_id, bool)
                               or not isinstance(app_id, int)):
        return "non-integer field: app_id"
    if app_id is not None and not 0 <= app_id <= 2 ** 63 - 1:
        # Round-5 M-H: the range check the id fields above get
        # was missing here - a negative app_id, or one beyond
        # SQLite's int64, stored silently or raised at insert.
        return "out-of-range field: app_id"
    for field in ("url", "conclusion", "repo"):
        value = event.get(field)
        if value is not None and not isinstance(value, str):
            return "non-string field: %s" % field
    return None


def ingest(store, event, required_checks=None, registration=None, now=None):
    """Shared ingest path for webhook, poll and replay (draft section 5).

    required_checks: set of required check names for the repo, or None
    when requiredness cannot be determined; the draft treats an
    undetermined check as optional, so it never creates an incident.
    Returns a result dict with a status key.
    """
    now = now or store_mod.now_ts()
    error = validate_event(event)
    if error:
        log.warning("malformed event rejected: %s (%s)", error, event)
        return {"status": "malformed", "reason": error}
    outcome = event.get("outcome")
    if outcome == "ignored":
        return {"status": "ignored"}
    if outcome == "green":
        # Greens are processed before the requiredness gate (minor
        # fix): an incident can only exist if its check was required
        # when it went red, so closing it must not depend on
        # re-determining requiredness now.
        pass
    elif required_checks is None:
        return {"status": "not-required",
                "reason": "requiredness undetermined"}
    elif event["check_name"] not in required_checks:
        return {"status": "not-required", "reason": "check not required"}
    if outcome == "green":
        # Fix B2: pass the green event's own lineage; a green from a
        # different source, run or app must not close this incident.
        closed = store.mark_green(
            repo_id=event["repo_id"], pr=event["pr"], sha=event["sha"],
            check_name=event["check_name"],
            green_at=event.get("red_at") or now,
            source=event["source"], run_id=event["run_id"],
            attempt=event["attempt"], app_id=event.get("app_id"),
            provider_id=event["provider_id"])
        return {"status": "green", "matched": len(closed)}
    if outcome != "red":
        log.warning("malformed event rejected: bad outcome %r", outcome)
        return {"status": "malformed", "reason": "bad outcome"}
    author, target_chat = _registration(
        registration, event["repo_id"], event["pr"])
    inc = {
        "repo_id": event["repo_id"], "repo": event.get("repo"),
        "pr": event["pr"], "sha": event["sha"], "source": event["source"],
        "check_name": event["check_name"],
        "provider_id": event["provider_id"], "run_id": event["run_id"],
        "attempt": event["attempt"], "app_id": event.get("app_id"),
        "conclusion": event.get("conclusion"), "author": author,
        "target_chat": target_chat, "url": event.get("url"),
        "red_at": event.get("red_at") or now, "detected_at": now,
    }
    row, created = store.insert_incident(inc)
    return {"status": "created" if created else "duplicate", "incident": row}


def _pr_numbers(prs):
    """Fix M11/M16: validate pull_requests entries and return every
    PR number (one event per PR), or None when an entry is malformed."""
    numbers = []
    for entry in prs or []:
        if not isinstance(entry, dict) or entry.get("number") is None:
            return None
        numbers.append(entry["number"])
    # Fix N6 (round 2): zero PRs means no events (the delivery is
    # ignored with a 200), not a fabricated [None] event that reads
    # as malformed.
    return numbers


def payload_to_events(event_type, payload, pr_resolver=None):
    """Convert a GitHub webhook payload to normalized events.

    Returns (events, error). One event per PR in the payload
    (fix M11). Malformed shapes return an error, never raise
    (fix M16).
    """
    if not isinstance(payload, dict):
        return [], "payload is not an object"
    repo = payload.get("repository")
    if not isinstance(repo, dict):
        repo = {}
    repo_id = repo.get("id")
    repo_name = repo.get("full_name")
    if event_type == "check_run":
        cr = payload.get("check_run")
        if not isinstance(cr, dict):
            return [], "missing check_run object"
        numbers = _pr_numbers(cr.get("pull_requests"))
        if numbers is None:
            return [], "malformed pull_requests entry"
        suite = cr.get("check_suite")
        if not isinstance(suite, dict):
            suite = {}
        app = cr.get("app")
        base = {
            "repo_id": repo_id, "repo": repo_name,
            "sha": cr.get("head_sha"), "source": "check_run",
            "check_name": cr.get("name"), "provider_id": cr.get("id"),
            "run_id": suite.get("id"), "attempt": 0,
            "app_id": app.get("id") if isinstance(app, dict) else None,
            "conclusion": cr.get("conclusion"),
            "outcome": _outcome_from_check(cr.get("status"),
                                           cr.get("conclusion")),
            "red_at": cr.get("completed_at") or cr.get("started_at"),
            "url": cr.get("html_url") or cr.get("details_url"),
        }
        return [dict(base, pr=number) for number in numbers], None
    if event_type == "workflow_run":
        wr = payload.get("workflow_run")
        if not isinstance(wr, dict):
            return [], "missing workflow_run object"
        numbers = _pr_numbers(wr.get("pull_requests"))
        if numbers is None:
            return [], "malformed pull_requests entry"
        base = {
            "repo_id": repo_id, "repo": repo_name,
            "sha": wr.get("head_sha"), "source": "suite",
            "check_name": wr.get("name"),
            "provider_id": wr.get("check_suite_id"),
            # Round-5 minor: run_attempt defaults to 1 when the
            # payload omits it - a missing attempt made the
            # whole event malformed at validate_event, dropping
            # a real red. (GitHub numbers attempts from 1.)
            "run_id": wr.get("id"),
            "attempt": wr.get("run_attempt") or 1,
            "app_id": None, "conclusion": wr.get("conclusion"),
            "outcome": _outcome_from_check(wr.get("status"),
                                           wr.get("conclusion")),
            "red_at": wr.get("updated_at") or wr.get("run_started_at")
                      or wr.get("created_at"),
            "url": wr.get("html_url"),
        }
        return [dict(base, pr=number) for number in numbers], None
    if event_type == "status":
        pr = pr_resolver(payload) if pr_resolver else None
        state = payload.get("state")
        outcome = {"failure": "red", "error": "red",
                   "success": "green"}.get(state, "ignored")
        event = {
            "repo_id": repo_id, "repo": repo_name, "pr": pr,
            "sha": payload.get("sha"), "source": "status",
            "check_name": payload.get("context"),
            "provider_id": payload.get("id"), "run_id": 0, "attempt": 0,
            "app_id": None, "conclusion": state, "outcome": outcome,
            "red_at": payload.get("updated_at") or payload.get("created_at"),
            "url": payload.get("target_url"),
        }
        return [event], None
    return [], "unsupported event type: %s" % event_type


def persisted_required_checks(store, repo_id):
    """Fix M-J (round 2): the requiredness the poller already
    persists (cursor keys required:<repo_id>:<base>, written by
    poller.required_contexts) is shared with the webhook lane, so
    the lane no longer depends solely on the
    GATE_SIGNAL_REQUIRED_CHECKS env list. Returns the union of the
    cached contexts, or None when nothing is cached."""
    contexts = set()
    for _key, raw in store.cursor_items("required:%s:" % repo_id):
        try:
            entry = json.loads(raw)
            cached = entry["contexts"]
            if not isinstance(cached, list) or not all(
                    isinstance(item, str) for item in cached):
                # Round-3 minor: the N15 bug class on the receiver
                # side - a string-typed cache entry used to become
                # a set of single characters and the webhook lane
                # dropped the real required check.
                continue
            contexts.update(cached)
        except (ValueError, KeyError, TypeError):
            continue
    return contexts or None


def handle_event(store, event_type, payload, required_checks=None,
                 registration=None, pr_resolver=None, now=None,
                 required_resolver=None):
    """Process one webhook delivery. All store writes commit inside
    ingest() before this returns, hence before any HTTP response."""
    events, error = payload_to_events(event_type, payload, pr_resolver)
    if error:
        log.warning("webhook rejected: %s", error)
        return {"status": "malformed", "reason": error}
    if event_type == "status" and events \
            and events[0].get("pr") is None:
        # Fix M9 (round 3): receiver.main wires no pr_resolver, so
        # every status delivery used to fail validate_event as
        # malformed and get a 400 - and GitHub retries non-2xx
        # deliveries forever against an endpoint that can never
        # accept them. The poller covers status reds (it knows the
        # PR directly), so the delivery is ignored with a 200,
        # like a zero-PR check_run (fix N6). With a resolver
        # wired, the event carries a PR and flows normally.
        return {"status": "ignored",
                "reason": "status event without a resolvable PR"}
    results = []
    for event in events:
        effective = required_checks
        if required_resolver is not None:
            resolved = required_resolver(store, event["repo_id"])
            if resolved:
                effective = set(required_checks or ()) | set(resolved)
        results.append(ingest(store, event, effective, registration,
                              now))
    if not results:
        return {"status": "ignored"}
    first = results[0]
    for result in results[1:]:
        if result["status"] == "created":
            first = result
            break
    return {"status": first["status"], "incident": first.get("incident"),
            "results": results}


def make_handler(store, required_checks=None, registration=None,
                 pr_resolver=None, secret=None):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            # Round-5 minor: the path compares urlsplit's path
            # component - the old exact match 404ed a delivery
            # to /webhook?query (some senders append one).
            if urllib.parse.urlsplit(self.path).path \
                    not in ("/webhook", "/"):
                self._reply(404, {"status": "not found"})
                return
            # Fix M16 (minor): a missing, negative or oversized
            # Content-Length is a clean 400/413, never a hang or an
            # unbounded read.
            try:
                length = int(self.headers.get("Content-Length"))
            except (TypeError, ValueError):
                self._reply(400, {"status": "malformed",
                                  "reason": "bad content-length"})
                return
            if length < 0:
                self._reply(400, {"status": "malformed",
                                  "reason": "bad content-length"})
                return
            if length > MAX_BODY:
                # Fix M11 (round 3): drain the request body before
                # replying. Closing the socket with 1MB+ unread
                # made the client's sendall race the close, and the
                # suite flaked with BrokenPipeError (~1 run in 10,
                # always this test). Draining first makes the 413
                # deterministic.
                # Fix M11 (round 4): the drain itself is bounded -
                # it used to read the DECLARED length with no cap
                # and no timeout, before authentication, so a
                # client claiming 2^63 bytes and trickling (or
                # sending nothing) pinned the handler thread
                # forever. The drain now reads at most MAX_BODY
                # bytes under a socket timeout; the 413 stands
                # either way, and an incomplete drain just closes
                # the connection.
                try:
                    # Round-5 M-F: the timeout is a TOTAL drain
                    # deadline, not a per-read one - a client
                    # dribbling one byte per interval under the
                    # old per-read timeout pinned the handler
                    # thread forever. Each read gets only the
                    # time left to the deadline, and reads use
                    # read1: a buffered read(n) would wait for
                    # all n bytes internally and never come back
                    # to re-check the deadline.
                    deadline = time.monotonic() \
                        + DRAIN_TIMEOUT_SECONDS
                    remaining = min(length, MAX_BODY)
                    while remaining > 0:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            break
                        self.connection.settimeout(left)
                        chunk = self.rfile.read1(
                            min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                except OSError:
                    log.warning("oversized-body drain incomplete"
                                " for %s; replying 413 anyway",
                                self.path)
                self._reply(413, {"status": "malformed",
                                  "reason": "body too large"})
                return
            # Round-5 M-F: the normal-path body read had NO
            # timeout at all - a client that declares a length
            # and then stalls (or dribbles) pinned the thread
            # the same way. It is read under the same total
            # deadline, in read1 chunks; a body that does not
            # complete in time drops the connection.
            body = b""
            if length:
                deadline = time.monotonic() \
                    + DRAIN_TIMEOUT_SECONDS
                parts = []
                remaining = length
                try:
                    while remaining > 0:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            raise TimeoutError(
                                "webhook body read exceeded the"
                                " %ss bound"
                                % DRAIN_TIMEOUT_SECONDS)
                        self.connection.settimeout(left)
                        chunk = self.rfile.read1(
                            min(65536, remaining))
                        if not chunk:
                            break
                        parts.append(chunk)
                        remaining -= len(chunk)
                except (TimeoutError, OSError):
                    # Round-6 n8: a body that misses the total
                    # deadline drops the connection - that part
                    # was already the intent, but the TimeoutError
                    # propagated uncaught out of do_POST, so the
                    # drop was logged as a handler traceback by
                    # the server, not as this clean warning.
                    log.warning("webhook body read for %s did"
                                " not complete within the %ss"
                                " bound; dropping the connection",
                                self.path, DRAIN_TIMEOUT_SECONDS)
                    return
                body = b"".join(parts)
            # Fix B5: authenticate before any parsing or ingest. No
            # secret configured means fail closed: refuse every
            # delivery (the poller lane still works). Unsigned or
            # badly signed deliveries are rejected, never ingested.
            if secret is None:
                self._reply(503, {"status": "webhook secret not"
                                         " configured"})
                return
            if not signature_ok(secret, body,
                                self.headers.get("X-Hub-Signature-256")):
                # Round-5 minor: 401s were never logged - a
                # systematically wrong secret (e.g. the padded
                # one fixed above) was invisible except as
                # missing incidents.
                log.warning("webhook signature rejected for %s"
                            " from %s", self.path,
                            self.client_address)
                self._reply(401, {"status": "bad signature"})
                return
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError, RecursionError):
                # Round-4 minor: a deeply nested body raised
                # RecursionError out of json.loads - an uncaught
                # 500 instead of this clean 400.
                self._reply(400, {"status": "malformed",
                                  "reason": "bad json"})
                return
            # One connection per request: sqlite3 connections are
            # thread-bound, and the store file is the shared state.
            # Fix M1/M16: a store or ingest failure is a 500 response,
            # never a dropped connection.
            # Fix N11 (round 2): the per-request store is built
            # inside the try, so a construction failure is a 500
            # JSON response, not a dropped connection.
            req_store = None
            try:
                req_store = store_mod.Store(store.path)
                result = handle_event(
                    req_store, self.headers.get("X-GitHub-Event", ""),
                    payload, required_checks, registration, pr_resolver,
                    required_resolver=persisted_required_checks)
            except Exception:
                log.exception("webhook handling failed")
                self._reply(500, {"status": "error"})
                return
            finally:
                if req_store is not None:
                    req_store.close()
            # The store write already committed inside handle_event;
            # only now is a success response sent (draft section 5).
            code = 400 if result["status"] == "malformed" else 200
            self._reply(code, {"status": result["status"],
                               "incident_id": (result.get("incident") or {}
                                               ).get("id")})
        def _reply(self, code, obj):
            # Round-6 n8: the body reads leave the deadline
            # socket timeout set on the connection; a body that
            # completed just inside its deadline could then
            # lose its reply when the leftover timeout fired
            # mid-write (the incident was committed, GitHub
            # retried, ingest deduped - a wasted redelivery).
            # The reply gets a fresh full timeout of its own.
            try:
                self.connection.settimeout(DRAIN_TIMEOUT_SECONDS)
            except OSError:
                pass
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def log_message(self, *args):
            pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description="gate-signal webhook receiver")
    parser.add_argument("--db", default=os.path.expanduser(
        "~/workspace/gate-signal-relay/data/relay.db"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--config", default=None,
                        help="laptop-local JSON config with webhook_secret")
    args = parser.parse_args()
    gate = gate_list_from_env()
    required_checks = gate if gate else None
    if required_checks is None:
        # Fix M10: never silently drop every red with a 200 — shout.
        print("WARNING: GATE_SIGNAL_REQUIRED_CHECKS is not set; the"
              " webhook lane relies on poller-persisted requiredness"
              " (fix M-J) and creates zero incidents until the"
              " poller has cached it", file=sys.stderr)
        log.error("webhook lane started with no env requiredness;"
                  " relying on poller-persisted requiredness")
    secret = webhook_secret(args.config)
    if secret is None:
        print("ERROR: no webhook secret configured (env"
              " GATE_SIGNAL_WEBHOOK_SECRET or --config file); the"
              " handler will refuse all webhook deliveries (fail"
              " closed, fix B5)", file=sys.stderr)
        log.error("no webhook secret configured; failing closed")
    # Round-4 minor: resolve symlinks once, as in the other
    # mains, so every spelling names the same real file.
    args.db = os.path.realpath(args.db)
    # Round-3 minor: a bare --db filename has dirname "" and
    # makedirs("") raised; only create a directory when named.
    _db_dir = os.path.dirname(args.db)
    if _db_dir:
        os.makedirs(_db_dir, exist_ok=True)
    try:
        store = store_mod.Store(args.db)
    except Exception:
        # Round-5 minor: Store() sat outside any guard in all
        # three mains - a corrupt DB killed the receiver with
        # a traceback before it could serve anything.
        log.exception("cannot open the store at %s", args.db)
        print("ERROR: cannot open the store at %s" % args.db,
              file=sys.stderr)
        raise SystemExit(2)
    registration = registration_mod.default_registration()
    if isinstance(registration, registration_mod.NullRegistrationSource):
        print("WARNING: no registration source configured (env"
              " GATE_SIGNAL_REGISTRATION_FILE); incidents will be"
              " recorded but UNDELIVERABLE (fix RB2)", file=sys.stderr)
    # Round-4 minor: startup_problem() is called ONCE (it logs
    # and re-reads the file; the old code called it twice).
    problem = registration.startup_problem() \
        if hasattr(registration, "startup_problem") else None
    if problem:
        # Fix M2 (round 3): a configured-but-broken registration
        # file fails loud at startup, never a silent degrade.
        print("WARNING: %s; incidents will be recorded but"
              " UNDELIVERABLE until it is fixed" % problem,
              file=sys.stderr)
    server = ThreadingHTTPServer(
        (args.host, args.port),
        make_handler(store, required_checks, registration, secret=secret))
    log.info("listening on %s:%s, db %s", args.host, args.port, args.db)
    server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
