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
(503); with no required checks configured it starts loudly and
creates zero incidents — set the gate list.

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

## Rules baked in

- Escalation clock anchor is relay receipt time (`detected_at`),
  per coordinator ruling 2026-12-06; `red_at` only starts the
  red-to-ACK measurement.
- Budget guard counts charged requests only, verified against
  `X-RateLimit-Remaining` (ruling 2026-12-06): 900 charged/hour hard
  cap, projection-checked before every batch; stop mode degrades to
  open-red-only, never to blindness.
- A cycle that cannot finish in 10 minutes opens an investigation
  row with the missing hour range.

## Tests

```
python3 -m unittest discover -s tests -p 'test_gate_signal.py' -v
```

Test databases live under `~/workspace/gate-signal-relay/test-scratch`
(override with `GATE_SIGNAL_TEST_SCRATCH`), never in the repo tree.
