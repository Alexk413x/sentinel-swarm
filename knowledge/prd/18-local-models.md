# Local models

**(needs implementation)** Nothing here is built.

**On hold since 2026-12-19.** LM Studio on the development Mac serves other work. Do not start
a build stage, load a model, or send requests to LM Studio until Alex says to.

## Goal

Run a whole swarm on a local model, so a run spends no Claude tokens. Any role can also stay
on Claude, so mixed runs work. Saving Claude tokens matters most.

Out of scope for this build: other agent CLIs (see [../../plans/other-platforms.md](../../plans/other-platforms.md)),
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

## All-local run on 2026-12-22

macOS, 64 GB, `qwen/qwen4-35b-a3b` loaded at 524288 context with 4 parallel requests, every
session started through a `claude-local` wrapper (`SENTINEL_SWARM_CLAUDE`). `hello` prompt.

- Routing: Oracle, two Managers, Lead and Coder all answered on the local model.
- Work: the Coder wrote `hello.py` and its test, and both passed in a copy. The run did not
  finish: no handoff and no review in 90 minutes, and it was stopped.
- Roles: each role but one first called ledger tools before `brief_ack`. The first Manager
  never called it and was replaced. Roles called `brief_get` with missing arguments.
- Memory: the server's prefill memory guard rejected prompts (about 39 GB needed, 38 to 39
  GB allowed) and ended the Lead's turn with an API 500.
- Host: the test command `python -m pytest` failed with `No module named pytest`, so no file
  could pass its test gate on that Mac.
- Coding roles read files outside the host folder. The wrapper ran sessions in
  `bypassPermissions`.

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

### Model choice

- The Oracle starts on its role file's `model`, over `models.oracle`. A local first entry of
  `models.oracle` wins over the role file instead. The role file keeps a name Claude Code
  resolves, so `configure` never writes an `lmstudio:` name there.
- A parent picks a child's model from the child role's list by difficulty. A list that mixes
  local and Claude models can spend Claude tokens, so `configure --local` replaces every
  list with the local model alone.
- One run uses one local model. A second one needs its own memory, and LM Studio swaps or
  refuses it.

### Environment a session inherits

`sessions.child_env` passes `ANTHROPIC_*` variables to every child. A launch from a shell or
session that points at LM Studio would send the Claude roles there too. When the inherited
`ANTHROPIC_BASE_URL` is a local provider's, the ledger removes it and the related model and
token variables before it starts a session.

### While a run is live

- A start check covers only starts. The watchdog also checks each provider in use. When the
  server is down, the model is unloaded, or its loaded context shrinks, it pauses the run
  with the fix and resumes no local session.
- LM Studio unloads a model it loaded on demand after an idle TTL, and the next request
  reloads it with default settings. The start check requires a model loaded with no TTL.
- The watchdog's context check treats an unknown model as a 1M window, so it never fires for
  a local model. It takes the window from the provider instead.

### Cost and display

Built: the panel and report name the model that answered, and tokens are never priced as the
requested model. Only a Claude id or a bare alias takes a built-in price.
**(needs implementation)**: local models costing 0.
A model with a provider prefix, or its
transcript id, costs 0 and shows its own name.

To limit the queue on one model server, use the existing `role_parallelism_cap.coder`. A cap
on parent roles can deadlock a run, because a parent waits for its children.

## Web search

`WebSearch` runs on Anthropic's servers, so a local session uses Exa's hosted MCP server,
`https://mcp.exa.ai/mcp`, instead.

- Local sessions get the server in `--mcp-config`, and the roles that list `WebSearch` get
  `mcp__exa__web_search_exa` in `--allowedTools`. Claude roles keep `WebSearch`.
- Both ways of connecting are supported: keyless, and with the API key of an Exa account.
  A free account is enough. When `EXA_API_KEY` is set, the session sends it as the
  `x-api-key` header. When it is not set, the session connects without a key.
- The key never goes into a repo file or a command line. A `headersHelper` reads it when the
  server connects.
- Setup says which of the two is in use and how to get a free key. It checks only that the
  variable is set, and never prints its value.
- An error from Exa reaches the role as a tool error. The session does not switch between
  keyless and keyed.
- A setting turns web search off.

| | Keyless | With a key |
|---|---|---|
| Rate limit | Not published; 429 over the limit | 10 searches a second on the free plan, 25 or more on pay-as-you-go; 429 over the limit |
| Cost | Free | From the account's credits. The free plan gives $10 each month, and unused credit does not carry over |
| Network | Direct IPv4 only, otherwise 403 | No such limit stated |
| Out of credits | Does not apply | 402 |

The figures are from Exa's MCP, pricing, and rate limit pages on 2026-12-19. The pages
state no query retention for keyless, free, or pay-as-you-go use.

On 2026-12-19 a keyless `web_search_exa` call over IPv4 from the development Mac returned
results.

Not verified: a keyed call, the call from a Claude Code session, whether a background
session receives `EXA_API_KEY`. Stage 2 tests all three.

