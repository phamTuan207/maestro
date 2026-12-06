"""Reconciliation poller for the gate-signal relay (draft section 5).

Polls the GitHub API over urllib and feeds the shared ingest() in
receiver.py. A durable cursor in the store remembers each PR's last
seen head SHA, the last open-PR list, required-check contexts and
ETags, so reconciliation runs every cycle and on restart from where
it stopped.

Observation integrity (fix round 1, items 2/11): a pulls-list 304
never skips a repo — the persisted PR list is reconciled anyway;
check-runs, workflow runs and the combined status are re-fetched
conditionally for every processed PR each cycle, so a 304 means
"unchanged" and a 200 is ingested; the SHA cursor advances only
after a PR's checks were successfully observed and ingested; ETags
are persisted only after the ingest they belong to commits.

Budget guard (coordinator ruling 2026-12-06): the guard counts
CHARGED requests only, verified against X-RateLimit-Remaining from
response headers — GitHub does not charge quota for 304s, so they
are not counted. Sliding 60-minute window over charged requests:
at 900 the relay hard-stops new work; when the count plus the
projected batch cost would pass 800 the cycle is restricted; the
projection is re-checked before every PR batch and enforced
mid-cycle.

What the 900 cap promises (fix M13, round 3, per ruling
2026-12-06 - the round-2 text claimed the hard stop "is never
overshot, because it is re-checked before every request", which
was false: it was checked per cycle and per PR, never per
request, and cycles ended at 901-904): 900 is a work-ADMISSION
cap, not an absolute ceiling on the charged count. Admission is
checked at cycle start, before every PR batch, and before every
list request (pulls pages, the closed walk, the protection
fetch, per-PR list pages). Work already admitted can carry the
count past 900 only through the cap-exempt lane below: every
gated request (pulls pages, the closed walk, the protection
fetch, per-PR list pages, and - since round 5, fix M-E - the
single status fetch) is admitted individually, so gated work
alone never pushes the count past 900; BATCH_PROJECTION
governs only the restricted-mode threshold (at 800 the cycle
degrades to changed/open PRs). The overshoot comes from stop
mode's open-red-only re-checks (fix M3: an already-open red
is always re-checked, at most 8 charged requests per open PR
per cycle - the protection fetch, 3 pages per list for
check-runs and workflow runs, and the single status fetch;
the round-3 text claimed BATCH_PROJECTION here, which the
unbounded list pagination made false - round-4 minor; the
round-4 text said 7 and forgot the protection fetch). New
work stops the moment the count reaches 900. In
stop mode the cycle degrades to open-red-only checking, never
to total blindness. The hard stop also fires when the last seen
X-RateLimit-Remaining drops below the fleet floor (5000 total
minus the 4500 fleet envelope). Per-cycle request and charged
counts are persisted in the cursor.

Single-writer discipline: main() takes the driver lock (flock on
<db>.lock plus an inode-keyed flock on the DB file itself, fix
round-6 m23), and
the store runs WAL with a busy timeout. After each cycle the driver
consumes the bridge outbox (ACKs and delivery receipts) and runs
Engine.tick, so the escalation clock has a production caller
(fix B3/M7).

Token: GITHUB_TOKEN or GH_TOKEN from the environment, else
`gh auth token`. poll_cycle takes any client object with
get(url, etag=None) -> (status, data, etag, headers) and a calls
counter, so tests run against a fake client with no network.
"""

import argparse
import fcntl
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import engine as engine_mod
import receiver
import registration as registration_mod
import store as store_mod

log = logging.getLogger("gate-signal.poller")

API = "https://api.github.com"
HARD_CAP = 900
SOFT_CAP = 800
WINDOW_SECONDS = 3600
GLOBAL_REMAINING_FLOOR = 500
# One PR batch: check-runs + workflow runs + combined status +
# the branch-protection fetch (fix M13: the protection fetch used
# to be missing from the projection, so a batch cost 4 against a
# projection of 3).
BATCH_PROJECTION = 4
MAX_CYCLE_SECONDS = 600
REMAINING_TTL_SECONDS = 600


def _cap_reached(store, now):
    """True when the charged count in the sliding window has
    reached the hard cap (fix M13 admission gate)."""
    moment = now or store_mod.now_ts()
    since = store_mod.fmt_ts(store_mod.parse_ts(moment)
                             - timedelta(seconds=WINDOW_SECONDS))
    return store.count_requests_since(since) >= HARD_CAP


