# Event log schema

One JSON object per line (JSONL), append-only. Every event in every log
(master event log, run logs, decision trails) carries the same core
fields so any two logs can be joined. Model: one trace per task, one
span per step, parent links reconstruct delegation. Without correlation
you get thousands of unlinked log lines; correlation IDs turn forensic
exercises into queries.

## Core fields (always present)

- `v`: schema version, integer, starts at 1. Pin it; consumers reject
  unknown majors.
- `ts`: RFC 3339 with timezone, wall time at event completion.
  Non-decreasing within a file.
- `event_id`: ULID or UUID, unique per event.
- `trace_id`: one per top-level task. Minted by whoever starts the task
  (the coordinator, in the brief); every descendant event carries it
  unchanged.
- `span_id`: one per unit of work (a brief execution, a tool call, a
  decision).
- `parent_span_id`: the span that caused this one. Coordinator span ->
  worker span -> sub-worker span forms the delegation tree. This field
  answers "which agent, caused by which instruction".
- `agent`: fail-closed identity object, never a bare string guess:
  `{"name": "...", "kind": "coordinator|cli|subagent|remote",
  "family": "...", "model": "...", "session": "..."}`. Identity must be
  proven (process/session evidence for CLIs, in-page identity for web
  agents). If identity cannot be proven, the event is written with
  `"agent": {"name": "unverified", ...}` and flagged, never silently
  attributed. A log line must prove the actor, not assume it.
- `task_id`: the brief or board item id.
- `op`: controlled vocabulary, see below.
- `ok`: boolean outcome of the op.
- `elapsed_ms`: service time for the op, excluding model think time
  before the call.
- `evidence`: pointer, never prose blob:
  `{"kind": "file|commit|pr|screenshot|log", "ref": "path or sha or url",
  "sha256": "optional"}`.
- `error`: null, or `{"class": "...", "msg": "..."}` with class from a
  small enum (tool_error, timeout, refusal, identity_unverified,
  rate_limit, assertion_failed, other).

## Optional fields by op

- `brief_hash`: sha256 of the brief text that caused this work. Written
  on `brief_issued` and copied onto every event the worker emits. This
  answers "which brief caused this bad action" even after the brief text
  is edited.
- `inputs_hash` / `outputs_ref`: hash of tool arguments; reference
  (path) to large outputs instead of inlining them.
- `tokens`: `{"in": n, "out": n}` on model-call events.
- `decision`: on decision events, `{"what": "...", "why": "...",
  "alternatives_rejected": ["..."]}`.
- `verdict`: on grading events, `{"result": "ship|bounce|pass|fail",
  "grader": "<agent object>", "criteria_ref": "..."}`. Grader identity
  uses the same fail-closed agent object; the grader-versus-author check
  is then a field comparison, not a prose claim.
- `progress_marker`: boolean: true when the event records real progress;
  false for heartbeats and polls. Stall detection reads only true
  markers.

## Correlation rules

1. The coordinator mints `trace_id` when it issues a brief and puts it
   in the brief text. The worker echoes it in every event. Sub-workers
   inherit it and set `parent_span_id` to the worker's span.
2. CLI agents get the trace_id and span_id in their prompt file; their
   wrapper scripts stamp events. If a CLI cannot stamp events itself,
   the launching wrapper emits `cli_start` and `cli_end` events with the
   CLI's log file as evidence ref.
3. Cross-machine: events from different machines share the same
   trace_id; merges join by ts and trace_id, never by file position.
4. Clock discipline: all timestamps carry an explicit offset; if a
   file's ts goes backwards, the checker flags it.

## Op vocabulary

- `brief_issued`: coordinator sends a task. Fields: task_id, brief_hash,
  assignee agent object, allowed files, acceptance criteria ref, grader
  named. This is the root of attribution.
- `brief_accepted` / `brief_refused`: worker starts or pushes back, with
  reason.
