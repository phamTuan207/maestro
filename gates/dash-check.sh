#!/usr/bin/env bash
# dash-check: fail on em dash (U+2014) or en dash (U+2013) in docs.
# Usage: gates/dash-check.sh [file ...]  (default: staged markdown)
set -u
files=()
if [ "$#" -gt 0 ]; then
  files=("$@")
else
  while IFS= read -r f; do files+=("$f"); done < <(git diff --cached --name-only --diff-filter=ACM | grep -E '\.md$' || true)
fi
hits=0
for f in "${files[@]:-}"; do
  [ -n "$f" ] && [ -f "$f" ] || continue
  # Vendored third-party text is pinned upstream content, not kit docs.
  case "$f" in vendor/*) continue ;; esac
  if grep -nP '\x{2014}|\x{2013}' "$f" >/dev/null 2>&1; then
    echo "DASH HIT in $f:"
    grep -nP '\x{2014}|\x{2013}' "$f" | head -n 5
    hits=1
  fi
done
if [ "$hits" -ne 0 ]; then
  echo "dash-check: FAIL (em/en dash found; use comma, period, or hyphen)"
  exit 1
fi
echo "dash-check: clean"