def budget_state(store, now, projected=0):
    """'ok', 'restricted' or 'stop' for the sliding 60-minute window
    over charged requests (ruling 2026-12-06).

    Fix RB5 (round 2): the X-RateLimit-Remaining reading carries a
    timestamp (ratelimit:remaining_at, written by GitHubClient) and
    goes stale after REMAINING_TTL_SECONDS. The old code trusted it
    forever: in stop mode the cycle issued zero requests, so the
    cursor never refreshed and the guard latched in stop
    permanently, even after the hourly quota reset. A stale reading
    is treated as unknown - the next cycle's requests refresh it -
    and the latch is logged loudly when it engages and releases."""
    remaining = store.get_cursor("ratelimit:remaining")
    if remaining is not None:
        try:
            value = int(remaining)
        except ValueError:
            value = None
        if value is not None:
            at = store.get_cursor("ratelimit:remaining_at")
            if at is None:
                # A reading seeded before the timestamp existed:
                # start its TTL now instead of trusting it forever.
                store.set_cursor("ratelimit:remaining_at", now)
                at = now
            try:
                age = (store_mod.parse_ts(now)
                       - store_mod.parse_ts(at)).total_seconds()
            except ValueError:
                age = REMAINING_TTL_SECONDS + 1
            if age <= REMAINING_TTL_SECONDS \
                    and value < GLOBAL_REMAINING_FLOOR:
                if store.get_cursor("ratelimit:floor_stop") != "1":
                    store.set_cursor("ratelimit:floor_stop", "1")
                    log.warning(
                        "budget guard: X-RateLimit-Remaining %s"
                        " below floor %s; hard stop engaged"
                        " (reading re-probed after %ss)",
                        value, GLOBAL_REMAINING_FLOOR,
                        REMAINING_TTL_SECONDS)
                return "stop"
            if value >= GLOBAL_REMAINING_FLOOR \
                    and store.get_cursor("ratelimit:floor_stop") == "1":
                store.set_cursor("ratelimit:floor_stop", "0")
                log.warning("budget guard: remaining recovered to"
                            " %s; hard stop released", value)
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
        request = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer %s" % self.token,
            "User-Agent": "gate-signal-relay",
        })
        if etag:
            request.add_header("If-None-Match", etag)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                status = response.status
                headers = response.headers
                try:
                    data = json.loads(
                        response.read().decode("utf-8"))
                except (ValueError, RecursionError):
                    # Round-5 minor: an undecodable 200 body used
                    # to raise out of get() - the list lanes
                    # degraded via _fetch_pages_safe, but the
                    # direct callers (required_contexts, the
                    # status fetch) crashed into the per-PR
                    # guard. A garbled body is no data: the
                    # callers' not-200/no-data paths handle it.
                    # Round-6 n10: a deeply nested body raises
                    # RecursionError, which is not a ValueError;
                    # it is no data for the same reason.
                    log.warning("undecodable response body from"
                                " %s; treating as no data", url)
                    data = None
                new_etag = headers.get("ETag")
        except urllib.error.HTTPError as error:
            status = error.code
            headers = error.headers
            data = None
            new_etag = etag if status == 304 else None
        except urllib.error.URLError:
            return 0, None, None, {}
        # Ruling 2026-12-06: count charged requests only; the
        # X-RateLimit-Remaining header is ground truth for the cap.
        if headers is not None:
            remaining = headers.get("X-RateLimit-Remaining")
            if remaining is not None:
                self.store.set_cursor("ratelimit:remaining",
                                      str(remaining))
                # Fix RB5: the reading's timestamp; budget_state
                # treats readings older than the TTL as unknown.
                self.store.set_cursor("ratelimit:remaining_at",
                                      store_mod.now_ts())
        if status != 304:
            self.store.log_request()
        return status, data, new_etag, dict(headers or {})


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
        # Round-5 minor: run_attempt defaults to 1, as in the
        # receiver's converter - a missing attempt made the
        # event malformed at ingest and dropped a real red.
        "attempt": wr.get("run_attempt") or 1, "app_id": None,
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


REQUIRED_TTL_SECONDS = 300


def required_contexts(store, client, repo, base, now,
                      cap_exempt=False):
    """Required status check contexts for the PR's base branch.

    Fix M10: reads both the legacy `contexts` list and the `checks`
    array of the protection payload. Fix M18: the cache carries a
    timestamp and is revalidated after a TTL; a corrupt cache entry
    is ignored, and a failed refresh falls back to the stale cache
    instead of treating every check as not-required. Returns a set,
    or None when requiredness cannot be determined at all.
    """
    key = "required:%s:%s" % (repo["id"], base)
    cached = None
    raw = store.get_cursor(key)
    if raw is not None:
        try:
            entry = json.loads(raw)
            if not isinstance(entry["contexts"], list) \
                    or not all(isinstance(c, str)
                               for c in entry["contexts"]):
                # Fix N15 (round 2): a string "contexts" used to
                # become a set of characters; treat as corrupt.
                # Round-4 minor: non-string ENTRIES were accepted
                # too and polluted every later comparison.
                raise TypeError("contexts cache is not a list"
                                " of strings")
            cached = set(entry["contexts"])
            age = (store_mod.parse_ts(now)
                   - store_mod.parse_ts(entry["at"])).total_seconds()
            if age < REQUIRED_TTL_SECONDS:
                return cached
        except (ValueError, KeyError, TypeError):
            cached = None
    if not cap_exempt and _cap_reached(store, now):
        # Fix M13: the protection fetch is a charged request and
        # is inside BATCH_PROJECTION; at the cap, degrade to the
        # (possibly stale) cache instead of spending past it.
        return cached
    status, data, _, _ = client.get(
        "%s/repos/%s/branches/%s/protection/required_status_checks"
        % (API, repo["full_name"], base))
    if status != 200 or not data:
        return cached
    if not isinstance(data, dict):
        # Round-5 minor: the payload shape was assumed - a
        # non-object body (a list, a string) raised
        # AttributeError on .get into the per-PR guard and
        # failed the PR's whole observation. Degrade to the
        # cache like any other unusable response.
        log.warning("protection payload for %s/%s is not an"
                    " object; using the cached contexts",
                    repo["full_name"], base)
        return cached
    # Round-4 minor: only string contexts are kept - a non-string
    # context from the payload was persisted into the cache and
    # polluted every later requiredness comparison; and the
    # value must be a LIST - a bare string became a set of
    # single characters (the N15 bug, on the fresh path).
    raw_contexts = data.get("contexts")
    contexts = {c for c in raw_contexts if isinstance(c, str)} \
        if isinstance(raw_contexts, list) else set()
    # Round-6 N6/m24: a non-iterable scalar `checks` (an int)
    # raised TypeError out of this loop; only a list is iterated.
    raw_checks = data.get("checks")
    for check in raw_checks if isinstance(raw_checks, list) else []:
        if isinstance(check, dict) \
                and isinstance(check.get("context"), str) \
                and check["context"]:
            contexts.add(check["context"])
    store.set_cursor(key, json.dumps(
        {"at": now, "contexts": sorted(contexts)}))
    return contexts


def required_checks_for(store, client, repo, base, now,
                        cap_exempt=False):
    """The one requiredness source shared by both lanes (fix M10):
    branch-protection contexts union the local gate list. When
    protection cannot be determined, the gate list alone decides;
    with neither, requiredness is undetermined (None)."""
    gate = receiver.gate_list_from_env()
    contexts = required_contexts(store, client, repo, base, now,
                                 cap_exempt=cap_exempt)
    if contexts is None:
        return gate if gate else None
    return contexts | gate


