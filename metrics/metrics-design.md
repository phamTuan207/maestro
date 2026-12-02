# Metrics design

How this kit measures itself. One decision question sits above the rest:
on the same task set, does the system complete at least 90% correctly
and at least 90% cleanly, in no more wall time than the reference system,
at equal-or-better quality? Cost and parallelism come after that.

## 1. Counting units and the metric ledger

A **case** is one frozen request with an initial state, a correct end
state, a deadline, and mandatory evidence. A **run** is one assignment
of a case to a system from the initial state. Retrying a click inside a
run is an in-place fix. Re-assigning after the run ended, resetting the
environment, or starting a new solution from scratch is a rerun. A
pre-registered mid-run model switch stays in the same run. All child
costs roll up to the root case.

Freeze the assignment list before opening the cases. In each comparison
arm, N is the number of assigned cases, each contributing exactly one
first run. Abandoned cases, timeouts, unexpected refusals, missing
evidence, and missing runs all stay in the denominator. Cases whose
correct answer is a safe refusal are labeled in advance and reported as
their own group. Freeze the repair and re-grade window in advance. F is
the number of distinct cases confirmed complete inside that window,
including after repair. A zero denominator is reported as "undefined".

| Metric | Formula and scoring rule |
|---|---|
| Success rate | S/N. S counts cases meeting **all** criteria in the first run, correct target, on time, full evidence, confirmed by an independent grader. In-run self-repair counts if the contract allows it. |
| Error-free rate | E/N. E is the subset of S with no error of any kind. Errors include wrong-target actions, wrong state, rework caused by a mistake, tool/network failures, timeouts, unexpected refusals, rule violations, and conclusions without evidence. Classify the error source even when recovered. Read-only probing, by-design UI waits, and pre-labeled correct refusals are legitimate activity, not errors. |
| Seconds per case | Monotonic coordinator clock, from case hand-off to an evidence-backed result ready for grading, or to failure end. Includes start-up per test mode, queueing after hand-off, model think time, tool time, recovery, and evidence capture. Report grading-wait separately. Mean = total seconds / N, plus median and p95. For speed comparisons, a case with no correct result is charged the full shared deadline, even if it stopped early. |
| Calls per case | Total tool requests issued by the agent in first runs / N, plus median and p95. Each request in a parallel group counts once; one request containing many actions counts once. Reads, checks, errors, and retries all count. Report sub-actions, internal requests, and model calls separately. |
| Tokens per finished case | Total tokens of **all** assigned cases in the window / F. Includes planning, coordination, execution, routine checks, grading, and repair, including abandoned cases. Input + output per provider counters; record cache, image, and reasoning parts where available, never double-count sub-fields. Shared planning cost counts once per batch. Research/benchmark cost outside operations is reported separately. Missing usage is reported as coverage + Unknown, never as zero. Also report real money per model, because tokens are not equally priced across families. |
| False-done rate | D/C. C is the number of formal completion claims issued in the window, bound to case, run, and version. Duplicates of the same claim are merged. D counts claims an independent check refutes for wrong state, wrong target, or missing mandatory evidence at claim time. Record factual-wrong and missing-evidence separately. A later fix does not erase D. With U unchecked claims, publish the interval D/C to (D+U)/C plus coverage. |
| Rerun and rework rate | R/N, R = cases needing at least one new run after the first. Rework is broader: W/N, W = cases that had to repeat or repair finished work because of an error, including in-place fixes, post-BOUNCE fixes, and reruns. Also report surplus runs and cases abandoned outright. Planned repeats for noise measurement carry their own code. |
| Verdict overturn rate | O/G. One unit is the first independent verdict for one exact patch, contract, case, and evidence set. G is the number of units re-audited in a pre-chosen audit sample, O the number overturned (SHIP to BOUNCE or reverse) after independent re-check. Report both directions, coverage, and reasons. A new patch, even a rebase, needs a new verdict. Appeals outside the sample are reported separately. |
| Pushback hit rate | H/P per weekly submission cohort. P is the number of distinct challenges filed, H the number accepted with evidence, or first rejected then later proven right. Each challenge hits at most once. Show pending, insufficient-evidence, and update dates. Keep rejection reasons, revisit triggers, and response times. |

