"""Resolver: process identity and the cross-tick classification of
a run's supervision state (design H4/H5).

Process identity is (boot_id, pid, start_ticks): start ticks are
field 22 of /proc/<pid>/stat, parsed after the last ')' because the
comm field may itself contain spaces and parentheses.

Classification is evidence-based and conservative: a state is only
called interrupted on POSITIVE evidence (a recorded child tuple
that is verifiably dead). Missing or unverifiable evidence yields
supervision_unverifiable or a window state, never an interruption
and never permission to re-run.
"""

from __future__ import annotations

import os
from pathlib import Path

SHIM_EXIT_NO_RELEASE = 75


def boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def proc_tuple(pid: int) -> tuple[str, int, int] | None:
    """(boot_id, pid, start_ticks) for a live pid, else None."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    rparen = stat.rfind(")")
    if rparen < 0:
        return None
    rest = stat[rparen + 2:].split()
    # rest[0] is field 3 (state); starttime is field 22.
    try:
        start_ticks = int(rest[22 - 3])
    except (IndexError, ValueError):
        return None
    return (boot_id(), pid, start_ticks)


def tuple_alive(recorded: dict) -> bool | None:
    """True if the recorded tuple names a live process with the
    same identity, False if the pid is verifiably gone or reused,
    None if identity cannot be checked (different boot)."""
    if recorded.get("boot_id") != boot_id():
        return None
    current = proc_tuple(int(recorded["pid"]))
    if current is None:
        return False
    return current[2] == int(recorded["start_ticks"])


def find_shims(run_id: str, shim_path: str) -> list[dict]:
    """Scan /proc for a surviving blocked shim of this run: the
    pinned shim program with this run id in its argv."""
    found = []
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        parts = [p.decode(errors="replace") for p in raw.split(b"\0") if p]
        # The shim is a shebang script: the kernel execs the
        # interpreter, so the run-shim element sits after the
        # interpreter elements in cmdline (e.g. ['python3',
        # '/abs/bin/run-shim', '--run-id', ...]), not at index 0.
        # Locate it wherever it sits, then require the next two
        # elements to be '--run-id' and this run id.
        is_shim = any(
            (part == shim_path or part.endswith("/run-shim"))
            and parts[i + 1:i + 3] == ["--run-id", run_id]
            for i, part in enumerate(parts)
        )
        if is_shim:
            tup = proc_tuple(int(entry.name))
            if tup is not None:
                found.append(
                    {"boot_id": tup[0], "pid": tup[1], "start_ticks": tup[2]}
                )
    return found


def classify(registry, run_id: str, shim_path: str) -> dict:
    """Classify a run from its evidence files. Returns a dict with
    'supervision' one of:
    - unregistered: no request on file
    - intent_only: request, no started, no surviving shim
    - start_unverifiable_window: request, no started, but a shim
      survives (adoptable; never 'never started' yet)
    - running: started, child tuple verifiably alive
    - child_dead_no_terminal: started, child tuple verifiably
      dead, no terminal (positive evidence for the interruption
      path)
    - supervision_unverifiable: started exists but the child
      identity cannot be checked (e.g. another boot's tuple)
    - terminal: a valid terminal record exists
    - torn_terminal: a terminal file exists but does not parse
    """
    run_dir = registry.run_dir(run_id)
    if registry.read_request(run_id) is None:
        return {"supervision": "unregistered"}
    t_status, _ = registry.read_terminal(run_id)
    if t_status == "ok":
        return {"supervision": "terminal"}
    if t_status == "torn":
        return {"supervision": "torn_terminal"}
    started_path = run_dir / "started.json"
    if started_path.exists():
        import json

        started = json.loads(started_path.read_text())
        alive = tuple_alive(started["child"])
        if alive is True:
            return {"supervision": "running", "started": started}
        if alive is False:
            return {"supervision": "child_dead_no_terminal", "started": started}
        return {"supervision": "supervision_unverifiable", "started": started}
    shims = find_shims(run_id, shim_path)
    if shims:
        return {"supervision": "start_unverifiable_window", "shims": shims}
    return {"supervision": "intent_only"}
