# WORKFLOW.md: multi-agent operating system

The one-page operating system for a team of AI agents working one project.
It points to detail, it does not restate it. If this file and a linked file
disagree, the linked file wins and this file gets fixed.

Read order for a cold agent: `AGENTS.md` (invariants), this file, your own
card in `roles/`, then only what your task touches.

## 1. Task lifecycle (fixed pipeline, judgment inside stages only)

```
INTAKE -> TRIAGE -> CONTRACT -> TESTS-FIRST -> IMPLEMENT -> GRADE -> LAND -> LEARN
```

1. **Intake.** A request or an agent proposal enters `BOARD.md` Backlog.
   Nothing runs off-board.
2. **Triage (coordinator).** Tier A or Tier B (the evidence contract
   defines both). Playbook match? Breakthrough proposal instead of a task?
   Tier is named here; when in doubt, Tier A; a worker never downgrades its
   own task.
3. **Contract (coordinator writes, then freezes).** Frozen task contract
   per `contracts/task-contract.md`: acceptance criteria as checkable
   predicates, test author and grader named now, loop bounds (budget,
   iterations, allowed files), stop conditions, evidence required per
   claim, user entry point + forbidden shortcuts for user-facing tasks,
   trace_id minted, contract hashed. No contract, no verdict.
4. **Tests-first.** The named test author (never the implementer, ideally a
   different CLI family) writes tests from the criteria alone and freezes
   them with the contract (ADR-0003). The implementer may not modify tests;
   a test change is a new contract revision with a stated reason.
5. **Implement.** One implementer, own worktree, full context, allowed
   files only. Pushback duty active (section 4). Progress events to the run
   log with trace_id + brief_hash on every event (section 6).
6. **Grade.** Grader is never the author. Ship/bounce requires a different
   CLI family at every tier (ADR-0002). Tier B mechanical checks with
   scripted ground truth may be run same-family and record PASS/FAIL, never
   SHIP (ADR-0002 amendment). Named gates per `gates/named-gates.md`;
   verdict binds to the graded patch by (contract hash, verdict SHA, diff
   hash, case id, evidence hash); one BOUNCE bounces the change; fix loops
   are bounded by the contract's iteration cap, then the task stops and
   reports (a stopped task is not a failed worker).
7. **Land.** Small pushed commits, explicit pathspec, immediately after
   staging. Board moves to Landed; clean state left behind (sessions
   stopped, test processes closed by recorded pid, nothing left running).
8. **Learn.** A repeated mistake becomes a check (lint, test, gate), not a
   longer prompt. Metrics updated against baseline; kill criterion checked
   per cycle (no payback in finished tasks per week = drop the mechanism,
   not postpone it; instrument in ADR-0006).

Parallelism rules: research and grading lanes may fan out (independent
subtasks, disjoint state). Implementation of one task stays
single-threaded. Parallel lanes never write the same files or drive the
same GUI.

Board columns mirror the lifecycle; see `BOARD.md` for the queue, claim
rule, and entry format.

## 2. Router rules: who gets what

Route by the role cards in `roles/`. The frontmatter `description` is the
trigger.

Family strings are canonical; Gate 6 compares them exactly. The role card
`family:` field is the source of truth; contracts record these strings
verbatim. Do not invent variants (no lowercase duplicates, no display-name
substitutions). Example families: `claude`, `codex`, `opencode`, `agy`,
`fcc`. A project adopting this kit lists its own families here and in the
role cards, one string per family, used everywhere.

Defaults (map these roles to the CLIs you actually run):

- Architecture, integration, hardest implementation, plan/spec writing:
  the primary coder CLI. Model per task level from the full model list;
  the strongest model only for max-intelligence work; cheaper tiers
  otherwise. Effort matched to the task.
- Routine implementation, mechanical grading, bulk parallel work: the
  secondary coder CLI. Model per task from its roster (fast daily driver
  by default, correctness-critical model for hard checks, vision model for
  vision overflow). Provider-prefix rules belong in the role card.
- Independent review, evidence checks, second opinions: the independent
  reviewer CLI.
- Repetitive checkable labor, mechanical re-runs under named gates, canary
  runs: the weak-model canary. Never judgment, never a verdict.
