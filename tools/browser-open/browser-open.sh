#!/usr/bin/env bash
# browser-open: generic adapter for the browser-open provider contract.
# See docs/browser-open.md. Exit 0 ok, 2 usage, 3 unavailable,
# 4 indeterminate (may have taken effect; do not retry blindly).
set -u

provider="${BROWSER_OPEN_PROVIDER:-}"

usage() {
  echo "usage: browser-open.sh check | open <http(s)://url>" >&2
  exit 2
}

cmd="${1:-}"
case "$cmd" in
  check)
    [ "$#" -eq 1 ] || usage
    ;;
  open)
    [ "$#" -eq 2 ] || usage
    url="$2"
    case "$url" in
      http://*|https://*) ;;
      *) echo "browser-open: invalid URL" >&2; exit 2 ;;
    esac
    case "$url" in
      *[[:space:][:cntrl:]]*) echo "browser-open: invalid URL" >&2; exit 2 ;;
    esac
    ;;
  *) usage ;;
esac

case "$provider" in /*) ;; *) provider="" ;; esac
if [ -z "$provider" ] || [ ! -x "$provider" ] || [ -L "$provider" ]; then
  echo "browser-open: unavailable (no provider configured)" >&2
  exit 3
fi

if [ "$cmd" = check ]; then
  "$provider" check
else
  "$provider" open "$url"
fi
rc=$?
case "$rc" in
  0|3|4) exit "$rc" ;;
  *) echo "browser-open: indeterminate (provider exit $rc)" >&2; exit 4 ;;
esac
