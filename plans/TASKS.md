# Tasks

## In progress


## Planned

- Accept the main checkout's trust for a host that is a linked git worktree. A review run on Claude Code 2.1.356 saw `claude --bg` start in `<repo>/.claude/worktrees/x` with only the main checkout trusted, while `setup.is_trusted` refuses it and its trust command shows no prompt. Check: reproduce it, then a test shows a worktree host of a trusted checkout passes and a nested git repo does not.
- Carry every owed pointer in any ledger-named call to a target the Oracle owes (`stuck`, `blocked`, `stalled`), not only `wake_unsent`. Check: a test with two debts to one target shows each such call names both.
- Expire a recorded wake text when what it points at is settled. Check: a test shows the gate refuses a text recorded for a handoff or change request that has closed.
- Give `hook_unreachable` for an agent whose parent ended a step for that agent, not the Oracle's own-session advice. Check: a test ends the parent and reads the step.
- On hold until Alex says go. Local models stage 1, feasibility (`knowledge/prd/18-local-models.md`). Check: an all-local `hello` run finishes, a session past its window compacts or errors, a resumed session keeps the local model, and the `WebFetch` tests pass or their failures are recorded.
- On hold until Alex says go. Local models stage 2, core support. Check: unit tests for provider parsing, start checks, no-fallback resume and zero cost; all local checks pass.
- On hold until Alex says go. Local models stage 3, one-step setup. Check: a clean host repo goes all-local with one command.
- On hold until Alex says go. Local models stage 4, benchmark and release. Check: all-local `hello` and `textstats` pass rates recorded in `12-testing.md`, and the live version verified.

## Done

- 2026-12-22 10:53 Make `smoke.sh` run `git init` in the host before its trust check: PR #66. Evidence on Claude Code 2.1.355: in the host without `.git`, `claude` showed no trust prompt and `claude --bg` started; with `.git`, `claude --bg` answered "Workspace not trusted" and `claude` showed the prompt. pytest 2215 passed, pyright, ruff, 125 mod tests and validate clean. A first try that widened `setup.is_trusted` to trusted parent folders failed review and was dropped.
- 2026-12-22 10:07 Run the mod tests in the CI `validate` job: PR #65. The tests needed no change; the "Mod tests on Linux" open item was out of date. Evidence: the hosted Ubuntu `validate` job passed with the "Test the mod" step (run 51131007920); an Ubuntu 24.04 container gave 125 pass, 0 fail, and exit 1 with one failing test added; macOS pytest 2214 passed, pyright, ruff, 125 mod tests and validate clean.
- 2026-12-21 23:55 Bump to 0.12.0 with its changelog entry: PR #64. Evidence: `test_versions_match` passes; pytest 2214 passed, pyright, ruff, 125 mod tests and validate clean. Earlier lines of this date first carried guessed times; they now hold each PR's merge time.
- 2026-12-21 23:46 Let the Oracle send a waiting agent that is not its child only a text the ledger wrote: PR #63. Evidence: two Opus reviews; the first refused a fixed wake text because woken agents lost what waits on them, the second found the reworked gate fit after three leftover cases, now fixed with tests; each emitter's call passes the real gate in `test_wake_gate.py`; the coder's 24 and 7 mutations each failed a test; pytest 2214 passed. Not run in a live swarm.
- 2026-12-21 23:19 Owe again a wake-up sent to a session that had stopped: PR #62. Evidence: `test_wake_stop_window.py` reproduces the loss; the reviewer disabled the fix and 5 of 8 tests failed, and each guard test failed with its guard removed; an older ledger gains `wakeups.paid_by_send`, checked with old and new versions on one database; pytest 2161 passed. Not shown live: whether Claude Code reports a send to a stopped session as delivered.
- 2026-12-21 23:06 Read task lists in `GET /panel` only for the Tasks tab: PR #61. Evidence: four `test_panel.py` tests fail on the old ledger source and pass with the `todos` flag; the reviewer's three mod mutations (always ask, no refresh on tab open, the row asks) each fail a mod test; `copilot status` still prints task lists, and its test fails without `todos=True`; pytest 2153 passed, 125 mod tests pass.
- 2026-12-21 23:02 Stop role sessions waiting 16 s on `open_panel` and `swarm_status`: PR #60. Evidence: a role session registers only `swarm_control`, and that test fails on the old source; an ordinary session registers all three; a test that overlaps `session.start` and `classic.SessionStart` fails 3 of 3 runs without the guard in `active` and passes 3 of 3 with it; pytest 2149 passed, 121 mod tests pass. The coder measured a `-p` role start at 17 s before and under 1 s after, against a fake API server.
- 2026-12-21 22:38 Fix two project-instruction drifts: PR #59. Evidence: `diff AGENTS.md .claude/CLAUDE.md` prints nothing; `release.yml` pushes `release` with `git push origin "$commit:refs/heads/release"`, no force flag; `.claude/CLAUDE.md` gains the "Task state" section.
- 2026-12-21 22:35 Delete the finished plans `swarm-run-issues.md` and `live-run-bugs.md`: PR #58. Evidence: all 12 open items of the first are in `16-open-items.md`; re-claim churn and the panel detail card moved there; PRs #38 and #43 are merged; five searches outside the repo passed the codebase-kg gate; `kg_validate` ok.
- 2026-12-19 10:28 Local models build plan: PR #51. Evidence: pytest 2149 passed, pyright, ruff, plugin test and validate clean, `kg_validate` ok.