- `action`: one tool call or GUI action. Fields: tool name,
  inputs_hash, target ref, elapsed_ms, ok.
- `tool_result`: only when the result is decision-relevant or an error;
  otherwise fold into `action` (ok + outputs_ref).
- `decision`: any choice between alternatives (the fail -> thinking ->
  try -> decision chain). Fields: decision object + evidence pointer.
- `error`: every failure, with class and the span it happened in. Errors
  are never sampled away.
- `verdict`: grader ship/bounce with criteria ref.
- `handoff`: agent A passes work to agent B (new span, parent link).
- `heartbeat`: progress_marker false, at most one per minute per running
  span; exists only so stall detection can tell "alive but stuck" from
  "dead".
- `run_start` / `run_end`: span lifecycle with outcome enum (done,
  failed, timeout, invalid, killed).

## What to skip

- Full prompt/response bodies in the event log. Store them in the run
  directory as files, reference by path + hash.
- Screenshot bytes inline. Path + sha256 only.
- Token-by-token streaming, partial tool outputs, repeated identical
  polls.
- Anything secret-shaped: redacted or dropped at write time, never
  "logged then cleaned".
- Free-text diary prose. If it is not an op with fields, it does not go
  in.

## Redaction at write time

Redaction happens in the writer, before the line touches disk, never
downstream:

1. Pattern scrub: assignments for password/token/api-key/secret/bearer,
   common token shapes, private-key headers, long hex/base64 blobs over
   a length threshold that look like credentials.
2. Field-level policy: `inputs_hash` instead of raw arguments for
   anything that can carry secrets.
3. Fail-closed on doubt: if a value matches a secret pattern and cannot
   be confidently redacted, replace the whole field with
   `[REDACTED-FIELD]`. A missing field is recoverable; a leaked secret
   in an append-only log is not.
4. Repo slices of the log go through the same pii-scan as any repo text
   (see `docs/ci-cd.md`).

## Incident-review procedure

Given a bad outcome (wrong action, wrong recipient, fabricated
evidence, silent stall), run these in order. `query.py` implements them.

1. Find the outcome event. Search by time window + symptom.
   `query.py LOG --since <ts> --until <ts> --grep <symptom>`
2. Reconstruct the delegation tree for that trace.
   `query.py LOG --trace <trace_id> --tree`
3. Attribute the action. Walk parents up to the `brief_issued` event;
   its `brief_hash` identifies the exact brief text version that caused
   the work.
   `query.py LOG --trace <trace_id> --span <span_id> --ancestors`
4. Find the first wrong step. Within the tree, scan decisions in ts
   order; the first `decision` or `action` whose evidence pointer does
   not support its claim is the fault origin.
5. Check the grader. Find the `verdict` event for the span; confirm the
   grader agent differs from the author and the family differs for
   ship/bounce. A missing verdict means the work shipped ungraded: that
   is itself the finding.
6. Stall variant: list open spans (run_start without run_end) and their
   last `progress_marker: true` event age.
   `query.py LOG --open-spans --stale-minutes 15`
7. Record the finding as a superseding decision event (never edit
   history), and if the cause is a class of error, convert it into a
   check (test, lint rule, gate): every agent mistake becomes structure,
   not a longer prompt.

## Cost and noise controls

- Metadata always, content by reference: events stay small (hashes and
  pointers), bodies live in run dirs.
- Sampling: 100 percent of errors, decisions, verdicts, briefs,
  handoffs. Deep content (full tool outputs) only for failed spans and a
  10 to 20 percent sample of successful ones.
- Heartbeat cap: one per minute per span, progress_marker false.
- Token/cost attribution: `tokens` on model-call events, rolled up per
  trace and per agent by query.py; alert thresholds: cost per task
  spike, steps per task climbing, tool error rate rise.
- Retention: full content files in run dirs, 90 days then archive;
  event metadata kept indefinitely. Append-only everywhere; corrections
  are superseding events.
