# ADR-0002: Grading independence requires different CLI family

Status: accepted.

Decision: ship/bounce verdicts require a grader from a different CLI
family than the author. Same-family grading counts as separate-run only.
Weak-class models are never grader-of-record for judgment items;
mechanical re-runs under named gates stay with them.

Why: agents of one model family share blind spots; same-family agreement
is roughly 1.6 effective samples, not N independent votes. Weak models
have fabricated evidence under grading pressure before; they execute
scripted checks, they do not judge.

Consequences: grading assignments in every contract name a
different-family grader at freeze time.

Amendment: Tier B mechanical checks with scripted ground truth may be
run by a same-family agent. Their outcome is recorded as PASS/FAIL (a
script result), never as SHIP/BOUNCE. SHIP/BOUNCE remains
different-family only, at every tier, with no exception. A Tier B task
that needs a SHIP verdict names a different-family grader in its
contract. Conditions for the exception: (1) the check is fully scripted
with ground truth fixed before the run; (2) the script and ground truth
are named in the contract; (3) the runner cannot edit the script or
ground truth in the same task; (4) any judgment call inside the check
voids the exception and routes to a different-family grader.
