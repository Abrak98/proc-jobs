# worker — spec

> Permanent contract and source of truth. Edit THIS file directly on any change.
> Every source `.py` implementing it carries `# spec: <path-to-this-file>`.

## Intent
Run a model agent as an ordinary `proc` job and report its live state: a worker started with
`proc start --worker claude|codex --model M [--effort E] --cwd <linked worktree> -- <harness
argv>` has its harness's stdout JSON stream as the job's log, and `proc list` / `proc status`
derive from that stream, the worktree's git diff and the session's CPU a state word, the last
action, context tokens, tool calls by tool, added/removed lines and the harness-reported cost.
This module holds the start checks, the stream parser and the view; it sends no signal.

## Rationale / Key decisions
- **One path: a worker is a normal proc job.** `start` is the one launch path, the log the one
  live artifact, `kill`/`rm`/history work unchanged. Nothing new stays resident.
- **Stats are computed lazily on read, incrementally, and cached in `<name>.worker`.** `proc`
  has no daemon: `list` and `status` parse only the bytes appended since the last read (up to
  `READ_CAP_BYTES` per call, complete lines only) and store the parser state and the last diff
  in the sidecar. A missing or unreadable sidecar is a fresh parse, never an error.
- **HARNESS is the stream dialect, the binary is recorded separately.** `claude` is Claude Code
  `stream-json`; `codex` is the Codex `exec --json` JSONL dialect, which a DeepSeek harness
  speaking the same dialect also produces. The same parser therefore covers both harness
  families without knowing which binary wrote the stream.
- **Dollars only when the harness reports them.** Claude's `result.total_cost_usd` is used as
  is; Codex has no cost field, so the view says `null` and the text shows `-`. A price table is
  rejected: it goes stale silently and would print a wrong number with no signal.
- **Context tokens only when the stream carries a context size.** Claude's latest assistant
  `usage` (input + cache creation + cache read) is a context size; Codex's `turn.completed`
  usage is the turn total (millions of input tokens on one turn), so Codex context is `null`.
- **Safe defaults at start.** The cwd must be a linked worktree (never the main checkout), the
  stream flags must be present, `--model` must agree with the argv's `--model`, and no argv
  element may carry a secret environment value or a token-shaped string. The refusal names the
  problem and never prints the value; `--worker` cannot be combined with `--at`, and a worker
  is never scheduled.
- **Every git call drops the inherited repository-selection variables.** `GIT_DIR`,
  `GIT_WORK_TREE`, `GIT_INDEX_FILE` and their siblings are removed from the environment of each
  `git -C <explicit path>` call, so a worker started from inside a git hook (or a test run under
  one) checks and diffs the worktree it named, not the hook's repository.
- **Redaction is applied by the reader, and no derivative of a secret is stored.** `snapshot`
  replaces every secret-named value of the reader's environment (length >= 8) and every
  token-shaped string with `***`. The record holds no hash or length of any secret: an unsalted
  digest of a low-entropy value can be cracked offline, and the record and its history copy
  outlive the job. A secret that only the job's own `--env` carried is checked against the argv
  at start but is unknown to a reader without it.
- **The sidecar and the frozen view hold only the redacted, truncated action.** The parser
  keeps the action text whole; `snapshot` redacts it before cutting it to `ACTION_CHARS`, so a
  secret straddling the cut is removed together with the visible prefix, and it writes only
  the redacted value.
- **The final view is frozen only once the log is read to its end.** A terminal job whose
  stream is longer than `READ_CAP_BYTES` keeps its view open (`final` false,
  `behind_bytes > 0`) and the next read continues from the stored offset, so `result`,
  `cost_usd` and the last tool counts are never frozen away. For a terminal job the unterminated
  last fragment counts as a line (no writer remains to complete it), so `behind_bytes` reaches 0
  and the view freezes; the fragment is parsed, or counted in `unparsed_lines`.
- **State words are English and few.** `active` (output younger than `QUIET_SECONDS`), `busy`
  (older output but the session's CPU grew since the previous sample), `quiet` (older output,
  no CPU growth, younger than `STALL_SECONDS`), `stalled` (no output and no CPU growth for
  `STALL_SECONDS` or more), `ended` (the job reached a terminal status; the view is frozen).
  CPU is the summed utime+stime of the session's members, read without signaling anything.
- **The view is the single source of model-level fields.** The per-run record above it (the
  stage layer) takes last action, state and counters from this view and adds only its stage; it
  does not parse the stream a second time.
- **The research page** `docs/research/agent-worker-observability.md` records what the best
  runners expose and why proc takes the stream, per-tool counters, a worktree diff and a
  heartbeat, while rejecting a collector, a price table, a second record and a poller.

