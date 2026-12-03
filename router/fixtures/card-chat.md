---
schema_version: 1
agent_id: example-worker-chat
family: example-family
adapter_ref: example-adapter
model_ref: example-model-mid
capabilities:
  - name: inline_receive
    scope: session
    value: true
    verified_at: 2026-12-03T11:00:00Z
    evidence_ref: example-evidence-7
    epoch: epoch-1
  - name: return_patch
    scope: session
    value: true
    verified_at: 2026-12-03T11:00:00Z
    evidence_ref: example-evidence-8
    epoch: epoch-1
limits:
  max_inflight: 1
  effort_points_per_24h: 48
---
# Example chat worker

Fake fixture card with inline delivery only. No machine access.
