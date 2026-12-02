# Evidence contract

One rule above the rest: **no completion claim without fresh verification
evidence.** If the proving command was not run in this run, the claim
cannot be made. A worker report is a claim, not evidence, until the
artifact is checked.

Before any status claim, run the gate: identify the command that proves
the claim, run it fresh and in full, read the full output and exit code,
verify the output confirms the claim, and only then make it. If the
output does not confirm it, report the actual status with the evidence.
Skipping a step is not verifying.

## Report template (every worker report, every claim block)

```
Claim:     <one sentence, what is being claimed>
Command:   <exact command run in this run>
Expected:  <what success looks like, stated before or independent of the result>
Actual:    <output summary, exit code, failure count; link the log, do not paste walls>
Verdict:   PASS / FAIL / BLOCKED, with the evidence-state label below
```

This PASS/FAIL/BLOCKED is the worker's own claim verdict. It is not a
grader verdict: SHIP/BOUNCE comes only from a different-family grader
(`gates/named-gates.md`, gate 6; Tier B mechanical checks record script
PASS/FAIL, never SHIP).

Checkpoints where the template is mandatory: before commit, before PR
creation, before task completion, before moving to the next task.

## Evidence-state labels

Every claim carries exactly one label. Proof obligation scales with claim
strength.

- **Observed**: seen directly in this run (command output, screenshot,
  live state).
- **Source-backed**: read in a named source (file:line, doc, commit)
  cited in the report.
- **User-reported**: a human said so; not independently checked in this
  run.
- **Inferred**: deduced from observed facts; the deduction is stated.
- **Unknown**: not checked; the report says what was not checked.
- **Contradicted**: evidence in hand disagrees with the claim.

Negative claims are bounded to surfaces actually checked: "not found in
X" is a reportable fact; "does not exist" is not, unless X was
everything.

## Claim table: what each claim requires

| Claim | Requires | Not sufficient |
|---|---|---|
| Tests pass | Fresh test output, 0 failures, exit code shown | A previous run, "should pass", CI badge alone |
| Bug fixed | The original symptom reproduced, then shown gone | Code changed, new code path exists |
| Delivered (message, file, PR) | Recipient-side proof: re-read thread shows it, PR read back as merged/open | Send receipt, exit code 0, "sent=true" |
| Installed | Version command output from the installed binary in this run | Installer exited 0, package listed |
| Running | Live process or endpoint response observed in this run | Started earlier, config says enabled |
| Pass (task graded) | Verdict from a grader of a different CLI family, bound to the graded patch (contract hash, verdict SHA, diff hash, case id, evidence hash) | Author self-grade, same-family re-run, green CI |
| Mechanical check (Tier B) | Script result PASS/FAIL with the script and its scripted ground truth named; same-family runner allowed | The word SHIP, a human judgment dressed as a script result |
| Requirements met | Line-by-line checklist against the frozen task contract | Tests passing, feature looks complete |

## Red flags: report bounced unread

- End-state-only evidence for a user-facing claim (final screenshot, no
  entry or path).
- "Should work", "probably", "seems to", satisfaction stated before
  verification.
- A send or API receipt offered as proof of delivery.
- Partial verification presented as full ("checked one case, rest is the
  same").
- Trusting another agent's success report without checking the artifact.
- A negative claim wider than the surface checked ("not found" with no
  scope).
- Evidence from a stale run: old log, old screenshot, previous session's
  output.
- "Just this once" exceptions to any rule in this contract.

## Tier A / Tier B: ceremony only where being wrong is expensive

- **Tier A (full contract)**: changes to shared infrastructure, anything
  irreversible or hard to roll back, verdicts that gate merges or
  releases, claims relayed onward as fact. Full template, labels, claim
  table, different-family grader, frozen task contract before
  verification.
- **Tier B (light)**: routine, reversible, low-blast-radius work
  (drafts, research notes, mechanical edits with a scripted check).
  Template plus labels only; the claim table still applies to the words
  done, fixed, delivered, installed, running, and pass. Tier B mechanical
  checks with scripted ground truth may be run same-family and record
  PASS/FAIL; SHIP/BOUNCE verdicts still require a different CLI family at
  every tier.

Tier is named in the brief. When in doubt, the brief picks Tier A; a
worker never downgrades its own task.
