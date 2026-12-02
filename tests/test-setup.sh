#!/usr/bin/env bash
# Test setup.sh: scaffolds a temp project correctly and idempotently.
set -u
root="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
fail=0

bash "$root/setup.sh" "$tmp/proj" >/dev/null || { echo "FAIL: setup.sh exited nonzero"; fail=1; }

for f in AGENTS.md WORKFLOW.md BOARD.md roles/coordinator.md roles/template.md \
         contracts/evidence-contract.md contracts/task-contract.md \
         gates/named-gates.md gates/pii-scan.sh gates/brief_check.py \
         logging/schema.md logging/query.py metrics/metrics-design.md \
         docs/GLOSSARY.md docs/adr/0002-grading-independence.md \
         breakthroughs/README.md verification/SKILL.md \
         .pre-commit-config.yaml .github/workflows/orchestration.yml; do
  [ -f "$tmp/proj/$f" ] || { echo "FAIL: missing scaffolded file $f"; fail=1; }
done

# Idempotency: second run copies nothing new and keeps local edits.
echo "local edit" >> "$tmp/proj/BOARD.md"
out="$(bash "$root/setup.sh" "$tmp/proj")"
echo "$out" | grep -q "copied 0 file" || { echo "FAIL: second run was not idempotent: $out"; fail=1; }
grep -q "local edit" "$tmp/proj/BOARD.md" || { echo "FAIL: local edit was overwritten"; fail=1; }

# Scaffolded pii-scan runs clean on the scaffolded tree.
(cd "$tmp/proj" && bash gates/pii-scan.sh AGENTS.md WORKFLOW.md BOARD.md >/dev/null) \
  || { echo "FAIL: scaffolded pii-scan not clean on scaffolded docs"; fail=1; }

if [ "$fail" -eq 0 ]; then echo "test-setup: PASS"; else echo "test-setup: FAIL"; fi
exit "$fail"
