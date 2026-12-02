# Named verification gates

A gate is a named check with a boolean verdict: **SHIP** or **BOUNCE**.
There is no partial pass. Any gate that applies to a change and returns
BOUNCE bounces the change; the author fixes and resubmits. A gate that
does not apply is recorded as N/A with a reason, never silently skipped.

Rules that hold for every gate:

- **The author never runs a gate on their own change.** The gate runner
  is named in the task contract before work starts (see
  `contracts/task-contract.md`).
- **A verdict binds to the graded patch, identified by verdict SHA plus
  diff hash.** The binding unit is the tuple (contract hash, verdict SHA,
  diff hash, case id, evidence hash). A rebase or any change to the diff
  produces a new diff hash and invalidates the verdict; the gates run
  again. Differences limited to tests, docs, or lint config can carry a
  verdict only if both SHAs build the same apart from the named noise,
  and the carry is recorded with both diff hashes named.
- **Green CI is not a verdict.** CI is one input to gates, not a gate
  itself.
- **Deterministic** means a script decides pass/fail from artifacts;
  **process** means a named grader judges against written criteria. A
  gate can be both: script first, judgment on what the script cannot see.

## Gate 1: removable-handler-proof

- Checks: the test suite actually tests the behavior. Break or remove
  the handler (or core logic) the change depends on; the journey test for
  that behavior must go red. A test that still passes with the core logic
  removed is the wrong test.
- Type: deterministic (mutation run produces a red/green result).
- PASS: with the handler broken, at least one named test fails; with it
  restored, the suite is green.
- FAIL: the suite stays green with the handler broken, or no journey test
  covers the changed behavior.
- Runs it: the grader (different CLI family), never the author.

## Gate 2: visual-versus-golden

- Checks: user-visible output matches the golden reference. The grader
  renders the real surface (real app, real UI) and compares against the
  golden capture or spec, recapturing until match or a real difference is
  named.
- Type: process, with deterministic capture (screenshot diff where a
  golden exists).
- PASS: render matches golden, or every difference is listed and
  accepted in writing.
- FAIL: an empty-state or wrong-state screenshot offered as proof, or an
  unlisted visual difference.
- Runs it: the grader, driving the real UI as a user would.

## Gate 3: content-fidelity

- Checks: content or data output satisfies the golden bar encoded as a
  pure `validateX()` function. The validator is pinned by unit tests that
  pass every golden sample and fail every toy or degenerate sample.
- Type: deterministic.
- PASS: `validateX()` returns true on the change's output, and the
  validator's own pinned tests (goldens pass, toys fail) are green.
- FAIL: output fails the validator, or the validator accepts a toy
  sample.
- Runs it: the grader runs the validator and its pinned tests; the
  author may not edit the validator or its samples in the same change.

## Gate 4: docs-match-code

- Checks: documentation touched or implied by the change still describes
  the code as it now behaves: commands exist, flags and paths are
  current, examples run.
- Type: deterministic where checkable (command existence, link and path
  checks), process for wording accuracy.
- PASS: every documented command, path, and claim in the changed docs
  verified against the code in this run.
- FAIL: a doc names a command, flag, or behavior that no longer exists or
  never did.
- Runs it: the grader; a docs-only change is graded by a different agent
  than its author.

## Gate 5: receipt-schema

- Checks: the worker report follows the evidence contract: every claim
  block carries Claim, Command, Expected, Actual, Verdict, and exactly
  one evidence-state label; negative claims are bounded to surfaces
  checked.
- Type: deterministic (schema validation over the report artifact).
- PASS: the report parses, all mandatory fields present, no red-flag
  phrasing ("should work", receipt-as-delivery, end-state-only evidence
  for a user claim).
- FAIL: missing fields, missing labels, or a red-flag pattern. The
  report is returned unread and the change cannot ship on it.
- Runs it: the coordinator's receipt validator script; the author cannot
  waive it.

## Gate 6: grader-versus-author

- Checks: the ship/bounce verdict comes from a grader of a different CLI
  family than the author. Same-family grading counts as a separate run
  only; it is not independent and cannot carry a SHIP verdict alone.
  Tier B exception (ADR-0002 amendment): a Tier B mechanical check with
  scripted ground truth may be run same-family, but its outcome is
  recorded as PASS or FAIL (a script result), never as SHIP or BOUNCE.
  The words SHIP and BOUNCE are reserved for different-family grader
  verdicts at every tier. A Tier B change that needs a SHIP verdict gets
  a different-family grader like any other.
- Type: deterministic (author and grader family strings recorded in the
  contract and the verdict, compared by script).
- PASS: grader family differs from author family, and the verdict names
  the binding tuple (contract hash, verdict SHA, diff hash, case id,
  evidence hash). For a Tier B mechanical check: the script result is
  recorded as PASS/FAIL with the script and its ground truth named, and
  no SHIP/BOUNCE word is used.
- FAIL: same family carrying a SHIP/BOUNCE verdict, same agent, a verdict
  with no binding tuple, or a Tier B same-family check recorded as SHIP.
- Runs it: the coordinator checks the strings before recording the
  verdict; the strings come from the frozen task contract, not from
  self-report after the fact.

## Gate 7: evidence-artifact

- Checks: for any user-facing claim, the evidence artifact shows all
  four parts: entry (how a user reaches it), path (navigation through
  the visible UI), action (what was done), resulting state (what the
  user sees after). End-state-only evidence is not evidence.