**Raw data.** Use the JSONL event log (`logging/schema.md`), joined by
trace_id, span_id, parent_span_id, brief_hash, event_id, and verified
agent identity. The assignment table adds sealed case id, arm, run,
patch, contract version, model, action lane, hand-off/end times,
deadline, error class, and artifact references. Reconcile assignment
table against log to find lost cases. Dedupe by event_id. Store only
codes and content hashes of already-sanitized artifacts. Unverified
identity blocks verdicts. Missing cost data is never defaulted to 0.

## 2. Pre-registered test setup

1. A case author independent from the implementer samples cases by the
   published target-work mix, stratified by app, difficulty, GUI vs
   CLI/API allowed, edge cases, and login state. Publish weights,
   selection method, and the population the results generalize to. Keep
   a separate development set. The coordinator holds the seed, answers,
   and the sealed-set checksum. Write the checks before the change; run
   the baseline before opening the candidate. Every case edit gets a
   reason and a new version, and both arms re-measure.
2. Each case runs with an evaluator agent in a fresh session: no
   rehearsal on the sealed set, no history, no solution, no prior
   verdicts, no implementer hints. Only the request and the product's
   normal documentation. The grader receives evidence with system labels
   hidden where feasible and checks against sealed answers. SHIP/BOUNCE
   needs a different CLI family than the author, bound to the exact
   patch. Weak models may run checks with pre-built answers. After a
   case is exposed for debugging, replace it with an equivalent sealed
   case for the next confirmation.
3. For user-facing behavior, start from search or homepage and click
   through the real UI. Record **entry, path, action, resulting state**
   in the same run. DOM or accessibility tree may locate and click
   visible controls. Deep links, direct commands to produce the result,
   internal setters, and test-only endpoints are forbidden as proof.
   Read-only destination checks may supplement evidence. Infrastructure
   checks (timeouts and the like) get their own technical tests.
4. Every conclusion carries Claim / Command / Expected / Actual /
   Verdict, one evidence-state label (Observed, Source-backed,
   User-reported, Inferred, Unknown, Contradicted), and same-run
   evidence links. Before trusting the grader, run both good samples
   and planted-fault samples (focus theft, click on stale screenshot).
   One missed mandatory fault stops the related measurement.

**The 90% bar.** One fixed confirmation batch of 200 independent cases
drawn at random from the locked target mix. Report x/N and two-sided
95% Wilson intervals per rate. To claim both rates at 90% jointly,
require the one-sided 97.5% lower bound of each rate to reach 0.90
(Bonferroni correction, z = 1.96). At 200 cases, 189/200 has a lower
bound around 90.4%; 188/200 only around 89.8%. 18/20 observes 90% but
its lower bound is around 69.9%. A margin near 3 percentage points
around 90% needs roughly 385 independent cases (1.96^2 x 0.9 x 0.1 /
0.03^2). Sample size does not guarantee passing.

The same scenario with renamed entities, many seeds in one session, or
many runs on one machine can correlate. With clustered designs,
resample whole scenario/session clusters, keep system pairing and
stratum weights, and build intervals from the corresponding quantiles.
Estimate variance from a pilot batch, then increase independent
clusters before locking sample size. Never apply the 189/200 threshold
mechanically to weighted or clustered samples. Weekly numbers are for
monitoring. Decide only at pre-registered milestones; never stop early
because a number just crossed. A subgroup without enough sample reports
its own uncertainty.

**Sampling tiers (never substituted for each other).**

- **Tier C (certifies the 90% claim):** 200 fresh independent sealed
  cases from the locked target mix, stratified, fresh-session
  evaluators. Accrue in batches of 50 (50/100/150/200); intermediate
  milestones report x/N and Wilson intervals only; the claim is made
  once, at N=200. If the lower bound still cuts 0.90 at 200, extend in
  batches of 100 to a maximum of 385; still cutting at 385 means "not
  confirmed", never a smaller sample. Clustered cases resample whole
  clusters and report effective N.
