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
  event is rejected as malformed (draft section 1: missing field,
  never invent a filler). The poller knows the PR directly.
"""

import argparse
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import store as store_mod

log = logging.getLogger("gate-signal.receiver")

RED_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure"}


def _outcome_from_check(status, conclusion):
    if status != "completed":
        return "ignored"
    if conclusion in RED_CONCLUSIONS:
        return "red"
    if conclusion == "success":
        return "green"
    return "ignored"


def _registration(registration, repo_id, pr):
    if registration is None:
        return None, None
    if callable(registration):
        found = registration(repo_id, pr)
    else:
        found = registration.get((repo_id, pr))
    if not found:
        return None, None
    return found.get("author"), found.get("target_chat")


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
    for field in ("repo_id", "pr", "provider_id", "run_id", "attempt"):
        try:
            event[field] = int(event[field])
        except (TypeError, ValueError):
            return "non-integer field: %s" % field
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
    if required_checks is None:
        return {"status": "not-required",
                "reason": "requiredness undetermined"}
    if event["check_name"] not in required_checks:
        return {"status": "not-required", "reason": "check not required"}
    outcome = event.get("outcome")
    if outcome == "ignored":
        return {"status": "ignored"}
    if outcome == "green":
        closed = store.mark_green(
            repo_id=event["repo_id"], pr=event["pr"], sha=event["sha"],
            check_name=event["check_name"],
            green_at=event.get("red_at") or now)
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


def payload_to_events(event_type, payload, pr_resolver=None):
    """Convert a GitHub webhook payload to normalized events.

    Returns (events, error). One payload yields at most one event.
    """
    repo = payload.get("repository") or {}
    repo_id = repo.get("id")
    repo_name = repo.get("full_name")
    if event_type == "check_run":
        cr = payload.get("check_run") or {}
        prs = cr.get("pull_requests") or []
        suite = cr.get("check_suite") or {}
        event = {
            "repo_id": repo_id, "repo": repo_name,
            "pr": prs[0]["number"] if prs else None,
            "sha": cr.get("head_sha"), "source": "check_run",
            "check_name": cr.get("name"), "provider_id": cr.get("id"),
            "run_id": suite.get("id"), "attempt": 0,
            "app_id": (cr.get("app") or {}).get("id"),
            "conclusion": cr.get("conclusion"),
            "outcome": _outcome_from_check(cr.get("status"),
                                           cr.get("conclusion")),
            "red_at": cr.get("completed_at") or cr.get("started_at"),
            "url": cr.get("html_url") or cr.get("details_url"),
        }
        return [event], None
    if event_type == "workflow_run":
        wr = payload.get("workflow_run") or {}
        prs = wr.get("pull_requests") or []
        event = {
            "repo_id": repo_id, "repo": repo_name,
            "pr": prs[0]["number"] if prs else None,
            "sha": wr.get("head_sha"), "source": "suite",
            "check_name": wr.get("name"),
            "provider_id": wr.get("check_suite_id"),
            "run_id": wr.get("id"), "attempt": wr.get("run_attempt"),
            "app_id": None, "conclusion": wr.get("conclusion"),
            "outcome": _outcome_from_check(wr.get("status"),
                                           wr.get("conclusion")),
            "red_at": wr.get("updated_at") or wr.get("run_started_at")
                      or wr.get("created_at"),
            "url": wr.get("html_url"),
        }
        return [event], None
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


def handle_event(store, event_type, payload, required_checks=None,
                 registration=None, pr_resolver=None, now=None):
    """Process one webhook delivery. All store writes commit inside
    ingest() before this returns, hence before any HTTP response."""
    events, error = payload_to_events(event_type, payload, pr_resolver)
    if error:
        log.warning("webhook rejected: %s", error)
        return {"status": "malformed", "reason": error}
    results = [ingest(store, event, required_checks, registration, now)
               for event in events]
    if not results:
        return {"status": "ignored"}
    return results[0]


def make_handler(store, required_checks=None, registration=None,
                 pr_resolver=None):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path not in ("/webhook", "/"):
                self._reply(404, {"status": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            body = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._reply(400, {"status": "malformed",
                                  "reason": "bad json"})
                return
            # One connection per request: sqlite3 connections are
            # thread-bound, and the store file is the shared state.
            req_store = store_mod.Store(store.path)
            try:
                result = handle_event(
                    req_store, self.headers.get("X-GitHub-Event", ""),
                    payload, required_checks, registration, pr_resolver)
            finally:
                req_store.close()
            # The store write already committed inside handle_event;
            # only now is a success response sent (draft section 5).
            code = 400 if result["status"] == "malformed" else 200
            self._reply(code, {"status": result["status"],
                               "incident_id": (result.get("incident") or {}
                                               ).get("id")})
        def _reply(self, code, obj):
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
    args = parser.parse_args()
    required = os.environ.get("GATE_SIGNAL_REQUIRED_CHECKS")
    required_checks = ({name.strip() for name in required.split(",")
                        if name.strip()} if required else None)
    os.makedirs(os.path.dirname(args.db), exist_ok=True)
    store = store_mod.Store(args.db)
    server = ThreadingHTTPServer(
        (args.host, args.port), make_handler(store, required_checks))
    log.info("listening on %s:%s, db %s", args.host, args.port, args.db)
    server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
