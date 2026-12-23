# registry — spec

> Permanent contract and source of truth. Edit THIS file directly on any change.
> Every source `.py` implementing it carries `# spec: <path-to-this-file>`.

## Intent
The job registry of the engine (`specs/proc_lib/core.spec.md`): the paths of a job's files, the record load/save, the daily history, the live index and per-session lists, the registry lock, the `.rc` parse and the reconcile that brings a recorded status in line with the process.

## Rationale / Key decisions
- **Behaviour is the engine's, documented in `core.spec.md`** (JSON-per-job registry, history by UTC day, live index, reconcile). This module is where that logic lives; nothing here differs from it.
- **Every path helper reads `core.BASE` at call time**, and the lock, the clock and the index writer are called as `core.with_lock`, `core.now`, `core.index_set`, so replacing them on `proc_lib.core` takes effect here.
- **Constants of the registry** (status values, exit codes, environment variable names, history and follow bounds) are defined here and listed in the module's `__all__`.
- **A scheduled entry more than `OVERDUE_WARN_SECONDS` (180 s) past its time is reported as overdue**: the launcher fires every minute, so that much lateness means it is not firing.
- **`LOCK_SECONDS` is the time this process spent waiting for and holding the registry lock**, read by the cost line of a launch pass (`cost.spec.md`).
- **Exit codes, statuses and environment names are defined here**, the one place `commands`, `render` and `spawn` read them from; `CLI_REFERENCE.md` documents the exit codes and a test compares them.

- **Every record the engine writes is durable.** `write_durably` writes a sibling temp file, flushes and fsyncs it, `os.replace`s it over the target, then fsyncs the containing folder. An unclean stop (WSL or host power loss) can no longer leave a 0-byte or truncated record. `save_record`, `archive_record` and `spawn.write_schedenv` are its only writers.
- **An unreadable record is reported, not silently skipped.** `read_record` is the record read: a missing file is absent, while a read error, invalid UTF-8 or content that is not a JSON object prints one stderr line naming its path and "unreadable" (once per path per process) and is then treated as absent. `read_json` stays for non-record files (`.rc`, peaks, state).
- **Reconcile requires a verified process observation.** Only a visible empty session
  ends a running record and promotes its pending run. Foreign, legacy and ambiguous
  running records are retained without changing the record or its live index entry.
  A stored terminal record with a PID still needs an observation unless it carries
  `session_ended`. A wrapper exit code cannot confirm a session's end. If verified live,
  the record is restored to running; if verified empty, its end is recorded. Unverified
  closures and their pending schedules are retained, including in expired history folders.
  A terminal record without `boot_id` and `launch_id` and without a pending run, whose
  recorded leader is not visibly alive, counts as settled (`session_unsettled` is false).
  Rationale: such a record can never be verified (it has no boot, launch or guard to match),
  and a host reboot changes the namespace it names, so requiring the recorded namespace to
  equal the current one would keep every pre-reboot record blocked forever. The rule
  therefore checks the leader PID alone and deliberately gives up descendants of a gone
  leader: legacy records could never be signaled, so nothing that was protected is lost.
  Archive updates the index in the same lock section as the move, and never drops a newly
  recovered live entry.
  An observation made outside the lock is applied only to the matching locked snapshot.
  A running index entry carries the full record's digest so the candidate can be probed
  without opening the record. An indexed observation requires the entire sampled entry,
  including its process identity and digest, to match the entry derived from the locked
  record. Settlement and index write deduplication compare sorted JSON representations:
  object key order does not matter, but integers, floats and booleans remain distinct
  even inside nested fields. A mismatch repairs the entry without applying the observation.
  Reconciliation repairs an index ahead of a scheduled record after an interrupted launch.
  Launch identity and the confirmed-end field are cleared on promotion.

## Rejected alternatives
- **A database or a per-module copy of `BASE`.** Rejected for the reasons in `core.spec.md`; a copy would defeat the call-time read.

## Acceptance criteria
- WHEN explicit confirmation opens the flat record and receipt THEN it reads only
  regular files without following final symlinks. It checks receipt freshness on
  the same open file it parses, applies that receipt once, and never recounts a
  recorded peak. A symlink or stale receipt substituted before open cannot
  authorize settlement (`test_safety.py`).
- GIVEN a terminal record with no `boot_id` or `launch_id` WHEN its leader is absent or a
  reused PID THEN `start` and `rm` of its name proceed; WHEN the leader is visibly alive, or the
  record carries an identity or a pending run, THEN it stays unsettled
  (`test_reconcile_pid_namespace.py`).
- GIVEN a retained legacy job with a namespace WHEN explicit confirmation succeeds
  THEN the settled record leaves the index and ordinary removal and reuse work.
  Missing or stale sidecars, inconsistent identity or pending starts prevent migration
  (`test_safety.py`).
- GIVEN a finished job whose `.rc` carries `maxrss_kb` WHEN reconciled THEN the figure is appended once to its peak list (`test_memory_check.py`).
- GIVEN a record, history and index operations WHEN run THEN the results are those of `core.spec.md` (`test_history.py`, `test_live_index.py`, `test_reconcile.py`, `test_peak_rss.py`).

