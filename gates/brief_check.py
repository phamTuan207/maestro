#!/usr/bin/env python3
"""brief_check: validate trace fields on brief/contract files.

Checks that contract and board files carry the fields the workflow
requires (trace_id, contract hash, test author, implementer, grader,
and grader family different from implementer family). Runs on files
given as arguments, or on PR-changed contract/board files in CI.

Usage:
  gates/brief_check.py [file ...]
  gates/brief_check.py --changed <base-ref>   (files changed vs base)
"""
import re
import subprocess
import sys

REQUIRED = ["trace_id", "Contract hash", "Test author", "Implementer", "Grader"]
CONTRACT_GLOBS = ("contracts/", "BOARD.md")


def check_file(path):
    problems = []
    try:
        text = open(path, encoding="utf-8").read()
    except OSError as exc:
        return [f"cannot read: {exc}"]
    # Template files with placeholders are exempt.
    if "<named agent" in text or "<id minted" in text:
        return []
    for field in REQUIRED:
        if not re.search(rf"{re.escape(field)}\s*[:|]\s*\S", text):
            problems.append(f"missing or empty field: {field}")
    impl = re.search(r"Implementer:\s*(.+)", text)
    grad = re.search(r"Grader:\s*(.+)", text)
    if impl and grad:
        fam = lambda s: (re.search(r"family[:\s]*([A-Za-z0-9_-]+)", s, re.I) or [None, s.strip()])[1].lower()
        if fam(impl.group(1)) == fam(grad.group(1)):
            problems.append("grader family equals implementer family (Gate 6)")
    return problems


def changed_files(base):
    out = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"],
        capture_output=True, text=True, check=True).stdout
    return [f for f in out.splitlines()
            if any(f.startswith(g) or f == g for g in CONTRACT_GLOBS)]


def main(argv):
    if argv and argv[0] == "--changed":
        files = changed_files(argv[1] if len(argv) > 1 else "HEAD~1")
    else:
        files = argv
    if not files:
        print("brief_check: no contract/board files to check")
        return 0
    failed = False
    for path in files:
        problems = check_file(path)
        if problems:
            failed = True
            print(f"brief_check FAIL {path}:")
            for p in problems:
                print(f"  - {p}")
        else:
            print(f"brief_check OK {path}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
