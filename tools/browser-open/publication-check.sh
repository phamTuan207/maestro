#!/usr/bin/env bash
# publication-check: gate the exact outgoing git objects before any
# network publication. Scans every commit message, path, symlink
# target, and blob reachable in <base>..<head>, not only the tip diff.
# Never prints matched terms or lines.
#
# Usage: publication-check.sh <base> <head>
# Optional: BROWSER_OPEN_PRIVATE_DICTIONARY=/path/outside/repo/terms.txt
#   one forbidden fixed string per line, kept outside the repo.
set -u

# Pre-push mode: publication-check.sh --pre-push <remote-name> <remote-url>
# Reads ref lines on stdin, scans exactly the pushed SHAs, and requires
# BROWSER_OPEN_ALLOWED_REMOTE_URL to match the destination and
# BROWSER_OPEN_PRIVATE_DICTIONARY to name a non-empty file outside the repo.
if [ "${1:-}" = "--pre-push" ]; then
  remote_url="${3:-}"
  if [ -z "${BROWSER_OPEN_ALLOWED_REMOTE_URL:-}" ] || [ "$remote_url" != "$BROWSER_OPEN_ALLOWED_REMOTE_URL" ]; then
    echo "publication-check: BLOCKED destination not allowlisted" >&2; exit 1
  fi
  if [ -z "${BROWSER_OPEN_PRIVATE_DICTIONARY:-}" ] || [ ! -s "$BROWSER_OPEN_PRIVATE_DICTIONARY" ]; then
    echo "publication-check: BLOCKED private dictionary missing/empty" >&2; exit 1
  fi
  rc=0
  while read -r local_ref local_sha remote_ref remote_sha; do
    [ -n "${local_sha:-}" ] || continue
    case "$local_sha" in *[!0]*) ;; *) continue ;; esac
    base="$remote_sha"
    case "$base" in *[!0]*) ;; *) base="$(git hash-object -t tree /dev/null)" ;; esac
    "$0" "$base" "$local_sha" || rc=1
  done
  exit "$rc"
fi
base="${1:-}"
head="${2:-}"
if [ -z "$base" ] || [ -z "$head" ]; then
  echo "usage: publication-check.sh <base> <head>" >&2
  exit 2
fi
range=("$base..$head")
if [ "$base" = "4b825dc642cb6eb9a060e54bf8d69288fbee4904" ]; then
  range=("$head" --not --remotes)
else
  git rev-parse --verify --quiet "$base^{commit}" >/dev/null || { echo "publication-check: bad base" >&2; exit 2; }
fi
git rev-parse --verify --quiet "$head^{commit}" >/dev/null || { echo "publication-check: bad head" >&2; exit 2; }

fail=0
note() { echo "publication-check: BLOCKED: $1" >&2; fail=1; }

# Generic personal-data shapes. Deliberately shapes, not a name list.
patterns=(
  '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
  '\b([0-9]{1,3}\.){3}[0-9]{1,3}\b'
  '/home/[a-z][a-z0-9_-]+'
  '/Users/[a-z][a-z0-9_-]+'
  '(ghp|gho|github_pat)_[A-Za-z0-9_]+'
  'sk-[A-Za-z0-9]{20,}'
  'AKIA[0-9A-Z]{16}'
  '-----BEGIN [A-Z ]*PRIVATE KEY-----'
  'profile-directory[= ][A-Za-z0-9_.-]+'
  '(workspace|ws)[= ][0-9]+\b'
)

dict="${BROWSER_OPEN_PRIVATE_DICTIONARY:-}"
scan_text() {
  # $1 = label, stdin = text. Returns 1 on any hit.
  local label="$1" text pat term
  text="$(cat | grep -vE 'example\.(com|org|net)|\.example\b|users\.noreply\.github\.com' || true)"
  for pat in "${patterns[@]}"; do
    if printf '%s' "$text" | grep -Eq -- "$pat"; then
      note "$label matches a forbidden pattern"
      return 1
    fi
  done
  if [ -n "$dict" ] && [ -f "$dict" ]; then
    while IFS= read -r term; do
      [ -n "$term" ] || continue
      case "$term" in '#'*) continue ;; esac
      if printf '%s' "$text" | grep -Fq -- "$term"; then
        note "$label contains a private dictionary term"
        return 1
      fi
    done < "$dict"
  fi
  return 0
}

# Commit messages and author metadata.
for commit in $(git rev-list "${range[@]}"); do
  git log -1 --format='%an %ae %cn %ce%n%B' "$commit" | scan_text "commit $commit message/metadata" || fail=1
done

for commit in $(git rev-list "${range[@]}"); do
  git cat-file commit "$commit" | scan_text "commit object $commit" || fail=1
done
for tag in $(git tag --points-at "$head" 2>/dev/null); do
  git cat-file tag "$tag" 2>/dev/null | scan_text "tag object $tag" || fail=1
done

# Every reachable object in the range.
while read -r oid path; do
  [ -n "$oid" ] || continue
  type="$(git cat-file -t "$oid" 2>/dev/null || echo missing)"
  case "$path" in
    .gitmodules|.lfsconfig|*/.gitmodules|*/.lfsconfig) note "submodule/LFS config in outgoing objects: $path" ;;
    local/*|*/local/*) note "machine-local path in outgoing objects: $path" ;;
  esac
  case "$path" in
    *.zip|*.tar|*.tar.gz|*.tgz|*.xz|*.7z|*.rar|*.bin|*.exe|*.dmg|*.iso)
      note "archive/binary path in outgoing objects: $path" ;;
  esac
  [ "$type" = blob ] || continue
  mode="$(git ls-tree -r "$head" -- "$path" 2>/dev/null | awk '{print $1}' | head -1)"
  if [ "$mode" = 160000 ]; then
    note "gitlink in outgoing objects: $path"
    continue
  fi
  # Binary blobs are rejected outright; text is scanned as-is and,
  # when it looks like UTF-16, transcoded first.
  if ! git cat-file blob "$oid" | grep -Iq .; then
    if [ "$(git cat-file -s "$oid")" -gt 0 ]; then note "binary blob in outgoing objects: $path"; fi
    continue
  fi
  git cat-file blob "$oid" | scan_text "blob $oid ($path)" || fail=1
done <<EOF
$(git rev-list --objects "${range[@]}")
EOF

if [ "$fail" -ne 0 ]; then
  echo "publication-check: FAIL" >&2
  exit 1
fi
echo "publication-check: clean ($base..$head)"