- **Tier 2 (development / paired lane comparison):** 120 cases per
  lane (for example 12 scenario families x 10 seeds). Seeds in one
  family correlate, so the effective independent unit is closer to 12
  families than 120 cases. This tier supports release gates and paired
  intervals; it never carries 90% language. Cases exposed during
  development stay in Tier 2 forever and never migrate to Tier C.
- **Shape-decision sets (for example 30 pairs per group):** support one
  named design decision only.
- **Paired speed runs** ride the Tier C cases where feasible; for a
  subset, pilot 60 pairs to estimate variance, then top up until the
  half-width of the median-ratio interval is at most 0.15, capped at
  200 pairs. Claim "at least as fast" only when the one-sided 95% upper
  bound of the ratio is at most 1 and both quality gates pass.

## 3. Speed comparison against a reference system

Published reference numbers for another system are context only. A
speed-parity claim requires re-measuring both systems on paired cases:
same case, snapshot, deadline, permissions, machine (or same CPU/GPU/
RAM class), app versions, compositor, resolution, network, and
background load. Same model, reasoning level, and budget for tool
trials. Test real-world model routing in a separate table. Randomize
AB/BA order in blocks; restore snapshot and agent session between runs.
Pre-split hot/cold modes and charge start-up accordingly.

- **Shared GUI table:** both sides take the real user path. DOM/
  accessibility savings count when they genuinely select, click, and
  verify visible controls. Screenshots are the last resort, except
  cases that require visual evidence.
- **Real-work table:** freeze in advance which cases have a public
  CLI/API as a legitimate entry point. Give both systems the same
  permissions and documentation. Grade the real result by independent
  read-back. GUI cases still follow GUI rules. Report share and results
  per lane, including lane switches and expiries. Totals use the locked
  weights. This table measures whole-system benefit.
- **Time decomposition:** record model-request-to-decision intervals,
  tool time, queueing, image transfer, and the unclassified remainder on
  the critical path. Model-wait share = union length of model-wait
  intervals on that path / wall time. This observable replaces "think
  time" and may include provider latency. Split vision/reasoning only
  with measurements. Never double-count parallel intervals or assign
  every gap to the model.
- **Decision:** report median and p95 penalized seconds, calls, and
  sub-actions per system, plus times on pairs both passed (diagnostic).
  Pre-register the median time ratio candidate/reference. Resample
  10,000 times by case pair or cluster. A one-sided 95% upper bound of
  the ratio at most 1 proves at least as fast; below 1 proves faster.
  Both candidate rates must also pass the section 2 gates, and the
  one-sided 95% lower bound of each quality difference (candidate minus
  reference) must be at least 0 for an "equal-or-better quality" claim.
  An interval cutting the threshold means inconclusive. Calls are an
  explanatory metric, never a substitute for seconds. Declare in
  advance which table is the primary trial.

## 4. Independent input for parallel agents

Measure each isolation mode separately (for example: nested compositor
per agent for clean environments; per-window input for
session-state work). A configuration that passes its gate licenses
nothing for other configurations.

Use harmless test windows with a unique marker per agent. Synchronize
start times, then interleave mouse moves, clicks on private cells,
distinct random typed strings, and modifier releases. Prove overlapping
input intervals with timestamps. Read both the per-window event log and
the final state. Watch host focus, cursor, held keys, clipboard, and a
decoy window throughout. Test hidden windows, two apps, two windows of
the same app, disconnect/takeover, and session cleanup by PID. A broker
that serializes all input proves queueing only, not independence.

| Quantity | Measurement and decision |
|---|---|
| Isolation | Misdelivered events / total emitted events. Reconcile every mouse and key event to its intended recipient; count losses, duplicates, stuck keys, and focus errors separately. One cross-contamination or silent misdelivery stops the configuration. Publish session and event counts. Zero observed errors does not prove zero probability. |
| Clean completion groups | Groups where every agent passed, with overlapping activity and an intact host / total assigned groups. Report per-agent S/N, E/N, and p95 to expose starved agents. |
| Throughput curve | Same long-enough queue, work mix, and resource budget. At k = 1, 2, 4 agents, Qk = evidence-backed completions / wall hour from batch hand-off to batch close. Speedup = Qk/Q1, efficiency = Qk/(k x Q1). Repeat paired batches at least 10 times per available level, alternate order, report batch-resampled intervals. Record CPU, GPU/VRAM, RAM, lock waits, model quotas, errors, p95. |
| Saturation | Pre-register the threshold: when doubling k yields a 95% upper bound on incremental throughput under 10%, record saturation in that range. If a resource, isolation, or quality limit hits first, name the operating limit. An interval too wide is "undetermined". |

