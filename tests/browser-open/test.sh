#!/usr/bin/env bash
# Synthetic tests for the browser-open adapter and publication check.
set -u
root="$(cd "$(dirname "$0")/../.." && pwd)"
adapter="$root/tools/browser-open/browser-open.sh"
checker="$root/tools/browser-open/publication-check.sh"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
fails=0
expect() { # name expected actual
  if [ "$2" = "$3" ]; then echo "ok: $1"; else echo "FAIL: $1 (want $2 got $3)"; fails=1; fi
}

# Adapter: no provider -> unavailable.
BROWSER_OPEN_PROVIDER= "$adapter" check >/dev/null 2>&1; expect "no provider check" 3 $?
BROWSER_OPEN_PROVIDER= "$adapter" open https://example.com/ >/dev/null 2>&1; expect "no provider open" 3 $?
# Adapter: invalid URL -> usage, provider never called.
cat > "$tmp/provider" <<'EOF'
#!/usr/bin/env bash
echo "$@" >> "$PROVIDER_LOG"
case "$1" in
  check) exit 0 ;;
  open) case "$2" in *ambiguous*) exit 4 ;; *) exit 0 ;; esac ;;
esac
EOF
chmod +x "$tmp/provider"
export PROVIDER_LOG="$tmp/provider.log"; : > "$PROVIDER_LOG"
BROWSER_OPEN_PROVIDER="$tmp/provider" "$adapter" open 'javascript:alert(1)' >/dev/null 2>&1; expect "invalid url" 2 $?
BROWSER_OPEN_PROVIDER="$tmp/provider" "$adapter" check >/dev/null 2>&1; expect "provider check" 0 $?
BROWSER_OPEN_PROVIDER="$tmp/provider" "$adapter" open https://example.com/ >/dev/null 2>&1; expect "provider open" 0 $?
BROWSER_OPEN_PROVIDER="$tmp/provider" "$adapter" open https://example.com/ambiguous >/dev/null 2>&1; expect "indeterminate" 4 $?
grep -qx 'open https://example.com/' "$PROVIDER_LOG"; expect "url passed as data" 0 $?

# Publication check fixtures.
repo="$tmp/repo"; mkdir "$repo"; cd "$repo"
git init -q; git config user.email t@example.com; git config user.name Tester
echo clean > a.txt; git add a.txt; git commit -qm base; base="$(git rev-parse HEAD)"
echo more >> a.txt; git add a.txt; git commit -qm clean-change
"$checker" "$base" HEAD >/dev/null 2>&1; expect "clean range" 0 $?

# Marker added then removed must still block.
marker="PRIVATE-MARKER-$$"
printf '%s\n' "$marker" > "$tmp/dict.txt"
echo "$marker" > leak.txt; git add leak.txt; git commit -qm add
git rm -q leak.txt; git commit -qm remove
BROWSER_OPEN_PRIVATE_DICTIONARY="$tmp/dict.txt" "$checker" "$base" HEAD >/dev/null 2>&1; expect "removed marker blocks" 1 $?

# Marker only in a commit message blocks.
git reset -q --hard "$base"
echo x >> a.txt; git add a.txt; git commit -qm "note $marker"
BROWSER_OPEN_PRIVATE_DICTIONARY="$tmp/dict.txt" "$checker" "$base" HEAD >/dev/null 2>&1; expect "message marker blocks" 1 $?

# Symlink to a private path blocks.
git reset -q --hard "$base"
ln -s "/ho""me/someone/private" link; git add link; git commit -qm link
"$checker" "$base" HEAD >/dev/null 2>&1; expect "private symlink blocks" 1 $?

# Archive path blocks.
git reset -q --hard "$base"
echo x > bundle.zip; git add bundle.zip; git commit -qm archive
"$checker" "$base" HEAD >/dev/null 2>&1; expect "archive blocks" 1 $?

# Machine-local path blocks.
git reset -q --hard "$base"
mkdir local; echo x > local/config.txt; git add local/config.txt; git commit -qm localpath
"$checker" "$base" HEAD >/dev/null 2>&1; expect "local path blocks" 1 $?

if [ "$fails" -ne 0 ]; then echo "browser-open tests: FAIL"; exit 1; fi
echo "browser-open tests: PASS"
