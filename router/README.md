# Capability router (step 1: pure decision functions)

Matches a task contract against agent role cards and verification receipts
and explains who may take the work, on which route, and why everyone else
may not. Pure functions only: no network, no agent calls, no dispatch.
Routing checks are not enforcement until the dispatch path calls the
router.

## Trust boundary

Role cards carry capability claims for humans to read. The router ignores
`verified_at`, `evidence_ref`, and `epoch` written in a card. Only receipts
passed in by the caller count. A receipt counts only when the router checks
all of these: agent, capability, scope, value, epoch, model_ref when the
receipt carries one (it must equal the card model_ref), and a non-empty
verifier_id and probe_id. Store integrity is the caller verifier
responsibility: the receipt store is only as trustworthy as the caller's
local verifier, which must live outside any agent-writable tree. Self-filled
card timestamps are `unknown`, never eligible.

## Inputs

- Role card: Markdown with YAML frontmatter. Router reads `agent_id`
  (legacy `name` maps to it), `family`, `model_ref`, `adapter_ref`,
  `capabilities`, and advisory `limits`. Cards without a capabilities
  block parse as zero capabilities.
- Task contract: YAML, or Markdown with a fenced yaml block whose first
  key is `schema_version`. Strict schema: unknown fields are errors.
  Requirements are `name` or `name@scope`; the default scope is the
  literal token `session`, matched exactly, never a wildcard. Scopes are
  canonicalized and must exist in the policy scope registry.
- Receipts: list of verifier records (agent, capability, scope, value,
  epoch, probe type and one-time probe id, verifier id, verified_at).
  Newest receipt wins; a newest receipt whose result is not bool True blocks. A newer `false` revokes; any other non-True result blocks the same way. Same-timestamp ties are won by the not-True receipt. A receipt dated more than 60s in the future is missing, not a revocation. A receipt is valid while
  `verified_at <= now + 60s` and `now < verified_at + 24h`, in the current
  policy epoch. Missing evidence returns `needs_verification`, distinct
  from rejection.
- Policy: current epoch, scope registry, allowed machine session kinds,
  model tiers, optional model prices, caps (effort points per 24h,
  max inflight), soft threshold, inline size limits, optional data
  recipient allowlists. Caps always come from policy, never from cards.
- Ledger: per-agent spent points (rolling 24h), reservations, inflight
  count, last assigned time, and a version number.

## Decision order

1. Contract validation (strict schema, ranges, route sanity).
2. Data recipient policy for inline routes.
3. Capability filter per route. Effective requirements are global union
   route; all must hold. First matching route in contract order wins.
4. Quality policy by phase: plan, spec, review, and grade need the high
   tier; implement prefers cheaper capable tiers, weak tier only for light
   work (difficulty 2 or below). Author and family exclusions are enforced,
   mandatory for grade tasks.
5. Budget filter: estimate is tokens x price x 1.2 against the cost cap
   minus the acceptance reserve. Missing price under a hard cap is
   `budget_unknown`, never a silent pass.
6. Capacity and load: effort points are `difficulty x ceil(minutes/15)`.
   Load ratio is (spent + reserved + task points) / cap. Soft threshold
   80 percent, hard cap 100 percent. Tie-break: lowest load ratio, lowest
   estimated cost, least recently assigned, agent id.
7. `would_reserve` simulates a reservation over the in-memory ledger with
   a version compare-and-swap contract. It trusts the decision as-is: the
   caller must re-run `eligible()` immediately before reserving, and
   `would_reserve` does not re-validate TTL, epoch, or capacity itself. It
   has no dispatch authority: without a transactional store it is racy
   across coordinators. Real reserve storage is a later step.

An empty eligible set means no dispatch, with a reason code per agent.

## Inline packages

`pack_inline` turns files into message-carried entries: logical name, byte
size, sha256, encoding, content. Hash and size are computed on raw bytes.
UTF-8 is used only when bytes round-trip exactly with no carriage returns;
everything else is base64. Logical names are labels, never paths:
traversal forms and duplicates are rejected. `verify_inline` decodes and
re-checks size and hash. Oversize packages raise `inline_too_large`.

## Run the tests

```
python3 -m unittest discover -s tests -p 'test_router.py' -v
```

## Local install data

Real rosters, receipts, machine mappings, prices, and ledgers live in the
local install, outside this repo. This repo ships schemas, the decision
functions, and fake examples under `fixtures/` only.