## Rejected alternatives
- **An OpenTelemetry collector or exporter inside proc.** Rejected: a resident daemon and
  runtime dependencies, against the stdlib-only and no-daemon invariants.
- **A price table to compute dollars from tokens.** Rejected: stale silently, no signal.
- **A second per-run record beside the worker view.** Rejected: two records diverge; the run
  layer adds its stage to this one.
- **A resident poller that keeps counts current.** Rejected: computation on read is enough and
  keeps `proc` daemon-free.
- **A `--pid`-style attachment to a harness proc did not start.** Rejected: proc signals and
  reports only what it launched (hard invariant 1).

## Acceptance criteria
- GIVEN `proc start --worker claude --model opus --cwd <linked worktree> -- <cmd with
  --output-format stream-json --verbose --model opus>` WHEN it starts THEN the record carries a
  `worker` block with `harness`, `binary`, `model`, `effort`, `worktree` and `base`.
- GIVEN any start refusal of `check_start` or of `cmd_start` WHEN it fires THEN the exit code is
  2, one `proc:` line names the problem, and no record, log or process is left.
- GIVEN a worker record WHEN `proc status --json` runs THEN its `worker` object has every field
  of the view schema below; WHEN `proc status` runs THEN the worker lines print.
- GIVEN `proc list --json` WHEN a worker row and a plain row are listed THEN only the worker row
  has `worker`; WHEN the text table prints THEN a `WORKER` column shows `-` for a plain job.
- GIVEN the two stream fixtures WHEN `feed_lines` runs THEN the counters equal the hand-counted
  numbers in `tests/test_worker.py`.
- GIVEN a sleeping, CPU-looping, fresh-output or killed job WHEN `snapshot` runs THEN the state
  word follows the rules above.
- GIVEN a stream whose action carries a secret environment value WHEN `snapshot` runs in a
  reader without that value THEN the view and the sidecar show `***`, never the value or a
  prefix of it, and the frozen ended view keeps the redaction.
- GIVEN a terminal job whose log is longer than `READ_CAP_BYTES` WHEN `snapshot` runs THEN the
  view is not frozen until the log has been read to its end and `result`/`cost_usd` are set.
- GIVEN committed-since-base, uncommitted and untracked changes in the worktree WHEN `snapshot`
  runs THEN `files_changed`, `lines_added` and `lines_removed` count all three.
- GIVEN `proc kill` on a worker with a child WHEN the drain finishes THEN the whole session is
  gone; GIVEN `proc rm` THEN `<name>.worker` is deleted; GIVEN `archive_record` THEN it moves to
  the history day folder with the log.

## State
`$PROC_HOME/<name>.worker` beside the job's log (and in `history/<day>/` once archived), JSON:
```
{
  "inode": int | null,          # of the log the offset belongs to
  "offset": int,                # bytes consumed
  "counters": {session_id, last_action, context_tokens, tokens_in, tokens_out, turns,
               tool_calls: {name: count}, tool_calls_total, cost_usd, result,
               unparsed_lines, actions_seen},  # last_action redacted and <= ACTION_CHARS
  "last_action_ts": float | null,
  "diff": {"ts", "files_changed", "lines_added", "lines_removed", "error"},
  "cpu": {"ticks": int | null, "ts": float | null},
  "final": bool,
  "view": {...}                 # the frozen view once `final` is true
}
```
Replaced atomically under a tmp name carrying `os.getpid()`; no registry lock is taken.

## Methods
- `check_start(harness, model, effort, cmd, cwd, env) -> dict` — validate a worker start in the
  order harness, model, stream flags, argv model, secrets, worktree; return the `worker` block
  `{harness, binary, model, effort, worktree, base}`; raise `WorkerError` with
  one line.
- `feed_lines(harness, lines, counters) -> dict` — parse complete JSONL lines into `counters`;
  pure, no clock read. A non-object line increments `unparsed_lines`. The action text is kept
  whole here; redaction and the `ACTION_CHARS` cut happen in `snapshot`.
- `redact(text, env) -> str` — replace every value of a secret-named environment variable
  (length >= 8) and every match of `TOKEN_PATTERN` with `***`.
- `sidecar_path(meta) -> Path` — the log's directory plus `<name>.worker`, so it follows the log
  into history.
