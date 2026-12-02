# ADR-0001: Adopt orchestration core-first, reduced

Status: accepted.

Decision: adopt the multi-agent orchestration model core-first:
fail-closed identity resolution first, then evidence contract + named
gates + frozen task contracts; verification skill, CI hard layer,
persona skills, and router automation deferred until after the core is
in use and payback is proven against baseline.

Why: a full build-out up front costs tokens before any mechanism has
proven it pays; paperwork steps can secretly execute work that was meant
to stay paused.

Consequences: kill criterion applies (no payback = drop, not postpone).
The payback instrument (what counts, windows, minimum data, movement
rule) is defined in ADR-0006; the criterion may not fire on less data
than ADR-0006 requires.