## 5. Per-item metric assignment

Every roadmap item records: **ID and phase | decision to make | unit
and population | formula | baseline and before/after method | threshold
with safety gate | sample size | artifacts | test author, implementer,
grader | stop/rollback condition**. Investigation items record the
question, the hypothesis-discriminating test, and the stopping point.
No metric or no method = the item stays out of the execution list.
Proposed numbers never replace gates already frozen in a draft.

## 6. Anti-gaming controls and model routing

| Gaming risk per metric | Control |
|---|---|
| Success via easy cases or known answers | Independent test author writes first, cases stay sealed, weights locked, full assignment reconciled. |
| Clean rate via hiding repaired errors | Compare tool logs, input events, and destination evidence against the agent report. Plant faults in the grader. |
| Speed via early stop or off-clock preparation | Charge failures the full deadline, lock snapshots, measure cold mode too. |
| Few calls via hiding command chains in one call | Count at one tool boundary; publish sub-actions, mid-chain errors, and seconds. |
| Few tokens via shifting work to another agent | Roll up to the root trace, reconcile usage, count failures, grading cost, and model switches. |
| Low false-done via claiming less | Reconcile every claim with the recipient; publish C/N, F/N, and unchecked counts. |
| Low reruns via new case ids or dropping hard cases | Keep the root case id across all repairs; report abandonments, surplus attempts, and W/N. |
| Low overturns via never re-auditing | Lock a random audit sample containing both SHIP and BOUNCE; blind re-grade on the same artifacts; report coverage. With unequal sampling probabilities, report per-group and weight-adjusted totals. |
| High pushback hits via splitting or trivial challenges | Merge same-issue challenges, keep rejections and reopens, audit evidence. No reward by rate. Ten briefs with zero challenges triggers a silence check. |
| High throughput via serialized input or ignored cross-talk | Require overlap evidence and destination logs for the whole session. Stop at the first misdelivery. |

**Routing.** On the development set, tabulate per work type: quality,
tokens/F, money/F, and time. Pick the cheapest model that passed the
gate for that work type. Weak models handle machine-checkable parts.
Escalate on pre-registered signals (a check failing after one allowed
repair, or a contract stop condition). Record reason, before/after
model, and recovery outcome. Compare three policies paired on the same
sealed set: cheap model with escalation rules, strong model plans for a
weak executor, strong model does everything. Same cost ceiling, same
independent grader. Count planning tokens and escalations. Pick the
cheapest policy that passes both quality and time gates. One
misdelivery or case leak voids the corresponding conclusion.

## 7. Minimum weekly report

One row per line below; shared columns: **metric | baseline period |
this week (numerator/denominator) | difference and 95% interval where
estimable | gate and decision | trace/artifact**. Header: week, patch,
case/contract checksums, case count, work hours, work-mix weights, log
coverage. Write Unknown where no measurement exists. Separate real
operations from benchmark batches.

| Line | Required content |
|---|---|
| Quality | S/N, E/N, lower bounds, both 90% gates. |
| Throughput and speed | F/week, median and p95 seconds, paired ratio vs reference, calls/case, model-wait share. |
| Cost | Tokens/F, money/F, escalations / N, usage coverage. |
| Reliability | D/C with unchecked count, R/N, W/N, O/G by direction, H/P with pending challenges. |
| Parallelism | Per mode and k = 1, 2, 4: Qk, speedup, clean groups / total groups, misdelivered / total events, limiting resource. |
| Decisions | Keep, drop, roll back, or insufficient data per changed item. One reason, one artifact, next measurement, named owner. |

Historical numbers from before this instrument existed are context,
never a paired control: different denominators, different definitions.
Record the baseline with this instrument before the change lands.
