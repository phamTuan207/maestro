# Frozen task contract

Every brief carries a task contract. The contract is written and frozen
BEFORE the first work loop: acceptance criteria, tests, bounds, and
grader assignment are fixed while nobody has seen the implementation
yet. No contract, no verdict. A change to any frozen field after freeze
is a new contract revision with a stated reason; the hash of the frozen
revision is recorded and checked by the frozen-contract gate (see
`gates/named-gates.md`).

## Fields

```
Task:            <id and one-line title>
Tier:            A (full contract) or B (light; template plus labels only)
Goal:            <one or two sentences: what changes for the user of the tool>

Acceptance criteria (checkable predicates, written before any work):
  AC1: <predicate that can be shown true or false by a named command or observation>
  AC2: ...
  Each criterion names how it will be checked. "Works well" is not a criterion.

Tests first (mandatory):
  Test author:   <named agent, NOT the implementer; ideally a different CLI family>
  Derived from:  the acceptance criteria above, not from the code structure
  Frozen:        test files are committed and frozen with this contract before
                 implementation starts. The implementation may not modify the
                 tests. A test change needs a new contract revision with a reason
                 (for example: criterion was wrong, with the evidence).
  Coverage map:  each test names the AC it covers.

Implementer:     <named agent and CLI family>
Grader:          <named agent of a DIFFERENT CLI family than the implementer,
                  assigned now, not after the work>
                 Same-family grading is a separate run only and cannot carry a
                 SHIP verdict alone. Tier B exception (ADR-0002 amendment): a
                 Tier B mechanical check with scripted ground truth may be run
                 same-family, recorded as PASS/FAIL from the script, never as
                 SHIP/BOUNCE. SHIP/BOUNCE always requires a different CLI
                 family, at every tier. If a Tier B task needs a SHIP verdict,
                 name a different-family grader here like any Tier A task.

Loop bounds:
  Budget:        <token or time budget for the whole task>
  Iterations:    <max fix loops before the task stops and reports>
  Allowed files: <paths the implementer may touch; anything else is out of scope>

Stop conditions:
  - <condition that ends the task early: budget spent, iteration cap hit,
    a criterion proven impossible with evidence, a blocker outside allowed files>
  - On stop: report actual status with evidence; a stopped task is not a failed
    worker, an unbounded loop is.

Evidence required per claim:
  <per the evidence contract: report template, evidence-state labels, and for
   user-facing claims the four-part artifact (entry, path, action, resulting
   state). Name the exact commands or captures expected.>

User entry point (user-facing tasks): <search term or homepage the user starts from>
Forbidden shortcuts (user-facing tasks): <deep links, direct commands, internal
  setters, test-only endpoints that may not be used as proof>

Freeze:
  Frozen at:     <timestamp>
  Contract hash: <hash of this contract at freeze; coordinator-held copy is canonical>
  Revision:      <n; revision 1 is the original freeze>
```

## Rules

- Criteria are predicates, not vibes. If a criterion cannot be checked by
  a named command or observation, rewrite it until it can.
- The test author works from the criteria alone. If the criteria are too
  vague to write tests from, the contract is not ready to freeze; fix the
  criteria first.
- The grader is named at freeze. Swapping the grader after seeing results
  is a contract revision and must say why.
- Tier is named in the contract. When in doubt, Tier A. A worker never
  downgrades its own task.
- The implementer may propose a contract revision (criterion wrong, bound
  too tight, test defective) with evidence. The revision is frozen by the
  coordinator before work continues under it; work done under a
  superseded revision is re-graded.

## Filled example (generic UI automation fix)

```
Task:            EXAMPLE-1: click lands on stale coordinates after window move
Tier:            A
Goal:            When a window moves between observe and act, the click either
                 lands on the element's new position or fails loudly; it never
                 clicks the old position silently.

Acceptance criteria:
  AC1: With the target window moved 200px right after observe, act on the
       previously observed element either clicks within the element's new
       bounds or returns an error naming the stale observation. Checked by
       the scripted window-move scenario in the test suite.
  AC2: With the window unmoved, the same act clicks the element and the
       resulting UI state matches the no-move baseline. Checked by the
       baseline scenario.
  AC3: The error path (AC1, error branch) produces no synthetic input event.
       Checked by the input-event log assertion in the scenario.

Tests first:
  Test author:   secondary-coder, from AC1-AC3 only
  Derived from:  acceptance criteria above
  Frozen:        tests committed before implementation; implementer may not edit
  Coverage map:  test_window_move_stale -> AC1, AC3; test_window_static -> AC2

Implementer:     primary-coder (model per task level)
Grader:          independent-reviewer (different family), named at freeze

Loop bounds:
  Budget:        2 hours wall time
  Iterations:    max 3 fix loops, then stop and report
  Allowed files: src/act/, src/observe/, tests/ (read-only for implementer)

Stop conditions:
  - Iteration cap hit without AC1 passing
  - Fix requires changes outside allowed files (report the needed scope)
  - The window-move scenario cannot be reproduced on the test setup
    (report with the reproduction attempt log)

Evidence required per claim:
  - "Fixed": AC1 scenario red before, green after, both logs linked
  - "No regression": AC2 baseline scenario green, output shown
  - User-facing artifact: entry (open the test app from the launcher),
    path (navigate to the target control), action (move window, then act),
    resulting state (control state after the click or the loud error)

User entry point: the test app's launcher entry, as a user would open it
Forbidden shortcuts: calling internal act functions directly as proof,
  setting element positions through test-only hooks, end-state screenshots
  without the move step

Freeze:
  Frozen at:     <timestamp at freeze>
  Contract hash: <hash>
  Revision:      1
```

## Routing (machine-checked)

The router reads a fenced `yaml` block from the task contract to match
required capabilities, delivery modes, and effort budgets against verified
agent receipts before dispatch. The block below shows the routing fields
with a fake example; see `router/README.md` for the full schema.

```yaml
schema_version: 1
task_id: example-task
revision: 1
phase: implement
objective: "Handle blank lines per the spec in the input package."
requires: [skill.code_heavy, return_patch]
routes:
  - id: inline
    delivery: inline_full
    requires: [inline_receive]
  - id: workspace
    delivery: workspace_read
    requires: [machine_access@target/demo, can_read@target/demo]
difficulty: 4
estimated_minutes: 45
budget: {max_tokens: 24000, max_cost_usd: 1.00, max_attempts: 2}
deadline: "2027-01-01T10:00:00Z"
acceptance: [diff_applies_to_base, covers_spec_cases]
on_no_match: queue_until_deadline
data_class: standard
exclude_agent_ids: []
exclude_families: []
```
