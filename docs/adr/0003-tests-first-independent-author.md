# ADR-0003: Tests written first, by an independent author

Status: accepted.

Decision: tests are written before implementation, by an agent
independent from the implementer, derived from goal/acceptance criteria.
Implementer may not modify tests; test changes need a new contract
revision with reason. Enforced by the test-authorship gate (author
string + ordering deterministic, criteria traceability process).

Why: prevents agents writing tests that match code they already wrote
(self-fulfilling tests).
