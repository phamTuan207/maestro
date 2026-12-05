"""Reconciliation poller for the gate-signal relay (draft section 5).

Polls the GitHub API over urllib and feeds the shared ingest() in
receiver.py. A durable cursor in the store remembers each PR's last
seen head SHA, required-check contexts and ETags, so reconciliation
runs every cycle and on restart from where it stopped.

Budget guard: every API request is counted in the store's rate_log.
Sliding 60-minute window: at 900 requests the relay hard-stops; when
the count plus the projected batch would pass 800, the cycle is
restricted to PRs with a new head SHA or an open red incident. Steady
state is sized to the draft's ~420 requests/hour design point inside
the 900/hour relay cap: check-runs and workflow runs are fetched only
for changed or open-red PRs, everything else gets one combined-status
call per cycle.

Token: GITHUB_TOKEN or GH_TOKEN from the environment, else
`gh auth token`. poll_cycle takes any client object with
get(url, etag=None) -> (status, data, etag) and a calls counter, so
tests run against a fake client with no network.
"""

import argparse
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import timedelta

import receiver
import store as store_mod

API = "https://api.github.com"
HARD_CAP = 900
SOFT_CAP = 800
WINDOW_SECONDS = 3600


def budget_state(store, now, projected=0):
    """'ok', 'restricted' or 'stop' for the sliding 60-minute window."""
    since = store_mod.fmt_ts(
        store_mod.parse_ts(now) - timedelta(seconds=WINDOW_SECONDS))
    count = store.count_requests_since(since)
    if count >= HARD_CAP:
        return "stop"
    if count + projected > SOFT_CAP:
        return "restricted"
    return "ok"


def get_token():
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        token = os.environ.get(name)
        if token:
            return token
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True,
                             text=True, timeout=15)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


class GitHubClient:
    def __init__(self, store, token):
        self.store = store
        self.token = token
        self.calls = 0

    def get(self, url, etag=None):
        self.calls += 1
        self.store.log_request()
        request = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer %s" % self.token,
            "User-Agent": "gate-signal-relay",
        })
        if etag:
            request.add_header("If-None-Match", etag)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
                return response.status, data, response.headers.get("ETag")
        except urllib.error.HTTPError as error:
            if error.code == 304:
                return 304, None, etag
            return error.code, None, None
        except urllib.error.URLError:
            return 0, None, None


def check_run_event(repo, pr_number, cr):
    return {
        "repo_id": repo["id"], "repo": repo["full_name"], "pr": pr_number,
        "sha": cr.get("head_sha"), "source": "check_run",
        "check_name": cr.get("name"), "provider_id": cr.get("id"),
        "run_id": (cr.get("check_suite") or {}).get("id"), "attempt": 0,
        "app_id": (cr.get("app") or {}).get("id"),
        "conclusion": cr.get("conclusion"),
        "outcome": receiver._outcome_from_check(cr.get("status"),
                                                cr.get("conclusion")),
        "red_at": cr.get("completed_at") or cr.get("started_at"),
        "url": cr.get("html_url") or cr.get("details_url"),
    }


def workflow_run_event(repo, pr_number, wr):
    return {
        "repo_id": repo["id"], "repo": repo["full_name"], "pr": pr_number,
        "sha": wr.get("head_sha"), "source": "suite",
        "check_name": wr.get("name"),
        "provider_id": wr.get("check_suite_id"), "run_id": wr.get("id"),
        "attempt": wr.get("run_attempt"), "app_id": None,
        "conclusion": wr.get("conclusion"),
        "outcome": receiver._outcome_from_check(wr.get("status"),
                                                wr.get("conclusion")),
        "red_at": wr.get("updated_at") or wr.get("run_started_at")
                  or wr.get("created_at"),
        "url": wr.get("html_url"),
    }


def status_event(repo, pr_number, sha, status):
    state = status.get("state")
    outcome = {"failure": "red", "error": "red",
               "success": "green"}.get(state, "ignored")
    return {
        "repo_id": repo["id"], "repo": repo["full_name"], "pr": pr_number,
        "sha": sha, "source": "status", "check_name": status.get("context"),
        "provider_id": status.get("id"), "run_id": 0, "attempt": 0,
        "app_id": None, "conclusion": state, "outcome": outcome,
        "red_at": status.get("updated_at") or status.get("created_at"),
        "url": status.get("target_url"),
    }


