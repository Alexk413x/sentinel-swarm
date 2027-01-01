# Plan: review by a fresh Coder

Status: built on 2026-12-31 as the `review: coder` setting. The maintained rules are in
`knowledge/prd/03-scoring-and-review.md`. "Measure" is not done.

## Problem

A Lead reviews each file in the session that planned and followed the work. Its requests
carry about 216,000 tokens.

## Design

No new role. A second Coder reviews the file in a fresh session, after the first Coder
has ended.

1. The Lead calls `brief_create(kind="review", file_id=...)`.
2. `brief_get` returns fixed review instructions from the ledger, the original brief's
   requirements as a list, and the file and test paths. The code explains itself: the
   first Coder leaves no notes or added comments for the reviewer.
3. The Coder marks each requirement `met` or `not met`, with a file and line for each
   `not met`.
4. It fixes what is not met, and may clean up. It changes nothing when nothing is wrong.
5. It hands off one of three results: `no change`, `fixed`, or `cannot fix` with the
   reason.
6. The Lead gets the result and the ids of the records. It reads the diff only for
   `fixed`.

## Ledger rules

- The Coder that wrote the file cannot review it.
- The handoff is refused while a requirement has no mark.
- A changed file needs a passing test run after the change.
- A test that the review removes or weakens is refused.
- One review per handoff. A second one needs the Lead's reason.

## Trade-offs

- No one independent checks the reviewer's own fix. The tests and the Lead's diff read do.
- A review adds one session start for each file, about 31,000 tokens.
- The shipped Coder model is Haiku. A review may need Sonnet.

## Measure

Run one PRD with Lead review and one with Coder review. Compare tokens per role and the
faults found afterwards.

## Open questions

- Should every file get a review, or only files the Lead or the tests flag?
- Which model reviews?
