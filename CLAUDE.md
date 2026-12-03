@AGENTS.md

# CLAUDE.md - step-by-step execution guide

`AGENTS.md` (imported above) is the contract. This file expands it into
explicit steps for executors that need each step spelled out. Follow the
steps in order. After every step, run its check. If a check fails, stop,
report the step number and the exact output, and do not continue.

## Hard prohibitions (never do these)

1. Never run `curl | bash`, `bash <(curl ...)`, or any unpinned `@latest`
   installer.
2. Never copy secrets, tokens, personal config, project files, or GUI
   config from another machine.
3. Never claim a skill is installed because files exist on disk.
4. Never grade your own build. The grader is always independent.
5. Never proceed past a human sign-in step silently.
6. Never invent a replacement command when one fails.
7. Never auto-upgrade a pinned upstream at install time.
8. Never claim the Muse app (chat) can self-install from a repo link.

## Install steps

### Step 1 - Read and survey
1. Read `README.md` and `SOURCES.md` in the repo root.
   Check: you can name the pinned Impeccable version from `SOURCES.md`.
2. Run `bash --version`, `python3 --version`, `git --version`.
   Check: each prints a version and exits 0. If one is missing, stop and
   report which one.
3. Check which hosts exist: look for `~/.claude/`, `~/.codex/`,
   `~/.config/opencode/`, `~/.gemini/`, `~/.hermes/`, and the `cmd` and
   `cursor` binaries.
   Check: write down the list of hosts found. Do not guess.

### Step 2 - Get the repo
1. If the repo is not present, clone it:
   `git clone https://github.com/phamTuan207/frontend-agent-kit.git`
   Check: the clone finishes with exit 0 and the directory contains
   `install.sh`.
2. If the repo is present, update it: `git pull --ff-only`.
   Check: exit 0. If it fails, stop and report the exact error.
3. Make sure the clone is OUTSIDE the project directory you will build in.
   Check: the project dir does not contain a `frontend-agent-kit/` folder.

### Step 3 - Install
1. Run `./install.sh --dry-run` first.
   Check: read the planned actions; they match the hosts from Step 1.3.
2. Run `./install.sh`.
   Check: exit 0. Read the output for per-host results and the backup dir.
3. Run `./verify.sh`.
   Check: exit 0 and no loud failure about engine version mismatch.
4. If there is no network for the engine download, re-run with
   `./install.sh --no-warm` and report that the engine downloads later.
   Check: you state this in the final report; do not hide it.

### Step 4 - Restart and re-verify (mandatory)
1. Start a NEW session of each installed host, or use its reload command
   (Claude Code `/reload-skills`, Codex `/new`, Gemini CLI `/skills
   reload`, OpenCode restart, Copilot reload window).
   Check: you are in a session started after the install finished.
2. For each host found in Step 1.3 only, run that host's skill-list
   command inside its new session (Claude Code `/skills`, Codex
   `/skills`, Gemini CLI `/skills list`, Hermes `hermes skills list`).
   For a host binary, first confirm it exists with `command -v <host>`.
   Check: the kit skills appear by name. If they do not, report exactly
   which host and which command you ran. If the host is not installed,
   report "host not installed" for it. Never claim a host listed skills
   you did not run its command on. Do not report success.
3. Run `./verify.sh` again from the new session. This step is mandatory.
   Check: exit 0. If the host cannot run it, stop and report this step
   as unverified. Do not report success.

### Step 5 - Human-auth handoff
1. If a step asks for browser sign-in or an API key, stop there.
   Check: your report states exactly what the human must do, word for
   word, and you did not continue past it.

### Step 6 - Report
Write the report with these fields, none left blank:
- Install paths: full path per skill, per host.
- Per host after NEW session: listed yes/no, exact list command used.
- Impeccable engine version.
- Hook/MCP status per host: wired / pending with exact command / not
  supported.
- Backup dir, or "none - no collisions".
- Pending human steps, or "none".
- Failures: step, exact error, what you did.
Check: every field is filled from something you actually observed.

## Build loop steps (after install)

### Step A - Setup (once per project)
1. Create `design/` with `TASTE.md`, `tokens.css`,
   `design/references/`, `design/screenshots/`, `design/variants/`.
   Check: all five exist.
2. Put 8-15 reference screenshots in `design/references/`, named by site.
   Check: count the files; screenshots, not links.

### Step B - Taste lock (no build yet)
1. Read the brief, `TASTE.md`, and the chosen DESIGN.md.
   Check: you can state the chosen direction in one sentence.
2. Write `tokens.css` and build `design/demo.html` from
   `skills/frontend-kit/templates/design/demo.html`.
   Check: every expected token renders visibly in the demo.
3. Run the gate on the demo alone.
   Check: gate passes on the demo before any real HTML exists.
4. Record the lock in the run log.
   Check: the run log shows the lock entry.

### Step C - Build
1. Build one HTML file using tokens only; no inline style drift.
   Check: search the file for inline style attributes; there are none.
   If a value has no token, add the token to `tokens.css` first, then
   use the token. Inline styles are never the fallback.
2. If direction is vague, build 6 variants with identical content and
   tokens, screenshot each at the same width, and let the human pick.
   Check: 6 screenshots exist at the same width.

### Step D - Gate before grade
1. Run the detector wrapper from the skill base:
   `node scripts/gate/detect.mjs <page or dir>` (the `impeccable detect`
   wrapper; bare `impeccable` is not assumed on PATH).
   Check: read the full output; do not summarise it away. Exit 2 means
   findings to fix. Exit 3 means no detector found: install it, never
   let anything download at gate time.
2. Run the taste gate scripts. For each validator, probe first with
   `npx --no-install html-validate --version` (same form for `pa11y`);
   run `npx html-validate` / `npx pa11y --standard WCAG2AA` only when
   the probe exits 0. If the probe errors, report that validator as
   unavailable; do not let npx download it.
   Check: a FAIL stops the round here. Never spend a vision round on a
   build the gate already fails.

### Step E - Eyes and grade
1. Serve over http, never `file://`. Screenshot at 1440, 768, 390.
   Check: three screenshots exist.
2. Check console errors and page structure.
   Check: errors are listed, not assumed absent.
3. Grade 1-5 on Type, Layout, Colour, Space. Each score needs one line
   of observable evidence (named element, measured value) and the name
   of the independent grader.
   Check: no score lacks evidence or a grader label. You did not grade
   your own build.

### Step F - Fix and stop
1. Fix the top 2 findings as token diffs (top 1 if evidence is thin).
   Check: the diff touches `tokens.css` first.
2. Re-run Step D, then Step E.
   Check: keep the best-scoring version; discard a lower-scoring round.
3. Stop at 4 or better on every axis AND gate green, or after 3 rounds.
   Check: the final report shows the score table, the 3-width
   screenshots, and ends with `polish`.

## Failure protocol

- A failed check stops that step. Report the step, the command, and the
  exact output.
- Retry the same step at most twice, only when the failure looks
  transient (for example a network timeout). A third failure is final:
  report it and stop.
- Never replace a failing command with an invented alternative.
- Never mark unverified work as done. Label it unverified.
