# AGENTS.md

Pointer plus hard invariants for any project that adopts this kit. Detail
lives in the files named below, loaded on demand. If this file and a linked
file disagree, the linked file wins and this file gets fixed.

## Read first

- The operating system: `WORKFLOW.md` (task lifecycle, router, council
  protocol, pushback duty, breakthrough flow).
- Your role: your card in `roles/` (frontmatter `description` is the routing
  trigger; `family` is the canonical family string).
- Taking or writing a task: `contracts/task-contract.md` (frozen contract)
  and `BOARD.md` (the queue).
- Reporting results: `contracts/evidence-contract.md` (report template,
  evidence-state labels, claim table).
- Grading: `gates/named-gates.md` (named gates, verdict binding).
- Logging: `logging/schema.md` (event fields, op vocabulary).

## Bundled skills install

This repo also ships installable agent skills under `skills/` (vendored,
pinned; see `SOURCES.md`). Install them with `./install.sh`, verify with
`./verify.sh`. The full v2 install contract (host matrix, pins, fallback
paths) is preserved on the `ver2` branch; the scripts on this branch are
unchanged and keep working.

## Hard invariants

1. **Evidence before claims.** No claim of done, fixed, delivered, installed,
   running, or pass without fresh same-run evidence in the report template.
   A send receipt is not delivery; an end-state screenshot is not a test.
   Reports that break this are returned unread.
2. **Test like a normal user.** User-facing behavior is proven by entering
   the way a user enters (search or homepage) and clicking through the
   visible UI. No deep links, direct commands, internal setters, or
   test-only endpoints as proof. Every test brief states the user entry
   point and the forbidden shortcuts; evidence shows entry, path, action,
   and resulting state.
3. **Grader is never the author.** Ship or bounce verdicts come from a
   different CLI family than the author, at every tier (Tier B mechanical
   checks with scripted ground truth record PASS/FAIL, never SHIP). CI
   green is not a verdict. A verdict binds to the graded patch by
   (contract hash, verdict SHA, diff hash, case id, evidence hash); a
   rebase invalidates it.
4. **Tests first, independent author.** Tests are written before
   implementation, by an agent who is not the implementer, derived from the
   acceptance criteria. The implementer may not modify tests; a test change
   is a new contract revision with a stated reason.
5. **Frozen contracts.** Acceptance criteria, bounds, test author, and
   grader are fixed before the first work loop. No contract, no verdict.
6. **Ponytail for code.** Smallest complete change; reuse what exists before
   writing; standard library and platform before new dependencies; no
   unrequested abstraction; one small test for non-trivial logic; never cut
   validation, security, error handling, or accessibility.
7. **Repo text is engineering text.** Commits, PRs, and docs read like
   developers working together: no personal information, no framing around
   any individual. The pii-scan in CI and pre-commit enforces this; a scan
   failure is a hard stop.
8. **Machine-specific layer stays on the machine.** Anything tied to one
   host (paths, ports, profiles, credentials) lives outside the repo. The
   repo stays generic.
9. **Push as you go.** Work lands in small pushed commits, not one big
   local pile. Commit with an explicit pathspec, immediately after staging.
10. **Cleanup after use.** Test windows, sessions, and processes you
    started are stopped when done, verified dead, never left running. Close
    test instances by recorded pid, never by killing whatever holds focus.

## When a rule here fails twice

A repeated mistake becomes a check, not a longer prompt: architecture
first, then types or lint, then a test, then docs. Name the level that now
prevents it.