def _next_link(headers):
    link = (headers or {}).get("Link") or ""
    for part in link.split(","):
        bits = [bit.strip() for bit in part.split(";")]
        if len(bits) == 2 and bits[1] == 'rel="next"':
            return bits[0].strip("<>")
    return None


def _fetch_pages(store, client, url, list_key=None, use_etag=True,
                 cap_exempt=False, now=None, max_pages=None):
    """Fetch a (possibly paginated) list endpoint.

    Returns (ok, items, etags). items is None when the first page
    answers 304 (unchanged). etags maps page URL to its new ETag and
    is NOT persisted here — the caller persists after ingest commits
    (fix B7). ok is False on any failed page (fix B6).

    Fix M13 (round 3): every page fetch passes the admission gate
    - at the hard cap the fetch stops (ok=False) instead of
    spending past it, unless cap_exempt (stop-mode open-red
    re-checks, fix M3, whose bound is documented in the module
    docstring).

    Round-4 minor: max_pages bounds the walk when given. A
    truncated walk returns (True, items, {}) - the items fetched
    are usable, but NO etags and no pages: cursor are produced,
    so a partial list is never persisted as if it were whole.

    Round-5 minor: a truncated walk now returns ok=False WITH
    its items. ok=True hid the truncation entirely: the caller
    ingested the partial list and advanced the PR's SHA cursor
    as if the whole list had been seen, so a red living on an
    unfetched page was missed AND marked seen. Callers ingest
    the items (they are real observations) but treat the fetch
    as failed for cursor purposes.
    """
    items = []
    etags = {}
    current = url
    first = True
    pages = 0
    while current:
        if max_pages is not None and pages >= max_pages:
            log.warning("list fetch for %s truncated at %d pages"
                        " by the caller bound", url, max_pages)
            return False, items, {}
        if not cap_exempt and _cap_reached(store, now):
            log.warning("budget hard cap reached; list fetch"
                        " stopped at %s", current)
            return False, None, {}
        etag_in = None
        if first and use_etag:
            # Residual m2 (round 2): a page-1 304 must not hide
            # changes on later pages, so when the previous full
            # fetch of this list spanned more than one page the
            # first-page ETag is not sent and the list is re-read.
            try:
                known_pages = int(store.get_cursor("pages:" + url)
                                  or 1)
            except ValueError:
                known_pages = 1
            if known_pages <= 1:
                etag_in = store.get_cursor("etag:" + current)
        status, data, etag, headers = client.get(current, etag_in)
        if status == 304 and first:
            return True, None, {}
        if status == 304:
            # Round-3 minor: a 304 on a non-first page used to
            # fail the whole fetch. ETags are only sent on page 1,
            # so this is unreachable today; treat it as the end of
            # the list with the items so far rather than a failure.
            log.warning("304 on a later page of %s; treating as"
                        " end of list", url)
            return True, items, etags
        if status != 200 or data is None:
            return False, None, {}
        if etag:
            etags[current] = etag
        if list_key is None:
            page = data
        elif isinstance(data, dict):
            page = data.get(list_key) or []
        else:
            page = None
        if not isinstance(page, list):
            # Round-6 N6: a non-list page payload (an int, a
            # scalar) used to raise TypeError at items.extend,
            # outside every per-item guard, and brick the whole
            # observation. A non-list page is a failed fetch.
            log.warning("list page from %s is not a list: %r;"
                        " failing the fetch", current, page)
            return False, None, {}
        items.extend(page)
        pages += 1
        current = _next_link(headers)
        first = False
    store.set_cursor("pages:" + url, str(pages))
    return True, items, etags


def _fetch_pages_safe(store, client, url, **kwargs):
    """_fetch_pages under a guard (round-3 minor: list-level
    exceptions - a client.get that raises, e.g. a JSON decode
    error in the real client - used to abort the whole cycle,
    leaving last_poll unset so the next cycle failed identically).
    A failed list fetch degrades to the caller's fallback (the
    persisted PR list), never to a dead cycle."""
    try:
        return _fetch_pages(store, client, url, **kwargs)
    except Exception:
        log.exception("list fetch failed for %s; degrading", url)
        return False, None, {}


def _persist_etags(store, etags, now=None):
    for url, etag in etags.items():
        store.set_cursor("etag:" + url, etag)
        # Fix N12 (round 2): a companion timestamp lets the cycle
        # prune etag pairs that have been idle for a week.
        store.set_cursor("etag_at:" + url, now or store_mod.now_ts())


def _cached_views(store, repo_id):
    """Fix M-I (round 2): a corrupt cached PR-list cursor used to
    raise out of poll_cycle on every cycle until the DB was
    repaired by hand. A bad value now degrades to an empty view
    list (the next full fetch repopulates it).

    Fix S2-B1 (round 3): item shape is validated too. A list of
    non-dict items (e.g. [1, 2]) used to pass this check, reach
    _process_pr, raise on pr["number"] - and the per-PR guard's
    own log line raised again on pr.get("number"), so every cycle
    died identically and intake + tick never ran: a total driver
    stall until hand-edit. Non-dict entries (and dicts without an
    integer number) are dropped with a warning; the surviving
    views still reconcile.

    Fix M8 (round 4): the FULL view shape is validated - the
    round-3 check stopped at `number`, so a view with a missing
    or non-string sha/base passed, _process_pr raised KeyError
    (or built a nonsense URL) every cycle, the SHA cursor never
    advanced, and the PR stayed dark while pulls kept 304ing.
    A valid view is a dict with an int number and string sha
    and base, exactly what _pr_view produces."""
    raw = store.get_cursor("prs:%s" % repo_id)
    if not raw:
        return []
    try:
        views = json.loads(raw)
    except ValueError:
        log.warning("corrupt prs cursor for repo %s; ignoring",
                    repo_id)
        return []
    if not isinstance(views, list):
        log.warning("non-list prs cursor for repo %s; ignoring",
                    repo_id)
        return []
    good = []
    dropped = 0
    for view in views:
        if isinstance(view, dict) \
                and isinstance(view.get("number"), int) \
                and not isinstance(view.get("number"), bool) \
                and isinstance(view.get("sha"), str) \
                and isinstance(view.get("base"), str):
            good.append(view)
        else:
            dropped += 1
    if dropped:
        log.warning("prs cursor for repo %s: dropped %d malformed"
                    " entr%s", repo_id, dropped,
                    "y" if dropped == 1 else "ies")
    return good


