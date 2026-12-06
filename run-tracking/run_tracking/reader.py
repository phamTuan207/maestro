"""Reader: the read command and the ack command (design H12/H12b).

The read command is status-only: it displays a run across four
separate dimensions (lifecycle, timeliness, product, supervision)
and shows the ack command; it never presents the run's next step
as actionable before the ack. Its exit-code contract:

- 0: a terminal record was read (whatever its outcome)
- 1: unknown run (no request on file)
- 2: torn or conflicting evidence present
- 3: STARTING_UNCONFIRMED (registered, no started record yet)

The ack command records the receiver's ack in the ledger with its
strength label. For a named-party obligation, a self-asserted ack
is recorded but does NOT satisfy the ack duty; only a channel-bound
ack does (design Part I). The ack client retries a transient
ledger failure a bounded number of times and reports failure when
no receipt arrives.
"""

from __future__ import annotations

import time

from . import resolver
from .ledger import Conflict

EXIT_TERMINAL = 0
EXIT_UNKNOWN = 1
EXIT_TORN = 2
EXIT_STARTING_UNCONFIRMED = 3


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_run(registry, ledger, run_id, shim_path) -> tuple[dict, int]:
    """Returns (view, exit_code). The view keeps the four
    dimensions separate; no dimension is ever folded into
    another's verdict."""
    request = registry.read_request(run_id)
    if request is None:
        return {"run_id": run_id, "lifecycle": "unregistered"}, EXIT_UNKNOWN
    view = {"run_id": run_id, "request": request}
    classification = resolver.classify(registry, run_id, shim_path)
    view["supervision"] = classification["supervision"]
    t_status, terminal = registry.read_terminal(run_id)
    if t_status == "torn":
        view["lifecycle"] = "torn_terminal"
        return view, EXIT_TORN
    run_dir = registry.run_dir(run_id)
    if (run_dir / "terminal-conflict.json").exists():
        view["lifecycle"] = "terminal_conflict"
        return view, EXIT_TORN
    if t_status == "ok":
        view["lifecycle"] = "terminal"
        view["terminal"] = terminal
        view["product"] = terminal.get("products", [])
        if ledger is not None:
            view["timeliness"] = _timeliness(ledger, run_id)
        return view, EXIT_TERMINAL
    if classification["supervision"] == "intent_only":
        view["lifecycle"] = "registered"
        view["ack_command"] = f"run-ack --run-id {run_id}"
        return view, EXIT_STARTING_UNCONFIRMED
    view["lifecycle"] = classification["supervision"]
    if ledger is not None:
        view["timeliness"] = _timeliness(ledger, run_id)
    view["ack_command"] = f"run-ack --run-id {run_id}"
    return view, EXIT_STARTING_UNCONFIRMED if view["lifecycle"] == "registered" else 0


def _timeliness(ledger, run_id) -> dict:
    try:
        row = ledger.get(run_id)
    except Conflict:
        return {"state": "not_in_ledger"}
    return {
        "state": row["state"],
        "due_at": row["due_at"],
        "late_vs_original": bool(row["late_vs_original"]),
        "holder": row["holder"],
        "claim_generation": row["claim_generation"],
    }


def consume_product(ledger, run_id, path, *, reader_fn=open) -> bool:
    """Step-5 consumption check (design publish rule): the
    product is valid only if the ledger's current publish record
    names this run, the bytes read hash to the record, and the
    run is not superseded or cancelled at verification time.
    Verification binds to the read: the bytes actually read are
    hashed, and the record is re-read after the read."""
    import hashlib

    record = ledger.publish_record_for(path)
    if record is None or record["run_id"] != run_id:
        return False
    if record["state"] != "published":
        return False
    with reader_fn(path, "rb") as f:
        data = f.read()
    digest = hashlib.sha256(data).hexdigest()
    after = ledger.publish_record_for(path)
    if after != record:
        return False
    try:
        row = ledger.get(run_id)
    except Conflict:
        return False
    if row["state"] in ("superseded", "cancelled"):
        return False
    return digest == record["sha256"]


def ack(ledger, run_id, acker, *, roster, channel, named_party,
        now=None, max_attempts=3, sleep_s=0.05, event_fn=None) -> dict:
    """Record the receiver's ack. roster maps roles to names:
    {"owner": ..., "on_duty": ..., "coordinator": ...}; the acker
    must be one of them (design H19). Returns a receipt dict with
    'satisfies' saying whether this ack satisfies the ack duty.
    Retries transient failures up to max_attempts, then raises."""
    now = now or _now()
    authorized = acker in {roster.get("owner"), roster.get("on_duty"),
                           roster.get("coordinator")}
    if not authorized:
        raise Conflict(f"acker {acker} is not authorized for {run_id}"
                       " (design H19)")
    satisfies = channel == "bound" or not named_party
    record = event_fn or (
        lambda: ledger._event(run_id, now, acker, "ack",
                              {"acker": acker, "channel": channel,
                               "satisfies": satisfies})
    )
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            with ledger.db:
                record()
            return {"run_id": run_id, "acker": acker, "channel": channel,
                    "satisfies": satisfies, "attempts": attempt,
                    "recorded_at": now}
        except Exception as exc:  # transient ledger failure: retry bounded
            last_error = exc
            if attempt < max_attempts:
                time.sleep(sleep_s)
    raise Conflict(f"ack for {run_id} not recorded after"
                   f" {max_attempts} attempts: {last_error}")
