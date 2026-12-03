#!/usr/bin/env python3
"""Run the shell test suite and write JUnit XML for the evidence gate.

Discovers tests/test-*.sh, runs each with bash, records one testcase per
script in junit.xml at the repo root, exits nonzero if any script fails.
Stdlib only.
"""
import glob
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    scripts = sorted(glob.glob(os.path.join(ROOT, "tests", "test-*.sh")))
    if not scripts:
        print("run_tests_junit: no tests/test-*.sh found", file=sys.stderr)
        return 2
    suite = ET.Element("testsuite", name="shell-tests")
    failures = 0
    for path in scripts:
        name = os.path.basename(path)
        start = time.time()
        proc = subprocess.run(
            ["bash", path], cwd=ROOT, capture_output=True, text=True)
        elapsed = time.time() - start
        case = ET.SubElement(
            suite, "testcase", classname="shell", name=name,
            time=f"{elapsed:.3f}")
        out = (proc.stdout or "") + (proc.stderr or "")
        print(f"--- {name}: exit {proc.returncode}")
        print(out, end="" if out.endswith("\n") else "\n")
        if proc.returncode != 0:
            failures += 1
            failure = ET.SubElement(
                case, "failure",
                message=f"{name} exited {proc.returncode}")
            failure.text = out[-4000:]
    suite.set("tests", str(len(scripts)))
    suite.set("failures", str(failures))
    suite.set("errors", "0")
    suites = ET.Element("testsuites")
    suites.append(suite)
    ET.ElementTree(suites).write(
        os.path.join(ROOT, "junit.xml"), xml_declaration=True,
        encoding="utf-8")
    print(f"run_tests_junit: {len(scripts)} tests, {failures} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
