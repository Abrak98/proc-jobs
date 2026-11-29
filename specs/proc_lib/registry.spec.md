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

## Rejected alternatives
- **A database or a per-module copy of `BASE`.** Rejected for the reasons in `core.spec.md`; a copy would defeat the call-time read.

## Acceptance criteria
- GIVEN a record, history and index operations WHEN run THEN the results are those of `core.spec.md` (`test_history.py`, `test_live_index.py`, `test_reconcile.py`, `test_peak_rss.py`).

## State
`$PROC_HOME/<job>.{json,log,rc,rss,schedenv}`, `history/<UTC day>/`, `.live-index`, `sessions/`, `.lock`.

## Methods
- `meta_path`, `log_path`, `rc_path`, `rss_path`, `schedenv_path`, `_lockfile`, `ensure_base` — paths under `core.BASE`.
- `load_record(name)`, `save_record(meta)`, `all_metas(history)`, `archive_record(meta, now)`, `housekeeping(now)` — records and history.
- `_read_index`, `write_index`, `rebuild_index`, `index_locked`, `index_set`, `live_index`, `session_add`, `session_names` — the live index and session lists.
- `with_lock(fn)` — the registry flock.
- `parse_rc`, `read_rc_file`, `read_rc`, `reconcile`, `reconcile_and_save`, `current_record`, `_apply_next_run` — finishing a job from its `.rc`.

## Invariants
- The lockfile is created on demand and never unlinked.
- The index is replaced atomically and written only under the lock.
- Standard library plus `proc_lib.cost` (home test) and `proc_lib.procfs` (`is_alive`).

## Formulas
n/a

## I/O contracts
Those of `specs/proc_lib/core.spec.md`; nothing is added or changed by the split.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| housekeeping | function | |
| INDEX_VERSION | const | |

## Dependencies
- `proc_lib.procfs` (`specs/proc_lib/procfs.spec.md`) — `is_alive` for reconcile.
- `proc_lib.cost` (`specs/proc_lib/cost.spec.md`) — `is_default_home` for the history bound.
- `proc_lib.corelink` — the replaceable names.

## Test cases
- GIVEN a day boundary THEN finished jobs move to their history day and old days are deleted (`test_history.py`).
- GIVEN a deleted index THEN it is rebuilt from the records (`test_live_index.py`).
- GIVEN a job that ended with no one asking THEN reconcile finalises it from `.rc` (`test_reconcile.py`).
