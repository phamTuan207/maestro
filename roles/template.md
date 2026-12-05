# Role card template

One file per agent in `roles/`. The frontmatter is machine-read by the
router and by Gate 6 (family comparison); the body is read by the agent
itself. Copy this template, rename the file to the agent's short name,
fill every field. Delete this file's instructional comments when you do.

```yaml
---
name: <short agent name, lowercase, no spaces>
description: <one or two sentences; this is the routing trigger. Say what
  work routes here and what never does.>
family: <canonical family string, exactly as listed in WORKFLOW.md
  section 2; Gate 6 compares this verbatim>
model_policy: <how models are chosen for this agent: per task level from
  the full list, never one fixed model; name the escalation rule>
access: <what the agent can reach: repo only, web, live machine via SSH,
  GUI control; state limits explicitly>
tools: <toolset summary>
max_parallel: <max concurrent tasks; 1 for implementers>
token_budget_weekly: <number where the provider reports usage, else
  "not reported; budget in tasks + wall time">
task_cap_weekly: <max tasks per week>
saturation: 80% of budget/cap used, or 2+ queued tasks, or quota/429 in
  last hour (see WORKFLOW.md section 2)
capabilities:
  - name: can_read
    scope: target/example
    value: true
    verified_at: "2026-01-01T00:00:00Z"
    evidence_ref: "receipts/example-worker-read.json"
    epoch: epoch-1
limits:
  max_inflight: 1
  effort_points_per_24h: 48
---
```

Capability notes:
- Legacy `name` maps to `agent_id`; legacy `max_parallel` maps to
  `limits.max_inflight`.
- `capabilities` entries are claims for humans to read. The router trusts
  only receipts from the local verifier (see `router/README.md`); a card
  without receipts routes as unknown.
- `limits` are advisory; actual caps come from coordinator policy.

Body sections, in order:

```markdown
# Role
<two or three sentences: what this agent is for>

## Goal
<the measurable outcome this agent is judged by>

## Accepts (inputs)
<what work arrives here, in what form>

## Returns (outputs)
<what leaves here, in what form; evidence template always>

## Never
<explicit non-goals and forbidden actions>

## Escalates when
<conditions that stop work and route upward: pushback triggers,
  contract problems, scope outside allowed files>

## Subscribes to
<board columns and event types this agent watches>
```

Rules that hold for every card:

- `family` is one canonical string, shared by every agent of that family.
  Two spellings for one family break Gate 6.
- No machine-specific values (addresses, ports, paths, account names) in
  cards. Access is described by capability, not by endpoint.
- Budgets are defaults until the first measured cycle revises them.
