# Tasks

## In progress

## Planned

- Fix two project-instruction drifts: `AGENTS.md` has a "Task state" section that `.claude/CLAUDE.md` lacks, and both say the release workflow force-pushes. Check: the two files are identical and match `release.yml`.
- On hold until Alex says go. Local models stage 1, feasibility (`knowledge/prd/18-local-models.md`). Check: an all-local `hello` run finishes, a session past its window compacts or errors, a resumed session keeps the local model, and the `WebFetch` tests pass or their failures are recorded.
- On hold until Alex says go. Local models stage 2, core support. Check: unit tests for provider parsing, start checks, no-fallback resume and zero cost; all local checks pass.
- On hold until Alex says go. Local models stage 3, one-step setup. Check: a clean host repo goes all-local with one command.
- On hold until Alex says go. Local models stage 4, benchmark and release. Check: all-local `hello` and `textstats` pass rates recorded in `12-testing.md`, and the live version verified.

## Done

- 2026-12-19 10:28 Local models build plan: PR #51. Evidence: pytest 2149 passed, pyright, ruff, plugin test and validate clean, `kg_validate` ok.
