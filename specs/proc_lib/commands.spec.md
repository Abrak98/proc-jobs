# commands — spec

> Permanent contract and source of truth. Edit THIS file directly on any change.
> Every source `.py` implementing it carries `# spec: <path-to-this-file>`.

## Intent
The `cmd_*` subcommand implementations of `proc` (`start`, `reschedule`, `launch-due`, `launcher`, `hook`, `list`, `reindex`, `status`, `logs`, `wait`, `kill`, `rm`, `clean`, `archive`), each listed in the `__all__` of `proc_lib.commands` and wired by `proc_lib.cli`. Their behaviour is the Methods and Acceptance criteria of `specs/proc_lib/core.spec.md`.

## Rationale / Key decisions
- **Commands compose the other modules; they hold no registry or signal logic of their own**, apart from `kill`'s drain loop.
- **`KILL_GRACE_SECONDS` and `KILL_DRAIN_POLLS` are read through `core`** so a replacement set on `proc_lib.core` (the escalation test) shortens the waits; `signal_session` is read the same way.
- **`kill` reconciles first and acts on one run.** A directly targeted scheduled start
  is cancelled without signaling. A natural exit can promote a pending start, which
  is not cancelled by the stale kill. During drain, every signal re-verifies ownership;
  the final write requires the same run and a verified empty session. A concurrent
  terminal record is accepted without a write only when it explicitly confirms the
  end, its job name and complete launch and session identity match the original run,
  and one fork-stable observation verifies both an empty session and an absent
  or matching dead leader with no remaining threads. A live, recycled or
  unreadable leader invalidates that observation, even outside the original
  session. A refusal keeps
  the pending start and its environment. `rm --force` also verifies the run before
  removing it. Removal and cleanup preserve pending starts on previously closed
  records. An unverified closure cannot finish wait or follow, or authorize clean,
  rm or archive. Only a caller in the verified job session can set its next run.
- **`wait` ends non-zero on any unsuccessful end with its own code** (`EXIT_JOB_FAILED`), so `proc wait a && next` stops on failure and the code never collides with 3 (still running) or 4 (unknown job).
- **List reconciles against the same record it probed.** It shows the record read under
  lock if the candidate changed, without applying the old observation. The launcher
  counts only transitions it applied. Session files and the index nominate candidates;
  list checks session ownership on the records used for reconciliation and on the rows
  returned by reconciliation. A separate lookup for compact JSON worker metadata must
  also match the requested session before its data can be used. The exited view diagnoses
  unreadable records by path and still searches history for a record that moved during
  the live scan. It
  checks terminal status, confirmed session end and the time window after reconciliation,
  so a promoted schedule or an older replacement cannot appear as a recent exit.

- **`start` checks the memory before spawning** (`memory_check.shortfall`, `specs/proc_lib/memory_check.spec.md`): a job that does not fit is refused with exit 9 and one line, and `--start-anyway` skips the check; the launcher applies the same check to a due scheduled job and defers it. `--need-mb` and `--start-anyway` are stored in a scheduled entry.
- **`start`, `kill` and the scheduling of a job write a line to the engine's diagnostic log** through `proc_lib.project_log` (`specs/proc_lib/project_log.spec.md`), in `$PROC_HOME/logs/commands.log` and `common.log`; a failed write is suppressed and never changes the command's result.
- **`start` wires the worker, but the engine owns the checks.** `--model`/`--effort` without
  `--worker` and `--worker` with `--at` are refused before anything else; `worker.check_start`
  runs before the registry lock (no record, log or process on a refusal) and its block is
  stored as the record's `worker` before `save_record`. `status` and `list` compute the worker
  view lazily through `worker.snapshot` only for a record that has a `worker` block; a plain
  job's paths never import the module, and `launch-due` never imports it at all.
  `_worker_view(meta)` is the one helper both read.
- The `list` text table gains a `WORKER` column (`render.worker_cell`) right before `CMD`;
  `_job_files` includes `<name>.worker` so `rm` and `clean` remove the sidecar.
- **`rm` removes an unreadable record instead of hiding it.** When `load_record` returns no record
  but a record file for the name is on disk (`meta_path` exists, a history record exists, or
  `schedenv_path` exists), `_rm_one` treats the name as unreadable: `read_record` has already
  reported the path once on stderr, removal goes through `do_remove` with no reconcile and no
  signal (nothing is known about a process), and the command prints
  `removed '<name>' (its record was unreadable)` with exit 0. A name with no file on disk stays
  `EXIT_NOTFOUND`.

## Rejected alternatives
- **Putting the commands back with the registry.** Rejected: one 2,300-line module mixed signal safety, storage and presentation.

