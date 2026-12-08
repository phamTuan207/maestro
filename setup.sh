#!/usr/bin/env bash
# setup.sh: scaffold the multi-agent orchestration kit into a project.
#
# Usage:
#   ./setup.sh <target-dir> [--force]
#
# Copies the kit files (AGENTS.md, WORKFLOW.md, BOARD.md, roles/,
# contracts/, gates/, logging/, metrics/, docs/, breakthroughs/,
# verification/, CI workflow, pre-commit config) into <target-dir>.
# Idempotent: existing files are skipped unless --force is given.
set -u

src="$(cd "$(dirname "$0")" && pwd)"
target="${1:-}"
force="${2:-}"

if [ -z "$target" ]; then
  echo "usage: ./setup.sh <target-dir> [--force]" >&2
  exit 2
fi
mkdir -p "$target"
target="$(cd "$target" && pwd)"

copied=0
skipped=0
copy_one() {
  local rel="$1"
  local from="$src/$rel"
  local to="$target/$rel"
  [ -f "$from" ] || return 0
  if [ -e "$to" ] && [ "$force" != "--force" ]; then
    skipped=$((skipped + 1))
    return 0
  fi
  mkdir -p "$(dirname "$to")"
  cp "$from" "$to"
  copied=$((copied + 1))
}

for f in AGENTS.md WORKFLOW.md BOARD.md .pre-commit-config.yaml \
         .github/workflows/orchestration.yml \
         tools/browser-open/browser-open.sh \
         tools/browser-open/publication-check.sh; do
  copy_one "$f"
done

for d in roles contracts gates logging metrics docs breakthroughs verification; do
  if [ -d "$src/$d" ]; then
    while IFS= read -r f; do
      copy_one "${f#$src/}"
    done < <(find "$src/$d" -type f | sort)
  fi
done

chmod +x "$target"/gates/*.sh "$target"/gates/*.py "$target"/logging/query.py 2>/dev/null || true

echo "setup: copied $copied file(s), skipped $skipped existing file(s) in $target"
cat <<'EOF'
Next steps:
  1. Edit roles/*.md: rename example cards to your agents, set real
     family strings, budgets, and access.
  2. List your CLI families in WORKFLOW.md section 2 (one canonical
     string per family; Gate 6 compares them verbatim).
  3. Add project-specific personal markers to gates/pii-denylist.txt.
  4. Install hooks: pip install pre-commit && pre-commit install
  5. Put your first task on BOARD.md Backlog, freeze its contract with
     contracts/task-contract.md, and run the lifecycle in WORKFLOW.md.
EOF
