# CI/CD: gates, hooks, and how to run them locally

Real checks, not documentation about checks. Everything here is
shell/python stdlib; no heavy frameworks. Two workflows run on push and
PR to `main`:

- `.github/workflows/ci.yml` (bundled skills): installs the vendored
  skills and verifies the install end to end on Linux and macOS. This is
  the skills half of the repo; it predates the orchestration kit and is
  unchanged.
- `.github/workflows/orchestration.yml` (orchestration kit): the three
  jobs below.

## Job: pii-scan

Script: `gates/pii-scan.sh` (denylist: `gates/pii-denylist.txt`).

Scans repo text for personal information and person-framing: email
shapes, IPv4 addresses, personal home paths, credential shapes (GitHub
tokens, API keys, private-key headers), person-framing phrases that
name an individual as the source of requirements, plus any literal
terms in the project denylist.

Failure it prevents: personal identifiers and individual-framing text
landing in a shared repo. Repo text is engineering text (AGENTS.md
invariant 7). A hit fails the build.

Run locally:

```bash
bash gates/pii-scan.sh            # all tracked files
bash gates/pii-scan.sh --staged   # staged files only (pre-commit mode)
bash gates/pii-scan.sh path/to/file.md
```

## Job: brief-check

Script: `gates/brief_check.py`.

Validates trace fields on PR-changed contract and board files
(`contracts/`, `BOARD.md`): trace_id, contract hash, test author,
implementer, and grader must be present, and the grader family must
differ from the implementer family (Gate 6). Template files with
placeholders are exempt.

Failure it prevents: tasks entering the board without the fields that
make them gradeable and traceable (no contract, no verdict; a verdict
that cannot be bound to its patch is not a verdict).

Run locally:

```bash
python3 gates/brief_check.py contracts/my-task.md BOARD.md
python3 gates/brief_check.py --changed origin/main
```

## Job: kit-tests

Runs the repo tests:

- `tests/test-query.sh`: `logging/query.py` against the sample trace
  fixture (tree, ancestors, open spans, token rollup).
- `tests/test-setup.sh`: `setup.sh` scaffolds a fresh project directory
  correctly and idempotently.
- `gates/dash-check.sh` over all markdown: no em dash (U+2014) or en
  dash (U+2013) in docs.

Failure it prevents: the kit's own tooling rotting silently (a query
tool that misreads traces, a setup script that scaffolds half a project,
docs drifting into a banned typographic marker).

Run locally:

```bash
bash tests/test-query.sh
bash tests/test-setup.sh
bash gates/dash-check.sh $(git ls-files '*.md')
```

## Pre-commit hooks

`.pre-commit-config.yaml` runs the same checks on staged files before
commit: pii-scan, dash-check, brief-check, plus trailing-whitespace,
end-of-file, and YAML syntax basics.

```bash
pip install pre-commit
pre-commit install
pre-commit run --all-files   # one-off full check
```

Pre-commit is the fast local layer; CI is the backstop. A check that
only exists in CI gets discovered late; a check that only exists
locally gets skipped. Both layers run the same scripts.