def _pr_view(pr):
    # Round-5 minor: the TYPES were never validated - a numeric
    # sha or a dict base produced a view the cached-views check
    # (fix M8) would have dropped, but the fresh path carried
    # it into URL building and the SHA cursor. A valid view has
    # an int number and string sha and base; anything else is
    # malformed and loses only itself (via _pr_views).
    number = pr["number"]
    sha = pr["head"]["sha"]
    base = pr["base"]["ref"]
    if isinstance(number, bool) or not isinstance(number, int) \
            or not isinstance(sha, str) \
            or not isinstance(base, str):
        raise ValueError("malformed pulls entry: %r" % (pr,))
    return {"number": number, "sha": sha,
            "base": base, "updated_at": pr.get("updated_at")}


def _pr_views(prs):
    """Convert raw pulls-list entries to views, skipping malformed
    ones (round-3 minor: a list entry missing head/base used to
    raise KeyError out of the comprehension, abort the whole
    cycle and leave last_poll unset, so every later cycle failed
    identically). One bad entry loses only itself."""
    views = []
    for pr in prs or []:
        try:
            views.append(_pr_view(pr))
        except (KeyError, TypeError, AttributeError, ValueError):
            log.warning("skipping malformed pulls entry: %r", pr)
    return views


CLOSED_MAX_PAGES = 10
# Safety bound on total page requests in one closed walk,
# including uncharged 304 pages (fix M1/M3, round 4).
CLOSED_MAX_REQUESTS = 100


def _updated_before(pr, dt):
    """True when a closed-list entry's updated_at is strictly
    before dt, comparing parsed datetimes (round-4 minor: the
    old string compare sorted a fractional-second timestamp
    before the whole-second cursor - "...T08:00:00.123Z" <
    "...T08:00:00Z" lexicographically - so a page could stop
    early and the filter could exclude a genuinely newer
    close). An entry with no parseable updated_at is never
    "older": the walk does not stop on unknown age."""
    if not isinstance(pr, dict):
        return False
    parsed = store_mod._parse_iso(pr.get("updated_at") or "")
    return parsed is not None and parsed < dt


def _at_or_after(text, dt):
    """Parsed-datetime >= for the closed-PR filter (round-4
    minor, same string-compare class as _updated_before)."""
    if dt is None:
        return False
    parsed = store_mod._parse_iso(text or "")
    return parsed is not None and parsed >= dt


def _constructed_next_page(url):
    """The next page URL for a paginated list URL (fix M-D,
    round 5). GitHub sends no Link header on a 304 response
    (verified live against api.github.com on 2026-12-06: the
    conditional GET answered 304 with an ETag and rate-limit
    headers only), so after a 304 the walk constructs the next
    page from the current URL instead of trusting the missing
    header. Returns None when the URL carries a page parameter
    that does not parse."""
    parts = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(parts.query)
    out = []
    seen = False
    for key, value in pairs:
        if key == "page":
            seen = True
            try:
                page = int(value)
            except ValueError:
                return None
            out.append((key, str(page + 1)))
        else:
            out.append((key, value))
    if not seen:
        out.append(("page", "2"))
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path,
         urllib.parse.urlencode(out), parts.fragment))