- GIVEN a live job WHEN reconcile runs in another PID namespace THEN the record is unchanged; GIVEN a record closed that way WHEN reconciled from the host view THEN it is `running` again (`test_reconcile_pid_namespace.py`).
- GIVEN each of `save_record`, `archive_record`, `write_schedenv` WHEN it writes THEN the temp file is fsynced before the replace and the containing folder after it, and the record reads back whole with no temp file left (`test_registry.py`).
- GIVEN a 0-byte record WHEN `status`, `list` or `list --all` reads the registry THEN one stderr line names the file and "unreadable" (once per process), the command does not crash, and `status` exits 4 (`test_registry.py`).

## State
`$PROC_HOME/<job>.{json,log,rc,rss,schedenv,worker}`, `peaks/<job>.json`, `history/<UTC day>/`, `.live-index`, `sessions/`, `.lock`.

## Methods
- `confirm_legacy_end(name)` — only for an explicit local migration. Under the registry
  lock verify a flat, named pre-guard record with no pending schedule, a matching
  wrapper sidecar written since start, and a confirmed empty local session. Apply
  normal completion, preserving the record and log; never create launch credentials.
- `meta_path`, `log_path`, `rc_path`, `rss_path`, `schedenv_path`, `worker_path`, `_lockfile`, `ensure_base` — paths under `core.BASE`; `worker_path` is the model-worker sidecar (`specs/proc_lib/worker.spec.md`).
- `load_record(name)`, `save_record(meta)`, `all_metas(history)`, `archive_record(meta, now, first_kept_day=...)`, `housekeeping(now)` — records and history; all read through `read_record`. Archive checks the reconciled day against the optional sweep cutoff, moves `.worker` with `.log`/`.rc`/`.rss`, and deletes a settled job past the retention bound.
- `write_durably(path, text, mode)` — the durable write (temp → flush → fsync → replace → folder fsync) that `save_record` and `archive_record` use; `spawn.write_schedenv` uses it with mode 0600.
- `read_record(p)` — the record read: absent for a missing file, one stderr line with the path for an unreadable one; `read_json(p)` remains the plain read for non-record files.
- `live_entry(meta)` — the live-index entry; carries `"wk": <harness>` when the record has a `worker` block (an unknown key to older readers, which ignore it), so `list --json` can find a worker row without opening the record.
- `_read_index`, `write_index`, `rebuild_index`, `index_locked`, `index_set`, `live_index`, `session_add`, `session_names` — the live index and session lists.
- `peaks_path`, `recent_peaks_kb(name)`, `record_peak_kb(name, kb)` — the last `PEAKS_KEPT` (5) peak RSS figures of a job name, one JSON list in `peaks/<name>.json`, appended by `reconcile` when it folds a finished job's `.rc` that carries `maxrss_kb`; they outlive `rm`, which is what lets `memory_check` know a name's past runs.
- `with_lock(fn)` — the registry flock.
- `warm_boot_evidence(name)` — before a locked command, observe a running record once outside the lock so the journal proof of an earlier boot is read there (`procfs.job_alive`); `reconcile` under the lock uses only evidence already read (`probe=False`). A record settled on that proof gets an `end_reason` and no `end_ts`.
- `session_unsettled(meta)` — whether a stored run needs process evidence before it can be treated as finished.
- `parse_rc`, `read_rc_file`, `read_rc`, `reconcile`, `reconcile_and_save`, `current_record`, `_apply_next_run` — finishing a job from its `.rc`.
- `record_digest(meta)` — SHA-256 of the full JSON record serialized with sorted keys.
- `settle_record(name, observed, alive, indexed=False)` — under the caller's lock, apply
  liveness only if the full record or the full index entry observed outside the lock
  matches. Return the locked record and whether the observation changed its state.

## Invariants
- The lockfile is created on demand and never unlinked.
- The index is replaced atomically and written only under the lock.
- Every registry record and `.schedenv` is written temp → flush → fsync → replace → folder fsync.
- An unreadable record is treated as absent and reported once per process with its path.
- Standard library plus `proc_lib.cost` (home test) and `proc_lib.procfs` (`job_alive`).

## Formulas
n/a

## I/O contracts
Those of `specs/proc_lib/core.spec.md`; nothing is added or changed by the split.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| housekeeping | function | |
| INDEX_VERSION | const | |
| record_digest | function | |
| session_ended | field | |
| end_reason | field | |
| session_unsettled | function | |
| warm_boot_evidence | function | |
| settle_record | function | |

## Dependencies
- `proc_lib.procfs` (`specs/proc_lib/procfs.spec.md`) — `job_alive` for reconcile.
- `proc_lib.cost` (`specs/proc_lib/cost.spec.md`) — `is_default_home` for the history bound.
- `proc_lib.corelink` — the replaceable names.

## Test cases
- GIVEN a day boundary THEN finished jobs move to their history day and old days are deleted (`test_history.py`).
- GIVEN a deleted index THEN it is rebuilt from the records (`test_live_index.py`).
- GIVEN a job that ended with no one asking THEN reconcile finalises it from `.rc` (`test_reconcile.py`).
- GIVEN a record write THEN it reads back whole and no temp file is left (`test_registry.py`).
- GIVEN a 0-byte record THEN `status` and both `list` forms report it once and do not crash (`test_registry.py`).
