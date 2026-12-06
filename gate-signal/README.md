# gate-signal relay core

Receiver core for gate-failure wakeups (Astra three-goals plan, G1):
detects required-check reds on open PRs, records them durably,
escalates on a 30/60/120/300s ladder until the PR author ACKs, and
reconciles from the GitHub API so no red is lost between lanes.
Stdlib only. The chat leg itself is momo's bridge; this package
never talks to chat — it emits actions through a sender callable
(default: an fsynced JSONL outbox next to the database).

## Modules

- `store.py` — one SQLite file (runtime path only, never in git):
  incidents with the draft G1.1 identity and dedupe, the
  five-condition ACK rule, takeover events, delivery/ACK logs,
  cursors, investigations, and the charged-request log.
- `receiver.py` — webhook lane. Thin wrapper over the shared
  `ingest()`: HMAC-SHA256 verified, durable write before the 200.
- `poller.py` — reconciliation lane and production driver. Every
  cycle: reconcile all open (and just-closed) PRs, consume the
  bridge outbox, run the escalation tick.
- `engine.py` — the escalation ladder plus the bridge intake and
  the notice consumer; also runnable standalone.
- `registration.py` — the registration-source interface (fix round
  2, ruling B2): incident creation asks it for the PR author's
  `author` + `target_chat`. Ships a null implementation and a
  JSON-file implementation; the fleet-local source is supplied by
  momo's bridge from local config, never hardcoded here.

## Running

Webhook receiver (fails closed without a secret):

```
GATE_SIGNAL_WEBHOOK_SECRET=... \
GATE_SIGNAL_REQUIRED_CHECKS=arch-guard \
python3 receiver.py --db ~/workspace/gate-signal-relay/data/relay.db --port 8787
```

The secret comes from `GATE_SIGNAL_WEBHOOK_SECRET` or a laptop-local
JSON config (`--config`, `{"webhook_secret": "..."}`), never from
git. With no secret configured the handler refuses every delivery
(503). Requiredness for the webhook lane is the
`GATE_SIGNAL_REQUIRED_CHECKS` list unioned with the required
contexts the poller persists per repo (fix M-J); with neither
available it starts loudly and creates zero incidents.

Poller / driver (takes an flock on `<db>.lock`; a second instance
refuses to start):

```
python3 poller.py --db ~/workspace/gate-signal-relay/data/relay.db \
  --repo 1411568962=phamTuan207/computer-use-wayland --interval 300
```

Standalone escalation driver and the takeover event:

```
python3 engine.py --db ~/workspace/gate-signal-relay/data/relay.db --interval 5
python3 engine.py --db ... --takeover <incident-id> --by <coordinator>
```

`GATE_SIGNAL_COORDINATOR_CHAT` / `GATE_SIGNAL_ONCALL_CHAT` set the
escalation targets carried on escalate/takeover/backup actions.
Escalation stages are addressed ONLY to those chats (fix M-F):
with none configured they are undeliverable, never silently
re-targeted to the author's chat, and the engine warns loudly at
startup.