def _fetch_closed_pages(store, client, url, last_poll, now=None):
    """Bounded closed-PR walk (coordinator ruling 2026-12-06, fix
    round 3 - replaces the round-2 M-H bound).

    GitHub's GET /pulls accepts no `since` parameter: the round-2
    code appended &since=<last_poll>, which the API silently
    ignores, so every cycle still paged the entire closed history
    (and the old test routed on the exact since URL, testing
    intent, not the API). The real bound uses the sort order: the
    list is updated-desc, so the walk stops as soon as one full
    page is entirely older than the last_poll cursor - every
    later page is older still. A hard page cap bounds even the
    first cycle, which has no cursor (round-3 minor: first-cycle
    closed pages were uncapped). Every 200 page is a charged
    request, counted by the client as usual.

    Round-4 hardening (fixes M1, M3):
    - Every page passes the budget admission gate before it is
      fetched. The round-3 walk checked the cap once before
      starting and could then spend CLOSED_MAX_PAGES past it,
      falsifying the documented bound.
    - Each page URL carries its own ETag, persisted by the
      caller after ingest like every other lane; the walk used
      to discard ETags and pay full price every cycle. A 304
      page is uncharged and was already reconciled when it last
      changed, so it contributes no items, does not consume the
      page budget, and the walk follows its next link when the
      response offers one.

    Round-5 hardening (fixes B1, M-D, M-J):
    - A failed or cap-gated walk returns NO etags. The round-4
      walk handed back the pages fetched before the failure;
      the caller persisted them, the next cycle's conditional
      GET 304ed on exactly those pages, and the walk ended
      "complete" without ever re-fetching the page the red sat
      on - the closed red was never reconciled.
    - A 304 carries no items and (verified live, see
      _constructed_next_page) no Link header, so it cannot
      prove the list ends here. The walk pages onward with a
      constructed next-page URL; only a 200 page can end it.
    - Leaving the loop with pages still on offer (the requests
      cap, or a next page that cannot be constructed) is a
      truncation, never a complete walk, so the caller's
      cursor does not jump past unvisited pages.

    Round-6 n2 (documented cost, accepted): an all-304 closed
    history longer than the requests cap repeats up to 100
    UNCHARGED conditional requests every cycle and never
    advances last_poll - the walk cannot prove completeness
    from 304s alone (a 304 carries no Link header), so the
    cursor correctly stays put. The cost is wall-clock only:
    304s are uncharged, and the updated-desc order surfaces
    any real change on the earliest pages.

    Returns a dict: ok (False on a failed page or a refused
    gate - the caller then skips closed reconciliation AND
    leaves last_poll untouched, fix M2), items, etags,
    truncated (the walk stopped while more pages were on
    offer), oldest (the oldest updated_at visited - the fix
    M3 cursor candidate)."""
    result = {"ok": False, "items": None, "etags": {},
              "truncated": False, "oldest": None}
    items = []
    current = url
    fetched = 0
    requests = 0
    exhausted = False  # a 200 page proved the list ended
    last_poll_dt = store_mod._parse_iso(last_poll) if last_poll \
        else None
    while current and fetched < CLOSED_MAX_PAGES \
            and requests < CLOSED_MAX_REQUESTS:
        if _cap_reached(store, now):
            log.warning("budget hard cap reached; closed-PR walk"
                        " stopped at %s", current)
            result["etags"] = {}
            return result
        status, data, etag, headers = client.get(
            current, store.get_cursor("etag:" + current))
        requests += 1
        if status == 304:
            nxt = _next_link(headers) \
                or _constructed_next_page(current)
            if nxt is None:
                result["truncated"] = True
                current = None
            else:
                current = nxt
            continue
        if status != 200 or not isinstance(data, list):
            result["etags"] = {}
            return result
        if etag:
            result["etags"][current] = etag
        items.extend(data)
        fetched += 1
        if last_poll_dt is not None and data and all(
                _updated_before(pr, last_poll_dt) for pr in data):
            current = None  # a full page older than the cursor
            exhausted = True
        else:
            current = _next_link(headers)
            if current is None:
                exhausted = True
            elif fetched >= CLOSED_MAX_PAGES:
                result["truncated"] = True
    if not exhausted:
        result["truncated"] = True
    result["ok"] = True
    result["items"] = items
    stamps = [pr.get("updated_at") for pr in items
              if isinstance(pr, dict)
              and store_mod._parse_iso(pr.get("updated_at") or "")
              is not None]
    if stamps:
        result["oldest"] = min(
            stamps, key=lambda s: store_mod._parse_iso(s))
    return result


def _fetch_pr_events(store, client, repo, pr, cap_exempt=False,
                     now=None):
    """Conditionally fetch check-runs, workflow runs and the combined
    status for one PR (fix M2). Returns (ok, events, pending_etags);
    ok is False when any observation failed (fix B6)."""
    full = repo["full_name"]
    number = pr["number"]
    sha = pr["sha"]
    ok = True
    events = []
    pending = {}

    def convert(fn, items, what):
        # Round-5 M-I: one malformed item in a list used to
        # raise out of the comprehension and brick the PR's
        # whole observation for the cycle (every event lost,
        # the SHA cursor never advanced). Items convert one by
        # one now; a bad item loses only itself.
        out = []
        for item in items or []:
            try:
                out.append(fn(item))
            except Exception:
                log.warning("skipping malformed %s item: %r",
                            what, item)
        return out

    # Round-4 minor: cap-exempt (stop-mode) fetches are bounded
    # to 3 pages per list - they used to paginate without any
    # bound, which made the module docstring's stop-mode bound
    # false. Truncation yields usable items but no etags.
    page_bound = 3 if cap_exempt else None
    good, crs, etags = _fetch_pages(
        store, client, "%s/repos/%s/commits/%s/check-runs?per_page=100"
        % (API, full, sha), "check_runs",
        cap_exempt=cap_exempt, now=now, max_pages=page_bound)
    pending.update(etags)
    if not good:
        ok = False
    if crs is not None:
        # Round-5 minor: items from a truncated fetch are
        # ingested (real observations) even though the fetch
        # counts as failed for cursor purposes - the old elif
        # discarded them together with the failure.
        events += convert(
            lambda cr: check_run_event(repo, number, cr), crs,
            "check-runs")
    good, wrs, etags = _fetch_pages(
        store, client, "%s/repos/%s/actions/runs?head_sha=%s&per_page=100"
        % (API, full, sha), "workflow_runs",
        cap_exempt=cap_exempt, now=now, max_pages=page_bound)
    pending.update(etags)
    if not good:
        ok = False
    if wrs is not None:
        events += convert(
            lambda wr: workflow_run_event(repo, number, wr), wrs,
            "workflow-runs")
    url = "%s/repos/%s/commits/%s/status" % (API, full, sha)
    if not cap_exempt and _cap_reached(store, now):
        # Round-5 M-E: the combined-status fetch was the one
        # charged request in the per-PR batch with NO admission
        # gate - it spent at and past the cap for non-exempt
        # PRs. It is gated like every other request now; a
        # refusal fails the observation, so the SHA cursor does
        # not advance on a partial look.
        log.warning("budget hard cap reached; status fetch"
                    " refused for %s PR %s", full, number)
        ok = False
    else:
        status, data, etag, _ = client.get(
            url, store.get_cursor("etag:" + url))
        if status == 200 and isinstance(data, dict) and data:
            if etag:
                pending[url] = etag
            statuses = data.get("statuses", [])
            if not isinstance(statuses, list):
                # Round-6 N6: a non-list statuses CONTAINER
                # (e.g. an int) raised TypeError at the convert
                # loop's iteration itself - outside M-I's
                # per-item guard - and lost every event of the
                # PR for the cycle. The leg degrades alone,
                # with a warning; the other legs still count.
                log.warning("statuses for %s PR %s is not a"
                            " list: %r; skipping that leg",
                            full, number, statuses)
                statuses = []
            events += convert(
                lambda s: status_event(repo, number, sha, s),
                statuses, "statuses")
        elif status != 304:
            ok = False
    return ok, events, pending


