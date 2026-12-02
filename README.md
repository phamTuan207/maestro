<div align="center">

![Maestro banner](assets/maestro-banner.svg)

# Maestro

**Multi-agent orchestration kit for coding agents.**

Frozen contracts, tests first, independent grading, evidence or it did not happen.

[![CI](https://github.com/phamTuan207/maestro/actions/workflows/ci.yml/badge.svg)](https://github.com/phamTuan207/maestro/actions/workflows/ci.yml)
[![orchestration](https://github.com/phamTuan207/maestro/actions/workflows/orchestration.yml/badge.svg)](https://github.com/phamTuan207/maestro/actions/workflows/orchestration.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![node >= 22](https://img.shields.io/badge/node-%3E%3D22-339933?logo=node.js&logoColor=white)](https://nodejs.org/)
[![platform](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-6366f1)](#quickstart)
[![version: ver3](https://img.shields.io/badge/version-ver3-8b5cf6)](#versions)

[Why it exists](#why-it-exists) · [The pipeline](#the-pipeline) · [Quickstart](#quickstart) · [What is inside](#what-is-inside) · [Rules](#rules-worth-keeping) · [Docs](#documentation)

</div>

## Why it exists

Most failures in agent teams are process failures, not model failures. A patch gets graded by the model that wrote it. Tests come from the implementer. A green CI run gets reported as done. A verdict stays quoted after a rebase invalidated it.

Maestro puts those rules into files, named gates, and a board that outlives any context window. It does not make agents smarter. It makes sloppy work hard to call done.

## Versions

| Version | Location | What it is |
|---|---|---|
| **ver3** | `main`, current | The orchestration kit described here, with the ver2 skills kept as installable content. |
| **ver2** | `ver2` branch | The earlier skill kit tree, preserved unchanged. |

## The pipeline

Eight stages, fixed order, judgment inside the stages only:

```mermaid
flowchart LR
  IN["Intake<br/>board backlog"] --> TR["Triage<br/>tier A or B"]
  TR --> CO["Contract<br/>frozen and hashed"]
  CO --> TF["Tests first<br/>independent author"]
  TF --> IM["Implement<br/>one agent, own worktree"]
  IM --> GR["Grade<br/>different-family grader"]
  GR -->|BOUNCE| IM
  GR -->|SHIP| LA["Land<br/>small pushed commits"]
  LA --> LE["Learn<br/>mistake becomes a check"]
```

One implementer per task. Research and grading lanes may fan out, but they never write the same files or drive the same GUI. A stopped task is not a failed worker: budget spent, iteration cap hit, or a blocker proven with evidence all stop the task with a report.

## Two ways to adopt

```mermaid
flowchart LR
  R["Maestro repo"] --> A["setup.sh<br/>orchestration kit into your project"]
  R --> B["install.sh<br/>skills into every detected host"]
  A --> C["CI and pre-commit<br/>run the same gates"]
  B --> D["verify.sh<br/>proves the loop, not just files"]
```

The two paths are independent. Take the kit, the skills, or both.

## Quickstart

### Adopt the orchestration kit

```bash
git clone https://github.com/phamTuan207/maestro.git
cd maestro
./setup.sh /path/to/your-project
```

`setup.sh` is idempotent: existing files are skipped unless `--force` is passed. Then, in the target project:

1. Edit `roles/*.md`. Rename example cards, set real family strings, budgets, and access.
2. List CLI families in `WORKFLOW.md` section 2. One canonical string per family, because Gate 6 compares them verbatim.
3. Add project-specific personal markers to `gates/pii-denylist.txt`.
4. Install hooks: `pip install pre-commit && pre-commit install`.
5. Put a task on `BOARD.md` Backlog, freeze its contract, write tests first with an independent author, implement, grade under the named gates, land, then learn.

### Install the bundled skills

```bash
./install.sh --dry-run   # see the plan, write nothing
./install.sh
./verify.sh              # run in a NEW host session, after reload
```

Supported hosts are Claude Code, Codex, OpenCode, Gemini, Hermes, Copilot, Muse, and CommandCode. Use `--hosts=LIST` to select hosts, plus `--skip-hooks`, `--skip-mcp`, `--skip-eyes`, or `--no-warm` to limit best-effort steps.

Requirements: Linux or macOS, Python 3, and git. Node 22+ is needed for the hook, MCP, and Playwright steps. A step that cannot complete is reported as `PENDING` with the exact manual command, never hidden as a success. Vendored pins are never auto-upgraded at install time; `scripts/check-versions.sh` only warns about drift.

## What is inside

### Operating system

| Path | What it is |
|---|---|
| `AGENTS.md` | 10 hard invariants and read-first pointers |
| `WORKFLOW.md` | Task lifecycle, router and model-per-situation policy, council protocol, pushback duty, breakthrough flow, load principle |
| `roles/` | Role card template plus example cards: coordinator, primary and secondary coder, independent reviewer, researcher, weak-model canary, remote agent |
| `BOARD.md` | Task queue: lifecycle columns, atomic claim, WIP limit 1 |
| `contracts/` | Evidence contract (report template, labels, claim table) plus the frozen task contract |

### Guardrails

| Path | What it is |
|---|---|
| `gates/` | Named SHIP/BOUNCE gates and runnable checks: `pii-scan.sh`, `brief_check.py`, `dash-check.sh` |
| `logging/` | JSONL event schema (trace, span, brief hash, fail-closed identity) plus `query.py` for trace trees, ancestors, stall detection, token rollup |
| `metrics/` | Success and error-free bars, held-out protocol, sampling tiers, tokens per finished task, anti-gaming controls |
| `docs/` | Glossary, ADRs, and `ci-cd.md` |
| `verification/` | Verification skill skeleton: Launch, Doctor, Drive, Evidence, Cleanup, plus a feature map |
| `breakthroughs/` | Delete-or-rewrite proposal flow and template |
| `setup.sh` | Scaffolds the kit into a new project, idempotently |
| `.github/workflows/` | `ci.yml` for install and verify on Linux and macOS, `orchestration.yml` for pii-scan, brief-check, kit tests |
| `.pre-commit-config.yaml` | The same checks on staged files |

### Bundled skills

| Path | What it is |
|---|---|
| `skills/` | Frontend kit and judge, taste references, ThreeUI, plus mobile, backend, security, networking, evidence, and rehearsal skills |
| `vendor/` | Pinned GSAP skills, Impeccable, Taste, and UI UX Pro Max reference data |
| `install.sh` | Backup-first installer into every detected host skills directory |
| `verify.sh` | Verifies presence, pin lockstep, deterministic gate, Playwright eyes, and hook/MCP wiring |
| `SOURCES.md` | Upstream pins, licenses, kit patches, and SHA-256 manifest location |

## Rules worth keeping

- **Evidence before claims.** No done, fixed, installed, or pass claim without fresh same-run evidence in the report template. A send receipt is not delivery. An end-state screenshot is not a test.
- **Grader is never the author.** Ship and bounce verdicts come from a different CLI family. CI green is not a verdict. The verdict binds to the patch by contract hash, verdict SHA, diff hash, case id, and evidence hash.
- **Tests first, independent author.** Tests are derived from acceptance criteria and frozen before implementation. The implementer may not edit them.
- **Frozen contracts.** Criteria, bounds, test author, and grader are fixed before the first work loop.
- **Pushback duty.** A worker who sees a flaw in a brief stops and reports with evidence. A well-evidenced challenge that overturns a brief counts as a successful outcome.
- **Ponytail for code.** Smallest complete change, standard library before new dependencies, no unrequested abstraction, one small test for non-trivial logic. Validation, security, error handling, and accessibility are never cut.
- **A repeated mistake becomes a check**, not a longer prompt. Architecture first, then types or lint, then a test, then docs.
- **Machine-specific state stays off the repo.** Paths, ports, profiles, and credentials live on the machine.
- **Cleanup after use.** Test windows, sessions, and processes started by a run are stopped and verified dead.

## What this kit does not do

- It does not turn CI green into a SHIP verdict.
- It does not keep a verdict valid after a rebase.
- It does not let the builder grade its own work.
- It does not upgrade vendored pins silently at install time.
- It does not put host paths or credentials into tracked files.

## Documentation

- [AGENTS.md](AGENTS.md) and [WORKFLOW.md](WORKFLOW.md): start here.
- [docs/GLOSSARY.md](docs/GLOSSARY.md): shared vocabulary.
- [docs/adr/](docs/adr/): core-first adoption, grading independence, tests first, plan before execution, breakthrough flow, payback instrument.
- [docs/ci-cd.md](docs/ci-cd.md): what each gate prevents and how to run it locally.
- [gates/named-gates.md](gates/named-gates.md) and [contracts/evidence-contract.md](contracts/evidence-contract.md): verdicts and reports.
- [logging/schema.md](logging/schema.md) and [metrics/metrics-design.md](metrics/metrics-design.md): how work is measured.
- [SOURCES.md](SOURCES.md): provenance and license notes.

## License

MIT. See [LICENSE](LICENSE). Vendored trees keep their own licenses, pins record both tag and commit, and `vendor/SHA256SUMS` detects hand edits outside the re-pin process.
