# BOARD.md: task queue

The board is the queue of frozen contracts and the single source of truth
for task state. It outlives any agent's context window. Nothing runs
off-board.

## Columns (mirror the WORKFLOW.md lifecycle)

```
Backlog -> Contracted -> Tests-first -> Implementing -> Grading -> Landed
Side states: Bounced (from Grading, back to Implementing), Stopped (any stage)
```

- **Backlog**: intake only. No contract yet. Coordinator triages from here.
- **Contracted**: contract frozen and hashed (test author + grader named,
  trace_id minted). Claimable.
- **Tests-first**: test author writing/freezing tests from the criteria.
- **Implementing**: one implementer, own worktree, pushback duty active.
- **Grading**: named gates running; grader is never the author; Tier A
  ship/bounce needs a different CLI family.
- **Landed**: shipped and pushed; evidence and verdict recorded.
- **Bounced**: a gate returned BOUNCE; returns to Implementing with the
  bounce reasons attached. Iteration cap from the contract still applies.
- **Stopped**: budget spent, iteration cap hit, blocker, or criterion
  proven impossible with evidence. A stopped task is not a failed worker.
  The stop report is mandatory.

## Claim rule (atomic, WIP limit 1)

- An agent claims a task by writing its name + claim timestamp into the
  entry's `Claim:` line. The claim is atomic: if the line is already
  filled, the task is taken; move on. Two agents never work the same task.
- WIP limit: **1 active task per agent** (Implementing or Grading stage).
  Nobody hoards the backlog. Research/grading lanes inside one task may
  fan out; the claim stays with the task owner.
- Only tasks matching the agent's role card (`roles/<agent>.md`) may be
  claimed. Tier A implementation: primary coder CLI. Tier B: secondary
  coder CLI. Mechanical: weak-model canary. Research/docs: researcher
  agents. Live verification: remote agents with machine access. Grading:
  the agent named in the contract, nobody else.

## Entry format

One block per task. Fields are mandatory unless marked optional.

```
### <task_id>: <one-line title>
- Tier: A | B
- Stage: Backlog | Contracted | Tests-first | Implementing | Grading | Landed | Bounced | Stopped
- Contract: <path + hash + revision>        (required from Contracted on)
- Test author: <agent + family>              (required from Contracted on)
- Implementer: <agent + family>              (required from Contracted on)
- Grader: <agent + family>                   (required from Contracted on)
- trace_id: <id minted in the contract>      (required from Contracted on)
- Claim: <agent + timestamp, empty = unclaimed>
- Evidence: <artifact paths, verdict record> (required at Grading on)
- Notes: <optional; challenges, bounce reasons, stop report link>
```

## History (append-only)

Stage changes are appended here, never edited in place above without a
history line. Format: `ts | task_id | from -> to | agent | evidence ref`.

| ts | task_id | transition | agent | evidence |
|---|---|---|---|---|
| (empty) | | | | |

## Tasks

### Backlog
(none)

### Contracted
(none)

### Tests-first
(none)

### Implementing
(none)

### Grading
(none)

### Landed
(none)

### Bounced
(none)

### Stopped
(none)
