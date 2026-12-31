# Plan: typed messages and staged drafts

Status: for review. Nothing here is built.

## Problem

In two runs (10,832 agent messages), messages were free text: median 814 characters,
largest 26,945. At least 41% cited a ledger record. Each delivery wakes its reader, which
re-reads its whole context.

## Goal

One message carries the least the reader needs, and no message needs a second one.

## Typed message

`message_post(to_name, type, records, note)`

| Field | Rule |
|---|---|
| `type` | `blocked`, `question`, `done`, or `change` |
| `records` | ids of runs, handoffs, issues, files, or drafts |
| `note` | what no record holds, at most 400 characters |

- `message_inbox` returns each message with the facts of its records, such as a test run's
  counts, so the sender does not retype them.
- `done` needs at least one record. `blocked` names what blocks: a file, a run, or a person.
- A second unread message of the same type about the same record is refused.

## Staged draft

A reader sometimes checks a file before the writer may save it, for example while a
dependency change is pending. Without a draft, the writer pasted the file into a message.

- `draft_save(path, content)` stores the text in the ledger and returns a draft id.
- The reader opens it with `draft_get(draft_id)` and can ask for a line range.
- `draft_apply(draft_id)` writes the file once the hold ends, so the writer does not
  generate the text twice.
- The write gate applies to `draft_apply` as it does to `Write`.

## Delivery

The ledger holds `done` messages until all of a reader's children are done, and delivers
`blocked` and `question` at once.

## Order of work

1. Record ids and facts in the inbox. Check: a `done` message with a run id returns the counts.
2. Types, the note limit, and the duplicate refusal. Check: ledger tests for each refusal.
3. Held delivery. Check: three finished Coders give their Lead one wake-up.
4. Staged drafts. Check: a draft is applied under the write gate without new text.

## Measure

Run one PRD before and after. Compare messages sent, wake-ups, and tokens per role.

## Open questions

- Is 400 characters enough for a `question`?
- How long may the ledger hold a `done` message when one Coder is stuck?
