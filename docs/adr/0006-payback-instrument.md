# ADR-0006: Payback instrument for the adoption kill criterion

Status: accepted. Amends ADR-0001's kill criterion with a measurable
instrument.

Decision: the kill criterion for deferred mechanisms (no payback =
drop, not postpone) is judged only with the instrument defined here.
Until the minimum data below exists, the verdict is "insufficient data"
and the mechanisms stay deferred; they are neither started nor dropped
on noise.

## What counts

- **Finished task**: a task that reaches BOARD.md Landed with a verdict
  record (SHIP from a different-family grader, or PASS from a Tier B
  mechanical script check) and a closed trace in the run log. Counted
  once per task_id, at first Landed. Reruns, fix loops, and re-grades of
  the same task_id do not add counts. Abandoned, stopped, and
  bounced-without-landing tasks do not count.
- **Finished tasks per week**: finished tasks whose Landed timestamp
  falls in the window, divided by the number of weeks in the window.
- **False-done proxy**: until the D/C metric (false completion claims
  over total completion claims, see `metrics/metrics-design.md`) is
  instrumented, the incident-class share of new error-log entries,
  counted by a fixed method recorded with the baseline. Once D/C exists,
  D/C with its coverage replaces the proxy and the switch is recorded.
- **Rework rate**: W/N (tasks needing in-place fix, post-BOUNCE fix, or
  rerun, over assigned tasks in the window).

## Windows

- **Baseline window**: the 4 calendar weeks immediately before GO.
  Counted from existing records (run log verdict events, BOARD history
  where present, PR merges as cross-check). Where BOARD did not yet
  exist, the count is reconstructed from run-log verdicts and labeled
  "reconstructed" with its sources named; reconstructed counts are
  usable for the baseline only, never for the post window.
- **Post window**: 28 consecutive days starting on the GO date. The core
  whose payback is judged is the identity resolver plus the core formats
  (contracts, gates, board); deferred mechanisms do not start inside
  this window.

## Minimum data before the kill criterion can fire

All of: (1) at least 20 finished tasks in the baseline window and at
least 20 in the post window; (2) run-log coverage of at least 90% of
traces in at least 3 of the 4 post weeks (coverage per
`logging/schema.md`: events present for brief_issued, verdict, run_end
per trace); (3) the false-done proxy counted over at least 30 new
error-log entries in the post window, or D/C coverage of at least 80%
of completion claims. If any minimum is unmet at day 28, the window
extends by 4 weeks, at most twice; after two extensions the team
decides with the data in hand and records the decision and its
uncertainty.

## Movement rule

Payback is shown if finished tasks per week in the post window is at
least 15% above the baseline window mean, AND neither guard metric
worsens materially: false-done proxy up by more than 3 percentage
points, or rework W/N up by more than 5 percentage points, each voids
the payback claim. If finished per week does not clear 15% but one
guard metric improves by the same margins (false-done down 3+ points or
rework down 5+ points) with the other not worsening, that also counts
as movement. Otherwise: no movement, deferred mechanisms are dropped
per ADR-0001.

Why: a kill criterion judged on unmeasurable proxies would be decided
by vibes. This instrument counts only what the run log and board can
actually prove.

Consequences: deferred mechanisms reference this ADR for their payback
gate. The first re-measurement is scheduled at GO + 28 days with the
minimum-data check; the coordinator owns the count, a different-family
grader spot-checks it (grader-never-author applies to the count itself).