`GATE_SIGNAL_REGISTRATION_FILE` points at a JSON file mapping
`"<repo_id>:<pr>"` to `{"author": ..., "target_chat": ...}` (the
generic stand-in for the bridge's local config). With no
registration source configured, both entry points warn loudly:
incidents are still recorded, but undeliverable (fix RB2) — the
sender is never called for them, `sent_at` is never stamped, the
ladder keeps advancing internally, and each firing is recorded
with an `undeliverable` delivery detail.

Driver mutual exclusion (fix M-C): exactly one ticking driver may
run — `poller.py` and standalone `engine.py` take the same flock
on `<db>.lock`; the webhook receiver never ticks.

## Rules baked in

- Escalation clock anchor is relay receipt time (`detected_at`),
  per coordinator ruling 2026-12-06; `red_at` only starts the
  red-to-ACK measurement.
- Budget guard counts charged requests only, verified against
  `X-RateLimit-Remaining` (ruling 2026-12-06): 900 charged/hour is
  a work-ADMISSION cap (fix M13, round 3) - admission is checked
  before every list request, every PR batch and the single
  status fetch (the status fetch was the last ungated one until
  round 5, fix M-E), and admitted work
  may finish past 900 by at most one batch projection (4 charged
  requests, protection fetch included), plus the stop-mode
  open-red re-checks (at most 8 charged requests per open PR per
  cycle: the protection fetch, up to 3 pages each for check-runs
  and workflow runs, and the single status fetch). Stop mode
  degrades to open-red-only, never to blindness.
- The closed-PR walk (ruling 2026-12-06) reads
  `pulls?state=closed&sort=updated&direction=desc`, stops after
  the first page entirely older than the last poll, and is
  hard-capped at 10 pages per repo per cycle. (GitHub's
  `GET /pulls` has no `since` parameter; the round-2 `&since=`
  was silently ignored.) Every page passes the budget admission
  gate and carries a per-page ETag, like every other list
  (fix round 4). The `last_poll` cursor advances only when the
  walk actually ran: never on a skipped or failed walk, and on
  a walk truncated at the page cap only to the oldest
  `updated_at` actually visited, so unvisited closed PRs are
  re-walked instead of stranded behind the cursor.
- Registration (ruling 2026-12-06): a configured registration
  file that is missing or malformed fails loud at startup and
  per entry - one malformed entry loses only its own PR's
  registration. Registration re-resolves at delivery time, so a
  late registration heals an open incident and a reassignment
  revokes the former author's ACK power. A blank chat target is
  undeliverable. Caveat: the registration source is chosen once
  at process start - a driver started with NO registration file
  configured (the null source) keeps using the null source even
  if the file appears later; restart the driver to pick it up.
  (A configured file that is deleted or corrupted behaves the
  opposite way on purpose: its registrations revoke at the next
  lookup until the file loads cleanly again.)
- A cycle that cannot finish in 10 minutes opens an investigation
  row with the missing hour range.
- Send semantics (fix M-G, round 2): a delivery row records a
  SUCCESSFUL send only. The sender runs first; on failure a
  `<stage>_failed` audit row is written, the stage does not
  advance, `sent_at` is not stamped, and the firing retries next
  tick. This accepts a narrow duplicate-send window (a crash
  between a successful send and its record can re-send once) in
  exchange for never losing a wake silently and never asserting a
  `sent_at` for a message that was not sent.
- A status green closes only its own provider's incidents
  (fix RB4); the bridge outbox is consumed entry-by-entry under a
  byte cursor, so one malformed line can no longer brick the
  driver (fix RB3).
- History is pruned (fix N12): etag pairs idle for a week and
  acks/deliveries of closed incidents older than 30 days are
  deleted at cycle end. Pruning `outbox.jsonl` is the bridge's
  job, not the receiver's.

## Accepted residuals (documented round 5)

Two findings from the review rounds are carried as documented
residuals, not code fixes:

- Webhook HMAC replay (round-4 minor 15): the signature check
  has no timestamp or nonce, so a captured, validly signed
  delivery can be replayed and will verify. The accepted
  mitigation is that ingest is idempotent end to end: a
  replayed red dedupes to the existing incident (no second
  obligation), a replayed green re-runs the same conditional
  close, and ACKs are first-wins. A replay therefore cannot
  create work, only re-confirm it. Closing the hole properly
  needs a delivery-id/nonce store keyed on
  `X-GitHub-Delivery`, which is bridge/deployment scope.
- check_slug collisions (round-4 minor 17): two distinct
  check names that slugify to the same gate-list entry (the
  slug is lowercase alphanumerics and dashes, truncated to 48
  chars) share one requiredness entry. The gate list is
  operator-curated and tiny, so a collision is visible at
  configuration time; requiredness fails toward treating the
  check as required for both names, never toward ignoring a
  red.

## Tests

```
python3 -m unittest discover -s tests -p 'test_gate_signal.py' -v
```

Test databases live in per-test unique directories under
`~/workspace/gate-signal-relay/test-scratch` (override the base
with `GATE_SIGNAL_TEST_SCRATCH`), never in the repo tree, so
concurrent suite runs cannot interfere.
