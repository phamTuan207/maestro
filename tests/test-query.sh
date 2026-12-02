#!/usr/bin/env bash
# Test logging/query.py against the sample trace fixture.
set -u
root="$(cd "$(dirname "$0")/.." && pwd)"
log="$root/tests/fixtures/sample-events.jsonl"
fail=0

out="$(python3 "$root/logging/query.py" "$log" --trace trace-demo --tree)"
echo "$out" | grep -q "brief_issued" || { echo "FAIL: tree missing brief_issued"; fail=1; }
echo "$out" | grep -q "span-worker" || { echo "FAIL: tree missing worker span"; fail=1; }
echo "$out" | grep -q "verdict" || { echo "FAIL: tree missing verdict"; fail=1; }

out="$(python3 "$root/logging/query.py" "$log" --trace trace-demo --span span-worker --ancestors)"
echo "$out" | grep -q "span-coord -> span-worker" || { echo "FAIL: ancestors chain wrong"; fail=1; }

out="$(python3 "$root/logging/query.py" "$log" --open-spans --stale-minutes 15)"
echo "$out" | grep -q "span-stuck" || { echo "FAIL: open span not reported"; fail=1; }
echo "$out" | grep -q "span-worker" && { echo "FAIL: closed span reported open"; fail=1; }

out="$(python3 "$root/logging/query.py" "$log" --tokens)"
echo "$out" | grep -q "trace-demo: 1200" || { echo "FAIL: token rollup wrong"; fail=1; }

if [ "$fail" -eq 0 ]; then echo "test-query: PASS"; else echo "test-query: FAIL"; fi
exit "$fail"