def _process_pr(store, client, repo, repo_view, pr, now,
                registration, summary):
    """Observe and ingest one PR (fix RB1, round 2: called under
    a per-PR guard in poll_cycle, so one bad PR or event can
    never kill the cycle or crash-loop the poller). Returns
    "skipped" when the budget gate declined to observe the PR
    at all, "processed" otherwise (round-6 N1)."""
    number = pr["number"]
    sha_key = "pr_sha:%s:%s" % (repo["id"], number)
    changed = store.get_cursor(sha_key) != pr["sha"]
    has_open = store.has_open_incident(repo["id"], number)
    # Fix B4: the projection is re-checked before every PR
    # batch and enforced mid-cycle.
    state = budget_state(store, now, BATCH_PROJECTION)
    summary["budget"] = state
    if state == "stop" and not has_open:
        # Round-6 N1: a budget SKIP is reported to the caller
        # like a failure - the round-5 B2 floor only counted
        # failed_prs, so a closed PR skipped here (unchanged
        # SHA, no open incident yet: the very case the closed
        # walk exists to catch) was stranded when last_poll
        # advanced past it, silently and permanently.
        return "skipped"  # stop degrades to open-red-only (fix M3)
    if state == "restricted" and not changed and not has_open:
        return "skipped"
    # Fix M13: an already-open red is re-checked even at the cap
    # (fix M3); everything else passes the admission gate.
    required = required_checks_for(store, client, repo_view,
                                   pr["base"], now,
                                   cap_exempt=has_open)
    good, events, pending = _fetch_pr_events(
        store, client, repo_view, pr, cap_exempt=has_open, now=now)
    # Oldest first, so a green cannot be forgotten before its
    # red inside one cycle (minor fix). Round-5 minor: the sort
    # compares PARSED timestamps - the old string key sorted a
    # fractional-second stamp before an earlier whole-second
    # one ("...00.500Z" < "...00Z" lexicographically), the
    # same string-compare class fixed in the closed walk.
    events.sort(key=lambda e: store_mod._parse_iso(
        e.get("red_at") or "")
        or datetime.min.replace(tzinfo=timezone.utc))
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
    if good:
        # Fix B6/B7: cursors and ETags advance only after a
        # successful observation + ingest of this PR.
        store.set_cursor(sha_key, pr["sha"])
        _persist_etags(store, pending, now)
    else:
        summary["failed_prs"] += 1
    return "processed"


