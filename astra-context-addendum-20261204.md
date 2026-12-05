# Addendum to Astra breakthrough context, 2026-12-04 23:30

Owner instruction 2026-12-04 23:30: add this issue to the Astra plan/context pack so the team researches and solves it together with Astra.

## Issue: fleet message miss (shallow fix in place)

- Incident 2026-12-04 23:21-23:28: Sia's confirmation request (run git commands inside freshly cloned repos) sat unread in her chat while the coordinator read only the newest message. Owner caught it, not the coordinator.
- Interim fix (owner's own words 23:29): read several recent messages per fleet chat instead of only the latest. Owner explicitly calls this a shallow workaround; a breakthrough better solution surely exists.
- Standing rule recorded in AGENTS.md line 81 (2026-12-04 23:28, amended 23:29).
- Same family as the approval-card blind spot (Problem A in the Astra breakthrough brief): the coordinator's fleet observation is lossy. The Maestro-level fix should make pending fleet needs (questions, blocks, approval cards) impossible to miss, not depend on the coordinator remembering to read deeper.
- For the team + Astra to research: what mechanism replaces manual message reading entirely (state polling, structured pending-needs channel, wake on change), proven by seeded-fault tests like the delivery proof bar.
- Second incident same night (2026-12-04 23:34): momo's clone report with a pending SSH-test question also sat unreplied while the coordinator was busy with the Tailscale rename; owner caught it again. Owner 23:35: note this too; in a multi-agent system, find a way to never miss anyone.

## Addendum 2026-12-05: blocked work must self-repair, not wait

Observed live 2026-12-05: a fleet Muse's PR was blocked by CI (PII scan
wording hits). The agent reported the block but did not fix and re-push
until the coordinator told it to. The standing blocked-command rule
(report at once) covers notification only, not repair.

Design requirement for Maestro: when an automated gate blocks an
agent's own work product (CI check, scan, test), the agent must fix
the cause and re-submit on its own, without waiting for a coordinator
instruction. Report the block and the fix, but do not stop at the
report. Bounded retries with the same failure signature escalate to
the coordinator instead of looping forever.

Owner confirmed 2026-12-05: this is an important part of the
multi-agent coordination system, to be reviewed and improved later.
