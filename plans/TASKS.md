# Tasks

## In progress

- Make the mod tests platform-neutral and run them in CI (`knowledge/prd/16-open-items.md`, "Mod tests on Linux"): branch `fix/mod-tests-posix`, local only: the push needs a `gh` token with the `workflow` scope. The tests pass on Ubuntu 24.04 in a container (118 pass). Check: `claude plugin test .` passes on macOS and in the Ubuntu `validate` job.
- Check the text of the Oracle's wake of a waiting agent ("The Oracle's wake of a waiting agent"): branch `fix/oracle-wake-text`, in rework after review: the Oracle may send only a text the ledger wrote for that agent. Check: a unit test shows `pre_send_message` refuses an Oracle `SendMessage` to an agent that is not its child when the text carries more than the wake text.

## Planned

- On hold until Alex says go. Local models stage 1, feasibility (`knowledge/prd/18-local-models.md`). Check: an all-local `hello` run finishes, a session past its window compacts or errors, a resumed session keeps the local model, and the `WebFetch` tests pass or their failures are recorded.
- On hold until Alex says go. Local models stage 2, core support. Check: unit tests for provider parsing, start checks, no-fallback resume and zero cost; all local checks pass.
- On hold until Alex says go. Local models stage 3, one-step setup. Check: a clean host repo goes all-local with one command.
- On hold until Alex says go. Local models stage 4, benchmark and release. Check: all-local `hello` and `textstats` pass rates recorded in `12-testing.md`, and the live version verified.

## Done

- 2026-12-22 01:15 Owe again a wake-up sent to a session that had stopped: PR #62. Evidence: `test_wake_stop_window.py` reproduces the loss; the reviewer disabled the fix and 5 of 8 tests failed, and each guard test failed with its guard removed; an older ledger gains `wakeups.paid_by_send`, checked with old and new versions on one database; pytest 2161 passed. Not shown live: whether Claude Code reports a send to a stopped session as delivered.
- 2026-12-22 00:30 Read task lists in `GET /panel` only for the Tasks tab: PR #61. Evidence: four `test_panel.py` tests fail on the old ledger source and pass with the `todos` flag; the reviewer's three mod mutations (always ask, no refresh on tab open, the row asks) each fail a mod test; `copilot status` still prints task lists, and its test fails without `todos=True`; pytest 2153 passed, 125 mod tests pass.
- 2026-12-21 23:55 Stop role sessions waiting 16 s on `open_panel` and `swarm_status`: PR #60. Evidence: a role session registers only `swarm_control`, and that test fails on the old source; an ordinary session registers all three; a test that overlaps `session.start` and `classic.SessionStart` fails 3 of 3 runs without the guard in `active` and passes 3 of 3 with it; pytest 2149 passed, 121 mod tests pass. The coder measured a `-p` role start at 17 s before and under 1 s after, against a fake API server.
- 2026-12-21 23:05 Fix two project-instruction drifts: PR #59. Evidence: `diff AGENTS.md .claude/CLAUDE.md` prints nothing; `release.yml` pushes `release` with `git push origin "$commit:refs/heads/release"`, no force flag; `.claude/CLAUDE.md` gains the "Task state" section.
- 2026-12-21 22:40 Delete the finished plans `swarm-run-issues.md` and `live-run-bugs.md`: PR #58. Evidence: all 12 open items of the first are in `16-open-items.md`; re-claim churn and the panel detail card moved there; PRs #38 and #43 are merged; five searches outside the repo passed the codebase-kg gate; `kg_validate` ok.
- 2026-12-19 10:28 Local models build plan: PR #51. Evidence: pytest 2149 passed, pyright, ruff, plugin test and validate clean, `kg_validate` ok.