- `snapshot(meta, env=None) -> dict` — read the log incrementally, redact the last action (with
  the reader's `env`) and cut it, count the diff when stale,
  sample CPU, decide the state, write the sidecar and return the view. A terminal job freezes
  the view once the log is read to its end.
- `WorkerError` — an operator-facing worker refusal.

## Invariants
- Sends no signal and reads no process state except verified job counters through `session_cpu_ticks(meta)`. An unverified running job or missing confirmed CPU sample does not update its sidecar. Missing and decreasing totals are not evidence of stalled CPU; a decrease starts a new baseline.
- Every git call has `GIT_TIMEOUT_SECONDS`; every log read is capped at `READ_CAP_BYTES`; no loop
  waits on the worker.
- Standard library only at runtime.
- A secret value never reaches stderr, the record, the sidecar or the view.
- Render stays pure: `render` reads the view dict, never a file, and imports nothing from here.

## Formulas
- claude context = `input_tokens + cache_creation_input_tokens + cache_read_input_tokens` of the
  latest assistant usage.
- claude tokens = the same three sums plus `output_tokens` of the `result` usage.
- `behind_bytes` = log size − consumed offset.

## I/O contracts
The `worker` block in a job record:
```
{"harness": "claude" | "codex", "binary": str, "model": str, "effort": str | null,
 "worktree": str, "base": str}
```
The view returned by `snapshot` (and the `worker` key of `status --json` / `list --json`):
```
{"harness", "binary", "model", "effort", "worktree", "base",
 "state": "active" | "busy" | "quiet" | "stalled" | "ended",
 "heartbeat_ts": float | null, "heartbeat_age_s": int | null,
 "last_action": str | null, "last_action_ts": float | null, "session_id": str | null,
 "context_tokens": int | null, "tokens_in": int, "tokens_out": int, "turns": int,
 "tool_calls": {str: int}, "tool_calls_total": int,
 "files_changed": int | null, "lines_added": int | null, "lines_removed": int | null,
 "diff_ts": float | null, "diff_error": str | null,
 "cost_usd": float | null, "result": "success" | "error" | null,
 "unparsed_lines": int, "behind_bytes": int}
```
With no log every stream field is at its empty value (`tool_calls` `{}`, totals `0`, the rest
`null`); `heartbeat_ts` and `heartbeat_age_s` are `null` (no heartbeat happened); the state word is
still decided, with the age counted from the record's `start_ts` internally.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| check_start | function | |
| feed_lines | function | |
| redact | function | |
| snapshot | function | |
| sidecar_path | function | |
| WorkerError | class | |
| HARNESSES | const | |
| worker | field | |

## Dependencies
- `proc_lib.corelink` — `core.now()` for ages and the diff TTL.
- `proc_lib.procfs` (`specs/proc_lib/procfs.spec.md`) — `session_cpu_ticks`.
- `proc_lib.spawn` (`specs/proc_lib/spawn.spec.md`) — `is_secret_key`.
- `proc_lib.registry` (`specs/proc_lib/registry.spec.md`) — `TERMINAL`.

## Test cases
- GIVEN the Claude fixture WHEN `feed_lines` runs THEN `session_id`, `{Bash:1, Edit:1, Read:1}`,
  total 3, the latest usage sum as context, cost 0.42, success, one unparsed line and the last
  action `Read: README.md` (`test_worker.py`).
- GIVEN the Codex fixture WHEN `feed_lines` runs THEN `{shell:2, file_change:1, collab:wait:1}`,
  total 4, context null, the turn's tokens and one turn (`test_worker.py`).
- GIVEN a stream split at any line boundary WHEN fed in two calls THEN the counters equal one
  call; GIVEN a trailing partial line WHEN `snapshot` runs THEN it is not consumed until its
  newline arrives (`test_worker.py`).
- GIVEN each refusal (missing stream flags, model mismatch, `--model` without `--worker`,
  `--worker` with `--at`, a plain directory, a main checkout, a secret value, a token-shaped
  string) WHEN it fires THEN exit 2, one line, no record or log, and the value never printed
  (`test_worker.py`).
- GIVEN a worktree with committed, uncommitted and untracked changes WHEN `snapshot` runs THEN
  the three counts are exact, cached within `DIFF_TTL_SECONDS` and recomputed after it
  (`test_worker.py`).
- GIVEN fresh, quiet, stalled, busy and killed jobs WHEN `snapshot` runs THEN the state words
  follow the rules and an ended view is frozen (`test_worker.py`).
- GIVEN a secret in a stream action WHEN the sidecar is read directly or the job is read from a
  shell without the variable, and WHEN the secret straddles the `ACTION_CHARS` cut THEN neither
  holds the value or its prefix (`test_worker.py`).
- GIVEN a terminal job with more than `READ_CAP_BYTES` unread WHEN `snapshot` runs THEN the
  view stays open and later reads reach the `result` event before freezing (`test_worker.py`).
- GIVEN `status`/`list` in JSON and text WHEN a worker is listed THEN the `worker` object and
  the `WORKER` column appear only for it (`test_worker.py`).
- GIVEN `kill`, `rm` and `archive_record` on a worker WHEN they run THEN the session ends, the
  sidecar is deleted and it moves with the log to history (`test_worker.py`).
