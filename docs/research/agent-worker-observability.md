# Observing agent workers: what the best runners record, and what proc takes

How production harnesses launch a coding agent and expose its live state: tokens and context,
tool calls, file changes, cost, and a heartbeat/stall signal. Each section names what is
recorded and how it reaches a reader. The last section maps it onto `proc`'s worker view.

## Claude Code (headless stream and OpenTelemetry)

`claude -p --output-format stream-json --verbose` writes one JSON object per line: a `system`
init event (`session_id`, `model`), `assistant` events whose content blocks carry `tool_use`
(name and input) and `usage` (input, cache-creation and cache-read tokens), `user` tool-result
events, and a final `result` with `num_turns`, `usage` and `total_cost_usd`. The CLI also has
built-in OpenTelemetry: with `CLAUDE_CODE_ENABLE_TELEMETRY=1` it exports `claude_code.*`
metrics — `claude_code.token.usage` split by input/output/cacheRead/cacheCreation,
`claude_code.cost.usage`, `claude_code.lines_of_code.count` (added/removed),
`claude_code.session.count`, `claude_code.commit.count` — plus structured log events and beta
traces per model request and tool call. Cost and token counters are delta metrics, so wrong
temporality silently corrupts them.
Sources: <https://code.claude.com/docs/en/monitoring-usage>,
<https://code.claude.com/docs/en/headless>, <https://code.claude.com/docs/en/agent-sdk/observability>

## Claude Agent SDK

The SDK runs the same CLI as a child process and yields the same message sequence:
`SystemMessage(init)`, one `AssistantMessage` per content block, then a `ResultMessage`
carrying text, token usage, cost and session id. It emits no telemetry itself; it forwards
environment to the CLI child, whose OTel instrumentation does the export. The message stream
is therefore the cheapest live source, and the `result` message the authoritative end-of-run
total.
Sources: <https://platform.claude.com/docs/en/agent-sdk/agent-loop>,
<https://code.claude.com/docs/en/agent-sdk/observability>

## OpenAI Agents SDK

Tracing is on by default: a two-level model of a `trace` (workflow name, trace id, group id)
and spans (`agent`, generation, tool call, handoff, guardrail) with parent ids and durations.
Backends attach as tracing processors — LangSmith ships a native processor — or through
OpenInference OTel instrumentation (Langfuse), which lets the same spans fan out to any OTLP
backend. Tracing can be disabled globally or per run.
Sources: <https://openai.github.io/openai-agents-python/tracing/>,
<https://langfuse.com/integrations/frameworks/openai-agents>

## Google ADK

The agent event stream is the source of truth: logs, a per-invocation span tree
(invocation → agent → tool → model) and token/request/latency metrics are all derived from it,
and the same tree backs the local trace panel. Prompt and response content is opt-in because
it carries PII.
Source: <https://docs.cloud.google.com/stackdriver/docs/instrumentation/ai-agent-adk>

## OpenHands

OTel tracing auto-initializes from environment variables with no code change and covers agent
steps, tool calls, LLM calls (through LiteLLM), browser sessions and conversation lifecycle,
exporting to any OTLP backend (Laminar, MLflow, Jaeger, Datadog, New Relic).
Source: <https://docs.openhands.dev/sdk/guides/observability>

## SWE-agent

Trajectories are the documented artifact (the per-step record of thought, action and
observation). The sources read for this page do not establish a live telemetry exporter, so
nothing here is inferred from the other runners.
Source: <https://github.com/SWE-agent/SWE-agent> (trajectory format; no live metric path established)

## Langfuse / LangSmith

Both are trace stores rather than runners: a run is a tree of spans (generation, tool, chain)
with inputs, outputs, token usage and latency, ingested over OTLP/OpenInference or a native
SDK processor. They answer "what did the run do" after the fact, not "is it alive now".
Sources: <https://langfuse.com/guides/cookbook/example_evaluating_openai_agents>,
<https://docs.langchain.com/langsmith/trace-with-openai-agents-sdk>

## OpenTelemetry GenAI semantic conventions

A shared `gen_ai.*` vocabulary: `gen_ai.operation.name` and `gen_ai.provider.name` anchor
comparability; a model call span carries `gen_ai.request.model`, `gen_ai.usage.input_tokens`,
`gen_ai.usage.output_tokens`, cache-read and reasoning tokens, finish reasons and `error.type`;
tool execution, retrieval and agent invocation have their own conventions. The named metric is
`gen_ai.client.token.usage` (histogram, split by `gen_ai.token.type`). Content is opt-in
events. There are no coding-agent-specific attributes for file edits, diffs or test runs.
Sources: <https://github.com/open-telemetry/semantic-conventions-genai>,
<https://opentelemetry.io/blog/2026/genai-observability/>

## Adapted for proc

`proc` has no daemon and no runtime dependencies, so it takes the stream the harness already
writes and derives everything on read, caching the parse in `<name>.worker`.

| Taken | Why |
| --- | --- |
| Parse the harness's own JSONL stream (Claude stream-json, Codex `exec --json`) | The log is the one live artifact a detached job leaves; no collector is needed. |
| Per-tool counters from `tool_use` / `item.completed` events | Answers what the worker is doing without a trace backend. |
| `git diff --numstat <base>` plus untracked files of the worktree | The only file-change signal common to every harness. |
| Heartbeat from log mtime, stall from mtime plus session CPU ticks | Distinguishes "thinking" from "wedged" with no process cooperation. |
| Cost only when the harness reports it (`result.total_cost_usd`) | A figure the harness did not state is shown `-`, never guessed. |
| Context from the latest assistant `usage` (Claude only) | Codex's stream carries turn totals, not a context size. |

| Rejected | Reason |
| --- | --- |
| An OTel collector or exporter inside proc | A resident daemon and runtime dependencies, against the stdlib-only and no-daemon invariants. |
| A price table to turn tokens into dollars | It goes stale silently and would report a wrong number with no signal. |
| A second per-run record beside the worker view | One record owns the model-level fields; the run layer adds only its stage. |
| A resident poller | `proc` computes lazily on read; nothing runs between calls. |

Field mapping (proc → convention):

| proc field | OTel GenAI attribute / Claude Code metric |
| --- | --- |
| `model` | `gen_ai.request.model` |
| `context_tokens` | `gen_ai.usage.input_tokens` (latest request) |
| `tokens_in`, `tokens_out` | `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` |
| `tool_calls` keys | tool execution span's `gen_ai.tool.name` |
| `cost_usd` | `claude_code.cost.usage` (no GenAI convention for dollars) |
| `lines_added`, `lines_removed` | `claude_code.lines_of_code.count` (added/removed) |
| `state`, `heartbeat_ts` | no convention; derived from stream age and session CPU |

The conventions leave file edits, diffs and test runs undefined, which is why `proc` reports
them from the worktree rather than inventing a telemetry attribute for them.