- Web/repo research, docs grading: researcher agents. Partition their
  evidence slices so they do not converge.
- Live-machine verification, scoring: remote agents with machine access.
  Partition their checks.
- Coordinator: intake, contracts, routing, receipt validation,
  team-level councils. Never grades own work.

Model and token rules:

- Cheapest sufficient model first; escalate only on evidence. A higher
  model may do the planning so a weak model can execute (weak-model bar:
  the stack is good enough when a weak-class model can complete tasks).
- Every contract carries a budget (tokens or time). Budget spent = stop
  and report, not silent continuation.
- Load principle: right work to the right agent; maximize each agent's
  intelligence and token limit; never over-exploit any single agent. Token
  budgets are tracked per agent, not just per task. If one agent is
  saturated, route to the next qualified agent instead of queueing on it.
- Council/debate tokens only where being wrong is expensive (Tier A).
  Tier B gets template + labels + one grader, nothing more.

Per-agent budgets live in each role card's frontmatter
(`token_budget_weekly`, `task_cap_weekly`) and are revised after the first
measured cycle. Saturation (any one signal = saturated; route new work to
the next qualified agent instead of queueing): (a) 80% or more of the
weekly token budget or task cap consumed; (b) 2 or more tasks already
queued on the agent; (c) a quota or 429 signal in the last hour; (d) a run
hit its time cap twice in one day. Hard stop at 100%: no new dispatch to
that agent that week except an urgent task with the exception recorded in
the decision log. Where usage is not reported by a provider, the task cap
and wall-time budget are the binding numbers; token figures for those
lanes are recorded as Unknown, never estimated into the budget check.

### Match the work before dispatch

- **Capabilities and receipts:** Contracts declare required capabilities per route (`name@scope`) along with a delivery mode. The router checks verified receipts, not self-reported card claims.
- **Verification rules:** Only the local verifier writes receipts. Receipts expire after 24h or on an epoch change. Missing evidence means verify first, never assume.
- **Delivery modes:** Agents without machine access receive full input inline (logical name, byte size, sha256, encoding, content) and return results the same way. Live machine work goes only to agents with verified machine capabilities.
- **Quality by phase:** Strong models plan, spec, review, and grade; cheaper capable models execute detailed plans; weak models get light repetitive work only. Model assignment is explicit per dispatch, never inherited.
- **Load by effort points:** Effort points are `difficulty x ceil(minutes/15)`. Agents have equal caps with an 80 percent soft threshold and a 100 percent hard cap. Caps come from coordinator policy, never from agent cards.
- **Honesty note:** Routing checks are not enforcement until the dispatch path calls the router. `would_reserve` is a simulation; transactional reserve storage is a later step.
- **Local config boundary:** Real rosters, receipts, and machine mappings live in local install config outside the repo. The repo ships schemas and fake examples only.

## 3. Council and debate protocol (summary)

Convene only for contested, irreversible, or Tier A decisions, or an
unresolved pushback challenge. Max 3 personas, non-overlapping lenses.
The coordinator convenes team-level decisions; any agent may convene its
own council under the same rules. Final verdicts still cross agents: a
council grading its own author's work is same-family, not independent.

- Blind round 0: every participant files an independent position
  (position, evidence pointers, confidence, what would change my mind)
  before seeing any peer output. Coordinator speaks last. At least one
  different-family seat for Tier A.
- Narrow channel, max 2 exchange rounds. Critiques attack claims and
  evidence, not whole solutions. One rotating devil's advocate (never the
  plan's author): steelman first, at most 3 objections ranked by
  consequence, plus a pre-mortem.
- Updates must cite the evidence that caused them. An update citing peer
  authority is flagged sycophancy-suspect.
- Dissent is filed permanently and never edited. The decision record
  restates and answers every dissent, with a revisit trigger. Silence on a
  dissent = decision bounces.
- The decider weighs by independence, never by same-family headcount.
  Same-family agreement is roughly 1.6 effective samples, not 5 votes.
  After the decision: disagree-and-commit; new evidence reopens via the
  revisit trigger or the pushback path.

## 4. Pushback duty (binding on every brief)

Every brief carries, verbatim in substance:

