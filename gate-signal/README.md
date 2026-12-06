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

Poller / driver (takes the driver lock: an flock on `<db>.lock`
plus an inode-keyed flock on the DB file itself; a second instance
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
on the DB file (see store.acquire_driver_lock); the webhook
receiver never ticks.

## Rules baked in

- Escalation clock anchor is relay receipt time (`detected_at`),
  per coordinator ruling 2026-12-06; `red_at` only starts the
  red-to-ACK measurement.
- Budget guard counts charged requests only, verified against
  `X-RateLimit-Remaining` (ruling 2026-12-06): 900 charged/hour is
  a work-ADMISSION cap (fix M13, round 3) - admission is checked
  before every list request, every PR batch and the single
  status fetch (the status fetch was the last ungated one until
  round 5, fix M-E). Gated work alone never pushes the charged
  count past 900; the only overshoot is the cap-exempt stop-mode
  open-red re-check lane (at most 8 charged requests per open PR
  per cycle: the protection fetch, up to 3 pages each for
  check-runs and workflow runs, and the single status fetch).
  Stop mode degrades to open-red-only, never to blindness.
- The closed-PR walk (ruling 2026-12-06) reads
  `pulls?state=closed&sort=updated&direction=desc`, stops after
  the first page entirely older than the last poll, and is
  capped at 10 fetched (200) pages and 100 total page requests
  per repo per cycle - 304 pages do not consume the page cap,
  only the requests cap. (GitHub's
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
- Bridge receipts (round-6 N2, round-7 S2-R7-2): a receipt
  counts only against a real delivery row. One with no
  attested delivery row yet is held PENDING (coordinator
  ruling 2026-12-06: non-final skip, bounded) and re-checked
  on every consume pass: it attests as soon as its delivery
  row exists, and expires uncounted when the incident's
  ladder completes or when its pass count exceeds
  `PENDING_RECEIPT_MAX_PASSES` (20). The creating pass is
  the first counted pass, so the effective lifetime is 21
  consume passes in total (round-8 S2-R8-2; round 7's "20
  passes" phrasing understated it by the creating pass).
  Attestation is checked before ladder-completion expiry
  (round-8 S2-R8-1), and the re-check runs on every consume
  pass, including one whose outbox file is missing
  (round-8 RT8-3) and one whose outbox open fails loudly,
  e.g. the path is a directory (round-9 RT9-3: the
  re-checks run before the error propagates). While pending it is not
  proof - it satisfies no ACK gate and stamps no `sent_at`.
  The send-then-crash window (fix M-G) is why the hold
  exists: the bridge's legitimate receipt can precede the
  delivery row the crashed process never wrote, and the
  retry's re-send writes that row.
- Bridge ACKs in the same window (round-8 RT8-1): an ACK
  judged before any `sent_at` exists is not rejected for
  good either - it is held PENDING under the same bounded
  discipline (`PENDING_ACK_MAX_PASSES`, same counting, 21
  passes effective) and re-judged after the pending receipts
  on every consume pass. It is accepted only once both ACK
  gate halves hold (`sent_at` stamped AND a receipt on
  file), and expires uncounted at ladder completion or past
  the bound. Timing is judged against the delivery the ACK
  answered (round-9 RT9-1): the bar is the earlier of the
  `sent_at` stamp and the earliest attested receipt time,
  because in this window the stamp is written by the retry
  tick, wall-clock after a genuine ACK that answered the
  original send - an ACK predating BOTH is still rejected.
  An ACK whose only missing gate half is the receipt also
  pends across passes under the same discipline (round-9
  RT9-2): the within-pass deferral alone lost it when the
  receipt landed in a later pass.
- A status green closes only its own provider's incidents
  (fix RB4); the bridge outbox is consumed entry-by-entry under a
  byte cursor, so one malformed line can no longer brick the
  driver (fix RB3).
- History is pruned (fix N12): etag pairs idle for a week and
  acks/deliveries of closed incidents older than 30 days are
  deleted at cycle end. Pruning `outbox.jsonl` is the bridge's
  job, not the receiver's.

## Accepted residuals (documented round 5, corrected round 6, round-7 notes added)

One finding from the review rounds is carried as a documented
residual, not a code fix:

- Webhook HMAC replay (round-4 minor 15): the signature check
  has no timestamp or nonce, so a captured, validly signed
  delivery can be replayed and will verify. The accepted
  mitigation is that ingest is idempotent end to end: a
  replayed red dedupes to the existing incident (no second
  obligation). The residual risk is stated plainly (round-6
  correction of the round-5 wording): a replayed GREEN is not
  a mere re-confirmation - it re-runs the conditional close
  against CURRENT state, so replaying an old green after a
  new red for the same check can close a live incident.
  (ACKs do not travel the webhook channel and are not part of
  this mitigation; they are first-wins on the bridge intake.)
  Closing the hole properly needs a delivery-id/nonce store
  keyed on `X-GitHub-Delivery`, which is bridge/deployment
  scope.

Fixed in code instead (round 6, N4): check-name slug
collisions (round-4 minor 17) were carried as a residual in
round 5 on a description that did not match the code - the
slug is used only inside the incident id, never for
requiredness, and two distinct names slugifying identically
("Arch Guard!" / "arch-guard") minted the same incident id,
so the second check's red was deduped away and never
recorded. The incident id now carries a short hash of the
raw check name next to the slug, so distinct names stay
distinct, matching the store's UNIQUE constraint. (Round 7,
R7-m8: the hash segment is widened from 8 to 12 hex chars.)

Two further acceptances, recorded explicitly in round 7:

- The N6 asymmetry (round-6 fix, R7-m8): a non-list
  `statuses` payload degrades that leg only and the PR's SHA
  cursor still advances (`ok=True`), while a non-list
  check-runs page is a failed fetch (`ok=False`). For a
  closed PR whose only red lived in the statuses leg, the
  degraded cycle loses it - the same per-leg loss class
  accepted for round-5 M-I's per-item loss. Accepted as the
  stated N6 spec.
- Anchor-invisible legacy rows (R7-m5): a row whose legacy
  due the round-5 repair already overwrote no longer matches
  the round-6 N5 legacy anchor, so the anchor rule cannot
  see it. Inherent to any anchor rule; bounded and harmless -
  the overwritten due is a valid future due and nothing is
  stranded.

## Tests

```
python3 -m unittest discover -s tests -p 'test_gate_signal.py' -v
```

Test databases live in per-test unique directories under
`~/workspace/gate-signal-relay/test-scratch` (override the base
with `GATE_SIGNAL_TEST_SCRATCH`), never in the repo tree, so
concurrent suite runs cannot interfere.
