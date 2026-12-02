#!/usr/bin/env python3
"""Query a JSONL event log (schema: logging/schema.md). Stdlib only.

Usage:
  query.py LOG --trace <trace_id> --tree
  query.py LOG --trace <trace_id> --span <span_id> --ancestors
  query.py LOG --open-spans [--stale-minutes N]
  query.py LOG --since <ts> --until <ts> --grep <text>
  query.py LOG --tokens   (rollup per trace and per agent)
"""
import argparse
import json
import sys
from datetime import datetime, timezone


def load(path):
    events = []
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                print(f"warning: line {lineno} skipped ({exc})", file=sys.stderr)
    return events


def parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt(ev):
    agent = (ev.get("agent") or {}).get("name", "?")
    ev_ref = (ev.get("evidence") or {}).get("ref", "")
    return (f"{ev.get('ts','')} {ev.get('op','?')} agent={agent} "
            f"ok={ev.get('ok')} span={ev.get('span_id','')}"
            + (f" evidence={ev_ref}" if ev_ref else ""))


def tree(events, trace_id):
    rows = [e for e in events if e.get("trace_id") == trace_id]
    rows.sort(key=lambda e: e.get("ts", ""))
    by_span = {}
    for e in rows:
        by_span.setdefault(e.get("span_id"), []).append(e)
    children = {}
    roots = []
    for span in by_span:
        parent = None
        for e in by_span[span]:
            if e.get("parent_span_id"):
                parent = e["parent_span_id"]
                break
        if parent and parent in by_span and parent != span:
            children.setdefault(parent, []).append(span)
        else:
            roots.append(span)

    def walk(span, depth):
        for e in by_span.get(span, []):
            print("  " * depth + fmt(e))
        for child in children.get(span, []):
            walk(child, depth + 1)

    for root in roots:
        walk(root, 0)
    if not rows:
        print(f"no events for trace {trace_id}")


def ancestors(events, trace_id, span_id):
    parent_of = {}
    for e in events:
        if e.get("trace_id") == trace_id and e.get("parent_span_id"):
            parent_of[e.get("span_id")] = e["parent_span_id"]
    chain = [span_id]
    seen = {span_id}
    cur = span_id
    while cur in parent_of and parent_of[cur] not in seen:
        cur = parent_of[cur]
        chain.append(cur)
        seen.add(cur)
    print(" -> ".join(reversed(chain)))
    for span in reversed(chain):
        for e in events:
            if e.get("trace_id") == trace_id and e.get("span_id") == span:
                print(fmt(e))


def open_spans(events, stale_minutes):
    started, ended, last_progress = {}, set(), {}
    now = None
    for e in events:
        ts = parse_ts(e.get("ts"))
        if ts and (now is None or ts > now):
            now = ts
        span = e.get("span_id")
        if e.get("op") == "run_start":
            started[span] = e
        elif e.get("op") == "run_end":
            ended.add(span)
        if e.get("progress_marker") is True and ts:
            if span not in last_progress or ts > last_progress[span]:
                last_progress[span] = ts
    if now is None:
        now = datetime.now(timezone.utc)
    found = False
    for span, start in sorted(started.items()):
        if span in ended:
            continue
        found = True
        last = last_progress.get(span) or parse_ts(start.get("ts"))
        age_min = (now - last).total_seconds() / 60 if last else -1
        stale = " STALE" if age_min >= stale_minutes else ""
        print(f"open span={span} trace={start.get('trace_id','')} "
              f"agent={(start.get('agent') or {}).get('name','?')} "
              f"last_progress_age_min={age_min:.1f}{stale}")
    if not found:
        print("no open spans")


def grep(events, since, until, text):
    since_dt, until_dt = parse_ts(since), parse_ts(until)
    for e in events:
        ts = parse_ts(e.get("ts"))
        if since_dt and ts and ts < since_dt:
            continue
        if until_dt and ts and ts > until_dt:
            continue
        if text and text not in json.dumps(e):
            continue
        print(fmt(e))


def tokens(events):
    per_trace, per_agent = {}, {}
    for e in events:
        tok = e.get("tokens") or {}
        total = (tok.get("in") or 0) + (tok.get("out") or 0)
        if not total:
            continue
        per_trace[e.get("trace_id", "?")] = per_trace.get(e.get("trace_id", "?"), 0) + total
        name = (e.get("agent") or {}).get("name", "?")
        per_agent[name] = per_agent.get(name, 0) + total
    print("tokens per trace:")
    for k in sorted(per_trace):
        print(f"  {k}: {per_trace[k]}")
    print("tokens per agent:")
    for k in sorted(per_agent):
        print(f"  {k}: {per_agent[k]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("log")
    ap.add_argument("--trace")
    ap.add_argument("--tree", action="store_true")
    ap.add_argument("--span")
    ap.add_argument("--ancestors", action="store_true")
    ap.add_argument("--open-spans", action="store_true")
    ap.add_argument("--stale-minutes", type=float, default=15)
    ap.add_argument("--since")
    ap.add_argument("--until")
    ap.add_argument("--grep")
    ap.add_argument("--tokens", action="store_true")
    args = ap.parse_args()

    events = load(args.log)
    if args.trace and args.tree:
        tree(events, args.trace)
    elif args.trace and args.span and args.ancestors:
        ancestors(events, args.trace, args.span)
    elif args.open_spans:
        open_spans(events, args.stale_minutes)
    elif args.tokens:
        tokens(events)
    elif args.since or args.until or args.grep:
        grep(events, args.since, args.until, args.grep)
    else:
        ap.print_help()
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