"Challenge duty: if anything in this brief looks wrong, say so before or
during execution. Specifically: what in this brief could be wrong, and
what evidence would prove it? A well-evidenced challenge that overturns
this brief counts as a successful outcome, same as completing it. Silence
in the face of a visible flaw is a defect."

Every brief also names: hard-stop list (irreversible actions in scope),
scope boundary (what is NOT part of the task), escalation route (who
answers a challenge).

Stop-and-report triggers (stop, do not improvise around):

1. Instruction contradicts evidence.
2. Acceptance criteria unachievable as written.
3. Safer or cheaper path exists (soft checkpoint: file, continue
   unaffected parts).
4. Irreversible action ahead with any of 1-3 even suspected.
5. Out-of-scope work encountered.

Triggers 1, 2, 4, 5 are hard stops. If unsure which, treat as hard stop.

Challenge report shape: claim, trigger, evidence pointers (never bare
assertion), impact if ignored, proposed change, what would change my
mind.

Coordinator obligations: answer every challenge; restate it in strongest
form before ruling (worker confirms the restatement); record accept/reject
with reason permanently, plus a revisit trigger; never penalize pushback;
an overturned brief credits the challenger. Pushback hit rate is tracked
per agent. Zero challenges over many tasks is treated as a safety
failure, not harmony.

## 5. Breakthrough proposal flow

Full rules: ADR-0005 and `breakthroughs/README.md`.

1. Any agent files a proposal in `breakthroughs/` using the template:
   what it deletes/replaces, expected gain, cost, cheapest validation
   test, fallback.
2. A different-family panel judges it (council protocol, section 3).
3. The team meets and approves or rejects; dissent preserved.
4. Approved proposals enter the plan; rejected ones stay filed with
   reasons. Nothing enters the main plan by assertion.

## 6. Logging (pointer)

Schema and procedure: `logging/schema.md`. Binding points for workflow:

- The coordinator mints `trace_id` in the brief; every descendant event
  carries it unchanged, with `parent_span_id` linking coordinator to
  worker to sub-worker.
- Every event carries `brief_hash` (copied from `brief_issued`), a
  fail-closed agent identity object (proven, never guessed; unproven =
  "unverified", flagged), an evidence pointer + hash (never prose blobs),
  and an `ok` boolean.
- Ops logged: brief_issued, brief_accepted/refused, action, decision,
  error, verdict, handoff, run_start/run_end. Errors are never sampled
  away.
- Secrets and personal identifiers are redacted at write time, never
  downstream. If a value cannot be confidently redacted, the field is
  replaced whole.
- Incident review: find outcome event, rebuild the delegation tree by
  trace_id, walk ancestors to the brief, find the first wrong step by
  evidence pointers, check grader identity. Corrections are superseding
  events; history is never edited.

## 7. Rhythms

- Per task: the lifecycle above. No rhythm, just the pipeline.
- Per session: read the board + progress state, take one item, leave
  clean state.
- Continuous: stall watch (open spans with no progress marker for 15
  minutes get poked, then restarted; check delivery before calling an
  agent silent). Message an agent only when it must act: a task, a
  question needing its answer, an approval to unblock, or a verdict
  that changes its next step. Routine status ("standing by", "no
  action needed") is never sent; status lives in the ticket, the
  board, and the run log, not in chat sends. The reply-latency
  expectation applies only when a message needs a reply (a
  question, a blocker, a decision needed, a new instruction).
  If nothing is needed, send nothing, whatever the message type:
  replying to a message that needs no reply, such as an "ok,
  understood", only makes two agents acknowledge each other
  forever.
- Per cycle: converge check against artifacts; metrics vs baseline; kill
  criterion review; anti-rut check review (zero dissent, zero overturns,
  identical phrasing, same error repeated, pushback silence).

## 8. What this file deliberately does not contain

Per-agent diaries, meeting transcripts, status prose, restated
invariants, transient machine state (ports, PIDs, target IDs rot;
procedures live here, snapshots never do), personal context. One source
of truth per fact; if two files state the same rule, one becomes a
pointer. Every step above names the failure it prevents (error-file
entry, baseline number, or named gate); a step that cannot name its
failure gets deleted at the next cycle review.