- Type: deterministic presence check (four named parts present in the
  artifact), process for whether the path is genuinely the user path.
- PASS: all four parts present and the path enters the way a user enters
  (search or homepage), with no deep link, direct command, or internal
  setter as proof.
- FAIL: any part missing, or the "path" is a shortcut a user would never
  take.
- Runs it: the grader; the coordinator fast-rejects end-state-only
  artifacts unread.

## Gate 8: frozen-contract

- Checks: the task contract hash recorded at freeze time still matches
  the contract the work was done against. Acceptance criteria, bounds,
  and grader assignment were frozen before the first work loop; any
  change after freeze is a new contract revision with a stated reason,
  not a silent edit.
- Type: deterministic (hash comparison).
- PASS: hash matches the frozen revision named in the report, or the
  report names a later revision whose change log explains the difference.
- FAIL: criteria, bounds, or grader differ from every frozen revision.
- Runs it: the coordinator's validator script against the
  coordinator-held contract copy.

## Gate 9: fail-closed-routing

- Checks: any message send or input action resolves its target by
  verified identity at call time and fails closed (sends nothing, types
  nothing) on zero or multiple matches. No stored target IDs, no
  URL-shape or title-only matching.
- Type: deterministic (resolver throws before any send on ambiguity;
  regression tests cover identical-URL and identical-title fixtures).
- PASS: the send path goes through a shared identity resolver and the
  regression suite is green.
- FAIL: any code path accepts a raw target ID or a stored ID without an
  identity proof.
- Runs it: the resolver itself at call time, plus the regression suite
  in CI.

## Gate 10: test-authorship

- Checks: tests were written before the implementation, by a named agent
  who is not the implementer (ideally a different CLI family), derived
  from the frozen acceptance criteria rather than from the code. The
  implementation may not modify the tests; a test change requires a new
  contract revision with a stated reason.
- Type: deterministic where checkable (test author string differs from
  implementer string; test files predate implementation files by commit
  order or timestamps in the evidence), process for criteria
  traceability (each test maps to a named acceptance criterion, not to
  an internal code structure).
- PASS: author strings differ, ordering evidence shows tests first, and
  every test names the acceptance criterion it covers.
- FAIL: tests written by the implementer, tests added after the
  implementation they cover, tests that mirror internal structure
  instead of criteria, or tests edited during implementation without a
  contract revision.
- Runs it: the grader, reading commit order and the contract; the
  deterministic part is checked by script before the grader spends
  judgment on traceability.

## Gate 11: executed-evidence

- Checks: every passed claim in the verdict record carries executed
  evidence from this run: the exact command or probe run, its output
  excerpt or exit code, or a hash of the artifact checked. Presence
  checks (file exists, heading present, hash matches a manifest) may
  only pass presence claims; they never pass a correctness,
  consistency, or recomputation claim. Headline numbers in the claim
  are recomputed by the grader from the artifacts alone. The grader
  receives the worker's executed-evidence bundle with the handoff:
  the prescribed verification steps executed in full (the tests-first
  suite and the adversarial cases it names: evasion fixtures for a
  checker, recomputation of every claimed number for a document,
  named failure modes for code), with exact commands and outputs
  attached. The worker produces evidence and never verdicts its own
  work; grading stays independent. The ordering behind the bundle:
  an independent test author writes failing tests from the acceptance
  criteria before implementation (Gate 10), the tests are sealed from
  the implementer (spec and criteria only, revealed at grading), the
  implementer makes them pass, the worker attaches executed evidence,
  the grader verdicts. Complete attached evidence lets the grader
  confirm at low effort (re-runs a sample, tries its own probes)
  instead of hunting basic defects; strong-model grading is reserved
  for final verdicts, and routine confirmation uses the cheapest
  sufficient model.
- Type: deterministic where checkable (evidence bundle present per
  passed claim, command plus output or hash fields non-empty,
  executed-evidence bundle present in the handoff), process for
  whether the probe actually exercises the claim.
- PASS: each passed claim names its executed probe and result; any
  presence-only check is recorded as a presence claim, labeled as
  such; the handoff carries the worker's executed-evidence bundle.
- FAIL: a "verified" statement with no attached probe output, a
  presence check recorded as proof of correctness, or a headline number
  copied from the author's derivation without recomputation. The
  verdict is bounced automatically. A handoff with no attached
  executed-evidence bundle is bounced without grader effort: the
  coordinator returns it unread and no grader is dispatched. A worker
  verdict on its own work offered as a grade also fails: the worker
  produces evidence, the grader judges.
- Runs it: the worker executes the prescribed verification steps
  before handoff; the grader executes confirmation probes and spot
  checks; a validator script checks the bundle shape before the
  verdict is recorded.

## Verdict recording

The grader records, per gate: gate name, SHIP or BOUNCE (or N/A with
reason), the binding tuple (contract hash, verdict SHA, diff hash, case
id, evidence hash), and the evidence artifact link. Tier B mechanical
checks record PASS/FAIL from the script instead (gate 6 exception); they
never record SHIP. The change ships only when every applicable gate says
SHIP. One BOUNCE bounces the whole change; the author fixes, the diff
changes, and all gates run again on the new diff hash.

Vocabulary note: PASS/FAIL/BLOCKED in the evidence-contract report
template is the worker's own claim verdict. SHIP/BOUNCE is the grader's
verdict on a change. The two vocabularies never substitute for each
other.
