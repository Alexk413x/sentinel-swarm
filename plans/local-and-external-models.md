# Run a swarm on local models

Status: build plan. Nothing here is built.

## Goal

Run a whole swarm on a local model, so a run spends no Claude tokens. Any role can also stay
on Claude, so mixed runs work. Saving Claude tokens matters most.

Out of scope for this build: other agent CLIs (see [other-platforms.md](other-platforms.md)),
endpoints on another host, and endpoints that need a real token.

## Decisions

- Every role can run on a local model when the user picks it. Defaults stay Claude models.
- Local models come before other CLIs.
- When the local endpoint or model is unavailable, the start fails and says how to set it
  up. A local role never falls back to a Claude model.

## Verified on 2026-12-19

macOS, 64 GB, Claude Code 2.1.353, LM Studio with `qwen/qwen4-35b-a3b` loaded at a 200000
context.

| Check | Result |
|---|---|
| `claude -p` with `ANTHROPIC_BASE_URL` in `--settings` `env` | The local model ran a Bash call and answered, 10 s |
| `claude --bg` with the same `--settings` | The transcript names the local model; the tool call ran |
| A second `--bg` session without that `env` | Ran on `claude-haiku-5-5` |
| `--permission-mode auto --effort medium` | A `touch` in the working folder ran with no denial. This does not show that the auto-mode classifier ran |
| `lmstudio:qwen/qwen4-35b-a3b` in settings YAML | The ledger parser and PyYAML both read it as a string |
| Reported context window | `1000000`; `200000` with `CLAUDE_CODE_MAX_CONTEXT_TOKENS=200000` |
| `GET /api/v0/models` on LM Studio | Gives `state`, `loaded_context_length` and `capabilities` (`tool_use`) |
| Claude Code's reported cost | `$0.199` for a local run (`costBasis: unknown`) |

Not verified: the ledger MCP server, the mod's hooks, `ToolSearch`, `SendMessage` and
`--resume` on a local model.

Anthropic does not support non-Claude models behind a gateway. A Claude Code update can
break this path.

## Design

A model name with the prefix `lmstudio:` is local, for example
`lmstudio:qwen/qwen4-35b-a3b`. `lmstudio` is built in at `http://localhost:1234`, so it
needs no configuration. An optional `providers` setting adds loopback endpoints or changes
the port:

```yaml
providers:
  lmstudio:
    base_url: http://localhost:1234
```

The prefix counts only when it matches a provider, because Bedrock ids end in `:0`. A
non-loopback `base_url` is refused: a committed settings file must not send a repo's code to
another host.

`agentfiles.session_options` is the one place every start passes: launch, spawn, resume and
the watchdog's Oracle resume. For a local model it passes `--model` without the prefix, and
adds this `env` to `--settings`:

| Variable | Value |
|---|---|
| `ANTHROPIC_BASE_URL` | The provider's `base_url` |
| `ANTHROPIC_AUTH_TOKEN` | A placeholder |
| `ANTHROPIC_DEFAULT_OPUS_MODEL`, `..._SONNET_MODEL`, `..._HAIKU_MODEL` | The local model, so role files, subagents and background calls resolve to it |
| `CLAUDE_CODE_SUBAGENT_MODEL` | The local model |
| `CLAUDE_CODE_MAX_CONTEXT_TOKENS` | `loaded_context_length` from the server |
| `CLAUDE_CODE_ATTRIBUTION_HEADER` | `0` |
| `API_TIMEOUT_MS` | A longer value, set from the stage 1 timings |

Before each start, the ledger checks that the server answers, the model is loaded, it lists
`tool_use`, and its loaded context meets a minimum that stage 1 measures. A failed check
names the fix, such as `lms server start` or `lms load <model> --context-length <n>`. The
ledger does not start the server or load a model. `_resume_options` and `_oracle_options`
today drop all flags on an error; for a local model they refuse the resume instead.

A role file's `model:` line keeps a name Claude Code resolves. `configure` writes
`models[0]` into the Oracle role file today, so stage 2 stops it from writing an
`lmstudio:` name there.

To limit the queue on one model server, use the existing `role_parallelism_cap.coder`. A cap
on parent roles can deadlock a run, because a parent waits for its children.

## Stages

Each stage is one PR. Stop at a failed check.

| Stage | Work | Check that proves it |
|---|---|---|
| 1. Feasibility | Branch only: `session_options` hardcodes the `env` for one model. `hello` run with one local Coder, then with every role local | The all-local run finishes: briefs acknowledged, hooks fire, handoff accepted, reviews pass |
| 1. Feasibility | Fill one local session past its loaded window | Claude Code compacts first, or the session reports an error. Silent loss of the brief stops the plan |
| 1. Feasibility | Watch `lms log stream` during an auto-mode call that needs the classifier | Records whether the classifier request reaches LM Studio, with which model id, and what happens when it fails. A denial stalls a run; an unreviewed allow is reported to the user |
| 1. Feasibility | Read `message.model` from every session transcript of the all-local run, and match the LM Studio log | Only local ids appear. The report's cost is not proof, because role models keep names like `opus` |
| 1. Feasibility | Stop a local role session, resume it as `agent_resume` does, restart the supervisor | The transcript still names the local model |
| 2. Core | Provider parsing; `MODEL_NAME` accepts `provider:org/model`; `env` in `session_options`; start checks; no fallback on resume; local responses cost 0 | Unit tests for each; the four `mcp/` checks, `claude plugin test .` and `validate` pass |
| 3. One-step setup | `configure --local <model>` sets every role; the panel's Settings tab lists loaded local models; setup reports a detected server; README and PRD | A clean host repo goes all-local with one command |
| 4. Proof and release | `bench.sh` trials of `hello` and `textstats` all-local; record results in `12-testing.md`; release | Pass rate over K trials, with run time and zero Claude tokens in the report |

Stage 1 answers whether a local model can follow the swarm's protocol in every role. If only
the coordinating roles fail, ship local Coders and keep those roles on Claude until a model
passes.

Files: `agentfiles.py`, `settings.py`, `ledger.py`, `watchdog.py`, `launch.py`,
`configure.py`, `pricing.py`, `hooks/register.tsx`, `hooks/panel.ts`, and PRD 01, 05, 10,
11 and 13.

## Risks

- One model serves every session. LM Studio runs 4 requests at once, so an all-local run is
  slower, and the watchdog's stuck limit can fire on a queued session.
- A local session has no claude.ai login, so the advisor and connectors are off. Oracle
  push notifications are unverified.
- A small model can fail the strict ledger protocol. The ledger gates stop bad results, but
  the run can stall.
