---
schema_version: 1
agent_id: example-worker-machine
family: example-family
adapter_ref: example-adapter
model_ref: example-model-mid
capabilities:
  - name: machine_access
    scope: target/demo
    value: shell
    verified_at: 2026-12-03T11:00:00Z
    evidence_ref: example-evidence-1
    epoch: epoch-1
  - name: can_read
    scope: target/demo
    value: true
    verified_at: 2026-12-03T11:00:00Z
    evidence_ref: example-evidence-2
    epoch: epoch-1
  - name: can_write
    scope: target/demo
    value: true
    verified_at: 2026-12-03T11:00:00Z
    evidence_ref: example-evidence-3
    epoch: epoch-1
  - name: can_execute
    scope: target/demo
    value: true
    verified_at: 2026-12-03T11:00:00Z
    evidence_ref: example-evidence-4
    epoch: epoch-1
  - name: inline_receive
    scope: session
    value: true
    verified_at: 2026-12-03T11:00:00Z
    evidence_ref: example-evidence-5
    epoch: epoch-1
  - name: return_patch
    scope: session
    value: true
    verified_at: 2026-12-03T11:00:00Z
    evidence_ref: example-evidence-6
    epoch: epoch-1
limits:
  max_inflight: 1
  effort_points_per_24h: 48
---
# Example machine worker

Fake fixture card. Capability claims on this card are documentation
only. The router trusts receipts, not this file.