def required_contexts(store, client, repo, base):
    """Required status check contexts for the PR's base branch.

    Cached in the durable cursor. Returns a set, or None when
    requiredness cannot be determined (draft: treat as optional).
    """
    key = "required:%s:%s" % (repo["id"], base)
    cached = store.get_cursor(key)
    if cached is not None:
        return set(json.loads(cached))
    status, data, _ = client.get(
        "%s/repos/%s/branches/%s/protection/required_status_checks"
        % (API, repo["full_name"], base))
    if status != 200 or not data:
        return None
    contexts = set(data.get("contexts") or [])
    store.set_cursor(key, json.dumps(sorted(contexts)))
    return contexts


def _get_with_etag(store, client, url):
    key = "etag:%s" % url
    status, data, etag = client.get(url, store.get_cursor(key))
    if etag:
        store.set_cursor(key, etag)
    return status, data


def poll_cycle(store, client, repos, now, registration=None):
    """One reconciliation cycle. repos: [{'id': int, 'full_name': str}]."""
    now = store_mod.coerce_ts(now)
    summary = {"budget": budget_state(store, now), "requests": 0,
               "created": 0, "duplicates": 0, "greens": 0, "ignored": 0}
    if summary["budget"] == "stop":
        return summary
    restricted = summary["budget"] == "restricted"
    start_calls = client.calls
    for repo in repos:
        full = repo["full_name"]
        status, prs = _get_with_etag(
            store, client, "%s/repos/%s/pulls?state=open&per_page=100"
            % (API, full))
        if status != 200 or not prs:
            continue
        for pr in prs:
            number = pr["number"]
            sha = pr["head"]["sha"]
            base = pr["base"]["ref"]
            sha_key = "pr_sha:%s:%s" % (repo["id"], number)
            changed = store.get_cursor(sha_key) != sha
            has_open = store.has_open_incident(repo["id"], number)
            if restricted and not changed and not has_open:
                continue
            required = required_contexts(store, client, repo, base)
            events = []
            if changed or has_open:
                status, data = _get_with_etag(
                    store, client, "%s/repos/%s/commits/%s/check-runs"
                    "?per_page=100" % (API, full, sha))
                if status == 200 and data:
                    events += [check_run_event(repo, number, cr)
                               for cr in data.get("check_runs", [])]
                status, data = _get_with_etag(
                    store, client, "%s/repos/%s/actions/runs?head_sha=%s"
                    "&per_page=100" % (API, full, sha))
                if status == 200 and data:
                    events += [workflow_run_event(repo, number, wr)
                               for wr in data.get("workflow_runs", [])]
            status, data = _get_with_etag(
                store, client, "%s/repos/%s/commits/%s/status"
                % (API, full, sha))
            if status == 200 and data:
                events += [status_event(repo, number, sha, s)
                           for s in data.get("statuses", [])]
            for event in events:
                result = receiver.ingest(store, event, required,
                                         registration, now)
                if result["status"] == "created":
                    summary["created"] += 1
                elif result["status"] == "duplicate":
                    summary["duplicates"] += 1
                elif result["status"] == "green":
                    summary["greens"] += result.get("matched", 0)
                else:
                    summary["ignored"] += 1
            store.set_cursor(sha_key, sha)
        store.set_cursor("last_poll:%s" % repo["id"], now)
    summary["requests"] = client.calls - start_calls
    return summary


def main():
    parser = argparse.ArgumentParser(description="gate-signal poller")
    parser.add_argument("--db", default=os.path.expanduser(
        "~/workspace/gate-signal-relay/data/relay.db"))
    parser.add_argument("--interval", type=int, default=300,
                        help="seconds between cycles (default 300;"
                             " the 15s trial is a config change, not code)")
    parser.add_argument("--repo", action="append", required=True,
                        help="id=owner/name, repeatable")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    token = get_token()
    if not token:
        print("UNVERIFIED live polling: no GITHUB_TOKEN/GH_TOKEN and"
              " `gh auth token` yielded nothing")
        return 2
    repos = []
    for spec in args.repo:
        repo_id, _, full = spec.partition("=")
        repos.append({"id": int(repo_id), "full_name": full})
    os.makedirs(os.path.dirname(args.db), exist_ok=True)
    store = store_mod.Store(args.db)
    client = GitHubClient(store, token)
    while True:
        summary = poll_cycle(store, client, repos, store_mod.now_ts())
        print(json.dumps(summary))
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
