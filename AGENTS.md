# AGENTS.md - Install and use contract for frontend-agent-kit v2

> This file is the machine-readable install contract. If a user gave you only
> the repo link, this file is your instruction set. Follow it in order. Do not
> improvise replacements for a failing command: report the exact error and
> stop at that step.

## 0. What this repo is

A vendored, pinned frontend skill kit (Linux/macOS) for Claude Code, Codex,
OpenCode, Gemini CLI, GitHub Copilot, Hermes Agent, Muse Code,
CommandCode (`cmd`) and Cursor. Contents: orchestrator skill `frontend-kit`,
Impeccable 4.8.2 (engine 0.1.21), 8 official GSAP skills, `threeui`,
`ui-ux-pro-max-reference` (2.15.0), `taste-reference` (taste-skill 2.5.1),
`frontend-design` (Anthropic's skill, vendored verbatim; see
`skills/frontend-design/SOURCE.md`), `frontend-judge`, `mobile-kit`.
Pins and licences: `SOURCES.md`.

Browser windows on a host follow `docs/browser-open.md`: check provider
readiness before browser work, never fall back silently.

Built for daily use. Acceptance test: vague brief -> 60% slop-free output ->
user feedback. Host breadth matters, but where a trade-off appears, usability
wins over a marginal host's compatibility.

## Decisions (recorded 2026-11-10, v2 fix round R3)

The phase-1 `research/SYNTHESIS.md` is a historical record and is NOT
edited. Where it disagrees with a decision below, the decision below
governs.

- (a) Taste is the DEFAULT taste layer on every build, not only on request.
- (b) `frontend-design` name collision: the kit copy under
  `skills/frontend-design/` is the pinned one and wins; remove a redundant
  official install, not the kit copy.
- (c) `allowed-tools` is OpenCode-variant-only. Canonical skills omit it;
  only the generated OpenCode variant of Impeccable emits it.
- (d) Impeccable is pinned to 4.8.2 / engine 0.1.21 (upstream tags
  `skill-v4.8.2` and `engine-v0.1.21`). All docs say 4.8.2 / 0.1.21.
- (e) Template tokens use Newsreader / IBM Plex Sans / IBM Plex Mono. The
  earlier synthesis faces (Instrument Serif/Sans, Geist Mono) sit on the
  detector's overused-font list and are superseded as defaults. Numeric
  scales in `skills/frontend-kit/templates/design/tokens.css` are unchanged.
- (f) The grader must be independent: a fresh judge sub-agent, a different
  model, or a different agent instance with no production history of the
  build. The same instance grading its own work is forbidden.
  `skills/frontend-kit/scripts/run-log.mjs` enforces this.
- (g) Three different Muse products. `muse` host = Muse agent runtime,
  installs only to `~/workspace/custom-skills/`. Muse Code = CLI reading
  `~/.agents/skills/`, no dedicated `--hosts` value. Muse app (chat) = no
  install path, paste packet only (`templates/install/muse-app-pack.md`).
- (h) Shared `~/.agents/skills` collision: first host in the normalised
  order `claude codex opencode gemini hermes copilot muse cmd` wins the
  dir and its variant. Precedence between a host's own dir and the shared
  dir is verified only for Gemini CLI (shared dir wins); treat other hosts
  as untested.
- (i) Human-eye acceptance bar is 60% slop-free. The per-round gate (at
  least 4 on every axis) is unchanged. Stated in
  `skills/frontend-kit/references/grader-rubric.md` and
  `skills/frontend-kit/references/stop-rules.md`.
- (j) Buffet mode (autonomous multi-agent loop, Figma as human handoff) is
  a first-class requirement, built after the main push. Runbook:
  `BUFFET-MODE.md`. Honest limits: Figma MCP write-back is beta and
  remote-only; `html_to_figma` yields plain layers, not components; the
  Variables REST API is Enterprise-only; Figma is never in the gate.

## 1. Install contract

Execute these steps in order. Report after step 6 using the format there.

### Step 1 - Read
Read `README.md` and `SOURCES.md`. Check `bash`, `python3`, `git`, CPU
architecture, and which hosts are installed (binaries or config dirs:
`~/.claude/`, `~/.codex/`, `~/.config/opencode/`, `~/.gemini/`, `~/.hermes/`,
`cmd`, `cursor`).

### Step 2 - Clone or pull (idempotent)
`git clone https://github.com/phamTuan207/frontend-agent-kit.git`, or
`git pull --ff-only` if present. Fallback: the `main` tarball from the same
repo. If neither works, stop and report the exact error. Clone OUTSIDE the
project dir; the gate excludes a nested kit clone from its scans.

### Step 3 - Run the installer (non-interactive)
`./install.sh` then `./verify.sh`. The installer detects hosts, copies
skills to every applicable dir, installs OpenCode commands and reference
data, backs up same-named skills first, and warms the Impeccable engine
best-effort. Flags: `--no-warm`, `--hosts=<list>`, `--dry-run`,
`--skip-hooks`, `--skip-mcp`, `--skip-eyes`. Never substitute `curl | bash`
or an unpinned `@latest` install. Prefer host CLIs for MCP adds over
hand-editing config files; wrong keys are silently ignored. Plugin route
delivers only the 6 canonical skills in `./skills/`; GSAP, Impeccable
variants, reference data and OpenCode commands are install.sh-only. Figma
is excluded from unattended install (needs human OAuth).

