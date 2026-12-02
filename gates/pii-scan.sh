#!/usr/bin/env bash
# pii-scan: fail on personal information or person-framing in repo text.
# Scans the files given as arguments, or all tracked text files when run
# with no arguments. Patterns are deliberately generic (shapes, not a
# name list) plus a project denylist file if present.
#
# Usage:
#   gates/pii-scan.sh [file ...]
#   gates/pii-scan.sh --staged      (scan staged files, for pre-commit)
set -u

denylist_file="gates/pii-denylist.txt"

patterns=(
  # email addresses
  '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
  # IPv4 addresses (excluding 0.0.0.0 and 127.0.0.1 loopback examples)
  '\b([0-9]{1,3}\.){3}[0-9]{1,3}\b'
  # personal home paths
  '/home/[a-z][a-z0-9_-]+'
  '/Users/[a-z][a-z0-9_-]+'
  # credential shapes
  '(ghp|gho|github_pat)_[A-Za-z0-9_]+'
  'sk-[A-Za-z0-9]{20,}'
  'AKIA[0-9A-Z]{16}'
  '-----BEGIN [A-Z ]*PRIVATE KEY-----'
  # person-framing in repo text (engineering text only)
  '\bthe owner (wants|needs|asked|ordered|said)\b'
  '\bowner (wants|needs|asked|ordered)\b'
  '\bper (the )?owner\b'
)

files=()
if [ "${1:-}" = "--staged" ]; then
  while IFS= read -r f; do files+=("$f"); done < <(git diff --cached --name-only --diff-filter=ACM)
elif [ "$#" -gt 0 ]; then
  files=("$@")
else
  while IFS= read -r f; do files+=("$f"); done < <(git ls-files)
fi

hits=0
for f in "${files[@]:-}"; do
  [ -n "$f" ] && [ -f "$f" ] || continue
  case "$f" in
    gates/pii-scan.sh|gates/pii-denylist.txt) continue ;;
    # Vendored third-party code is pinned and hash-checked separately
    # (SOURCES.md); its example paths are not project personal data.
    vendor/*) continue ;;
    # Secret-scanner test fixtures use fake credential shapes on purpose.
    skills/hackathon-security/references/*.test.mjs) continue ;;
  esac
  # skip binary files
  grep -Iq . "$f" 2>/dev/null || continue
  for pat in "${patterns[@]}"; do
    # The security skill documents the private-key header shape itself;
    # quoting the pattern in that reference is not a leaked key.
    case "$f" in
      skills/hackathon-security/*)
        case "$pat" in *PRIVATE*) continue ;; esac ;;
    esac
    if grep -nE -- "$pat" "$f" | grep -vE '0\.0\.0\.0|127\.0\.0\.1|169\.254\.169\.254|example\.com|example\.org|\.example\b|noreply@github\.com|\.local\b|(team|support|hello|contact|info|sales)@|EXAMPLE|://[^ ]*/[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/' >/dev/null; then
      echo "PII-SCAN HIT in $f (pattern: $pat):"
      grep -nE -- "$pat" "$f" | grep -vE '0\.0\.0\.0|127\.0\.0\.1|169\.254\.169\.254|example\.com|example\.org|\.example\b|noreply@github\.com|\.local\b|(team|support|hello|contact|info|sales)@|EXAMPLE|://[^ ]*/[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/' | head -n 5
      hits=1
    fi
  done
  if [ -f "$denylist_file" ]; then
    while IFS= read -r term; do
      [ -n "$term" ] || continue
      case "$term" in '#'*) continue ;; esac
      if grep -nF "$term" "$f" >/dev/null; then
        echo "PII-SCAN DENYLIST HIT in $f (term: $term):"
        grep -nF "$term" "$f" | head -n 5
        hits=1
      fi
    done < "$denylist_file"
  fi
done

if [ "$hits" -ne 0 ]; then
  echo "pii-scan: FAIL (personal information or person-framing found)"
  exit 1
fi
echo "pii-scan: clean"
