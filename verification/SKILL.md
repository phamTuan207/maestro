# Verification skill (skeleton)

A reusable verification procedure for user-facing work. Fill in the
project-specific commands once; every task then runs the same five
stages. The shape: **Launch, Doctor, Drive, Evidence, Cleanup**, plus a
feature map that ties each user-facing feature to its check.

## Launch

Start the real surface the way a user reaches it (installed app,
production-like build, real entry point). Record the exact command and
the version observed in this run. A dev server with different flags is
not the real surface unless the contract says so.

## Doctor

Check the environment before driving: dependencies present, services
up, test data seeded, identity resolved (fail closed on ambiguity).
Doctor failures stop the run; they are never worked around silently.

## Drive

Exercise the real user path: enter via search or homepage, navigate the
visible UI step by step, perform the action. No deep links, direct
commands, internal setters, or test-only endpoints as proof. The
contract names the user entry point and the forbidden shortcuts.

## Evidence

Capture the four-part artifact: entry, path, action, resulting state.
Report in the evidence-contract template (Claim / Command / Expected /
Actual / Verdict) with an evidence-state label. End-state-only evidence
is returned unread.

## Cleanup

Stop everything the run started (by recorded pid), remove test data,
leave the surface as found. Verify cleanup with an observation, not an
assumption.

## Feature map (template)

One row per user-facing feature. The map is the contract between "the
feature exists" and "the feature was verified".

| Feature | User entry point | Drive steps (summary) | Evidence artifact | Forbidden shortcuts |
|---|---|---|---|---|
| <feature name> | <search term or homepage> | <navigate, act> | <capture + log paths> | <deep links, internal setters, ...> |

## Rules

- The verifier is never the author of the change under test (Gate 6).
- Planted-fault samples run before the grader is trusted: a verifier
  that misses a planted fault stops the measurement.
- A feature with no row in the map is unverified, whatever the test
  suite says.
- Presence is not proof. A presence check (file exists, heading
  present, hash matches a manifest) may only pass a presence claim.
  Every passed claim in a verdict carries executed evidence: the exact
  command or probe run in this run, its output excerpt or exit code,
  or a hash of the artifact checked. The grader recomputes at least
  the headline numbers from the artifacts alone instead of trusting
  the author's derivation. A "verified" statement with no attached
  probe output is an automatic bounce.
