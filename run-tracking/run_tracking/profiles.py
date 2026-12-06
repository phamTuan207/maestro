"""Launch profiles: SHAPES only.

A profile says how a kind of detached AI run is invoked and what
its default deadlines are. The templates here are generic shapes
with named parameters; real invocations, model choices, local
paths and mappings stay in local configuration and never land in
this repo (design: generic wrapper in Maestro, real profiles
local).

Defaults from the run-tracking decision: the check deadline is
60 minutes for all four kinds (codex, opencode, agy, fcc).
"""

from __future__ import annotations

CHECK_DEADLINE_S = 3600

PROFILES = {
    "codex": {
        # A detached run can never wait for an interactive
        # approval: the approval policy is pinned to "never" and
        # writes are bounded by the sandbox. Without this, codex
        # exec's write approval is auto-denied headlessly and the
        # run exits 0 having produced nothing (rehearsal run 01,
        # 2026-12-07: correctly surfaced by the wrapper as
        # publish_failed, product missing).
        "argv_template": [
            "codex", "exec", "--sandbox", "{sandbox}",
            "-c", 'approval_policy="never"',
            "-m", "{model}", "{prompt}",
        ],
        "check_deadline_s": CHECK_DEADLINE_S,
        "params": ["model", "prompt", "sandbox"],
        "defaults": {"sandbox": "workspace-write"},
    },
    "opencode": {
        "argv_template": ["opencode", "run", "-m", "{model}", "{prompt}"],
        "check_deadline_s": CHECK_DEADLINE_S,
        "params": ["model", "prompt"],
    },
    "agy": {
        "argv_template": ["agy", "-p", "{prompt}"],
        "check_deadline_s": CHECK_DEADLINE_S,
        "params": ["prompt"],
    },
    "fcc": {
        "argv_template": ["fcc-claude", "-p", "{prompt}"],
        "check_deadline_s": CHECK_DEADLINE_S,
        "params": ["prompt"],
    },
}


def render_command(kind: str, **params) -> list[str]:
    """Render a profile's argv from its template. Every template
    parameter must be supplied; an unknown kind or a missing
    parameter is an error, never a guess."""
    profile = PROFILES[kind]
    merged = {**profile.get("defaults", {}), **params}
    missing = [p for p in profile["params"] if p not in merged]
    if missing:
        raise ValueError(f"profile {kind} missing params: {missing}")
    argv = []
    for part in profile["argv_template"]:
        argv.append(part.format(**{k: str(v) for k, v in merged.items()}))
    return argv
