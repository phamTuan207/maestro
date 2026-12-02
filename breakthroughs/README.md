# breakthroughs/: delete-or-rewrite proposals

Rules: ADR-0005 and WORKFLOW.md section 5.

A breakthrough proposal argues that something should be deleted or
rewritten rather than optimized. Optimizing things that should not
exist is worse than rewriting them. Any agent may file one.

## Flow

1. File `breakthroughs/<slug>.md` using the template below.
2. A different-family panel judges it (council protocol: blind round 0,
   narrow channel, max 2 rounds, dissent preserved).
3. The team meets and approves or rejects; dissent stays in the record.
4. Approved: enters the plan. Rejected: stays filed with reasons.
   Nothing enters the main plan by assertion.

## Proposal template

```
# <slug>: <one-line title>
Filed by: <agent + family>   Date: <ts>   Status: unfiled | filed | panel | approved | rejected

## Deletes / replaces
<exactly what goes away or is rewritten; name the current mechanism>

## Expected gain
<what improves, in numbers where possible: tokens, wall time, success
rate, error classes removed. Label estimates Inferred.>

## Cost
<build cost, migration cost, new failure modes introduced>

## Cheapest validation test
<the smallest test that could prove this wrong, with pass/fail stated
before running it>

## Fallback
<what we do if the test fails or the proposal is wrong>

## Panel verdict
<filled by the judging panel: verdict, carrying evidence, every dissent
restated and answered, revisit trigger>
```

## Worked example patterns (from the design record of this kit)

These five patterns recur in multi-agent setups; the dispositions below
are examples of the flow, not standing decisions for your project:

1. **Zero-token deterministic control plane** (replace the coordinator's
   polling loop with a script supervisor). Example disposition: DEFER
   until a shadow-mode test on identity checks proves the gain;
   keep dispatch decisions as structured data so a later swap stays
   cheap.
2. **Shared board, agents claim tasks** (delete coordinator-mediated
   dispatch). Example disposition: DEFER, bounded to the research lane;
   claim-first dispatch for implementation conflicts with tests-first
   (ADR-0003) and trades away the anti-fabrication gate.
3. **Distill the fleet into one house agent.** Example disposition:
   REJECT where no training infrastructure exists; it also destroys
   grader/test-author family independence.
4. **Elo idea-tournament for "what should not exist".** Example
   disposition: ADOPT as a small item gated by its own self-invalidating
   test (top picks must differ from a normal council's and survive their
   cheapest test, else dropped).
5. **Harness-first investment** (thin coordinator, invest in the tool
   harness). Example disposition: REJECT as standalone when the roadmap
   already contains it; adopt its evidence as supporting context.