### Step 4 - Restart, then re-verify in the NEW session (mandatory)
Skills, MCP servers and plugins load at session start almost everywhere.
Start a new session of each host (or its reload command), run that host's
skill-list command, and confirm the skills appear. Run `./verify.sh` again:
it verifies the loop, not just files. Do not report success until the
new-session list command has passed.

### Step 5 - Human-auth handoff
If a step needs browser sign-in or a key, stop at that step, report exactly
what the human must do, and resume after. Never proceed past auth silently,
never invent credentials, never paste secrets into chat.

### Step 6 - Report
Report: install paths per skill per host; per host after NEW session
(listed yes/no, exact list command); Impeccable engine version; hook/MCP
status per host; backup dir; pending human steps; failures with step and
exact error. No silent skips, no invented fixes.

## 2. Use contract

The default path is the taste-locked deterministic-gate loop, driven by
`frontend-kit`. Do not skip steps.

0. Setup once per project: create `design/` with `TASTE.md`, `tokens.css`
   (the only file feedback may touch first), `design/references/`
   (8-15 screenshots, named by site), vendored `DESIGN.md` files labelled
   third-party analysis, `design/screenshots/`, `design/variants/`.
1. Brief to taste lock, no build yet: write `tokens.css`, build a 1-page
   demo from `skills/frontend-kit/templates/design/demo.html` proving the
   tokens render and pass the gate alone. Run the counterfactual plan
   check: if a similar prompt would land somewhere similar, the plan is
   generic; fix the plan. Record the lock in the run log before any HTML.
2. Build one HTML file, tokens only, no inline style drift. If direction
   is vague, generate 6 variants (same content and tokens, structure may
   differ) and screenshot each at the same width; the human pick is the
   feedback.
3. Deterministic gate BEFORE any vision grade: the detector wrapper
   `node scripts/gate/detect.mjs <page or dir>` (skill-base relative;
   bare `impeccable` is not assumed on PATH), taste gate scripts, and
   `npx html-validate` / `npx pa11y --standard WCAG2AA` only when an
   `npx --no-install <pkg> --version` probe exits 0 (never download at
   gate time; report an unavailable validator as unavailable). FAIL
   blocks the round. Print the gate result.
4. Eyes and grade: serve over http, never `file://`; screenshot at
   1440 / 768 / 390; check console errors and structure. Grade 1-5 on
   Type / Layout / Colour / Space; every score carries one line of
   observable evidence and a named independent grader label. The builder
   NEVER grades its own work.
5. Fix the top 2 as token diffs (top 1 if evidence is thin). Keep the
   best-scoring version; discard a lower-scoring round. Re-run steps 3-4.
6. Stop at 4 or better on every axis AND gate green, or after 3 rounds.
   Human gate: score table, 3-width screenshots, 2-4 targeted questions
   with concrete options, ending with `polish`.

Degradation ladder (label every degradation): full loop, then
independent-judge loop without sub-agent spawning, then gate-only (grade
is exactly "gate green, vision not available"), then static-only. There is
no builder-graded rung.

Skill roles: `frontend-kit` orchestrates and delegates. Impeccable leads
design/build/review. `frontend-design` sets direction in step 1.
`taste-reference` is the default taste layer on every build.
`ui-ux-pro-max-reference` is a lookup. GSAP only when motion is needed.
`threeui` only for a ThreeUI component. Never apply three design systems
at once. The detector wrapper runs before every vision grade.

## 3. Hard rules for the installing agent

- Never copy secrets, tokens, personal config, project files, or GUI config
  from another machine. Survey the receiving machine's own setup instead.
- Never run `curl | bash` or an unpinned `@latest` installer.
- Never claim a skill is installed because files exist; only the
  new-session list command proves loading.
- Never claim the Muse app can self-install from the repo link; it cannot.
- If a command fails, report the exact error and step. Do not improvise a
  replacement, silently skip, or invent a fix.
- Version-check, never auto-upgrade: warn and report a newer upstream,
  never upgrade at install time.

## 4. Human-gated only

- Figma: remote MCP server plus human OAuth on first connect.
- img2threejs: opt-in only, not tested end-to-end, no pinned command.
  The user must verify upstream's install flow before use. Never present
  it as verified.

## 5. Honest scope limits

- Muse app (chat): no install path exists; paste packet only,
  per-conversation and non-persistent.
- Linux and macOS are supported. Windows install paths are open work.
- Codex skills dir discrepancy is unresolved (`~/.agents/skills/` vs
  `~/.codex/skills/`); install to both until resolved.
- Verify `cmd skills list --debug` under the installed host's own
  runtime by running the real list command; if it errors, report the
  step unverified instead of claiming success.
- No evidence of an Impeccable hook for Gemini CLI.
- Hermes vision capability is not verified.
- Copilot and Gemini CLI are the least-verified hosts in this kit.