def poll_cycle(store, client, repos, now, registration=None, clock=None):
    """One reconciliation cycle. repos: [{'id': int, 'full_name': str}].

    clock, when given, is a zero-arg callable returning the cycle end
    timestamp (tests use it to simulate a slow cycle, fix M19). It is
    a test seam only: production measures the real wall clock
    (fix M-D, round 2 - with clock=None the old code set the end
    equal to the start, so the M19 investigation could never fire
    in production).
    """
    now = store_mod.coerce_ts(now)
    start_dt = store_mod.parse_ts(now)
    summary = {"budget": budget_state(store, now, BATCH_PROJECTION),
               "requests": 0, "charged": 0, "created": 0, "duplicates": 0,
               "greens": 0, "ignored": 0, "failed_prs": 0,
               "investigation": False}
    start_calls = client.calls
    charged_before = store.count_requests_total()
    for repo in repos:
        full = repo["full_name"]
        repo_view = {"id": repo["id"], "full_name": full}
        pulls_etags = {}
        closed_etags = {}
        closed_offered = {}
        last_poll_dt = None
        new_last_poll = None  # fix M2: set only on a completed walk
        if summary["budget"] == "stop":
            # Stop mode spends nothing on list fetches; it degrades
            # to open-red-only checking over the persisted PR list.
            views = _cached_views(store, repo["id"])
        else:
            ok, prs, pulls_etags = _fetch_pages_safe(
                store, client, "%s/repos/%s/pulls?state=open&per_page=100"
                % (API, full), now=now)
            if ok and prs is not None:
                views = _pr_views(prs)
                store.set_cursor("prs:%s" % repo["id"], json.dumps(views))
            else:
                # Fix B1: a 304 (or a failed list fetch) never skips
                # the repo; reconcile the persisted PR list instead.
                views = _cached_views(store, repo["id"])
                if ok and prs is None and not views:
                    # Legacy state (pre-fix databases): an ETag was
                    # persisted but the PR list never was, so a 304
                    # would reconcile nothing forever. One
                    # unconditional fetch restores the list.
                    ok2, prs2, etags2 = _fetch_pages_safe(
                        store, client,
                        "%s/repos/%s/pulls?state=open&per_page=100"
                        % (API, full), use_etag=False, now=now)
                    if ok2 and prs2 is not None:
                        views = _pr_views(prs2)
                        store.set_cursor("prs:%s" % repo["id"],
                                         json.dumps(views))
                        pulls_etags.update(etags2)
            last_poll = store.get_cursor("last_poll:%s" % repo["id"])
            last_poll_dt = store_mod._parse_iso(last_poll) \
                if last_poll else None
            # Fix M-H (round 3, coordinator ruling): the closed
            # walk is bounded by the updated-desc stop rule plus a
            # hard page cap - see _fetch_closed_pages. (The round-2
            # since=last_poll parameter does not exist on GET
            # /pulls and was silently ignored.) On the first cycle
            # there is no baseline, so a closed PR is reconciled
            # only when it carries an open incident.
            closed_url = ("%s/repos/%s/pulls?state=closed&sort=updated"
                          "&direction=desc&per_page=100" % (API, full))
            walk = {"ok": False, "items": None, "etags": {},
                    "truncated": False, "oldest": None}
            if _cap_reached(store, now):
                # Fix M13: the closed walk is charged work; at the
                # cap it is skipped, not spent past the cap.
                log.warning("budget hard cap reached; closed-PR"
                            " walk skipped for %s", full)
            else:
                try:
                    walk = _fetch_closed_pages(
                        store, client, closed_url, last_poll, now)
                except Exception:
                    log.exception("closed-PR walk failed for %s;"
                                  " skipping it this cycle", full)
            closed_etags.update(walk["etags"])
            if walk["ok"] and walk["items"]:
                open_numbers = {view["number"] for view in views}
                for view in _pr_views(walk["items"]):
                    if view["number"] in open_numbers:
                        continue
                    if store.has_open_incident(repo["id"],
                                                view["number"]) \
                            or _at_or_after(view.get("updated_at"),
                                            last_poll_dt):
                        views.append(view)
                        closed_offered[view["number"]] = \
                            view.get("updated_at")
            # Fix M2/M3 (round 4): last_poll means "closed PRs
            # updated after this were reconciled", so it advances
            # ONLY when the closed walk actually ran successfully
            # - never in stop mode, never on a skipped or failed
            # walk (a red on a PR that closed during such a window
            # used to fall behind the cursor and never reconcile).
            # When the walk truncated at the page cap, the cursor
            # advances only to the oldest updated_at actually
            # visited, so the unvisited tail stays ahead of the
            # cursor and is re-walked as the churn subsides. A
            # truncated walk that visited no timestamped page at
            # all (round 5, fix M-J: an all-304 walk cut by the
            # requests cap) leaves the cursor untouched.
            if walk["ok"]:
                if walk["truncated"]:
                    if walk["oldest"]:
                        oldest_dt = store_mod._parse_iso(
                            walk["oldest"])
                        if last_poll_dt is None \
                                or (oldest_dt is not None
                                    and oldest_dt > last_poll_dt):
                            new_last_poll = walk["oldest"]
                        else:
                            new_last_poll = last_poll
                else:
                    new_last_poll = now
        closed_failed_floor = None  # fix B2 (round 5), below
        for pr in views:
            failed_before = summary["failed_prs"]
            outcome = None
            try:
                outcome = _process_pr(store, client, repo, repo_view,
                                      pr, now, registration, summary)
            except Exception:
                # Fix S2-B1 (round 3): the log line itself must be
                # shape-safe - pr.get("number") on a non-dict view
                # raised again inside the guard and killed the
                # cycle the guard existed to protect.
                log.exception("poll cycle: PR %s in %s failed,"
                              " continuing",
                              pr.get("number")
                              if isinstance(pr, dict) else pr, full)
                summary["failed_prs"] += 1
            # Round-6 N1: a budget SKIP of a closed-offered PR
            # engages the same floor as a failure - the PR was
            # offered by the walk but never actually observed,
            # whatever the reason, so the cursor must not
            # advance past it and the cycle's closed ETags are
            # dropped below.
            if (summary["failed_prs"] > failed_before
                    or outcome == "skipped") \
                    and isinstance(pr, dict) \
                    and pr.get("number") in closed_offered:
                stamp = store_mod._parse_iso(
                    closed_offered[pr["number"]] or "")
                if stamp is not None and (
                        closed_failed_floor is None
                        or stamp < closed_failed_floor):
                    closed_failed_floor = stamp
        if closed_failed_floor is not None:
            # Fix B2 (round 5): a transient per-PR failure on a
            # closed PR used to strand it permanently - the walk
            # had succeeded, so last_poll advanced past the PR's
            # updated_at and its page ETag persisted, and no later
            # cycle ever offered it again. The cursor now stops
            # at the earliest failed closed PR, and this cycle's
            # closed ETags are dropped, so the next cycle
            # re-fetches the pages and retries the PR.
            # Round-6 N1: the floor is driven by failures AND by
            # budget skips (see the loop above) - a designed skip
            # strands the PR in exactly the same way.
            closed_etags = {}
            if new_last_poll is not None:
                floor_dt = closed_failed_floor
                if last_poll_dt is not None \
                        and floor_dt < last_poll_dt:
                    floor_dt = last_poll_dt
                new_dt = store_mod._parse_iso(new_last_poll)
                if new_dt is not None and floor_dt < new_dt:
                    new_last_poll = store_mod.fmt_ts(floor_dt)
        _persist_etags(store, pulls_etags, now)
        _persist_etags(store, closed_etags, now)
        if new_last_poll is not None:
            store.set_cursor("last_poll:%s" % repo["id"],
                             new_last_poll)
    # Fix N12 (round 2): prune week-idle etag pairs and month-old
    # history of closed incidents, so the cursor and history tables
    # stop growing without bound.
    etag_cutoff = store_mod.fmt_ts(
        store_mod.parse_ts(now) - timedelta(days=7))
    for key, at in store.cursor_items("etag_at:"):
        if at < etag_cutoff:
            store.delete_cursor(key)
            store.delete_cursor("etag:" + key[len("etag_at:"):])
    store.prune_history(store_mod.fmt_ts(
        store_mod.parse_ts(now) - timedelta(days=30)))
    summary["requests"] = client.calls - start_calls
    summary["charged"] = store.count_requests_total() - charged_before
    end_dt = store_mod.parse_ts(clock()) if clock \
        else datetime.now(timezone.utc)
    for repo in repos:
        store.set_cursor(
            "last_cycle:%s" % repo["id"],
            json.dumps({"at": now, "requests": summary["requests"],
                        "charged": summary["charged"]}))
    if (end_dt - start_dt).total_seconds() > MAX_CYCLE_SECONDS:
        # Fix M19: an unfinished-in-10-minutes cycle opens an
        # investigation carrying the missing hour range.
        for repo in repos:
            store.add_investigation(
                repo["id"], store_mod.fmt_ts(end_dt), now,
                store_mod.fmt_ts(end_dt),
                "cycle exceeded %ds" % MAX_CYCLE_SECONDS)
        summary["investigation"] = True
    store.prune_rate_log(store_mod.fmt_ts(
        start_dt - timedelta(seconds=2 * WINDOW_SECONDS)))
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
    parser.add_argument("--bridge-outbox", default=None,
                        help="bridge outbox JSONL (default: next to the db)")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    # Round-4 minor: resolve symlinks once so the db, its lock
    # and the default outbox all name the same real files.
    args.db = os.path.realpath(args.db)
    logging.basicConfig(level=logging.INFO)
    # Fix M10 (round 4): --repo specs are validated HERE, where
    # argparse owns CLI-shape errors - a malformed spec used to
    # pass parsing and raise an uncaught ValueError from int()
    # below, killing the driver with a traceback.
    repos = []
    for spec in args.repo:
        repo_id, sep, full = spec.partition("=")
        try:
            repo_id = int(repo_id)
        except ValueError:
            repo_id = None
        if not sep or repo_id is None or not full:
            parser.error("--repo must be ID=owner/name, got %r"
                         % spec)
        repos.append({"id": repo_id, "full_name": full})
    if args.interval <= 0:
        # Round-5 minor: a zero/negative interval was accepted
        # silently and busy-looped the driver (or crashed
        # time.sleep). argparse owns CLI-shape errors.
        parser.error("--interval must be positive")
    # Fix M10 (round 4): the token check used to return 2 BEFORE
    # the store, lock, registration and engine were even built,
    # so a token-less run did NO local work at all - no outbox
    # intake, no tick - although neither needs the network. The
    # check now happens after one intake + tick pass (below).
    token = get_token()
    # Round-3 minor: a bare --db filename has dirname "" and
    # makedirs("") raised; only create a directory when named.
    _db_dir = os.path.dirname(args.db)
    if _db_dir:
        os.makedirs(_db_dir, exist_ok=True)
    # Fix M5: single-writer discipline — one poller/driver process
    # owns the store file; a second one refuses to start.
    # Round-6 m23: the lock is store.acquire_driver_lock -
    # sidecar flock plus an inode-keyed flock on the DB file
    # itself, so a hardlink/bind-mount alias cannot run a
    # second driver on the same store.
    lock_handle = store_mod.acquire_driver_lock(args.db)
    if lock_handle is None:
        # Round-4 minors: diagnostics go to stderr (as in
        # engine.main) and the exit code matches engine.main's
        # lock refusal (3).
        print("another gate-signal poller holds %s.lock; exiting"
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
    client = GitHubClient(store, token) if token else None
    registration = registration_mod.default_registration()
    if isinstance(registration, registration_mod.NullRegistrationSource):
        print("WARNING: no registration source configured (env"
              " GATE_SIGNAL_REGISTRATION_FILE); incidents will be"
              " recorded but UNDELIVERABLE (fix RB2)",
              file=sys.stderr)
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
    eng = engine_mod.Engine(store, registration=registration)
    outbox = args.bridge_outbox or str(
        Path(args.db).parent / "bridge-outbox.jsonl")
    # Round-5 minor: an explicitly passed --bridge-outbox is
    # realpath-resolved like the db - it used to bypass it, so
    # the same file could be named two ways.
    outbox = os.path.realpath(outbox)
    while True:
        # Fix M-B (round 2): each cycle step is contained - a failed
        # cycle, intake or tick is logged and the driver lives on;
        # the old loop died on the first exception anywhere.
        summary = None
        if client is not None:
            try:
                summary = poll_cycle(store, client, repos,
                                     store_mod.now_ts(), registration)
            except Exception:
                log.exception("poll cycle failed, driver continuing")
        poll_failed = summary is None
        # Fix M6 (round 3): intake + tick run even when the poll
        # failed. They used to sit inside `if summary is not None`,
        # so every failed cycle skipped the tick - and the tick
        # needs no network. During an outage that stalled the
        # escalation ladder and delayed outbox ACKs a full interval
        # past the 60s bar.
        intake_failed = False
        try:
            intake = engine_mod.consume_bridge_outbox(
                store, outbox, registration)
        except Exception:
            log.exception("bridge intake failed, continuing")
            intake = {"acks": 0, "receipts": 0, "acks_rejected": 0,
                      "provisional_transitioned": 0,
                      "resolved_from_unresolved": 0, "unresolved_total": 0}
            intake_failed = True
        # Fix M9 (round 4): a failed tick is a failure - the old
        # code defaulted tick_actions to 0 and --once returned 0,
        # so a supervisor saw success while the escalation
        # ladder was down.
        tick_failed = False
        try:
            tick_actions = len(eng.tick())
        except Exception:
            log.exception("escalation tick failed, continuing")
            tick_actions = 0
            tick_failed = True
        if poll_failed:
            # Fix M9 (round 4): a summary is printed on EVERY
            # pass, poll failure included - the old code printed
            # nothing when the cycle raised, so the one run a
            # supervisor inspects had no machine-readable record.
            # Round-5 minor: the no-token path is not a poll
            # ERROR - it is a deliberate skip, and the summary
            # says so (with the budget state) instead of
            # mislabeling it poll_error.
            if client is None:
                summary = {
                    "poll_skipped": "no token",
                    "budget": budget_state(store, store_mod.now_ts(),
                                           BATCH_PROJECTION)}
            else:
                summary = {"poll_error": True}
        summary["intake"] = intake
        summary["tick_actions"] = tick_actions
        # Round-3 minor: undeliverable firings are counted in
        # the summary, not only in the log.
        # Round-5 minor: on a tick FAILURE the count is the
        # previous tick's stale value - report None (unknown),
        # never a stale number dressed as current.
        summary["undeliverable"] = None if tick_failed \
            else eng.last_undeliverable
        print(json.dumps(summary))
        if not token:
            print("UNVERIFIED live polling: no GITHUB_TOKEN/"
                  "GH_TOKEN and `gh auth token` yielded nothing;"
                  " ran intake + tick once, polling skipped",
                  file=sys.stderr)
            lock_handle.close()
            return 2
        if args.once:
            # Round-3 minor: an intake failure is a failure - the
            # old code defaulted the intake summary and returned 0
            # while ACK intake was broken, so a supervisor saw
            # success.
            lock_handle.close()
            return 0 if not poll_failed and not intake_failed \
                and not tick_failed else 1
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
