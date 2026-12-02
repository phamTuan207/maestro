#!/usr/bin/env bash
# dash-check: fail on em dash (U+2014) or en dash (U+2013) in docs.
# Usage: gates/dash-check.sh [file ...]  (default: staged markdown)
# Byte-level grep (LC_ALL=C) so it behaves the same everywhere;
# grep -P is not portable enough for this.
set -u
files=()
if [ "$#" -gt 0 ]; then
  files=("$@")
else
  while IFS= read -r f; do files+=("$f"); done < <(git diff --cached --name-only --diff-filter=ACM | grep -E '\.md$' || true)
fi
pat="$(printf '\xe2\x80\x94|\xe2\x80\x93')"
hits=0
for f in "${files[@]:-}"; do
  [ -n "$f" ] && [ -f "$f" ] || continue
  # Vendored third-party text is pinned upstream content, not kit docs.
  case "$f" in vendor/*) continue ;; esac
  if LC_ALL=C grep -nE "$pat" "$f" >/dev/null 2>&1; then
    echo "DASH HIT in $f:"
    LC_ALL=C grep -nE "$pat" "$f" | head -n 5
    hits=1
  fi
done
if [ "$hits" -ne 0 ]; then
  echo "dash-check: FAIL (em/en dash found; use comma, period, or hyphen)"
  exit 1
fi
echo "dash-check: clean"