## Acceptance criteria
- GIVEN an explicit `status --confirm-legacy-end` WHEN the locked registry check
  fails THEN return 2 without reporting success; on confirmation print normal status.
  Plain status never opts in (`test_safety.py`).
- GIVEN any subcommand WHEN run THEN it behaves as `core.spec.md` states, with the same exit codes (`test_cli.py`, `test_kill.py`, `test_lifecycle.py`, `test_scheduled.py`, `test_logs_since.py`, `test_history.py`).
- GIVEN the same verified end is recorded before or during a kill WHEN the command
  returns THEN both report success, preserving the recorded outcome and accounting.
  During drain, malformed status, missing or conflicting identity, an unconfirmed
  or nonempty session, a live leader observed after enumeration, unreadable or
  malformed procfs evidence, a missing record or promotion to a successor never
  authorizes success or modification
  of the concurrent record. Forced removal still checks for that run and any pending
  start before removing anything (`test_safety.py`).
- GIVEN a list candidate whose empty session was verified WHEN the registry is locked
  THEN the observation finishes only that record, not a replacement or a changed
  schedule (`test_live_index.py`, `test_safety.py`).
- GIVEN an index with the right record digest but a different or differently typed
  identity or owner field WHEN
  list or launch-due observes that session empty THEN neither changes the record
  and both repair the index; an exactly matching observation still settles the record
  (`test_safety.py`).
- GIVEN a session-filtered list WHEN a same-name record from another session is found
  through candidate lookup or reconciliation THEN no row for the replacement is shown,
  and WHEN a worker lookup finds that replacement THEN no worker details from it are
  included (`test_safety.py`).
- GIVEN a record moves to history during the live scan WHEN listing recent exits THEN
  the exited view can find it there; unreadable recent files are skipped and reported
  once per path (`test_history.py`).
- GIVEN a worker start WHEN it is refused THEN exit 2, one line, no record or log; WHEN it
  succeeds THEN the record has a `worker` block and `status`/`list` show its view
  (`test_worker.py`).
- GIVEN a zero-byte `<name>.json` and `<name>.schedenv` WHEN `proc rm <name>` runs THEN it exits
  0, removes both files and reports the unreadable path once on stderr (`test_lifecycle.py`);
  WHEN the name has no file on disk THEN exit 4 with "no such job" (`test_lifecycle.py`).

## State
Reads and writes the registry through `proc_lib.registry`; no state of its own.

## Methods
- `cmd_start`, `cmd_reschedule`, `cmd_launch_due`, `cmd_launcher`, `cmd_hook` — start, schedule, launcher and hook.
- `cmd_list`, `cmd_status`, `cmd_logs`, `cmd_wait`, `cmd_reindex` — reading.
- `cmd_kill`, `cmd_rm`, `cmd_clean`, `cmd_archive` — ending and removing.
- `_diag(message)` — one line to the diagnostic log.
- `_peak_kb(meta)` — the `PEAK` column of `list`: for a running job the live peak of its session (`procfs.session_peak_kb`), for a finished one the `maxrss_kb` of its cost, else none.
- `_parse_zoned`, `_parse_at`, `_since_filter` — time arguments.
- `_worker_view(meta)` — the lazily computed worker view of a record with a `worker` block,
  else `None` (`proc_lib.worker.snapshot` imported inside the call).

## Invariants
- `cmd_start` returns at once; `cmd_wait` and `cmd_logs --follow` have hard ceilings; `cmd_kill` signals only through `signal_session`.
- Standard library at runtime; `launcher`, `claude_hook`, `hook_judge`, `heavy_job_lock` are imported where used.

## Formulas
n/a

## I/O contracts
Those of `specs/proc_lib/core.spec.md`; nothing is added or changed by the split.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| cmd_start | function | |
| cmd_kill | function | |

## Dependencies
- `proc_lib.registry` (`specs/proc_lib/registry.spec.md`), `proc_lib.procfs` (`specs/proc_lib/procfs.spec.md`), `proc_lib.render` (`specs/proc_lib/render.spec.md`), `proc_lib.spawn` (`specs/proc_lib/spawn.spec.md`), `proc_lib.project_log` (`specs/proc_lib/project_log.spec.md`), `proc_lib.cost` (`specs/proc_lib/cost.spec.md`), `proc_lib.memory_check` (`specs/proc_lib/memory_check.spec.md`), `proc_lib.worker` (`specs/proc_lib/worker.spec.md`) imported inside `cmd_start`, `cmd_status` and `cmd_list` only, `proc_lib.corelink` — the replaceable names.

## Test cases
- GIVEN the subcommands THEN their tests in `test_cli.py`, `test_kill.py`, `test_lifecycle.py`, `test_scheduled.py`, `test_logs_since.py`, `test_history.py`, `test_safety.py`, `test_memory_check.py`.
