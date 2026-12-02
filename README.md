# Muse Army Ranger

A reusable multi-agent orchestration setup kit, plus a bundled set of
installable agent skills. Adopt the kit in any project to get the whole
multi-agent workflow (roles, contracts, gates, board, logging, metrics,
CI) without redesigning it from scratch.

## Versions

- **ver3 (this branch, `main`)**: the orchestration kit described below,
  with the bundled skills from ver2 kept as installable content.
- **ver2 branch**: the previous skill-kit tree (skill installer contract,
  mode docs, coordination files), preserved unchanged.

## What is in ver3

| Path | What it is |
|---|---|
| `AGENTS.md` | 10 hard invariants + read-first pointers |
| `WORKFLOW.md` | Task lifecycle, router + model-per-situation policy, council protocol, pushback duty, breakthrough flow, load principle |
| `roles/` | Role card template + generic example cards (coordinator, primary/secondary coder CLI, independent reviewer, researcher, weak-model canary, remote agent) |
| `BOARD.md` | Task queue template: lifecycle columns, atomic claim, WIP limit 1 |
| `contracts/` | Evidence contract (report template, labels, claim table) + frozen task contract |
| `gates/` | Named verification gates (SHIP/BOUNCE, patch-bound verdicts) + runnable checks: `pii-scan.sh`, `brief_check.py`, `dash-check.sh` |
| `logging/` | JSONL event schema (trace/span/brief_hash, fail-closed identity) + `query.py` (stdlib: trace tree, ancestors, stall detection, token rollup) |
| `metrics/` | Metrics design: success/no-error bars, held-out protocol, sampling tiers, tokens per finished task, anti-gaming controls |
| `docs/` | Glossary, ADRs (core-first adoption, grading independence, tests-first, plan-before-execution, breakthrough flow, payback instrument), `ci-cd.md` |
| `verification/` | Verification skill skeleton: Launch, Doctor, Drive, Evidence, Cleanup + feature map |
| `breakthroughs/` | Delete-or-rewrite proposal flow + template |
| `setup.sh` | Scaffolds the kit into a new project (idempotent) |
| `.github/workflows/orchestration.yml` | CI: pii-scan, brief-check, kit tests |
| `.pre-commit-config.yaml` | The same checks on staged files |
| `skills/`, `install.sh`, `verify.sh` | Bundled installable agent skills (from ver2; installer unchanged) |

## Quickstart: orchestration kit

```bash
git clone https://github.com/phamTuan207/muse-army-ranger.git
cd muse-army-ranger
./setup.sh /path/to/your-project
```

Then, in your project:

1. Edit `roles/*.md`: rename the example cards to your agents, set real
   family strings, budgets, and access.
2. List your CLI families in `WORKFLOW.md` section 2 (one canonical
   string per family; Gate 6 compares them verbatim).
3. Add project-specific personal markers to `gates/pii-denylist.txt`.
4. Install hooks: `pip install pre-commit && pre-commit install`.
5. Run your first task through the lifecycle: put it on `BOARD.md`
   Backlog, freeze its contract (`contracts/task-contract.md`), tests
   first by an independent author, implement, grade with a
   different-family grader under the named gates, land, learn.

## Quickstart: bundled skills

```bash
./install.sh
./verify.sh
```

Installs the vendored skills under `skills/` into every applicable host
skills directory (backup-first), then verifies the install. The full v2
install contract (host matrix, pins, fallback paths) is on the `ver2`
branch; the scripts here are unchanged.

## The rules that make it work

- Evidence before claims; grader is never the author; tests first by an
  independent author; frozen contracts; push as you go.
- Council/debate only where being wrong is expensive (Tier A); blind
  round 0; dissent preserved.
- Pushback duty: a worker who sees a flaw in a brief stops and reports
  with evidence; challenges are answered, never penalized.
- Metrics with teeth: 90% bars certified only on held-out cases;
  mechanisms that do not pay back get dropped (ADR-0006).

Detail: `AGENTS.md`, `WORKFLOW.md`, `docs/GLOSSARY.md`, `docs/adr/`.