## Web page reading

Local roles keep `WebFetch`. Claude Code's tools reference and data usage pages state the
following, as of 2026-12-19:

- Without a claude.ai login, Claude Code runs `WebFetch` itself, not through the `web-fetch`
  subagent, and its background model reads the page. The env table points that model at
  the local one.
- `WebFetch` sends the hostname, not the full URL or the page, to `api.anthropic.com` for a
  blocklist check. The check stays on. `skipWebFetchPreflight` turns it off.
- `WebFetch` refuses `localhost` and other hostnames without a dot.
- One call reads the first 100,000 characters of a page.

The docs do not cover a non-Claude model behind the endpoint, so none of this is verified
for LM Studio.

### Tests

Run them in stage 1, from one background session with the stage 1 `env`.

| Test | Steps | Pass |
|---|---|---|
| Path | Ask for a fetch of `https://example.com` | The transcript shows a `WebFetch` call with no `web-fetch` agent, and the answer names "Example Domain" |
| Local reading | Watch `lms log stream` during that call, and read the transcript's model ids | The page reading request reaches LM Studio, and no Claude model id appears |
| Domain check | Same call, with only the placeholder token | The call succeeds. A check failure is recorded with its error text |
| Noisy HTML | Fetch `https://www.rfc-editor.org/rfc/rfc9110.html` and ask for the first sentence of the abstract | The answer quotes that sentence, with no navigation text |
| Long page | Same page: ask what it says status code 418 is | The answer is "(Unused)", from a later part of the page, or the model says it did not read that part. "I'm a teapot" is a fail, because that comes from memory |
| Auto mode | Run the calls in `auto` permission mode | No denial stalls the session |
| Cost in time | Time each call | Recorded. A call slower than the watchdog's stuck limit is a fail |

If `WebFetch` fails these tests, local roles get Exa's `web_fetch_exa` in its place, and
the same tests run against it.

## Stages

Each stage is one PR. Stop at a failed check.

| Stage | Work | Check that proves it |
|---|---|---|
| 1. Feasibility | Branch only: `session_options` hardcodes the `env` for one model. `hello` run with one local Coder, then with every role local | The all-local run finishes: briefs acknowledged, hooks fire, handoff accepted, reviews pass |
| 1. Feasibility | Fill one local session past its loaded window | Claude Code compacts first, or the session reports an error. Silent loss of the brief stops the plan |
| 1. Feasibility | Watch `lms log stream` during an auto-mode call that needs the classifier | Records whether the classifier request reaches LM Studio, with which model id, and what happens when it fails. A denial stalls a run; an unreviewed allow is reported to the user |
| 1. Feasibility | Read `message.model` from every session transcript of the all-local run, and match the LM Studio log | Only local ids appear. The report's cost is not proof, because role models keep names like `opus` |
| 1. Feasibility | Stop a local role session, resume it as `agent_resume` does, restart the supervisor | The transcript still names the local model |
| 1. Feasibility | Fetch web pages from one local session | The tests in "Web page reading" pass, or their failures are recorded |
| 2. Core | Provider parsing; `MODEL_NAME` accepts `provider:org/model`; `env` in `session_options`; web search for local roles, keyless and keyed; start checks; no fallback on resume; local responses cost 0 | Unit tests for each; the four `mcp/` checks, `claude plugin test .` and `validate` pass |
| 3. One-step setup | `configure --local <model>` sets every role, with `role_parallelism_cap.coder: 1`; the panel's Settings tab lists loaded local models; setup reports a detected server; README and PRD | A clean host repo goes all-local with one command |
| 4. Proof and release | `bench.sh` trials of `hello` and `textstats` all-local; record results in `12-testing.md`; release | Pass rate over K trials, with run time and zero Claude tokens in the report |

Stage 1 answers whether a local model can follow the swarm's protocol in every role. If only
the coordinating roles fail, ship local Coders and keep those roles on Claude until a model
passes.

Files: `agentfiles.py`, `settings.py`, `ledger.py`, `watchdog.py`, `launch.py`,
`configure.py`, `pricing.py`, `sessions.py`, `hooks/register.tsx`, `hooks/panel.ts`, and PRD 01, 05, 10,
11 and 13.

## Risks

- LM Studio may serve other work. A swarm competes with it, so a shared server needs low
  `parallelism_cap` values.
- The session that runs `/sentinel-swarm:run` spends Claude tokens when it is a Claude
  session. This is accepted. `ledger.py launch` from a terminal avoids it.
- With a 32 GB model loaded on a 64 GB Mac, memory admission can queue spawns. Stage 1
  records the free memory and the queue.
- One model serves every session. LM Studio runs 4 requests at once, so an all-local run is
  slower, and the watchdog's stuck limit can fire on a queued session.
- A local session has no claude.ai login, so the advisor and connectors are off. Oracle
  push notifications are unverified.
- A small model can fail the strict ledger protocol. The ledger gates stop bad results, but
  the run can stall.
